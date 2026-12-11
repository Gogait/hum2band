"""生成管线：命令行、图形界面成品渲染、以及实时试听共用的唯一音频渲染入口

保证试听与成品走完全同一套渲染与混音代码（sfizz Salamander 钢琴 + FluidSynth GM + 同参数混音），
彻底消除「试听和成品听起来不一样」的问题。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from typing import Callable

import analyze
import arrange
import events
import jianpu
import render

Progress = Callable[[float, str], None] | None

# 基础目标 RMS（多轨全乐队比例）
TARGET_RMS = {
    "melody": 0.125,    # -18.1 dB
    "piano": 0.056,     # -25.0 dB
    "bass": 0.044,      # -27.1 dB
    "drums": 0.056,     # -25.0 dB
    "strings": 0.030,   # -30.5 dB
}

# 渲染顺序（也是混音顺序）；sfizz 只给钢琴类，其余走 GM
ORDER = ("melody", "piano", "bass", "strings", "drums")
SFIZZ_PARTS = {"melody", "piano"}


@dataclass
class Result:
    doc: dict
    score: jianpu.Score
    harmony: list[list[arrange.Chord]]
    song: events.Song
    wav: str
    mp3: str | None
    report_text: str = ""
    analysis: dict | None = None


def read_chord_bars(text: str) -> list[list[str]]:
    """读谱面里的 `@chords C | F/G | C` 为逐小节符号列表（支持每小节 1~2 个和弦）。"""
    out: list[list[str]] = []
    for line in text.splitlines():
        s = line.strip()
        if s.lower().startswith("@chords"):
            out.extend(jianpu.parse_chords_directive(s))
    return out


def _safe_name(name: str) -> str:
    bad = '<>:"/\\|?*\n\r\t'
    out = "".join("_" if c in bad else c for c in name).strip(" .")
    return out or "untitled"


def target_rms_for(names: list[str]) -> dict[str, float]:
    """按当前启用的乐器动态配平目标 RMS：
    当主旋律仅配钢琴等少量伴奏轨时，自动抬高伴奏总能量，使旋律/伴奏差稳定在约 +3 dB（绝不干瘪）。
    """
    out = {n: TARGET_RMS.get(n, 0.050) for n in names}
    backing = [n for n in names if n != "melody"]
    if "melody" in out and backing:
        raw_power = sum(out[n] ** 2 for n in backing)
        raw_rms = raw_power ** 0.5
        desired_backing = out["melody"] / (10.0 ** (3.0 / 20.0))   # 约高 3.0 dB
        if raw_rms > 1e-6:
            scale = max(0.85, min(1.65, desired_backing / raw_rms))
            for n in backing:
                out[n] *= scale
    return out


def render_song_wav(song: events.Song, out_wav: str,
                    workdir: str | None = None,
                    progress: Progress = None) -> tuple[list[str], list[float], dict[str, str]]:
    """把多轨 Song 渲染并混音成 out_wav（试听与成品共用唯一实现）。

    返回 (渲染轨道名列表, 各轨混音增益, {轨名: 分轨wav路径})。
    若 workdir 为 None，函数内会建临时目录并在返回前清理分轨（此时返回的分轨路径字典为空）。
    """
    def say(frac: float, msg: str) -> None:
        if progress is not None:
            progress(frac, msg)

    names = [n for n in ORDER if song.track(n) and song.track(n).events]
    if not names:
        raise ValueError("当前配置没有生成任何音符")

    own_tmp = workdir is None
    wdir = tempfile.mkdtemp(prefix="h2b_ren_") if own_tmp else workdir
    os.makedirs(wdir, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(out_wav)), exist_ok=True)

    wavs: dict[str, str] = {}
    try:
        total = len(names)

        def _render_one(name: str) -> tuple[str, str]:
            mid = events.write_smf(events.subset(song, [name]),
                                   os.path.join(wdir, f"{name}.mid"))
            out = os.path.join(wdir, f"{name}.wav")
            if name in SFIZZ_PARTS:
                return name, render.render_piano(mid, out)
            return name, render.render_band(mid, out)

        if total == 1:
            n0 = names[0]
            say(0.12, f"渲染{arrange.PART_NAMES.get(n0, n0)}"
                      f"（{'sfizz' if n0 in SFIZZ_PARTS else 'FluidSynth'}）……")
            _, wavs[n0] = _render_one(n0)
        else:
            say(0.10, f"并行渲染 {total} 条音轨（sfizz / FluidSynth）……")
            done = 0
            with ThreadPoolExecutor(max_workers=min(4, total)) as pool:
                futs = {pool.submit(_render_one, nm): nm for nm in names}
                for fut in as_completed(futs):
                    nm, wpath = fut.result()
                    wavs[nm] = wpath
                    done += 1
                    frac = 0.12 + 0.70 * (done / total)
                    say(frac, f"已完成 {arrange.PART_NAMES.get(nm, nm)}（{done}/{total}）")

        say(0.86, "混音……")
        rms_map = target_rms_for(names)
        items = [(wavs[n], rms_map[n]) for n in names]
        gains = render.mix(items, out_wav)
        say(1.0, "渲染完成")
        return names, gains, ({} if own_tmp else wavs)
    finally:
        if own_tmp and os.path.isdir(wdir):
            shutil.rmtree(wdir, ignore_errors=True)


def generate(text: str, out_prefix: str | None = None, style: str = "auto",
             seed: int = 0, tempo: int = 0, want_mp3: bool = True,
             keep_stems: bool = False, want_analysis: bool = False,
             parts: dict[str, bool] | None = None,
             harmony: list[list[arrange.Chord]] | None = None,
             texture: str = "", bass_mode: str = "", drum_mode: str = "",
             improv: float = 0.5, intro: str = "none",
             with_melody: bool | None = None,
             follow_repeats: bool = True,
             source_path: str = "<memory>", progress: Progress = None) -> Result:
    """跑完整条管线。出错抛 ValueError（输入问题）或 RuntimeError（渲染问题）。"""
    def say(frac: float, msg: str) -> None:
        if progress is not None:
            progress(frac, msg)

    say(0.04, "读取简谱……")
    score = jianpu.parse(text)
    if not score.notes:
        raise ValueError("没有解析出任何音符")
    if tempo:
        score.tempo = max(20, min(300, int(tempo)))

    if parts is None:
        parts = dict(arrange.DEFAULT_PARTS)
        if with_melody is not None:
            parts["melody"] = bool(with_melody)

    say(0.14, "配和弦……")
    bars = arrange.bar_count(score)
    if harmony is not None:
        engine = "manual"
    else:
        raw_bars = score.chords_raw or read_chord_bars(text)
        if raw_bars:
            harmony = arrange.harmony_from_raw(raw_bars, bars)
            engine = "user"
        else:
            harmony = arrange.assign_chords(score)
            engine = "viterbi-m2"
    if len(harmony) != bars:
        raise ValueError(f"和弦有 {len(harmony)} 小节，谱面有 {bars} 小节，请重新编排")

    if follow_repeats and jianpu.has_repeats(score):
        say(0.22, "按反复记号展开演奏顺序……")
        score, harmony, _bar_map = jianpu.expand_repeats(score, harmony)

    say(0.28, "编排乐器与即兴加花……")
    style_used = arrange.resolve_style(style, score.tempo, score.meter, score=score)
    song = arrange.build_song(score, harmony, style=style_used, seed=seed,
                              parts=parts, texture=texture,
                              bass_mode=bass_mode, drum_mode=drum_mode,
                              improv=improv, intro=intro)

    out_prefix = out_prefix or os.path.join("out", _safe_name(score.title))
    os.makedirs(os.path.dirname(out_prefix) or ".", exist_ok=True)
    workdir = out_prefix + "_stems" if keep_stems else tempfile.mkdtemp(prefix="h2b_")
    os.makedirs(workdir, exist_ok=True)

    wav = out_prefix + ".wav"
    mp3: str | None = None
    report_text = ""
    data: dict | None = None
    try:
        def ren_cb(f: float, m: str) -> None:
            say(0.32 + f * 0.56, m)

        names, gains, wavs = render_song_wav(song, wav, workdir=workdir, progress=ren_cb)

        if want_analysis:
            say(0.92, "自检……")
            stems = [(n, wavs[n], g) for n, g in zip(names, gains)]
            report_text, data = analyze.report(wav, score, harmony, song, stems)

        if want_mp3:
            say(0.96, "转 MP3……")
            mp3 = render.to_mp3(wav, out_prefix + ".mp3")
    finally:
        if not keep_stems and os.path.isdir(workdir):
            shutil.rmtree(workdir, ignore_errors=True)

    labels = arrange.harmony_labels(harmony)
    confs = arrange.harmony_confidence(score, harmony)
    doc = {
        "version": 4,
        "source": {"type": "jianpu", "path": source_path},
        "score": {
            "title": score.title, "tempo": score.tempo,
            "meter": list(score.meter), "key": score.key,
            "mode": song.mode,
            "bars": len(harmony),
            "notes": sum(len(n.pitches) for n in score.notes),
        },
        "harmony": {
            "engine": engine,
            "mode": song.mode,
            "chords": [
                {"bar": i + 1, "symbol": s, "conf": confs[i]}
                for i, s in enumerate(labels)
            ],
        },
        "arrange": {
            "style": style, "style_used": style_used, "seed": seed,
            "improv": improv, "intro": intro, "intro_beats": song.intro_beats,
            "texture": texture, "bass_mode": bass_mode, "drum_mode": drum_mode,
            "instruments": names,
            "tracks": [{"name": t.name, "channel": t.channel,
                        "program": t.program, "notes": len(t.events)}
                       for t in song.tracks],
            "fills": [f.to_dict() for f in song.fills],
        },
        "render": {
            "backend": render.backend_report(),
            "wav": wav, "mp3": mp3,
            "seconds": round(render.duration(wav), 2),
        },
    }
    if data is not None:
        doc["analysis"] = data
    with open(out_prefix + ".h2b.json", "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)

    say(1.0, "完成")
    return Result(doc=doc, score=score, harmony=harmony, song=song,
                  wav=wav, mp3=mp3, report_text=report_text, analysis=data)
