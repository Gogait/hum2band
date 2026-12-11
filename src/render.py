"""双引擎渲染 + 混音

    钢琴  → sfizz  + Salamander Grand Piano V3   （质量优先）
    贝斯鼓 → FluidSynth + GeneralUserGS.sf2        （够用且省事）

红线（继承自 score2audio）：
  1. sfizz 绝不能加 --use-eot，否则最后一个 note-off 处直接截断，钢琴尾音被切掉
  2. 一律用 exe 全路径调用，不依赖 PATH
  3. Windows 下子进程带 CREATE_NO_WINDOW，图形界面渲染时不闪黑框
"""

from __future__ import annotations

import glob
import os
import subprocess
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]              # hum2band/
VENDOR = ROOT / "vendor"
SR = 48000
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _first(pattern: str) -> Path | None:
    hits = sorted(glob.glob(str(VENDOR / pattern), recursive=True))
    return Path(hits[0]) if hits else None


SFIZZ = _first("sfizz/**/sfizz_render.exe")
SFZ = _first("instruments/**/*.sfz")
FLUIDSYNTH = _first("fluidsynth/**/fluidsynth.exe")
SF2 = _first("soundfonts/*.sf2")
FFMPEG = VENDOR / "bin" / "ffmpeg.exe"


def backend_report() -> dict:
    return {
        "vendor": str(VENDOR),
        "sfizz": str(SFIZZ) if SFIZZ else None,
        "sfz": SFZ.name if SFZ else None,
        "fluidsynth": str(FLUIDSYNTH) if FLUIDSYNTH else None,
        "soundfont": SF2.name if SF2 else None,
        "ffmpeg": FFMPEG.exists(),
    }


def render_piano(mid: str, wav: str) -> str:
    if not (SFIZZ and SFZ):
        raise RuntimeError("找不到 sfizz 或 Salamander SFZ，检查 hum2band/vendor")
    cmd = [str(SFIZZ), "--sfz", str(SFZ), "--midi", mid, "--wav", wav,
           "-s", str(SR), "-b", "1024", "-p", "256"]
    _run(cmd, "sfizz")
    return wav


def render_band(mid: str, wav: str) -> str:
    if not (FLUIDSYNTH and SF2):
        raise RuntimeError("找不到 fluidsynth 或 GeneralUserGS.sf2")
    cmd = [str(FLUIDSYNTH), "-ni", "-F", wav, "-r", str(SR), "-g", "1.4",
           "-o", "synth.reverb.active=0", "-o", "synth.chorus.active=0",
           str(SF2), mid]
    _run(cmd, "fluidsynth")
    return wav


def _run(cmd: list[str], tag: str) -> None:
    kwargs = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 900,
    }
    if _NO_WINDOW:
        kwargs["creationflags"] = _NO_WINDOW
    r = subprocess.run(cmd, **kwargs)
    if r.returncode != 0:
        raise RuntimeError(f"{tag} 渲染失败：{(r.stderr or r.stdout).strip()[:400]}")


def _read(path: str) -> tuple[np.ndarray, int]:
    with wave.open(path, "rb") as w:
        nch, sw, sr, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if sw != 2:
        raise RuntimeError(f"暂不支持的位深：{sw * 8} bit")
    a = np.frombuffer(raw, dtype="<i2").reshape(-1, nch).astype(np.float32) / 32768.0
    if nch == 1:
        a = np.repeat(a, 2, axis=1)
    return a[:, :2], sr


def active_rms(a: np.ndarray, sr: int, gate: float = 0.002) -> float:
    """仅对有声帧（RMS > gate）计算有效响度，避免各渲染引擎尾音长度不同导致平衡偏移。"""
    if len(a) == 0:
        return 1e-6
    mono = a.mean(axis=1)
    hop = max(1, int(sr * 0.05))
    nb = len(mono) // hop
    if nb >= 4:
        blocks = mono[:nb * hop].reshape(nb, hop)
        brms = np.sqrt(np.mean(blocks ** 2, axis=1))
        active = brms[brms > gate]
        if len(active) >= 2:
            return float(np.sqrt(np.mean(active ** 2))) or 1e-6
    return float(np.sqrt(np.mean(mono ** 2))) or 1e-6


def mix(items: list[tuple[str, float]], out: str, peak: float = 0.90,
        fade_ms: float = 150.0, reverb: float = 0.17, drive: float = 1.08,
        target_rms: float = 0.115) -> list[float]:
    """items = [(wav路径, 目标 RMS)]，返回每路的实际增益（供自检算平衡）。"""
    if not items:
        raise ValueError("混音输入为空")
    waves = [_read(p) for p, _ in items]
    sr = waves[0][1]
    n = max(len(a) for a, _ in waves)
    buf = np.zeros((n, 2), dtype=np.float32)
    gains: list[float] = []
    for (a, a_sr), (_, trms) in zip(waves, items):
        rms = active_rms(a, a_sr)
        g = trms / rms
        gains.append(g)
        buf[:len(a)] += a * g
    buf -= buf.mean(axis=0, keepdims=True)

    if reverb > 0:
        buf = _room(buf, sr, wet=reverb)

    m = float(np.max(np.abs(buf))) or 1.0
    buf /= m

    # 响度补足：有效 RMS 往目标靠，最多补 10dB
    rms = active_rms(buf, sr)
    buf *= min(3.2, max(1.0, target_rms / rms))

    if drive > 1.0:
        buf = np.tanh(buf * drive) / np.tanh(drive)
    buf = _limit(buf, sr, ceiling=0.92)

    m = float(np.max(np.abs(buf))) or 1.0
    buf *= peak / m

    # 先掐掉尾部多余静音（保留 1.2s 自然余韵），再做淡出，确保结尾绝无截断爆音
    loud = np.where(np.max(np.abs(buf), axis=1) > 0.002)[0]
    if len(loud):
        end = min(len(buf), int(loud[-1] + sr * 1.2))
        buf = buf[:end]

    f = int(sr * fade_ms / 1000)
    if 0 < f < len(buf):
        buf[-f:] *= np.linspace(1.0, 0.0, f, dtype=np.float32)[:, None]

    with wave.open(out, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(buf, -1, 1) * 32767).astype("<i2").tobytes())
    return gains


