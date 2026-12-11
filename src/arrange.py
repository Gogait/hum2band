"""总装：简谱 Score + 和声（大/小调 Viterbi + 任意和弦解析）+ 即兴加花 → 多轨 Song

升级内容：
  1. 完整和弦符号解析：支持大小增减、sus2/sus4、七和弦（7/maj7/m7/dim7/m7b5）、6/add9/9、
     以及离调/副属和弦（D7、E7、Fm、Bb 等），不再局限于 7 个调内三和弦。
  2. 大/小调自动识别：显式 `@key Am` 或简谱首调以 6（la）收尾且呈小调音级分布时，自动走小调和声体系。
  3. 乐段能量曲线：响应 `@section 主歌/副歌/前奏/尾奏`，无标记时按 4/8 小节乐句自然起伏。
  4. 声部连接与 M3 即兴加花：钢琴/弦乐连续声部连接，旋律空隙与长音处按 seed 生成不抢拍的即兴加花。
"""

from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass

import improvise
import jianpu
import patterns
from events import Song, Track

PC_NAME = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
MAJOR_STEPS = [0, 2, 4, 5, 7, 9, 11]
MINOR_STEPS = [0, 2, 3, 5, 7, 8, 10]

# Krumhansl-Schmuckler 调式音级权重（大调 / 自然小调）
_KS_MAJOR = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88]
_KS_MINOR = [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17]

# 大调功能和声分组：I/iii/vi = 主，ii/IV = 下属，V/vii° = 属
MAJOR_FUNC = ["T", "S", "T", "S", "D", "T", "D"]
# 小调功能和声分组（i, ii°, III, iv, v, V, VI, VII）
MINOR_FUNC = ["T", "S", "T", "S", "D", "D", "T", "S"]

# 功能间转移代价（越小越顺）
_FUNC_COST = {
    ("T", "T"): 0.50, ("T", "S"): 0.08, ("T", "D"): 0.42,
    ("S", "T"): 0.52, ("S", "S"): 0.58, ("S", "D"): 0.00,
    ("D", "T"): 0.00, ("D", "S"): 0.92, ("D", "D"): 0.68,
}

_ROOT_MAP = {
    "C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11,
}

_QUALITY_INTERVALS: dict[str, tuple[int, ...]] = {
    "":      (0, 4, 7),
    "maj":   (0, 4, 7),
    "m":     (0, 3, 7),
    "min":   (0, 3, 7),
    "-":     (0, 3, 7),
    "dim":   (0, 3, 6),
    "o":     (0, 3, 6),
    "aug":   (0, 4, 8),
    "+":     (0, 4, 8),
    "sus2":  (0, 2, 7),
    "sus4":  (0, 5, 7),
    "sus":   (0, 5, 7),
    "5":     (0, 7),
    "6":     (0, 4, 7, 9),
    "m6":    (0, 3, 7, 9),
    "7":     (0, 4, 7, 10),
    "maj7":  (0, 4, 7, 11),
    "M7":    (0, 4, 7, 11),
    "m7":    (0, 3, 7, 10),
    "min7":  (0, 3, 7, 10),
    "dim7":  (0, 3, 6, 9),
    "m7b5":  (0, 3, 6, 10),
    "add9":  (0, 4, 7, 2),
    "madd9": (0, 3, 7, 2),
    "9":     (0, 4, 7, 10, 2),
    "m9":    (0, 3, 7, 10, 2),
    "maj9":  (0, 4, 7, 11, 2),
    "7sus4": (0, 5, 7, 10),
}

# 支持标准写法 (Bb, F#m7, Cmaj7) 与简谱习惯写法 (bB, #Fm)
_CHORD_RE = re.compile(
    r"^(?:(?P<pre>[#b♯♭])?(?P<letter>[A-Ga-g])(?P<post>[#b♯♭])?)(?P<qual>.*)$"
)


@dataclass
class Chord:
    name: str
    root_pc: int
    pcs: tuple[int, ...]

    def has(self, pc: int) -> bool:
        return (pc % 12) in self.pcs


def bar_len_of(meter: tuple[int, int]) -> float:
    return meter[0] * 4.0 / max(meter[1], 1)


def parse_chord(symbol: str) -> Chord:
    """解析任意标准和弦记号（如 C、Am、G7、Dm7、Fmaj7、Bdim、Csus4、Bb、F#m、bB）。"""
    s = (symbol or "").strip()
    if not s:
        raise ValueError("空和弦记号")
    m = _CHORD_RE.match(s)
    if not m:
        raise ValueError(f"不认识的和弦：{s}")
    pre = m.group("pre") or ""
    letter = m.group("letter").upper()
    post = m.group("post") or ""
    qual_raw = m.group("qual").strip()
    if pre and post:
        raise ValueError(f"和弦升降号重复：{s}")
    acc = pre or post
    root_pc = _ROOT_MAP[letter]
    if acc in ("#", "♯"):
        root_pc = (root_pc + 1) % 12
    elif acc in ("b", "♭"):
        root_pc = (root_pc - 1) % 12

    # 精确匹配性质，兼容 M7 / maj7 等大小写
    intervals = _QUALITY_INTERVALS.get(qual_raw)
    if intervals is None:
        intervals = _QUALITY_INTERVALS.get(qual_raw.lower())
    if intervals is None:
        raise ValueError(
            f"不支持的和弦类型：{s}（可用示例：C Am G7 Dm7 Fmaj7 Csus4 Cadd9 Bdim）")

    pcs = tuple((root_pc + iv) % 12 for iv in intervals)
    # 规范显示名（保留用户输入风格，如 bB → Bb）
    acc_disp = "#" if acc in ("#", "♯") else ("b" if acc in ("b", "♭") else "")
    disp = f"{letter}{acc_disp}{qual_raw}"
    return Chord(disp, root_pc, pcs)


def transpose_chord(ch: Chord, semitones: int) -> Chord:
    """按半音数移调和弦（保留和弦性质后缀，如 Am7 → Bm7、G7 → A7）。"""
    shift = int(semitones) % 12
    if shift == 0:
        return ch
    m = _CHORD_RE.match((ch.name or "").strip())
    qual = m.group("qual").strip() if m else ""
    new_root = (ch.root_pc + shift) % 12
    new_pcs = tuple((p + shift) % 12 for p in ch.pcs)
    return Chord(PC_NAME[new_root] + qual, new_root, new_pcs)


def bar_spans_of(score: jianpu.Score) -> list[tuple[float, float, tuple[int, int]]]:
    return jianpu.bar_spans_of(score)


def custom_lh_bars_of(score: jianpu.Score) -> set[int]:
    """返回谱面中手工编辑了左手音符的小节索引集合（0-based）。"""
    if score.lh_custom_bars:
        return set(score.lh_custom_bars)
    spans = bar_spans_of(score)
    out: set[int] = set()
    for n in score.notes:
        if n.voice == "LH" and n.pitches:
            out.add(jianpu.bar_index_of(spans, n.start))
    return out


def extract_piano_score_notes(song: Song, score: jianpu.Score) -> list[jianpu.Note]:
    """从 build_song 产出的钢琴伴奏轨精确抽取可显示、可逐音编辑的左手谱面音符/和弦。

    自动剔除定音前奏并对齐正曲第 1 小节；把 ±5ms humanize 抖动与滚奏和弦（<= 0.16 拍）
    精准聚合为同一个和弦，吸附到 1/16 拍网格，让编辑器左手谱面清晰呈现真实和弦与织体。
    """
    piano = song.track("piano")
    if piano is None or not piano.events:
        return []
    intro_off = float(getattr(song, "intro_beats", 0.0) or 0.0)
    spans = bar_spans_of(score)
    raw = sorted(
        (e for e in piano.events if e.start >= intro_off - 0.08),
        key=lambda e: (e.start, e.pitch),
    )
    # 聚类同时起音（包含滚奏和弦 roll_ms <= 26ms 与 humanize 偏移，<= 0.16 拍聚合为同一和弦）
    groups: list[tuple[float, float, float, list[int]]] = []
    for e in raw:
        rel_raw = max(0.0, e.start - intro_off)
        st = max(0.0, round(rel_raw * 4.0) / 4.0)
        if groups and abs(rel_raw - groups[-1][0]) <= 0.16:
            g_raw, g_st, g_dur, g_ps = groups[-1]
            if e.pitch not in g_ps:
                g_ps.append(e.pitch)
            groups[-1] = (g_raw, g_st, max(g_dur, e.dur), g_ps)
        else:
            groups.append((rel_raw, st, e.dur, [e.pitch]))

    out: list[jianpu.Note] = []
    max_end = spans[-1][1] if spans else 4.0
    for i, (_raw_s, st, dur, ps) in enumerate(groups):
        if st >= max_end - 1e-4:
            continue
        b = jianpu.bar_index_of(spans, st)
        _lo, hi, _m = spans[b]
        nxt_st = groups[i + 1][1] if i + 1 < len(groups) else hi
        # 优先用相邻起音间隔（连贯记谱），但不超过小节右界
        limit_end = min(hi, nxt_st) if nxt_st > st + 1e-4 else hi
        if limit_end <= st + 1e-4:
            limit_end = hi
        d_raw = min(max(0.25, round((limit_end - st) * 4.0) / 4.0),
                    max(0.25, round((hi - st) * 4.0) / 4.0))
        # 若原音明显比间隔短（如断奏或后面留白），按原音时值量化
        orig_q = max(0.25, round(dur * 4.0) / 4.0)
        if orig_q + 0.5 <= d_raw:
            d_raw = orig_q
        out.append(jianpu.Note(round(st, 6), round(d_raw, 6), sorted(set(ps)), "LH"))
    return out


