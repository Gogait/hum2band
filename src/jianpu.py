"""简谱文本解析与序列化器

本模块由 hum2band 独立维护，负责简谱文本的解析与序列化。

语法（贴近手写简谱）：

  @title   小星星
  @tempo   96            # 每分钟四分音符数
  @meter   4/4           # 拍号，支持 4/4、3/4、2/4、6/8 等
  @key     C             # 1 = C（支持 C/D/E/F/G/A/B、Bb/bB、F#/#F 及 Am/Em/Dm 等小调）
  @octave  5             # 1 所在的八度（5 = 中央 C 上面那一组，即 C5=72）
  @voice   RH            # 声部，可多个（RH/LH 各自从第 0 拍开始）
  @chords  C | F/G | C   # 可选：手写每小节和声（一小节两个和弦用 / 隔开）
  @section 主歌          # 可选：段落标记（主歌/副歌/前奏/间奏/尾奏等）
  @lyric   一闪一闪亮晶晶  # 可选：歌词（一字对一音，仅用句尾标点辅助终止式）

  音符： 1 2 3 4 5 6 7 0
    - 升降：   #4   b7
    - 八度点： 1' 高八度  1'' 高两八度  1, 低八度  1,, 低两八度
    - 时值：   默认一拍
               1_  八分   1__ 十六分   1___ 三十二分
               1.  附点（1.5 拍）   1_. / 1._  附点八分（0.75 拍）
               1-  延长一拍（共两拍）  1-- 共三拍   1 - - 同义（独立延音线）
    - 和弦：   [1 3 5]  同时发声；时值写在括号外 [1 3 5]-  [1 3 5]_
    - 连音：   1~1、1~ 1、1 ~ 1 或跨小节 1~ | 1  同音高合并时值

  | 是小节线，只做计拍校验，不影响时值。整行以 # 开头（非 #数字）视为注释。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

SEMITONES = {1: 0, 2: 2, 3: 4, 4: 5, 5: 7, 6: 9, 7: 11}

# 调名 → (1 的音高类 do_pc, 调式 "major"|"minor", 调式主音音高类 tonic_pc, 规范大调/关系大调名)
_KEY_INFO: dict[str, tuple[int, str, int, str]] = {
    # 大调
    "C":  (0, "major", 0, "C"),
    "G":  (7, "major", 7, "G"),
    "D":  (2, "major", 2, "D"),
    "A":  (9, "major", 9, "A"),
    "E":  (4, "major", 4, "E"),
    "B":  (11, "major", 11, "B"),
    "F#": (6, "major", 6, "F#"),
    "#F": (6, "major", 6, "F#"),
    "C#": (1, "major", 1, "C#"),
    "#C": (1, "major", 1, "C#"),
    "F":  (5, "major", 5, "F"),
    "bB": (10, "major", 10, "bB"),
    "Bb": (10, "major", 10, "bB"),
    "bE": (3, "major", 3, "bE"),
    "Eb": (3, "major", 3, "bE"),
    "bA": (8, "major", 8, "bA"),
    "Ab": (8, "major", 8, "bA"),
    "bD": (1, "major", 1, "bD"),
    "Db": (1, "major", 1, "bD"),
    "bG": (6, "major", 6, "bG"),
    "Gb": (6, "major", 6, "bG"),
    # 小调（按简谱首调习惯：Am 的 1 = C，6 = A）
    "Am":  (0, "minor", 9, "C"),
    "Em":  (7, "minor", 4, "G"),
    "Bm":  (2, "minor", 11, "D"),
    "F#m": (9, "minor", 6, "A"),
    "#Fm": (9, "minor", 6, "A"),
    "C#m": (4, "minor", 1, "E"),
    "#Cm": (4, "minor", 1, "E"),
    "G#m": (11, "minor", 8, "B"),
    "#Gm": (11, "minor", 8, "B"),
    "Dm":  (5, "minor", 2, "F"),
    "Gm":  (10, "minor", 7, "bB"),
    "Cm":  (3, "minor", 0, "bE"),
    "Fm":  (8, "minor", 5, "bA"),
    "Bbm": (1, "minor", 10, "bD"),
    "bBm": (1, "minor", 10, "bD"),
    "Ebm": (6, "minor", 3, "bG"),
    "bEm": (6, "minor", 3, "bG"),
}

# 兼容旧接口：调名 → 简谱 1 的音高类 (do_pc)
KEY_PC: dict[str, int] = {k: v[0] for k, v in _KEY_INFO.items()}

NOTE_RE = re.compile(
    r"^(?P<acc>[#b=♮♯♭]?)(?P<deg>[0-7])(?P<oct>[',]*)"
    r"(?:(?P<dur1>[-_]*)(?P<dot1>\.?)|(?P<dot2>\.)(?P<dur2>[-_]+))$"
)
CHORD_RE = re.compile(r"^\[([^\]]*)\](?:([-_]*)(\.?)|(\.)([-_]+))$")
METER_TOK_RE = re.compile(r"^\[M:(\d+)/(\d+)\]$", re.IGNORECASE)
DYN_TOK_RE = re.compile(r"^\[D:(pp|p|mp|mf|f|ff)\]$", re.IGNORECASE)
ENDING_TOK_RE = re.compile(r"^\[([12])\.$")
TOKEN_RE = re.compile(
    r"\[M:\d+/\d+\]|\[D:(?:pp|p|mp|mf|f|ff)\]|\[[12]\.|3\(|\{[^}]*\}"
    r"|\[[^\]]*\][-_\.~^>!]*|:\|\|:|\|:|:\||\|\||\||\)|\(|~|[^\s()]+",
    re.IGNORECASE,
)

# 标准可表达时值（降序，用于 dumps 分解任意时值，覆盖 全/2分/4分/8分/16分/32分/64分 及其附点）
_STD_DURS: list[tuple[float, str]] = [
    (4.0, "---"),
    (3.0, "--"),
    (2.0, "-"),
    (1.5, "."),
    (1.0, ""),
    (0.75, "_."),
    (0.5, "_"),
    (0.375, "__."),
    (0.25, "__"),
    (0.1875, "___."),
    (0.125, "___"),
    (0.09375, "____."),
    (0.0625, "____"),
]


def key_info(key: str) -> tuple[int, str, int, str]:
    """返回 (do_pc, mode, tonic_pc, major_key_name)。认不出时回退 C 大调。"""
    k = (key or "C").strip()
    if k in _KEY_INFO:
        return _KEY_INFO[k]
    # 大小写容错（如 "am" → "Am"，"bb" → "bB"）
    for name, info in _KEY_INFO.items():
        if name.lower() == k.lower():
            return info
    return _KEY_INFO["C"]


_MAJOR_BY_PC = ["C", "bD", "D", "bE", "E", "F", "F#", "G", "bA", "A", "bB", "B"]
_MINOR_BY_PC = ["Cm", "C#m", "Dm", "Ebm", "Em", "Fm", "F#m", "Gm", "G#m", "Am", "Bbm", "Bm"]


def transpose_key(key: str, semitones: int) -> str:
    """把调名按半音数移调（保持原大/小调性质）。"""
    shift = int(semitones) % 12
    if shift == 0:
        return key
    do_pc, mode, tonic_pc, _ = key_info(key)
    if mode == "minor":
        return _MINOR_BY_PC[(tonic_pc + shift) % 12]
    return _MAJOR_BY_PC[(do_pc + shift) % 12]


def parse_chords_directive(raw: str) -> list[list[str]]:
    """解析 `@chords C | F/G | Am G | C` 为逐小节符号列表。"""
    body = raw.strip()
    if body.lower().startswith("@chords"):
        body = body[len("@chords"):].strip()
    if not body:
        return []
    bars: list[list[str]] = []
    if "|" in body:
        for seg in body.split("|"):
            seg = seg.strip()
            if not seg:
                continue
            toks = [s for part in seg.split() for s in part.split("/") if s.strip()]
            if toks:
                bars.append(toks[:2])
    else:
        for part in body.split():
            toks = [s for s in part.split("/") if s.strip()]
            if toks:
                bars.append(toks[:2])
    return bars


@dataclass
class Note:
    start: float
    dur: float
    pitches: list[int]
    voice: str = "RH"
    slur_start: int = 0       # 连音线/圆滑线起点数 `(`
    slur_end: int = 0         # 连音线/圆滑线终点数 `)`
    fermata: bool = False     # 延长号 `𝄐` (`^`)
    staccato: bool = False    # 跳音/断奏 (`!`)
    accent: bool = False      # 重音 (`>`)
    tuplet: int = 0           # 三连音标记（3 表示三连音 `3(...)`）
    grace: list[int] = field(default_factory=list)  # 倚音音高 `{5_}`
    dynamic: str = ""         # 力度记号 pp/p/mp/mf/f/ff (`[D:mf]`)
    lyrics: dict[int, str] = field(default_factory=dict)  # 按段号对齐歌词：{1: "人", 2: "人"}


@dataclass
class Score:
    title: str = "untitled"
    tempo: int = 100
    meter: tuple[int, int] = (4, 4)
    key: str = "C"
    octave: int = 5
    notes: list[Note] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    comments: list[str] = field(default_factory=list)
    lyrics: list[str] = field(default_factory=list)
    chords_raw: list[list[str]] = field(default_factory=list)
    sections: list[tuple[float, str]] = field(default_factory=list)
    lh_shift: int = 0
    lh_custom_bars: set[int] = field(default_factory=set)
    # 逐小节精确边界与拍号：[(start_beat, end_beat, (num, den)), ...]；空列表时按固定 meter 切分
    bar_spans: list[tuple[float, float, tuple[int, int]]] = field(default_factory=list)
    # 特殊小节线样式：{barline_idx: "|:" | ":|" | ":||:" | "||"}（0 = 第 1 小节左线，bars = 末小节右线）
    bar_styles: dict[int, str] = field(default_factory=dict)
    # 反复房子号：{bar_idx: "1." | "2."}
    endings: dict[int, str] = field(default_factory=dict)


def melody_fingerprint(score: Score) -> tuple:
    """原谱主旋律不可变指纹：用于严格断言伴奏生成/重配绝不会改动用户原谱的任何一个音符或记号。"""
    rh = sorted((n for n in score.notes if n.voice != "LH"), key=lambda m: (m.start, m.dur))
    return (
        score.title, score.tempo, score.meter, score.key, score.octave,
        tuple(score.bar_spans),
        tuple(sorted(score.bar_styles.items())),
        tuple(sorted(score.endings.items())),
        tuple(
            (round(n.start, 5), round(n.dur, 5), tuple(n.pitches),
             n.slur_start, n.slur_end, n.fermata, n.staccato, n.accent,
             n.tuplet, tuple(n.grace), n.dynamic,
             tuple(sorted((int(k), str(v)) for k, v in (n.lyrics or {}).items() if v)))
            for n in rh
        ),
    )


def pure_melody_copy(score: Score) -> Score:
    """抽取不含任何左手伴奏/和弦的纯原谱副本（供『原谱编辑器』与『仅听原谱』使用）。"""
    import copy as _copy
    rh_notes = [_copy.deepcopy(n) for n in score.notes if n.voice != "LH"]
    return Score(
        title=score.title,
        tempo=score.tempo,
        meter=score.meter,
        key=score.key,
        octave=score.octave,
        notes=rh_notes,
        warnings=list(score.warnings),
        comments=list(score.comments),
        lyrics=list(score.lyrics),
        chords_raw=[],
        sections=list(score.sections),
        lh_shift=0,
        lh_custom_bars=set(),
        bar_spans=list(score.bar_spans),
        bar_styles=dict(score.bar_styles),
        endings=dict(score.endings),
    )


def bar_spans_of(score: Score) -> list[tuple[float, float, tuple[int, int]]]:
    """返回每小节的精确 (起始拍, 结束拍, (分子, 分母))；优先保留谱面原始小节线与变拍。"""
    if score.bar_spans:
        clean = [(round(float(a), 6), round(float(b), 6), (int(m[0]), int(m[1])))
                 for a, b, m in score.bar_spans if b > a + 1e-5]
        if clean:
            return clean
    bl = score.meter[0] * 4.0 / max(score.meter[1], 1)
    total = max((n.start + n.dur for n in score.notes), default=0.0)
    n_bars = max(1, int(math.ceil(total / bl - 1e-6)))
    return [(round(i * bl, 6), round((i + 1) * bl, 6), score.meter) for i in range(n_bars)]


def bar_index_of(spans: list[tuple[float, float, tuple[int, int]]], beat: float) -> int:
    """给定拍位，返回所属小节索引（0-based）。"""
    if not spans:
        return 0
    for i, (lo, hi, _m) in enumerate(spans):
        if lo - 1e-5 <= beat < hi - 1e-5:
            return i
    return 0 if beat < spans[0][0] else len(spans) - 1


def _dur_value(marks: str, dotted: bool) -> float:
    if marks.startswith("-"):
        base = 1.0 + len(marks)
    elif marks.startswith("_"):
        base = 1.0 / (2 ** len(marks))
    else:
        base = 1.0
    return base * (1.5 if dotted else 1.0)


def _midi_of(degree: int, acc: str, octmarks: str, key: str, octave: int) -> int:
    do_pc = key_info(key)[0]
    note = 12 * (octave + 1) + do_pc + SEMITONES[degree]
    note += 12 * (octmarks.count("'") - octmarks.count(","))
    if acc in ("#", "♯"):
        note += 1
    elif acc in ("b", "♭"):
        note -= 1
    return max(0, min(127, note))


def _expand_tie_tokens(raw_tokens: list[str]) -> list[tuple[str, bool, bool]]:
    """把含 `~` 的记号拆成 (核心记号, 前置连音, 后置连音) 序列。"""
    out: list[tuple[str, bool, bool]] = []
    for tok in raw_tokens:
        if tok == "~":
            out.append(("~", False, False))
            continue
        if "~" not in tok:
            out.append((tok, False, False))
            continue
        parts = tok.split("~")
        for idx, p in enumerate(parts):
            if not p:
                continue
            lead_tie = idx > 0
            trail_tie = idx < len(parts) - 1
            out.append((p, lead_tie, trail_tie))
    return out


def parse(text: str) -> Score:
    sc = Score()
    voice = "RH"
    first_voice: str | None = None
    beat = 0.0
    bar_start = 0.0
    cur_meter = sc.meter
    has_notes = False
    rh_bars: list[tuple[float, float, tuple[int, int]]] = []
    saw_barline = False
    last: dict[str, Note] = {}
    pending_tie: dict[str, bool] = {}
    pending_slur_open: dict[str, int] = {}
    pending_grace: dict[str, list[int]] = {}
    pending_dyn: dict[str, str] = {}
    in_triplet: dict[str, bool] = {}
    last_row_bar_notes: list[list[Note]] = []

    _W_LINE_RE = re.compile(r"^w(\d*)$")

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        # `#4` 是升号音，不能因为行首是 # 就当注释吃掉
        if line.startswith("#") and not (len(line) > 1 and line[1].isdigit()):
            sc.comments.append(line)
            continue

        if line.startswith("@"):
            k, _, v = line[1:].partition(" ")
            k, v = k.strip().lower(), v.strip()
            wm = _W_LINE_RE.match(k)
            if wm:
                verse = int(wm.group(1)) if wm.group(1) else 1
                if verse >= 1 and last_row_bar_notes:
                    if "|" in v:
                        segs = v.split("|")
                        if segs and segs[-1].strip() == "":
                            segs = segs[:-1]
                        for grp, seg in zip(last_row_bar_notes, segs):
                            toks_w = tokenize_lyric_input(seg)
                            for note_obj, syl in zip(grp, toks_w):
                                if syl:
                                    note_obj.lyrics[verse] = syl
                    else:
                        flat_notes = [n for grp in last_row_bar_notes for n in grp]
                        toks_w = tokenize_lyric_input(v)
                        for note_obj, syl in zip(flat_notes, toks_w):
                            if syl:
                                note_obj.lyrics[verse] = syl
                continue
            if k == "title":
                if v:
                    sc.title = v
            elif k == "tempo":
                try:
                    t = int(round(float(v)))
                    sc.tempo = max(20, min(300, t))
                except ValueError:
                    sc.warnings.append(f"@tempo 数值无效：{v}（保持 {sc.tempo}）")
            elif k == "meter":
                try:
                    a_s, b_s = v.split("/", 1)
                    a, b = int(a_s.strip()), int(b_s.strip())
                    if a <= 0 or b not in (1, 2, 4, 8, 16):
                        raise ValueError
                    cur_meter = (a, b)
                    if not has_notes:
                        sc.meter = (a, b)
                except ValueError:
                    sc.warnings.append(f"@meter 格式无效：{v}（保持 {sc.meter[0]}/{sc.meter[1]}）")
            elif k == "key":
                if v:
                    found = any(name.lower() == v.lower() for name in _KEY_INFO)
                    if not found:
                        sc.warnings.append(f"不认识的调名：{v}（将按 C 调处理）")
                    sc.key = v
            elif k == "octave":
                try:
                    sc.octave = max(1, min(8, int(v)))
                except ValueError:
                    sc.warnings.append(f"@octave 数值无效：{v}（保持 {sc.octave}）")
            elif k == "voice":
                # 切声部前收尾首声部最后一个未闭合小节
                if voice == first_voice and saw_barline and beat > bar_start + 1e-5:
                    rh_bars.append((round(bar_start, 6), round(beat, 6), cur_meter))
                voice = v or "RH"
                beat = 0.0
                bar_start = 0.0
                cur_meter = sc.meter
                last.pop(voice, None)
                pending_tie[voice] = False
                pending_slur_open[voice] = 0
                pending_grace[voice] = []
                pending_dyn[voice] = ""
                in_triplet[voice] = False
            elif k in ("lyric", "lyrics"):
                if v:
                    sc.lyrics.append(v)
            elif k == "chords":
                parsed_ch = parse_chords_directive(v)
                if parsed_ch:
                    sc.chords_raw.extend(parsed_ch)
            elif k == "section":
                if v:
                    sc.sections.append((beat, v))
            elif k == "lh_shift":
                try:
                    sc.lh_shift = max(-24, min(24, int(v)))
                except ValueError:
                    sc.warnings.append(f"@lh_shift 数值无效：{v}")
            elif k == "lh_bars":
                for part in re.split(r"[,\s]+", v):
                    if part.isdigit():
                        b = int(part) - 1
                        if b >= 0:
                            sc.lh_custom_bars.add(b)
            continue

        line = line.split("//", 1)[0]
        if first_voice is None:
            first_voice = voice

        cur_row_bar_notes: list[list[Note]] = [[]] if voice == first_voice else []
        row_had_note = False

        for tok, lead_tie, trail_tie in _expand_tie_tokens(TOKEN_RE.findall(line)):
            mm_tok = METER_TOK_RE.match(tok)
            if mm_tok:
                a, b = int(mm_tok.group(1)), int(mm_tok.group(2))
                if a > 0 and b in (1, 2, 4, 8, 16):
                    cur_meter = (a, b)
                    if not has_notes:
                        sc.meter = (a, b)
                continue

            dm_tok = DYN_TOK_RE.match(tok)
            if dm_tok:
                pending_dyn[voice] = dm_tok.group(1).lower()
                continue

            em_tok = ENDING_TOK_RE.match(tok)
            if em_tok:
                if voice == first_voice:
                    sc.endings[len(rh_bars)] = em_tok.group(1) + "."
                continue

            if tok == "3(":
                in_triplet[voice] = True
                continue
            if tok == "(":
                pending_slur_open[voice] = pending_slur_open.get(voice, 0) + 1
                continue
            if tok == ")":
                if in_triplet.get(voice, False):
                    in_triplet[voice] = False
                elif last.get(voice) is not None:
                    last[voice].slur_end += 1
                continue
            if tok.startswith("{") and tok.endswith("}"):
                inner_g = tok[1:-1].strip()
                g_ps: list[int] = []
                for gp in inner_g.split():
                    gm = NOTE_RE.match(gp)
                    if gm and gm.group("deg") != "0":
                        g_ps.append(_midi_of(int(gm.group("deg")), gm.group("acc"),
                                             gm.group("oct"), sc.key, sc.octave))
                if g_ps:
                    pending_grace.setdefault(voice, []).extend(g_ps)
                continue

            bar_len = cur_meter[0] * 4.0 / cur_meter[1]

            if tok in ("|", "||", "|:", ":|", ":||:"):
                if voice == first_voice:
                    if beat > bar_start + 1e-5:
                        rh_bars.append((round(bar_start, 6), round(beat, 6), cur_meter))
                        if abs((beat - bar_start) - bar_len) > 1e-4:
                            sc.warnings.append(
                                f"[{voice}] 第 {len(rh_bars)} 小节时值 {beat - bar_start:g} 拍"
                                f"（拍号 {cur_meter[0]}/{cur_meter[1]}）")
                        bar_start = beat
                        saw_barline = True
                        cur_row_bar_notes.append([])
                    if tok != "|":
                        sc.bar_styles[len(rh_bars)] = tok
                continue

            if tok == "~":
                pending_tie[voice] = True
                continue

            if tok and set(tok) == {"-"}:
                # 独立延音线（手写简谱常见写法：`1 - -` = 一个三拍音）
                prev = last.get(voice)
                if prev is not None:
                    prev.dur = round(prev.dur + len(tok), 6)
                beat = round(beat + len(tok), 6)
                pending_tie[voice] = False
                continue

            # 剥离贴附在音符前后的圆滑线 `(` `)` 与表情记号 `^` `!` `>`
            slur_open_here = pending_slur_open.get(voice, 0)
            pending_slur_open[voice] = 0
            slur_close_here = 0
            fermata_here = False
            staccato_here = False
            accent_here = False
            close_triplet_after = False

            while tok.startswith("("):
                slur_open_here += 1
                tok = tok[1:]
            while tok:
                if tok.endswith(")"):
                    if in_triplet.get(voice, False) and not close_triplet_after:
                        close_triplet_after = True
                    else:
                        slur_close_here += 1
                    tok = tok[:-1]
                elif tok.endswith("^"):
                    fermata_here = True
                    tok = tok[:-1]
                elif tok.endswith("!"):
                    staccato_here = True
                    tok = tok[:-1]
                elif tok.endswith(">"):
                    accent_here = True
                    tok = tok[:-1]
                else:
                    break
            if not tok:
                continue

            pitches: list[int] = []
            if tok.startswith("["):
                m = CHORD_RE.match(tok)
                if not m:
                    sc.warnings.append(f"无法解析和弦：{tok}")
                    pending_tie[voice] = False
                    continue
                inner = m.group(1)
                marks = m.group(2) if m.group(2) is not None else (m.group(5) or "")
                dot = bool(m.group(3) or m.group(4))
                dur = _dur_value(marks, dot)
                for part in inner.split():
                    mm = NOTE_RE.match(part)
                    if not mm:
                        sc.warnings.append(f"和弦内无法解析：{part}")
                        continue
                    if mm.group("deg") == "0":
                        continue
                    pitches.append(_midi_of(int(mm.group("deg")), mm.group("acc"),
                                            mm.group("oct"), sc.key, sc.octave))
                pitches = sorted(set(pitches))
            else:
                m = NOTE_RE.match(tok)
                if not m:
                    sc.warnings.append(f"无法解析记号：{tok}")
                    pending_tie[voice] = False
                    continue
                marks = m.group("dur1") if m.group("dur1") is not None else (m.group("dur2") or "")
                dot = bool(m.group("dot1") or m.group("dot2"))
                dur = _dur_value(marks, dot)
                if m.group("deg") != "0":
                    pitches = [_midi_of(int(m.group("deg")), m.group("acc"),
                                        m.group("oct"), sc.key, sc.octave)]

            tup_val = 3 if in_triplet.get(voice, False) else 0
            if tup_val == 3:
                dur = round(dur * 2.0 / 3.0, 6)
            if close_triplet_after:
                in_triplet[voice] = False

            has_notes = True
            do_tie = lead_tie or pending_tie.get(voice, False)
            prev = last.get(voice)
            if do_tie and prev is not None and prev.pitches == pitches:
                prev.dur = round(prev.dur + dur, 6)
                prev.slur_end += slur_close_here
                if fermata_here:
                    prev.fermata = True
            else:
                n = Note(
                    round(beat, 6), dur, pitches, voice,
                    slur_start=slur_open_here,
                    slur_end=slur_close_here,
                    fermata=fermata_here,
                    staccato=staccato_here,
                    accent=accent_here,
                    tuplet=tup_val,
                    grace=list(pending_grace.get(voice, [])),
                    dynamic=pending_dyn.get(voice, ""),
                )
                pending_grace[voice] = []
                pending_dyn[voice] = ""
                sc.notes.append(n)
                last[voice] = n
                if voice == first_voice:
                    row_had_note = True
                    if n.pitches and cur_row_bar_notes:
                        cur_row_bar_notes[-1].append(n)
            beat = round(beat + dur, 6)
            pending_tie[voice] = trail_tie

        if voice == first_voice and row_had_note:
            if len(cur_row_bar_notes) > 1 and not cur_row_bar_notes[-1]:
                cur_row_bar_notes.pop()
            last_row_bar_notes = cur_row_bar_notes

    if voice == first_voice and saw_barline and beat > bar_start + 1e-5:
        rh_bars.append((round(bar_start, 6), round(beat, 6), cur_meter))
    if saw_barline and rh_bars:
        sc.bar_spans = rh_bars

    return sc


def midi_to_token(pitch: int, key: str = "C", octave: int = 5) -> str:
    """MIDI 音高 → 简谱音级（不带时值）。用于谱面编辑后回写文本。"""
    do_pc = key_info(key)[0]
    base = 12 * (octave + 1) + do_pc
    rel = pitch - base
    pc = rel % 12
    best = None
    for deg, semi in SEMITONES.items():
        for acc, delta in (("", 0), ("#", 1), ("b", -1)):
            if (semi + delta) % 12 == pc:
                shift = (rel - (semi + delta)) // 12
                rank = (abs(delta), deg)
                if best is None or rank < best[0]:
                    best = (rank, deg, acc, shift)
    if best is None:
        return "1"
    _, deg, acc, shift = best
    marks = "'" * max(0, shift) + "," * max(0, -shift)
    return f"{acc}{deg}{marks}"


def dur_marks(dur: float) -> str:
    """拍数 → 简谱时值记号（- / _ / 附点）。认不出的时值返回空串。"""
    for val, m in _STD_DURS:
        if abs(val - dur) < 1e-5:
            return m
    for kind, counts in (("-", range(0, 7)), ("_", range(1, 6))):
        for k in counts:
            for dot in (False, True):
                base = (1.0 + k) if kind == "-" else 1.0 / (2 ** k)
                value = base * (1.5 if dot else 1.0)
                if abs(value - dur) < 1e-5:
                    marks = (kind * k) if kind == "-" else ("_" * k)
                    return marks + ("." if dot else "")
    return ""


def _decompose_dur(dur: float) -> list[tuple[float, str]]:
    """把任意正时值拆成若干标准简谱时值，保证 roundtrip 不丢时值。"""
    rem = float(dur)
    parts: list[tuple[float, str]] = []
    # 先尝试整段匹配
    for val, m in _STD_DURS:
        if abs(rem - val) < 1e-5:
            return [(val, m)]
    guard = 0
    while rem > 1e-4 and guard < 16:
        guard += 1
        picked = None
        for val, m in _STD_DURS:
            if val <= rem + 1e-5:
                picked = (val, m)
                break
        if picked is None:
            # 小于最小三十二分音符的残余，停止避免死循环
            break
        parts.append(picked)
        rem -= picked[0]
    return parts or [(1.0, "")]


def _format_token(tok: str, dur: float) -> list[tuple[float, str]]:
    """把 (音符/休止记号, 时值) 转成可精确回读的记号段列表（非标准时值用 ~ 连接）。"""
    parts = _decompose_dur(dur)
    if tok == "0":
        return [(d, "0" + m) for d, m in parts]
    if len(parts) == 1:
        return [(parts[0][0], tok + parts[0][1])]
    # 多段用 ~ 串成连音
    out: list[tuple[float, str]] = []
    for i, (d, m) in enumerate(parts):
        suffix = "~" if i < len(parts) - 1 else ""
        out.append((d, tok + m + suffix))
    return out


def dumps(score: Score, chords_line: str | None = None) -> str:
    """把 Score 写回简谱文本（谱面编辑器的回写通道）。

    保证精确时值往返（非标准时值自动用连音 ~ 拆分），按每行 4 小节带 `|` 排版。
    """
    bar_len = score.meter[0] * 4.0 / max(score.meter[1], 1)
    lines = [
        f"@title {score.title}",
        f"@tempo {score.tempo}",
        f"@meter {score.meter[0]}/{score.meter[1]}",
        f"@key {score.key}",
        f"@octave {score.octave}",
    ]
    if score.lh_shift:
        lines.append(f"@lh_shift {int(score.lh_shift)}")
    if score.lh_custom_bars:
        bar_list = ",".join(str(b + 1) for b in sorted(score.lh_custom_bars))
        lines.append(f"@lh_bars {bar_list}")
    if chords_line is not None:
        if chords_line.strip():
            lines.append(f"@chords {chords_line.strip()}")
    elif score.chords_raw:
        joined = " | ".join("/".join(b) for b in score.chords_raw)
        lines.append(f"@chords {joined}")
    lines.extend(f"@lyric {ly}" for ly in score.lyrics)
    lines.extend(score.comments)
    lines.append("")

    voices: list[str] = []
    for n in score.notes:
        if n.voice not in voices:
            voices.append(n.voice)
    if not voices:
        voices = ["RH"]
    voices.sort(key=lambda v: (0 if v == "RH" else (1 if v == "LH" else 2), v))

    spans = bar_spans_of(score)
    bars = len(spans)
    sec_by_bar: dict[int, list[str]] = {}
    for s_beat, s_name in score.sections:
        sb = bar_index_of(spans, s_beat)
        sec_by_bar.setdefault(sb, []).append(s_name)

    for voice in voices:
        if len(voices) > 1:
            lines.append(f"@voice {voice}")
        notes = sorted((n for n in score.notes if n.voice == voice),
                       key=lambda n: (n.start, n.dur))
        buckets: list[list[str]] = [[] for _ in range(bars)]
        beat = 0.0
        for n in notes:
            guard_gap = 0
            while n.start > beat + 1e-5 and guard_gap < 256:
                guard_gap += 1
                b_idx = bar_index_of(spans, beat)
                bar_end = spans[b_idx][1]
                chunk = min(n.start - beat, max(0.0, bar_end - beat))
                if chunk <= 1e-5:
                    chunk = n.start - beat
                for d, piece in _format_token("0", chunk):
                    bi = bar_index_of(spans, beat)
                    buckets[bi].append(piece)
                    beat = round(beat + d, 6)
            if n.start < beat - 1e-5:
                continue
            if not n.pitches:
                tok = "0"
            elif len(n.pitches) == 1:
                tok = midi_to_token(n.pitches[0], score.key, score.octave)
            else:
                tok = "[" + " ".join(midi_to_token(p, score.key, score.octave)
                                     for p in n.pitches) + "]"
            # 音符前缀/后缀专业记号（力度、倚音、圆滑线、延长号、跳音、重音、三连音）
            n_pre = ""
            if n.dynamic:
                n_pre += f"[D:{n.dynamic}] "
            if n.grace:
                g_str = " ".join(midi_to_token(gp, score.key, score.octave) for gp in n.grace)
                n_pre += "{" + g_str + "}"
            if n.slur_start > 0:
                n_pre += "(" * n.slur_start

            n_suf = ""
            if n.fermata:
                n_suf += "^"
            if n.staccato:
                n_suf += "!"
            if n.accent:
                n_suf += ">"
            if n.slur_end > 0:
                n_suf += ")" * n.slur_end

            # 若属于三连音，按 1.5 倍还原书写时值再套 `3(...)`
            if n.tuplet == 3:
                written_d = round(n.dur * 1.5, 6)
                bi = bar_index_of(spans, beat)
                segs = _format_token(tok, written_d)
                piece = segs[0][1]
                buckets[bi].append(f"3({n_pre}{piece}{n_suf})")
                beat = round(beat + n.dur, 6)
                continue

            # 跨小节线时自动拆分为连音 `~`，严格保持每一条小节线与变拍边界不漂移！
            rem = float(n.dur)
            guard_n = 0
            first_seg = True
            while rem > 1e-4 and guard_n < 32:
                guard_n += 1
                bi = bar_index_of(spans, beat)
                bar_end = spans[bi][1]
                if beat < bar_end - 1e-5 and beat + rem > bar_end + 1e-5:
                    seg_d = round(bar_end - beat, 6)
                    segs = _format_token(tok, seg_d)
                    for idx_s, (d, piece) in enumerate(segs):
                        if first_seg and idx_s == 0 and n_pre:
                            piece = n_pre + piece
                        if idx_s == len(segs) - 1 and tok != "0" and not piece.endswith("~"):
                            piece = piece + "~"
                        buckets[bi].append(piece)
                        beat = round(beat + d, 6)
                    first_seg = False
                    rem = round(rem - seg_d, 6)
                else:
                    segs = _format_token(tok, rem)
                    for idx_s, (d, piece) in enumerate(segs):
                        if first_seg and idx_s == 0 and n_pre:
                            piece = n_pre + piece
                        if idx_s == len(segs) - 1 and n_suf:
                            piece = piece + n_suf
                        buckets[bi].append(piece)
                        beat = round(beat + d, 6)
                    first_seg = False
                    rem = 0.0

        # 补齐末小节尾部休止（如 `5-- 0 |`），保证每小节拍数严丝合缝
        if voice == voices[0] and spans:
            last_end = spans[-1][1]
            if last_end > beat + 1e-4:
                guard_tail = 0
                while last_end > beat + 1e-4 and guard_tail < 32:
                    guard_tail += 1
                    bi = bar_index_of(spans, beat)
                    bar_end = spans[bi][1]
                    chunk = min(last_end - beat, max(0.0, bar_end - beat))
                    if chunk <= 1e-5:
                        break
                    for d, piece in _format_token("0", chunk):
                        buckets[bi].append(piece)
                        beat = round(beat + d, 6)

        # 每行 4 小节，用小节线隔开；保留反复线 `|:` / `:|` / `||`、房子 `[1.` 与变拍 `[M:x/y]`
        rh_bar_notes: list[list[Note]] = [[] for _ in range(bars)]
        if voice == voices[0]:
            for n in notes:
                if n.pitches:
                    bi = bar_index_of(spans, n.start)
                    if 0 <= bi < bars:
                        rh_bar_notes[bi].append(n)
        all_verses = verse_numbers(score) if voice == voices[0] else []

        row_bars: list[tuple[int, str]] = []
        cur_m = score.meter

        def _flush_row(r_bars: list[tuple[int, str]]) -> None:
            if not r_bars:
                return
            parts_out: list[str] = []
            for idx_r, (b_idx, b_txt) in enumerate(r_bars):
                if voice == voices[0] and idx_r == 0 and b_idx in score.bar_styles:
                    st = score.bar_styles[b_idx]
                    if st in ("|:", ":||:"):
                        parts_out.append(st)
                parts_out.append(b_txt)
                right_st = score.bar_styles.get(b_idx + 1, "|") if voice == voices[0] else "|"
                # 若下小节以 `|:` 开头且在下一行，本行行尾只写 `|`，避免行尾和下行首重复出现 `|:`
                if idx_r == len(r_bars) - 1 and right_st == "|:":
                    right_st = "|"
                parts_out.append(right_st)
            lines.append(" ".join(parts_out))
            # 紧跟本行输出按小节、按音符对齐的多段歌词 `@w1` / `@w2`
            if voice == voices[0] and all_verses:
                for v in all_verses:
                    has_v = any(
                        bool((n.lyrics or {}).get(v))
                        for b_idx, _ in r_bars
                        for n in rh_bar_notes[b_idx]
                    )
                    if not has_v:
                        continue
                    w_segs: list[str] = []
                    for b_idx, _ in r_bars:
                        b_ns = rh_bar_notes[b_idx]
                        toks_w = [((n.lyrics or {}).get(v) or "/") for n in b_ns]
                        w_segs.append(" ".join(toks_w))
                    lines.append(f"@w{v} " + " | ".join(w_segs) + " |")

        for b in range(bars):
            if b in sec_by_bar and voice == voices[0]:
                _flush_row(row_bars)
                row_bars = []
                for s_name in sec_by_bar[b]:
                    lines.append(f"@section {s_name}")
            bm = spans[b][2]
            prefix = ""
            if voice == voices[0] and b in score.endings:
                prefix += f"[{score.endings[b]} "
            if voice == voices[0] and bm != cur_m:
                prefix += f"[M:{bm[0]}/{bm[1]}] "
                cur_m = bm
            if buckets[b]:
                row_bars.append((b, prefix + " ".join(buckets[b])))
            elif voice == voices[0] and prefix:
                row_bars.append((b, prefix.strip()))
            if len(row_bars) == 4:
                _flush_row(row_bars)
                row_bars = []
        _flush_row(row_bars)

    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------- 歌词对齐辅助工具

_TRAIL_PUNCT = set("，。！？、；：…,.!?;:”）》」』~—")
_LEAD_PUNCT = set("（《「『“‘")


def verse_numbers(score: Score) -> list[int]:
    """返回曲谱中所有出现过的歌词段号（升序，如 [1, 2]）。"""
    vs: set[int] = set()
    for n in score.notes:
        if n.voice != "LH" and n.lyrics:
            for k, val in n.lyrics.items():
                if val and str(val).strip():
                    vs.add(int(k))
    return sorted(vs)


def rh_lyric_notes(score: Score) -> list[Note]:
    """返回所有可承接歌词的非休止主旋律音符（按起音排序）。"""
    return sorted(
        (n for n in score.notes if n.voice != "LH" and n.pitches),
        key=lambda m: (m.start, m.dur),
    )


def tokenize_lyric_input(raw: str) -> list[str]:
    """解析用户或 `@w` 行的歌词槽位序列：
    - 空槽记号 `/` 或 `_` 返回 `""`；
    - 空格分隔的词（如 `春 风 又 绿 / 江，`）逐项保留；
    - 无空格的连续中文（如 `春风又绿/江南岸，`）自动按「单汉字+附着标点」切分。
    """
    s = (raw or "").strip()
    if not s:
        return []
    out: list[str] = []
    for chunk in s.split():
        if chunk in ("/", "_", "-"):
            out.append("")
            continue
        # 若整块只有单字+标点或纯英文单词，直接作为一个槽位
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in chunk)
        if not has_cjk and "/" not in chunk:
            out.append(chunk)
            continue
        i = 0
        n = len(chunk)
        while i < n:
            ch = chunk[i]
            if ch in ("/", "_"):
                out.append("")
                i += 1
                continue
            if ch in _LEAD_PUNCT:
                buf = ch
                i += 1
                if i < n and chunk[i] not in ("/", "_"):
                    buf += chunk[i]
                    i += 1
                while i < n and chunk[i] in _TRAIL_PUNCT:
                    buf += chunk[i]
                    i += 1
                out.append(buf)
                continue
            if "\u4e00" <= ch <= "\u9fff":
                buf = ch
                i += 1
                while i < n and chunk[i] in _TRAIL_PUNCT:
                    buf += chunk[i]
                    i += 1
                out.append(buf)
                continue
            if ch in _TRAIL_PUNCT and out and out[-1]:
                out[-1] += ch
                i += 1
                continue
            # 英文/数字连续段
            j = i
            while j < n and chunk[j] not in ("/", "_") and not ("\u4e00" <= chunk[j] <= "\u9fff"):
                j += 1
            tok = chunk[i:j]
            if tok:
                out.append(tok)
            i = j
    return out


def format_bar_lyrics(score: Score, bar: int, verse: int = 1) -> str:
    """把指定小节、指定段号的对齐歌词格式化为空格分隔文本（`/` 表示无字/拖腔）。"""
    spans = bar_spans_of(score)
    if not (0 <= bar < len(spans)):
        return ""
    lo, hi, _m = spans[bar]
    ns = [n for n in rh_lyric_notes(score) if lo - 1e-5 <= n.start < hi - 1e-5]
    if not ns:
        return ""
    return " ".join(((n.lyrics or {}).get(verse) or "/") for n in ns)


def apply_bar_lyrics(score: Score, bar: int, verse: int, raw: str) -> int:
    """把编辑好的小节歌词写回该小节的非休止主旋律音符，返回受影响的音符数。"""
    spans = bar_spans_of(score)
    if not (0 <= bar < len(spans)):
        return 0
    lo, hi, _m = spans[bar]
    ns = [n for n in rh_lyric_notes(score) if lo - 1e-5 <= n.start < hi - 1e-5]
    toks = tokenize_lyric_input(raw)
    for i, n in enumerate(ns):
        val = toks[i].strip() if i < len(toks) else ""
        if val:
            n.lyrics[verse] = val
        else:
            n.lyrics.pop(verse, None)
    return len(ns)


def shift_lyrics(score: Score, start_note: Note, verse: int | None = None,
                 delta: int = 1, scope: str = "bar") -> int:
    """从 start_note 起把歌词整体左移 (delta=-1) 或右移 (delta=+1) 一音，快速修正少量错位。

    - verse: 段号（None 表示全部段号同步移动）
    - scope: "bar" 仅本小节（右移溢出时自动顺延到紧邻空槽防丢字）；"song" 从此处到全曲末尾
    返回实际移动的段数。
    """
    if delta == 0:
        return 0
    notes = rh_lyric_notes(score)
    idx = -1
    for i, n in enumerate(notes):
        if n is start_note:
            idx = i
            break
    if idx < 0:
        return 0

    spans = bar_spans_of(score)
    bar_i = bar_index_of(spans, start_note.start)
    if scope == "bar":
        hi_beat = spans[bar_i][1]
        end_idx = idx + 1
        while end_idx < len(notes) and notes[end_idx].start < hi_beat - 1e-5:
            end_idx += 1
    else:
        end_idx = len(notes)

    verses = [verse] if verse is not None else (verse_numbers(score) or [1])
    moved = 0
    step = 1 if delta > 0 else -1

    for v in verses:
        if step > 0:
            # 右移：在 idx 插入空槽，原 idx.. 整体后移 1 音
            # 本小节模式下：若本小节后方存在空槽 `/`，则向右推进至最近空槽吸收（绝不破坏后面的字与下一小节！）
            e = end_idx
            if scope == "bar":
                first_empty = None
                for k in range(idx + 1, end_idx):
                    if not notes[k].lyrics.get(v):
                        first_empty = k
                        break
                if first_empty is not None:
                    e = first_empty + 1
                elif end_idx < len(notes) and notes[end_idx - 1].lyrics.get(v) and not notes[end_idx].lyrics.get(v):
                    e = end_idx + 1
            seq = notes[idx:e]
            if not seq:
                continue
            vals = [n.lyrics.get(v, "") for n in seq]
            if not any(vals):
                continue
            # 若最末尾仍非空且后面无空位，把末两项轻度保留在最末位防止丢字（只在 song 末尾发生）
            tail_overflow = vals[-1] if (e == len(notes) and len(vals) >= 2 and vals[-1]) else ""
            new_vals = [""] + vals[:-1]
            if tail_overflow:
                new_vals[-1] = (new_vals[-1] + tail_overflow) if new_vals[-1] else tail_overflow
            for n, val in zip(seq, new_vals):
                if val:
                    n.lyrics[v] = val
                else:
                    n.lyrics.pop(v, None)
            moved += 1
        else:
            # 左移：若前一个音为空槽且当前音有字，则把当前起整体左移占入前一个空槽；否则把后续左拉覆盖当前空槽
            s_idx = idx
            if idx > 0 and notes[idx].lyrics.get(v) and not notes[idx - 1].lyrics.get(v):
                s_idx = idx - 1
            seq = notes[s_idx:end_idx]
            if len(seq) < 2:
                continue
            vals = [n.lyrics.get(v, "") for n in seq]
            if not any(vals):
                continue
            new_vals = vals[1:] + [""]
            for n, val in zip(seq, new_vals):
                if val:
                    n.lyrics[v] = val
                else:
                    n.lyrics.pop(v, None)
            moved += 1

    return moved


def move_single_lyric(score: Score, note: Note, verse: int, delta: int) -> Note | None:
    """只移动单个音符上的歌词位置（左移/右移一音，与相邻槽位互换或移入空槽）。

    返回移动后的目标 Note（便于选中框跟随移动），无法移动时返回 None。
    """
    if delta == 0:
        return None
    notes = rh_lyric_notes(score)
    idx = next((i for i, n in enumerate(notes) if n is note), -1)
    if idx < 0:
        return None
    target_idx = idx + (1 if delta > 0 else -1)
    if not (0 <= target_idx < len(notes)):
        return None
    v = max(1, int(verse))
    cur_txt = (note.lyrics or {}).get(v, "")
    dst = notes[target_idx]
    dst_txt = (dst.lyrics or {}).get(v, "")
    if not cur_txt and not dst_txt:
        return None
    if cur_txt:
        dst.lyrics[v] = cur_txt
    else:
        dst.lyrics.pop(v, None)
    if dst_txt:
        note.lyrics[v] = dst_txt
    else:
        note.lyrics.pop(v, None)
    return dst


# ---------------------------------------------------------------- 反复记号展开（|:  :|  :||:  [1.  [2.）

def has_repeats(score: Score) -> bool:
    """判断曲谱是否包含反复记号或跳房子标记。"""
    if not score:
        return False
    styles = getattr(score, "bar_styles", {}) or {}
    if any(v in ("|:", ":|", ":||:") for v in styles.values()):
        return True
    return bool(getattr(score, "endings", {}) or {})


def expand_repeat_order(score: Score) -> list[int]:
    """按标准乐理规则展开反复记号与 1./2. 房子，返回 0-based 小节演奏顺序列表。"""
    spans = bar_spans_of(score)
    n = len(spans)
    if n == 0:
        return []
    styles = getattr(score, "bar_styles", {}) or {}
    endings = getattr(score, "endings", {}) or {}
    if not has_repeats(score):
        return list(range(n))

    order: list[int] = []
    repeat_start = 0
    done_repeats: set[int] = set()
    in_pass2_for: int | None = None
    b = 0
    guard = 0
    max_steps = n * 4 + 16

    while 0 <= b < n and guard < max_steps:
        guard += 1
        if styles.get(b) in ("|:", ":||:"):
            repeat_start = b

        # 第二遍遇到 1. 房子时自动跳过，直达 2. 房子（或越过原反复止线）
        if in_pass2_for is not None and endings.get(b) == "1.":
            while b < n and endings.get(b) != "2." and b <= in_pass2_for:
                b += 1
            in_pass2_for = None
            continue

        order.append(b)

        # 检查当前小节右侧小节线是否为反复止线 :| 或 :||:
        if styles.get(b + 1) in (":|", ":||:") and b not in done_repeats:
            done_repeats.add(b)
            in_pass2_for = b
            b = repeat_start
            continue

        if in_pass2_for is not None and b >= in_pass2_for:
            in_pass2_for = None
        b += 1

    return order or list(range(n))


def expand_repeats(score: Score, harmony: list | None = None) -> tuple[Score, list | None, list[int]]:
    """把含反复记号与跳房子的 Score（及可选 harmony）展开为实际演奏顺序的线性副本。

    返回 `(expanded_score, expanded_harmony, bar_map)`，其中 `bar_map[exp_bar] = orig_bar`。
    若谱面无反复记号，直接返回 `(score, harmony, list(range(bars)))`。
    """
    import copy as _copy

    spans = bar_spans_of(score)
    order = expand_repeat_order(score)
    if order == list(range(len(spans))):
        return score, harmony, order

    new_notes: list[Note] = []
    new_spans: list[tuple[float, float, tuple[int, int]]] = []
    new_custom_lh: set[int] = set()
    new_sections: list[tuple[float, str]] = []
    old_custom_lh = set(getattr(score, "lh_custom_bars", set()) or set())

    # 预先按小节分桶
    by_bar: list[list[Note]] = [[] for _ in range(len(spans))]
    for n in sorted(score.notes, key=lambda m: (m.voice, m.start, m.dur)):
        bi = bar_index_of(spans, n.start)
        if 0 <= bi < len(spans):
            by_bar[bi].append(n)

    sec_by_bar: dict[int, list[str]] = {}
    for s_beat, s_name in (score.sections or []):
        sec_by_bar.setdefault(bar_index_of(spans, s_beat), []).append(s_name)

    cur_beat = 0.0
    for exp_idx, orig_b in enumerate(order):
        lo, hi, bm = spans[orig_b]
        bl = round(max(0.25, hi - lo), 6)
        new_spans.append((round(cur_beat, 6), round(cur_beat + bl, 6), bm))
        if orig_b in old_custom_lh:
            new_custom_lh.add(exp_idx)
        for s_name in sec_by_bar.get(orig_b, []):
            new_sections.append((round(cur_beat, 6), s_name))
        for n in by_bar[orig_b]:
            nn = _copy.deepcopy(n)
            nn.start = round(cur_beat + max(0.0, n.start - lo), 6)
            # 若跨越反复跳转边界（例如下一拍不接原相邻小节），截齐至本小节末避免重叠
            next_orig = order[exp_idx + 1] if exp_idx + 1 < len(order) else -1
            if next_orig != orig_b + 1:
                nn.dur = round(min(nn.dur, max(0.125, (cur_beat + bl) - nn.start)), 6)
            new_notes.append(nn)
        cur_beat = round(cur_beat + bl, 6)

    new_notes.sort(key=lambda m: (m.voice, m.start, m.dur))
    exp_score = Score(
        title=score.title,
        tempo=score.tempo,
        meter=score.meter,
        key=score.key,
        octave=score.octave,
        notes=new_notes,
        warnings=list(score.warnings),
        comments=list(score.comments),
        lyrics=list(score.lyrics),
        chords_raw=[],
        sections=new_sections,
        lh_shift=score.lh_shift,
        lh_custom_bars=new_custom_lh,
        bar_spans=new_spans,
        bar_styles={},
        endings={},
    )
    exp_harmony = None
    if harmony is not None:
        exp_harmony = [
            _copy.deepcopy(harmony[b]) for b in order if 0 <= b < len(harmony)
        ]
    return exp_score, exp_harmony, order
