"""客观自检：把"好不好听"拆成能测的数字

  音频层：峰值 / RMS / 动态余量 / 削波 / 直流 / 静音比例 / 估计速度
  节奏层：贝斯、鼓在拍率（humanize 后是否仍稳）
  和声层：逐和声槽（支持一小节两个和弦）的 chroma 余弦相似度
  旋律层：旋律音落在和弦音上的比例、半音冲突（b9）数量
  即兴层：加花零起音碰撞、零半音冲突校验
  平衡层：旋律 / 钢琴 / 乐队各路相对有效电平
"""

from __future__ import annotations

import math
import wave

import numpy as np

import improvise
import render

SR_DEFAULT = 48000


def read_wav(path: str) -> tuple[np.ndarray, int]:
    with wave.open(path, "rb") as w:
        nch = w.getnchannels()
        sw = w.getsampwidth()
        sr = w.getframerate()
        raw = w.readframes(w.getnframes())
    if sw != 2:
        raise RuntimeError(f"自检暂只支持 16bit WAV：{path}")
    a = np.frombuffer(raw, dtype="<i2").reshape(-1, nch).astype(np.float32) / 32768.0
    if nch == 1:
        a = np.repeat(a, 2, axis=1)
    return a[:, :2], sr


def _db(x: float) -> float:
    return 20.0 * math.log10(max(float(x), 1e-9))


def _disp_width(s: str) -> int:
    return sum(2 if ord(c) > 0x2E7F else 1 for c in s)


def _pad(s: str, width: int) -> str:
    return s + " " * max(0, width - _disp_width(s))


# ---------------------------------------------------------------- 音频

def audio_stats(a: np.ndarray, sr: int) -> dict:
    mono = a.mean(axis=1)
    peak = float(np.max(np.abs(a))) if len(a) else 0.0
    rms = float(np.sqrt(np.mean(mono ** 2))) if len(a) else 0.0
    hop = int(sr * 0.01)
    frames = [mono[i:i + hop] for i in range(0, max(1, len(mono) - hop), hop)]
    quiet = sum(1 for f in frames if len(f) and np.sqrt(np.mean(f ** 2)) < 0.00316)
    clipped = int(np.sum(np.abs(a) >= 0.999))
    step = float(np.max(np.abs(np.diff(a, axis=0)))) if len(a) > 1 else 0.0
    return {
        "seconds": round(len(a) / sr, 2),
        "peak_db": round(_db(peak), 1),
        "rms_db": round(_db(rms), 1),
        "crest_db": round(_db(peak) - _db(rms), 1),
        "clipped_samples": clipped,
        "max_step": round(step, 3),
        "dc": round(float(np.max(np.abs(a.mean(axis=0)))) if len(a) else 0.0, 5),
        "silence_ratio": round(quiet / max(1, len(frames)), 3),
    }


def _chroma(a: np.ndarray, sr: int, n_fft: int = 8192, hop: int = 4096):
    """帧级 12 音级能量（55–2100Hz，功率加权）。"""
    mono = a.mean(axis=1)
    win = np.hanning(n_fft).astype(np.float32)
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    keep = np.where((freqs >= 55.0) & (freqs <= 2100.0))[0]
    pcs = (np.round(12 * np.log2(freqs[keep] / 440.0) + 69).astype(int)) % 12

    frames, times = [], []
    for s in range(0, max(1, len(mono) - n_fft), hop):
        seg = mono[s:s + n_fft]
        if len(seg) < n_fft:
            break
        mag = np.abs(np.fft.rfft(seg * win))[keep]
        c = np.bincount(pcs, weights=mag ** 2, minlength=12).astype(np.float32)
        frames.append(c)
        times.append((s + n_fft / 2) / sr)
    if not frames:
        return np.zeros((0, 12), np.float32), np.zeros(0, np.float32)
    C = np.array(frames, np.float32)
    norm = np.linalg.norm(C, axis=1, keepdims=True)
    norm[norm == 0] = 1.0
    return C / norm, np.array(times, np.float32)


def _onset_env(a: np.ndarray, sr: int, hop: int = 512, win: int = 1024):
    mono = a.mean(axis=1)
    env = np.array([np.sqrt(np.mean(mono[s:s + win] ** 2))
                    for s in range(0, max(1, len(mono) - win), hop)], np.float32)
    return env