def _limit(x: np.ndarray, sr: int, ceiling: float = 0.92,
           release_ms: float = 150.0) -> np.ndarray:
    """带块间平滑插值的峰值限幅器，无块边界阶梯杂音。"""
    n = len(x)
    bs = 128
    nb = (n + bs - 1) // bs
    pad = np.zeros((nb * bs, 2), dtype=np.float32)
    pad[:n] = x
    blocks = pad.reshape(nb, bs, 2)
    env = np.max(np.abs(blocks), axis=(1, 2))
    gain = np.minimum(1.0, ceiling / np.maximum(env, 1e-6))
    step = bs / (sr * release_ms / 1000.0)
    for i in range(1, nb):
        if gain[i] > gain[i - 1]:
            gain[i] = min(1.0, gain[i - 1] + step)
    # 逐样本线性插值平滑增益，避免块边界跳变
    centers = (np.arange(nb, dtype=np.float32) + 0.5) * bs
    g = np.interp(np.arange(n, dtype=np.float32), centers, gain).astype(np.float32)
    return x * g[:, None]


_ROOM_IR_CACHE: dict[tuple[int, float, int], np.ndarray] = {}


def _get_room_ir(sr: int, rt: float, seed: int) -> np.ndarray:
    key = (int(sr), round(float(rt), 4), int(seed))
    cached = _ROOM_IR_CACHE.get(key)
    if cached is not None:
        return cached
    rng = np.random.default_rng(seed)
    n = int(sr * rt)
    t = np.arange(n, dtype=np.float32) / sr

    # 温暖扩散晚反射：高频随时间自然衰减，木质厅堂质感不刺耳
    env = np.exp(-6.9 * t / rt)
    # 渐进起振包络避免初始突变
    attack = np.minimum(1.0, t / 0.025).astype(np.float32)
    ir = rng.standard_normal((n, 2)).astype(np.float32) * (env * attack)[:, None]

    # 两级低通平滑模拟厅堂空气与木墙吸声（后半段更柔和）
    k1 = np.ones(7, dtype=np.float32) / 7.0
    k2 = np.ones(15, dtype=np.float32) / 15.0
    split = int(n * 0.35)
    for c in range(2):
        ir[:, c] = np.convolve(ir[:, c], k1, "same")
        if split < n:
            ir[split:, c] = np.convolve(ir[split:, c], k2, "same")
    ir[: int(sr * 0.018)] = 0.0

    # 立体声不对称早期反射（提升钢琴厅堂纵深与包裹感）
    early_l = [(0.013, 0.36), (0.023, -0.28), (0.037, 0.21), (0.053, -0.15)]
    early_r = [(0.017, -0.34), (0.029, 0.26), (0.043, -0.19), (0.059, 0.14)]
    tail_rms = float(np.sqrt(np.mean(ir ** 2))) or 1.0
    for sec, amp in early_l:
        idx = int(sr * sec)
        if idx < n:
            ir[idx, 0] += amp * tail_rms * 5.0
    for sec, amp in early_r:
        idx = int(sr * sec)
        if idx < n:
            ir[idx, 1] += amp * tail_rms * 5.0

    ir_energy = float(np.sqrt(np.sum(ir ** 2))) or 1.0
    ir /= ir_energy
    _ROOM_IR_CACHE[key] = ir
    return ir


def _room(x: np.ndarray, sr: int, wet: float = 0.17, rt: float = 0.78,
          seed: int = 7) -> np.ndarray:
    """音乐厅级立体声自然混响：真实立体声早期反射 + 高频温暖阻尼尾音，按有效 RMS 归一化。"""
    ir = _get_room_ir(sr, rt, seed)
    n = len(ir)

    out_len = len(x) + int(sr * 0.55)
    L = 1
    while L < len(x) + n:
        L <<= 1
    y = np.fft.irfft(np.fft.rfft(x, L, axis=0) * np.fft.rfft(ir, L, axis=0), L, axis=0)[:out_len]
    dry = np.zeros((out_len, 2), dtype=np.float32)
    dry[:len(x)] = x
    y_rms = active_rms(y[:len(x)], sr)
    x_rms = active_rms(x, sr)
    y = y * (x_rms / y_rms)
    return (dry + wet * y).astype(np.float32)


def to_mp3(wav: str, mp3: str) -> str:
    if not FFMPEG.exists():
        raise RuntimeError(f"找不到 ffmpeg：{FFMPEG}")
    _run([str(FFMPEG), "-y", "-loglevel", "error", "-i", wav,
          "-codec:a", "libmp3lame", "-q:a", "2", mp3], "ffmpeg")
    return mp3


def duration(path: str) -> float:
    with wave.open(path, "rb") as w:
        return w.getnframes() / float(w.getframerate())