def diatonic(tonic_pc: int) -> list[Chord]:
    """大调调内 7 个三和弦（I ii iii IV V vi vii°）。"""
    out = []
    for i in range(7):
        pcs = tuple((tonic_pc + MAJOR_STEPS[(i + k) % 7]) % 12 for k in (0, 2, 4))
        third = (pcs[1] - pcs[0]) % 12
        fifth = (pcs[2] - pcs[0]) % 12
        if third == 3 and fifth == 7:
            name = PC_NAME[pcs[0]] + "m"
        elif third == 3 and fifth == 6:
            name = PC_NAME[pcs[0]] + "dim"
        else:
            name = PC_NAME[pcs[0]]
        out.append(Chord(name, pcs[0], pcs))
    return out


def diatonic_minor(tonic_pc: int) -> list[Chord]:
    """小调调内 8 个常用和弦：i, ii°, III, iv, v, V(和声小调属), VI, VII。"""
    def mk(root_off: int, ivs: tuple[int, ...], suffix: str) -> Chord:
        r = (tonic_pc + root_off) % 12
        return Chord(PC_NAME[r] + suffix, r, tuple((r + x) % 12 for x in ivs))

    return [
        mk(0,  (0, 3, 7), "m"),     # 0: i
        mk(2,  (0, 3, 6), "dim"),   # 1: ii°
        mk(3,  (0, 4, 7), ""),      # 2: III
        mk(5,  (0, 3, 7), "m"),     # 3: iv
        mk(7,  (0, 3, 7), "m"),     # 4: v (自然小调属)
        mk(7,  (0, 4, 7), ""),      # 5: V (和声小调属)
        mk(8,  (0, 4, 7), ""),      # 6: VI
        mk(10, (0, 4, 7), ""),      # 7: VII
    ]


def bar_count(score: jianpu.Score) -> int:
    return len(bar_spans_of(score))


def _melody_stream(score: jianpu.Score) -> list[jianpu.Note]:
    by_voice: dict[str, list[jianpu.Note]] = {}
    for n in score.notes:
        if n.pitches:
            by_voice.setdefault(n.voice, []).append(n)
    if not by_voice:
        return []
    v = "RH" if "RH" in by_voice else max(by_voice, key=lambda k: len(by_voice[k]))
    return sorted(by_voice[v], key=lambda n: (n.start, n.dur))


def detect_mode(score: jianpu.Score) -> tuple[str, int]:
    """判断调式（major / minor）和主音音高类 tonic_pc。"""
    do_pc, explicit_mode, explicit_tonic, _ = jianpu.key_info(score.key)
    if explicit_mode == "minor":
        return "minor", explicit_tonic

    mel = _melody_stream(score)
    if not mel:
        return "major", do_pc

    # 统计 12 音级时长分布（重拍和收尾音加权，兼容变拍小节边界）
    spans = bar_spans_of(score)
    hist = [0.0] * 12
    for n in mel:
        bi = jianpu.bar_index_of(spans, n.start)
        b_lo = spans[bi][0] if bi < len(spans) else 0.0
        w = n.dur * (1.35 if abs(n.start - b_lo) < 1e-4 else 1.0)
        hist[max(n.pitches) % 12] += w

    def corr(profile: list[float], shift: int) -> float:
        a = [hist[(i + shift) % 12] for i in range(12)]
        ma = sum(a) / 12.0
        mp = sum(profile) / 12.0
        num = sum((x - ma) * (y - mp) for x, y in zip(a, profile))
        da = math.sqrt(sum((x - ma) ** 2 for x in a)) or 1e-9
        dp = math.sqrt(sum((y - mp) ** 2 for y in profile)) or 1e-9
        return num / (da * dp)

    rel_minor_pc = (do_pc + 9) % 12
    c_maj = corr(_KS_MAJOR, do_pc)
    c_min = corr(_KS_MINOR, rel_minor_pc)
    last_pc = max(mel[-1].pitches) % 12

    # 简谱首调小调：末音落在 6 (la) 且小调轮廓明显优于大调，或末音是 6 且 #5(和声小调导音)出现
    has_sharp5 = hist[(do_pc + 8) % 12] > 0.25
    if last_pc == rel_minor_pc and (c_min >= c_maj - 0.04 or has_sharp5):
        return "minor", rel_minor_pc
    return "major", do_pc


def scale_pcs_of(score: jianpu.Score, mode: str | None = None) -> set[int]:
    """返回当前调式的音阶音高类集合（供贝斯级进和即兴跑动使用）。"""
    if mode is None:
        mode, tonic = detect_mode(score)
    else:
        do_pc, _, _, _ = jianpu.key_info(score.key)
        tonic = (do_pc + 9) % 12 if mode == "minor" else do_pc
    steps = MINOR_STEPS if mode == "minor" else MAJOR_STEPS
    return {(tonic + s) % 12 for s in steps}


def _slot_notes(score: jianpu.Score, lo: float, hi: float) -> list[tuple[int, float]]:
    """取 [lo,hi) 内响着的旋律音（音级, 权重）。起音在本片段的音额外加权。"""
    got = []
    for n in score.notes:
        if n.voice == "LH":
            continue
        if n.start >= hi - 1e-9 or n.start + n.dur <= lo + 1e-9:
            continue
        overlap = min(hi, n.start + n.dur) - max(lo, n.start)
        for p in n.pitches:
            w = overlap
            if lo - 1e-9 <= n.start < hi:
                w += 0.5
            got.append((p % 12, w))
    return got


def _emit_cost(notes: list[tuple[int, float]], ch: Chord) -> float:
    """越小越好：覆盖多、半音冲突（b9）少。"""
    if not notes:
        return 0.0
    total = sum(w for _, w in notes)
    cover = sum(w for pc, w in notes if ch.has(pc)) / total
    clash = 0.0
    for pc, w in notes:
        if ch.has(pc):
            continue
        if any((pc - c) % 12 == 1 for c in ch.pcs):
            clash += w
    cost = -3.4 * cover + 5.5 * clash / total + (1.4 if cover < 0.30 else 0.0)
    if ch.name.endswith("dim"):
        cost += 0.90
    return cost


_PUNCT_STRONG = set("。！？!?…")
_PUNCT_WEAK = set("，、,;；：:")


