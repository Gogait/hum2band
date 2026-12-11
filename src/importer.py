"""多格式乐谱导入器：简谱 .txt / MusicXML (.musicxml/.xml/.mxl) / MIDI (.mid/.midi) / PDF / 乐谱图片

统一把外部乐谱归一成 hum2band 的 Score 与简谱文本，供谱面编辑器可视化编辑、实时试听与即兴伴奏生成：
  * .txt / .jp / .jianpu      → 直接解析简谱文本
  * .musicxml / .xml / .mxl   → 纯标准库直接解析（调号/拍号/速度/音高/时值/连音/和弦）
  * .mid / .midi              → 纯标准库直接解析 SMF，提取主旋律声部并吸附 16 分网格
  * .pdf / .png / .jpg / ...  → 调用项目自带的 .venv-omr（PyMuPDF + OpenCV + homr + RapidOCR）：
                                - 自动判别五线谱 vs 简谱图片（也可手动指定）
                                - 五线谱：homr 深度识谱 → MusicXML → Score
                                - 简谱图片：RapidOCR + 几何点线识别 → 简谱 Score
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import glob
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from typing import Callable
from xml.etree import ElementTree as ET

import dolce_bridge
import jianpu
import musicxml_merge
import portable

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp")
MUSICXML_EXTS = (".musicxml", ".xml", ".mxl")
MIDI_EXTS = (".mid", ".midi")
JIANPU_EXTS = (".txt", ".jp", ".jianpu")
DOLCE_TEXT_EXTS = dolce_bridge.DOLCE_TEXT_EXTS
PDF_EXTS = (".pdf",)

Progress = Callable[[float, str], None] | None

_STEP_SEMI = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
_FIFTHS_MAJOR = {
    -6: "bG", -5: "bD", -4: "bA", -3: "bE", -2: "bB", -1: "F",
    0: "C", 1: "G", 2: "D", 3: "A", 4: "E", 5: "B", 6: "F#", 7: "C#",
}
_FIFTHS_MINOR = {
    -5: "Bbm", -4: "Fm", -3: "Cm", -2: "Gm", -1: "Dm",
    0: "Am", 1: "Em", 2: "Bm", 3: "F#m", 4: "C#m", 5: "G#m",
}


@dataclass
class ImportResult:
    score: jianpu.Score
    text: str
    kind: str
    summary: str
    warnings: list[str] = field(default_factory=list)
    source_image: str = ""
    source_pages: list[str] = field(default_factory=list)
    bar_bboxes: list[dict] = field(default_factory=list)


def file_kind(path: str) -> str:
    low = (path or "").lower()
    if low.endswith(JIANPU_EXTS):
        return "jianpu"
    if low.endswith(DOLCE_TEXT_EXTS):
        return "dolce_text"
    if low.endswith(MUSICXML_EXTS):
        return "musicxml"
    if low.endswith(MIDI_EXTS):
        return "midi"
    if low.endswith(PDF_EXTS):
        return "pdf"
    if low.endswith(IMAGE_EXTS):
        return "image"
    return "unknown"


def omr_available() -> bool:
    portable.ensure()
    return os.path.exists(portable.omr_python(ROOT)) or dolce_bridge.available()


def _run_omr(cmd: list[str], cwd: str | None = None, timeout: int = 900) -> subprocess.CompletedProcess:
    kwargs: dict = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if cwd:
        kwargs["cwd"] = cwd
    if _NO_WINDOW:
        kwargs["creationflags"] = _NO_WINDOW
    return subprocess.run(cmd, **kwargs)


def _ascii_stem(name: str, fallback: str = "score") -> str:
    stem = os.path.splitext(os.path.basename(name))[0]
    safe = "".join(c for c in stem if c.isascii() and (c.isalnum() or c in "-_"))
    return safe or fallback


def _snap_beat(x: float) -> float:
    """把紧贴十六分网格的值吸附上去，避免识谱产生 0.98 / 1.02 拍。"""
    g = round(x * 4.0) / 4.0
    return g if abs(x - g) < 0.06 else round(x, 4)


def _best_octave(pitches: list[int], key: str) -> int:
    """按旋律中位音高选最舒适的简谱八度（让大部分音落在无高低音点的 1..7）。"""
    if not pitches:
        return 5
    do_pc = jianpu.key_info(key)[0]
    med = sorted(pitches)[len(pitches) // 2]
    # 目标：中位音高落在 1..5 之间（do_pc + 4 附近）
    oct_est = int(round((med - do_pc - 4) / 12.0)) - 1
    return max(3, min(6, oct_est))


def _events_to_melody_notes(raw: list[tuple[float, float, int]]) -> list[jianpu.Note]:
    """把 (start, dur, pitch) 序列按起音聚类成单声部主旋律（同时发声保留和弦或高音）。"""
    if not raw:
        return []
    raw.sort(key=lambda x: (x[0], -x[2]))
    # 按接近起音（<= 0.06 拍）合并成同时音事件
    grouped: list[tuple[float, float, list[int]]] = []
    for s, d, p in raw:
        if d <= 0.02:
            continue
        if grouped and abs(s - grouped[-1][0]) <= 0.06:
            grouped[-1][2].append(p)
            grouped[-1] = (grouped[-1][0], max(grouped[-1][1], d), grouped[-1][2])
        else:
            grouped.append((s, d, [p]))

    # 裁剪重叠时值并吸收 MIDI 正常抬键微间隙（<= 0.18 拍），避免生成大量无意义的极短休止符
    notes: list[jianpu.Note] = []
    for i, (s, d, ps) in enumerate(grouped):
        s_q = _snap_beat(s)
        if i + 1 < len(grouped):
            nxt_s = _snap_beat(grouped[i + 1][0])
            gap = nxt_s - (s_q + d)
            if gap < 0:
                d = max(0.125, nxt_s - s_q)
            elif gap <= 0.18:
                d = nxt_s - s_q
        d_q = round(d * 4.0) / 4.0
        if abs(d - d_q) <= 0.10 and d_q >= 0.125:
            d = d_q
        else:
            d = _snap_beat(max(0.125, d))
        uniq = sorted(set(ps))
        if len(uniq) > 3:
            uniq = [uniq[-1]]
        notes.append(jianpu.Note(round(s_q, 6), d, uniq, "RH"))
    return notes


# ---------------------------------------------------------------- MusicXML / MXL 导入

def _load_xml_root(path: str) -> ET.Element:
    if path.lower().endswith(".mxl"):
        with zipfile.ZipFile(path) as z:
            # 优先读取 META-INF/container.xml 指向的根乐谱，否则取第一个非 META-INF 的 .xml
            all_names = z.namelist()
            if "META-INF/container.xml" in all_names:
                try:
                    croot = ET.fromstring(z.read("META-INF/container.xml"))
                    for rf in croot.iter():
                        if rf.tag.endswith("rootfile") and rf.get("full-path"):
                            fp = rf.get("full-path", "").strip()
                            if fp in all_names:
                                return ET.fromstring(z.read(fp))
                except Exception:
                    pass
            names = [n for n in all_names
                     if n.lower().endswith((".xml", ".musicxml"))
                     and not n.upper().startswith("META-INF/")]
            if not names:
                raise ValueError("MXL 压缩包中找不到 MusicXML 文件")
            return ET.fromstring(z.read(names[0]))
    return ET.parse(path).getroot()


def _xml_text(el, tag: str, default=None):
    found = el.find(tag)
    return found.text.strip() if found is not None and found.text else default


def _tie_flags(el) -> tuple[bool, bool]:
    start = stop = False
    for t in list(el.findall("tie")) + list(el.findall("notations/tied")):
        tp = t.get("type")
        if tp == "start":
            start = True
        elif tp == "stop":
            stop = True
    return start, stop


def _clean_spurious_intro_parens(score: jianpu.Score) -> int:
    """清理简谱前奏/间奏圆括号 `( ... )` 被 OMR 误识别为四分音符 `1` 导致的小节超拍。

    仅在某小节实际时值比标称拍号恰好长 1.0 拍、且首/末音为无歌词无连音的纯四分音符 `1` 时剔除，
    同时把后续所有音符和小节边界左移 1.0 拍，保证每小节节拍严丝合缝。
    """
    spans = list(jianpu.bar_spans_of(score))
    if not spans:
        return 0
    removed = 0
    # 从后往前检查，确保坐标平移只影响当前位置之后的元素
    rh_notes = [n for n in score.notes if n.voice != "LH"]
    for b in range(len(spans) - 1, -1, -1):
        lo, hi, bm = spans[b]
        exp_bl = bm[0] * 4.0 / max(bm[1], 1)
        actual_bl = hi - lo
        if abs(actual_bl - (exp_bl + 1.0)) > 0.05:
            continue
        b_notes = sorted(
            (n for n in rh_notes if lo - 1e-5 <= n.start < hi - 1e-5),
            key=lambda m: (m.start, m.dur),
        )
        if not b_notes:
            continue

        def _is_plain_q1(note: jianpu.Note) -> bool:
            if abs(note.dur - 1.0) > 0.05 or len(note.pitches) != 1:
                return False
            if note.lyrics or note.slur_start or note.slur_end or note.fermata:
                return False
            return jianpu.midi_to_token(note.pitches[0], score.key, score.octave) == "1"

        # 情况 0：前奏末小节全音符 `1---` 与误识别的闭括号 `)` 被连音合并成 `1---~ 1`（单音时长 = expected + 1）
        if (len(b_notes) == 1 and b <= 10 and not b_notes[0].lyrics
                and len(b_notes[0].pitches) == 1
                and jianpu.midi_to_token(b_notes[0].pitches[0], score.key, score.octave) == "1"
                and abs(b_notes[0].dur - (exp_bl + 1.0)) < 0.05):
            shift = 1.0
            b_notes[0].dur = round(exp_bl, 6)
            for n in score.notes:
                if n is not b_notes[0] and n.start > b_notes[0].start + 1e-5:
                    n.start = round(max(0.0, n.start - shift), 6)
            new_spans: list[tuple[float, float, tuple[int, int]]] = []
            for idx_s, (slo, shi, sm) in enumerate(spans):
                if idx_s < b:
                    new_spans.append((slo, shi, sm))
                elif idx_s == b:
                    new_spans.append((slo, round(shi - shift, 6), sm))
                else:
                    new_spans.append((round(slo - shift, 6), round(shi - shift, 6), sm))
            spans = new_spans
            removed += 1
            continue

        if len(b_notes) < 2:
            continue

        victim: jianpu.Note | None = None
        # 情况 1：第 1 小节开头 `(` 被误认成 `1`
        if b == 0 and _is_plain_q1(b_notes[0]) and abs(b_notes[0].start - lo) < 0.05:
            victim = b_notes[0]
        # 情况 2：前奏/纯乐器小节末尾 `)` 被误认成 `1`（本小节无歌词）
        elif b <= 10 and not any(n.lyrics for n in b_notes) and _is_plain_q1(b_notes[-1]):
            if abs((b_notes[-1].start + b_notes[-1].dur) - hi) < 0.05:
                victim = b_notes[-1]

        if victim is None:
            continue

        cut_at = victim.start
        shift = victim.dur
        score.notes = [n for n in score.notes if n is not victim]
        rh_notes = [n for n in rh_notes if n is not victim]
        for n in score.notes:
            if n.start > cut_at + 1e-5:
                n.start = round(max(0.0, n.start - shift), 6)
        new_spans: list[tuple[float, float, tuple[int, int]]] = []
        for idx_s, (slo, shi, sm) in enumerate(spans):
            if idx_s < b:
                new_spans.append((slo, shi, sm))
            elif idx_s == b:
                new_spans.append((slo, round(shi - shift, 6), sm))
            else:
                new_spans.append((round(slo - shift, 6), round(shi - shift, 6), sm))
        spans = new_spans
        removed += 1

    if removed:
        score.bar_spans = spans
    return removed


def _xml_meta_notes_to_melody(raw: list[dict]) -> list[jianpu.Note]:
    """把含歌词/圆滑线/表情记号的 MusicXML 音符记录转为单声部主旋律 Note 列表（不丢失任何歌词与符号）。"""
    if not raw:
        return []
    raw.sort(key=lambda x: (x["start"], -x["pitch"]))
    grouped: list[dict] = []
    for r in raw:
        if r["dur"] <= 0.02:
            continue
        if grouped and abs(r["start"] - grouped[-1]["start"]) <= 0.04:
            g = grouped[-1]
            if r["pitch"] not in g["pitches"]:
                g["pitches"].append(r["pitch"])
            g["dur"] = max(g["dur"], r["dur"])
            g["slur_start"] = max(g["slur_start"], r["slur_start"])
            g["slur_end"] = max(g["slur_end"], r["slur_end"])
            g["fermata"] = g["fermata"] or r["fermata"]
            g["staccato"] = g["staccato"] or r["staccato"]
            g["accent"] = g["accent"] or r["accent"]
            for vk, vv in r["lyrics"].items():
                if vv and vk not in g["lyrics"]:
                    g["lyrics"][vk] = vv
        else:
            grouped.append({
                "start": r["start"],
                "dur": r["dur"],
                "pitches": [r["pitch"]],
                "slur_start": r["slur_start"],
                "slur_end": r["slur_end"],
                "fermata": r["fermata"],
                "staccato": r["staccato"],
                "accent": r["accent"],
                "lyrics": dict(r["lyrics"]),
            })

    notes: list[jianpu.Note] = []
    for i, g in enumerate(grouped):
        s_q = _snap_beat(g["start"])
        d = g["dur"]
        if i + 1 < len(grouped):
            nxt_s = _snap_beat(grouped[i + 1]["start"])
            gap = nxt_s - (s_q + d)
            if gap < 0:
                d = max(0.125, nxt_s - s_q)
            elif gap <= 0.08:
                d = nxt_s - s_q
        d_q = round(d * 8.0) / 8.0
        if abs(d - d_q) <= 0.04 and d_q >= 0.125:
            d = d_q
        else:
            d = _snap_beat(max(0.125, d))
        uniq = sorted(set(g["pitches"]))
        if len(uniq) > 3:
            uniq = [uniq[-1]]
        notes.append(jianpu.Note(
            round(s_q, 6), round(d, 6), uniq, "RH",
            slur_start=g["slur_start"],
            slur_end=g["slur_end"],
            fermata=g["fermata"],
            staccato=g["staccato"],
            accent=g["accent"],
            lyrics=g["lyrics"],
        ))
    return notes


def import_musicxml(path: str, title_override: str = "",
                    key_override: str = "", tempo_override: int | None = None,
                    meter_override: tuple[int, int] | None = None,
                    is_jianpu_omr: bool = False) -> ImportResult:
    """解析 MusicXML / MXL 为 hum2band Score（完整保留调号、拍号、速度、曲名、多段对齐歌词、连音线、反复记号与房子号）。"""
    root = _load_xml_root(path)

    xml_title = (_xml_text(root, ".//work/work-title")
                 or _xml_text(root, ".//movement-title")
                 or "")
    # Dolce 偶发把 "1=A 4/4" 误识成标题 "J=A4"，遇到此类脏标题时优先用外部或文件名标题
    if xml_title and not any("\u4e00" <= c <= "\u9fff" for c in xml_title) and "=" in xml_title:
        xml_title = ""
    title = (title_override
             or xml_title
             or os.path.splitext(os.path.basename(path))[0]
             or "MusicXML乐谱")

    # 速度（取第一个有效速度记号）
    tempo = 100
    found_tempo = False
    for el in root.iter():
        if el.tag == "sound" and el.get("tempo"):
            try:
                tempo = max(30, min(260, int(round(float(el.get("tempo"))))))
                found_tempo = True
                break
            except ValueError:
                pass
        elif el.tag == "per-minute" and el.text:
            try:
                tempo = max(30, min(260, int(round(float(el.text)))))
                found_tempo = True
                break
            except ValueError:
                pass
    if tempo_override and (not found_tempo or is_jianpu_omr):
        tempo = max(30, min(260, int(tempo_override)))

    # 拍号
    meter = (4, 4)
    b_el = root.find(".//time/beats")
    bt_el = root.find(".//time/beat-type")
    if b_el is not None and bt_el is not None and b_el.text and bt_el.text:
        try:
            a, b = int(b_el.text), int(bt_el.text)
            if a > 0 and b in (1, 2, 4, 8, 16):
                meter = (a, b)
        except ValueError:
            pass
    if meter_override and is_jianpu_omr:
        meter = (int(meter_override[0]), int(meter_override[1]))
    bar_len = meter[0] * 4.0 / meter[1]

    # 调号（<fifths> + <mode>）
    xml_key = "C"
    k_el = root.find(".//key")
    if k_el is not None:
        fifths_txt = _xml_text(k_el, "fifths")
        mode_txt = (_xml_text(k_el, "mode", "major") or "major").lower()
        if fifths_txt is not None:
            try:
                f_val = int(fifths_txt)
                if mode_txt == "minor":
                    xml_key = _FIFTHS_MINOR.get(f_val, "Am")
                else:
                    xml_key = _FIFTHS_MAJOR.get(f_val, "C")
            except ValueError:
                pass
    key = key_override or xml_key

    # 读取每个 <part> 中各 staff/voice 的音符，优先选主旋律（第一个 part 的 staff=1）
    parts = root.findall(".//part")
    if not parts:
        raise ValueError("MusicXML 中没有找到任何乐谱声部（<part>）")

    # 收集每个 (part_idx, staff) 的原始音符（含歌词、圆滑线、表情记号）以及首个 part 的小节结构
    streams: dict[tuple[int, str], list[dict]] = {}
    part_bar_spans: dict[int, list[tuple[float, float, tuple[int, int]]]] = {}
    part_bar_styles: dict[int, dict[int, str]] = {}
    part_endings: dict[int, dict[int, str]] = {}

    for pi, part in enumerate(parts):
        divisions = 1.0
        cur_meter = meter
        cur_bar_len = bar_len
        measure_start = 0.0
        open_ties: dict[tuple[str, int], dict] = {}
        spans_p: list[tuple[float, float, tuple[int, int]]] = []
        styles_p: dict[int, str] = {}
        endings_p: dict[int, str] = {}

        for m_idx, m in enumerate(part.findall("measure")):
            pos = 0.0
            last_note_pos = 0.0
            max_pos = 0.0
            for el in m:
                if el.tag == "attributes":
                    d_el = el.find("divisions")
                    if d_el is not None and d_el.text:
                        try:
                            divisions = max(1.0, float(d_el.text))
                        except ValueError:
                            pass
                    t_el = el.find("time")
                    if t_el is not None:
                        mb = _xml_text(t_el, "beats")
                        mbt = _xml_text(t_el, "beat-type")
                        if mb and mbt:
                            try:
                                ma, mbi = int(mb), int(mbt)
                                if ma > 0 and mbi in (1, 2, 4, 8, 16):
                                    cur_meter = (ma, mbi)
                                    cur_bar_len = ma * 4.0 / mbi
                            except (ValueError, ZeroDivisionError):
                                pass
                elif el.tag == "barline":
                    loc = (el.get("location") or "").lower()
                    rep = el.find("repeat")
                    if rep is not None:
                        direction = (rep.get("direction") or "").lower()
                        if direction == "forward":
                            prev_st = styles_p.get(m_idx, "")
                            styles_p[m_idx] = ":||:" if prev_st == ":|" else "|:"
                        elif direction == "backward":
                            prev_st = styles_p.get(m_idx + 1, "")
                            styles_p[m_idx + 1] = ":||:" if prev_st == "|:" else ":|"
                    else:
                        bs = _xml_text(el, "bar-style", "")
                        if bs == "light-light" and loc == "right":
                            styles_p.setdefault(m_idx + 1, "||")
                    end_el = el.find("ending")
                    if end_el is not None and (end_el.get("type") or "").lower() == "start":
                        num_s = (end_el.get("number") or "").strip().split(",")[0].strip()
                        if num_s in ("1", "2"):
                            endings_p[m_idx] = num_s + "."
                elif el.tag == "backup":
                    pos = max(0.0, pos - float(_xml_text(el, "duration", 0) or 0))
                elif el.tag == "forward":
                    pos += float(_xml_text(el, "duration", 0) or 0)
                    max_pos = max(max_pos, pos)
                elif el.tag == "note":
                    if el.find("grace") is not None:
                        continue
                    dur_raw = float(_xml_text(el, "duration", 0) or 0)
                    is_chord = el.find("chord") is not None
                    st = _xml_text(el, "staff", "1") or "1"
                    if is_chord:
                        start_local = last_note_pos / divisions
                    else:
                        last_note_pos = pos
                        start_local = pos / divisions
                        pos += dur_raw
                        max_pos = max(max_pos, pos)
                    if dur_raw <= 0 or el.find("rest") is not None:
                        continue
                    p_el = el.find("pitch")
                    if p_el is None:
                        continue
                    step = _xml_text(p_el, "step", "C")
                    alter = int(round(float(_xml_text(p_el, "alter", 0) or 0)))
                    oct_v = int(_xml_text(p_el, "octave", 4))
                    pitch = 12 * (oct_v + 1) + _STEP_SEMI.get(step, 0) + alter

                    abs_s = _snap_beat(measure_start + max(0.0, start_local))
                    abs_d = _snap_beat(dur_raw / divisions)
                    tie_s, tie_e = _tie_flags(el)

                    # 解析连音弧线、延长号、跳音、重音与多段对齐歌词
                    slur_s = 0
                    slur_e = 0
                    for sl in el.findall(".//notations/slur"):
                        tp = (sl.get("type") or "").lower()
                        if tp == "start":
                            slur_s += 1
                        elif tp == "stop":
                            slur_e += 1
                    fermata_here = el.find(".//notations/fermata") is not None
                    staccato_here = el.find(".//notations/articulations/staccato") is not None
                    accent_here = el.find(".//notations/articulations/accent") is not None

                    note_lyrics: dict[int, str] = {}
                    for lyr_el in el.findall("lyric"):
                        num_attr = lyr_el.get("number") or "1"
                        m_num = re.search(r"\d+", str(num_attr))
                        v_num = int(m_num.group(0)) if m_num else 1
                        txt_l = _xml_text(lyr_el, "text", "")
                        if txt_l:
                            note_lyrics[v_num] = txt_l

                    tkey = (st, pitch)
                    if tie_e and tkey in open_ties:
                        rec = open_ties[tkey]
                        rec["dur"] = _snap_beat(max(rec["dur"], abs_s + abs_d - rec["start"]))
                        rec["slur_end"] += slur_e
                        if fermata_here:
                            rec["fermata"] = True
                        if not tie_s:
                            open_ties.pop(tkey, None)
                        continue

                    rec = {
                        "start": abs_s,
                        "dur": abs_d,
                        "pitch": pitch,
                        "slur_start": slur_s,
                        "slur_end": slur_e,
                        "fermata": fermata_here,
                        "staccato": staccato_here,
                        "accent": accent_here,
                        "lyrics": note_lyrics,
                    }
                    streams.setdefault((pi, st), []).append(rec)
                    if tie_s:
                        open_ties[tkey] = rec

            adv = max_pos / divisions if max_pos > 0 else cur_bar_len
            adv = _snap_beat(adv)
            if not is_jianpu_omr and measure_start > 0 and abs(adv - cur_bar_len) < cur_bar_len * 0.15:
                adv = cur_bar_len
            adv = max(0.5, adv)
            spans_p.append((round(measure_start, 6), round(measure_start + adv, 6), cur_meter))
            measure_start = round(measure_start + adv, 6)

        part_bar_spans[pi] = spans_p
        part_bar_styles[pi] = styles_p
        part_endings[pi] = endings_p

    if not streams:
        raise ValueError("MusicXML 中没有解析出有效音符")

    # 选主旋律轨：优先 part 0 的 staff 1，若为空或音区偏低则挑平均音高最高且音符充足的声部
    def _stream_rank(kv):
        (pi, st), recs = kv
        avg_p = sum(r["pitch"] for r in recs) / len(recs)
        pref = 20.0 if (pi == 0 and st == "1") else (10.0 if st == "1" else 0.0)
        return (len(recs) >= 4, pref + avg_p * 0.35 + min(len(recs), 40) * 0.1)

    best_key, best_recs = max(streams.items(), key=_stream_rank)
    notes = _xml_meta_notes_to_melody(best_recs)
    if not notes:
        raise ValueError("MusicXML 主旋律声部没有可用音符")

    # 若源自简谱 OMR 且外部页眉识别出了真实调号（例如 1=A 而 Dolce 按 1=C 输出），
    # 按首调音级零偏差重映射到目标调号与舒适八度，100% 保持原简谱全部音级与高低音点！
    if is_jianpu_omr:
        xml_do = jianpu.key_info(xml_key)[0]
        real_do = jianpu.key_info(key)[0]
        # Dolce 简谱 MusicXML 中 bB/B 调的 1 在第 3 八度（Bb3=58/B3=59），其余调在第 4 八度（C4=60..A4=69）
        xml_oct = dolce_bridge._dolce_octave_for_key(xml_key)
        target_oct = 5 if real_do <= 4 else 4
        semi_shift = (12 * (target_oct + 1) + real_do) - (12 * (xml_oct + 1) + xml_do)
        if semi_shift != 0:
            for n in notes:
                n.pitches = [max(0, min(127, p + semi_shift)) for p in n.pitches]
        octave = target_oct
    else:
        all_pitches = [p for n in notes for p in n.pitches]
        octave = _best_octave(all_pitches, key)

    best_pi = best_key[0]
    sc = jianpu.Score(
        title=title, tempo=tempo, meter=meter, key=key, octave=octave,
        notes=notes,
        bar_spans=part_bar_spans.get(best_pi, []),
        bar_styles=part_bar_styles.get(best_pi, {}),
        endings=part_endings.get(best_pi, {}),
        comments=[f"# 导入自 {'简谱高精度 OMR' if is_jianpu_omr else 'MusicXML'}：{os.path.basename(path)}"],
    )
    if is_jianpu_omr:
        _clean_spurious_intro_parens(sc)

    text = jianpu.dumps(sc)
    sc_clean = jianpu.parse(text)
    n_lyrics = sum(len(n.lyrics) for n in sc_clean.notes if n.voice != "LH" and n.lyrics)
    lyr_tag = f"｜{n_lyrics} 处对齐歌词" if n_lyrics else ""
    summary = (f"{'简谱高精度识谱' if is_jianpu_omr else 'MusicXML 导入'}成功：{title}｜{key} 调 {meter[0]}/{meter[1]}｜"
               f"{tempo} BPM｜{len(sc_clean.notes)} 音符{lyr_tag}")
    if len(streams) > 1 and not is_jianpu_omr:
        summary += f"（共 {len(streams)} 声部，已自动提取主旋律 P{best_key[0] + 1}/S{best_key[1]}）"
    return ImportResult(score=sc_clean, text=text, kind="musicxml", summary=summary)


# ---------------------------------------------------------------- MIDI 导入

def import_midi(path: str) -> ImportResult:
    """纯标准库解析标准 MIDI（SMF 0/1），提取主旋律轨转为 Score。"""
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < 14 or data[:4] != b"MThd":
        raise ValueError("不是标准 MIDI 文件")
    hdr_len, _fmt, ntrks, ppq = struct.unpack(">IHHH", data[4:14])
    if ppq <= 0 or (ppq & 0x8000):
        raise ValueError("不支持的 MIDI 时间格式（SMPTE 或无效 PPQ）")
    pos = max(14, 8 + hdr_len)
    tempo = 100
    meter = (4, 4)
    midi_key: str | None = None
    by_ch: dict[int, list[tuple[float, float, int]]] = {}

    def read_varint(p: int) -> tuple[int, int]:
        val = 0
        while p < len(data):
            b = data[p]
            p += 1
            val = (val << 7) | (b & 0x7F)
            if not (b & 0x80):
                break
        return val, p

    for _ in range(ntrks):
        if pos + 8 > len(data) or data[pos:pos + 4] != b"MTrk":
            break
        length = struct.unpack(">I", data[pos + 4:pos + 8])[0]
        p, end = pos + 8, min(len(data), pos + 8 + length)
        tick = 0
        status = 0
        open_notes: dict[tuple[int, int], list[int]] = {}
        while p < end:
            delta, p = read_varint(p)
            tick += delta
            if p >= end:
                break
            if data[p] == 0xFF:
                if p + 1 >= end:
                    break
                meta = data[p + 1]
                ln, q = read_varint(p + 2)
                payload = data[q:q + ln]
                if meta == 0x51 and ln == 3 and len(payload) == 3:
                    us = (payload[0] << 16) | (payload[1] << 8) | payload[2]
                    if us > 0:
                        tempo = max(30, min(260, int(round(60_000_000 / us))))
                elif meta == 0x58 and ln >= 2 and len(payload) >= 2:
                    num, den = payload[0], 2 ** payload[1]
                    if num > 0 and den in (1, 2, 4, 8, 16):
                        meter = (num, den)
                elif meta == 0x59 and ln >= 2 and len(payload) >= 2 and midi_key is None:
                    sf = payload[0] - 256 if payload[0] >= 128 else payload[0]
                    mi = payload[1]
                    midi_key = (_FIFTHS_MINOR if mi == 1 else _FIFTHS_MAJOR).get(sf)
                p = q + ln
                continue
            if data[p] in (0xF0, 0xF7):
                ln, q = read_varint(p + 1)
                p = q + ln
                continue
            if data[p] & 0x80:
                status = data[p]
                p += 1
            kind = status & 0xF0
            ch = status & 0x0F
            if kind in (0x80, 0x90):
                if p + 1 >= end:
                    break
                pitch, vel = data[p], data[p + 1]
                p += 2
                if ch == 9:  # 跳过 GM 鼓通道
                    continue
                if kind == 0x90 and vel > 0:
                    open_notes.setdefault((ch, pitch), []).append(tick)
                elif open_notes.get((ch, pitch)):
                    on = open_notes[(ch, pitch)].pop(0)
                    by_ch.setdefault(ch, []).append(
                        (_snap_beat(on / ppq), _snap_beat(max(0.125, (tick - on) / ppq)), pitch)
                    )
            elif kind in (0xA0, 0xB0, 0xE0):
                p += 2
            else:
                p += 1
        pos = end

    if not by_ch:
        raise ValueError("MIDI 文件中没有非鼓音符")

    # 选平均音高偏高且音符较多的通道作主旋律
    best_ch = max(by_ch, key=lambda c: (len(by_ch[c]) >= 4,
                                        sum(x[2] for x in by_ch[c]) / len(by_ch[c])))
    notes = _events_to_melody_notes(by_ch[best_ch])
    all_p = [p for n in notes for p in n.pitches]

    # 优先用 MIDI 调号元事件（0x59），否则按音高覆盖率估大调
    if midi_key:
        best_key = midi_key
    else:
        best_key = "C"
        best_score = -1
        for kname in ("C", "G", "F", "D", "bB", "A", "bE", "E", "bA"):
            do_pc = jianpu.key_info(kname)[0]
            sc_set = {(do_pc + s) % 12 for s in (0, 2, 4, 5, 7, 9, 11)}
            hit = sum(1 for p in all_p if (p % 12) in sc_set)
            if hit > best_score:
                best_score = hit
                best_key = kname

    title = os.path.splitext(os.path.basename(path))[0] or "MIDI乐谱"
    sc = jianpu.Score(
        title=title, tempo=tempo, meter=meter, key=best_key,
        octave=_best_octave(all_p, best_key), notes=notes,
        comments=[f"# 导入自 MIDI：{os.path.basename(path)}（已提取主旋律通道 {best_ch + 1}）"],
    )
    text = jianpu.dumps(sc)
    sc_clean = jianpu.parse(text)
    summary = (f"MIDI 导入成功：{title}｜{best_key} 调 {meter[0]}/{meter[1]}｜"
               f"{tempo} BPM｜{len(sc_clean.notes)} 音符")
    return ImportResult(score=sc_clean, text=text, kind="midi", summary=summary)


# ---------------------------------------------------------------- PDF / 图片（五线谱 + 简谱 OCR）

def _score_jianpu_candidate(sc: jianpu.Score) -> tuple[float, dict]:
    """客观评估简谱识谱结果的节拍完整度与结构质量，用于双引擎自动择优。

    - 节拍准确的小节占比越高越好（Dolce 遇变拍/拍照谱容易产生大量 1~2 拍残缺小节；
      CV 引擎遇极密十六分连音容易产生超拍小节）
    - 两者同时跑完后按真实节拍准确度自动挑更准的那一版，绝不顾此失彼！
    """
    spans = jianpu.bar_spans_of(sc)
    n_bars = len(spans)
    rh_notes = [n for n in sc.notes if n.voice != "LH" and n.pitches]
    if n_bars == 0 or len(rh_notes) < 2:
        return -999.0, {"bars": n_bars, "exact": 0, "broken": n_bars}

    exact = 0
    broken = 0
    total_dev = 0.0
    for b_i, (lo, hi, bm) in enumerate(spans):
        exp_bl = bm[0] * 4.0 / max(bm[1], 1)
        actual_bl = hi - lo
        dev = abs(actual_bl - exp_bl)
        # 首尾小节允许弱起/不完整尾小节，略放宽
        if dev <= 0.06 or (b_i in (0, n_bars - 1) and dev <= exp_bl * 0.5 and actual_bl >= 1.0):
            exact += 1
        elif dev > 0.28:
            broken += 1
        total_dev += min(4.0, dev)

    exact_ratio = exact / max(1, n_bars)
    broken_ratio = broken / max(1, n_bars)
    mean_dev = total_dev / max(1, n_bars)
    n_lyrics = sum(len(n.lyrics) for n in rh_notes if n.lyrics)
    rep_bonus = 4.0 if jianpu.has_repeats(sc) else 0.0
    lyr_bonus = min(5.0, n_lyrics * 0.04)
    # 轻微鼓励识别出非空多小节完整曲谱
    len_bonus = min(3.0, n_bars * 0.1)
    quality = exact_ratio * 100.0 - broken_ratio * 65.0 - mean_dev * 24.0 + rep_bonus + lyr_bonus + len_bonus
    return round(quality, 2), {
        "bars": n_bars, "exact": exact, "broken": broken,
        "exact_ratio": round(exact_ratio, 3), "lyrics": n_lyrics,
    }


def _heal_bars_from_secondary(primary: jianpu.Score, secondary: jianpu.Score) -> tuple[jianpu.Score, str, int]:
    """双引擎逐小节交叉自愈：用副引擎的满拍小节精准修补主引擎中节拍出错的小节（并同步变拍号与保留歌词）。

    严格守卫：
    - 仅修补主引擎中真实节拍超拍/欠拍的中间小节（跳过首尾弱起/不完整小节与跨小节连音小节）；
    - 副引擎对应小节必须严格满拍（误差 <= 0.05 拍）且音级 LCS 相似度 >= 0.48（若小节总数不同，额外要求左右邻小节均高相似对齐）；
    - 自动对齐两引擎的调号与八度基准，绝不引入八度偏移，且优先保留主引擎已有歌词。
    """
    import copy as _copy

    p_spans = list(jianpu.bar_spans_of(primary))
    s_spans = list(jianpu.bar_spans_of(secondary))
    if not p_spans or not s_spans:
        return primary, "", 0

    def _bar_notes(sc_obj: jianpu.Score, lo: float, hi: float) -> list[jianpu.Note]:
        return sorted(
            (n for n in sc_obj.notes if n.voice != "LH" and lo - 1e-4 <= n.start < hi - 1e-4),
            key=lambda m: (m.start, m.dur),
        )

    def _deg_seq(sc_obj: jianpu.Score, bns: list[jianpu.Note]) -> list[str]:
        out_d: list[str] = []
        for n in bns:
            if not n.pitches:
                out_d.append("0")
            else:
                tk = jianpu.midi_to_token(n.pitches[0], sc_obj.key, sc_obj.octave)
                d = "".join(c for c in tk if c in "01234567")
                out_d.append(d or "0")
        return out_d

    def _lcs_sim(a: list[str], b: list[str]) -> float:
        if not a and not b:
            return 1.0
        if not a or not b:
            return 0.0
        la, lb = len(a), len(b)
        dp = [0] * (lb + 1)
        for i in range(la):
            prev = 0
            for j in range(lb):
                cur = dp[j + 1]
                if a[i] == b[j]:
                    dp[j + 1] = prev + 1
                elif dp[j] > dp[j + 1]:
                    dp[j + 1] = dp[j]
                prev = cur
        return dp[lb] / max(1, max(la, lb))

    p_degs_all = [_deg_seq(primary, _bar_notes(primary, lo, hi)) for lo, hi, _ in p_spans]
    s_degs_all = [_deg_seq(secondary, _bar_notes(secondary, lo, hi)) for lo, hi, _ in s_spans]

    p_do = jianpu.key_info(primary.key)[0]
    s_do = jianpu.key_info(secondary.key)[0]
    semi_shift = (12 * (primary.octave + 1) + p_do) - (12 * (secondary.octave + 1) + s_do)

    sc = _copy.deepcopy(primary)
    cur_spans = list(p_spans)
    healed = 0
    same_len = (len(p_spans) == len(s_spans))

    for b in range(len(cur_spans) - 1, -1, -1):
        p_lo, p_hi, p_bm = cur_spans[b]
        p_actual = p_hi - p_lo
        p_exp = p_bm[0] * 4.0 / max(p_bm[1], 1)
        if abs(p_actual - p_exp) <= 0.06:
            continue
        # 首尾弱起/不完整收尾小节不强制改写
        if b in (0, len(cur_spans) - 1) and p_actual < p_exp - 0.05 and p_actual >= 0.5:
            continue

        # 寻找副引擎中精确对应的小节下标 sb
        cand_sbs: list[int] = [b] if same_len else list(range(max(0, b - 2), min(len(s_spans), b + 3)))
        chosen_sb: int | None = None
        for sb in cand_sbs:
            if not same_len:
                left_ok = (b == 0) or (sb > 0 and _lcs_sim(p_degs_all[b - 1], s_degs_all[sb - 1]) >= 0.70)
                right_ok = (b == len(p_spans) - 1) or (
                    sb + 1 < len(s_spans) and _lcs_sim(p_degs_all[b + 1], s_degs_all[sb + 1]) >= 0.70
                )
                if not (left_ok and right_ok):
                    continue
            s_lo, s_hi, s_bm = s_spans[sb]
            s_actual = s_hi - s_lo
            s_exp = s_bm[0] * 4.0 / max(s_bm[1], 1)
            if abs(s_actual - s_exp) > 0.05:
                continue
            meter_ok = (s_bm == p_bm) or (s_bm != p_bm and abs(p_actual - s_exp) <= 0.35)
            if not meter_ok:
                continue
            p_d = p_degs_all[b]
            s_d = s_degs_all[sb]
            if not s_d:
                continue
            if p_d and _lcs_sim(p_d, s_d) < 0.48:
                continue
            chosen_sb = sb
            break

        if chosen_sb is None:
            continue

        s_lo, s_hi, s_bm = s_spans[chosen_sb]
        s_actual = s_hi - s_lo
        p_bn = _bar_notes(sc, p_lo, p_hi)
        s_bn = _bar_notes(secondary, s_lo, s_hi)
        if not s_bn:
            continue
        # 跳过跨小节连音，避免切断跨线延音
        if any(n.start + n.dur > p_hi + 0.05 for n in p_bn):
            continue
        if any(n.voice != "LH" and n.start < p_lo - 1e-4 and n.start + n.dur > p_lo + 0.05 for n in sc.notes):
            continue
        if any(n.start + n.dur > s_hi + 0.05 for n in s_bn):
            continue

        new_notes: list[jianpu.Note] = []
        for sn in s_bn:
            nn = _copy.deepcopy(sn)
            nn.start = round(p_lo + (sn.start - s_lo), 6)
            nn.dur = round(sn.dur, 6)
            nn.pitches = [max(0, min(127, p + semi_shift)) for p in sn.pitches]
            nn.voice = "RH"
            new_notes.append(nn)

        # 优先保留主引擎在该小节已有但副引擎缺失的歌词
        p_lyr_cnt = sum(len(n.lyrics) for n in p_bn if n.lyrics)
        s_lyr_cnt = sum(len(n.lyrics) for n in new_notes if n.lyrics)
        if p_lyr_cnt > s_lyr_cnt:
            verses = sorted({v for n in p_bn for v in (n.lyrics or {})})
            tgt_pitched = [n for n in new_notes if n.pitches]
            for v in verses:
                syls = [n.lyrics[v] for n in p_bn if n.pitches and v in (n.lyrics or {})]
                for idx_t, tn in enumerate(tgt_pitched):
                    if idx_t < len(syls) and v not in tn.lyrics:
                        tn.lyrics[v] = syls[idx_t]

        p_ids = {id(n) for n in p_bn}
        delta = round(s_actual - p_actual, 6)
        kept = [n for n in sc.notes if id(n) not in p_ids]
        if abs(delta) > 1e-6:
            for n in kept:
                if n.start >= p_hi - 1e-4:
                    n.start = round(max(0.0, n.start + delta), 6)
            sc.sections = [
                (round(sb_t + delta, 6) if sb_t >= p_hi - 1e-4 else sb_t, s_nm)
                for sb_t, s_nm in sc.sections
            ]
        sc.notes = sorted(kept + new_notes, key=lambda m: (m.start, 0 if m.voice != "LH" else 1, m.dur))
        new_spans: list[tuple[float, float, tuple[int, int]]] = []
        for idx_s, (slo, shi, sm) in enumerate(cur_spans):
            if idx_s < b:
                new_spans.append((slo, shi, sm))
            elif idx_s == b:
                new_spans.append((p_lo, round(p_lo + s_actual, 6), s_bm))
            else:
                new_spans.append((round(slo + delta, 6), round(shi + delta, 6), sm))
        cur_spans = new_spans
        healed += 1

    if healed <= 0:
        return primary, "", 0

    sc.bar_spans = cur_spans
    new_text = jianpu.dumps(sc)
    sc_clean = jianpu.parse(new_text)
    return sc_clean, new_text, healed


def _import_visual(path: str, mode: str = "auto", pages: str = "all",
                   progress: Progress = None) -> ImportResult:
    """导入 PDF 或乐谱图片（自动区分五线谱 / 简谱图片，亦可手动指定）。"""
    def say(frac: float, msg: str) -> None:
        if progress is not None:
            progress(frac, msg)

    portable.ensure()
    omr_py = portable.omr_python(ROOT)
    if not os.path.exists(omr_py):
        raise RuntimeError("找不到内置识谱环境 .venv-omr，无法识别图片/PDF。")

    ocr_script = os.path.join(HERE, "jianpu_ocr.py")
    title = os.path.splitext(os.path.basename(path))[0] or "识别乐谱"
    workdir = tempfile.mkdtemp(prefix="h2b_imp_")

    try:
        # 1) 准备页面图片（全用纯 ASCII 文件名，彻底避开 OpenCV 中文路径坑）
        kind = file_kind(path)
        persisted_pages: list[str] = []
        if kind == "pdf":
            say(0.08, "PDF 拆页（PyMuPDF 300 DPI）……")
            r = _run_omr([omr_py, ocr_script, "--pdf-pages", path,
                          "--outdir", workdir, "--pages", pages,
                          "--prefix", _ascii_stem(path, "doc")])
            if r.returncode != 0:
                raise RuntimeError(f"PDF 拆页失败：{(r.stderr or r.stdout).strip()[:300]}")
            page_imgs = [ln.strip() for ln in (r.stdout or "").splitlines()
                         if ln.strip().lower().endswith(".png") and os.path.exists(ln.strip())]
            if not page_imgs:
                raise RuntimeError("PDF 拆页后未得到任何图片")
            # 持久化 PDF 渲染页图片到 out/_src_pages/，方便用户对照原图与框选单节重识
            cache_dir = os.path.join(ROOT, "out", "_src_pages", _ascii_stem(path, "pdf"))
            os.makedirs(cache_dir, exist_ok=True)
            for pi_idx, pimg in enumerate(page_imgs):
                dst_p = os.path.join(cache_dir, f"page_{pi_idx + 1}.png")
                try:
                    shutil.copy2(pimg, dst_p)
                    persisted_pages.append(os.path.abspath(dst_p))
                except OSError:
                    pass
        else:
            ext = os.path.splitext(path)[1].lower() or ".png"
            dst = os.path.join(workdir, _ascii_stem(path, "img") + ext)
            shutil.copy2(path, dst)
            page_imgs = [dst]
            persisted_pages = [os.path.abspath(path)]

        first_src_img = persisted_pages[0] if persisted_pages else (os.path.abspath(path) if kind == "image" else "")

        # 2) 自动判别五线谱 vs 简谱图片
        resolved_mode = mode
        if resolved_mode == "auto":
            say(0.18, "判别乐谱类型（五线谱 / 简谱）……")
            r = _run_omr([omr_py, ocr_script, "--detect-type", page_imgs[0]])
            if r.returncode == 0 and r.stdout.strip():
                try:
                    info = json.loads(r.stdout.strip().splitlines()[-1])
                    resolved_mode = "staff" if info.get("kind") == "staff" else "jianpu_ocr"
                except json.JSONDecodeError:
                    resolved_mode = "staff"
            else:
                resolved_mode = "staff"

        # 辅助：快速提取首页页眉（曲名 / 1=调号 / 拍号 / ♩=速度），弥补 Dolce 偶发漏读调号与速度
        def _fast_header(img_path: str) -> dict:
            if not os.path.exists(omr_py):
                return {}
            try:
                rh = _run_omr([omr_py, ocr_script, "--header-only", img_path, "--title", title],
                              cwd=workdir, timeout=45)
                if rh.returncode == 0 and rh.stdout.strip():
                    return json.loads(rh.stdout.strip().splitlines()[-1])
            except Exception:
                pass
            return {}

        # 3-Dolce) GitHub 开源 Dolce OMR 分支（1.5 秒离线识别简谱/五线谱/矢量 PDF + 精确对齐歌词）
        if resolved_mode == "dolce":
            if not dolce_bridge.available():
                raise RuntimeError("未找到内置 Dolce 引擎（vendor/dolce/dolce.exe）")
            say(0.25, "Dolce OMR 识谱中（含高密度节奏与歌词对齐）……")
            out_xml = os.path.join(workdir, "dolce_omr.musicxml")
            dolce_bridge.omr_to_musicxml(path, out_xml, kind="auto")
            # 区分五线谱与简谱，防止五线谱被误按简谱八度映射整体上移八度
            is_jp = False
            if page_imgs and os.path.exists(omr_py):
                rd = _run_omr([omr_py, ocr_script, "--detect-type", page_imgs[0]], timeout=30)
                if rd.returncode == 0 and rd.stdout.strip():
                    try:
                        is_jp = json.loads(rd.stdout.strip().splitlines()[-1]).get("kind") != "staff"
                    except json.JSONDecodeError:
                        is_jp = False
            hdr = _fast_header(page_imgs[0]) if (is_jp and page_imgs) else {}
            say(0.85, "融合页眉元信息并转换谱面模型……")
            res = import_musicxml(
                out_xml,
                title_override=hdr.get("title") or title,
                key_override=hdr.get("key") or "",
                tempo_override=hdr.get("tempo"),
                meter_override=tuple(hdr["meter"]) if hdr.get("meter") else None,
                is_jianpu_omr=is_jp,
            )
            res.kind = f"{kind}-dolce"
            res.source_image = first_src_img
            res.source_pages = list(persisted_pages)
            say(1.0, "识谱完成")
            return res

        # 3A) 五线谱分支：homr 光学识谱 → MusicXML → Score
        if resolved_mode == "staff":
            xmls: list[str] = []
            total = len(page_imgs)
            for idx, img in enumerate(page_imgs, 1):
                say(0.22 + 0.65 * ((idx - 1) / max(total, 1)),
                    f"五线谱识谱中（homr，第 {idx}/{total} 页）……")
                r = _run_omr([omr_py, "-m", "homr.main", img], cwd=workdir, timeout=600)
                if r.returncode != 0:
                    tail = (r.stderr or r.stdout or "").strip()[-400:]
                    raise RuntimeError(f"五线谱识谱失败（第 {idx} 页）：{tail}")
                stem = os.path.splitext(os.path.basename(img))[0]
                xml = os.path.join(os.path.dirname(img), stem + ".musicxml")
                if not os.path.exists(xml):
                    cands = glob.glob(os.path.join(os.path.dirname(img), "*.musicxml"))
                    if not cands:
                        raise RuntimeError(f"第 {idx} 页识谱完成但未产出 MusicXML")
                    xml = max(cands, key=os.path.getmtime)
                xmls.append(xml)

            say(0.90, "合并并转换 MusicXML……")
            merged = os.path.join(workdir, "merged.musicxml")
            musicxml_merge.merge(xmls, merged)
            res = import_musicxml(merged, title_override=title)
            res.kind = f"{kind}-staff"
            res.source_image = first_src_img
            res.source_pages = list(persisted_pages)
            res.summary = (f"五线谱{'PDF' if kind == 'pdf' else '图片'}识谱成功"
                           f"（{len(page_imgs)} 页）｜{res.score.key} 调 "
                           f"{res.score.meter[0]}/{res.score.meter[1]}｜{len(res.score.notes)} 音符")
            say(1.0, "识谱完成")
            return res

        # 3B) 简谱图片/PDF 分支：
        #     - 若用户明确指定 `jianpu_ocr`：仅跑 CV+OCR 精分割引擎（含逐音对齐歌词）
        #     - 若为 `auto` 自动识别：同时跑「CV+OCR 精分割」与「Dolce 简谱引擎」，
        #       按小节节拍严密率、残缺小节数、反复与歌词完整度客观打分自动择优！
        #       （拍照/变拍谱自动选 CV+OCR，密集十六分印刷谱自动选 Dolce，两头都准！）
        def _run_cv_jianpu() -> ImportResult:
            r = _run_omr([omr_py, ocr_script, "--ocr-jianpu", *page_imgs, "--title", title],
                         cwd=workdir, timeout=300)
            if r.returncode != 0:
                err = (r.stderr or r.stdout or "").strip()[-400:]
                raise RuntimeError(f"简谱图片识别失败：{err}")
            raw_lines = [ln for ln in (r.stdout or "").splitlines() if ln.strip()]
            if not raw_lines:
                raise RuntimeError("简谱图片识别没有返回内容")
            data = json.loads(raw_lines[-1])
            text = data["text"]
            sc = jianpu.parse(text)
            if not sc.notes:
                raise RuntimeError("未能从简谱图片解析出音符；如果是五线谱，请切换为『五线谱』模式。")
            n_lyrs = sum(len(n.lyrics) for n in sc.notes if n.voice != "LH" and n.lyrics)
            lyr_tag = f"｜{n_lyrs} 处对齐歌词" if n_lyrs else ""
            summary = (f"简谱{'PDF' if kind == 'pdf' else '图片'}识谱成功（CV精分割）"
                       f"｜{sc.title}｜{sc.key} 调 {sc.meter[0]}/{sc.meter[1]}｜"
                       f"{sc.tempo} BPM｜{len(jianpu.bar_spans_of(sc))} 小节｜{len(sc.notes)} 音符{lyr_tag}")
            return ImportResult(
                score=sc, text=text, kind=f"{kind}-jianpu",
                summary=summary, warnings=list(data.get("warnings") or []) + list(sc.warnings),
                source_image=first_src_img,
                source_pages=list(persisted_pages),
                bar_bboxes=list(data.get("bar_bboxes") or []),
            )

        def _run_dolce_jianpu(hdr_cache: dict | None = None) -> ImportResult:
            out_xml = os.path.join(workdir, "jianpu_hybrid.musicxml")
            src_for_dolce = page_imgs[0] if kind == "image" else path
            dolce_bridge.omr_to_musicxml(src_for_dolce, out_xml, kind="jianpu")
            hdr = hdr_cache if hdr_cache is not None else (_fast_header(page_imgs[0]) if page_imgs else {})
            res_d = import_musicxml(
                out_xml,
                title_override=hdr.get("title") or title,
                key_override=hdr.get("key") or "",
                tempo_override=hdr.get("tempo"),
                meter_override=tuple(hdr["meter"]) if hdr.get("meter") else None,
                is_jianpu_omr=True,
            )
            res_d.kind = f"{kind}-jianpu"
            res_d.source_image = first_src_img
            res_d.source_pages = list(persisted_pages)
            return res_d

        # 用户手动指定 CV 精分割模式（擅长拍照纸质谱、曲中 2/4↔4/4 变拍、高音点、长休止与跨小节延音）
        if mode in ("jianpu_ocr", "jianpu_cv"):
            say(0.35, f"简谱拍照/变拍谱识谱中（CV精分割，共 {len(page_imgs)} 页）……")
            res_cv = _run_cv_jianpu()
            say(1.0, "识别完成")
            return res_cv

        # 用户手动指定 Dolce 简谱高密度模式（擅长清晰印刷谱、密集十六分连音、反复跳房子与多段歌词）
        if mode == "jianpu_dolce":
            if not dolce_bridge.available():
                raise RuntimeError("未找到内置 Dolce 引擎（vendor/dolce/dolce.exe）")
            say(0.30, "简谱印刷/密集节奏识谱中（Dolce 简谱引擎）……")
            res_d = _run_dolce_jianpu()
            say(1.0, "识别完成")
            return res_d

        # 自动模式：双引擎真正并行运行并客观打分择优（拍照变拍与高清密集两头兼顾）
        can_dolce = dolce_bridge.available() and (kind == "image" or pages in ("", "all", "*", "全部"))
        res_cv: ImportResult | None = None
        res_dolce: ImportResult | None = None
        cv_err: Exception | None = None
        dolce_err: Exception | None = None

        say(0.28, f"简谱双引擎并行识谱比对中（CV精分割 + Dolce，共 {len(page_imgs)} 页）……")
        if can_dolce:
            dolce_xml = os.path.join(workdir, "jianpu_hybrid.musicxml")
            src_for_dolce = page_imgs[0] if kind == "image" else path

            def _run_dolce_omr_only() -> str:
                return dolce_bridge.omr_to_musicxml(src_for_dolce, dolce_xml, kind="jianpu")

            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_cv = pool.submit(_run_cv_jianpu)
                fut_do = pool.submit(_run_dolce_omr_only)
                try:
                    res_cv = fut_cv.result()
                except Exception as e:
                    cv_err = e
                dolce_ok = False
                try:
                    fut_do.result()
                    dolce_ok = True
                except Exception as e:
                    dolce_err = e

            if dolce_ok:
                say(0.82, "融合页眉元信息并自动择优……")
                try:
                    # 复用 CV 页眉信息，省去重复 RapidOCR
                    hdr = (
                        {
                            "title": res_cv.score.title,
                            "key": res_cv.score.key,
                            "meter": list(res_cv.score.meter),
                            "tempo": res_cv.score.tempo,
                        }
                        if res_cv is not None
                        else (_fast_header(page_imgs[0]) if page_imgs else {})
                    )
                    res_dolce = import_musicxml(
                        dolce_xml,
                        title_override=hdr.get("title") or title,
                        key_override=hdr.get("key") or "",
                        tempo_override=hdr.get("tempo"),
                        meter_override=tuple(hdr["meter"]) if hdr.get("meter") else None,
                        is_jianpu_omr=True,
                    )
                    res_dolce.kind = f"{kind}-jianpu"
                    res_dolce.source_image = first_src_img
                    res_dolce.source_pages = list(persisted_pages)
                except Exception as e:
                    dolce_err = e
        else:
            try:
                res_cv = _run_cv_jianpu()
            except Exception as e:
                cv_err = e

        if res_cv is not None and res_dolce is not None:
            q_cv, _m_cv = _score_jianpu_candidate(res_cv.score)
            q_do, _m_do = _score_jianpu_candidate(res_dolce.score)
            if q_do > q_cv + 1.5:
                winner, loser = res_dolce, res_cv
                win_tag = f"Dolce {q_do:.0f}分 胜出 (CV {q_cv:.0f}分)"
                if not winner.bar_bboxes and res_cv.bar_bboxes:
                    winner.bar_bboxes = list(res_cv.bar_bboxes)
            else:
                winner, loser = res_cv, res_dolce
                win_tag = f"CV {q_cv:.0f}分 胜出 (Dolce {q_do:.0f}分)"
            # 双引擎逐小节交叉自愈：若主引擎仍有少量超拍/欠拍残缺小节而副引擎该小节严丝合缝，自动单节修补！
            try:
                healed_sc, healed_txt, n_healed = _heal_bars_from_secondary(winner.score, loser.score)
                if n_healed > 0 and healed_txt:
                    winner.score = healed_sc
                    winner.text = healed_txt
                    winner.warnings = list(healed_sc.warnings)
                    win_tag += f"｜交叉自愈 {n_healed} 小节"
            except Exception:
                pass
            winner.summary += f" [双引擎择优: {win_tag}]"
            say(1.0, "识别完成")
            return winner
        if res_dolce is not None:
            say(1.0, "识别完成")
            return res_dolce
        if res_cv is not None:
            say(1.0, "识别完成")
            return res_cv
        raise RuntimeError(f"简谱识别失败：{cv_err or dolce_err}")
    finally:
        if os.path.isdir(workdir):
            shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------- 统一入口

def import_file(path: str, mode: str = "auto", pages: str = "all",
                progress: Progress = None) -> ImportResult:
    """导入任意受支持的乐谱文件（txt / MusicXML / MXL / MIDI / PDF / 图片）。"""
    if not os.path.exists(path):
        raise ValueError(f"找不到文件：{path}")
    k = file_kind(path)
    if k == "jianpu":
        with open(path, encoding="utf-8-sig") as f:
            text = f.read()
        sc = jianpu.parse(text)
        if not sc.notes:
            raise ValueError("简谱文件中没有解析出任何音符")
        return ImportResult(score=sc, text=text, kind="jianpu",
                            summary=f"载入简谱：{os.path.basename(path)}（{len(sc.notes)} 音符）",
                            warnings=list(sc.warnings))
    if k == "dolce_text":
        if not dolce_bridge.available():
            raise ValueError("需要内置 Dolce 引擎才能导入 .123/.abc/.jpwabc/.jcx/.jps/.jly 格式")
        if progress:
            progress(0.3, "Dolce 格式转换中……")
        with tempfile.TemporaryDirectory(prefix="h2b_dt_") as td:
            out_xml = os.path.join(td, "conv.musicxml")
            dolce_bridge.convert_to_musicxml(path, out_xml)
            res = import_musicxml(out_xml, title_override=os.path.splitext(os.path.basename(path))[0])
        res.kind = "jianpu"
        if progress:
            progress(1.0, "完成")
        return res
    if k == "musicxml":
        if progress:
            progress(0.3, "解析 MusicXML……")
        res = import_musicxml(path)
        if progress:
            progress(1.0, "完成")
        return res
    if k == "midi":
        if progress:
            progress(0.3, "解析 MIDI……")
        res = import_midi(path)
        if progress:
            progress(1.0, "完成")
        return res
    if k in ("pdf", "image"):
        return _import_visual(path, mode=mode, pages=pages, progress=progress)
    raise ValueError(
        f"不支持的文件格式：{os.path.splitext(path)[1]}。"
        "支持：图片(PNG/JPG)、PDF、MusicXML(.musicxml/.xml/.mxl)、MIDI(.mid)、简谱(.txt)"
    )