def tempo_estimate(a: np.ndarray, sr: int) -> float:
    """用起音包络自相关估速度。"""
    env = _onset_env(a, sr)
    if len(env) < 200:
        return 0.0
    flux = np.maximum(0.0, np.diff(env))
    flux = flux - flux.mean()
    ac = np.correlate(flux, flux, "full")[len(flux) - 1:]
    if ac[0] <= 0:
        return 0.0
    ac = ac / ac[0]
    fps = sr / 512.0
    lags = np.arange(len(ac)) / fps
    bpm = 60.0 / np.maximum(lags, 1e-9)
    ok = (bpm >= 50) & (bpm <= 200) & (np.arange(len(ac)) > 5)
    if not ok.any():
        return 0.0
    score = np.where(ok, ac, -1.0)
    return round(float(bpm[int(np.argmax(score))]), 1)


def _tempo_matches(est: float, target: int) -> bool:
    """容忍纯钢琴慢歌常见的半速/倍速八度误差。"""
    if not est or target <= 0:
        return False
    for factor in (1.0, 2.0, 0.5):
        if abs(est * factor - target) <= max(4.0, target * 0.08):
            return True
    return False


# ---------------------------------------------------------------- 和声

def chord_series(harmony: list, bar_len_or_spans, tempo: int,
                 beat_offset: float = 0.0) -> list[tuple]:
    """[(t0秒, t1秒, pcs, 名称, 小节号)]，兼容固定拍长、变拍小节表与前奏定音偏移。"""
    spb = 60.0 / max(tempo, 1)
    is_spans = isinstance(bar_len_or_spans, list)
    out = []
    for b, chs in enumerate(harmony):
        k = max(1, len(chs))
        if is_spans and b < len(bar_len_or_spans):
            b_lo, b_hi, _bm = bar_len_or_spans[b]
            bl = max(0.25, b_hi - b_lo)
        else:
            bl = float(bar_len_or_spans) if not is_spans else 4.0
            b_lo = b * bl
        for i, ch in enumerate(chs):
            t0 = (beat_offset + b_lo + i * bl / k) * spb
            t1 = (beat_offset + b_lo + (i + 1) * bl / k) * spb
            out.append((t0, t1, ch.pcs, ch.name, b))
    return out


def _template(pcs) -> np.ndarray:
    t = np.zeros(12, np.float32)
    for j, pc in enumerate(pcs):
        t[pc % 12] = 1.0 if j == 0 else 0.85
    norm = float(np.linalg.norm(t)) or 1.0
    return t / norm


def harmony_fit(a: np.ndarray, sr: int, harmony: list,
                bar_len_or_spans, tempo: int,
                beat_offset: float = 0.0) -> dict:
    """逐和声槽比：先按每个和声槽 [t0, t1) 平均 chroma 再与对应和弦比，避免一小节两和弦互相拖分。"""
    C, times = _chroma(a, sr)
    if len(C) == 0 or not harmony:
        return {"mean": 0.0, "min": 0.0, "low_bars": 0, "per_bar": []}
    series = chord_series(harmony, bar_len_or_spans, tempo, beat_offset=beat_offset)
    spb = 60.0 / max(tempo, 1)
    is_spans = isinstance(bar_len_or_spans, list)

    per_bar = []
    for b in range(len(harmony)):
        bar_slots = [s for s in series if s[4] == b]
        w_sum = 0.0
        sim_sum = 0.0
        for t0, t1, pcs, _name, _bb in bar_slots:
            mask = (times >= t0) & (times < t1)
            if not mask.any():
                continue
            c = C[mask].mean(axis=0)
            norm = float(np.linalg.norm(c))
            if norm <= 0:
                continue
            c /= norm
            dur_w = max(1e-6, t1 - t0)
            sim_sum += dur_w * float(c @ _template(pcs))
            w_sum += dur_w
        if w_sum <= 0:
            if is_spans and b < len(bar_len_or_spans):
                bt0, bt1 = bar_len_or_spans[b][0] * spb, bar_len_or_spans[b][1] * spb
            else:
                bl = float(bar_len_or_spans) if not is_spans else 4.0
                bt0, bt1 = b * bl * spb, (b + 1) * bl * spb
            bar_span = max(1e-6, bt1 - bt0)
            mask = (times >= bt0) & (times < bt1)
            if not mask.any():
                per_bar.append(0.0)
                continue
            c = C[mask].mean(axis=0)
            norm = float(np.linalg.norm(c))
            if norm <= 0:
                per_bar.append(0.0)
                continue
            c /= norm
            sim = sum(((t1 - t0) / bar_span) * float(c @ _template(pcs))
                      for t0, t1, pcs, _n, _bb in bar_slots)
            per_bar.append(round(sim, 3))
        else:
            per_bar.append(round(sim_sum / w_sum, 3))

    return {
        "mean": round(float(np.mean(per_bar)), 3) if per_bar else 0.0,
        "min": round(float(np.min(per_bar)) if per_bar else 0.0, 3),
        "low_bars": int(sum(1 for v in per_bar if v < 0.45)),
        "per_bar": per_bar,
    }