def _lyric_hints(score: jianpu.Score, slots: list[tuple[int, float, float]]) -> dict[int, int]:
    """歌词句尾 → 和声槽位提示：1=逗号级（弱），2=句号/结尾（强）。"""
    notes = _melody_stream(score)
    if not notes:
        return {}

    ends: dict[int, int] = {}
    # 优先使用已精确对齐到音符的歌词（第 1 段）
    has_aligned = any(bool(getattr(n, "lyrics", None)) for n in notes)
    if has_aligned:
        vs = jianpu.verse_numbers(score)
        v0 = vs[0] if vs else 1
        last = -1
        for ni, n in enumerate(notes):
            syl = (getattr(n, "lyrics", None) or {}).get(v0, "")
            if not syl:
                continue
            last = ni
            if any(ch in _PUNCT_STRONG for ch in syl):
                ends[ni] = 2
            elif any(ch in _PUNCT_WEAK for ch in syl):
                ends[ni] = max(ends.get(ni, 0), 1)
        if last >= 0:
            ends[last] = max(ends.get(last, 0), 2)
    elif score.lyrics:
        k = 0
        last = -1
        for ch in " ".join(score.lyrics):
            if ch.isspace():
                continue
            if ch in _PUNCT_STRONG or ch in _PUNCT_WEAK:
                if last >= 0:
                    ends[last] = max(ends.get(last, 0),
                                     2 if ch in _PUNCT_STRONG else 1)
                continue
            if k < len(notes):
                last = k
                k += 1
        if last >= 0:
            ends[last] = max(ends.get(last, 0), 2)
    else:
        return {}

    out: dict[int, int] = {}
    for ni, strength in ends.items():
        t = notes[ni].start
        si = len(slots) - 1
        for i, (_b, lo, hi) in enumerate(slots):
            if lo - 1e-9 <= t < hi - 1e-9:
                si = i
                break
        out[si] = max(out.get(si, 0), strength)
    return out


def assign_chords(score: jianpu.Score) -> list[list[Chord]]:
    """Viterbi 自动配和弦（支持大调与小调）。返回每个小节的 1~2 个和弦。"""
    mode, tonic = detect_mode(score)
    if mode == "minor":
        pool = diatonic_minor(tonic)
        funcs = MINOR_FUNC
        tonic_idx = 0
        dom_idxs = (5, 4)     # V, v
        sub_idx = 3           # iv
        alt_start_idx = 2     # III
    else:
        pool = diatonic(tonic)
        funcs = MAJOR_FUNC
        tonic_idx = 0
        dom_idxs = (4,)       # V
        sub_idx = 3           # IV
        alt_start_idx = 5     # vi

    spans = bar_spans_of(score)
    bars = len(spans)

    slots: list[tuple[int, float, float]] = []
    for b, (b_lo, b_hi, _bm) in enumerate(spans):
        bl = max(0.25, b_hi - b_lo)
        # 4 拍及以上偶数拍小节允许拆成 2 槽；2/4、3/4、6/8 等短小节每小节 1 槽
        split = 2 if bl >= 3.5 and abs(bl % 2) < 1e-4 else 1
        for k in range(split):
            lo = b_lo + k * bl / split
            slots.append((b, lo, lo + bl / split))

    n, m = len(slots), len(pool)
    emit = [[_emit_cost(_slot_notes(score, lo, hi), ch) for ch in pool]
            for (_, lo, hi) in slots]

    # 终止式偏好直接写进发射代价
    last = n - 1
    emit[last][tonic_idx] -= 2.60
    for di in dom_idxs:
        emit[last][di] -= 0.40
    cand = [i for i in range(n) if slots[i][0] == bars - 2]
    if cand:
        i = cand[-1]
        for di in dom_idxs:
            emit[i][di] -= 1.25
        emit[i][sub_idx] -= 0.70
        emit[i][tonic_idx] -= 0.25

    # 乐句终止式偏好（斯波索宾和声学 + 流行乐段结构：4 节半终止 V，8 节完满终止 I，全曲终属→主）
    if bars >= 8:
        for b_cad in range(3, bars - 2, 4):
            cand_b = [i for i in range(n) if slots[i][0] == b_cad]
            if not cand_b:
                continue
            ci = cand_b[-1]
            if (b_cad + 1) % 8 == 0:
                emit[ci][tonic_idx] -= 0.70
                for di in dom_idxs:
                    emit[ci][di] -= 0.25
            else:
                for di in dom_idxs:
                    emit[ci][di] -= 0.55

    # 有歌词时：句号/逗号落在哪个槽，就在那里偏向主/属终止
    for i, strength in _lyric_hints(score, slots).items():
        if strength >= 2:
            emit[i][tonic_idx] -= 1.80
            for di in dom_idxs:
                emit[i][di] -= 0.65
        else:
            for di in dom_idxs:
                emit[i][di] -= 0.95
            emit[i][tonic_idx] -= 0.40

    # 预计算和声学根音进行奖惩表（五度循环、下行三度、下属→属强进行、避开属→下属反向）
    root_trans = [[0.0] * m for _ in range(m)]
    for k in range(m):
        rk = pool[k].root_pc
        for j in range(m):
            if k == j:
                continue
            rj = pool[j].root_pc
            iv = (rj - rk) % 12
            if iv == 5:
                # 根音下行五度 / 上行四度（五度循环：iii→vi→ii→V→I，和声学最强进行）
                root_trans[k][j] = -0.35
            elif iv in (8, 9):
                # 根音下行三度（流行卡农/抒情黄金进行：I→vi→IV→ii）
                root_trans[k][j] = -0.18
            elif iv in (1, 2) and funcs[k] in ("S", "D"):
                # 级进上行（IV→V 强进行，V→vi 阻碍终止）
                root_trans[k][j] = -0.22
            elif funcs[k] == "D" and funcs[j] == "S":
                # 属→下属反向进行（传统和声学应尽量避免）
                root_trans[k][j] = +0.42

    cost = [[1e9] * m for _ in range(n)]
    back = [[-1] * m for _ in range(n)]
    for j in range(m):
        if j == tonic_idx:
            start_pen = 0.0
        elif j == alt_start_idx:
            start_pen = 0.30
        else:
            start_pen = 0.90
        cost[0][j] = emit[0][j] + start_pen

    for i in range(1, n):
        same_bar = slots[i][0] == slots[i - 1][0]
        for j in range(m):
            best, arg = 1e9, -1
            for k in range(m):
                if same_bar and k == j:
                    c = cost[i - 1][k] + 0.15
                elif same_bar:
                    c = cost[i - 1][k] + _FUNC_COST[(funcs[k], funcs[j])] + root_trans[k][j] + 2.15
                else:
                    c = cost[i - 1][k] + _FUNC_COST[(funcs[k], funcs[j])] + root_trans[k][j]
                    c += 0.32 if k == j else 0.0
                if c < best:
                    best, arg = c, k
            cost[i][j] = best + emit[i][j]
            back[i][j] = arg

    j = min(range(m), key=lambda x: cost[last][x])
    seq = [0] * n
    for i in range(last, -1, -1):
        seq[i] = j
        j = back[i][j]

    harmony: list[list[Chord]] = []
    for b in range(bars):
        mine = [pool[seq[i]] for i in range(n) if slots[i][0] == b]
        merged: list[Chord] = []
        for c in mine:
            if not merged or merged[-1].name != c.name:
                merged.append(c)
        harmony.append(merged or [pool[tonic_idx]])
    return _enrich_harmony(score, harmony, mode, tonic, spans)


def _no_melody_clash(pcs: tuple[int, ...], mel_notes: list[tuple[int, float]]) -> bool:
    """确认扩展和弦音与当前旋律零半音摩擦（无 b9 / 小二度冲突）。"""
    mel_pcs = {pc % 12 for pc, _ in mel_notes}
    for c in pcs:
        for mp in mel_pcs:
            if mp not in pcs and (mp - c) % 12 in (1, 11):
                return False
    return True


