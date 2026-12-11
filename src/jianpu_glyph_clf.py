"""轻量级纯 NumPy 离线简谱字形神经网络分类器（0..7 / # / b / = / other）。

设计目标：
  - 100% 离线自包含，仅依赖 numpy + cv2（零 PyTorch/TensorFlow/sklearn 运行时依赖）；
  - 权重文件 `jianpu_glyph_net.npz` 体积 < 300 KB（float16 压缩），单字推理 < 0.05 ms；
  - 结合「等比居中 20×28 归一化灰度墨迹图（560 维）」与「12 维几何拓扑特征（宽高比、孔洞数、左右竖干错位、弧度偏心、四象限墨量）」，
    与 RapidOCR 构成双分类器融合，显著提升低分辨率（12~18px）、淡印/阴影区域数字与 ♯/♭/♮ 变音记号准确率，
    并精准剔除前奏/间奏圆括号 `(` `)` 与噪声残片。
"""

from __future__ import annotations

import os
from typing import Optional

import numpy as np

CLASSES: tuple[str, ...] = ("0", "1", "2", "3", "4", "5", "6", "7", "#", "b", "=", "other")
CLASS_TO_IDX: dict[str, int] = {c: i for i, c in enumerate(CLASSES)}
FEAT_DIM: int = 28 * 20 + 12  # 572

_DEFAULT_WEIGHTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jianpu_glyph_net.npz")
_SINGLETON: Optional["JianpuGlyphNet"] = None
_SINGLETON_TRIED: bool = False


