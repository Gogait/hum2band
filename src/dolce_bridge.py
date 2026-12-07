"""GitHub 开源「悦谱 Dolce」（lodebar2026/dolce, MIT）离线桥接层

封装内置在 `vendor/dolce/dolce.exe` 中的 Rust + ONNX Runtime + PDFium + Bravura SMuFL 引擎：
  1. 识谱（OMR）：支持简谱/五线谱图片与矢量/扫描 PDF → MusicXML / 123（~1.5 秒极速离线识别）
  2. 歌词提取：从简谱图片快速提取中文歌词（辅助和弦终止式与乐句划分）
  3. 多格式导入：支持 `.123 / .abc / .jpwabc / .jcx / .jps / .jly` 互转 MusicXML
  4. 出版级排版导出：用 Bravura 音乐字体导出高质量矢量 PDF / PNG / SVG / MusicXML（支持简谱/五线谱/混排）
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile

import jianpu

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DOLCE_DIR = os.path.join(ROOT, "vendor", "dolce")
DOLCE_EXE = os.path.join(DOLCE_DIR, "dolce.exe")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

DOLCE_TEXT_EXTS = (".123", ".abc", ".jpwabc", ".jcx", ".jps", ".pu", ".fq", ".jly")


def available() -> bool:
    return os.path.isfile(DOLCE_EXE)


def _run(args: list[str], timeout: int = 180) -> subprocess.CompletedProcess:
    if not available():
        raise RuntimeError("未找到内置 Dolce 引擎（vendor/dolce/dolce.exe）")
    kwargs: dict = {
        "cwd": DOLCE_DIR,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if _NO_WINDOW:
        kwargs["creationflags"] = _NO_WINDOW
    return subprocess.run([DOLCE_EXE] + args, **kwargs)


def omr_to_musicxml(src_path: str, out_xml: str, kind: str = "auto") -> str:
    """用 Dolce OMR 识别图片/PDF 并输出 MusicXML 文件。"""
    args = ["omr", os.path.abspath(src_path), "-f", "musicxml", "-o", os.path.abspath(out_xml)]
    if kind in ("staff", "jianpu", "auto"):
        args.append(f"--kind={kind}")
    r = _run(args, timeout=240)
    if r.returncode != 0 or not os.path.isfile(out_xml):
        msg = (r.stderr or r.stdout or "Dolce OMR 返回失败").strip()
        raise RuntimeError(f"Dolce 识谱失败：{msg[-400:]}")
    return out_xml


def omr_extract_lyrics(src_path: str) -> list[str]:
    """用 Dolce OMR 快速提取简谱图片中的中文歌词（供和弦终止式参考），失败时静默返回空列表。"""
    if not available():
        return []
    try:
        with tempfile.TemporaryDirectory(prefix="h2b_dly_") as td:
            out123 = os.path.join(td, "out.123")
            r = _run(["omr", os.path.abspath(src_path), "--kind=jianpu", "-f", "123", "-o", out123],
                     timeout=45)
            if r.returncode != 0 or not os.path.isfile(out123):
                return []
            raw = open(out123, encoding="utf-8", errors="replace").read()
            lyrics: list[str] = []
            for ln in raw.splitlines():
                s = ln.strip()
                if s.startswith("w:"):
                    body = s[2:].replace("/", "").replace("_", "").strip()
                    if any("\u4e00" <= ch <= "\u9fff" for ch in body):
                        lyrics.append(body)
            return lyrics
    except Exception:
        return []


def convert_to_musicxml(src_path: str, out_xml: str) -> str:
    """用 Dolce 把 .123 / .abc / .jpwabc / .jcx / .jps / .jly 转为 MusicXML。"""
    r = _run(["convert", os.path.abspath(src_path), "-f", "musicxml", "-o", os.path.abspath(out_xml)],
             timeout=60)
    if r.returncode != 0 or not os.path.isfile(out_xml):
        msg = (r.stderr or r.stdout or "Dolce 转换失败").strip()
        raise RuntimeError(f"Dolce 格式转换失败：{msg[-400:]}")
    return out_xml


def _dur_to_123(tok: str, dur: float) -> str:
    """把 (音高串, 拍数) 写成 Dolce 123 格式记号（非标准时值自动用 `~` 连音）。"""
    parts = jianpu._decompose_dur(dur)
    out = []
    for idx, (d, m) in enumerate(parts):
        if tok == "0":
            if m.startswith("-"):
                out.append(" ".join(["0"] * (1 + len(m))))
            else:
                out.append("0" + m)
        else:
            piece = tok + m
            if idx < len(parts) - 1:
                piece += "~"
            out.append(piece)
    return " ".join(out)


def _format_123_lyric_line(notes_in_row: list[jianpu.Note], verse: int,
                           allow_empty: bool = False) -> str:
    """把一整行非休止旋律音符的指定段歌词编排成 Dolce 123 `w:` 文本（精准一音一槽）。"""
    parts: list[str] = []
    prev_was_ascii = False
    has_text = False
    for n in notes_in_row:
        if not n.pitches:
            continue
        syl = (getattr(n, "lyrics", None) or {}).get(verse, "").strip()
        if not syl:
            parts.append("/")
            prev_was_ascii = False
        else:
            has_text = True
            is_ascii = all(ord(c) < 128 for c in syl)
            if is_ascii and prev_was_ascii:
                parts.append(" " + syl)
            else:
                parts.append(syl)
            prev_was_ascii = is_ascii
    if not has_text:
        return "".join(parts) if allow_empty else ""
    return "".join(parts).rstrip("/")


def merge_lh_notes(score: jianpu.Score,
                   arranged_lh: list[jianpu.Note] | None = None) -> list[jianpu.Note]:
    """合并用户手动修改的左手小节（lh_custom_bars）与自动生成的即兴伴奏左手音符。"""
    spans = jianpu.bar_spans_of(score)
    custom_bars = set(getattr(score, "lh_custom_bars", set()) or set())
    custom_lh = [n for n in score.notes if n.voice == "LH" and n.pitches]
    if not custom_bars and custom_lh:
        for n in custom_lh:
            custom_bars.add(jianpu.bar_index_of(spans, n.start))
    if arranged_lh is None:
        return sorted(custom_lh, key=lambda m: (m.start, m.dur))
    out: list[jianpu.Note] = []
    for n in custom_lh:
        if jianpu.bar_index_of(spans, n.start) in custom_bars:
            out.append(n)
    for n in arranged_lh:
        if n.pitches and jianpu.bar_index_of(spans, n.start) not in custom_bars:
            out.append(n)
    out.sort(key=lambda m: (m.start, m.dur))
    return out


def _dolce_octave_for_key(key: str) -> int:
    """返回 Dolce 123 引擎中各调号无高低音点 `1` 对应的基准八度（经实测验证：bB/B 为 3，其余均为 4）。"""
    do_pc = jianpu.key_info(key)[0]
    return 3 if do_pc in (10, 11) else 4


def score_to_123(score: jianpu.Score, harmony=None,
                 lh_notes: list[jianpu.Note] | None = None,
                 include_lyrics: bool = True,
                 include_chords: bool = True,
                 include_accompaniment: bool = True,
                 view: str = "jianpu") -> str:
    """把 hum2band 的 Score（含右手旋律、对齐多段歌词、和弦、即兴伴奏左手、反复记号与房子号）导出为 Dolce 123 文本。

    八度精确校准：
      - Dolce 引擎固定按 `_dolce_octave_for_key(key)`（通常为 4，bB/B 调为 3）解释 `1..7` 的绝对音高；
      - 左手伴奏轨（V:2）与五线谱/MusicXML 导出的右手轨必须按 Dolce 基准八度编码，彻底消除下掉 1~2 个八度的问题；
      - 简谱/混排视图下的右手旋律保持 `score.octave`，保证简谱唱名与高低音点和原谱 100% 一致。
    """
    bar_spans = jianpu.bar_spans_of(score)
    bar_styles = getattr(score, "bar_styles", {}) or {}
    endings = getattr(score, "endings", {}) or {}
    verses = jianpu.verse_numbers(score) if include_lyrics else []
    dolce_oct = _dolce_octave_for_key(score.key)
    rh_oct = dolce_oct if view in ("staff", "musicxml") else score.octave
    lh_oct = dolce_oct

    lines = [
        "%123-1.0",
        "",
        f"T:{score.title or '未命名'}",
        f"K:1={score.key}",
        f"M:{score.meter[0]}/{score.meter[1]}",
        f"Q:1/4={score.tempo}",
    ]

    rh = sorted((n for n in score.notes if n.voice != "LH"), key=lambda m: (m.start, m.dur))
    lh = merge_lh_notes(score, lh_notes) if include_accompaniment else []
    has_lh = include_accompaniment and any(n.pitches for n in lh)

    def _emit_voice(v_notes: list[jianpu.Note], with_chords: bool, with_lyrics: bool,
                    voice_oct: int) -> list[str]:
        out_lines: list[str] = []
        row_bars: list[tuple[int, str, list[jianpu.Note]]] = []
        cur_meter = score.meter
        n_bars = len(bar_spans)

        def _flush_row(r_bars: list[tuple[int, str, list[jianpu.Note]]], is_last: bool) -> None:
            if not r_bars:
                return
            segs: list[str] = []
            for idx_r, (b_idx, b_txt, _b_ns) in enumerate(r_bars):
                if idx_r == 0 and b_idx in bar_styles and bar_styles[b_idx] in ("|:", ":||:"):
                    segs.append(bar_styles[b_idx])
                segs.append(b_txt)
                right_st = bar_styles.get(b_idx + 1, "|")
                if idx_r == len(r_bars) - 1:
                    if right_st == "|:":
                        right_st = "|"
                    if is_last and b_idx == n_bars - 1 and right_st == "|":
                        right_st = "|]"
                segs.append(right_st)
            out_lines.append(" ".join(segs))

            if with_lyrics and verses:
                row_ns = [n for _b, _t, b_ns in r_bars for n in b_ns]
                for idx_v, v in enumerate(verses):
                    # 第 1 段每行必须输出占位 `w:`（全 `/`），避免 Dolce 把无词前奏行与下一行拼接导致歌词前移！
                    w_body = _format_123_lyric_line(row_ns, v, allow_empty=(idx_v == 0))
                    if w_body:
                        out_lines.append(f"w:{w_body}")

        for b, (lo, hi, bm) in enumerate(bar_spans):
            prefix_parts: list[str] = []
            if b in endings:
                e_num = endings[b].rstrip(".")
                if e_num in ("1", "2"):
                    prefix_parts.append(f"[{e_num}")
            if bm != cur_meter:
                prefix_parts.append(f"[M:{bm[0]}/{bm[1]}]")
                cur_meter = bm
            prefix = (" ".join(prefix_parts) + " ") if prefix_parts else ""

            bar_chords = (harmony[b] if (with_chords and include_chords and harmony and b < len(harmony)) else [])
            ch_mid_beat = (lo + hi) * 0.5 if len(bar_chords) >= 2 else None
            second_ch_emitted = False

            b_notes = [n for n in v_notes if lo - 1e-5 <= n.start < hi - 1e-5]
            # 识别从上一小节跨小节线延音进入本小节的连音音符，避免本小节显示成空休止 `0 0`
            carry_notes = [n for n in v_notes if n.pitches and n.start < lo - 1e-5 and n.start + n.dur > lo + 1e-4]
            toks: list[str] = []
            lyric_notes_bar: list[jianpu.Note] = []
            # 跟踪本小节内临时升降记号，若同音级后续回到自然音，必须显式输出 n{deg}（还原记号 ♮），
            # 避免 Dolce 按小节内升降延续规则把后续自然音误判为继续升/降！
            bar_acc_active: dict[tuple[str, str], str] = {}

            def _apply_bar_natural(raw_tok: str) -> str:
                if not raw_tok or raw_tok == "0":
                    return raw_tok
                acc_c = raw_tok[0] if raw_tok[0] in ("#", "b") else ""
                rest_t = raw_tok[1:] if acc_c else raw_tok
                deg_c = rest_t[:1]
                oct_c = rest_t[1:]
                key_no = (deg_c, oct_c)
                if acc_c:
                    bar_acc_active[key_no] = acc_c
                    return raw_tok
                if key_no in bar_acc_active:
                    bar_acc_active.pop(key_no, None)
                    return "n" + raw_tok
                return raw_tok

            beat = lo
            if carry_notes:
                cn = carry_notes[-1]
                c_end = min(hi, cn.start + cn.dur)
                c_dur = round(c_end - lo, 6)
                if c_dur >= 0.125:
                    if len(cn.pitches) == 1:
                        c_base = _apply_bar_natural(jianpu.midi_to_token(cn.pitches[0], score.key, voice_oct))
                    else:
                        c_inner = "".join(_apply_bar_natural(jianpu.midi_to_token(p, score.key, voice_oct)) for p in cn.pitches)
                        c_base = f"[{c_inner}]"
                    c_seg = _dur_to_123(c_base, c_dur)
                    if cn.start + cn.dur > hi + 1e-4 and not c_seg.endswith("~"):
                        c_seg += "~"
                    if bar_chords:
                        c_seg = f'"{bar_chords[0].name}"' + c_seg
                    toks.append(c_seg)
                    # Dolce `w:` 需要把跨小节延音头计为空槽 `/`
                    lyric_notes_bar.append(jianpu.Note(lo, c_dur, list(cn.pitches), cn.voice))
                    beat = round(lo + c_dur, 6)
            for idx_n, n in enumerate(b_notes):
                if n.start > beat + 1e-4:
                    toks.append(_dur_to_123("0", n.start - beat))
                    beat = n.start
                if not n.pitches:
                    base = "0"
                elif len(n.pitches) == 1:
                    base = _apply_bar_natural(jianpu.midi_to_token(n.pitches[0], score.key, voice_oct))
                else:
                    inner = "".join(_apply_bar_natural(jianpu.midi_to_token(p, score.key, voice_oct)) for p in n.pitches)
                    base = f"[{inner}]"
                crosses_bar = bool(n.pitches and (n.start + n.dur > hi + 1e-4))
                seg_dur = min(n.dur, max(0.125, hi - n.start))
                seg = _dur_to_123(base, seg_dur)
                if crosses_bar and not seg.endswith("~"):
                    seg += "~"
                if n.pitches:
                    if getattr(n, "slur_start", 0) > 0:
                        seg = "(" + seg
                    if getattr(n, "slur_end", 0) > 0:
                        seg = seg + ")"
                    lyric_notes_bar.append(n)
                ch_tag = ""
                if idx_n == 0 and not carry_notes and bar_chords:
                    ch_tag = f'"{bar_chords[0].name}"'
                elif (ch_mid_beat is not None and not second_ch_emitted
                      and n.start >= ch_mid_beat - 1e-4):
                    ch_tag = f'"{bar_chords[1].name}"'
                    second_ch_emitted = True
                if ch_tag:
                    seg = ch_tag + seg
                toks.append(seg)
                beat = round(n.start + seg_dur, 6)
            if not toks:
                ch_tag = f'"{bar_chords[0].name}"' if bar_chords else ""
                toks.append(ch_tag + _dur_to_123("0", max(0.5, hi - lo)))
            elif hi - beat > 0.12:
                toks.append(_dur_to_123("0", hi - beat))

            row_bars.append((b, prefix + " ".join(toks), lyric_notes_bar))
            if len(row_bars) == 4:
                _flush_row(row_bars, is_last=(b == n_bars - 1))
                row_bars = []
        if row_bars:
            _flush_row(row_bars, is_last=True)
        return out_lines

    if has_lh:
        lines.append("V:1 name=旋律")
        lines.extend(_emit_voice(rh, with_chords=True, with_lyrics=True, voice_oct=rh_oct))
        lines.append("V:2 name=即兴伴奏 clef=bass")
        lines.extend(_emit_voice(lh, with_chords=False, with_lyrics=False, voice_oct=lh_oct))
    else:
        lines.extend(_emit_voice(rh, with_chords=True, with_lyrics=True, voice_oct=rh_oct))

    return "\n".join(lines) + "\n"


def _collect_output_files(out_path: str) -> list[str]:
    """收集 Dolce 可能输出的单文件或多页文件（如 out-1.png, out-2.png ...）。"""
    abs_out = os.path.abspath(out_path)
    if os.path.isfile(abs_out):
        return [abs_out]
    stem, ext = os.path.splitext(abs_out)
    found: list[tuple[int, str]] = []
    idx = 1
    while idx <= 200:
        cand = f"{stem}-{idx}{ext}"
        if os.path.isfile(cand):
            found.append((idx, cand))
            idx += 1
        else:
            break
    return [p for _, p in found]


def render_preview_pages(score: jianpu.Score, harmony, out_dir: str,
                         view: str = "jianpu", paper: str = "A4", dpi: int = 160,
                         lh_notes: list[jianpu.Note] | None = None,
                         include_lyrics: bool = True,
                         include_chords: bool = True,
                         include_accompaniment: bool = True) -> list[str]:
    """渲染完整乐谱（含对齐歌词与即兴伴奏）的 PNG 预览页列表，供预览窗口即时展示。"""
    src_123 = score_to_123(
        score, harmony=harmony, lh_notes=lh_notes,
        include_lyrics=include_lyrics, include_chords=include_chords,
        include_accompaniment=include_accompaniment,
        view=view,
    )
    os.makedirs(out_dir, exist_ok=True)
    in_123 = os.path.join(out_dir, "preview.123")
    out_png = os.path.join(out_dir, "page.png")
    with open(in_123, "w", encoding="utf-8") as f:
        f.write(src_123)
    args = ["convert", in_123, "-f", "png", "-o", os.path.abspath(out_png), f"--dpi={int(dpi)}"]
    if view in ("jianpu", "staff", "mixed", "expanded"):
        args.append(f"--view={view}")
    if paper:
        args.append(f"--paper={paper}")
    r = _run(args, timeout=90)
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "Dolce 渲染预览失败").strip()
        raise RuntimeError(f"乐谱预览生成失败：{msg[-400:]}")
    pages = _collect_output_files(out_png)
    if not pages:
        msg = (r.stderr or r.stdout or "未生成预览图片").strip()
        raise RuntimeError(f"乐谱预览生成失败：{msg[-400:]}")
    return pages


def export_publication(score: jianpu.Score, harmony, out_path: str,
                       fmt: str = "pdf", view: str = "jianpu",
                       paper: str = "A4", dpi: int = 260,
                       lh_notes: list[jianpu.Note] | None = None,
                       include_lyrics: bool = True,
                       include_chords: bool = True,
                       include_accompaniment: bool = True) -> str:
    """用 Dolce Bravura 排版引擎导出出版级 PDF / PNG / SVG / MusicXML / 123。"""
    src_123 = score_to_123(
        score, harmony=harmony, lh_notes=lh_notes,
        include_lyrics=include_lyrics, include_chords=include_chords,
        include_accompaniment=include_accompaniment,
        view="musicxml" if fmt == "musicxml" else view,
    )
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    if fmt == "123":
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(src_123)
        return os.path.abspath(out_path)
    with tempfile.TemporaryDirectory(prefix="h2b_dexp_") as td:
        in_123 = os.path.join(td, "score.123")
        with open(in_123, "w", encoding="utf-8") as f:
            f.write(src_123)
        args = ["convert", in_123, "-f", fmt, "-o", os.path.abspath(out_path)]
        if fmt in ("pdf", "png", "svg") and view in ("jianpu", "staff", "mixed", "expanded"):
            args.append(f"--view={view}")
        if fmt in ("pdf", "png", "svg") and paper:
            args.append(f"--paper={paper}")
        if fmt == "png":
            args.append(f"--dpi={int(dpi)}")
        r = _run(args, timeout=120)
        if r.returncode != 0:
            msg = (r.stderr or r.stdout or "Dolce 导出失败").strip()
            raise RuntimeError(f"专业乐谱导出失败：{msg[-400:]}")
        files = _collect_output_files(out_path)
        if files:
            return files[0]
        msg = (r.stderr or r.stdout or "未生成目标文件").strip()
        raise RuntimeError(f"专业乐谱导出失败：{msg[-400:]}")