def _enrich_harmony(score: jianpu.Score, harmony: list[list[Chord]],
                    mode: str, tonic: int,
                    spans: list[tuple[float, float, tuple[int, int]]]) -> list[list[Chord]]:
    """专业和声学润色层：在不与旋律冲突的前提下，自动将朴素三和弦升级为
    ii7 / vi7 / IVmaj7 / V7sus4→V7 终止挂留解决 与 副属七和弦（V7/vi、V7/V）。
    """
    bars = len(harmony)
    if bars == 0:
        return harmony
    scale_pcs = scale_pcs_of(score, mode=mode)
    dom_pc = (tonic + 7) % 12
    sub_pc = (tonic + 5) % 12
    ii_pc = (tonic + 2) % 12
    vi_pc = (tonic + 9) % 12 if mode == "major" else (tonic + 8) % 12
    iii_pc = (tonic + 4) % 12 if mode == "major" else (tonic + 3) % 12

    out: list[list[Chord]] = [list(row) for row in harmony]
    for b in range(bars):
        b_lo, b_hi, _bm = spans[b] if b < len(spans) else (b * 4.0, (b + 1) * 4.0, score.meter)
        bl = max(0.25, b_hi - b_lo)
        row = out[b]
        nxt_first = out[b + 1][0] if b + 1 < bars else None

        # 1) 终止前小节（全曲倒数第 2 节或 8 节乐段尾）属和弦：优先升级为 V7sus4 / V7 经典钢琴挂留解决
        is_major_cad = (b == bars - 2) or (bars >= 8 and b % 8 == 6 and nxt_first and nxt_first.root_pc == tonic)
        if (len(row) == 1 and row[0].root_pc == dom_pc and not row[0].name.endswith("dim")
                and nxt_first is not None and nxt_first.root_pc == tonic):
            m_first = _slot_notes(score, b_lo, b_lo + bl * 0.5)
            m_second = _slot_notes(score, b_lo + bl * 0.5, b_hi)
            v7sus = parse_chord(PC_NAME[dom_pc] + "7sus4")
            v7 = parse_chord(PC_NAME[dom_pc] + "7")
            if (is_major_cad and bl >= 3.5
                    and _no_melody_clash(v7sus.pcs, m_first)
                    and _no_melody_clash(v7.pcs, m_second)):
                out[b] = [v7sus, v7]
                continue
            m_all = _slot_notes(score, b_lo, b_hi)
            if _no_melody_clash(v7.pcs, m_all):
                out[b] = [v7]
                continue

        # 2) 逐槽位升级：副属七和弦 + 现代七/九和弦（严格保证 0 冲突且保留末小节纯净主和弦）
        if b == bars - 1:
            continue
        k = len(row)
        new_row: list[Chord] = []
        for i, ch in enumerate(row):
            lo = b_lo + i * bl / k
            hi = lo + bl / k
            mels = _slot_notes(score, lo, hi)
            mel_pcs = {pc % 12 for pc, _ in mels}
            nxt_ch = row[i + 1] if i + 1 < k else nxt_first
            upgraded = ch

            if len(ch.pcs) == 3 and not ch.name.endswith("dim"):
                r = ch.root_pc
                iv1 = (ch.pcs[1] - r) % 12
                iv2 = (ch.pcs[2] - r) % 12

                # 副属七和弦：iii→vi 若旋律有导音 #5 或不撞 5，升格为 V7/vi（如 E7 → Am）
                if (mode == "major" and r == iii_pc and nxt_ch is not None
                        and nxt_ch.root_pc == vi_pc and ((tonic + 7) % 12) not in mel_pcs):
                    sec_dom = parse_chord(PC_NAME[r] + "7")
                    if _no_melody_clash(sec_dom.pcs, mels) and ((tonic + 8) % 12 in mel_pcs or (b >= 3 and b % 4 in (2, 3))):
                        upgraded = sec_dom
                # 副属七和弦：I→IV 推入副歌/下属前，安全升格为 V7/IV（如 C7 → F），极具推进张力
                elif (mode == "major" and r == tonic and nxt_ch is not None
                      and nxt_ch.root_pc == sub_pc and b >= 3 and (b % 4 == 3 or (k == 2 and i == 1))
                      and ((tonic + 11) % 12) not in mel_pcs):
                    sec_dom_iv = parse_chord(PC_NAME[r] + "7")
                    if _no_melody_clash(sec_dom_iv.pcs, mels):
                        upgraded = sec_dom_iv
                # 副属七和弦：ii→V 若旋律出现 #4 或处于 4 节句尾推进，升格为重属 V7/V（如 D7 → G）
                elif (mode == "major" and r == ii_pc and nxt_ch is not None
                      and nxt_ch.root_pc == dom_pc
                      and (((tonic + 6) % 12) in mel_pcs or (b >= 5 and b % 4 == 2 and ((tonic + 5) % 12) not in mel_pcs))):
                    sec_dom = parse_chord(PC_NAME[r] + "7")
                    if _no_melody_clash(sec_dom.pcs, mels):
                        upgraded = sec_dom
                # 调式交替借用和弦（大调变格小下属）：IV → I 在后半段深情句尾且旋律不含自然 6 音时，可借用 iv（如 Fm → C）
                elif (mode == "major" and r == sub_pc and nxt_ch is not None
                      and nxt_ch.root_pc == tonic and b >= max(4, bars // 2)
                      and ((tonic + 9) % 12) not in mel_pcs and ((tonic + 4) % 12) not in mel_pcs
                      and (b == bars - 2 or b % 8 == 6)):
                    borr = parse_chord(PC_NAME[r] + "m6")
                    if _no_melody_clash(borr.pcs, mels):
                        upgraded = borr
                # 小三和弦（ii / vi / iv）→ 温暖七和弦（Dm7 / Am7 / Fm7）
                elif iv1 == 3 and iv2 == 7 and ((r + 10) % 12) in scale_pcs:
                    cand = parse_chord(PC_NAME[r] + "m7")
                    if _no_melody_clash(cand.pcs, mels):
                        upgraded = cand
                # 下属大三和弦（IV）→ 抒情大七或加九和弦（Fmaj7 / Fadd9）
                elif mode == "major" and r == sub_pc and iv1 == 4 and iv2 == 7:
                    for suf in ("maj7", "add9"):
                        cand = parse_chord(PC_NAME[r] + suf)
                        if all(p in scale_pcs for p in cand.pcs) and _no_melody_clash(cand.pcs, mels):
                            if suf == "maj7" and r in mel_pcs:
                                continue
                            upgraded = cand
                            break
                # 属和弦（V，且非末小节）→ 句尾/半终止优先 V7sus4→V7 或属七和弦（G7）
                elif r == dom_pc and iv1 == 4 and iv2 == 7 and nxt_ch is not None and nxt_ch.root_pc == tonic:
                    cand = parse_chord(PC_NAME[r] + "7")
                    if _no_melody_clash(cand.pcs, mels):
                        upgraded = cand
                # 主和弦（I）→ 柔和 Cadd9（当旋律不与 2 音摩擦且非极快曲时）
                elif mode == "major" and r == tonic and iv1 == 4 and iv2 == 7 and score.tempo <= 104:
                    cand = parse_chord(PC_NAME[r] + "add9")
                    if _no_melody_clash(cand.pcs, mels):
                        upgraded = cand
            new_row.append(upgraded)
        out[b] = new_row
    return out


def harmony_confidence(score: jianpu.Score,
                       harmony: list[list[Chord]]) -> list[float]:
    """估算每小节和声与旋律的吻合置信度（0..1），低置信度便于提示人工复核。"""
    spans = bar_spans_of(score)
    out: list[float] = []
    for b, chs in enumerate(harmony):
        b_lo, b_hi, _bm = spans[b] if b < len(spans) else (b * 4.0, (b + 1) * 4.0, score.meter)
        bl = max(0.25, b_hi - b_lo)
        k = max(1, len(chs))
        scores = []
        for i, ch in enumerate(chs):
            lo = b_lo + i * bl / k
            hi = lo + bl / k
            notes = _slot_notes(score, lo, hi)
            if not notes:
                scores.append(0.85)
                continue
            total = sum(w for _, w in notes)
            cover = sum(w for pc, w in notes if ch.has(pc)) / total
            clash = sum(w for pc, w in notes
                        if not ch.has(pc) and any((pc - c) % 12 == 1 for c in ch.pcs)) / total
            conf = max(0.05, min(0.99, 0.25 + 0.75 * cover - 0.65 * clash))
            scores.append(conf)
        out.append(round(sum(scores) / len(scores), 2))
    return out


def chords_from_symbols(symbols: list[str], tonic_pc: int = 0) -> list[Chord]:
    """把 ["C", "Am7", "G7"] 这类和弦名列表解析为 Chord 列表（支持任意标准和弦）。"""
    _ = tonic_pc
    return [parse_chord(s) for s in symbols]


def harmony_from_raw(raw_bars: list[list[str]], bars: int) -> list[list[Chord]]:
    """把 `@chords` 解析出的逐小节符号（含每小节 1~2 个和弦）转为按小节对齐的 harmony。"""
    if not raw_bars:
        return []
    parsed = [[parse_chord(s) for s in row[:2]] for row in raw_bars if row]
    if not parsed:
        return []
    repeated = (parsed * (bars // len(parsed) + 1))[:bars]
    return [list(row) for row in repeated]


def harmony_slots(harmony: list[list[Chord]],
                  bar_len_or_spans) -> list[tuple[float, float, Chord]]:
    """把"每小节 1~2 个和弦"摊平成 (起始拍, 时长, 和弦) 序列，兼容固定拍长与变拍小节表。"""
    out: list[tuple[float, float, Chord]] = []
    is_spans = isinstance(bar_len_or_spans, list)
    for b, chs in enumerate(harmony):
        k = max(1, len(chs))
        if is_spans and b < len(bar_len_or_spans):
            b_lo, b_hi, _bm = bar_len_or_spans[b]
            bl = max(0.25, b_hi - b_lo)
        else:
            bl = float(bar_len_or_spans) if not is_spans else 4.0
            b_lo = b * bl
        for i, ch in enumerate(chs):
            out.append((b_lo + i * bl / k, bl / k, ch))
    return out


def harmony_labels(harmony: list[list[Chord]]) -> list[str]:
    return ["/".join(c.name for c in chs) for chs in harmony]


def bar_density(score: jianpu.Score, bar: int, bar_len_or_spans) -> float:
    """该小节旋律密度 0..1：音符越多越接近 1。"""
    if isinstance(bar_len_or_spans, list) and bar < len(bar_len_or_spans):
        lo, hi, _bm = bar_len_or_spans[bar]
        bl = max(0.25, hi - lo)
    else:
        bl = float(bar_len_or_spans)
        lo, hi = bar * bl, (bar + 1) * bl
    cnt = sum(1 for n in score.notes
              if n.voice != "LH" and n.pitches and lo - 1e-9 <= n.start < hi)
    return min(1.0, cnt / max(bl * 1.6, 1.0))


def bar_energies(score: jianpu.Score, bars: int) -> list[float]:
    """结合曲式宏弧线（起→承→转→高潮→回落）、旋律音区高度与 `@section` 段落，
    计算每小节的情绪能量曲线（0.24..0.94），让伴奏随音乐推进自然展现层次与张力。
    """
    if bars <= 0:
        return []
    spans = bar_spans_of(score)
    bar_len = bar_len_of(score.meter)

    # 1) 分析旋律音区轮廓：旋律越高亢，情绪张力越强（真实伴奏者的核心直觉）
    rh_pitched = [n for n in score.notes if n.voice != "LH" and n.pitches]
    if rh_pitched:
        all_p = [max(n.pitches) for n in rh_pitched]
        p_lo = min(all_p)
        p_hi = max(all_p)
        p_span = max(5.0, float(p_hi - p_lo))
    else:
        p_lo, p_span = 60, 12.0

    mel_height: list[float] = []
    for b in range(bars):
        lo, hi = (spans[b][0], spans[b][1]) if b < len(spans) else (b * bar_len, (b + 1) * bar_len)
        ps = [max(n.pitches) for n in rh_pitched if lo - 1e-5 <= n.start < hi - 1e-5]
        if ps:
            # 最高音与平均音加权，灵敏捕捉副歌高音点
            peak_h = (max(ps) - p_lo) / p_span
            mean_h = (sum(ps) / len(ps) - p_lo) / p_span
            mel_height.append(max(0.0, min(1.0, 0.55 * mean_h + 0.45 * peak_h)))
        else:
            mel_height.append(0.32)

    # 2) 若谱面显式标了 @section，以段落情绪为基准并叠加旋律微起伏
    if score.sections:
        sec_map = []
        for s_beat, label in score.sections:
            sb = max(0, min(bars - 1, jianpu.bar_index_of(spans, s_beat)))
            low = label.strip().lower()
            if any(k in low for k in ("高潮", "爆发", "climax")):
                e = 0.88
            elif any(k in low for k in ("导歌", "预副歌", "pre", "桥", "bridge", "推进")):
                e = 0.64
            elif any(k in low for k in ("副歌", "chorus")) or low in ("b", "b段", "part b"):
                e = 0.80
            elif any(k in low for k in ("前奏", "尾奏", "intro", "outro", "尾声")):
                e = 0.28
            elif any(k in low for k in ("间奏", "interlude")):
                e = 0.56
            else:
                e = 0.38
            sec_map.append((sb, e))
        sec_map.sort()
        out = []
        cur = 0.40
        idx = 0
        for b in range(bars):
            while idx < len(sec_map) and sec_map[idx][0] <= b:
                cur = sec_map[idx][1]
                idx += 1
            phrase_swell = (0.0, 0.03, 0.06, 0.04)[b % 4]
            val = cur + (mel_height[b] - 0.5) * 0.14 + phrase_swell
            if b == bars - 1:
                val = min(val, 0.36)
            out.append(round(max(0.24, min(0.94, val)), 3))
        return out

    # 3) 无显式 @section 时：构建音乐学「起-承-转-合(高潮)-回落」自然推进弧线
    if bars <= 4:
        base_arc = [0.38, 0.52, 0.66, 0.38][:bars]
        return [round(max(0.26, min(0.86, base_arc[b] + (mel_height[b] - 0.5) * 0.14)), 3) for b in range(bars)]

    raw: list[float] = []
    for b in range(bars):
        pos = b / max(1, bars - 1)
        if b == bars - 1:
            macro = 0.34  # 末小节自然呼吸收束
        elif pos < 0.22:
            # 起：柔和诉说，留白铺垫（0.28 → 0.42）
            macro = 0.28 + (pos / 0.22) * 0.14
        elif pos < 0.50:
            # 承：流动展开，逐步蓄力（0.42 → 0.64）
            macro = 0.42 + ((pos - 0.22) / 0.28) * 0.22
        elif pos < 0.82:
            # 转→高潮：推进爆发，黄金分割点 0.68 达峰（0.68 → 0.94）
            peak_dist = abs(pos - 0.68) / 0.18
            macro = 0.94 - min(1.0, peak_dist) * 0.18
        else:
            # 合/尾声：余韵渐收（0.70 → 0.42）
            macro = 0.70 - ((pos - 0.82) / 0.18) * 0.28

        # 4 小节乐句推进微曲线：第 3 节略扬，第 4 节若紧接高潮则蓄力抬升
        p4 = b % 4
        phrase_lift = (-0.03, 0.01, 0.06, 0.04)[p4]
        val = 0.62 * macro + 0.28 * (0.28 + 0.72 * mel_height[b]) + phrase_lift
        raw.append(max(0.24, min(0.95, val)))

    # 轻量 3 点平滑（保持乐段 4 节跳升处的推进阶梯感，同时消除孤立噪点）
    out: list[float] = []
    for b in range(bars):
        if b == 0 or b == bars - 1 or (b % 4 == 0):
            out.append(round(raw[b], 3))
        else:
            sm = 0.22 * raw[b - 1] + 0.56 * raw[b] + 0.22 * raw[b + 1]
            out.append(round(max(0.24, min(0.94, sm)), 3))
    return out


# 默认只出钢琴伴奏：纯钢琴即兴伴奏
DEFAULT_PARTS = {"piano": True, "melody": False, "bass": False,
                 "drums": False, "strings": False}
PART_NAMES = {"piano": "钢琴伴奏", "melody": "主旋律",
              "bass": "贝斯", "drums": "鼓", "strings": "弦乐铺底"}


def _pentatonic_ratio(score: jianpu.Score) -> float:
    """估算旋律落在大调/小调五声音阶（1 2 3 5 6）上的时长占比。"""
    do_pc, _m, _t, _s = jianpu.key_info(score.key)
    penta = {(do_pc + s) % 12 for s in (0, 2, 4, 7, 9)}
    tot = hit = 0.0
    for n in score.notes:
        if n.voice == "LH" or not n.pitches:
            continue
        for p in n.pitches:
            tot += n.dur
            if (p % 12) in penta:
                hit += n.dur
    return hit / tot if tot > 0 else 0.0


def resolve_style(style: str, tempo: int, meter: tuple[int, int],
                  score: jianpu.Score | None = None) -> str:
    """风格 = auto 时按速度/拍号/五声特征猜一个：慢速五声→古风雅韵，慢歌/3/4→抒情，其余流行。"""
    if style in patterns.STYLES:
        return style
    if meter[0] == 3 or meter == (6, 8):
        return "ballad"
    if tempo <= 78 and score is not None and _pentatonic_ratio(score) >= 0.85:
        return "guofeng"
    return "ballad" if tempo <= 82 else "pop"


def color_slot_pcs(ch: Chord, mel_notes: list[tuple[int, float]],
                   scale_pcs: set[int], style: str,
                   is_pre_cadence: bool = False,
                   is_final: bool = False) -> tuple[int, ...]:
    """为三和弦安全增添流行/抒情/古风色彩音（add9 / m7 / 属7），严禁与旋律产生半音冲突。"""
    if len(ch.pcs) != 3 or is_final or ch.name.endswith("dim"):
        return ch.pcs
    r = ch.root_pc % 12
    iv1 = (ch.pcs[1] - r) % 12
    iv2 = (ch.pcs[2] - r) % 12
    cands: list[int] = []
    if iv1 == 3 and iv2 == 7:
        # 小三和弦：m7 或 madd9
        if style in ("guofeng", "lyrical"):
            cands = [(r + 2) % 12, (r + 10) % 12]
        else:
            cands = [(r + 10) % 12, (r + 2) % 12]
    elif iv1 == 4 and iv2 == 7:
        # 大三和弦：终止前优先属7，抒情/古风优先 add9，其次 maj7（无根音碰撞时）
        if is_pre_cadence:
            cands = [(r + 10) % 12, (r + 2) % 12]
        elif style in ("guofeng", "lyrical", "ballad"):
            cands = [(r + 2) % 12, (r + 11) % 12]
        else:
            cands = [(r + 2) % 12]

    mel_pcs = {pc % 12 for pc, _ in mel_notes}
    for c in cands:
        if c in ch.pcs or c not in scale_pcs:
            continue
        # 绝不与本槽旋律产生小二度 / b9 摩擦
        if any((mp - c) % 12 in (1, 11) for mp in mel_pcs):
            continue
        # maj7 仅在旋律未直接唱根音时使用，避免高八度根音与大七度紧贴
        if (c - r) % 12 == 11 and r in mel_pcs:
            continue
        return ch.pcs + (c,)
    return ch.pcs


def stepwise_bass_pcs(slots: list[tuple[float, float, Chord]],
                      style: str) -> list[int]:
    """计算级进流动转位低音（支持卡农下行低音线 C→G/B→Am→Em/G→F→C/E→Dm、上行经过与终止四六 I/5→V）。"""
    n = len(slots)
    out = [ch.root_pc % 12 for _, _, ch in slots]
    if n < 3 or style == "bright":
        return out

    def _signed_step(a: int, b: int) -> int:
        d = (b - a) % 12
        return d - 12 if d > 6 else d

    for i in range(1, n - 1):
        ch = slots[i][2]
        if ch.name.endswith("dim") or len(ch.pcs) < 3:
            continue
        prev_b = out[i - 1]
        next_r = slots[i + 1][2].root_pc % 12
        cur_r = ch.root_pc % 12
        # 首尾/同和弦连续时不转位；终止前属和弦（倒数第 2 槽）保持根音确保强收束
        if i == n - 2 or prev_b == cur_r or next_r == cur_r:
            continue
        # 1) 优先一转（三音低音，如 G/B、C/E、Em/G、F/A），构成流畅级进低音线
        third_pc = ch.pcs[1] % 12
        d1 = _signed_step(prev_b, third_pc)
        d2 = _signed_step(third_pc, next_r)
        if 1 <= abs(d1) <= 2 and 1 <= abs(d2) <= 2 and (d1 * d2 > 0):
            out[i] = third_pc
            continue
        # 2) 终止四六和弦 / 经过低音持续（二转五音低音，如 C/G → G7 或 F/C → C）
        fifth_pc = ch.pcs[2] % 12
        if fifth_pc == next_r and abs(_signed_step(prev_b, fifth_pc)) <= 3:
            out[i] = fifth_pc
            continue
        # 3) 次选七音下行经过（如 Am → Am/G → F，即 7 音在低音向下级进到下一根音）
        if len(ch.pcs) >= 4:
            sev_pc = ch.pcs[3] % 12
            sd1 = _signed_step(prev_b, sev_pc)
            sd2 = _signed_step(sev_pc, next_r)
            if -2 <= sd1 <= -1 and -2 <= sd2 <= -1:
                out[i] = sev_pc
    return out


def _melody_min_pitch(score: jianpu.Score, lo: float, hi: float) -> int | None:
    """取 [lo, hi) 内主旋律的最低音高（供钢琴伴奏自动让出旋律音区）。"""
    pitches = [min(n.pitches) for n in score.notes
               if n.voice != "LH" and n.pitches
               and n.start < hi - 1e-6 and n.start + n.dur > lo + 1e-6]
    return min(pitches) if pitches else None


_DYN_VEL = {"pp": 60, "p": 72, "mp": 84, "mf": 96, "f": 108, "ff": 118}


def _emit_melody_notes(track: Track, rh_notes: list[jianpu.Note],
                       spans: list[tuple[float, float, tuple[int, int]]],
                       rng: random.Random | None,
                       humanize: bool = True) -> None:
    """把右手旋律精确写入音轨，完整响应连音线、跳音、重音、力度、倚音与延长号。"""
    dyn_vel = 96
    in_slur = 0
    ordered = sorted(rh_notes, key=lambda n: (n.start, n.dur))
    for idx, n in enumerate(ordered):
        if n.dynamic and n.dynamic in _DYN_VEL:
            dyn_vel = _DYN_VEL[n.dynamic]
        if n.slur_start:
            in_slur += n.slur_start
        if not n.pitches:
            if n.slur_end:
                in_slur = max(0, in_slur - n.slur_end)
            continue

        b_idx = jianpu.bar_index_of(spans, n.start)
        b_lo = spans[b_idx][0] if b_idx < len(spans) else 0.0
        base_vel = dyn_vel
        if abs(n.start - b_lo) < 1e-4:
            base_vel += 5
        if n.dur >= 2.0:
            base_vel += 3
        if n.accent:
            base_vel += 12

        # 倚音：紧贴主音起音前轻快滑入
        if n.grace:
            g_step = min(0.14, max(0.06, n.dur * 0.25))
            g_start = max(0.0, n.start - g_step * len(n.grace))
            for gi, gp in enumerate(n.grace):
                track.add(g_start + gi * g_step, max(0.06, g_step * 0.95),
                          gp, max(36, min(115, base_vel - 14)))

        # 演奏法时值比例：连音线极连贯，断奏短促，延长号适度延续（不撞下个音）
        slurred = (in_slur > 0) and (n.slur_end == 0)
        if n.staccato:
            dur = max(0.08, n.dur * 0.45)
        elif slurred:
            dur = max(0.10, n.dur * 0.995)
        elif n.fermata:
            nxt_start = ordered[idx + 1].start if idx + 1 < len(ordered) else (n.start + n.dur * 1.45)
            dur = max(0.12, min(n.dur * 1.35, nxt_start - n.start - 0.02))
        else:
            dur = max(0.10, n.dur * 0.96)

        top_p = max(n.pitches)
        for p in sorted(set(n.pitches)):
            v = base_vel + (3 if p == top_p else -6)
            if humanize and rng is not None:
                v += rng.randint(-2, 2)
            track.add(n.start, dur, p, max(38, min(124, v)))

        if n.slur_end:
            in_slur = max(0, in_slur - n.slur_end)


def _select_cue_chord(entry_ch: Chord, first_pitch: int | None,
                      mode: str, tonic: int) -> Chord:
    """为开口第一音挑选最协和的定音引子和弦：优先用首小节和弦，若与开口音半音摩擦则选包含该音的调内主/下属/属和弦。"""
    if first_pitch is None:
        return entry_ch
    fpc = first_pitch % 12
    # 若开口音在首和弦内，或是顺耳的 add9/6/7 色彩音，直接用首和弦定音
    if fpc in entry_ch.pcs or not any((fpc - c) % 12 in (1, 11) for c in entry_ch.pcs):
        return entry_ch
    pool = diatonic_minor(tonic) if mode == "minor" else diatonic(tonic)
    for ch in pool:
        if fpc in ch.pcs and not ch.name.endswith("dim"):
            return ch
    return entry_ch


def _add_pitch_cue_intro(piano: Track | None, strings: Track | None,
                         score: jianpu.Score, harmony: list[list[Chord]],
                         style: str, texture: str, mode: str, tonic: int,
                         rng: random.Random, intro: str,
                         lh_shift: int = 0) -> float:
    """在主旋律进入前生成专业声乐定音前奏/给音和弦，返回前奏总拍数 intro_beats。

    设计遵循声乐艺术指导原则：
      - cue（1 小节给音和弦）：首拍饱满滚奏和弦 + 清晰将主旋律第一个音的真实音高置于最高声部铃音，
        半小节处轻盈点音巩固音高与律动，末拍留出自然换气口，让歌者一秒锁定开口音高！
      - 2bar（2 小节前奏）：主和弦铺情绪 → 属/入口和弦在尾拍轻给开口第一音；
      - 4bar（4 小节艺术歌曲前奏）：Iadd9 → vi7 → IVmaj7 → V7sus4/V7 完整乐句引子 + 开口定音。
    """
    if intro not in ("cue", "2bar", "4bar") or piano is None:
        return 0.0
    bl = bar_len_of(score.meter)
    rh_pitched = sorted((n for n in score.notes if n.voice != "LH" and n.pitches),
                        key=lambda n: (n.start, n.dur))
    first_pitch = max(rh_pitched[0].pitches) if rh_pitched else None
    entry_ch = harmony[0][0] if (harmony and harmony[0]) else (
        diatonic_minor(tonic)[0] if mode == "minor" else diatonic(tonic)[0]
    )
    cue_ch = _select_cue_chord(entry_ch, first_pitch, mode, tonic)

    def _emit_cue_bar(t0: float, dur: float, ch: Chord, cue_p: int | None) -> None:
        ev_mark = len(piano.events)
        sh = max(-24, min(24, int(lh_shift)))
        lh = patterns._piano_bass(ch.root_pc, lo=max(24, 38 + sh), hi=max(36, 51 + sh))
        deep_lh = lh - 12 if lh - 12 >= 31 else lh
        mid_hi = min(69, (cue_p - 3) if (cue_p is not None and cue_p >= 58) else 67)
        mid_v = patterns.voicing(ch.pcs, lo=max(46, mid_hi - 14), hi=max(56, mid_hi))
        roll_base = sorted(set([deep_lh, lh] + mid_v) - ({cue_p} if cue_p is not None else set()))
        # 第 1 拍：温暖宽广的滚奏定音和弦，最高音轻亮突出开口音高（避免重复叠击同一音高）
        if roll_base:
            patterns._piano_hit(piano, t0, max(0.5, dur - 0.14), roll_base,
                                56, rng, score.tempo, jitter=2.0, roll_ms=26.0)
        if cue_p is not None:
            # 最高声部主音定音铃音紧随滚奏之后单独发声，确保一眼一耳锁定开口音高
            cue_delay = patterns._ms_to_beats(26.0 * len(roll_base), score.tempo)
            piano.add(t0 + cue_delay, max(0.5, dur - cue_delay - 0.14), cue_p, 68)
            # 半小节处轻点一次「伴随三/五度 + 开口音」，同时给出节拍律动与准确音高
            if dur >= 2.5:
                mid_t = t0 + (dur * 0.5 if score.meter != (3, 4) else 2.0)
                support = mid_v[-1] if mid_v else max(48, cue_p - 7)
                bell_notes = sorted({support, cue_p}) if abs(cue_p - support) >= 2 else [cue_p]
                patterns._piano_hit(piano, mid_t, max(0.4, (t0 + dur - 0.14) - mid_t),
                                    bell_notes, 58, rng, score.tempo, jitter=2.0, roll_ms=10.0)
        patterns._pedalize_slot(piano, ev_mark, t0 + dur - 0.08, is_final=False)
        if strings is not None:
            patterns.strings_slot(strings, t0, dur - 0.10, ch.pcs, rng, score.tempo,
                                  vel=36, is_final=False)

    if intro == "cue":
        _emit_cue_bar(0.0, bl, cue_ch, first_pitch)
        return bl

    # 构造 2 小节或 4 小节经典声乐前奏和声进行
    tonic_ch = parse_chord(PC_NAME[tonic] + ("m" if mode == "minor" else "add9"))
    dom_pc = (tonic + 7) % 12
    dom_ch = parse_chord(PC_NAME[dom_pc] + "7sus4")
    dom7_ch = parse_chord(PC_NAME[dom_pc] + "7")

    if intro == "2bar":
        intro_bars = 2
        prev_v = patterns.piano_slot(
            piano, 0.0, bl, tonic_ch.pcs, style, 0.25, rng, score.tempo,
            texture=texture or ("guofeng" if style == "guofeng" else "flowing"),
            meter=score.meter, prev_voicing=None, is_final=False, energy=0.40,
            octave_shift=lh_shift, bass_pc=tonic_ch.root_pc, mel_lo=None, phrase_pos=0.25,
        )
        if strings is not None:
            patterns.strings_slot(strings, 0.0, bl, tonic_ch.pcs, rng, score.tempo, vel=36)
        _emit_cue_bar(bl, bl, cue_ch, first_pitch)
        return intro_bars * bl

    # 4bar 完整前奏：Iadd9 → vi7 → IVmaj7 → 开口定音和弦（小调 i → VI → iv7 → 开口定音）
    intro_bars = 4
    if mode == "minor":
        prog = [
            tonic_ch,
            parse_chord(PC_NAME[(tonic + 8) % 12]),
            parse_chord(PC_NAME[(tonic + 5) % 12] + "m7"),
        ]
    else:
        prog = [
            tonic_ch,
            parse_chord(PC_NAME[(tonic + 9) % 12] + "m7"),
            parse_chord(PC_NAME[(tonic + 5) % 12] + "maj7"),
        ]
    prev_v = None
    prev_sv = None
    intro_tex = texture or ("guofeng" if style == "guofeng" else "flowing")
    for ib, ich in enumerate(prog):
        prev_v = patterns.piano_slot(
            piano, ib * bl, bl, ich.pcs, style, 0.22, rng, score.tempo,
            texture=intro_tex, meter=score.meter, prev_voicing=prev_v,
            is_final=False, energy=0.38 + ib * 0.07, octave_shift=lh_shift,
            bass_pc=ich.root_pc, mel_lo=None, phrase_pos=ib / 3.0,
        )
        if strings is not None:
            prev_sv = patterns.strings_slot(
                strings, ib * bl, bl, ich.pcs, rng, score.tempo,
                vel=34 + ib * 4, prev_voicing=prev_sv,
            )
    # 第 4 小节前半轻过属挂留，后半以饱满定音和弦把主旋律第一音清晰托出
    if bl >= 3.5:
        patterns.piano_slot(
            piano, 3.0 * bl, bl * 0.5, dom_ch.pcs, style, 0.25, rng, score.tempo,
            texture="block", meter=score.meter, prev_voicing=prev_v,
            is_final=False, energy=0.48, octave_shift=lh_shift,
            bass_pc=dom_ch.root_pc, mel_lo=None, phrase_pos=0.75,
        )
        _emit_cue_bar(3.0 * bl + bl * 0.5, bl * 0.5, cue_ch if first_pitch is not None else dom7_ch, first_pitch)
    else:
        _emit_cue_bar(3.0 * bl, bl, cue_ch, first_pitch)
    return intro_bars * bl


def build_song(score: jianpu.Score, harmony: list[list[Chord]] | None = None,
               style: str = "auto", seed: int = 0,
               parts: dict[str, bool] | None = None,
               texture: str = "", bass_mode: str = "",
               drum_mode: str = "", improv: float = 0.5,
               intro: str = "none") -> Song:
    """把旋律 + 和声展开成多轨 Song（带专业和声色彩、级进低音、双手和弦织体、开口定音前奏与即兴加花）。"""
    parts = dict(DEFAULT_PARTS if parts is None else parts)
    if not any(parts.values()):
        raise ValueError("至少要选择一件乐器")
    style = resolve_style(style, score.tempo, score.meter, score=score)
    rng = random.Random(seed)
    spans = bar_spans_of(score)
    bar_len = bar_len_of(score.meter)
    mode, tonic = detect_mode(score)
    scale_pcs = scale_pcs_of(score, mode=mode)
    harmony = harmony or assign_chords(score)
    bars = len(harmony)
    while len(spans) < bars:
        last_end = spans[-1][1] if spans else 0.0
        spans.append((round(last_end, 6), round(last_end + bar_len, 6), score.meter))
    energies = bar_energies(score, bars)

    tracks: list[Track] = []
    rh_notes = [n for n in score.notes if n.voice != "LH"]
    lh_notes = [n for n in score.notes if n.voice == "LH"]
    custom_lh_bars = custom_lh_bars_of(score)
    lh_shift = int(getattr(score, "lh_shift", 0) or 0)

    if parts.get("melody"):
        melody = Track("melody", channel=1, program=0)
        _emit_melody_notes(melody, rh_notes, spans, rng, humanize=True)
        tracks.append(melody)

    piano = Track("piano", channel=2, program=0) if parts.get("piano") else None
    bass = Track("bass", channel=3, program=33) if parts.get("bass") else None
    strings = Track("strings", channel=4, program=48) if parts.get("strings") else None
    drums = Track("drums", channel=10, program=0) if parts.get("drums") else None

    slots = harmony_slots(harmony, spans)
    bass_pcs = stepwise_bass_pcs(slots, style)
    dens = [bar_density(score, b, spans) for b in range(bars)]
    prev_piano_v: list[int] | None = None
    prev_str_v: list[int] | None = None

    for i, (start, dur, ch) in enumerate(slots):
        b = min(bars - 1, jianpu.bar_index_of(spans, start))
        bm = spans[b][2] if b < len(spans) else score.meter
        is_final = (i == len(slots) - 1) and (b == bars - 1)
        is_pre_cadence = (i == len(slots) - 2)
        energy = energies[b]
        slot_mels = _slot_notes(score, start, start + dur)
        colored_pcs = color_slot_pcs(
            ch, slot_mels, scale_pcs, style,
            is_pre_cadence=is_pre_cadence, is_final=is_final,
        )
        mel_lo = _melody_min_pitch(score, start, start + dur)
        phrase_pos = (b % 4) / 3.0
        b_pc = bass_pcs[i]
        nxt_b_pc = bass_pcs[i + 1] if i + 1 < len(bass_pcs) else None
        nxt_bar = min(bars - 1, b + 1)
        next_energy = energies[nxt_bar] if nxt_bar < len(energies) else energy
        is_bar_last_slot = (i + 1 >= len(slots)) or (jianpu.bar_index_of(spans, slots[i + 1][0]) != b)
        is_push = (
            (not is_final) and is_bar_last_slot
            and ((next_energy > energy + 0.07) or (b % 4 == 3 and energy >= 0.44))
        )

        if piano is not None and b not in custom_lh_bars:
            prev_piano_v = patterns.piano_slot(
                piano, start, dur, colored_pcs, style, dens[b], rng, score.tempo,
                texture=texture, meter=bm, prev_voicing=prev_piano_v,
                is_final=is_final, energy=energy, octave_shift=lh_shift,
                bass_pc=b_pc, mel_lo=mel_lo, phrase_pos=phrase_pos,
                next_bass_pc=nxt_b_pc, is_push=is_push, scale_pcs=scale_pcs,
            )
        if bass is not None:
            patterns.bass_slot(
                bass, start, dur, b_pc, style, rng, score.tempo,
                nxt_b_pc, mode=bass_mode, meter=bm, scale_pcs=scale_pcs,
                is_final=is_final, energy=energy,
            )
        if strings is not None:
            # 轻柔主歌开头克制弦乐，推进至中后段与高潮渐强烘托情绪
            str_vel = int(24 + energy * 34)
            prev_str_v = patterns.strings_slot(
                strings, start, dur, colored_pcs, rng, score.tempo,
                vel=str_vel, prev_voicing=prev_str_v,
                is_final=is_final, energy=energy,
            )

    # 写入用户手工编辑的左手伴奏音符/和弦（逐小节精确覆盖自动织体，并同步延音）
    if piano is not None and custom_lh_bars:
        for b in sorted(custom_lh_bars):
            ev_mark = len(piano.events)
            b_lo, b_hi, _bm = spans[b] if 0 <= b < len(spans) else (b * bar_len, (b + 1) * bar_len, score.meter)
            for n in sorted(lh_notes, key=lambda m: (m.start, m.dur)):
                if not n.pitches or jianpu.bar_index_of(spans, n.start) != b:
                    continue
                ps = sorted(set(n.pitches))
                base_vel = 66 + (6 if abs(n.start - b_lo) < 1e-4 else 0)
                for idx, p in enumerate(ps):
                    v_bias = 3 if idx == 0 else (-2 if idx < len(ps) - 1 else 0)
                    piano.add(n.start, max(0.10, n.dur * 0.95), p,
                              max(32, min(115, base_vel + v_bias + rng.randint(-2, 2))))
            patterns._pedalize_slot(piano, ev_mark, b_hi, is_final=(b == bars - 1))

    # M3 即兴加花（挂在钢琴轨上，严格避开旋律起音、半音冲突与手工左手小节，支持长间奏乐句）
    fills: list[improvise.Fill] = []
    if piano is not None and improv > 0:
        auto_slots = [s for s in slots
                      if min(bars - 1, jianpu.bar_index_of(spans, s[0])) not in custom_lh_bars]
        if auto_slots:
            fills = improvise.add_piano_fills(
                piano, score, auto_slots, bar_len, bars, scale_pcs,
                style=style, rng=rng, improv=improv, spans=spans,
                energies=energies,
            )

    if drums is not None:
        for b in range(bars):
            b_lo, b_hi, bm = spans[b] if b < len(spans) else (b * bar_len, (b + 1) * bar_len, score.meter)
            bl_cur = max(0.5, b_hi - b_lo)
            is_final = (b == bars - 1)
            do_fill = (b % 4 == 3) and not is_final
            do_crash = (b == 0) or (b % 8 == 0)
            patterns.drum_bar(
                drums, b_lo, bl_cur, style, rng, score.tempo,
                fill=do_fill, crash=do_crash, meter=bm,
                mode=drum_mode, is_final=is_final, energy=energies[b],
            )

    for t in (piano, bass, strings, drums):
        if t is not None:
            tracks.append(t)

    # 开口定音前奏：只加在伴奏 Song 前面并整体顺移正曲事件，绝对不碰用户的原始简谱 Score！
    intro_beats = 0.0
    if intro in ("cue", "2bar", "4bar"):
        intro_piano = Track("piano", channel=2, program=0)
        intro_strings = Track("strings", channel=4, program=48) if strings is not None else None
        intro_beats = _add_pitch_cue_intro(
            intro_piano, intro_strings, score, harmony,
            style=style, texture=texture, mode=mode, tonic=tonic,
            rng=rng, intro=intro, lh_shift=lh_shift,
        )
        if intro_beats > 0:
            for t in tracks:
                for e in t.events:
                    e.start = round(e.start + intro_beats, 6)
                for cc in t.ccs:
                    cc.start = round(cc.start + intro_beats, 6)
            if piano is not None:
                piano.events = intro_piano.events + piano.events
                piano.ccs = intro_piano.ccs + piano.ccs
            else:
                tracks.insert(0, intro_piano)
            if strings is not None and intro_strings is not None:
                strings.events = intro_strings.events + strings.events
            # 同步更新加花事件引用（加花事件已在 piano.events 中原地顺移，无需重复加）

    return Song(
        title=score.title,
        tempo=score.tempo,
        meter=score.meter,
        tracks=tracks,
        fills=fills,
        mode=mode,
        intro_beats=intro_beats,
    )


def build_score_only(score: jianpu.Score, include_lh: bool = True) -> Song:
    """100% 忠实还原谱面上的每一个音符与专业符号（零加花、零抖动），供『仅听原谱』核对。

    include_lh=False 时严格仅播放纯简谱原旋律（不含任何伴奏）。
    """
    spans = bar_spans_of(score)
    melody = Track("melody", channel=1, program=0)
    rh_notes = [n for n in score.notes if n.voice != "LH"]
    _emit_melody_notes(melody, rh_notes, spans, rng=None, humanize=False)

    tracks = [melody]
    if include_lh:
        custom_lh_bars = custom_lh_bars_of(score)
        lh_track = Track("piano", channel=2, program=0)
        for n in score.notes:
            if not n.pitches or n.voice != "LH":
                continue
            b = jianpu.bar_index_of(spans, n.start)
            if b not in custom_lh_bars:
                continue
            b_lo = spans[b][0] if b < len(spans) else 0.0
            vel = 72 + (4 if abs(n.start - b_lo) < 1e-4 else 0)
            for p in sorted(set(n.pitches)):
                lh_track.add(n.start, max(0.10, n.dur * 0.96), p, min(115, vel))
        if lh_track.events:
            tracks.append(lh_track)

    mode, _ = detect_mode(score)
    return Song(
        title=score.title,
        tempo=score.tempo,
        meter=score.meter,
        tracks=tracks,
        fills=[],
        mode=mode,
    )
