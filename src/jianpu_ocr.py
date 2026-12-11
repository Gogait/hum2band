"""PDF 拆页 + 五线谱/简谱自动判别 + CV 精分割简谱图片 OCR（运行在 .venv-omr 内）

核心架构（针对真实印刷/拍照简谱彻底重写）：
  1. 用 RapidOCR 全页扫描提取页眉元信息（曲名、1=X 调号、♩=速度、拍号）并定位所有中文歌词框；
  2. 用 OpenCV 竖直小节线 `|` 精确定位每一行乐符的 Y 区间，并屏蔽页眉、页码与中文歌词；
  3. 逐行精确剥离：
       - 小节线 `|`（精确 x 位置）
       - 减时线 `_` / `__`（形态学水平开运算按层提取完整横线区间）
       - 连音弧线（上方宽弧，单独记录用于同音延音判断，避免误认成高音点）
       - 行内变拍号（如竖排 `2/4`、`4/4` 分数记号，避免误认成音符）
  4. 对核心音符带做连通域精分割（零漏音！），把每个孤立数字裁成干净白底图块，
     送 RapidOCR 纯识别模式（use_det=False）逐一分类 `0..7`；
  5. 结合每数字精确像素框匹配减时线层数、上方高音点、下方低音点、右侧附点与延音线 `-`。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DPI = 300
MAX_SIDE = 4200

# ---------------------------------------------------------------- 小节线 / 跳房子记号工具
_BAR_TOKENS = ("|", "||", "|:", ":|", ":||:")
_ENDING_TOK_RE = re.compile(r"^\[(\d+)\.\]?$")


def _bar_flags(tok: str) -> tuple[bool, bool, bool]:
    """把小节线记号还原为 (左侧有反复冒号点, 右侧有反复冒号点, 是否双竖线)。"""
    t = (tok or "|").strip()
    if t not in _BAR_TOKENS:
        t = "|"
    return t.startswith(":"), t.endswith(":"), "||" in t


def _bar_token_from_flags(left: bool, right: bool, double: bool) -> str:
    """由几何特征生成解析器支持的小节线记号（`|` / `||` / `|:` / `:|` / `:||:`）。"""
    if left and right:
        return ":||:"
    if left:
        return ":|"
    if right:
        return "|:"
    if double:
        return "||"
    return "|"


def _merge_bar_tokens(a: str, b: str) -> str:
    """把同一处紧邻的两条小节线记号合并为一条（如 `:|` + `|:` → `:||:`）。"""
    la, ra, da = _bar_flags(a)
    lb, rb, db = _bar_flags(b)
    return _bar_token_from_flags(la or lb, ra or rb, da or db)


# ---------------------------------------------------------------- PDF 拆页

def _parse_pages(spec: str, total: int) -> list[int]:
    spec = (spec or "all").strip().lower()
    if spec in ("", "all", "*", "全部"):
        return list(range(total))
    out: list[int] = []
    for chunk in spec.replace("，", ",").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            a, _, b = chunk.partition("-")
            try:
                lo = int(a) if a.strip() else 1
                hi = int(b) if b.strip() else total
            except ValueError:
                continue
            for n in range(lo, hi + 1):
                if 1 <= n <= total and (n - 1) not in out:
                    out.append(n - 1)
        else:
            try:
                n = int(chunk)
            except ValueError:
                continue
            if 1 <= n <= total and (n - 1) not in out:
                out.append(n - 1)
    return sorted(out) or list(range(total))


def cmd_pdf_pages(pdf: str, outdir: str, pages: str, count_only: bool, prefix: str) -> int:
    import fitz

    with fitz.open(pdf) as doc:
        total = doc.page_count
        if count_only:
            print(total)
            return 0
        if total == 0:
            print("PDF 没有页面", file=sys.stderr)
            return 2

        os.makedirs(outdir or ".", exist_ok=True)
        zoom = DPI / 72.0
        for i in _parse_pages(pages, total):
            page = doc[i]
            rect = page.rect
            z = zoom
            if max(rect.width, rect.height) * z > MAX_SIDE:
                z = MAX_SIDE / max(rect.width, rect.height)
            pix = page.get_pixmap(matrix=fitz.Matrix(z, z), alpha=False)
            out_path = os.path.join(outdir, f"{prefix}_p{i + 1:02d}.png")
            pix.save(out_path)
            print(out_path)
    return 0


# ---------------------------------------------------------------- 五线谱 vs 简谱判别

def _imread_unicode(path: str):
    import cv2
    import numpy as np

    data = np.fromfile(path, dtype=np.uint8)
    if data.size == 0:
        raise RuntimeError(f"无法读取空图片：{path}")
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError(f"无法读取图片：{path}")
    return img


def detect_score_type(path: str) -> dict:
    """用 5 条等距长水平线检测五线谱。"""
    import cv2

    img = _imread_unicode(path)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    h, w = gray.shape
    scale = min(1.0, 1400.0 / max(w, 1))
    if scale < 1.0:
        gray = cv2.resize(gray, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
        h, w = gray.shape

    bw = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 25, 12
    )
    k_len = max(35, int(w * 0.12))
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (k_len, 1))
    horiz = cv2.morphologyEx(bw, cv2.MORPH_OPEN, kernel)
    row_cov = horiz.mean(axis=1) / 255.0

    ys: list[float] = []
    in_line = False
    start = 0
    for y in range(h):
        if row_cov[y] > 0.22:
            if not in_line:
                in_line = True
                start = y
        elif in_line:
            in_line = False
            if y - start <= max(8, int(h * 0.012)):
                ys.append((start + y - 1) * 0.5)
    if in_line and h - start <= max(8, int(h * 0.012)):
        ys.append((start + h - 1) * 0.5)

    staff_groups = 0
    i = 0
    while i + 4 < len(ys):
        gaps = [ys[i + k + 1] - ys[i + k] for k in range(4)]
        mean_g = sum(gaps) / 4.0
        if 4.0 <= mean_g <= max(38.0, h * 0.045):
            if all(abs(g - mean_g) <= max(2.2, mean_g * 0.28) for g in gaps):
                staff_groups += 1
                i += 5
                continue
        i += 1

    kind = "staff" if staff_groups >= 1 else "jianpu"
    return {"kind": kind, "staff_groups": staff_groups, "horiz_lines": len(ys)}


# ---------------------------------------------------------------- 简谱图片 CV + OCR 识别

_KEY_HDR_RE = re.compile(r"1\s*[=＝]\s*([#b♯♭]?[A-Ga-g][#b♯♭]?m?)")
_METER_HDR_RE = re.compile(r"(?<!\d)([2346])\s*[/|｜\\]\s*([48])(?!\d)")
# RapidOCR 常把竖排印刷拍号 3/4、4/4、2/4、6/8 读作 314 / 414 / 214 / 618 / 3-4
_METER_STACK_RE = re.compile(r"^\s*([2346])\s*[1lI\-—]\s*([48])\s*$")
_TEMPO_HDR_RE = re.compile(r"(?:[♩♪Jj]|BPM)?\s*[=＝]\s*(\d{2,3})(?!\d)")
_CREDIT_HDR_RE = re.compile(r"(?:作词|填词|词曲|作曲|编曲|编配|演唱|原唱|制谱|记谱|打谱|译配|[词曲]\s*[:：])")

_CHAR_TO_DIGIT = {
    "0": "0", "O": "0", "o": "0", "D": "0", "Q": "0",
    "1": "1", "l": "1", "I": "1", "i": "1", "|": "1", "j": "1",
    "2": "2", "Z": "2", "z": "2", "ż": "2",
    "3": "3", "B": "3",
    "4": "4", "A": "4",
    "5": "5", "S": "5", "s": "5",
    "6": "6", "G": "6",
    "7": "7", "T": "7",
}


def _normalize_key(raw: str) -> str:
    k = raw.strip().replace("♯", "#").replace("♭", "b")
    if not k:
        return "C"
    if len(k) >= 2 and k[0] in ("#", "b"):
        return k[0] + k[1].upper() + k[2:].lower()
    return k[0].upper() + k[1:].lower()


def _clean_bgr_for_music(img_bgr, top_skip_ratio: float = 0.08):
    """清除正文区域内的彩色批注（如红字和弦级数 I/IV/V/#IV/II大、红花括号 {、蓝笔标记等），
    先做纸张白平衡归一化以免疫暖黄拍照底色，再用色度门控扩张仅清除彩边、绝不误伤相邻黑墨音符。
    """
    import cv2
    import numpy as np

    if img_bgr is None or img_bgr.ndim != 3:
        return img_bgr
    H, _W = img_bgr.shape[:2]
    y_cut = max(0, int(H * top_skip_ratio))
    body = img_bgr[y_cut:, :]
    if body.size == 0:
        return img_bgr
    # 用 85 分位纸面背景做通道白平衡（兼容暖黄/偏青拍照纸张）
    samp = body[::max(1, body.shape[0] // 80), ::max(1, body.shape[1] // 80)].reshape(-1, 3)
    bg = np.percentile(samp, 85, axis=0).astype(np.float32)
    bg = np.maximum(bg, 80.0)
    b = body[:, :, 0].astype(np.float32) * (255.0 / bg[0])
    g = body[:, :, 1].astype(np.float32) * (255.0 / bg[1])
    r = body[:, :, 2].astype(np.float32) * (255.0 / bg[2])
    max_c = np.maximum(np.maximum(r, g), b)
    min_c = np.minimum(np.minimum(r, g), b)
    chroma = max_c - min_c
    # 强彩色批注核心：色差 >= 42、饱和比 >= 0.24、且明显深于纯白纸面
    core = (chroma >= 42.0) & ((chroma / np.maximum(max_c, 1.0)) >= 0.24) & (min_c < 205.0)
    n_core = int(core.sum())
    if n_core < 25 or n_core > int(body.shape[0] * body.shape[1] * 0.14):
        return img_bgr
    # 仅向外扩张 1~2px 到仍带色度的抗锯齿边缘，不侵蚀纯黑/纯灰印刷乐符
    dil = cv2.dilate(core.astype(np.uint8) * 255, np.ones((3, 3), np.uint8), iterations=1) > 0
    cmask = core | (dil & (chroma >= 18.0))
    out = img_bgr.copy()
    out[y_cut:, :][cmask] = (255, 255, 255)
    return out


def _make_ink(gray):
    """稳健二值化：抗拍摄阴影、灰度渐变与浅灰水印，同时保留细减时线与小圆点。"""
    import cv2
    import numpy as np

    # 局部背景估计（大核闭运算去除前景墨迹）→ 归一化光照
    bg = cv2.morphologyEx(gray, cv2.MORPH_CLOSE,
                          cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (31, 31)))
    diff = cv2.subtract(bg, gray)
    # Otsu on illumination-corrected foreground
    otsu_val, _bin_otsu = cv2.threshold(diff, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    # 若页面存在清晰深黑印刷字（高分位 diff >= 150），适度抬高下限滤除浅灰水印与底部截图标注
    strong = diff[diff >= 35]
    if strong.size >= 500 and float(np.percentile(strong, 95)) >= 150.0:
        thr = max(46, int(otsu_val * 0.94))
    else:
        thr = max(28, int(otsu_val * 0.88))
    _, ink = cv2.threshold(diff, thr, 255, cv2.THRESH_BINARY)
    return ink


def _estimate_page_skew(gray) -> float:
    """稳健估计整页拍照/扫描倾斜角（度，范围 -5°..+5°）：用水平投影方差极大化，~15ms 极速。"""
    import cv2
    import numpy as np

    h, w = gray.shape[:2]
    scale = min(1.0, 900.0 / max(w, h, 1))
    small = cv2.resize(gray, (max(40, int(w * scale)), max(40, int(h * scale))),
                       interpolation=cv2.INTER_AREA) if scale < 1.0 else gray
    ink = _make_ink(small)
    sh, sw = ink.shape
    # 先粗搜 [-5.0, +5.0] 步长 0.5°，再精搜 ±0.6° 步长 0.1°
    def _score_angle(deg: float) -> float:
        if abs(deg) < 1e-4:
            rot = ink
        else:
            M = cv2.getRotationMatrix2D((sw * 0.5, sh * 0.5), deg, 1.0)
            rot = cv2.warpAffine(ink, M, (sw, sh), flags=cv2.INTER_NEAREST, borderValue=0)
        proj = rot.sum(axis=1).astype(np.float64)
        # 水平乐符行与减时线严格水平时，行投影方差与一阶差分平方和达到峰值
        diff_term = 0.5 * float(np.mean(np.diff(proj) ** 2)) if proj.size >= 2 else 0.0
        return float(np.var(proj)) + diff_term

    best_deg = 0.0
    best_sc = _score_angle(0.0)
    for step_i in range(-10, 11):
        d = step_i * 0.5
        if abs(d) < 1e-4:
            continue
        sc = _score_angle(d)
        if sc > best_sc:
            best_sc = sc
            best_deg = d
    # 细搜 ±0.5°（步长 0.1°）
    center = best_deg
    for step_i in range(-5, 6):
        if step_i == 0:
            continue
        d = round(center + step_i * 0.1, 2)
        if abs(d) > 5.5:
            continue
        sc = _score_angle(d)
        if sc > best_sc:
            best_sc = sc
            best_deg = d
    return best_deg


def _deskew_image(img):
    """若整页倾斜 >= 0.20°，自动水平纠偏（白色背景填充），彻底避免倾斜导致的小节线丢失、减时线断裂与高低音点错位！"""
    import cv2

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    deg = _estimate_page_skew(gray)
    if abs(deg) < 0.20:
        return img, gray, 0.0
    h, w = img.shape[:2]
    M = cv2.getRotationMatrix2D((w * 0.5, h * 0.5), deg, 1.0)
    rot_img = cv2.warpAffine(img, M, (w, h), flags=cv2.INTER_CUBIC,
                             borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255))
    rot_gray = cv2.cvtColor(rot_img, cv2.COLOR_BGR2GRAY)
    return rot_img, rot_gray, deg


def _count_holes(bin_mask) -> int:
    """统计二值连通分量内部封闭孔洞数（`1/2/3/5/7` 为 0，`♯/♭/♮` 在清晰与轻度模糊下均为 >=1）。"""
    import cv2
    import numpy as np

    m = (bin_mask > 0).astype(np.uint8) * 255
    if m.shape[0] < 4 or m.shape[1] < 3:
        return 0
    padded = cv2.copyMakeBorder(m, 2, 2, 2, 2, cv2.BORDER_CONSTANT, value=0)
    _cnts, hier = cv2.findContours(padded, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if hier is None:
        return 0
    return sum(1 for h_row in hier[0] if int(h_row[3]) >= 0)


def _rec_crop_raw(gray, x0: int, y0: int, x1: int, y1: int,
                  comp_mask, rec_engine, target_h: int = 44) -> tuple[str, float]:
    """用干净白底放大图块跑 RapidOCR 单行识别，返回原始字符串与置信度（不强制转数字）。"""
    import cv2
    import numpy as np

    h = y1 - y0
    w = x1 - x0
    if h <= 2 or w <= 1:
        return "", 0.0

    def _run_once(patch_in, th: int, pad_y: int) -> tuple[str, float]:
        scale = th / max(h, 1)
        nw = max(10, int(round(w * scale)))
        resized = cv2.resize(patch_in, (nw, th), interpolation=cv2.INTER_CUBIC)
        pad_x = max(18, (th - nw) // 2 + 12)
        canvas = np.full((th + 2 * pad_y, nw + 2 * pad_x), 255, dtype=np.uint8)
        canvas[pad_y:pad_y + th, pad_x:pad_x + nw] = resized
        res = rec_engine(cv2.cvtColor(canvas, cv2.COLOR_GRAY2BGR))
        txts = getattr(res, "txts", None)
        scores = getattr(res, "scores", None)
        if not txts:
            return "", 0.0
        return str(txts[0]).strip(), (float(scores[0]) if scores else 0.5)

    dil = cv2.dilate(comp_mask, np.ones((3, 3), np.uint8), iterations=1)
    patch_g = gray[y0:y1, x0:x1].copy()
    patch = np.where(dil > 0, patch_g, 255).astype(np.uint8)
    lo_v = int(np.min(patch))
    if lo_v < 200:
        patch = np.clip((patch.astype(np.float32) - lo_v) * (255.0 / max(1, 240 - lo_v)), 0, 255).astype(np.uint8)

    raw1, sc1 = _run_once(patch, target_h, 14)
    if raw1 and sc1 >= 0.58:
        return raw1, sc1
    clean_bin = np.where(comp_mask > 0, 20, 255).astype(np.uint8)
    raw2, sc2 = _run_once(clean_bin, target_h + 4, 16)
    if raw2 and (not raw1 or sc2 > sc1 + 0.05):
        return raw2, sc2
    return raw1, sc1


def _classify_accidental_comp(gray, x0: int, y0: int, x1: int, y1: int,
                              comp_mask, rec_engine,
                              elevated: bool, small: bool, tight_gap: bool) -> tuple[str | None, str, float]:
    """融合 RapidOCR 原始字符 + 四角突刺/左右竖干/封闭孔洞几何拓扑，精准识别 ♯('#') / ♭('b') / ♮('=')。

    返回 (acc_kind, raw_ocr_txt, raw_ocr_sc)；若不是变音记号则 acc_kind 为 None。
    核心几何不变量（实测在 Bravura/印刷/上标/倾斜模糊拍照下均高度线性可分）：
      - ♭ (flat):    左竖干贯通全高 [0.00, 1.00]，右上角完全留空 (tr≈0, ry0>=0.28)，左下有腹环；
      - ♮ (natural): 左竖干偏上 [0.00, <=0.86]，右竖干偏下 [>=0.10, 1.00]，呈对角反对称 (tl>tr 且 br>bl)，极纤细 (ar<=0.58)；
      - ♯ (sharp):   四角均有出头笔画 (或右上/左下斜杠突出)，双竖双横带中孔，OCR 常直接出 '#' / '♯' / '井'。
    """
    import cv2
    import numpy as np

    m = (comp_mask > 0).astype(np.uint8)
    mh, mw = m.shape
    if mh < 5 or mw < 3:
        return None, "", 0.0
    ar = mw / max(mh, 1)
    if ar > 1.25 or ar < 0.14:
        return None, "", 0.0

    raw, rsc = _rec_crop_raw(gray, x0, y0, x1, y1, comp_mask, rec_engine)

    # 融合离线简谱字形神经网络（JianpuGlyphNet，<0.05ms）：同时强化模糊 ♯/♭/♮ 召回并阻断真数字误判！
    nn_cls, nn_prob, nn_probs = "", 0.0, {}
    try:
        from jianpu_glyph_clf import get_glyph_net
        gnet = get_glyph_net()
        if gnet is not None:
            dil_a = cv2.dilate((m > 0).astype(np.uint8) * 255, np.ones((3, 3), np.uint8), iterations=1)
            pg_a = np.where(dil_a > 0, gray[y0:y1, x0:x1], 255).astype(np.uint8)
            nn_cls, nn_prob, nn_probs = gnet.predict(pg_a, comp_mask)
    except Exception:
        pass

    # 正常基线对齐、全高且高置信的数字 `0..7` 绝不误判为变音记号
    is_crisp_digit = (len(raw) == 1 and raw in "01234567" and rsc >= 0.88)
    if is_crisp_digit and not elevated and not small:
        return None, raw, rsc
    if (nn_cls in "01234567" and nn_prob >= 0.94
            and (nn_probs.get("#", 0.0) + nn_probs.get("b", 0.0) + nn_probs.get("=", 0.0)) < 0.04
            and not any(ch in raw for ch in ("#", "♯", "b", "♭", "♮"))):
        return None, raw, rsc

    holes = _count_holes(m)
    t_h = max(2, mh * 27 // 100)
    l_w = max(1, mw * 42 // 100)
    tl = float(m[:t_h, :l_w].mean())
    tr = float(m[:t_h, mw - l_w:].mean())
    bl = float(m[mh - t_h:, :l_w].mean())
    br = float(m[mh - t_h:, mw - l_w:].mean())

    ls = np.where(m[:, :max(1, mw * 35 // 100)].any(axis=1))[0]
    rs = np.where(m[:, mw - max(1, mw * 35 // 100):].any(axis=1))[0]
    ly0, ly1 = (float(ls[0]) / mh, float(ls[-1] + 1) / mh) if ls.size else (1.0, 0.0)
    ry0, ry1 = (float(rs[0]) / mh, float(rs[-1] + 1) / mh) if rs.size else (1.0, 0.0)
    l_span = ly1 - ly0
    r_span = ry1 - ry0

    is_flat_geom = (
        0.22 <= ar <= 0.72
        and ly0 <= 0.16 and ly1 >= 0.85
        and ry0 >= 0.26 and ry1 <= 0.92
        and tr <= 0.20 and bl >= 0.32
    )
    is_nat_geom = (
        0.16 <= ar <= 0.62
        and ly0 <= 0.16 and ly1 <= 0.88
        and ry0 >= 0.10 and ry1 >= 0.86
        and (tl >= tr + 0.08 or br >= bl + 0.08)
        and (tl > tr and br > bl)
    )
    is_sharp_geom = (
        0.28 <= ar <= 0.95
        and l_span >= 0.62 and r_span >= 0.62
        and min(tl, tr, bl, br) >= 0.10
        and max(tr, bl) >= 0.35
        and holes >= 1
        and not (len(raw) == 1 and raw in "01234567" and rsc >= 0.55)
    )

    # 1) 强 OCR 变音符号命中（即使基线未抬高，如 Word/ASCII 字体 `#4` / `b7` 紧贴数字左侧）
    if any(ch in raw for ch in ("#", "♯")) and rsc >= 0.35:
        return "#", raw, rsc
    if any(ch in raw for ch in ("井", "艹", "开")) and (elevated or small or tight_gap):
        return "#", raw, rsc
    if any(ch in raw for ch in ("b", "♭")) and rsc >= 0.38 and (tight_gap or elevated or small):
        return "b", raw, rsc
    if "♮" in raw:
        return "=", raw, rsc

    # 1.5) 神经网络高置信变音命中（抢救阴影/低分辨率中孔洞闭合或 RapidOCR 漏读的 ♯/♭/♮！）
    if nn_cls in ("#", "b", "=") and nn_prob >= 0.82 and (elevated or small or tight_gap) and not is_crisp_digit:
        return nn_cls, raw, max(rsc, nn_prob)

    # 2) RapidOCR 常把印刷 ♮ 认成 '日'/'中'/'口'/'h'/'H'/'n'，把模糊 ♭ 认成 'h'/'6'，把模糊 ♯ 认成 'H'/'井'/'共'
    amb_nat_ocr = raw in ("日", "中", "口", "h", "H", "n", "N", "目", "田", "共", "4", "1", "I", "l", "|", "")
    if (elevated or small or (tight_gap and ar <= 0.56)) and (amb_nat_ocr or rsc < 0.86):
        if is_flat_geom and (not is_crisp_digit or (small and elevated)):
            return "b", raw, rsc
        if is_nat_geom and (not is_crisp_digit or (small and elevated)):
            return "=", raw, rsc
        if is_sharp_geom and (not is_crisp_digit or (small and elevated)):
            return "#", raw, rsc

    # 3) 针对紧贴数字左侧且明显抬高/偏小的 ♮ 模糊退化（极端模糊时顶部/底部小钩略弱，但 OCR 出 日/中/口 且带孔极瘦）
    if (elevated or small) and tight_gap and ar <= 0.48 and raw in ("日", "中", "口", "目"):
        if holes >= 1 or (ly1 <= 0.92 and ry0 >= 0.08):
            return "=", raw, rsc

    return None, raw, rsc


def _classify_digit_crop(gray, ink, x0: int, y0: int, x1: int, y1: int,
                         comp_mask, rec_engine) -> tuple[str | None, float]:
    """把孤立数字分量裁成干净白底放大图，融合 RapidOCR + 离线简谱字形神经网络（JianpuGlyphNet）双分类器，返回 (digit, score)。"""
    import cv2
    import numpy as np

    h = y1 - y0
    w = x1 - x0
    if h <= 2 or w <= 1:
        return None, 0.0

    def _run_rec(patch_in, target_h: int = 44, pad_y: int = 14) -> tuple[str | None, float, str]:
        scale = target_h / max(h, 1)
        nw = max(10, int(round(w * scale)))
        resized = cv2.resize(patch_in, (nw, target_h), interpolation=cv2.INTER_CUBIC)
        pad_x = max(18, (target_h - nw) // 2 + 12)
        canvas = np.full((target_h + 2 * pad_y, nw + 2 * pad_x), 255, dtype=np.uint8)
        canvas[pad_y:pad_y + target_h, pad_x:pad_x + nw] = resized
        bgr = cv2.cvtColor(canvas, cv2.COLOR_GRAY2BGR)
        res = rec_engine(bgr)
        txts = getattr(res, "txts", None)
        scores = getattr(res, "scores", None)
        if not txts:
            return None, 0.0, ""
        raw = str(txts[0]).strip()
        sc = float(scores[0]) if scores else 0.5
        for ch in raw:
            if ch in "01234567":
                return ch, sc, raw
        for ch in raw:
            if ch in _CHAR_TO_DIGIT:
                return _CHAR_TO_DIGIT[ch], sc * 0.85, raw
        return None, 0.0, raw

    # 用干净白底 + 原灰度墨迹（仅保留当前连通分量及 1px 抗锯齿边缘）
    dil = cv2.dilate(comp_mask, np.ones((3, 3), np.uint8), iterations=1)
    patch_g = gray[y0:y1, x0:x1].copy()
    patch = np.where(dil > 0, patch_g, 255).astype(np.uint8)
    lo_v = int(np.min(patch))
    if lo_v < 200:
        patch = np.clip((patch.astype(np.float32) - lo_v) * (255.0 / max(1, 240 - lo_v)), 0, 255).astype(np.uint8)

    # 离线神经网络极速推理（<0.05ms）：与 RapidOCR 构成双引擎融合（显著改善淡印/低分辨率数字并拒收圆括号/噪声）
    nn_cls, nn_prob, nn_probs = "", 0.0, {}
    try:
        from jianpu_glyph_clf import get_glyph_net
        gnet = get_glyph_net()
        if gnet is not None:
            nn_cls, nn_prob, nn_probs = gnet.predict(patch, comp_mask)
    except Exception:
        pass

    d1, sc1, raw1 = _run_rec(patch, target_h=44, pad_y=14)
    d_best, sc_best, raw_any = d1, sc1, raw1

    if d1 is None or sc1 < 0.62:
        # 二次重试：纯二值清晰掩码（解决原图轻微模糊或邻近墨迹干扰导致的漏音/错音）
        clean_bin = np.where(comp_mask > 0, 20, 255).astype(np.uint8)
        d2, sc2, raw2 = _run_rec(clean_bin, target_h=48, pad_y=16)
        raw_any = raw1 or raw2 or ""
        if d2 is not None and (d1 is None or sc2 > sc1 + 0.05):
            d_best, sc_best = d2, sc2

    # 融合判决：
    # 1) 若神经网络高置信判定为非数字（圆括号/噪声/变音记号）且 RapidOCR 未高置信命中，则果断拒收！
    if nn_cls == "other" and nn_prob >= 0.86 and (d_best is None or sc_best < 0.82):
        return None, 0.0
    if nn_cls in ("#", "b", "=") and nn_prob >= 0.86 and (d_best is None or sc_best < 0.78):
        return None, 0.0

    # 2) RapidOCR 命中与神经网络校验/纠偏
    if d_best is not None:
        if nn_cls == d_best:
            return d_best, max(sc_best, min(0.99, (sc_best + nn_prob) * 0.5 + 0.05))
        if nn_cls in "01234567":
            # 神经网络极高置信（>=0.93）且 RapidOCR 偏低置信或误把模糊圆字读成 '1' 时，采用神经网络结果
            if (nn_prob >= 0.93 and sc_best < 0.88) or (d_best == "1" and sc_best < 0.94 and nn_prob >= 0.88):
                return nn_cls, nn_prob
        return d_best, sc_best

    # 3) RapidOCR 完全漏读（淡印/阴影/极小字号）时由神经网络抢救
    if nn_cls in "01234567" and nn_prob >= 0.72:
        return nn_cls, nn_prob

    # 4) 极窄垂直笔画兜底：仅当无封闭孔洞、OCR 与神经网络均未判定为变音/括号时才兜底为 1！
    if w / max(h, 1) <= 0.45:
        if any(ch in raw_any for ch in ("#", "♯", "b", "♭", "♮", "井", "日", "中", "口", "(", ")", "（", "）", "[", "]", "{", "}")):
            return None, 0.0
        if nn_cls in ("other", "#", "b", "=") and nn_prob >= 0.55:
            return None, 0.0
        if nn_probs and nn_probs.get("1", 0.0) < 0.20 and nn_prob >= 0.65:
            return None, 0.0
        if _count_holes(comp_mask) > 0:
            return None, 0.0
        return "1", 0.52
    return None, 0.0


def _find_music_rows(ink, header_bottom: int, lyric_boxes: list[tuple[int, int, int, int]]):
    """通过竖直小节线 `|` 定位所有乐符行；无小节线时回退水平墨迹投影。"""
    import cv2
    import numpy as np

    H, W = ink.shape
    work = ink.copy()
    # 屏蔽页眉与底部页码
    if header_bottom > 0:
        work[:header_bottom, :] = 0
    work[int(H * 0.965):, :] = 0
    # 屏蔽中文歌词区域（严禁向下越界裁切，避免乐符行上方文字/速度记号削掉小节线顶端）
    for lx0, ly0, lx1, ly1 in lyric_boxes:
        if ly1 > ly0 + 2:
            work[max(0, ly0 - 1):min(H, ly1 - 1), max(0, lx0 - 1):min(W, lx1 + 1)] = 0

    num, labels, stats, _ = cv2.connectedComponentsWithStats(work, connectivity=8)
    min_bh = max(15, int(H * 0.015))
    max_bh = max(48, int(H * 0.065))

    bar_cands: list[tuple[int, int, int, int, int]] = []  # (x0, y0, x1, y1, comp_id)
    for i in range(1, num):
        x = int(stats[i, cv2.CC_STAT_LEFT])
        y = int(stats[i, cv2.CC_STAT_TOP])
        w = int(stats[i, cv2.CC_STAT_WIDTH])
        h = int(stats[i, cv2.CC_STAT_HEIGHT])
        area = int(stats[i, cv2.CC_STAT_AREA])
        if not (min_bh <= h <= max_bh):
            continue
        if w > max(7, int(h * 0.28)):
            continue
        if x < 6 or x + w > W - 6:
            continue
        # 检验是否真正竖直贯通单线（兼容微倾/抗锯齿小节线，彻底排除数字 1 与带孔/双竖干的 ♮/♭/♯！）
        sub = (labels[y:y + h, x:x + w] == i)
        row_has = (sub.any(axis=1)).mean()
        col_mean_w = float(sub.sum(axis=1).mean())
        col_p90_w = float(np.percentile(sub.sum(axis=1), 90))
        if not (row_has >= 0.86 and col_mean_w <= max(4.2, h * 0.16)
                and col_p90_w <= max(5.5, h * 0.24)
                and area / max(1, w * h) >= 0.34):
            continue
        # 真实小节线绝无封闭孔洞（♮/♭/♯ 均有内孔），且极窄单竖线每行只有 1 段水平笔画、上下端中心不左右错位
        if _count_holes(sub) > 0:
            continue
        if w >= 4:
            sub_u8 = sub.astype(np.uint8)
            # 统计每行 0->1 跃变次数（单竖线≈1.0，♮/♯ 双竖干区为 2）
            runs_per_row = (np.diff(np.pad(sub_u8, ((0, 0), (1, 0)), constant_values=0), axis=1) == 1).sum(axis=1)
            if float(runs_per_row.mean()) > 1.18:
                continue
            q_h = max(2, h // 4)
            t_xs = np.where(sub[:q_h, :])[1]
            b_xs = np.where(sub[h - q_h:, :])[1]
            if t_xs.size and b_xs.size and abs(float(t_xs.mean()) - float(b_xs.mean())) >= max(2.2, w * 0.34):
                continue
        bar_cands.append((x, y, x + w, y + h, i))

    # Stage A：先用纯净小节线按 y 中心聚类成乐符行，彻底避免曲名汉字竖笔或数字 `1` 凭空造出假行！
    bar_cands.sort(key=lambda b: (b[1] + b[3]) * 0.5)
    clusters: list[list[tuple[int, int, int, int, int]]] = []
    for b in bar_cands:
        cy = (b[1] + b[3]) * 0.5
        if not clusters:
            clusters.append([b])
            continue
        prev_cy = sum((p[1] + p[3]) * 0.5 for p in clusters[-1]) / len(clusters[-1])
        prev_h = sum((p[3] - p[1]) for p in clusters[-1]) / len(clusters[-1])
        if abs(cy - prev_cy) <= max(12.0, prev_h * 0.55):
            clusters[-1].append(b)
        else:
            clusters.append([b])

    rows = []
    for cl in clusters:
        # 同一行内剔除显著短于真实小节线的残余细竖字符（如糊化的 ♮/1 高度仅为真小节线 55~65%）
        hs_cl = sorted(b[3] - b[1] for b in cl)
        tall_h = hs_cl[min(len(hs_cl) - 1, int(len(hs_cl) * 0.75))]
        cl = [b for b in cl if (b[3] - b[1]) >= tall_h * 0.74]
        cl.sort(key=lambda b: b[0])
        # 合并紧贴的双竖线 || / |: / :|
        merged_bars = []
        for b in cl:
            if merged_bars and b[0] - merged_bars[-1][2] <= 11:
                p = merged_bars[-1]
                merged_bars[-1] = (p[0], min(p[1], b[1]), max(p[2], b[2]), max(p[3], b[3]))
            else:
                merged_bars.append((b[0], b[1], b[2], b[3]))
        if len(merged_bars) >= 2:
            y0s = sorted(b[1] for b in merged_bars)
            y1s = sorted(b[3] for b in merged_bars)
            ry0 = y0s[len(y0s) // 2]
            ry1 = y1s[len(y1s) // 2]
            rbh = max(12, ry1 - ry0)
            span_w = merged_bars[-1][2] - merged_bars[0][0]
            max_gap = max(merged_bars[k + 1][0] - merged_bars[k][2] for k in range(len(merged_bars) - 1))
            # 真实乐符行小节线必须跨度宽阔且存在真实小节间距（页眉区严格 >=26% 页宽过滤曲名竖笔，正文末行容许 2 小节短行 >=12% 页宽！）
            min_span = W * (0.26 if ry0 < H * 0.16 else 0.12)
            min_gap = max(60, int(rbh * 2.0)) if ry0 < H * 0.16 else max(62, int(rbh * 2.1))
            if span_w >= min_span and max_gap >= min_gap:
                rows.append({"y0": ry0, "y1": ry1, "bars": merged_bars})

    if rows:
        # 全页行高一致性过滤：剔除极矮的歌词竖笔/跳房子误检伪行（高度 < 主体行高 62%）
        if len(rows) >= 3:
            r_hs = sorted(r["y1"] - r["y0"] for r in rows)
            page_bh = r_hs[min(len(r_hs) - 1, int(len(r_hs) * 0.65))]
            rows = [r for r in rows if (r["y1"] - r["y0"]) >= max(15, page_bh * 0.62)]

        # Stage B：逐行精确抢救被跨小节连音弧/跳房子框轻微粘连顶端的小节线，以及行尾粗终结双竖线 `||` / `:|`！
        # 严格对齐该行已确认的 [ry0, ry1] 通高区间（数字 `1` 永远够不到小节线顶底两端），并校验中段左右留白，零误检！
        for r in rows:
            ry0, ry1 = int(r["y0"]), int(r["y1"])
            rbh = max(14, ry1 - ry0)
            sy0_b = max(0, ry0 - 3)
            sy1_b = min(H, ry1 + 3)
            band = work[sy0_b:sy1_b, :]
            k_v = max(12, int(round(rbh * 0.82)))
            if band.shape[0] < k_v:
                continue
            vo = cv2.morphologyEx(band, cv2.MORPH_OPEN,
                                  cv2.getStructuringElement(cv2.MORPH_RECT, (1, k_v)))
            n_vo, _lvo, st_vo, _ = cv2.connectedComponentsWithStats(vo, connectivity=8)
            added = False
            mid_a = max(0, (ry0 - sy0_b) + int(rbh * 0.22))
            mid_b = min(band.shape[0], (ry1 - sy0_b) - int(rbh * 0.22))
            for vi in range(1, n_vo):
                vx = int(st_vo[vi, cv2.CC_STAT_LEFT])
                vy = int(st_vo[vi, cv2.CC_STAT_TOP]) + sy0_b
                vw = int(st_vo[vi, cv2.CC_STAT_WIDTH])
                vh = int(st_vo[vi, cv2.CC_STAT_HEIGHT])
                varea = int(st_vo[vi, cv2.CC_STAT_AREA])
                # 必须精确贯通整条小节线顶底 [ry0..ry1]：普通细线 vw<=4，或实心粗终结双线 solidity>=0.85 且 vw<=8
                is_thin_bar = (vw <= max(4, int(rbh * 0.14)))
                is_thick_end_bar = (vw <= max(8, int(rbh * 0.26)) and (varea / max(1, vw * vh)) >= 0.85)
                if not (vy <= ry0 + 3 and vy + vh >= ry1 - 3 and (is_thin_bar or is_thick_end_bar)):
                    continue
                if vx < 6 or vx + vw > W - 6:
                    continue
                vcx = vx + vw * 0.5
                # 若紧贴已有小节线（<= 12px），扩展合并成双线盒（确保终结粗线也被小节线擦除而非漏成幽灵 `1`！）
                near_idx = -1
                for bi_e, be in enumerate(r["bars"]):
                    if abs((be[0] + be[2]) * 0.5 - vcx) <= 13.0:
                        near_idx = bi_e
                        break
                if near_idx >= 0:
                    be = r["bars"][near_idx]
                    r["bars"][near_idx] = (min(be[0], vx), min(be[1], ry0), max(be[2], vx + vw), max(be[3], ry1))
                    continue
                # 校验中段左右 2px 留白（真实小节线中段孤立，绝不是粘连减时线的粗体数字 `1`）
                # 但实心粗终结线/反复双竖线旁常紧贴另一个细竖线或冒号点，故粗线放宽留白阈值
                max_den = 0.62 if is_thick_end_bar else 0.22
                if mid_b > mid_a + 3:
                    l_strip = band[mid_a:mid_b, max(0, vx - 2):vx]
                    r_strip = band[mid_a:mid_b, vx + vw:min(W, vx + vw + 2)]
                    l_den = float((l_strip > 0).mean()) if l_strip.size else 0.0
                    r_den = float((r_strip > 0).mean()) if r_strip.size else 0.0
                    if l_den > max_den or r_den > max_den:
                        continue
                r["bars"].append((vx, ry0, vx + vw, ry1))
                added = True
            if added:
                r["bars"].sort(key=lambda b: b[0])
                # 合并 Stage B 新增后紧贴的 `||` 双竖线
                merged_b2 = []
                for b in r["bars"]:
                    if merged_b2 and b[0] - merged_b2[-1][2] <= 11:
                        p = merged_b2[-1]
                        merged_b2[-1] = (p[0], min(p[1], b[1]), max(p[2], b[2]), max(p[3], b[3]))
                    else:
                        merged_b2.append(b)
                r["bars"] = merged_b2
        return rows

    # 兜底（无小节线的极简截图）：按水平墨迹投影切行
    proj = work.sum(axis=1) > 0
    in_seg = False
    st = 0
    for y in range(H):
        if proj[y]:
            if not in_seg:
                in_seg = True
                st = y
        elif in_seg:
            in_seg = False
            if y - st >= 12:
                rows.append({"y0": st, "y1": y, "bars": []})
    if in_seg and H - st >= 12:
        rows.append({"y0": st, "y1": H, "bars": []})
    return rows


def _extract_underlines(row_ink, y_top: int, y_bot: int, bar_h: float):
    """提取减时线横段（兼容轻微弯曲拍照谱 + 高密度十六分双横线），返回 [(ux0, ux1, uy0, uy1, tier)] 与擦除掩码。"""
    import cv2
    import numpy as np

    H, _W = row_ink.shape
    sy0 = max(0, y_top)
    sy1 = min(H, y_bot)
    mask = np.zeros_like(row_ink)
    if sy1 <= sy0 + 2:
        return [], mask

    strip = row_ink[sy0:sy1, :]
    # 先剔除原始墨迹中的孤立紧凑低八度圆点（如 5x5 / 6x5 实心圆点），防止水平开运算削出其“赤道”并误当成假减时线 `_`！
    # 同时完整保留窄单音十六分线（如 6x2 长宽比>=3）与贴近粘连的双层十六分线（宽>7 或 长宽比>1.65）！
    n_sd, lbl_sd, st_sd, _ = cv2.connectedComponentsWithStats(strip, connectivity=8)
    strip_clean = strip.copy()
    dot_max_d = max(7, int(bar_h * 0.25))
    for si_d in range(1, n_sd):
        dw_d = int(st_sd[si_d, cv2.CC_STAT_WIDTH])
        dh_d = int(st_sd[si_d, cv2.CC_STAT_HEIGHT])
        if (dw_d <= dot_max_d and dh_d <= dot_max_d
                and dw_d / max(dh_d, 1) <= 1.65 and dh_d / max(dw_d, 1) <= 1.65):
            dx_d = int(st_sd[si_d, cv2.CC_STAT_LEFT])
            dy_d = int(st_sd[si_d, cv2.CC_STAT_TOP])
            roi_sc = strip_clean[dy_d:dy_d + dh_d, dx_d:dx_d + dw_d]
            roi_sc[lbl_sd[dy_d:dy_d + dh_d, dx_d:dx_d + dw_d] == si_d] = 0

    # 轻微水平 3x1 桥接 1~2px 抗锯齿细断裂（防止低分辨率截图中的十六分第二减时线碎成假低音点 `,`），
    # 最终擦除掩码严格与去点后的 strip_clean 取交集，绝不误伤任何低八度圆点！
    strip_closed = cv2.morphologyEx(strip_clean, cv2.MORPH_CLOSE,
                                    cv2.getStructuringElement(cv2.MORPH_RECT, (3, 1)))
    k_w = max(5, int(bar_h * 0.18))
    horiz = cv2.morphologyEx(strip_closed, cv2.MORPH_OPEN,
                             cv2.getStructuringElement(cv2.MORPH_RECT, (k_w, 1)))
    horiz = cv2.bitwise_and(horiz, strip_clean)
    # 重新连桥小缺口以便连通域归为同一条完整减时线段
    horiz_conn = cv2.morphologyEx(horiz, cv2.MORPH_CLOSE,
                                  cv2.getStructuringElement(cv2.MORPH_RECT, (3, 1)))
    num, lbl, stats, _ = cv2.connectedComponentsWithStats(horiz_conn, connectivity=8)
    raw_segs: list[tuple[int, int, int, int]] = []
    max_single_h = max(6, int(bar_h * 0.26))

    # 先估算本行标准单层减时线厚度 base_h（如 2px），用于精准剥离低分辨率下上下粘连成 4~5px 实心带的双层十六分减时线！
    all_col_spans: list[int] = []
    for i in range(1, num):
        ux = int(stats[i, cv2.CC_STAT_LEFT])
        uy = int(stats[i, cv2.CC_STAT_TOP])
        uw = int(stats[i, cv2.CC_STAT_WIDTH])
        uh = int(stats[i, cv2.CC_STAT_HEIGHT])
        if uw < k_w or uh > max(10, int(bar_h * 0.48)):
            continue
        cs = (lbl[uy:uy + uh, ux:ux + uw] == i)
        for cx_i in range(0, uw, max(1, uw // 24)):
            ys_c = np.where(cs[:, cx_i])[0]
            if ys_c.size:
                all_col_spans.append(int(ys_c[-1] - ys_c[0] + 1))
    base_ul_h = float(np.percentile(all_col_spans, 25)) if all_col_spans else 2.0
    base_ul_h = max(1.8, min(base_ul_h, max(3.0, bar_h * 0.10)))
    fused_thr_h = max(4, int(round(base_ul_h * 1.85)))

    for i in range(1, num):
        ux = int(stats[i, cv2.CC_STAT_LEFT])
        uy = int(stats[i, cv2.CC_STAT_TOP])
        uw = int(stats[i, cv2.CC_STAT_WIDTH])
        uh = int(stats[i, cv2.CC_STAT_HEIGHT])
        if uw < k_w or uh > max(10, int(bar_h * 0.48)):
            continue
        comp_sub = (lbl[uy:uy + uh, ux:ux + uw] == i)
        # 1) 若存在明显波谷（宽 6px+ 双减时线微粘连），按波谷水平切分
        if uh >= max(6, int(bar_h * 0.22)):
            r_sum = comp_sub.sum(axis=1).astype(np.float32)
            cuts = [
                k for k in range(1, uh - 1)
                if r_sum[k] <= r_sum[k - 1] and r_sum[k] <= r_sum[k + 1]
                and r_sum[k] < max(r_sum[k - 1], r_sum[k + 1]) * 0.65
            ]
            if cuts:
                prev = 0
                for ck in cuts + [uh]:
                    if ck > prev:
                        sub_h = ck - prev
                        if sub_h <= max_single_h:
                            raw_segs.append((ux, ux + uw, sy0 + uy + prev, sy0 + uy + ck))
                            mask[sy0 + uy + prev:sy0 + uy + ck, ux:ux + uw] |= (comp_sub[prev:ck, :].astype(np.uint8) * 255)
                    prev = ck + 1
                continue
        # 2) 低分辨率（bar_h~30px）下 16 分双减时线在局部列粘连成 4~5px 实心带（无白缝波谷，单线仅 2px）：
        #    逐列检测显著向下增厚的连续区间（span >= fused_thr_h 且底边下探 >= base_ul_h*1.6），自动拆出第 2 层！
        if uh >= fused_thr_h and uw >= max(5, int(bar_h * 0.18)):
            split_y = max(2, int(round(base_ul_h)))
            split_y = min(split_y, uh - 2)
            thick_cols = np.zeros(uw, dtype=bool)
            for cx_i in range(uw):
                ys_c = np.where(comp_sub[:, cx_i])[0]
                if ys_c.size:
                    c_span = int(ys_c[-1] - ys_c[0] + 1)
                    if c_span >= fused_thr_h and int(ys_c[-1]) >= max(3, int(round(base_ul_h * 1.55))):
                        thick_cols[cx_i] = True
            # 提取宽度 >= 5px 的连续双线区间
            runs: list[tuple[int, int]] = []
            in_r = False
            rs = 0
            min_rw = max(5, int(bar_h * 0.15))
            for cx_i in range(uw):
                if thick_cols[cx_i]:
                    if not in_r:
                        in_r = True
                        rs = cx_i
                elif in_r:
                    in_r = False
                    if cx_i - rs >= min_rw:
                        runs.append((rs, cx_i))
            if in_r and uw - rs >= min_rw:
                runs.append((rs, uw))
            if runs:
                raw_segs.append((ux, ux + uw, sy0 + uy, sy0 + uy + split_y))
                for rx0, rx1 in runs:
                    raw_segs.append((ux + rx0, ux + rx1, sy0 + uy + split_y, sy0 + uy + uh))
                mask[sy0 + uy:sy0 + uy + uh, ux:ux + uw] |= (comp_sub.astype(np.uint8) * 255)
                continue
        if uh <= max_single_h:
            raw_segs.append((ux, ux + uw, sy0 + uy, sy0 + uy + uh))
            mask[sy0 + uy:sy0 + uy + uh, ux:ux + uw] |= (comp_sub.astype(np.uint8) * 255)

    if not raw_segs:
        return [], mask

    # 按 y 中心分减时线层级（行已水平纠偏，同层偏差 <=1.5px，而 30~35px 行高的双十六分减时线层距仅 ~3.0px！
    # 同时加入「同 X 区间纵向分离必分属不同层」硬约束，彻底杜绝把双层十六分线合并成单层八分线！）
    raw_segs.sort(key=lambda s: (s[2] + s[3]) * 0.5)
    tiers: list[float] = []
    tier_segs: list[list[tuple[int, int, int, int]]] = []
    out = []
    tier_tol = max(1.7, min(2.35, bar_h * 0.068))
    for ux0, ux1, uy0, uy1 in raw_segs:
        cy = (uy0 + uy1) * 0.5
        t_idx = None
        for ti, tcy in enumerate(tiers):
            if abs(cy - tcy) <= tier_tol:
                # 若与该层已有线段水平重叠且纵向互不相交，说明必为叠放的下一层减时线（16分/32分），绝不合并！
                stacked = any(
                    min(ux1, px1) - max(ux0, px0) >= 2 and (uy0 >= py1 or py0 >= uy1)
                    for px0, px1, py0, py1 in tier_segs[ti]
                )
                if not stacked:
                    t_idx = ti
                    break
        if t_idx is None:
            t_idx = len(tiers)
            tiers.append(cy)
            tier_segs.append([])
        tier_segs[t_idx].append((ux0, ux1, uy0, uy1))
        out.append((ux0, ux1, uy0, uy1, t_idx))
    mask = cv2.bitwise_and(mask, row_ink)
    return out, mask


def _parse_music_row(gray, ink, row: dict, lyric_boxes: list[tuple[int, int, int, int]],
                     rec_engine) -> tuple[list[str], list[tuple[float, float, float]], list[float]]:
    """对单行简谱做完整 CV 精分割 + 孤立数字识别（准确处理粘连高音点、减时线、变拍号与歌词屏蔽）。"""
    import cv2
    import numpy as np

    H, _W = ink.shape
    ry0, ry1 = row["y0"], row["y1"]
    bar_h = max(16.0, float(ry1 - ry0))
    y_mid = (ry0 + ry1) * 0.5

    # 寻找紧邻本行上方/下方的中文歌词框：
    #   1) 上方歌词（上一行的歌词底部笔画）必须彻底屏蔽，防止误判为本行圆滑线/延长号并吃掉真实高音点！
    #   2) 下方歌词的 RapidOCR 外框上沿常常多留白 4~10px 并盖住双减时线与低音点，
    #      因此绝不能按 l_top 直接截断 win_y1，而应保留充足下延窗口，再按连通分量大小精准只擦汉字不擦低音点！
    above_lyrics = [b for b in lyric_boxes if b[3] <= ry0 + 6 and ry0 - b[3] < max(65, bar_h * 2.2)]
    below_lyrics = [b for b in lyric_boxes if b[1] > ry1 - 8 and b[1] - ry1 < max(90, bar_h * 2.4)]

    # 补充 CV 漏检歌词字符检测：当某行多为四分/二分音符时，单个汉字之间间距较大，RapidOCR 检测框常漏检整行歌词，
    # 若不剥离，汉字顶部横画与点画会落入减时线/低音点窗口，引发大面积假 `_` 与假 `,`！
    # 在未截断的全图 ink[ry1-2 : ry1+1.55*bar_h] 中，用连通域尺寸严格区分完整汉字（高 >= 0.45*bar_h）与细减时线/小圆点。
    cv_lyric_boxes: list[tuple[int, int, int, int]] = []
    scan_y0 = max(0, int(ry1 - 2))
    scan_y1 = min(H, int(ry1 + bar_h * 1.55))
    if scan_y1 - scan_y0 >= max(14, int(bar_h * 0.45)):
        strip_ink = ink[scan_y0:scan_y1, :]
        n_st, lbl_st, st_st, _ = cv2.connectedComponentsWithStats(strip_ink, connectivity=8)
        glyph_mask = np.zeros_like(strip_ink)
        for ci in range(1, n_st):
            sx = int(st_st[ci, cv2.CC_STAT_LEFT])
            sy = int(st_st[ci, cv2.CC_STAT_TOP])
            sw = int(st_st[ci, cv2.CC_STAT_WIDTH])
            sh = int(st_st[ci, cv2.CC_STAT_HEIGHT])
            sa = int(st_st[ci, cv2.CC_STAT_AREA])
            abs_sy0 = scan_y0 + sy
            abs_sy1 = abs_sy0 + sh
            abs_scy = 0.5 * (abs_sy0 + abs_sy1)
            # 排除小节线、水平减时线与紧贴音符下方的低八度圆点
            if sw <= 5 and sh >= bar_h * 0.78:
                continue
            if sw >= max(6, bar_h * 0.18) and sh <= max(5, bar_h * 0.16) and sw / max(sh, 1) >= 2.2 and abs_scy <= ry1 + bar_h * 0.28:
                continue
            if sw <= bar_h * 0.24 and sh <= bar_h * 0.24 and sa <= bar_h * bar_h * 0.06 and abs_sy1 <= ry1 + bar_h * 0.55:
                continue
            # 仅保留真正位于小节线底边之下、深入歌词区的笔画（避免粘连上方音符或减时线）
            if abs_sy0 >= ry1 + 2 and (sh >= max(5, int(bar_h * 0.15)) or abs_sy1 >= ry1 + bar_h * 0.42):
                glyph_mask[sy:sy + sh, sx:sx + sw][lbl_st[sy:sy + sh, sx:sx + sw] == ci] = 255
        if glyph_mask.any():
            kx = max(3, int(round(bar_h * 0.14)))
            ky = max(3, int(round(bar_h * 0.10)))
            dil_g = cv2.dilate(glyph_mask, cv2.getStructuringElement(cv2.MORPH_RECT, (kx, ky)), iterations=1)
            n_g, _lg, st_g, _ = cv2.connectedComponentsWithStats(dil_g, connectivity=8)
            for ci in range(1, n_g):
                gx = int(st_g[ci, cv2.CC_STAT_LEFT])
                gy = int(st_g[ci, cv2.CC_STAT_TOP])
                gw = int(st_g[ci, cv2.CC_STAT_WIDTH])
                gh = int(st_g[ci, cv2.CC_STAT_HEIGHT])
                abs_gy0 = scan_y0 + gy
                abs_gy1 = abs_gy0 + gh
                if (bar_h * 0.44 <= gh <= bar_h * 1.35
                        and bar_h * 0.34 <= gw <= bar_h * 2.50
                        and abs_gy0 >= ry1 + 2
                        and abs_gy1 >= ry1 + bar_h * 0.62):
                    # 若已被 RapidOCR 歌词框覆盖则无需重复，否则作为 CV 补检汉字框加入
                    if not any(lb[0] - 4 <= gx + gw * 0.5 <= lb[2] + 4 and lb[1] - 4 <= abs_gy0 <= lb[3] for lb in below_lyrics):
                        # 还原未膨胀前的精确墨迹包络
                        sub_orig = glyph_mask[gy:gy + gh, gx:gx + gw]
                        ys_o, xs_o = np.where(sub_orig > 0)
                        if ys_o.size:
                            bx0_c = gx + int(xs_o.min())
                            bx1_c = gx + int(xs_o.max()) + 1
                            by0_c = scan_y0 + gy + int(ys_o.min())
                            by1_c = scan_y0 + gy + int(ys_o.max()) + 1
                            if by1_c - by0_c >= bar_h * 0.40 and by0_c >= ry1 + 2:
                                cv_lyric_boxes.append((bx0_c, by0_c, bx1_c, by1_c))
        if cv_lyric_boxes:
            below_lyrics = list(below_lyrics) + cv_lyric_boxes

    lyric_ink_y: int | None = None
    if below_lyrics:
        # 估算下方真实汉字中心线，给足减时线+双低音点留白（至少保留至 ry1 + 0.55*bar_h）
        l_mid = min((b[1] + b[3]) * 0.5 for b in below_lyrics)
        l_top = min(b[1] for b in below_lyrics)
        lyric_ink_y = max(int(ry1 + bar_h * 0.42), int(min(l_mid, l_top + max(8, bar_h * 0.25))))

    win_y0 = max(0, int(ry0 - bar_h * 1.05))
    if above_lyrics:
        above_bot = max(b[3] for b in above_lyrics)
        # 确保至少保留 ry0 上方 0.55*bar_h 用于高音点，同时切掉上一行汉字主体
        win_y0 = max(win_y0, min(max(0, int(ry0 - bar_h * 0.58)), above_bot + 1))

    win_y1 = min(H, int(ry1 + bar_h * 1.10))
    if lyric_ink_y is not None:
        win_y1 = min(win_y1, max(int(ry1 + bar_h * 0.45), int(lyric_ink_y + bar_h * 0.35)))

    work = ink[win_y0:win_y1, :].copy()
    wh, ww = work.shape
    local_mid = y_mid - win_y0
    local_ry0 = ry0 - win_y0
    local_ry1 = ry1 - win_y0

    # 直接擦除 CV 精确定位的漏检单个汉字（其顶边是精确墨迹上沿且严格在 ry1+2 之下，绝不误伤减时线与低音点）
    for cx0_l, cy0_l, cx1_l, cy1_l in cv_lyric_boxes:
        ly0_w = max(0, cy0_l - win_y0 - 1)
        ly1_w = min(wh, cy1_l - win_y0 + 2)
        if ly1_w > ly0_w:
            work[ly0_w:ly1_w, max(0, cx0_l - 2):min(ww, cx1_l + 2)] = 0

    # 精准屏蔽上一行残留歌词（位于 local_ry0 之上且落入 above_lyrics 框内的所有墨迹）
    for lx0, ly0, lx1, ly1 in above_lyrics:
        ay0 = max(0, ly0 - win_y0 - 2)
        ay1 = min(max(0, int(local_ry0 - bar_h * 0.25)), ly1 - win_y0 + 3)
        if ay1 > ay0:
            work[ay0:ay1, max(0, lx0 - 3):min(ww, lx1 + 3)] = 0

    # 精准屏蔽下方中文汉字（按连通分量擦除：只擦汉字大笔画与深入歌词中下部的墨迹，完整保护双减时线与低八度圆点！）
    if below_lyrics:
        n_bl, lbl_bl, st_bl, _ = cv2.connectedComponentsWithStats(work, connectivity=8)
        for ci in range(1, n_bl):
            cx0 = int(st_bl[ci, cv2.CC_STAT_LEFT])
            cy0 = int(st_bl[ci, cv2.CC_STAT_TOP])
            cw = int(st_bl[ci, cv2.CC_STAT_WIDTH])
            ch = int(st_bl[ci, cv2.CC_STAT_HEIGHT])
            cx1, cy1 = cx0 + cw, cy0 + ch
            ccx, ccy = (cx0 + cx1) * 0.5, (cy0 + cy1) * 0.5
            abs_cy = ccy + win_y0
            abs_y1 = cy1 + win_y0
            # 若明显在 barline 之内且不触及歌词，跳过
            if abs_y1 <= ry1 + 2:
                continue
            in_lyr_box = None
            for lb in below_lyrics:
                if lb[0] - 4 <= ccx <= lb[2] + 4 and abs_y1 >= lb[1] + 2:
                    in_lyr_box = lb
                    break
            if in_lyr_box is None:
                continue
            lb_top, lb_bot = in_lyr_box[1], in_lyr_box[3]
            lb_mid = (lb_top + lb_bot) * 0.5
            # 保护可能是减时线（极扁水平长条）或低八度圆点（紧贴歌词顶缘外侧的小紧凑圆点）的组件
            is_thin_horiz = (cw >= max(6, bar_h * 0.18) and ch <= max(6, bar_h * 0.20) and cw / max(ch, 1) >= 2.0 and abs_cy <= ry1 + bar_h * 0.40)
            is_low_dot_cand = (
                cw <= bar_h * 0.22 and ch <= bar_h * 0.22
                and abs_y1 <= lb_top + max(5, (lb_bot - lb_top) * 0.16)
                and abs_cy <= ry1 + bar_h * 0.62
            )
            if is_thin_horiz or is_low_dot_cand:
                continue
            # 确认属于汉字（较高、或已落入歌词框内部）才擦除
            if abs_cy >= lb_top + max(4, (lb_bot - lb_top) * 0.14) or abs_y1 >= lb_mid or ch >= bar_h * 0.26:
                roi_w = work[cy0:cy1, cx0:cx1]
                roi_w[lbl_bl[cy0:cy1, cx0:cx1] == ci] = 0

    # 0) 用小节线中心拟合本行轻微倾斜角，若倾斜超过 0.15° 则对本行小图做水平纠偏（~0.2ms）
    #    纠偏后整行数字基线与减时线完全水平，左右两端绝不会出现高音点误判或漏数字
    win_gray = gray[win_y0:win_y1, :].copy()
    # bar_boxes：纠偏后窗口坐标下的小节线擦除框 (x0, y0, x1, y1)
    bar_boxes: list[tuple[int, int, int, int]] = []
    if len(row["bars"]) >= 2:
        bxs = np.array([(b[0] + b[2]) * 0.5 for b in row["bars"]], dtype=np.float64)
        bcys = np.array([(b[1] + b[3]) * 0.5 - win_y0 for b in row["bars"]], dtype=np.float64)
        slope = float(np.polyfit(bxs, bcys, 1)[0]) if float(np.ptp(bxs)) > 1.0 else 0.0
        slope = max(-0.06, min(0.06, slope))
        if abs(slope) > 0.0025:
            angle_deg = float(np.degrees(np.arctan(slope)))
            M = cv2.getRotationMatrix2D((ww * 0.5, local_mid), angle_deg, 1.0)
            work = cv2.warpAffine(work, M, (ww, wh), flags=cv2.INTER_NEAREST, borderValue=0)
            win_gray = cv2.warpAffine(win_gray, M, (ww, wh), flags=cv2.INTER_LINEAR, borderValue=255)
            # 同步更新小节线 x 坐标（稍后统一擦除）
            for bx0, by0, bx1, by1 in row["bars"]:
                cx_b, cy_b = (bx0 + bx1) * 0.5, (by0 + by1) * 0.5 - win_y0
                nx = M[0, 0] * cx_b + M[0, 1] * cy_b + M[0, 2]
                ny = M[1, 0] * cx_b + M[1, 1] * cy_b + M[1, 2]
                bh_half = (by1 - by0) * 0.5
                bw_half = (bx1 - bx0) * 0.5 + 1.5
                bar_boxes.append((int(nx - bw_half), int(ny - bh_half), int(nx + bw_half), int(ny + bh_half + 1)))
        else:
            for bx0, by0, bx1, by1 in row["bars"]:
                bar_boxes.append((bx0 - 1, by0 - win_y0, bx1 + 1, by1 - win_y0 + 1))
    else:
        for bx0, by0, bx1, by1 in row["bars"]:
            bar_boxes.append((bx0 - 1, by0 - win_y0, bx1 + 1, by1 - win_y0 + 1))

    bar_boxes.sort(key=lambda b: b[0])
    bar_xs: list[float] = [(b[0] + b[2]) * 0.5 for b in bar_boxes]

    # 0.5) 判定双竖线 `||`（含实心粗终结线）：必须在小节线被擦除前完成！
    bar_groups: list[dict] = []
    for b in bar_boxes:
        if bar_groups and b[0] - bar_groups[-1]["x1"] <= max(14, int(bar_h * 0.45)):
            g = bar_groups[-1]
            g["x0"] = min(g["x0"], b[0])
            g["x1"] = max(g["x1"], b[2])
            g["y0"] = min(g["y0"], b[1])
            g["y1"] = max(g["y1"], b[3])
            g["n"] += 1
        else:
            bar_groups.append({"x0": b[0], "y0": b[1], "x1": b[2], "y1": b[3], "n": 1,
                               "double": False, "dots_l": False, "dots_r": False})

    def _bar_is_double(g: dict) -> bool:
        if g["n"] >= 2:
            return True
        x0 = max(0, int(g["x0"]))
        x1 = min(ww, int(g["x1"]))
        y0 = max(0, int(g["y0"]))
        y1 = min(wh, int(g["y1"]))
        if x1 - x0 < 4 or y1 - y0 < 6:
            return False
        cov = (work[y0:y1, x0:x1] > 0).mean(axis=0)
        runs: list[list[int]] = []
        for ci_ in range(cov.shape[0]):
            if cov[ci_] >= 0.5:
                if runs and runs[-1][1] == ci_ - 1:
                    runs[-1][1] = ci_
                else:
                    runs.append([ci_, ci_])
        # 细竖线二值化后可能只有 1px 宽，因此按「列」计而非按「宽度 >= 2」过滤，
        # 再用「两段之间必须存在干净留白（覆盖率 <= 0.20）」排除微倾单竖线造成的假双线
        if len(runs) >= 2 and all(float(cov[r_[0]:r_[1] + 1].max()) >= 0.75 for r_ in runs):
            for k_ in range(len(runs) - 1):
                gap = cov[runs[k_][1] + 1:runs[k_ + 1][0]]
                if gap.size and float(gap.min()) <= 0.20:
                    return True
        # 实心粗终结线（细+粗粘连成一块）同样按双竖线 `||` 输出
        if len(runs) == 1 and (runs[0][1] - runs[0][0] + 1) >= max(7, int(bar_h * 0.22)):
            return True
        return False

    for g in bar_groups:
        g["double"] = _bar_is_double(g)

    # 统一擦除小节线
    for bx0, by0, bx1, by1 in bar_boxes:
        work[max(0, by0):min(wh, by1), max(0, bx0):min(ww, bx1)] = 0

    # 同步清理反复小节线 `|:` / `:|` 紧贴的上下冒号点（防误认成幽灵 `1,_.`），
    # 并记录冒号点位于该小节线的哪一侧，用于还原 `|:` / `:|` / `:||:` 记号
    if bar_xs:
        n_rp, lbl_rp, st_rp, _ = cv2.connectedComponentsWithStats(work, connectivity=8)
        rp_dots: list[tuple[float, float, int]] = []
        for ri_c in range(1, n_rp):
            rx = int(st_rp[ri_c, cv2.CC_STAT_LEFT])
            ry = int(st_rp[ri_c, cv2.CC_STAT_TOP])
            rw = int(st_rp[ri_c, cv2.CC_STAT_WIDTH])
            rh = int(st_rp[ri_c, cv2.CC_STAT_HEIGHT])
            # 紧靠小节线的孤立小圆点（反复记号 `:`）或残竖片
            if rw < 2 or rh < 2 or rw > max(7, int(bar_h * 0.22)) or rh > max(7, int(bar_h * 0.22)):
                continue
            rcx = rx + rw * 0.5
            rcy = ry + rh * 0.5
            if abs(rcy - local_mid) > bar_h * 0.36:
                continue
            rp_dots.append((rcx, rcy, ri_c))
        erase_rp: set[int] = set()
        for i_d in range(len(rp_dots)):
            for j_d in range(i_d + 1, len(rp_dots)):
                ax_, ay_, aid_ = rp_dots[i_d]
                bx_, by_, bid_ = rp_dots[j_d]
                if abs(ax_ - bx_) > 3.5:
                    continue
                if not (max(3.5, bar_h * 0.14) <= abs(ay_ - by_) <= bar_h * 0.45):
                    continue
                # 确认这一对上下冒号点确实紧贴某条小节线（避免误擦贴近小节线的音符附点）
                pcx = 0.5 * (ax_ + bx_)
                reach = max(9.0, bar_h * 0.30)
                hit = False
                for g in bar_groups:
                    if g["x1"] - 1.0 <= pcx <= g["x1"] + reach:
                        g["dots_r"] = True
                        hit = True
                    if g["x0"] - reach <= pcx <= g["x0"] + 1.0:
                        g["dots_l"] = True
                        hit = True
                if hit:
                    erase_rp.add(aid_)
                    erase_rp.add(bid_)
        for ri_c in erase_rp:
            rx0 = int(st_rp[ri_c, cv2.CC_STAT_LEFT])
            ry0_r = int(st_rp[ri_c, cv2.CC_STAT_TOP])
            rw_r = int(st_rp[ri_c, cv2.CC_STAT_WIDTH])
            rh_r = int(st_rp[ri_c, cv2.CC_STAT_HEIGHT])
            roi_rp = work[ry0_r:ry0_r + rh_r, rx0:rx0 + rw_r]
            roi_rp[lbl_rp[ry0_r:ry0_r + rh_r, rx0:rx0 + rw_r] == ri_c] = 0

    # 由几何特征生成本行每条小节线的记号（`|` / `||` / `|:` / `:|` / `:||:`）
    bar_tokens: list[tuple[float, str]] = [
        ((g["x0"] + g["x1"]) * 0.5, _bar_token_from_flags(g["dots_l"], g["dots_r"], g["double"]))
        for g in bar_groups
    ]

    # 2) 先粗定位数字基线 digit_y1
    num0, _lbl0, st0, _ = cv2.connectedComponentsWithStats(work, connectivity=8)
    rough_y1s = []
    rough_y0s = []
    rough_hs = []
    for i in range(1, num0):
        cw0 = int(st0[i, cv2.CC_STAT_WIDTH])
        ch0 = int(st0[i, cv2.CC_STAT_HEIGHT])
        cy0 = int(st0[i, cv2.CC_STAT_TOP])
        if bar_h * 0.38 <= ch0 <= bar_h * 0.68 and max(3, bar_h * 0.12) <= cw0 <= bar_h * 0.85:
            if abs((cy0 + ch0 * 0.5) - local_mid) <= bar_h * 0.30:
                rough_y0s.append(cy0)
                rough_y1s.append(cy0 + ch0)
                rough_hs.append(ch0)
    if rough_y1s:
        rough_y0s.sort()
        rough_y1s.sort()
        rough_hs.sort()
        digit_y0_est = rough_y0s[len(rough_y0s) // 2]
        digit_y1_est = rough_y1s[len(rough_y1s) // 2]
        norm_dh = float(rough_hs[len(rough_hs) // 2])
    else:
        norm_dh = bar_h * 0.52
        digit_y0_est = int(local_mid - norm_dh * 0.5)
        digit_y1_est = int(local_mid + norm_dh * 0.5)

    # 2.5) 在提取减时线**之前**先检测并剥离行内竖排变拍号（如 `2/4`、`3/4`、`4/4`、`6/8`）！
    #      避免底部 `4` 的横笔被减时线形态学吃掉导致残留假音符 `1'_`！
    meter_events: list[tuple[float, tuple[int, int]]] = []
    pre_comps = []
    for i in range(1, num0):
        px0 = int(st0[i, cv2.CC_STAT_LEFT])
        py0 = int(st0[i, cv2.CC_STAT_TOP])
        pw = int(st0[i, cv2.CC_STAT_WIDTH])
        ph = int(st0[i, cv2.CC_STAT_HEIGHT])
        parea = int(st0[i, cv2.CC_STAT_AREA])
        if parea >= 3:
            pre_comps.append((px0, py0, px0 + pw, py0 + ph, pw, ph, parea, i))

    def _read_meter_box(mx0: int, my0: int, mx1: int, my1: int) -> tuple[int, int] | None:
        mid_y = (my0 + my1) // 2
        if mid_y <= my0 + 2 or my1 <= mid_y + 2 or mx1 <= mx0 + 2:
            return None
        top_m = work[my0:mid_y, mx0:mx1]
        bot_m = work[mid_y:my1, mx0:mx1]
        if int(top_m.sum()) < 255 * 4 or int(bot_m.sum()) < 255 * 4:
            return None
        d_top, _ = _classify_digit_crop(win_gray, work, mx0, my0, mx1, mid_y, top_m, rec_engine)
        d_bot, _ = _classify_digit_crop(win_gray, work, mx0, mid_y, mx1, my1, bot_m, rec_engine)
        if d_top in ("2", "3", "4", "6") and d_bot in ("4", "8"):
            return (int(d_top), int(d_bot))
        # 分母常为 4，若分子清晰但分母微糊则按 4 兜底
        if d_top in ("2", "3", "4") and (d_bot is None or d_bot in ("1", "4")):
            return (int(d_top), 4)
        return None

    pre_used: set[int] = set()
    for i_a, a in enumerate(pre_comps):
        if a[7] in pre_used:
            continue
        ax0, ay0, ax1, ay1, aw, ah, _aa, aid = a
        acx = (ax0 + ax1) * 0.5
        near_bar = (ax0 < 78) or any(-4 <= ax0 - bx <= bar_h * 1.05 for bx in bar_xs)
        if not near_bar:
            continue
        # 情况 i：分子+分数线+分母粘连成通高单块
        if (ah >= norm_dh * 1.32 and aw <= norm_dh * 1.45
                and ay0 <= digit_y0_est - 2 and ay1 >= digit_y1_est + 2):
            mv = _read_meter_box(ax0, ay0, ax1, ay1)
            if mv:
                meter_events.append((acx, mv))
                work[max(0, ay0 - 2):min(wh, ay1 + 3), max(0, ax0 - 3):min(ww, ax1 + 3)] = 0
                pre_used.add(aid)
            continue
        # 情况 ii：上下分离的两个数字（容许分子与分数线粘连）
        if not (norm_dh * 0.42 <= ah <= norm_dh * 1.18 and aw <= norm_dh * 1.45):
            continue
        for b in pre_comps[i_a + 1:]:
            if b[7] in pre_used:
                continue
            bx0, by0, bx1, by1, bw, bh, _ba, bid = b
            if not (norm_dh * 0.42 <= bh <= norm_dh * 1.18 and bw <= norm_dh * 1.45):
                continue
            bcx = (bx0 + bx1) * 0.5
            if abs(acx - bcx) <= max(7.0, norm_dh * 0.55):
                top, bot = (a, b) if ay0 < by0 else (b, a)
                gap_v = bot[1] - top[3]
                span_v = bot[3] - top[1]
                # 下方数字顶边必须靠近或低于中线，避免把歌词或高八度点误判为变拍号
                if (-3 <= gap_v <= norm_dh * 0.55 and span_v >= norm_dh * 1.28
                        and top[1] <= digit_y0_est + 2 and bot[3] >= digit_y1_est + 2):
                    gx0, gy0 = min(top[0], bot[0]), top[1]
                    gx1, gy1 = max(top[2], bot[2]), bot[3]
                    mv = _read_meter_box(gx0, gy0, gx1, gy1)
                    if mv:
                        meter_events.append(((gx0 + gx1) * 0.5, mv))
                    work[max(0, gy0 - 2):min(wh, gy1 + 3), max(0, gx0 - 3):min(ww, gx1 + 3)] = 0
                    pre_used.add(aid)
                    pre_used.add(bid)
                    break

    # 提取并擦除减时线：从 digit_y1_est + 1 开始向下充分覆盖双/三减时线（绝不提前被歌词框截断）
    ul_y0 = min(wh - 1, digit_y1_est + 1)
    ul_y1 = min(wh, max(ul_y0 + 4, int(max(local_ry1 + max(10, bar_h * 0.36), digit_y1_est + norm_dh * 0.90))))
    ul_raw_strip = work[ul_y0:ul_y1, :].copy()
    ul_segs, ul_mask = _extract_underlines(work, ul_y0, ul_y1, bar_h)
    work = cv2.bitwise_and(work, cv2.bitwise_not(ul_mask))

    # 3) 提取并擦除上方连音弧线 / 圆滑线 / 延长号弧线 / 跳房子框（记录弧线拱形特征，绝不把平直杂笔画误判成延长号！）
    slurs: list[tuple[int, int, int, int, bool]] = []
    volta_brackets: list[tuple[int, int, int, int]] = []
    num_all, lbl_all, stats_all, _ = cv2.connectedComponentsWithStats(work, connectivity=8)
    for i in range(1, num_all):
        sx = int(stats_all[i, cv2.CC_STAT_LEFT])
        sy = int(stats_all[i, cv2.CC_STAT_TOP])
        sw = int(stats_all[i, cv2.CC_STAT_WIDTH])
        sh = int(stats_all[i, cv2.CC_STAT_HEIGHT])
        scy = sy + sh * 0.5
        if (scy < digit_y0_est - 1 and sw >= bar_h * 0.34
                and sh <= bar_h * 0.95 and sw / max(sh, 1) >= 1.45):
            # 检测是否呈向上拱起的真实弧线（中段像素平均 Y 明显高于左右两端）
            sub_a = (lbl_all[sy:sy + sh, sx:sx + sw] == i)
            q_w = max(1, sw // 4)
            left_ys = np.where(sub_a[:, :q_w])[0]
            mid_ys = np.where(sub_a[:, q_w:max(q_w + 1, sw - q_w)])[0]
            right_ys = np.where(sub_a[:, max(0, sw - q_w):])[0]
            is_arch = False
            if left_ys.size and mid_ys.size and right_ys.size:
                end_y = 0.5 * (float(left_ys.mean()) + float(right_ys.mean()))
                mid_y = float(mid_ys.mean())
                is_arch = (end_y - mid_y >= max(1.2, sh * 0.18))
            if not is_arch and sw >= bar_h * 1.45 and sy <= digit_y0_est - bar_h * 0.25:
                volta_brackets.append((sx, sx + sw, sy, sy + sh))
            # 跳房子框：极长且顶边完全水平的细线（左端常带向下竖钩，右端可能开口），
            # 必须用「最长水平细线连续列数」与拱形连音弧/延长号弧线严格区分（长弧线的顶边必然连续起伏）
            is_volta = False
            if sw >= bar_h * 1.45 and sy <= digit_y0_est - bar_h * 0.25:
                sub_v = sub_a
                cols_v = np.where(sub_v.any(axis=0))[0]
                if cols_v.size >= 8:
                    tops_v = np.array([int(np.where(sub_v[:, c])[0].min()) for c in cols_v])
                    bots_v = np.array([int(np.where(sub_v[:, c])[0].max()) for c in cols_v])
                    thick_v = bots_v - tops_v + 1
                    modal_v = int(np.bincount(tops_v).argmax())
                    flat_v = (np.abs(tops_v - modal_v) <= 1) & (thick_v <= max(3, int(bar_h * 0.09)))
                    best_v = 0
                    cur_v = 0
                    for fv in flat_v:
                        cur_v = cur_v + 1 if fv else 0
                        if cur_v > best_v:
                            best_v = cur_v
                    is_volta = best_v >= max(40, int(bar_h * 1.6))
            if is_volta and (sx, sx + sw, sy, sy + sh) not in volta_brackets:
                volta_brackets.append((sx, sx + sw, sy, sy + sh))
            slurs.append((sx, sx + sw, sy, sy + sh, is_arch and not is_volta))
            roi_sl = work[sy:sy + sh, sx:sx + sw]
            roi_sl[sub_a] = 0

    # 若跨小节连音弧触碰小节线顶端而被切成左右两半，自动跨小节线重新拼合为完整拱弧（严格跳过跳房子框！）
    if len(slurs) >= 2 and bar_xs:
        volta_set = set(volta_brackets)
        slurs.sort(key=lambda s: s[0])
        merged_slurs: list[tuple[int, int, int, int, bool]] = []
        used_s: set[int] = set()
        for si in range(len(slurs)):
            if si in used_s:
                continue
            sx0, sx1, sy0, sy1, _ia = slurs[si]
            if (sx0, sx1, sy0, sy1) in volta_set:
                merged_slurs.append(slurs[si])
                used_s.add(si)
                continue
            merged_one = False
            for sj in range(si + 1, len(slurs)):
                if sj in used_s:
                    continue
                tx0, tx1, ty0, ty1, _ja = slurs[sj]
                if (tx0, tx1, ty0, ty1) in volta_set:
                    continue
                if 0 <= tx0 - sx1 <= max(10, int(bar_h * 0.35)) and abs(sy0 - ty0) <= max(6, int(bar_h * 0.25)):
                    if any(sx1 - 6 <= bx <= tx0 + 6 for bx in bar_xs):
                        merged_slurs.append((sx0, tx1, min(sy0, ty0), max(sy1, ty1), True))
                        used_s.add(si)
                        used_s.add(sj)
                        merged_one = True
                        break
            if not merged_one:
                merged_slurs.append(slurs[si])
                used_s.add(si)
        slurs = merged_slurs

    # 4) 提取所有剩余连通分量
    num, lbl, stats, _ = cv2.connectedComponentsWithStats(work, connectivity=8)
    core_comps = []   # (x0, y0, x1, y1, w, h, area, comp_id)
    for i in range(1, num):
        cx0 = int(stats[i, cv2.CC_STAT_LEFT])
        cy0 = int(stats[i, cv2.CC_STAT_TOP])
        cw = int(stats[i, cv2.CC_STAT_WIDTH])
        ch = int(stats[i, cv2.CC_STAT_HEIGHT])
        area = int(stats[i, cv2.CC_STAT_AREA])
        if area < 3:
            continue
        core_comps.append((cx0, cy0, cx0 + cw, cy0 + ch, cw, ch, area, i))

    # 拟合本行平滑局部数字基线（抗拍摄微弯与版面起伏，让每个 x 处的高/低八度点判别精确到 1px！）
    base_pts_x: list[float] = []
    base_pts_y0: list[float] = []
    base_pts_y1: list[float] = []
    for cx0, cy0, cx1, cy1, cw, ch, _ar, _cid in core_comps:
        if (norm_dh * 0.72 <= ch <= norm_dh * 1.22
                and max(3, norm_dh * 0.18) <= cw <= norm_dh * 1.05
                and abs(cy1 - digit_y1_est) <= max(6.0, norm_dh * 0.35)):
            base_pts_x.append((cx0 + cx1) * 0.5)
            base_pts_y0.append(float(cy0))
            base_pts_y1.append(float(cy1))

    digit_y0_ref = float(digit_y0_est)
    digit_y1_ref = float(digit_y1_est)

    _poly_y0 = None
    _poly_y1 = None
    if len(base_pts_x) >= 6 and (max(base_pts_x) - min(base_pts_x)) > norm_dh * 6:
        deg_fit = 2 if len(base_pts_x) >= 10 else 1
        try:
            _poly_y0 = np.polyfit(np.array(base_pts_x), np.array(base_pts_y0), deg_fit)
            _poly_y1 = np.polyfit(np.array(base_pts_x), np.array(base_pts_y1), deg_fit)
        except Exception:
            _poly_y0 = _poly_y1 = None

    def _y0_at(x: float) -> float:
        if _poly_y0 is not None:
            v = float(np.polyval(_poly_y0, x))
            if abs(v - digit_y0_ref) <= norm_dh * 0.55:
                return v
        return digit_y0_ref

    def _y1_at(x: float) -> float:
        if _poly_y1 is not None:
            v = float(np.polyval(_poly_y1, x))
            if abs(v - digit_y1_ref) <= norm_dh * 0.55:
                return v
        return digit_y1_ref

    # 5) 二次兜底检测残余分数拍号（不覆盖 2.5 步已识别出的 meter_events）
    skip_ids: set[int] = set()

    # 5-pre) 剥离跳房子框 `1.` / `2.` 左上角编号数字及其右侧句点，防句点落入主音符上方被误认成假高音点 `'`！
    #        同时识别编号数字并生成 `[1.` / `[2.` 跳房子记号事件（房子从其左端所在小节线之后开始）
    ending_events: list[tuple[float, str]] = []
    for vx0, vx1, vy0, _vy1 in volta_brackets:
        # 跳房子编号 `1.` / `2.` 紧贴框左端下方，显著高于主音符顶边
        corner_comps = [
            c for c in core_comps
            if vx0 - 2 <= (c[0] + c[2]) * 0.5 <= min(vx1, vx0 + bar_h * 1.25)
            and vy0 - 2 <= c[1] and c[3] <= digit_y0_est - max(2, int(norm_dh * 0.14))
            and c[5] <= norm_dh * 0.88 and c[4] <= norm_dh * 0.88
        ]
        # 仅当角内存在明显高于圆点的编号字形（如 `1` / `2`）时，一并清理该编号及其紧右侧句点 `.`
        label_digits = [c for c in corner_comps if c[5] >= max(5, int(norm_dh * 0.28))]
        if label_digits:
            for ld in label_digits:
                skip_ids.add(ld[7])
                for dot_c in corner_comps:
                    if dot_c[7] != ld[7] and -1 <= dot_c[0] - ld[2] <= max(8, int(norm_dh * 0.55)):
                        if dot_c[1] >= ld[1] + ld[5] * 0.35 and dot_c[3] <= ld[3] + 3:
                            skip_ids.add(dot_c[7])
            # 识别编号数字（只认 1 / 2 / 3，其余模糊结果宁缺勿滥，绝不臆造房子）
            ld0 = sorted(label_digits, key=lambda c: c[0])[0]
            lmask = (lbl[ld0[1]:ld0[3], ld0[0]:ld0[2]] == ld0[7]).astype(np.uint8) * 255
            ldg, _ldsc = _classify_digit_crop(win_gray, work, ld0[0], ld0[1], ld0[2], ld0[3], lmask, rec_engine)
            if ldg in ("1", "2"):
                # 房子左端对齐其所在小节的小节线：记号必须排在该小节线之后、本小节第一个音符之前
                ex = vx0 + 0.5
                left_groups = [g for g in bar_groups if g["x1"] <= vx0 + 6]
                if left_groups:
                    ex = float(left_groups[-1]["x1"]) + 0.5
                ending_events.append((ex, f"[{ldg}."))

    def _swallow_meter_zone(zx0: int, zx1: int, zy0: int, zy1: int) -> None:
        for oc in core_comps:
            ocx = (oc[0] + oc[2]) * 0.5
            ocy = (oc[1] + oc[3]) * 0.5
            if zx0 - 4 <= ocx <= zx1 + 4 and zy0 - 4 <= ocy <= zy1 + 4:
                skip_ids.add(oc[7])

    # 5a) 有中间短横线的分数拍号
    for c in core_comps:
        if c[7] in skip_ids:
            continue
        x0, y0, x1, y1, w, h, area, cid = c
        cy = (y0 + y1) * 0.5
        if (0.20 * bar_h <= w <= 1.25 * bar_h and h <= max(5, bar_h * 0.18)
                and abs(cy - local_mid) <= bar_h * 0.30):
            cx = (x0 + x1) * 0.5
            near_bar = (x0 < 78) or any(-4 <= x0 - bx <= bar_h * 1.05 for bx in bar_xs)
            if not near_bar:
                continue
            above = [o for o in core_comps
                     if o[7] != cid and o[7] not in skip_ids
                     and abs((o[0] + o[2]) * 0.5 - cx) <= bar_h * 0.42
                     and -3 <= y0 - o[3] <= bar_h * 0.30 and o[5] >= bar_h * 0.22]
            below = [o for o in core_comps
                     if o[7] != cid and o[7] not in skip_ids
                     and abs((o[0] + o[2]) * 0.5 - cx) <= bar_h * 0.42
                     and -3 <= o[1] - y1 <= bar_h * 0.30 and o[5] >= bar_h * 0.22]
            if above and below:
                all_g = [c] + above + below
                gx0 = min(o[0] for o in all_g)
                gy0 = min(o[1] for o in all_g)
                gx1 = max(o[2] for o in all_g)
                gy1 = max(o[3] for o in all_g)
                mv = _read_meter_box(gx0, gy0, gx1, gy1)
                if mv:
                    meter_events.append(((gx0 + gx1) * 0.5, mv))
                    _swallow_meter_zone(gx0, gx1, gy0, gy1)

    # 5b) 中间横线极细或粘连：检测靠近行首(x<78)或小节线紧右侧的竖排双数字或上下通高分数块
    for i_a, a in enumerate(core_comps):
        if a[7] in skip_ids:
            continue
        ax0, ay0, ax1, ay1, aw, ah, _aa, aid = a
        acx = (ax0 + ax1) * 0.5
        near_bar = (ax0 < 78) or any(-4 <= ax0 - bx <= bar_h * 1.05 for bx in bar_xs)
        if not near_bar:
            continue
        # 情况 i：分子+分数线+分母粘成一个高块（顶部高于 digit_y0 - 2 且底部低于 digit_y1 + 2）
        if (ah >= norm_dh * 1.35 and aw <= norm_dh * 1.35
                and ay0 <= digit_y0_est - 2 and ay1 >= digit_y1_est + 2):
            mv = _read_meter_box(ax0, ay0, ax1, ay1)
            if mv:
                meter_events.append((acx, mv))
                _swallow_meter_zone(ax0, ax1, ay0, ay1)
            continue
        # 情况 ii：上下分离的两个数字（容许分子与分数线轻微粘连，故宽度放宽至 1.35*norm_dh）
        if not (norm_dh * 0.45 <= ah <= norm_dh * 1.15 and aw <= norm_dh * 1.35):
            continue
        for b in core_comps[i_a + 1:]:
            if b[7] in skip_ids:
                continue
            bx0, by0, bx1, by1, bw, bh, _ba, bid = b
            if not (norm_dh * 0.45 <= bh <= norm_dh * 1.15 and bw <= norm_dh * 1.35):
                continue
            bcx = (bx0 + bx1) * 0.5
            if abs(acx - bcx) <= max(6.0, norm_dh * 0.52):
                top, bot = (a, b) if ay0 < by0 else (b, a)
                gap_v = bot[1] - top[3]
                span_v = bot[3] - top[1]
                if -3 <= gap_v <= norm_dh * 0.50 and span_v >= norm_dh * 1.30:
                    gx0, gy0 = min(top[0], bot[0]), top[1]
                    gx1, gy1 = max(top[2], bot[2]), bot[3]
                    mv = _read_meter_box(gx0, gy0, gx1, gy1)
                    if mv:
                        meter_events.append(((gx0 + gx1) * 0.5, mv))
                    _swallow_meter_zone(gx0, gx1, gy0, gy1)
                    break

    # 5c) 剥离倚音（装饰小音符及其下方极细短双减时线 `=`，如 `2=`、`3=`、`7=`、`#431=`、`327=`）！
    #     倚音下方的小短横线位于主音符中线附近，若不先剥离会被 Step 6 误认成幽灵延音线 `- -`（凭空多出 2 拍！）
    #     判断依据：存在 1~2 条位于 [d_y0 + 0.15*dh, d_y1 - 1] 的细短横线，且其正上方紧贴 1~3 个偏小数字，
    #     同时右侧紧邻一个标准全高主音符（防止误伤正常延音线 `-`）。
    small_hbars = []
    for c in core_comps:
        if c[7] in skip_ids:
            continue
        x0, y0, x1, y1, w, h, area, cid = c
        cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
        dy0_c, dy1_c = _y0_at(cx), _y1_at(cx)
        if (max(4.0, norm_dh * 0.22) <= w <= norm_dh * 2.40
                and h <= max(4.0, norm_dh * 0.24)
                and w / max(h, 1) >= 1.55
                and dy0_c - norm_dh * 0.28 <= cy <= dy1_c - 0.5):
            small_hbars.append(c)

    # 识别「正上方有小倚音数字」的细短横线簇，连同上方小倚音数字及附带小点一并屏蔽
    grace_events: list[tuple[float, str]] = []  # (x_sort, "{3 5}")
    for hb in small_hbars:
        hx0, hy0, hx1, hy1, hw, _hh, _ha, hcid = hb
        if hcid in skip_ids:
            continue
        above_grace = []
        for oc in core_comps:
            ox0, oy0, ox1, oy1, ow, oh, _oa, ocid = oc
            if ocid == hcid or ocid in skip_ids:
                continue
            ocx = (ox0 + ox1) * 0.5
            # 小倚音数字位于细横线正上方（顶高于或靠近 d_y0，高为标准数字 24%~66%）
            if (hx0 - 4 <= ocx <= hx1 + 4
                    and -2 <= hy0 - oy1 <= max(6.0, norm_dh * 0.36)
                    and norm_dh * 0.22 <= oh <= norm_dh * 0.68
                    and ow <= norm_dh * 0.90):
                above_grace.append(oc)
        if not above_grace:
            continue
        # 确认右侧确实有标准全高主音符（距倚音群不超过 1.8*norm_dh）
        gx0 = min(hx0, min(o[0] for o in above_grace))
        gx1 = max(hx1, max(o[2] for o in above_grace))
        gy0 = min(o[1] for o in above_grace)
        has_host_right = any(
            o[7] not in skip_ids
            and -2 <= o[0] - gx1 <= max(14.0, norm_dh * 1.85)
            and o[5] >= norm_dh * 0.62
            and o[3] >= _y1_at((o[0] + o[2]) * 0.5) - max(5.0, norm_dh * 0.30)
            for o in core_comps
        )
        if not has_host_right:
            continue
        # 识别倚音音级并生成 `{...}` 记号（解析器支持倚音，此前只擦除不输出等于丢音）
        g_toks: list[str] = []
        g_ok = True
        for gc in sorted(above_grace, key=lambda c: c[0]):
            gmask = (lbl[gc[1]:gc[3], gc[0]:gc[2]] == gc[7]).astype(np.uint8) * 255
            gd, _gsc = _classify_digit_crop(win_gray, work, gc[0], gc[1], gc[2], gc[3], gmask, rec_engine)
            # 只认高置信数字（汉字/歌词笔画常被误分成「细横线+小字块」，低置信一律不生成倚音）
            if gd is None or gd == "0" or _gsc < 0.90:
                g_ok = False
                break
            g_toks.append(gd)
        if g_ok and g_toks:
            grace_events.append((float(gx1) + 0.5, "{" + " ".join(g_toks) + "}"))
        # 屏蔽整组倚音（含小倚音数字、其上方小高音点以及下方 1~2 条细短减时线）
        for oc in core_comps:
            ox0, oy0, ox1, oy1, ow, oh, _oa, ocid = oc
            ocx, ocy = (ox0 + ox1) * 0.5, (oy0 + oy1) * 0.5
            if (gx0 - 3 <= ocx <= gx1 + 3
                    and gy0 - norm_dh * 0.45 <= ocy <= hy1 + max(6.0, norm_dh * 0.32)
                    and oh <= norm_dh * 0.72 and ow <= max(hw + 6, norm_dh * 2.4)):
                skip_ids.add(ocid)

    # 5d) 检测三连音上方小数字 `3`（如 `— 3 —` 覆盖 3 个同减时线音符），先剥离防干扰高音点与变音！
    triplet_centers: list[tuple[float, float, float]] = []  # (cx, span_x0, span_x1)
    for c in core_comps:
        if c[7] in skip_ids:
            continue
        x0, y0, x1, y1, w, h, area, cid = c
        cx = (x0 + x1) * 0.5
        dy0_c = _y0_at(cx)
        if (norm_dh * 0.28 <= h <= norm_dh * 0.72
                and max(3.0, norm_dh * 0.16) <= w <= norm_dh * 0.65
                and y1 <= dy0_c - max(3.5, norm_dh * 0.22)):
            # 查找左右两侧伴随的短横臂（或被同一上方宽弧线覆盖）
            left_arms = [
                o for o in core_comps
                if o[7] != cid and o[7] not in skip_ids
                and 0 <= x0 - o[2] <= norm_dh * 0.85
                and abs((o[1] + o[3]) * 0.5 - (y0 + y1) * 0.5) <= max(5.0, h * 0.55)
                and o[4] >= max(4.0, norm_dh * 0.25) and o[5] <= max(6.0, norm_dh * 0.38)
            ]
            right_arms = [
                o for o in core_comps
                if o[7] != cid and o[7] not in skip_ids
                and 0 <= o[0] - x1 <= norm_dh * 0.85
                and abs((o[1] + o[3]) * 0.5 - (y0 + y1) * 0.5) <= max(5.0, h * 0.55)
                and o[4] >= max(4.0, norm_dh * 0.25) and o[5] <= max(6.0, norm_dh * 0.38)
            ]
            # 也可以是已被 Step 3 擦除进 slurs 的两段扁臂
            if not left_arms:
                left_arms = [
                    (sx0, sy0, sx1, sy1, sx1 - sx0, sy1 - sy0, 0, -1)
                    for sx0, sx1, sy0, sy1, _ia in slurs
                    if -2 <= x0 - sx1 <= norm_dh * 0.85
                    and abs((sy0 + sy1) * 0.5 - (y0 + y1) * 0.5) <= max(6.0, h * 0.65)
                    and (sx1 - sx0) <= norm_dh * 2.5
                ]
            if not right_arms:
                right_arms = [
                    (sx0, sy0, sx1, sy1, sx1 - sx0, sy1 - sy0, 0, -1)
                    for sx0, sx1, sy0, sy1, _ia in slurs
                    if -2 <= sx0 - x1 <= norm_dh * 0.85
                    and abs((sy0 + sy1) * 0.5 - (y0 + y1) * 0.5) <= max(6.0, h * 0.65)
                    and (sx1 - sx0) <= norm_dh * 2.5
                ]
            if left_arms and right_arms:
                tmask = (lbl[y0:y1, x0:x1] == cid).astype(np.uint8) * 255
                tdig, _tsc = _classify_digit_crop(win_gray, work, x0, y0, x1, y1, tmask, rec_engine)
                if tdig == "3":
                    sp_x0 = min(o[0] for o in left_arms)
                    sp_x1 = max(o[2] for o in right_arms)
                    triplet_centers.append((cx, float(sp_x0), float(sp_x1)))
                    skip_ids.add(cid)
                    for o in left_arms + right_arms:
                        if o[7] > 0:
                            skip_ids.add(o[7])

    # 6) 分类核心带内的延音横线 `-`、附点 `·` 与音符数字 `0..7`
    events = []  # (x_sort, kind, payload)
    for bx, btk in bar_tokens:
        events.append((bx, "bar", btk))
    for mx, mv in meter_events:
        events.append((mx, "meter", mv))
    for ex, etk in ending_events:
        events.append((ex, "ending", etk))
    for gx_e, gtk in grace_events:
        events.append((gx_e, "grace", gtk))

    digit_items = []
    dot_items = []
    used_dot_cids: set[int] = set()

    for x0, y0, x1, y1, w, h, area, cid in core_comps:
        if cid in skip_ids:
            continue
        cx = (x0 + x1) * 0.5
        cy = (y0 + y1) * 0.5
        d_y0 = _y0_at(cx)
        d_y1 = _y1_at(cx)
        d_mid = 0.5 * (d_y0 + d_y1)

        # 延音线 `-`：位于数字垂直正中（±0.38*norm_dh），长宽比 >= 1.50（与附点圆点严格区分，防短 `-` 误成附点）
        if (w >= norm_dh * 0.26 and h <= max(5, norm_dh * 0.34)
                and w / max(h, 1) >= 1.50
                and abs(cy - d_mid) <= norm_dh * 0.38):
            events.append((cx, "dash", (x0, y0, x1, y1)))
            used_dot_cids.add(cid)
            continue

        # 附点 `·`：音符中下部右侧紧凑小圆点（限制 w/h <= 1.48 防吞掉短延音线 `-`，并排除贴近小节线的反复冒号点）
        near_bar_dot = any(abs(cx - bx) <= max(6.0, norm_dh * 0.32) for bx in bar_xs)
        if (not near_bar_dot
                and w <= norm_dh * 0.38 and h <= norm_dh * 0.38 and area >= 3
                and w / max(h, 1) <= 1.48 and h / max(w, 1) <= 1.48
                and d_y0 + norm_dh * 0.28 <= cy <= d_y1 + norm_dh * 0.14
                and area / max(1, w * h) >= 0.45):
            dot_items.append((x0, y0, x1, y1, cid))
            continue

        # 收集候选主体符号（含正常音符数字 + 全高/上标临时升降还原记号 ♯/♭/♮，过滤小节线残片与大圆括号）
        near_bar_splinter = (w <= 4 and any(abs(cx - bx) <= 4.5 for bx in bar_xs))
        is_full_digit_band = (
            norm_dh * 0.60 <= h <= bar_h * 1.28
            and w >= max(3, norm_dh * 0.15)
            and (d_y1 - max(6.0, norm_dh * 0.38)) <= y1 <= (d_y1 + max(8.0, norm_dh * 0.62))
            and y0 <= d_mid
        )
        is_super_acc_band = (
            norm_dh * 0.32 <= h <= norm_dh * 1.38
            and max(3, norm_dh * 0.14) <= w <= norm_dh * 0.92
            and (d_y0 - norm_dh * 0.85) <= y0 <= (d_mid + norm_dh * 0.12)
            and (d_y0 - 2.0) <= y1 <= (d_y1 + max(4.0, norm_dh * 0.25))
            and not (w <= norm_dh * 0.32 and h <= norm_dh * 0.32)
        )
        if not near_bar_splinter and (is_full_digit_band or is_super_acc_band):
            # 过滤前奏/间奏的大圆括号 `(` / `)`：比普通数字明显更高，且上下两端相对中部同侧弯曲
            if is_full_digit_band and h >= norm_dh * 1.12 and w <= norm_dh * 0.58:
                sub_p = (lbl[y0:y1, x0:x1] == cid)
                top_xs = np.where(sub_p[:max(2, h // 4), :])[1]
                mid_xs = np.where(sub_p[h // 3:2 * h // 3, :])[1]
                bot_xs = np.where(sub_p[h - max(2, h // 4):, :])[1]
                if top_xs.size and mid_xs.size and bot_xs.size:
                    end_avg = 0.5 * (float(top_xs.mean()) + float(bot_xs.mean()))
                    mid_avg = float(mid_xs.mean())
                    if abs(end_avg - mid_avg) >= max(1.6, w * 0.24):
                        continue
            sub_mask = (lbl[y0:y1, x0:x1] == cid).astype(np.uint8) * 255
            # 处理模糊导致「变音记号+数字」或「双数字」轻度粘连成宽连通域的情况
            did_split = False
            if is_full_digit_band and w > norm_dh * 1.35:
                col_sum = (sub_mask > 0).sum(axis=0)
                lo_s, hi_s = int(w * 0.26), int(w * 0.74)
                split_x = lo_s + int(np.argmin(col_sum[lo_s:hi_s]))
                for sx0, sx1 in ((x0, x0 + split_x), (x0 + split_x, x1)):
                    if sx1 - sx0 >= 3:
                        smask = (lbl[y0:y1, sx0:sx1] == cid).astype(np.uint8) * 255
                        nz_r = np.where(smask.any(axis=1))[0]
                        if nz_r.size >= 4:
                            ry_a, ry_b = int(nz_r[0]), int(nz_r[-1]) + 1
                            digit_items.append((sx0, y0 + ry_a, sx1, y0 + ry_b, smask[ry_a:ry_b, :], cid))
                did_split = True
            elif is_full_digit_band and norm_dh * 0.92 <= w <= norm_dh * 1.35:
                # 检测「左半抬高的 ♯/♭/♮ 与右半数字轻度粘连」：若左半顶高于右半顶且中间有明显细颈，拆开供变音判别！
                sub_b = (sub_mask > 0)
                col_sum = sub_b.sum(axis=0)
                lo_s, hi_s = int(w * 0.24), int(w * 0.54)
                if hi_s > lo_s + 1:
                    rel_sp = int(np.argmin(col_sum[lo_s:hi_s]))
                    split_x = lo_s + rel_sp
                    if col_sum[split_x] <= max(2, int(h * 0.16)):
                        l_rows = np.where(sub_b[:, :split_x].any(axis=1))[0]
                        r_rows = np.where(sub_b[:, split_x:].any(axis=1))[0]
                        if (l_rows.size >= 6 and r_rows.size >= 6
                                and int(l_rows[0]) <= int(r_rows[0]) - max(2, int(norm_dh * 0.08))
                                and int(r_rows[-1]) >= int(l_rows[-1]) + max(1, int(norm_dh * 0.05))):
                            for sx0, sx1, rows_arr in (
                                (x0, x0 + split_x, l_rows),
                                (x0 + split_x, x1, r_rows),
                            ):
                                if sx1 - sx0 >= 3:
                                    ry_a, ry_b = int(rows_arr[0]), int(rows_arr[-1]) + 1
                                    smask = sub_mask[ry_a:ry_b, sx0 - x0:sx1 - x0]
                                    digit_items.append((sx0, y0 + ry_a, sx1, y0 + ry_b, smask, cid))
                            did_split = True
            if not did_split:
                digit_items.append((x0, y0, x1, y1, sub_mask, cid))

    # 6a) 音符数字识别【之前】先剥离临时升降/还原记号 ♯('#') / ♭('b') / ♮('=')！
    #     彻底杜绝把紧邻数字左侧的 ♯/♭/♮ 误认成幽灵数字 `1`/`6`/`4` 导致小节超拍、音符错位与假高低音点！
    digit_items.sort(key=lambda d: (d[0], d[1]))
    acc_for_digit: dict[tuple[int, int, int, int], str] = {}
    filtered_digits: list[tuple] = []
    n_cands = len(digit_items)
    idx_c = 0
    while idx_c < n_cands:
        ax0, ay0, ax1, ay1, amask, acid = digit_items[idx_c]
        acx = (ax0 + ax1) * 0.5
        ah = float(ay1 - ay0)
        aw = float(ax1 - ax0)
        a_dy0 = _y0_at(acx)
        a_dy1 = _y1_at(acx)
        a_is_full = (
            norm_dh * 0.60 <= ah <= bar_h * 1.28
            and aw >= max(3, norm_dh * 0.15)
            and (a_dy1 - max(6.0, norm_dh * 0.38)) <= ay1 <= (a_dy1 + max(8.0, norm_dh * 0.62))
            and ay0 <= 0.5 * (a_dy0 + a_dy1)
        )

        # 查找紧邻右侧的宿主数字（中间不得隔着小节线）
        host_j = -1
        for jj in range(idx_c + 1, min(n_cands, idx_c + 3)):
            bx0, by0, bx1, by1, _bmask, _bcid = digit_items[jj]
            if any(ax1 - 1 <= bx <= bx0 + 1 for bx in bar_xs):
                break
            gap_ab = bx0 - ax1
            if gap_ab > max(12.0, norm_dh * 0.72):
                break
            bcx = (bx0 + bx1) * 0.5
            bh = float(by1 - by0)
            b_dy1 = _y1_at(bcx)
            b_is_full = (
                norm_dh * 0.60 <= bh <= bar_h * 1.28
                and (b_dy1 - max(6.0, norm_dh * 0.38)) <= by1 <= (b_dy1 + max(8.0, norm_dh * 0.62))
            )
            if b_is_full and gap_ab >= -2.5:
                host_j = jj
                break

        consumed_as_acc = False
        if host_j >= 0:
            bx0, by0, bx1, by1, _bmask, bcid = digit_items[host_j]
            gap_ab = float(bx0 - ax1)
            tight_gap = (gap_ab <= max(9.0, norm_dh * 0.48))
            elevated = (
                ay0 <= by0 - max(2.0, norm_dh * 0.08)
                or ay1 <= by1 - max(2.0, norm_dh * 0.08)
                or ay0 <= a_dy0 - max(2.0, norm_dh * 0.09)
                or ay1 <= a_dy1 - max(2.0, norm_dh * 0.09)
            )
            small_a = (ah <= norm_dh * 0.78)
            # 顶部粘连高八度点的超高宽体音符 (ah > 1.12*norm_dh 且底边与数字齐平且较宽) 绝不是变音记号；
            # 但标准印刷 ♯ 往往略高于数字 (1.05~1.35*norm_dh) 且纤瘦/底边偏高，必须放行！
            is_tall_merged_digit = (ah > norm_dh * 1.12 and ay1 > by1 - 1.5 and aw > norm_dh * 0.65)
            if ah <= norm_dh * 1.38 and not is_tall_merged_digit and (elevated or small_a or tight_gap):
                acc_k, _raw_a, _sc_a = _classify_accidental_comp(
                    win_gray, ax0, ay0, ax1, ay1, amask, rec_engine,
                    elevated=elevated, small=small_a, tight_gap=tight_gap,
                )
                if acc_k in ("#", "b", "="):
                    acc_for_digit[(bx0, by0, bx1, by1)] = acc_k
                    if acid != bcid:
                        skip_ids.add(acid)
                        used_dot_cids.add(acid)
                    consumed_as_acc = True

        if not consumed_as_acc and a_is_full:
            filtered_digits.append(digit_items[idx_c])
        idx_c += 1

    digit_items = filtered_digits

    # 7) 识别每个数字 + 精确检测短单音减时线 + 唯一归属高/低八度点 + 唯一归属附点
    digit_items.sort(key=lambda d: d[0])
    parsed_digits: list[dict] = []
    digit_cids: set[int] = set()
    max_single_ul_h = max(6, int(bar_h * 0.26))

    for dx0, dy0, dx1, dy1, dmask, dcid in digit_items:
        dcx = (dx0 + dx1) * 0.5
        dw = float(dx1 - dx0)
        dh_raw = float(dy1 - dy0)
        local_dy0 = int(round(_y0_at(dcx)))
        local_dy1 = int(round(_y1_at(dcx)))

        # 严格校验顶部/底部是否真正粘连了高/低八度圆点（必须总高度显著高于标准数字且突出部呈紧凑圆点，彻底消灭假高音！）
        merged_hi = 0
        merged_lo = 0
        crop_y0 = dy0
        crop_y1 = dy1
        extra_top = local_dy0 - dy0
        if extra_top >= max(3.5, norm_dh * 0.24) and dh_raw >= norm_dh * 1.22:
            top_strip = dmask[:max(2, int(extra_top)), :]
            top_cols = np.where(top_strip.any(axis=0))[0]
            top_w = int(top_cols[-1] - top_cols[0] + 1) if top_cols.size else int(dw)
            if top_w <= max(dw * 0.78, norm_dh * 0.46):
                merged_hi = 2 if extra_top >= norm_dh * 0.65 else 1
                crop_y0 = max(dy0, local_dy0 - 1)
        extra_bot = dy1 - local_dy1
        if extra_bot >= max(3.5, norm_dh * 0.24) and dh_raw >= norm_dh * 1.22:
            bot_strip = dmask[max(0, dmask.shape[0] - max(2, int(extra_bot))):, :]
            bot_cols = np.where(bot_strip.any(axis=0))[0]
            bot_w = int(bot_cols[-1] - bot_cols[0] + 1) if bot_cols.size else int(dw)
            if bot_w <= max(dw * 0.78, norm_dh * 0.46):
                merged_lo = 2 if extra_bot >= norm_dh * 0.65 else 1
                crop_y1 = min(dy1, local_dy1 + 1)

        body_mask = dmask[crop_y0 - dy0:max(crop_y0 - dy0 + 2, crop_y1 - dy0), :]
        digit, ocr_sc = _classify_digit_crop(
            win_gray, work, dx0, crop_y0, dx1, crop_y1, body_mask, rec_engine
        )
        if digit is None:
            continue
        digit_cids.add(dcid)

        # 减时线：按覆盖宽度比例 + 中心匹配计算（防止相邻音束边缘误串，同时支持短单音第二层横线补采！）
        covering = []
        for s in ul_segs:
            ov = min(float(dx1), float(s[1])) - max(float(dx0), float(s[0]))
            ov_ratio = ov / max(1.0, dw)
            if (s[0] - 1 <= dcx <= s[1] + 1) or ov_ratio >= 0.45:
                covering.append((s, max(0.0, ov_ratio)))
        tiers_hit = {s[4] for s, _r in covering}
        n_ul = min(3, len(tiers_hit))
        ul_bot_local = max((s[3] for s, _r in covering), default=crop_y1)
        min_ul_cov = min((r for _s, r in covering), default=1.0)

        # 补采被 MORPH_OPEN(k_w) 滤掉的「单音窄横线」（如 1_. 2__ 里单个 2 下方的短十六分线）
        extra_ul_tiers = 0
        for ox0, oy0, ox1, oy1, ow, oh, oarea, ocid in core_comps:
            if ocid in skip_ids or ocid in used_dot_cids or ocid in digit_cids:
                continue
            ocx, ocy = (ox0 + ox1) * 0.5, (oy0 + oy1) * 0.5
            if (crop_y1 <= oy0 and oy1 <= ul_y1 + 2
                    and dx0 - 3 <= ocx <= dx1 + 3
                    and ow >= max(5, dw * 0.68) and oh <= max_single_ul_h
                    and ow / max(oh, 1) >= 1.75):
                # 确认其不在已统计的减时线 y 层内
                if not any(abs(ocy - (s[2] + s[3]) * 0.5) <= max(2.2, bar_h * 0.09) for s, _r in covering):
                    extra_ul_tiers += 1
                    ul_bot_local = max(ul_bot_local, oy1)
                    used_dot_cids.add(ocid)
        n_ul = min(3, n_ul + extra_ul_tiers)

        # 优先采用 Step 6a 已精准剥离的 ♯/♭/♮；若未命中，再对数字左上角极小上标兜底扫描一次
        acc_str = acc_for_digit.get((dx0, dy0, dx1, dy1), "")
        if acc_str and digit == "0":
            acc_str = ""
        if not acc_str and digit != "0":
            for ox0, oy0, ox1, oy1, ow, oh, oarea, ocid in core_comps:
                if ocid in skip_ids or ocid in digit_cids or ocid in used_dot_cids:
                    continue
                ocx, ocy = (ox0 + ox1) * 0.5, (oy0 + oy1) * 0.5
                gap_o = dx0 - ox1
                if (-2.0 <= gap_o <= max(10.0, norm_dh * 0.68)
                        and not any(ox1 - 1 <= bx <= dx0 + 1 for bx in bar_xs)
                        and local_dy0 - norm_dh * 0.78 <= oy0 <= (local_dy0 + local_dy1) * 0.5
                        and norm_dh * 0.28 <= oh <= norm_dh * 1.05
                        and max(3.0, norm_dh * 0.14) <= ow <= norm_dh * 0.85):
                    amask_o = (lbl[oy0:oy1, ox0:ox1] == ocid).astype(np.uint8) * 255
                    acc_k, _ra, _sa = _classify_accidental_comp(
                        win_gray, ox0, oy0, ox1, oy1, amask_o, rec_engine,
                        elevated=(oy0 <= crop_y0 - 1 or oy1 <= crop_y1 - 2),
                        small=(oh <= norm_dh * 0.78),
                        tight_gap=(gap_o <= max(9.0, norm_dh * 0.48)),
                    )
                    if acc_k in ("#", "b", "="):
                        acc_str = acc_k
                        skip_ids.add(ocid)
                        used_dot_cids.add(ocid)
                        break

        sx0_u = max(0, int(dx0))
        sx1_u = min(ww, max(sx0_u + 1, int(dx1)))
        ul_ink_rows = float((ul_raw_strip[:, sx0_u:sx1_u].mean(axis=1) > 40).sum()) if ul_raw_strip.size else 0.0

        parsed_digits.append({
            "dx0": dx0, "dy0": crop_y0, "dx1": dx1, "dy1": crop_y1,
            "raw_dy0": dy0, "raw_dy1": dy1,
            "dcx": dcx, "dw": dw,
            "local_dy0": local_dy0, "local_dy1": local_dy1,
            "digit": digit, "ocr_sc": ocr_sc,
            "n_ul": n_ul, "ul_bot": ul_bot_local, "ul_cov": min_ul_cov, "ul_ink": ul_ink_rows,
            "merged_hi": merged_hi if digit != "0" else 0,
            "merged_lo": merged_lo if digit != "0" else 0,
            "acc": acc_str,
            "has_dot": False,
            "hi_dots": 0, "lo_dots": 0,
        })

    # 7b) 附点 `·` 唯一归属给紧邻左侧音符（严防跨音符错配，并标记已用防误作低音点）
    for px0, py0, px1, _py1, pcid in dot_items:
        best_i = -1
        best_gap = max(12.0, norm_dh * 0.85)
        for idx_d, pd in enumerate(parsed_digits):
            gap = px0 - pd["dx1"]
            if -1.5 <= gap <= best_gap:
                # 确认右侧音符未插在中间
                if idx_d + 1 < len(parsed_digits) and px1 > parsed_digits[idx_d + 1]["dx0"] + 1.5:
                    continue
                # 确认没有小节线插在中间
                if any(pd["dx1"] < bx < px0 for bx in bar_xs):
                    continue
                if gap < best_gap:
                    best_gap = gap
                    best_i = idx_d
        if best_i >= 0:
            parsed_digits[best_i]["has_dot"] = True
            used_dot_cids.add(pcid)

    # 7c) 高音点 / 低音点 1-to-1 唯一归属（每个圆点只归属水平最近的唯一一个非休止音符！彻底解决高低音混串与邻音串点）
    hi_votes: list[list[tuple[float, int]]] = [[] for _ in parsed_digits]
    lo_votes: list[list[tuple[float, int]]] = [[] for _ in parsed_digits]

    for ox0, oy0, ox1, oy1, ow, oh, oarea, ocid in core_comps:
        if ocid in skip_ids or ocid in used_dot_cids or ocid in digit_cids:
            continue
        if oarea < 3 or ow > norm_dh * 0.46 or oh > norm_dh * 0.90:
            continue
        fill = oarea / max(1, ow * oh)
        if fill < 0.40:
            continue
        ocx, ocy = (ox0 + ox1) * 0.5, (oy0 + oy1) * 0.5
        # 排除紧贴小节线的反复冒号点
        if any(abs(ocx - bx) <= max(5.0, norm_dh * 0.28) for bx in bar_xs):
            continue
        # 区分单圆点 (1) 与纵向紧挨的双八度点 (2)（收紧单点宽高比 <= 1.65，防止断裂减时线碎片冒充低音点）
        if oh <= norm_dh * 0.46 and 0.48 <= ow / max(oh, 1) <= 1.68:
            dot_cnt = 1
            circ = min(ow, oh) / max(ow, oh, 1)
        elif oh <= norm_dh * 0.88 and ow <= norm_dh * 0.42 and oh / max(ow, 1) >= 1.65:
            dot_cnt = 2
            circ = 0.78
        else:
            continue

        # 尝试匹配上方高音点归属（找水平最近音符）
        best_hi_i = -1
        best_hi_dx = 1e9
        for idx_d, pd in enumerate(parsed_digits):
            if pd["digit"] == "0":
                continue
            max_dx = max(pd["dw"] * 0.62, norm_dh * 0.40)
            dx = abs(ocx - pd["dcx"])
            if dx > max_dx:
                continue
            hi_bot = (pd["raw_dy0"] - 0.5) if pd["merged_hi"] > 0 else (pd["local_dy0"] - 0.5)
            hi_top = max(0.0, hi_bot - norm_dh * 1.12)
            if hi_top <= ocy <= hi_bot and dx < best_hi_dx:
                best_hi_dx = dx
                best_hi_i = idx_d

        # 尝试匹配下方低音点归属（位于最低减时线下方，找水平最近音符）
        best_lo_i = -1
        best_lo_dx = 1e9
        for idx_d, pd in enumerate(parsed_digits):
            if pd["digit"] == "0":
                continue
            max_dx = max(pd["dw"] * 0.58, norm_dh * 0.36)
            dx = abs(ocx - pd["dcx"])
            if dx > max_dx:
                continue
            lo_top = pd["ul_bot"] + 0.5
            lo_bot = min(float(wh), lo_top + norm_dh * 0.92)
            if lo_top <= ocy <= lo_bot and dx < best_lo_dx:
                best_lo_dx = dx
                best_lo_i = idx_d

        if best_hi_i >= 0 and (best_lo_i < 0 or best_hi_dx <= best_lo_dx):
            pd = parsed_digits[best_hi_i]
            v_dist = abs(pd["local_dy0"] - ocy) / max(norm_dh, 1.0)
            q_sc = circ * 1.2 + fill * 0.8 - (best_hi_dx / max(norm_dh, 1.0)) * 1.5 - max(0.0, v_dist - 0.55)
            hi_votes[best_hi_i].append((q_sc, dot_cnt))
        elif best_lo_i >= 0:
            pd = parsed_digits[best_lo_i]
            v_dist = abs(ocy - pd["ul_bot"]) / max(norm_dh, 1.0)
            q_sc = circ * 1.2 + fill * 0.8 - (best_lo_dx / max(norm_dh, 1.0)) * 1.5 - max(0.0, v_dist - 0.55)
            lo_votes[best_lo_i].append((q_sc, dot_cnt))

    for idx_d, pd in enumerate(parsed_digits):
        hi_tot = pd["merged_hi"] + sum(c for _s, c in hi_votes[idx_d])
        lo_tot = pd["merged_lo"] + sum(c for _s, c in lo_votes[idx_d])
        lo_raw_saved = min(2, lo_tot)
        if hi_tot > 0 and lo_tot > 0:
            # 高低音点绝不同时出现在同一音符上：按居中度与圆度打分二选一，不再盲目偏向高音！
            hi_q = (1.1 if pd["merged_hi"] else 0.0) + max((s for s, _c in hi_votes[idx_d]), default=0.0)
            lo_q = (1.1 if pd["merged_lo"] else 0.0) + max((s for s, _c in lo_votes[idx_d]), default=0.0)
            if lo_q > hi_q:
                hi_tot = 0
            else:
                lo_tot = 0
        hi_d = min(2, hi_tot)
        lo_d = min(2, lo_tot)
        pd["hi_dots"] = hi_d
        pd["lo_dots"] = lo_d
        oct_str = ("'" * hi_d) if hi_d > 0 else ("," * lo_d)
        tok = f"{pd['acc']}{pd['digit']}{oct_str}{'_' * pd['n_ul']}{'.' if pd['has_dot'] else ''}"
        events.append((pd["dcx"], "note", (
            pd["dx0"], pd["dx1"], pd["digit"], oct_str, tok,
            (pd["ul_ink"], pd["ul_cov"], pd["ocr_sc"]), hi_d, lo_raw_saved,
        )))

    # 8) 按水平位置从左到右拼出本行简谱，并识别同音连音 `~`、圆滑线 `(...)`、三连音 `3(...)` 与延长号 `^`（𝄐）
    events.sort(key=lambda e: e[0])
    tokens: list[str] = []
    ul_scores: list[tuple[float, float, float]] = []
    # note_meta: (tok_idx, dx0, dx1, pitch_key, hi_dots, lo_raw_saved)
    note_meta: list[tuple[int, float, float, str, int, int]] = []

    for _x, kind, payload in events:
        if kind == "bar":
            btk = payload or "|"
            if tokens and tokens[-1] in _BAR_TOKENS:
                # 同一处紧邻的两条小节线（如行首 `|:` 紧跟上一条 `|`）合并为一条更强的记号
                merged_bt = _merge_bar_tokens(tokens[-1], btk)
                if merged_bt != tokens[-1]:
                    tokens[-1] = merged_bt
            elif btk != "|" or tokens:
                # 行首普通小节线无实际意义（上一行末已闭合），但反复/双竖线记号必须保留
                tokens.append(btk)
                ul_scores.append((0.0, 1.0, 1.0))
        elif kind == "ending":
            tokens.append(payload)
            ul_scores.append((0.0, 1.0, 1.0))
        elif kind == "grace":
            tokens.append(payload)
            ul_scores.append((0.0, 1.0, 1.0))
        elif kind == "meter":
            num_m, den_m = payload
            tokens.append(f"[M:{num_m}/{den_m}]")
            ul_scores.append((0.0, 1.0, 1.0))
        elif kind == "dash":
            tokens.append("-")
            ul_scores.append((0.0, 1.0, 1.0))
        elif kind == "note":
            dx0, dx1, digit, oct_str, tok, ul_ev, hi_d, lo_raw_s = payload
            note_meta.append((len(tokens), float(dx0), float(dx1), digit + oct_str, hi_d, lo_raw_s))
            tokens.append(tok)
            ul_scores.append(ul_ev)

    # 先按上方弧线分类：1) 单音上方拱弧+点 = 延长号 `^`（𝄐）；2) 全同音弧/同音起弧 = 同音延音 `~`；3) 跨不同音/多音 = 圆滑线 `(...)`
    tie_targets: list[int] = []
    slur_pairs: list[tuple[int, int]] = []
    fermata_targets: dict[int, int] = {}  # tok_idx -> lo_raw_saved

    def _add_tie_after(tok_i: int) -> None:
        ins = tok_i
        while ins + 1 < len(tokens) and tokens[ins + 1] == "-":
            ins += 1
        if ins not in tie_targets:
            tie_targets.append(ins)

    arc_tol = max(4.5, norm_dh * 0.36)
    for sx0, sx1, sy0, sy1, is_arch in slurs:
        sw = sx1 - sx0
        scx = (sx0 + sx1) * 0.5
        # 若该弧线已被三连音 `— 3 —` 占用，跳过不再作为普通连音/延长号
        if any(tx0 - 4 <= scx <= tx1 + 4 for _tcx, tx0, tx1 in triplet_centers):
            continue
        # 严格按弧线起止 x 匹配覆盖音符，避免误吞弧端外侧相邻音符导致把延音线误判成圆滑线
        covered = [nm for nm in note_meta if sx0 - arc_tol <= (nm[1] + nm[2]) * 0.5 <= sx1 + arc_tol]
        if not covered:
            covered = [nm for nm in note_meta if sx0 - norm_dh * 0.70 <= (nm[1] + nm[2]) * 0.5 <= sx1 + norm_dh * 0.70]
        if len(covered) == 1 and is_arch:
            nm = covered[0]
            ncx = (nm[1] + nm[2]) * 0.5
            # 延长号 𝄐：必须是真正拱形弧线居中覆盖单个音符，且弧下存在圆点（绝不把平直杂笔画误判成延长号！）
            has_fdot = nm[4] >= 1
            if not has_fdot:
                for ox0, oy0, ox1, oy1, ow, oh, oarea, ocid in core_comps:
                    if ocid in skip_ids:
                        continue
                    ocx, ocy = (ox0 + ox1) * 0.5, (oy0 + oy1) * 0.5
                    if (sx0 <= ocx <= sx1 and sy0 <= ocy <= _y0_at(ncx) + 2
                            and ow <= norm_dh * 0.45 and oh <= norm_dh * 0.45 and oarea >= 3):
                        has_fdot = True
                        break
            if abs(scx - ncx) <= norm_dh * 0.70 and bar_h * 0.30 <= sw <= bar_h * 1.35 and has_fdot:
                fermata_targets[nm[0]] = nm[5]
            elif not has_fdot and scx >= ncx + 2.0 and not nm[3].startswith("0"):
                # 单音右伸弧线：可能是跨小节右半淡化的延音弧，或行尾跨行延音弧（如第 5 行尾 `5_~` 连第 6 行首 `5`）
                nm_idx_in_meta = next((k for k, m in enumerate(note_meta) if m[0] == nm[0]), -1)
                if nm_idx_in_meta >= 0 and nm_idx_in_meta + 1 < len(note_meta):
                    nxt_nm = note_meta[nm_idx_in_meta + 1]
                    if (nxt_nm[3] == nm[3]
                            and any(ncx < bx <= sx1 + max(8.0, norm_dh * 0.45) for bx in bar_xs)):
                        _add_tie_after(nm[0])
                elif nm_idx_in_meta == len(note_meta) - 1 and sx1 >= nm[2] + max(3.0, norm_dh * 0.22):
                    row["has_outgoing_tie"] = True
        elif len(covered) >= 2 and sw >= bar_h * 0.45 and is_arch:
            pitches_cov = [nm[3] for nm in covered]
            if len(set(pitches_cov)) == 1 and not pitches_cov[0].startswith("0"):
                for ci in range(len(covered) - 1):
                    _add_tie_after(covered[ci][0])
            else:
                if (not covered[0][3].startswith("0")
                        and covered[0][3] == covered[1][3]
                        and covered[1][0] - covered[0][0] <= 3):
                    _add_tie_after(covered[0][0])
                i_start = covered[0][0]
                i_end = covered[-1][0]
                if not covered[0][3].startswith("0") and not covered[-1][3].startswith("0") and i_end > i_start:
                    slur_pairs.append((i_start, i_end))

    # 附着延长号 `^`（同时剥掉因延长号圆点误加的 `'`，并恢复被延长号点挤掉的真实低八度点 `,`，如 `7,^`！）
    for fi, lo_saved in fermata_targets.items():
        t = tokens[fi]
        if "'" in t:
            t = t.replace("'", "", 1)
            if lo_saved > 0 and "'" not in t and "," not in t:
                # 在音级数字之后补回真实低八度点 `,`
                for pos_c, ch_c in enumerate(t):
                    if ch_c in "1234567":
                        t = t[:pos_c + 1] + ("," * lo_saved) + t[pos_c + 1:]
                        break
        if not t.endswith("^"):
            t = t + "^"
        tokens[fi] = t

    # 附着三连音 `3(` ... `)`（精准包裹三连音 `— 3 —` 覆盖的 3 个连续音符）
    triplet_tok_indices: set[int] = set()
    for tcx, tx0, tx1 in sorted(triplet_centers, key=lambda z: z[0]):
        cov_t = [nm for nm in note_meta if tx0 - norm_dh * 0.65 <= (nm[1] + nm[2]) * 0.5 <= tx1 + norm_dh * 0.65]
        if len(cov_t) > 3:
            cov_t.sort(key=lambda nm: abs((nm[1] + nm[2]) * 0.5 - tcx))
            cov_t = sorted(cov_t[:3], key=lambda nm: nm[0])
        if len(cov_t) == 3 and cov_t[2][0] - cov_t[0][0] == 2:
            i0, i2 = cov_t[0][0], cov_t[2][0]
            if not any(k in triplet_tok_indices for k in range(i0, i2 + 1)):
                tokens[i0] = "3(" + tokens[i0]
                tokens[i2] = tokens[i2] + ")"
                for k in range(i0, i2 + 1):
                    triplet_tok_indices.add(k)

    # 附着圆滑线 `(` ... `)`（过滤交叉/嵌套残弧，避开已包裹的三连音）
    slur_pairs.sort(key=lambda p: (p[0], p[1] - p[0]))
    used_slur_end = -1
    for i_start, i_end in slur_pairs:
        if i_start <= used_slur_end:
            continue
        if any(k in triplet_tok_indices for k in range(i_start, i_end + 1)):
            continue
        if not tokens[i_start].startswith("(") and not tokens[i_end].endswith(")"):
            tokens[i_start] = "(" + tokens[i_start]
            end_k = i_end
            while end_k + 1 < len(tokens) and tokens[end_k + 1] == "-":
                end_k += 1
            tokens[end_k] = tokens[end_k] + ")"
            used_slur_end = end_k

    # 最后逆序插入同音连音 `~`（确保下标零漂移，绝不插到 `|` 后面）
    for ins in sorted(tie_targets, reverse=True):
        if tokens[ins] == "-":
            if ins + 1 >= len(tokens) or tokens[ins + 1] != "~":
                tokens.insert(ins + 1, "~")
                ul_scores.insert(ins + 1, (0.0, 1.0, 1.0))
        elif not tokens[ins].endswith("~"):
            tokens[ins] = tokens[ins] + "~"

    # 记录本行全部非休止音符中心 X（与 _normalize_row_rhythm 后的有音高记号严格一一对应）
    non_rest_xs = [(nm[1] + nm[2]) * 0.5 for nm in note_meta if not nm[3].startswith("0")]
    return tokens, ul_scores, non_rest_xs


_LYR_TRAIL = set("，。！？、；：…,.!?;:”）》」』")


def _split_cjk_syllables(text: str) -> list[str]:
    """把 RapidOCR 识别出的一段中文歌词拆为「单字+附着标点」列表，自动剥离段首 `1.`/`2.` 编号。"""
    s = re.sub(r"^\s*(?:\d+\s*[\.、]\s*)+", "", (text or "").strip())
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch.isspace():
            i += 1
            continue
        if "\u4e00" <= ch <= "\u9fff":
            buf = ch
            i += 1
            while i < n and s[i] in _LYR_TRAIL:
                buf += s[i]
                i += 1
            out.append(buf)
        elif ch in _LYR_TRAIL and out:
            out[-1] += ch
            i += 1
        else:
            i += 1
    return out


def _align_row_lyrics(tokens: list[str], non_rest_xs: list[float],
                      row_lyric_items: list[tuple[int, int, int, int, str]],
                      bar_h: float) -> list[str]:
    """把位于当前乐符行下方的 RapidOCR 歌词框按 Y 分段、按 X 逐字对齐到本行各小节的非休止音符，输出 `@w1`/`@w2` 行。"""
    if not row_lyric_items or not tokens:
        return []

    # 1) 提取本行所有小节中会生成独立 Note 对象的非休止音符 X 坐标（跳过同音连音 `~` 后续音！）
    #    严格与 jianpu.parse() 保持一致：行首 `|:` / `||` 等前置小节线不创建空小节，避免整行歌词右移 1 小节！
    bars_xs: list[list[float]] = [[]]
    pending_tie = False
    bar_has_content = False
    xi = 0
    for tk in tokens:
        if tk in _BAR_TOKENS:
            if bar_has_content:
                bars_xs.append([])
                bar_has_content = False
            continue
        if tk == "~":
            pending_tie = True
            continue
        if tk.startswith("[") or tk.startswith("{"):
            continue
        if set(tk) == {"-"} or tk == "-)":
            bar_has_content = True
            pending_tie = False
            continue
        has_trail_tie = tk.endswith("~")
        _pa, clean_tk, _sa = _split_affix(tk)
        if any(c in "01234567" for c in clean_tk):
            bar_has_content = True
        is_pitched = any(c in "1234567" for c in clean_tk)
        if is_pitched:
            tx = non_rest_xs[xi] if xi < len(non_rest_xs) else None
            xi += 1
            if not pending_tie and tx is not None:
                bars_xs[-1].append(tx)
            pending_tie = has_trail_tie
        else:
            pending_tie = False
    if len(bars_xs) > 1 and not bar_has_content and not bars_xs[-1]:
        bars_xs.pop()

    flat_slots: list[tuple[int, int, float]] = []  # (bar_i, note_i, x)
    for bi, xs in enumerate(bars_xs):
        for ni, x in enumerate(xs):
            flat_slots.append((bi, ni, x))
    if not flat_slots:
        return []

    # 2) 按 Y 中心聚类成多段歌词（第 1 段、第 2 段…）
    items_sorted = sorted(row_lyric_items, key=lambda it: (it[1] + it[3]) * 0.5)
    verse_rows: list[list[tuple[int, int, int, int, str]]] = []
    for it in items_sorted:
        cy = (it[1] + it[3]) * 0.5
        if not verse_rows:
            verse_rows.append([it])
            continue
        prev_cy = sum((p[1] + p[3]) * 0.5 for p in verse_rows[-1]) / len(verse_rows[-1])
        prev_h = sum((p[3] - p[1]) for p in verse_rows[-1]) / len(verse_rows[-1])
        if abs(cy - prev_cy) <= max(10.0, prev_h * 0.65):
            verse_rows[-1].append(it)
        else:
            verse_rows.append([it])

    w_lines: list[str] = []
    max_dist = max(48.0, bar_h * 2.4)
    for v_idx, v_items in enumerate(verse_rows[:3], 1):
        v_items.sort(key=lambda it: it[0])
        # 把每个框内的单字按框宽线性展开为 (x_est, syllable)
        char_pts: list[tuple[float, str]] = []
        for lx0, _ly0, lx1, _ly1, txt in v_items:
            syls = _split_cjk_syllables(txt)
            if not syls:
                continue
            w_box = max(8.0, float(lx1 - lx0))
            step = w_box / len(syls)
            for k, syl in enumerate(syls):
                char_pts.append((lx0 + (k + 0.5) * step, syl))
        if not char_pts:
            continue

        assigned: dict[tuple[int, int], str] = {}
        min_slot_idx = 0
        for cx, syl in char_pts:
            best_si = -1
            best_d = max_dist
            for si in range(min_slot_idx, len(flat_slots)):
                d = abs(flat_slots[si][2] - cx)
                if d < best_d:
                    best_d = d
                    best_si = si
            if best_si >= 0:
                bi, ni, _sx = flat_slots[best_si]
                assigned[(bi, ni)] = syl
                min_slot_idx = best_si + 1

        if not assigned:
            continue
        bar_strs: list[str] = []
        for bi, xs in enumerate(bars_xs):
            toks_w = [assigned.get((bi, ni), "/") for ni in range(len(xs))]
            bar_strs.append(" ".join(toks_w))
        w_lines.append(f"@w{v_idx} " + " | ".join(bar_strs) + " |")
    return w_lines


def _tok_beats(tok: str) -> float:
    _pa, t, _sa = _split_affix(tok)
    if not t or t in ("|", "||", "|:", ":|", ":||:", "~") or t.startswith("[") or t.startswith("{"):
        return 0.0
    if set(t) == {"-"}:
        return float(len(t))
    dotted = t.endswith(".")
    if dotted:
        t = t[:-1]
    ul = 0
    while t.endswith("_"):
        ul += 1
        t = t[:-1]
    dashes = 0
    while t.endswith("-"):
        dashes += 1
        t = t[:-1]
    base = (1.0 + dashes) if dashes else (1.0 / (2 ** ul))
    return base * (1.5 if dotted else 1.0)


def _split_affix(tok: str) -> tuple[str, str, str]:
    """把记号拆为 (前括号/三连音头 `3(`, 核心音符+时值, 后后缀 `)~^!>`)，便于安全增减 `_`。"""
    i = 0
    while i < len(tok):
        if tok[i:i + 2] == "3(":
            i += 2
        elif tok[i] == "(":
            i += 1
        else:
            break
    j = len(tok)
    while j > i and tok[j - 1] in ")~^!>":
        j -= 1
    return tok[:i], tok[i:j], tok[j:]


def _normalize_row_rhythm(tokens: list[str], ul_scores: list,
                          cur_bar_len: float,
                          default_meter: tuple[int, int] = (4, 4),
                          is_first_row_of_song: bool = False) -> tuple[list[str], float]:
    """对识别出的每个小节做基于真实视觉墨迹证据的节拍纠偏（响应 `[M:x/y]` 变拍、支持三连音 `3(...)`，保留 `(` `)` `^` `~`）。"""
    out: list[str] = []
    cur: list[str] = []
    cur_sc: list[tuple[float, float, float]] = []
    bl = cur_bar_len
    def_bl = default_meter[0] * 4.0 / max(default_meter[1], 1)
    bar_idx_in_row = 0

    def _ev(x) -> tuple[float, float, float]:
        if isinstance(x, tuple) and len(x) >= 3:
            return (float(x[0]), float(x[1]), float(x[2]))
        return (float(x or 0.0), 1.0, 1.0)

    def _ul_cnt(core: str) -> int:
        c = core[:-1] if core.endswith(".") else core
        k = 0
        while c.endswith("_"):
            k += 1
            c = c[:-1]
        return k

    def _is_plain_note(core: str) -> bool:
        return bool(core) and core[0] in "01234567#b=" and "-" not in core

    def _bar_beats(bar_toks: list[str]) -> tuple[float, list[bool]]:
        tot = 0.0
        in_tr = False
        tr_flags: list[bool] = []
        for tk in bar_toks:
            pa, _ca, sa = _split_affix(tk)
            if "3(" in pa:
                in_tr = True
            tr_flags.append(in_tr)
            b = _tok_beats(tk)
            if in_tr:
                b *= (2.0 / 3.0)
            tot += b
            if in_tr and ")" in sa:
                in_tr = False
        return tot, tr_flags

    def _set_ul(tok: str, delta_ul: int) -> str | None:
        pa, ca, sa = _split_affix(tok)
        if not _is_plain_note(ca):
            return None
        dotted = ca.endswith(".")
        base = ca[:-1] if dotted else ca
        cur_u = 0
        while base.endswith("_"):
            cur_u += 1
            base = base[:-1]
        nxt_u = cur_u + delta_ul
        if nxt_u < 0 or nxt_u > 3:
            return None
        return pa + base + ("_" * nxt_u) + ("." if dotted else "") + sa

    def flush(bar: list[str], scs: list[tuple[float, float, float]], close_tok: str | None,
              target_bl: float, ending_toks: list[str] | None = None) -> float:
        nonlocal bar_idx_in_row
        had_barline = close_tok is not None
        if not bar:
            if ending_toks:
                out.extend(ending_toks)
            if close_tok:
                if out and out[-1] in _BAR_TOKENS:
                    out[-1] = _merge_bar_tokens(out[-1], close_tok)
                elif out or close_tok != "|":
                    # 行首普通 `|` 无实际意义可丢弃，但 `|:` / `:|` / `||` 必须保留（否则反复起点丢失）
                    out.append(close_tok)
            return target_bl
        cur_b_i = bar_idx_in_row
        bar_idx_in_row += 1
        has_explicit_m = any(t.startswith("[M:") for t in bar)
        total, tr_flags = _bar_beats(bar)
        if (not has_explicit_m and abs(target_bl - def_bl) > 0.5
                and (abs(total - def_bl) <= 0.85 or abs(total - def_bl) + 0.35 < abs(total - target_bl))):
            bar.insert(0, f"[M:{default_meter[0]}/{default_meter[1]}]")
            scs.insert(0, (0.0, 1.0, 1.0))
            tr_flags.insert(0, False)
            target_bl = def_bl
        elif (not has_explicit_m and abs(target_bl - 4.0) < 1e-4
              and abs(total - 2.0) < 1e-4 and had_barline
              and not (is_first_row_of_song and cur_b_i == 0)):
            bar.insert(0, "[M:2/4]")
            scs.insert(0, (0.0, 1.0, 1.0))
            tr_flags.insert(0, False)
            target_bl = 2.0

        diff = round(total - target_bl, 4)
        has_triplet = any(tr_flags)

        # 1) 多 0.25 拍：前附点八分后接八分 (`1'_. 2'_` → `1'_. 2'__`)，或墨迹最厚的单八分补为十六分
        if abs(diff - 0.25) < 1e-4:
            for i in range(len(bar) - 1):
                if tr_flags[i] or tr_flags[i + 1]:
                    continue
                _pa, ca, _sa = _split_affix(bar[i])
                pb, cb, sb = _split_affix(bar[i + 1])
                if ca.endswith("_.") and cb.endswith("_") and not cb.endswith("__"):
                    bar[i + 1] = pb + cb + "_" + sb
                    diff = 0.0
                    break
            if abs(diff - 0.25) < 1e-4:
                cands_8 = [(scs[i][0], i) for i in range(len(bar))
                           if not tr_flags[i] and _ul_cnt(_split_affix(bar[i])[1]) == 1 and "." not in _split_affix(bar[i])[1]]
                if cands_8:
                    cands_8.sort(key=lambda x: -x[0])
                    ti = cands_8[0][1]
                    nt = _set_ul(bar[ti], +1)
                    if nt:
                        bar[ti] = nt
                        diff = 0.0

        # 1b) 少 0.25 拍：奇数连续十六分退一条横线（典型前八后十六），或墨迹最薄的十六分退为八分
        elif abs(diff + 0.25) < 1e-4:
            cands_16: list[tuple[int, float, int]] = []
            i = 0
            while i < len(bar):
                _p, c_i, _s = _split_affix(bar[i])
                if not tr_flags[i] and c_i.endswith("__") and not c_i.endswith("___") and "." not in c_i:
                    j = i
                    while j + 1 < len(bar):
                        _pj, c_j, _sj = _split_affix(bar[j + 1])
                        if not tr_flags[j + 1] and c_j.endswith("__") and not c_j.endswith("___") and "." not in c_j:
                            j += 1
                        else:
                            break
                    if (j - i + 1) % 2 == 1:
                        cands_16.append((0, scs[i][0], i))
                        if j > i:
                            cands_16.append((1, scs[j][0], j))
                    i = j + 1
                else:
                    i += 1
            if cands_16:
                cands_16.sort(key=lambda x: (x[0], x[1]))
                ti = cands_16[0][2]
                pt, ct, st = _split_affix(bar[ti])
                bar[ti] = pt + ct[:-1] + st
                diff = 0.0

        # 1c) 少 0.375 拍：附点十六分 `1'__.` → 附点八分 `1'_.`
        elif abs(diff + 0.375) < 1e-4:
            for i in range(len(bar)):
                if tr_flags[i]:
                    continue
                pa, ca, sa = _split_affix(bar[i])
                if ca.endswith("__.") and not ca.endswith("___."):
                    bar[i] = pa + ca[:-3] + "_." + sa
                    diff = 0.0
                    break

        # 2) 少 0.50 拍：
        #    (a) 存在一对十六分 (`3__ 5__` → `3_ 5_`)；
        #    (b) 存在仅擦边覆盖的单个八分音符（ul_cov < 0.72 或奇数个独立八分中墨迹最薄者 → 四分音符）；
        #    (c) 明确小节线闭合且末尾是长音附点 `6,.` 实为 `6, -`（误把延音 `-` 当成 `.`）
        elif abs(diff + 0.50) < 1e-4:
            fixed = False
            for i in range(len(bar) - 1):
                if tr_flags[i] or tr_flags[i + 1]:
                    continue
                pa, ca, sa = _split_affix(bar[i])
                pb, cb, sb = _split_affix(bar[i + 1])
                if (ca.endswith("__") and not ca.endswith("___")
                        and cb.endswith("__") and not cb.endswith("___")):
                    bar[i] = pa + ca[:-1] + sa
                    bar[i + 1] = pb + cb[:-1] + sb
                    diff = 0.0
                    fixed = True
                    break
            if not fixed:
                # 优先检查被邻音横线轻微串边的单个八分音符
                edge_8 = []
                for i in range(len(bar)):
                    if tr_flags[i]:
                        continue
                    _pa, ca, _sa = _split_affix(bar[i])
                    if ca.endswith("_") and not ca.endswith("__") and "." not in ca:
                        edge_8.append((scs[i][1], scs[i][0], i))
                if len(edge_8) % 2 == 1:
                    edge_8.sort(key=lambda x: (x[0], x[1]))
                    ti = edge_8[0][2]
                    nt = _set_ul(bar[ti], -1)
                    if nt:
                        bar[ti] = nt
                        diff = 0.0
                        fixed = True
            if not fixed:
                # 检查单个附点四分音符（可能是短延音线 `-` 被误认成附点 `.`，如 `6,.` → `6, -`）
                dot_q = [i for i in range(len(bar))
                         if not tr_flags[i] and _is_plain_note(_split_affix(bar[i])[1])
                         and _split_affix(bar[i])[1].endswith(".") and "_" not in _split_affix(bar[i])[1]]
                if len(dot_q) == 1:
                    ti = dot_q[0]
                    pa, ca, sa = _split_affix(bar[ti])
                    if "~" in sa:
                        bar[ti] = pa + ca[:-1] + sa.replace("~", "")
                        bar.insert(ti + 1, "-")
                        bar.insert(ti + 2, "~")
                        scs.insert(ti + 1, (0.0, 1.0, 1.0))
                        scs.insert(ti + 2, (0.0, 1.0, 1.0))
                        tr_flags.insert(ti + 1, False)
                        tr_flags.insert(ti + 2, False)
                    else:
                        bar[ti] = pa + ca[:-1] + sa
                        bar.insert(ti + 1, "-")
                        scs.insert(ti + 1, (0.0, 1.0, 1.0))
                        tr_flags.insert(ti + 1, False)
                    diff = 0.0

        # 3) 多 0.50 拍：
        #    (a) 优先按墨迹厚度挑一对八分升级为十六分（放宽至 len(bar) >= 5）；
        #    (b) 若有墨迹较厚的单四分音符紧邻单八分音符（形成 2 个八分拍对），补为八分音符
        elif abs(diff - 0.50) < 1e-4:
            cands: list[tuple[float, int]] = []
            if len(bar) >= 5:
                for i in range(len(bar) - 1):
                    if tr_flags[i] or tr_flags[i + 1]:
                        continue
                    _pa, ca, _sa = _split_affix(bar[i])
                    _pb, cb, _sb = _split_affix(bar[i + 1])
                    if (ca.endswith("_") and not ca.endswith("__")
                            and cb.endswith("_") and not cb.endswith("__")):
                        cands.append((scs[i][0] + scs[i + 1][0], i))
            if cands:
                cands.sort(key=lambda x: (-x[0], -x[1]))
                bi = cands[0][1]
                pa, ca, sa = _split_affix(bar[bi])
                pb, cb, sb = _split_affix(bar[bi + 1])
                bar[bi] = pa + ca + "_" + sa
                bar[bi + 1] = pb + cb + "_" + sb
                diff = 0.0
            else:
                q_cands = []
                for i in range(len(bar)):
                    if tr_flags[i]:
                        continue
                    _pa, ca, _sa = _split_affix(bar[i])
                    if _is_plain_note(ca) and _ul_cnt(ca) == 0 and "." not in ca and scs[i][0] >= 1.0:
                        q_cands.append((scs[i][0], i))
                if q_cands:
                    q_cands.sort(key=lambda x: -x[0])
                    ti = q_cands[0][1]
                    nt = _set_ul(bar[ti], +1)
                    if nt:
                        bar[ti] = nt
                        diff = 0.0

        # 4) 多 1.00 拍（如 5 拍/4 拍）：优先把墨迹最厚的相邻一对四分音符补为八分对（漏认淡单减时线），其次两对八分补十六分
        elif abs(diff - 1.0) < 1e-4 and had_barline:
            q_pairs = []
            for i in range(len(bar) - 1):
                if tr_flags[i] or tr_flags[i + 1]:
                    continue
                _pa, ca, _sa = _split_affix(bar[i])
                _pb, cb, _sb = _split_affix(bar[i + 1])
                if (_is_plain_note(ca) and _ul_cnt(ca) == 0 and "." not in ca
                        and _is_plain_note(cb) and _ul_cnt(cb) == 0 and "." not in cb):
                    ink_pair = scs[i][0] + scs[i + 1][0]
                    if ink_pair >= 1.5:
                        q_pairs.append((ink_pair, i))
            if q_pairs:
                q_pairs.sort(key=lambda x: -x[0])
                bi = q_pairs[0][1]
                bar[bi] = _set_ul(bar[bi], +1) or bar[bi]
                bar[bi + 1] = _set_ul(bar[bi + 1], +1) or bar[bi + 1]
                diff = 0.0

        # 5) 明确小节线闭合的 3/4 或 4/4 小节整整缺 1 拍（支持 `5` → `5 -` 以及 `1 - -` → `1 - - -`！）
        elif abs(diff + 1.0) < 1e-4 and had_barline and target_bl >= 3.0 and len(bar) >= 1:
            if bar[-1] == "-":
                bar.append("-")
                scs.append((0.0, 1.0, 1.0))
                diff = 0.0
            elif bar[-1] == "-)":
                bar[-1] = "-"
                bar.append("-)")
                scs.append((0.0, 1.0, 1.0))
                diff = 0.0
            else:
                pa, ca, sa = _split_affix(bar[-1])
                if ca and ca[0] in "1234567#b=" and "_" not in ca and "." not in ca:
                    if "~" in sa:
                        sa_clean = sa.replace("~", "")
                        bar[-1] = pa + ca + sa_clean
                        bar.extend(["-", "~"])
                        scs.extend([(0.0, 1.0, 1.0), (0.0, 1.0, 1.0)])
                    else:
                        bar.append("-")
                        scs.append((0.0, 1.0, 1.0))
                    diff = 0.0

        # 6) 兜底：若仍差 0.25~1.75 拍（如单节同时有两处减时线漏/误判），按视觉墨迹证据做最小代价精确配平 DP（最多动 3 个音）
        if had_barline and not has_triplet and 0.12 < abs(diff) <= 1.75 and len(bar) >= 3:
            target_q = int(round(target_bl * 8))  # 以 1/8 拍（三十二分）为单位做整数 DP
            # 为每个位置生成候选 (delta_ul, new_q, cost)
            note_opts: list[list[tuple[int, int, float]]] = []
            for i, tok in enumerate(bar):
                q0 = int(round(_tok_beats(tok) * 8))
                opts = [(0, q0, 0.0)]
                _pa, ca, _sa = _split_affix(tok)
                if _is_plain_note(ca) and "." not in ca:
                    u0 = _ul_cnt(ca)
                    ink_v, cov_v, _oc = scs[i]
                    if u0 < 2:
                        # 增一条减时线：若下方确实有较厚墨迹则代价低，否则代价高
                        c_add = 1.0 + max(0.0, 4.5 - ink_v) * 0.45
                        opts.append((+1, max(1, q0 // 2), c_add))
                    if u0 > 0:
                        # 减一条减时线：若墨迹薄或覆盖率低则代价低
                        c_sub = 1.1 + ink_v * 0.35 + cov_v * 0.6
                        opts.append((-1, q0 * 2, c_sub))
                note_opts.append(opts)

            # DP: state = (q_sum, edits_used) -> (min_cost, choice_list)
            dp: dict[tuple[int, int], tuple[float, list[int]]] = {(0, 0): (0.0, [])}
            max_edits = 3
            for opts in note_opts:
                nxt_dp: dict[tuple[int, int], tuple[float, list[int]]] = {}
                for (qs, ed), (cost_so_far, path) in dp.items():
                    for du, q_add, c_add in opts:
                        ed2 = ed + (1 if du != 0 else 0)
                        if ed2 > max_edits:
                            continue
                        qs2 = qs + q_add
                        if qs2 > target_q + 8:
                            continue
                        c2 = cost_so_far + c_add
                        st2 = (qs2, ed2)
                        if st2 not in nxt_dp or c2 < nxt_dp[st2][0]:
                            nxt_dp[st2] = (c2, path + [du])
                dp = nxt_dp

            best_sol = None
            for ed in range(1, max_edits + 1):
                cand_s = dp.get((target_q, ed))
                if cand_s is not None and (best_sol is None or cand_s[0] < best_sol[0]):
                    best_sol = cand_s
            # 仅在视觉证据代价合理（平均每处修改代价不太离谱）时采纳
            if best_sol is not None and best_sol[0] <= 7.8:
                for i, du in enumerate(best_sol[1]):
                    if du != 0:
                        nt = _set_ul(bar[i], du)
                        if nt:
                            bar[i] = nt

        if ending_toks:
            out.extend(ending_toks)
        out.extend(bar)
        if close_tok:
            out.append(close_tok)
        return target_bl

    pending_endings: list[str] = []
    for t, sc in zip(tokens, ul_scores):
        ev = _ev(sc)
        if t.startswith("[M:") and t.endswith("]"):
            inner = t[3:-1]
            if "/" in inner:
                a_s, b_s = inner.split("/", 1)
                if a_s.isdigit() and b_s.isdigit() and int(b_s) > 0:
                    bl = int(a_s) * 4.0 / int(b_s)
            cur.append(t)
            cur_sc.append((0.0, 1.0, 1.0))
        elif t in _BAR_TOKENS:
            bl = flush(cur, cur_sc, t, bl, pending_endings)
            pending_endings = []
            cur = []
            cur_sc = []
        elif _ENDING_TOK_RE.match(t):
            # 跳房子记号必须落在本小节开头（解析器按「当前已闭合小节数」定位房子起始小节）
            pending_endings.append(t)
        else:
            cur.append(t)
            cur_sc.append(ev)
    if cur or pending_endings:
        bl = flush(cur, cur_sc, None, bl, pending_endings)
    return out, bl


def _resolve_bar_accidentals(rows_tokens: list[list[str]]) -> list[list[str]]:
    """结算整曲/单节内的临时升降号（`#`/`b`）与显式还原记号（`=` 对应 `♮`）：
    - 遇到显式还原记号 `=` 时，清除该小节同音级（同八度）的临时升降状态并去掉 `=` 输出自然音；
    - 若谱面存在显式还原记号 `=`（正规简谱排版规范），同小节内同一音级在出现 `#`/`b` 后、
      遇 `=` 或小节线之前自动延续该升降记号，确保 `1 #4 4 ♮4` 等记法与乐理完全一致；
    - 若谱面通篇无任何 `=`，按逐音直译输出，不凭空给未标注记号加升降。
    """
    has_formal_naturals = any(
        _split_affix(t)[1].startswith("=")
        for row in rows_tokens for t in row
    )
    resolved: list[list[str]] = []
    for row in rows_tokens:
        bar_acc: dict[tuple[str, str], str] = {}
        out_r: list[str] = []
        for tok in row:
            if tok in ("|", "||", "|:", ":|", ":||:"):
                bar_acc.clear()
                out_r.append(tok)
                continue
            if tok.startswith("[M:") or tok in ("-", "~"):
                out_r.append(tok)
                continue
            pre, body, suf = _split_affix(tok)
            if not body:
                out_r.append(tok)
                continue
            acc = body[0] if body[0] in ("#", "b", "=") else ""
            rest = body[1:] if acc else body
            if not rest or rest[0] not in "1234567":
                out_r.append(tok)
                continue
            deg = rest[0]
            oct_s = "".join(c for c in rest[1:] if c in "',")
            key_no = (deg, oct_s)
            if acc == "=":
                bar_acc.pop(key_no, None)
                out_r.append(f"{pre}{rest}{suf}")
            elif acc in ("#", "b"):
                bar_acc[key_no] = acc
                out_r.append(tok)
            elif has_formal_naturals and key_no in bar_acc:
                out_r.append(f"{pre}{bar_acc[key_no]}{rest}{suf}")
            else:
                out_r.append(tok)
        resolved.append(out_r)
    return resolved


def ocr_jianpu_pages(paths: list[str], fallback_title: str = "识别简谱") -> dict:
    """对一页或多页简谱图片执行 CV 精分割 + 孤立数字识别，返回简谱文本与元信息。"""
    import cv2
    from rapidocr import RapidOCR

    if not paths:
        raise RuntimeError("未提供任何简谱图片路径。")

    det_ocr = RapidOCR()
    rec_ocr = lambda bgr: det_ocr(bgr, use_det=False, use_cls=False, use_rec=True)

    title = fallback_title
    key = "C"
    meter = (4, 4)
    tempo = 96
    cur_bar_len: float | None = None
    all_rows_tokens: list[tuple[list[str], list[str]]] = []
    all_rows_out_tie: list[bool] = []
    bar_bboxes: list[dict] = []
    warnings: list[str] = []

    for page_idx, path in enumerate(paths):
        img_raw = _imread_unicode(path)
        # 整页自动水平纠偏（~15ms）：彻底消除拍照/扫描 0.2°~5° 倾斜引发的小节线丢失、减时线断裂与高低音点漂移！
        img, gray_deskew, _skew_deg = _deskew_image(img_raw)
        # 清除正文中的红/蓝/绿彩色批注（如红字和弦级数、红花括号），避免转为灰度后污染高八度点与音符
        cleaned_img = _clean_bgr_for_music(img, top_skip_ratio=(0.08 if page_idx == 0 else 0.0))
        gray = gray_deskew if cleaned_img is img else cv2.cvtColor(cleaned_img, cv2.COLOR_BGR2GRAY)
        img = cleaned_img
        H, W = gray.shape
        ink = _make_ink(gray)
        # 预计算整页纠偏逆矩阵（符号必须为 -_skew_deg，才能精确映射回原图坐标）
        M_inv = cv2.getRotationMatrix2D((W * 0.5, H * 0.5), -_skew_deg, 1.0) if abs(_skew_deg) >= 0.15 else None

        # 仅第 1 页需要预扫乐符行顶边（防止把第 1 行乐符下方的歌词误当页眉曲名）
        if page_idx == 0:
            pre_rows = _find_music_rows(ink, 0, [])
            first_music_y0 = int(pre_rows[0]["y0"]) if pre_rows else int(H * 0.25)
        else:
            first_music_y0 = int(H * 0.25)

        # 全页 OCR：只用来提页眉元信息与定位中文歌词行
        res = det_ocr(img)
        boxes = getattr(res, "boxes", None)
        txts = getattr(res, "txts", None)
        scores = getattr(res, "scores", None)
        if boxes is None or txts is None:
            boxes, txts, scores = [], [], []
        elif scores is None:
            scores = [1.0] * len(txts)

        lyric_boxes: list[tuple[int, int, int, int]] = []
        lyric_items: list[tuple[int, int, int, int, str]] = []
        header_bottom = 0
        best_title_score = 0.0

        for box, txt, sc in zip(boxes, txts, scores):
            if not txt or float(sc) < 0.35:
                continue
            xs = [int(p[0]) for p in box]
            ys = [int(p[1]) for p in box]
            x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
            s = str(txt).strip()
            s_nospace = re.sub(r"\s+", "", s)
            cjk = sum(1 for c in s_nospace if "\u4e00" <= c <= "\u9fff")

            if y0 < int(H * 0.22):
                if page_idx == 0:
                    mk = _KEY_HDR_RE.search(s)
                    if mk:
                        key = _normalize_key(mk.group(1))
                        if y0 < first_music_y0 - 2:
                            header_bottom = max(header_bottom, min(y1 + 4, first_music_y0 - 4))
                    mm = _METER_HDR_RE.search(s)
                    if not mm and x0 < W * 0.48:
                        mm = _METER_STACK_RE.match(s)
                    if mm:
                        meter = (int(mm.group(1)), int(mm.group(2)))
                        if y0 < first_music_y0 - 2:
                            header_bottom = max(header_bottom, min(y1 + 4, first_music_y0 - 4))
                    mt = _TEMPO_HDR_RE.search(s)
                    if mt:
                        tv = int(mt.group(1))
                        if 40 <= tv <= 220:
                            tempo = tv
                            if y0 < first_music_y0 - 2:
                                header_bottom = max(header_bottom, min(y1 + 4, first_music_y0 - 4))
                    cx = (x0 + x1) * 0.5
                    bh = float(y1 - y0)
                    if (cjk >= 2 and abs(cx - W * 0.5) < W * 0.28 and y0 < min(int(H * 0.14), first_music_y0 - 6)
                            and not _CREDIT_HDR_RE.search(s)):
                        # 副标题（如“电影《…》主题曲”“（…）”）降权，主标题字号更大且更靠上
                        is_sub = bool(re.search(r"电影|主题曲|插曲|片尾曲|^[（(【《]", s_nospace))
                        t_sc = bh * (0.45 if is_sub else 1.0) + max(0.0, (H * 0.14 - y0) * 0.08)
                        if t_sc > best_title_score:
                            best_title_score = t_sc
                            title = s_nospace if len(s_nospace) <= 12 else s
                        header_bottom = max(header_bottom, min(y1 + 4, first_music_y0 - 4))
                    # 仅对明确词曲作者署名行推进 header_bottom，绝不误伤正文第一行歌词（如歌词含“词/曲”字）
                    if y0 < min(int(H * 0.17), first_music_y0 - 4) and _CREDIT_HDR_RE.search(s) and cjk <= 14:
                        header_bottom = max(header_bottom, min(y1 + 4, first_music_y0 - 4))

            if cjk >= 1:
                # 防止 RapidOCR 将极矮宽的减时线误读为 "一/二/三"，或把含 ♯/♮ 的旋律行误读成含 "日/中/井" 的假歌词框；
                # 同时过滤行内速度/表情术语（如 "♩=56 Adagio(柔板)"、"结束句"、"转 1=bB"），防止其遮挡/削掉下方小节线！
                bh_b = max(1, y1 - y0)
                bw_b = max(1, x1 - x0)
                n_mdig = sum(1 for c in s if c in "01234567|-")
                if n_mdig >= 2 and cjk <= max(2, n_mdig // 2):
                    continue
                if re.search(r"(?:Adagio|Andante|Allegro|Moderato|rit\.|结束句|柔板|行板|渐慢|渐弱|渐强|转\s*1\s*=|间奏)", s, re.IGNORECASE):
                    continue
                if s in ("一", "二", "三") and bh_b <= 22 and bw_b / bh_b >= 1.25 and float(sc) < 0.88:
                    continue
                if s in ("日", "中", "井", "口") and bw_b / bh_b <= 0.65 and float(sc) < 0.78:
                    continue
                lyric_boxes.append((x0, y0, x1, y1))
                lyric_items.append((x0, y0, x1, y1, s))

        # 寻找乐符行（竖直小节线聚类）
        music_rows = _find_music_rows(ink, header_bottom, lyric_boxes)
        if not music_rows:
            warnings.append(f"第 {page_idx + 1} 页未定位到乐符行")
            continue

        if cur_bar_len is None:
            cur_bar_len = meter[0] * 4.0 / max(meter[1], 1)
        for r_idx, r in enumerate(music_rows):
            toks, ul_scores, tok_xs = _parse_music_row(gray, ink, r, lyric_boxes, rec_ocr)
            toks, cur_bar_len = _normalize_row_rhythm(
                toks, ul_scores, cur_bar_len, default_meter=meter,
                is_first_row_of_song=(page_idx == 0 and r_idx == 0),
            )
            note_cnt = sum(
                1 for t in toks
                if not t.startswith("[") and not t.startswith("{")
                and any(ch in "01234567" for ch in _split_affix(t)[1])
            )
            if note_cnt >= 2:
                next_y0 = music_rows[r_idx + 1]["y0"] if r_idx + 1 < len(music_rows) else int(H * 0.96)
                row_lyrs = [
                    it for it in lyric_items
                    if it[1] > header_bottom and r["y1"] - 4 <= (it[1] + it[3]) * 0.5 < next_y0 - 4
                ]
                w_lines = _align_row_lyrics(toks, tok_xs, row_lyrs, max(16.0, float(r["y1"] - r["y0"])))
                all_rows_tokens.append((toks, w_lines))
                all_rows_out_tie.append(bool(r.get("has_outgoing_tie")))
                # 记录每小节在原图上的精确裁剪框（严格使用非休止音符游标 + 真实小节线 X，
                # 彻底避免 tok_xs 错位串节，并避免顶边切入上一行歌词，纠偏时反变换回原图坐标）
                row_h = max(18, int(r["y1"] - r["y0"]))
                prev_row_y1 = music_rows[r_idx - 1]["y1"] if r_idx > 0 else header_bottom
                prev_lyr_bot = max(
                    (it[3] for it in lyric_items if prev_row_y1 <= (it[1] + it[3]) * 0.5 < r["y0"] - 4),
                    default=prev_row_y1,
                )
                by_top = max(0, prev_lyr_bot + 2 if prev_lyr_bot > 0 else 0, int(r["y0"] - row_h * 0.78))
                by_top = min(by_top, max(0, int(r["y0"] - row_h * 0.25)))
                # 严守 next_y0 上边界，避免无歌词紧凑排版的裁图向下切进下一行乐符！
                by_bot = min(H, max(int(r["y1"] + row_h * 0.35), min(next_y0 - 3, int(r["y1"] + row_h * 2.5))))
                bar_xs_sorted = sorted(float(b[0]) for b in (r.get("bars") or []))

                def _unskew_box(x0_d: int, y0_d: int, x1_d: int, y1_d: int) -> tuple[int, int, int, int]:
                    if M_inv is None:
                        return x0_d, y0_d, x1_d, y1_d
                    pts = [(x0_d, y0_d), (x1_d, y0_d), (x0_d, y1_d), (x1_d, y1_d)]
                    ox = [M_inv[0, 0] * px + M_inv[0, 1] * py + M_inv[0, 2] for px, py in pts]
                    oy = [M_inv[1, 0] * px + M_inv[1, 1] * py + M_inv[1, 2] for px, py in pts]
                    return (
                        max(0, int(round(min(ox)))),
                        max(0, int(round(min(oy)))),
                        min(W, int(round(max(ox)))),
                        min(H, int(round(max(oy)))),
                    )

                def _emit_bar_box(cur_xs_b: list[float], left_lim: float) -> float:
                    if cur_xs_b:
                        mn_x = min(cur_xs_b)
                        mx_x = max(cur_xs_b)
                        # 找紧贴本小节左侧/右侧的真实竖直小节线，绝不越线侵入邻小节！
                        left_bars = [bx for bx in bar_xs_sorted if bx < mn_x - 2]
                        right_bars = [bx for bx in bar_xs_sorted if bx > mx_x + 2]
                        if left_bars:
                            bx0_f = max(left_lim, left_bars[-1] + 2.0)
                        else:
                            bx0_f = max(0.0, min(left_lim, mn_x - row_h * 0.75))
                        if right_bars:
                            bx1_f = right_bars[0] - 2.0
                            next_left = right_bars[0] + 2.0
                        else:
                            bx1_f = min(float(W), mx_x + row_h * 0.90)
                            next_left = bx1_f
                    else:
                        # 全休止小节（如 `0 0 0 0 |`）：沿用小节线边界，防止后续所有 bar_bboxes 索引错位
                        bx0_f = max(0.0, left_lim)
                        right_bars = [bx for bx in bar_xs_sorted if bx > bx0_f + 8.0]
                        if right_bars:
                            bx1_f = right_bars[0] - 2.0
                            next_left = right_bars[0] + 2.0
                        else:
                            bx1_f = min(float(W), bx0_f + max(40.0, row_h * 3.0))
                            next_left = bx1_f
                    ux0, uy0, ux1, uy1 = _unskew_box(
                        max(0, int(bx0_f)), by_top,
                        min(W, max(int(bx0_f) + 16, int(bx1_f))), max(by_top + 16, by_bot),
                    )
                    bar_bboxes.append({
                        "page": page_idx, "x0": ux0, "y0": uy0,
                        "x1": max(ux0 + 16, ux1), "y1": max(uy0 + 16, uy1),
                        "img_w": W, "img_h": H,
                    })
                    return next_left

                nr_idx = 0
                cur_xs: list[float] = []
                cur_has_note = False
                seg_left = max(0.0, float(tok_xs[0] - row_h * 0.75)) if tok_xs else 0.0
                for tk_s in toks:
                    if tk_s in _BAR_TOKENS:
                        if cur_has_note:
                            seg_left = _emit_bar_box(cur_xs, seg_left)
                        cur_xs = []
                        cur_has_note = False
                    elif tk_s.startswith("[") or tk_s.startswith("{") or tk_s in ("-", "~"):
                        continue
                    else:
                        _pa_s, core_s, _sa_s = _split_affix(tk_s)
                        core_d = "".join(c for c in core_s if c in "01234567")
                        if core_d:
                            cur_has_note = True
                            if core_d != "0" and nr_idx < len(tok_xs):
                                cur_xs.append(float(tok_xs[nr_idx]))
                                nr_idx += 1
                if cur_has_note:
                    _emit_bar_box(cur_xs, seg_left)

    if not all_rows_tokens:
        raise RuntimeError("未能从图片中识别出简谱音符。若这是五线谱，请改选『五线谱』模式。")

    # 统一结算小节内临时升降记号与显式还原记号 `=`（♮），确保跨行同音延音比较一致
    resolved_rows = _resolve_bar_accidentals([rt for rt, _wl in all_rows_tokens])
    all_rows_tokens = [(rt, wl) for rt, (_old, wl) in zip(resolved_rows, all_rows_tokens)]

    # 补全跨行延音线 `~`（行尾存在向右延伸的开放延音弧，且下一行首音与本行末音完全同音高时接续 `~`）
    def _tok_pitch_sig(tok: str) -> str:
        _pa, body, _sa = _split_affix(tok)
        if not body or body in ("-", "~") or body.startswith("[") or body.startswith("{"):
            return ""
        sig = "".join(c for c in body if c in "#b01234567',")
        return "" if (not sig or sig.startswith("0")) else sig

    for ri in range(len(all_rows_tokens) - 1):
        if not all_rows_out_tie[ri]:
            continue
        rt_cur = all_rows_tokens[ri][0]
        rt_nxt = all_rows_tokens[ri + 1][0]
        last_idx = -1
        last_sig = ""
        for k in range(len(rt_cur) - 1, -1, -1):
            sg = _tok_pitch_sig(rt_cur[k])
            if sg:
                last_idx = k
                last_sig = sg
                break
        first_sig = ""
        for tk in rt_nxt:
            sg = _tok_pitch_sig(tk)
            if sg:
                first_sig = sg
                break
        if last_idx >= 0 and last_sig and last_sig == first_sig:
            ins_k = last_idx
            while ins_k + 1 < len(rt_cur) and rt_cur[ins_k + 1] in ("-", "-)"):
                ins_k += 1
            if not rt_cur[ins_k].endswith("~") and (ins_k + 1 >= len(rt_cur) or rt_cur[ins_k + 1] != "~"):
                if rt_cur[ins_k] in ("-", "-)"):
                    rt_cur.insert(ins_k + 1, "~")
                else:
                    rt_cur[ins_k] = rt_cur[ins_k] + "~"

    # 跨行合并同一条小节线：上一行末尾的小节线与下一行开头的小节线实为同一处
    # （如行尾 `:|` 紧接下一行行首 `|:` 必须合并成 `:||:`，否则后一个记号会覆盖前一个）
    for ri_m in range(len(all_rows_tokens) - 1):
        cur_rt = all_rows_tokens[ri_m][0]
        nxt_rt = all_rows_tokens[ri_m + 1][0]
        if cur_rt and nxt_rt and cur_rt[-1] in _BAR_TOKENS and nxt_rt[0] in _BAR_TOKENS:
            cur_rt[-1] = _merge_bar_tokens(cur_rt[-1], nxt_rt[0])
            del nxt_rt[0]

    # 按调号主音高度选择舒适音区（C..F 用 5 八度，F#/G/A/bB/B 用 4 八度，避免 bB/A 调高音音符飙到 6~7 八度）
    _high_keys = {"F#", "#F", "bG", "Gb", "G", "bA", "Ab", "A", "bB", "Bb", "B"}
    def_oct = 4 if key in _high_keys else 5

    lines = [
        f"@title {title}",
        f"@tempo {tempo}",
        f"@meter {meter[0]}/{meter[1]}",
        f"@key {key}",
        f"@octave {def_oct}",
        "# 由简谱图片 CV+OCR 识别，建议先点『仅听原谱』核对，谱面任意位置均可直接点改",
        "",
    ]
    for rtoks, w_lines in all_rows_tokens:
        lines.append(" ".join(rtoks))
        lines.extend(w_lines)

    text = "\n".join(lines) + "\n"
    return {
        "title": title,
        "key": key,
        "meter": list(meter),
        "tempo": tempo,
        "rows": len(all_rows_tokens),
        "warnings": warnings,
        "bar_bboxes": bar_bboxes,
        "text": text,
    }


def ocr_bar_crop(path: str, meter: tuple[int, int] = (4, 4)) -> dict:
    """对单小节裁剪图执行自动纠偏 + 2x 高精放大 + CV 精分割重识，返回该小节的简谱记号与歌词。"""
    import cv2
    import numpy as np
    from rapidocr import RapidOCR

    img_raw = _imread_unicode(path)
    img, _g0, _deg = _deskew_image(img_raw)
    img = _clean_bgr_for_music(img, top_skip_ratio=0.0)
    H0, W0 = img.shape[:2]
    # 小图自动 2x 放大并用白边留白，显著提高减时线/高音点/低音点/孤立数字辨识率
    scale = 2.0 if min(H0, W0) < 220 else (1.5 if min(H0, W0) < 360 else 1.0)
    if scale > 1.0:
        img = cv2.resize(img, (int(round(W0 * scale)), int(round(H0 * scale))),
                         interpolation=cv2.INTER_CUBIC)
    pad = 28
    img = cv2.copyMakeBorder(img, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=(255, 255, 255))
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    H, W = gray.shape
    ink = _make_ink(gray)

    det_ocr = RapidOCR()
    rec_ocr = lambda bgr: det_ocr(bgr, use_det=False, use_cls=False, use_rec=True)

    res = det_ocr(img)
    boxes = getattr(res, "boxes", None)
    txts = getattr(res, "txts", None)
    scores = getattr(res, "scores", None)
    if boxes is None or txts is None:
        boxes, txts, scores = [], [], []
    elif scores is None:
        scores = [1.0] * len(txts)

    lyric_boxes: list[tuple[int, int, int, int]] = []
    lyric_items: list[tuple[int, int, int, int, str]] = []
    digit_ocr_boxes: list[tuple[int, int, int, int]] = []
    for box, txt, sc in zip(boxes, txts, scores):
        if not txt or float(sc) < 0.35:
            continue
        xs = [int(p[0]) for p in box]
        ys = [int(p[1]) for p in box]
        x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
        s = str(txt).strip()
        cjk = sum(1 for c in s if "\u4e00" <= c <= "\u9fff")
        n_mdig = sum(1 for c in s if c in "01234567|-")
        if cjk >= 1 and not (n_mdig >= 2 and cjk <= max(2, n_mdig // 2)):
            # RapidOCR 放大单节时常把十六分双减时线误认成低置信度 "二"，或把 ♮/♯ 误认成 "日/中/井"，绝不能当歌词抹掉！
            bh_b = max(1, y1 - y0)
            bw_b = max(1, x1 - x0)
            if s in ("一", "二", "三") and bh_b <= int(32 * scale) and bw_b / bh_b >= 1.10 and float(sc) < 0.90:
                continue
            if s in ("日", "中", "井", "口") and bw_b / bh_b <= 0.65 and float(sc) < 0.78:
                continue
            lyric_boxes.append((x0, y0, x1, y1))
            lyric_items.append((x0, y0, x1, y1, s))
        elif any(ch in "01234567" for ch in s):
            digit_ocr_boxes.append((x0, y0, x1, y1))

    # 1) 优先检测单节裁图内真实竖直小节线（哪怕只有 1 条左/右小节线也能给出精确行高与边界！
    #    注意：绝不直接回落到 _find_music_rows 的无竖线投影分支，因为投影分支返回的 y1 紧贴数字底边，
    #    会导致 _extract_underlines 把数字底部笔画误认成假减时线！）
    band_ink = ink.copy()
    for lx0, ly0, lx1, ly1 in lyric_boxes:
        band_ink[max(0, ly0 - 2):min(H, ly1 + 2), max(0, lx0 - 2):min(W, lx1 + 2)] = 0

    music_rows = []
    nc_b, _lb, stb, _ = cv2.connectedComponentsWithStats(band_ink, connectivity=8)
    bar_cands = []
    for ci in range(1, nc_b):
        bx = int(stb[ci, cv2.CC_STAT_LEFT])
        by = int(stb[ci, cv2.CC_STAT_TOP])
        bw = int(stb[ci, cv2.CC_STAT_WIDTH])
        bh = int(stb[ci, cv2.CC_STAT_HEIGHT])
        ba = int(stb[ci, cv2.CC_STAT_AREA])
        if (max(24, int(H * 0.14)) <= bh <= H * 0.65
                and bw <= max(10, int(bh * 0.24))
                and bh / max(bw, 1) >= 2.8
                and ba / max(1, bw * bh) >= 0.42):
            sub_b = (_lb[by:by + bh, bx:bx + bw] == ci)
            if _count_holes(sub_b) > 0:
                continue
            if bw >= 4:
                runs_b = (np.diff(np.pad(sub_b.astype(np.uint8), ((0, 0), (1, 0)), constant_values=0), axis=1) == 1).sum(axis=1)
                if float(runs_b.mean()) > 1.18:
                    continue
                qh = max(2, bh // 4)
                txs = np.where(sub_b[:qh, :])[1]
                bxs = np.where(sub_b[bh - qh:, :])[1]
                if txs.size and bxs.size and abs(float(txs.mean()) - float(bxs.mean())) >= max(2.2, bw * 0.34):
                    continue
            bar_cands.append((bx, by, by + bh, bw, bh))
    if bar_cands:
        ry0 = min(b[1] for b in bar_cands)
        ry1 = max(b[2] for b in bar_cands)
        for bx, _by0, _by1, bw, _bh in bar_cands:
            if bx < W * 0.16:
                ink[:, :bx + bw + 2] = 0
            elif bx > W * 0.84:
                ink[:, max(0, bx - 2):] = 0
        inner_bars = [(b[0], b[1], b[0] + b[3], b[2]) for b in bar_cands if W * 0.16 <= b[0] <= W * 0.84]
        music_rows = [{"y0": ry0, "y1": max(ry0 + 18, ry1), "bars": inner_bars}]

    if not music_rows:
        # 2) 无竖直小节线时，按纵坐标对数字连通域聚类分带，并用 RapidOCR 数字框打分精准锁定主体旋律行！
        nc, _lc, stc, _ = cv2.connectedComponentsWithStats(band_ink, connectivity=8)
        d_cands = []
        for ci in range(1, nc):
            cx0 = int(stc[ci, cv2.CC_STAT_LEFT])
            cy0 = int(stc[ci, cv2.CC_STAT_TOP])
            cw = int(stc[ci, cv2.CC_STAT_WIDTH])
            ch = int(stc[ci, cv2.CC_STAT_HEIGHT])
            ca = int(stc[ci, cv2.CC_STAT_AREA])
            if 10 <= ch <= H * 0.48 and 3 <= cw <= ch * 1.35 and cw / max(ch, 1) <= 1.25 and ca >= 14:
                d_cands.append((cy0 + ch * 0.5, cy0, cy0 + ch, ch, cx0, cx0 + cw))
        if d_cands:
            d_cands.sort(key=lambda c: c[0])
            bands: list[list[tuple]] = []
            for c in d_cands:
                placed = False
                for bd in bands:
                    b_cy = sum(x[0] for x in bd) / len(bd)
                    b_mh = sorted(x[3] for x in bd)[len(bd) // 2]
                    if abs(c[0] - b_cy) <= max(14.0, b_mh * 0.72):
                        bd.append(c)
                        placed = True
                        break
                if not placed:
                    bands.append([c])

            max_mh = max(sorted(x[3] for x in bd)[len(bd) // 2] for bd in bands)

            def _band_score(bd: list[tuple]) -> float:
                b_mh = sorted(x[3] for x in bd)[len(bd) // 2]
                b_top = min(x[1] for x in bd)
                b_bot = max(x[2] for x in bd)
                b_cy = sum(x[0] for x in bd) / len(bd)
                sc_b = float(len(bd)) * 1.5 + b_mh * 0.45
                # 严厉惩罚贴近裁图最顶边被截断的上一行半截字残片（高度显著小于主行且触及顶边距）
                if b_top <= pad + 4 and b_mh < max(24.0, max_mh * 0.65):
                    sc_b -= 80.0
                # 与 RapidOCR 检测到的纯数字框重叠，极大加分
                ov_dig = sum(
                    1 for _dx0, dy0, _dx1, dy1 in digit_ocr_boxes
                    if min(b_bot, dy1) - max(b_top, dy0) > max(6, b_mh * 0.35)
                )
                sc_b += ov_dig * 25.0
                # 在非截断正常带中，略微偏好偏上方（简谱音符永远在歌词上面）
                sc_b -= (b_cy / max(1.0, float(H))) * 8.0
                return sc_b

            top_band = max(bands, key=_band_score)
            hs = sorted(c[3] for c in top_band)
            med_h = hs[len(hs) // 2]
            good = [c for c in top_band if med_h * 0.65 <= c[3] <= med_h * 1.42] or top_band
            y0_m = sorted(c[1] for c in good)[len(good) // 2]
            y1_m = sorted(c[2] for c in good)[len(good) // 2]
            # 还原与真实竖直小节线完全一致的 bar_h 比例（y0 在数字顶上方 0.30*h，y1 在数字底下方 0.48*h），
            # 确保 _extract_underlines 的扫描顶边严格位于数字底边之下，绝不把数字底横误作减时线！
            ry0 = max(pad // 2, int(y0_m - med_h * 0.30))
            ry1 = min(H - pad // 2, int(y1_m + med_h * 0.48))
            music_rows = [{"y0": ry0, "y1": max(ry0 + 18, ry1), "bars": []}]
            # 清理位于旋律带上方紧贴顶边的半截截断残片，以及位于旋律带下方漏检的独立歌词带
            for bd in bands:
                if bd is top_band:
                    continue
                b_cy = sum(x[0] for x in bd) / len(bd)
                b_top = min(x[1] for x in bd)
                b_bot = max(x[2] for x in bd)
                b_mh = sorted(x[3] for x in bd)[len(bd) // 2]
                bx0_l = max(0, min(x[4] for x in bd) - 4)
                bx1_l = min(W, max(x[5] for x in bd) + 4)
                if b_bot <= y0_m - med_h * 0.55 and b_top <= pad + 6:
                    lyric_boxes.append((bx0_l, b_top, bx1_l, b_bot))
                elif b_cy >= y1_m + med_h * 1.25 and b_top >= y1_m + med_h * 0.85 and b_mh >= med_h * 0.50:
                    lyric_boxes.append((bx0_l, b_top, bx1_l, b_bot))
        else:
            proj = band_ink.sum(axis=1)
            ys_nz = np.where(proj > 0)[0]
            if len(ys_nz) == 0:
                return {"tokens": "", "lyrics": [], "meter": list(meter), "warnings": ["裁剪区域内未检测到音符"]}
            peak_y = int(np.argmax(proj))
            y0 = max(pad // 2, peak_y - max(18, H // 6))
            y1 = min(H - pad // 2, peak_y + max(18, H // 6))
            music_rows = [{"y0": y0, "y1": y1, "bars": []}]

    r = music_rows[0]
    toks, ul_scores, tok_xs = _parse_music_row(gray, ink, r, lyric_boxes, rec_ocr)
    bl = meter[0] * 4.0 / max(meter[1], 1)
    # 单节裁图显式补尾 `|` 让 _normalize_row_rhythm 启用完整闭合节拍校验，且不自动改写拍号
    toks_w_bar = list(toks) + (["|"] if (toks and toks[-1] not in _BAR_TOKENS) else [])
    ul_w_bar = list(ul_scores) + ([(0.0, 1.0, 1.0)] if len(toks_w_bar) > len(ul_scores) else [])
    toks, _ = _normalize_row_rhythm(toks_w_bar, ul_w_bar, bl, default_meter=meter, is_first_row_of_song=True)
    toks = _resolve_bar_accidentals([toks])[0]
    clean_toks = [
        t for t in toks
        if t not in _BAR_TOKENS
        and not t.startswith("[M:")
        and not _ENDING_TOK_RE.match(t)
    ]
    row_lyrs = [it for it in lyric_items if (it[1] + it[3]) * 0.5 >= r["y1"] - 6]
    w_lines = _align_row_lyrics(toks, tok_xs, row_lyrs, max(16.0, float(r["y1"] - r["y0"])))
    lyr_clean = []
    for wl in w_lines:
        body = wl.split(" ", 1)[1] if " " in wl else ""
        lyr_clean.append(body.replace("|", " ").strip())
    return {
        "tokens": " ".join(clean_toks),
        "lyrics": lyr_clean,
        "meter": list(meter),
        "warnings": [],
    }


def extract_header_fast(path: str, fallback_title: str = "") -> dict:
    """快速仅扫描页面顶部 26% 区域，精准提取曲名、1=X 调号、拍号与 ♩=速度（~0.3 秒）。"""
    from rapidocr import RapidOCR

    img = _imread_unicode(path)
    H, W = img.shape[:2]
    crop = img[:max(80, int(H * 0.28)), :]
    det_ocr = RapidOCR()
    res = det_ocr(crop)
    boxes = getattr(res, "boxes", None)
    txts = getattr(res, "txts", None)
    scores = getattr(res, "scores", None)
    if boxes is None or txts is None:
        boxes, txts, scores = [], [], []
    elif scores is None:
        scores = [1.0] * len(txts)

    title = fallback_title
    key = ""
    meter: list[int] | None = None
    tempo: int | None = None
    best_title_h = 0.0

    for box, txt, sc in zip(boxes, txts, scores):
        if not txt or float(sc) < 0.35:
            continue
        xs = [int(p[0]) for p in box]
        ys = [int(p[1]) for p in box]
        x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
        s = str(txt).strip()
        cjk = sum(1 for c in s if "\u4e00" <= c <= "\u9fff")

        mk = _KEY_HDR_RE.search(s)
        if mk and not key:
            key = _normalize_key(mk.group(1))
        mm = _METER_HDR_RE.search(s)
        if not mm and x0 < W * 0.48:
            mm = _METER_STACK_RE.match(s)
        if mm and meter is None:
            meter = [int(mm.group(1)), int(mm.group(2))]
        mt = _TEMPO_HDR_RE.search(s)
        if mt and tempo is None:
            tv = int(mt.group(1))
            if 40 <= tv <= 220:
                tempo = tv
        cx = (x0 + x1) * 0.5
        bh = float(y1 - y0)
        if (cjk >= 2 and abs(cx - W * 0.5) < W * 0.32 and y0 < H * 0.16
                and not _CREDIT_HDR_RE.search(s)):
            s_ns = re.sub(r"\s+", "", s)
            is_sub = bool(re.search(r"电影|主题曲|插曲|片尾曲|^[（(【《]", s_ns))
            t_sc = bh * (0.45 if is_sub else 1.0)
            if t_sc > best_title_h:
                best_title_h = t_sc
                title = s_ns if len(s_ns) <= 12 else s

    return {"title": title, "key": key, "meter": meter, "tempo": tempo}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pdf-pages", default="")
    ap.add_argument("--outdir", default="")
    ap.add_argument("--pages", default="all")
    ap.add_argument("--prefix", default="page")
    ap.add_argument("--count", action="store_true")
    ap.add_argument("--detect-type", default="")
    ap.add_argument("--header-only", default="")
    ap.add_argument("--ocr-jianpu", nargs="*", default=None)
    ap.add_argument("--ocr-bar-crop", default="")
    ap.add_argument("--meter", default="4/4")
    ap.add_argument("--title", default="识别简谱")
    args = ap.parse_args()

    if args.pdf_pages:
        return cmd_pdf_pages(args.pdf_pages, args.outdir, args.pages, args.count, args.prefix)
    if args.detect_type:
        print(json.dumps(detect_score_type(args.detect_type), ensure_ascii=False))
        return 0
    if args.header_only:
        print(json.dumps(extract_header_fast(args.header_only, fallback_title=args.title),
                         ensure_ascii=False))
        return 0
    if args.ocr_bar_crop:
        try:
            a_s, b_s = args.meter.split("/", 1)
            m_tup = (int(a_s), int(b_s))
        except Exception:
            m_tup = (4, 4)
        print(json.dumps(ocr_bar_crop(args.ocr_bar_crop, meter=m_tup), ensure_ascii=False))
        return 0
    if args.ocr_jianpu is not None:
        print(json.dumps(ocr_jianpu_pages(args.ocr_jianpu, fallback_title=args.title),
                         ensure_ascii=False))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