# ---------------------------------------------------------------- 节奏 / 旋律

def grid_stats(song, tempo: int) -> dict:
    spb = 60.0 / max(tempo, 1)
    rows = {}
    for name, grid in (("bass", 0.5), ("drums", 0.5)):
        t = song.track(name)
        if not t or not t.events:
            rows[name] = {"notes": 0, "mean_ms": 0.0, "on_beat": 0.0}
            continue
        offs = []
        for e in t.events:
            pos = e.start / grid
            offs.append(abs(pos - round(pos)) * grid * spb * 1000.0)
        offs_arr = np.array(offs)
        rows[name] = {
            "notes": int(len(offs_arr)),
            "mean_ms": round(float(np.mean(offs_arr)), 1),
            "on_beat": round(float(np.mean(offs_arr <= 35.0)), 3),
        }
    return rows


def melody_stats(score, series: list[tuple], beat_offset: float = 0.0) -> dict:
    starts = np.array([s[0] for s in series]) if series else np.zeros(1)
    tone = total = clash = 0.0
    for n in score.notes:
        if not n.pitches or n.voice == "LH":
            continue
        t = (beat_offset + n.start) * 60.0 / max(score.tempo, 1)
        i = int(np.clip(np.searchsorted(starts, t, side="right") - 1, 0, len(series) - 1))
        pcs = series[i][2]
        for p in n.pitches:
            pc = p % 12
            total += n.dur
            if pc in pcs:
                tone += n.dur
            elif any((pc - c) % 12 == 1 for c in pcs):
                clash += n.dur
    return {
        "chord_tone": round(tone / total, 3) if total else 0.0,
        "clash_beats": round(clash, 2),
    }


def stem_balance(items: list[tuple[str, str, float]]) -> dict:
    """items = [(名字, wav路径, 混音增益)]，按有效 RMS 返回相对电平（dB，最大值=0）。"""
    levels = {}
    for name, path, gain in items:
        try:
            a, sr = read_wav(path)
        except Exception:
            continue
        rms = render.active_rms(a, sr) * gain
        levels[name] = _db(rms)
    if not levels:
        return {}
    top = max(levels.values())
    rel = {k: round(v - top, 1) for k, v in levels.items()}
    mel = levels.get("melody")
    rest = [v for k, v in levels.items() if k != "melody"]
    if mel is not None and rest:
        power = sum(10 ** (v / 10.0) for v in rest)
        rel["melody_over_backing"] = round(mel - 10 * math.log10(power), 1)
    return rel


# ---------------------------------------------------------------- 汇总