def _count_holes_u8(mask_u8: np.ndarray) -> int:
    import cv2

    m = (mask_u8 > 0).astype(np.uint8) * 255
    if m.shape[0] < 3 or m.shape[1] < 3:
        return 0
    padded = cv2.copyMakeBorder(m, 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=0)
    _cnts, hier = cv2.findContours(padded, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if hier is None or len(hier) == 0:
        return 0
    return int(sum(1 for h in hier[0] if h[3] != -1))


def extract_glyph_features(patch_gray: np.ndarray, comp_mask: np.ndarray) -> np.ndarray:
    """把孤立字形裁剪块提取为 572 维 float32 特征向量（训练与推理严格共用同一函数）。"""
    import cv2

    h, w = comp_mask.shape[:2]
    if h <= 0 or w <= 0:
        return np.zeros(FEAT_DIM, dtype=np.float32)

    sub_b = (comp_mask > 0)
    dil = cv2.dilate(sub_b.astype(np.uint8) * 255, np.ones((3, 3), np.uint8), iterations=1) > 0
    pg = patch_gray
    if pg.shape[:2] != (h, w):
        pg = cv2.resize(pg, (w, h), interpolation=cv2.INTER_LINEAR)
    inv = np.where(dil, (255.0 - pg.astype(np.float32)) / 255.0, 0.0)
    mx = float(inv.max())
    if mx > 0.08:
        inv = np.clip(inv / mx, 0.0, 1.0)
    else:
        inv = sub_b.astype(np.float32)

    # 等比缩放居中到 28×20（留 2px 白边，完整保留窄/宽字形比例）
    scale = min(16.0 / max(w, 1), 24.0 / max(h, 1))
    nw = max(1, min(18, int(round(w * scale))))
    nh = max(1, min(26, int(round(h * scale))))
    interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
    resized = cv2.resize(inv, (nw, nh), interpolation=interp)
    canvas = np.zeros((28, 20), dtype=np.float32)
    ox = (20 - nw) // 2
    oy = (28 - nh) // 2
    canvas[oy:oy + nh, ox:ox + nw] = resized

    # 12 维显式几何拓扑特征
    log_ar = float(np.clip(np.log((w + 1.0) / (h + 1.0)), -2.0, 2.0) / 2.0)
    fill = float(sub_b.mean())
    holes = min(2, _count_holes_u8(comp_mask)) / 2.0

    lw = max(1, w // 3)
    l_ys = np.where(sub_b[:, :lw])[0]
    r_ys = np.where(sub_b[:, max(0, w - lw):])[0]
    ly0 = float(l_ys.min() / max(h - 1, 1)) if l_ys.size else 0.5
    ly1 = float(l_ys.max() / max(h - 1, 1)) if l_ys.size else 0.5
    ry0 = float(r_ys.min() / max(h - 1, 1)) if r_ys.size else 0.5
    ry1 = float(r_ys.max() / max(h - 1, 1)) if r_ys.size else 0.5

    qh = max(1, h // 4)
    top_xs = np.where(sub_b[:qh, :])[1]
    mid_xs = np.where(sub_b[h // 3:max(h // 3 + 1, 2 * h // 3), :])[1]
    bot_xs = np.where(sub_b[max(0, h - qh):, :])[1]
    if top_xs.size and mid_xs.size and bot_xs.size:
        curv = float(np.clip((0.5 * (top_xs.mean() + bot_xs.mean()) - mid_xs.mean()) / max(w, 1), -1.0, 1.0))
    else:
        curv = 0.0

    mh, mw = max(1, h // 2), max(1, w // 2)
    q_tl = float(sub_b[:mh, :mw].mean())
    q_tr = float(sub_b[:mh, mw:].mean()) if w > 1 else q_tl
    q_bl = float(sub_b[mh:, :mw].mean()) if h > 1 else q_tl
    q_br = float(sub_b[mh:, mw:].mean()) if (h > 1 and w > 1) else q_tl

    geo = np.array(
        [log_ar, fill, holes, ly0, ly1, ry0, ry1, curv, q_tl, q_tr, q_bl, q_br],
        dtype=np.float32,
    )
    return np.concatenate([canvas.reshape(-1), geo])


class JianpuGlyphNet:
    """3 层全连接神经网络（BatchNorm 已折叠进权重，纯 NumPy 矩阵乘极速推理）。"""

    def __init__(self, weights_path: str = _DEFAULT_WEIGHTS):
        with np.load(weights_path) as data:
            self.mean = data["mean"].astype(np.float32)
            self.std = data["std"].astype(np.float32)
            self.w1 = data["w1"].astype(np.float32)
            self.b1 = data["b1"].astype(np.float32)
            self.w2 = data["w2"].astype(np.float32)
            self.b2 = data["b2"].astype(np.float32)
            self.w3 = data["w3"].astype(np.float32)
            self.b3 = data["b3"].astype(np.float32)

    def predict_proba_vec(self, x: np.ndarray) -> np.ndarray:
        z = (x - self.mean) / self.std
        h1 = np.maximum(0.0, z @ self.w1 + self.b1)
        h2 = np.maximum(0.0, h1 @ self.w2 + self.b2)
        logits = h2 @ self.w3 + self.b3
        logits = logits - float(np.max(logits))
        e = np.exp(logits)
        return e / float(np.sum(e))

    def predict(self, patch_gray: np.ndarray, comp_mask: np.ndarray) -> tuple[str, float, dict[str, float]]:
        feat = extract_glyph_features(patch_gray, comp_mask)
        probs = self.predict_proba_vec(feat)
        idx = int(np.argmax(probs))
        return CLASSES[idx], float(probs[idx]), {CLASSES[i]: float(probs[i]) for i in range(len(CLASSES))}


def get_glyph_net() -> Optional[JianpuGlyphNet]:
    """懒加载全局单例；若权重文件尚未生成则返回 None，不影响主流程安全降级。"""
    global _SINGLETON, _SINGLETON_TRIED
    if not _SINGLETON_TRIED:
        _SINGLETON_TRIED = True
        if os.path.isfile(_DEFAULT_WEIGHTS):
            try:
                _SINGLETON = JianpuGlyphNet(_DEFAULT_WEIGHTS)
            except Exception:
                _SINGLETON = None
    return _SINGLETON
