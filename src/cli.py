"""hum2band 命令行入口

用法：
    python src/cli.py 乐谱.(txt|musicxml|mxl|mid|pdf|png|jpg) -o out/曲名 --analyze

约定（当作 API，保持向后兼容）：
    - 进度行固定为 `@@P <0..1> <说明>`，界面吃掉这行，其余照常显示
    - 产物：<前缀>.wav、<前缀>.mp3、<前缀>.h2b.json
    - 退出码：0 成功 / 1 输入或解析失败 / 2 渲染失败
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import importer
import patterns
import pipeline


def progress(frac: float, text: str) -> None:
    print(f"@@P {max(0.0, min(1.0, frac)):.3f} {text}", flush=True)
    print(text, flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="乐谱（图片/PDF/MusicXML/MIDI/简谱）→ 即兴伴奏")
    ap.add_argument("input", help="输入文件：图片/PDF/MusicXML/MXL/MIDI/简谱文本")
    ap.add_argument("-o", "--out", default="", help="输出前缀，默认 out/<曲名>")
    ap.add_argument("--style", default="auto", choices=("auto",) + tuple(patterns.STYLES))
    ap.add_argument("--seed", type=int, default=0, help="humanize / 即兴变奏种子")
    ap.add_argument("--tempo", type=int, default=0, help="覆盖谱面速度")
    ap.add_argument("--improv", type=float, default=0.5,
                    help="即兴加花程度 0.0~1.0（0 关闭，默认 0.5）")
    ap.add_argument("--intro", default="none", choices=("none", "cue", "2bar", "4bar"),
                    help="开口定音前奏：none(无)/cue(1小节给音和弦)/2bar(2小节前奏)/4bar(4小节前奏)")
    ap.add_argument("--omr-mode", default="auto",
                    choices=("auto", "jianpu_cv", "jianpu_dolce", "jianpu_ocr", "staff", "dolce"),
                    help="图片/PDF 识谱模式：自动择优 / 简谱拍照变拍(CV) / 简谱印刷密集(Dolce) / 五线谱(homr) / Dolce")
    ap.add_argument("--pages", default="all", help="PDF 页码范围（如 all 或 1-2）")
    ap.add_argument("--instruments", default="melody,piano,bass,drums",
                    help="乐器，逗号分隔：melody,piano,bass,drums,strings（默认全乐队）")
    ap.add_argument("--texture", default="", choices=("", "block", "half", "broken", "flowing", "guofeng"),
                    help="钢琴织体：柱式/半分解/分解/流水分解/古风空灵，留空跟随风格")
    ap.add_argument("--bass-mode", default="", choices=("", "root", "root_fifth", "octave"),
                    help="贝斯型：根音/根五/八度")
    ap.add_argument("--drum-mode", default="", choices=("", "pop", "ballad", "bright"),
                    help="鼓型：基本/抒情/密集")
    ap.add_argument("--no-mp3", action="store_true", help="只出 WAV")
    ap.add_argument("--no-melody", action="store_true", help="只出伴奏，不叠旋律（方便跟唱）")
    ap.add_argument("--no-repeats", action="store_true", help="忽略反复记号，按谱面线性直通生成")
    ap.add_argument("--stems", action="store_true", help="保留分轨 MIDI/WAV 便于排查")
    ap.add_argument("--analyze", action="store_true", help="跑完输出客观自检表")
    args = ap.parse_args()

    if not os.path.exists(args.input):
        print(f"找不到文件：{args.input}")
        return 1

    wanted = {x.strip() for x in args.instruments.split(",") if x.strip()}
    if args.no_melody:
        wanted.discard("melody")
    parts = {k: (k in wanted) for k in ("melody", "piano", "bass", "drums", "strings")}
    if not any(parts.values()):
        print("没有选择任何乐器")
        return 1

    kind = importer.file_kind(args.input)
    try:
        if kind == "jianpu":
            with open(args.input, encoding="utf-8-sig") as f:
                text = f.read()
            gen_cb = progress
        else:
            def imp_cb(f: float, m: str) -> None:
                progress(f * 0.35, m)

            imp = importer.import_file(args.input, mode=args.omr_mode,
                                       pages=args.pages, progress=imp_cb)
            print(imp.summary, flush=True)
            text = imp.text

            def gen_cb(f: float, m: str) -> None:
                progress(0.35 + f * 0.65, m)
    except ValueError as e:
        print(f"输入有误：{e}")
        return 1
    except RuntimeError as e:
        print(f"识谱失败：{e}")
        return 2

    out = args.out or os.path.join("out", os.path.splitext(os.path.basename(args.input))[0])

    try:
        res = pipeline.generate(text, out_prefix=out, style=args.style, seed=args.seed,
                                tempo=args.tempo, want_mp3=not args.no_mp3,
                                keep_stems=args.stems, want_analysis=args.analyze,
                                parts=parts, texture=args.texture,
                                bass_mode=args.bass_mode, drum_mode=args.drum_mode,
                                improv=args.improv, intro=args.intro,
                                follow_repeats=not args.no_repeats,
                                source_path=args.input, progress=gen_cb)
    except ValueError as e:
        print(f"输入有误：{e}")
        return 1
    except RuntimeError as e:
        print(f"渲染失败：{e}")
        return 2

    doc = res.doc
    fills_n = len(doc["arrange"].get("fills", []))
    mode_zh = "小调" if doc["score"].get("mode") == "minor" else "大调"
    print(f"  小节 {doc['score']['bars']}（{doc['score']['key']} {mode_zh}）｜"
          f"加花 {fills_n} 处｜和弦 {' '.join(c['symbol'] for c in doc['harmony']['chords'])}")
    print(f"  时长 {doc['render']['seconds']}s｜{res.wav}")
    if res.mp3:
        print(f"  {res.mp3}")
    if res.report_text:
        print()
        print(res.report_text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