def report(wav: str, score, harmony: list, song,
           stems: list[tuple[str, str, float]] | None = None) -> tuple[str, dict]:
    a, sr = read_wav(wav)
    bar_len = score.meter[0] * 4.0 / max(score.meter[1], 1)

    dry = a
    if stems:
        n = 0
        parts = []
        for _name, path, gain in stems:
            try:
                x, _ = read_wav(path)
            except Exception:
                continue
            parts.append((x, gain))
            n = max(n, len(x))
        if parts:
            dry = np.zeros((n, 2), np.float32)
            for x, g in parts:
                dry[:len(x)] += x * g

    import jianpu as _jp
    aud = audio_stats(a, sr)
    bpm = tempo_estimate(a, sr)
    grid = grid_stats(song, score.tempo)
    spans = _jp.bar_spans_of(score)
    intro_off = float(getattr(song, "intro_beats", 0.0) or 0.0)
    fit = harmony_fit(dry, sr, harmony, spans, score.tempo, beat_offset=intro_off)
    series = chord_series(harmony, spans, score.tempo, beat_offset=intro_off)
    mel = melody_stats(score, series, beat_offset=intro_off)
    bal = stem_balance(stems) if stems else {}
    fill_chk = improvise.check_fills_clean(getattr(song, "fills", []), score, beat_offset=intro_off)

    tempo_ok = _tempo_matches(bpm, score.tempo)
    checks: list[tuple[str, str, str]] = [
        ("时长", f"{aud['seconds']} s", "OK"),
        ("峰值", f"{aud['peak_db']} dBFS", "OK" if -2.0 <= aud["peak_db"] <= -0.2 else "注意"),
        ("RMS", f"{aud['rms_db']} dBFS", "OK" if -23 <= aud["rms_db"] <= -13 else "注意"),
        ("动态余量", f"{aud['crest_db']} dB", "OK" if 10 <= aud["crest_db"] <= 23 else "偏平/偏尖"),
        ("削波样本", str(aud["clipped_samples"]), "OK" if aud["clipped_samples"] == 0 else "注意"),
        ("样点跳变", f"{aud['max_step']:.2f}", "OK" if aud["max_step"] < 0.50 else "疑爆音"),
        ("直流偏移", f"{aud['dc']:.4f}", "OK" if aud["dc"] < 0.002 else "注意"),
        ("静音比例", f"{aud['silence_ratio']:.1%}", "OK" if aud["silence_ratio"] < 0.35 else "偏多"),
        ("速度估计", f"{bpm or '-'} / 谱面 {score.tempo}", "OK" if tempo_ok else "注意"),
    ]
    if grid["bass"]["notes"]:
        checks.append(("贝斯在拍率",
                       f"{grid['bass']['on_beat']:.0%}（均偏 {grid['bass']['mean_ms']}ms）",
                       "OK" if grid["bass"]["on_beat"] >= 0.90 else "注意"))
    if grid["drums"]["notes"]:
        checks.append(("鼓在拍率",
                       f"{grid['drums']['on_beat']:.0%}（均偏 {grid['drums']['mean_ms']}ms）",
                       "OK" if grid["drums"]["on_beat"] >= 0.85 else "注意"))
    harmonic_present = True
    if stems:
        harmonic_present = any(n in ("piano", "strings", "melody") for n, _p, _g in stems)
    if harmonic_present:
        checks.extend([
            ("和声吻合度", f"均值 {fit['mean']:.2f} / 最低 {fit['min']:.2f}",
             "OK" if fit["mean"] >= 0.55 else ("一般" if fit["mean"] >= 0.46 else "偏弱")),
            ("和声薄弱小节", f"{fit['low_bars']} 小节 < 0.45",
             "OK" if fit["low_bars"] == 0 else "注意"),
        ])
    checks.extend([
        ("旋律和弦音占比", f"{mel['chord_tone']:.0%}", "OK" if mel["chord_tone"] >= 0.55 else "注意"),
        ("旋律半音摩擦", f"{mel['clash_beats']} 拍", "OK" if mel["clash_beats"] <= 2.0 else "注意"),
    ])
    if fill_chk["fills"] > 0:
        clean = (fill_chk["onset_collisions"] == 0 and fill_chk["clashes"] == 0)
        checks.append((
            "即兴加花",
            f"{fill_chk['fills']} 处（{fill_chk['notes']} 音，冲突 {fill_chk['clashes']}）",
            "OK" if clean else "注意",
        ))
    if bal and "melody" in bal:
        checks.append(("旋律/伴奏差", f"{bal.get('melody_over_backing', 0):+.1f} dB",
                       "OK" if -3.0 <= bal.get("melody_over_backing", 0) <= 6.0 else "注意"))
        if "bass" in bal:
            checks.append(("贝斯电平", f"{bal['bass']:+.1f} dB（相对最响）",
                           "OK" if -18.0 <= bal["bass"] <= -3.0 else "注意"))
        if "drums" in bal:
            checks.append(("鼓电平", f"{bal['drums']:+.1f} dB（相对最响）",
                           "OK" if -16.0 <= bal["drums"] <= -1.0 else "注意"))

    bad = [c for c in checks if c[2] not in ("OK",)]
    lines = ["指标                 数值                          判定",
             "─" * 62]
    for name, val, verdict in checks:
        lines.append(f"{_pad(name, 20)}{_pad(val, 30)}{verdict}")
    lines.append("─" * 62)
    if bad:
        lines.append("结论：" + "；".join(f"{n} {v}" for n, v, _ in bad))
    else:
        lines.append("结论：全部指标通过")

    data = {"audio": aud, "tempo_estimate": bpm, "grid": grid,
            "harmony": fit, "melody": mel, "balance": bal,
            "improv": fill_chk, "passed": not bad}
    return "\n".join(lines), data


def quick_chords(harmony: list) -> str:
    """一行和弦串，给界面和日志用。"""
    from arrange import harmony_labels
    return " ".join(harmony_labels(harmony))
