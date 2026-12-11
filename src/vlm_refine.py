"""单小节裁图混合精修引擎（支持 VLM 多模态大模型 + CV 精分割 + Dolce 离线交叉重识）

纯 Python 3.11 标准库实现（零 Pillow / 零第三方网络库依赖）：
  - 裁图：优先用内置 vendor/bin/ffmpeg.exe，不可用时回退 .venv-omr OpenCV；
  - VLM 精修：支持本地 Ollama（如 qwen2.5vl / qwen3-vl）、OpenAI 兼容接口（通义千问 DashScope / OpenAI / 硅基流动等）与 Gemini REST API；
  - 离线精修：内置 CV 2x 放大单节精分割 与 Dolce 离线单节重识，无网/未配 Key 时同样开箱即用。
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field

import dolce_bridge
import jianpu
import portable
import render

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT_DIR = os.path.join(ROOT, "out")
VLM_CONFIG_PATH = os.path.join(OUT_DIR, "vlm_config.json")

DEFAULT_VLM_CONFIG = {
    "enabled": False,
    "provider": "ollama",  # "ollama" | "openai" | "gemini"
    "endpoint": "http://localhost:11434/api/chat",
    "model": "qwen2.5vl:7b",
    "api_key": "",
    "timeout": 45,
}

VLM_PRESETS = {
    "本地 Ollama (qwen2.5vl)": {
        "provider": "ollama",
        "endpoint": "http://localhost:11434/api/chat",
        "model": "qwen2.5vl:7b",
    },
    "通义千问 Qwen-VL (DashScope)": {
        "provider": "openai",
        "endpoint": "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        "model": "qwen-vl-max",
    },
    "Google Gemini": {
        "provider": "gemini",
        "endpoint": "https://generativelanguage.googleapis.com/v1beta",
        "model": "gemini-2.5-flash",
    },
    "OpenAI 兼容接口": {
        "provider": "openai",
        "endpoint": "https://api.openai.com/v1/chat/completions",
        "model": "gpt-4o",
    },
}


@dataclass
class BarRefineResult:
    tokens: str
    lyrics: list[str] = field(default_factory=list)
    beats: float = 0.0
    expected_beats: float = 4.0
    engine: str = ""
    raw_reply: str = ""
    warnings: list[str] = field(default_factory=list)


def load_vlm_config() -> dict:
    cfg = dict(DEFAULT_VLM_CONFIG)
    if os.path.exists(VLM_CONFIG_PATH):
        try:
            with open(VLM_CONFIG_PATH, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cfg.update(data)
        except Exception:
            pass
    return cfg


def save_vlm_config(cfg: dict) -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    merged = dict(DEFAULT_VLM_CONFIG)
    merged.update(cfg)
    with open(VLM_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)


def vlm_ready(cfg: dict | None = None) -> bool:
    c = cfg or load_vlm_config()
    if not c.get("enabled"):
        return False
    prov = str(c.get("provider") or "ollama").lower()
    if prov == "ollama":
        return bool(c.get("endpoint") and c.get("model"))
    return bool(c.get("endpoint") and c.get("model") and str(c.get("api_key") or "").strip())


def _subproc_kw() -> dict:
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}


def crop_image_box(src_path: str, box: tuple[int, int, int, int], out_png: str) -> str:
    """将原图按 (x0, y0, x1, y1) 裁剪并保存为 PNG（零 Pillow 依赖）。"""
    if not os.path.exists(src_path):
        raise FileNotFoundError(f"找不到原图文件：{src_path}")
    x0, y0, x1, y1 = [int(round(v)) for v in box]
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    w = max(12, x1 - x0)
    h = max(12, y1 - y0)
    x0 = max(0, x0)
    y0 = max(0, y0)

    # 优先使用内置 ffmpeg 裁切，速度极快（<0.1s）且兼容中文路径与各种图片格式
    if render.FFMPEG.exists():
        cmd = [
            str(render.FFMPEG), "-y", "-i", src_path,
            "-vf", f"crop={w}:{h}:{x0}:{y0}",
            out_png,
        ]
        r = subprocess.run(cmd, capture_output=True, timeout=20, **_subproc_kw())
        if r.returncode == 0 and os.path.exists(out_png) and os.path.getsize(out_png) > 64:
            return out_png

    # 备选：调用 .venv-omr 内置 OpenCV
    omr_py = portable.omr_python(ROOT)
    if os.path.exists(omr_py):
        code = (
            "import sys, cv2, numpy as np\n"
            "src, dst = sys.argv[1], sys.argv[2]\n"
            "x0, y0, w, h = map(int, sys.argv[3:7])\n"
            "buf = np.fromfile(src, dtype=np.uint8)\n"
            "img = cv2.imdecode(buf, cv2.IMREAD_COLOR)\n"
            "H, W = img.shape[:2]\n"
            "x0, y0 = max(0, min(W-2, x0)), max(0, min(H-2, y0))\n"
            "x1, y1 = min(W, x0 + w), min(H, y0 + h)\n"
            "crop = img[y0:y1, x0:x1]\n"
            "ok, enc = cv2.imencode('.png', crop)\n"
            "enc.tofile(dst)\n"
        )
        r = subprocess.run(
            [omr_py, "-c", code, src_path, out_png, str(x0), str(y0), str(w), str(h)],
            capture_output=True, timeout=25, **_subproc_kw(),
        )
        if r.returncode == 0 and os.path.exists(out_png):
            return out_png

    raise RuntimeError("裁图失败：未找到内置 ffmpeg 或 .venv-omr OpenCV。")


def _measure_beats(tokens: str, meter: tuple[int, int], key: str, octave: int) -> tuple[float, int]:
    """用 jianpu.parse 校验单小节记号串的总拍数与音符数。"""
    t = (tokens or "").strip()
    if not t:
        return 0.0, 0
    probe = jianpu.parse(f"@key {key}\n@octave {octave}\n@meter {meter[0]}/{meter[1]}\n{t}\n")
    tot = round(sum(float(n.dur) for n in probe.notes), 4)
    return tot, len(probe.notes)


def _extract_json_payload(raw: str) -> dict:
    s = (raw or "").strip()
    # 剥离 ```json ... ``` 代码块
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.S)
    if m:
        s = m.group(1)
    else:
        m2 = re.search(r"\{.*\}", s, re.S)
        if m2:
            s = m2.group(0)
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    # 回退：把首行像简谱记号的内容抽出来
    for ln in (raw or "").splitlines():
        cand = ln.strip().strip("`").strip("|").strip()
        if cand and any(ch in "01234567" for ch in cand):
            return {"tokens": cand, "lyrics": []}
    return {"tokens": "", "lyrics": []}


def _vlm_prompt(meter: tuple[int, int], key: str, prev_tokens: str = "", next_tokens: str = "") -> str:
    exp_bl = meter[0] * 4.0 / max(meter[1], 1)
    ctx = ""
    if prev_tokens:
        ctx += f"\n- 前一小节参考：{prev_tokens}"
    if next_tokens:
        ctx += f"\n- 后一小节参考：{next_tokens}"
    return (
        "你是专业中国简谱（数字简谱）光学识谱专家。请精确识别这张裁剪图片中的【单个小节】简谱音符与下方歌词。\n"
        f"- 调号：1={key}，拍号：{meter[0]}/{meter[1]}（本小节标准总时值 = {exp_bl:g} 拍）。{ctx}\n"
        "- 输出必须严格遵守 hum2band 简谱记法：\n"
        "  * 音级：1 2 3 4 5 6 7，休止：0；升号写 #4、降号写 b7，还原记号 ♮ 直接写自然音（如 ♮4 写 4，切勿把 ♯/♭/♮ 拆成单独音符 1/4/6）；高八度点：'（高两八度 ''），低八度点：,（低两八度 ,,）\n"
        "  * 时值：无记号=四分(1拍)；-=二分(2拍)，--=3拍，---=全音符(4拍)；_=八分(0.5拍)，__=十六分(0.25拍)，___=三十二分(0.125拍)，____=六十四分(0.0625拍)；.=附点（如 1.=1.5拍，1_.=0.75拍，1__.=0.375拍）\n"
        "  * 同音延音弧用 ~ 连接（如 5~ 5_），圆滑线用 (...) 包裹，三连音用 3(...)，延长号用 ^\n"
        "  * 不要输出小节线 `|`，音符间用单个空格分隔，务必反复核对减时线条数与附点，使本小节总拍数严格等于拍号。\n"
        "请只返回一个 JSON 对象，格式如下（不要多余解释）：\n"
        '{"tokens": "1_ 2_ 3 5_", "lyrics": ["第一段逐字空格分隔，拖腔用 /"]}'
    )


def refine_bar_with_vlm(crop_png: str, meter: tuple[int, int], key: str = "C",
                        octave: int = 5, prev_tokens: str = "", next_tokens: str = "",
                        cfg: dict | None = None) -> BarRefineResult:
    """调用已配置的 VLM（本地 Ollama / OpenAI 兼容 / Gemini）精修单小节裁图。"""
    c = dict(load_vlm_config())
    if cfg:
        c.update(cfg)
    provider = str(c.get("provider") or "ollama").lower()
    endpoint = str(c.get("endpoint") or "").strip()
    model = str(c.get("model") or "").strip()
    api_key = str(c.get("api_key") or "").strip()
    timeout = max(10, int(c.get("timeout") or 45))
    exp_bl = meter[0] * 4.0 / max(meter[1], 1)

    if not endpoint or not model:
        raise RuntimeError("尚未配置 VLM 接口地址或模型名称。")

    with open(crop_png, "rb") as f:
        img_b64 = base64.b64encode(f.read()).decode("ascii")
    prompt = _vlm_prompt(meter, key, prev_tokens=prev_tokens, next_tokens=next_tokens)

    headers = {"Content-Type": "application/json"}
    url = endpoint

    if provider == "ollama":
        body = {
            "model": model,
            "stream": False,
            "messages": [
                {"role": "user", "content": prompt, "images": [img_b64]},
            ],
            "options": {"temperature": 0.1},
        }
    elif provider == "gemini":
        if not api_key:
            raise RuntimeError("请先在 VLM 设置中填写 Gemini API Key。")
        base = endpoint.rstrip("/")
        if ":generateContent" not in base:
            url = f"{base}/models/{model}:generateContent"
        headers["x-goog-api-key"] = api_key
        body = {
            "contents": [{
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": "image/png", "data": img_b64}},
                ]
            }],
            "generationConfig": {"temperature": 0.1},
        }
    else:
        # OpenAI 兼容（含 DashScope Qwen-VL、OpenAI、SiliconFlow 等）
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        body = {
            "model": model,
            "temperature": 0.1,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img_b64}"}},
                ],
            }],
        }

    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"VLM 接口返回 HTTP {e.code}：{detail}") from e
    except Exception as e:
        raise RuntimeError(f"无法连接 VLM 接口（{endpoint}）：{e}") from e

    raw_text = ""
    if provider == "ollama":
        raw_text = str(((resp_data.get("message") or {}).get("content")) or "")
    elif provider == "gemini":
        cands = resp_data.get("candidates") or []
        if cands:
            parts = ((cands[0].get("content") or {}).get("parts")) or []
            raw_text = "".join(str(p.get("text") or "") for p in parts)
    else:
        choices = resp_data.get("choices") or []
        if choices:
            content = (choices[0].get("message") or {}).get("content")
            if isinstance(content, list):
                raw_text = "".join(
                    str(b.get("text") or "") if isinstance(b, dict) else str(b)
                    for b in content
                )
            else:
                raw_text = str(content or "")

    parsed = _extract_json_payload(raw_text)
    toks = str(parsed.get("tokens") or "").replace("|", " ").strip()
    lyrs_raw = parsed.get("lyrics") or []
    if isinstance(lyrs_raw, str):
        lyrs = [lyrs_raw.strip()] if lyrs_raw.strip() else []
    else:
        lyrs = [str(x).strip() for x in lyrs_raw if str(x).strip()]

    beats, _cnt = _measure_beats(toks, meter, key, octave)
    return BarRefineResult(
        tokens=toks, lyrics=lyrs, beats=beats, expected_beats=exp_bl,
        engine=f"VLM ({model})", raw_reply=raw_text,
    )


def refine_bar_with_cv(crop_png: str, meter: tuple[int, int], key: str = "C",
                       octave: int = 5) -> BarRefineResult:
    """用内置 CV 2x 放大单小节精分割重识裁剪区域（完全离线）。"""
    omr_py = portable.omr_python(ROOT)
    ocr_script = os.path.join(HERE, "jianpu_ocr.py")
    if not os.path.exists(omr_py):
        raise RuntimeError("未找到内置识谱环境 .venv-omr。")
    exp_bl = meter[0] * 4.0 / max(meter[1], 1)
    r = subprocess.run(
        [omr_py, ocr_script, "--ocr-bar-crop", crop_png, "--meter", f"{meter[0]}/{meter[1]}"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=90, **_subproc_kw(),
    )
    if r.returncode != 0:
        raise RuntimeError(f"CV 单节重识失败：{(r.stderr or r.stdout or '').strip()[-260:]}")
    lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    data = json.loads(lines[-1]) if lines else {}
    toks = str(data.get("tokens") or "").strip()
    lyrs = [str(x).strip() for x in (data.get("lyrics") or []) if str(x).strip()]
    beats, _cnt = _measure_beats(toks, meter, key, octave)
    return BarRefineResult(
        tokens=toks, lyrics=lyrs, beats=beats, expected_beats=exp_bl,
        engine="CV 精分割(2x)", warnings=list(data.get("warnings") or []),
    )


def refine_bar_with_dolce(crop_png: str, meter: tuple[int, int], key: str = "C",
                          octave: int = 5) -> BarRefineResult:
    """用内置 Dolce 引擎单小节离线重识裁剪区域。"""
    import importer

    if not dolce_bridge.available():
        raise RuntimeError("未找到内置 Dolce 引擎。")
    exp_bl = meter[0] * 4.0 / max(meter[1], 1)
    td = tempfile.mkdtemp(prefix="h2b_dcrop_")
    try:
        # 用纯 ASCII 文件名并做白边留白，防止 Dolce 裁切贴边漏字
        src_ascii = os.path.join(td, "bar.png")
        if render.FFMPEG.exists():
            subprocess.run(
                [str(render.FFMPEG), "-y", "-i", crop_png,
                 "-vf", "scale=iw*2:ih*2:flags=lanczos,pad=iw+64:ih+64:32:32:white",
                 src_ascii],
                capture_output=True, timeout=20, **_subproc_kw(),
            )
        if not os.path.exists(src_ascii):
            shutil.copy2(crop_png, src_ascii)
        out_xml = os.path.join(td, "bar.musicxml")
        dolce_bridge.omr_to_musicxml(src_ascii, out_xml, kind="jianpu")
        imp = importer.import_musicxml(
            out_xml, title_override="bar", key_override=key,
            meter_override=meter, is_jianpu_omr=True,
        )
        sc = imp.score
        toks_list: list[str] = []
        for n in sorted((m for m in sc.notes if m.voice != "LH"), key=lambda m: (m.start, m.dur)):
            base = "0" if not n.pitches else jianpu.midi_to_token(n.pitches[0], sc.key, sc.octave)
            for _d, piece in jianpu._format_token(base, n.dur):
                toks_list.append(piece)
        toks = " ".join(toks_list).strip()
        lyrs = []
        for v in jianpu.verse_numbers(sc):
            seg = jianpu.format_bar_lyrics(sc, 0, v)
            if seg:
                lyrs.append(seg)
        beats, _cnt = _measure_beats(toks, meter, key, octave)
        return BarRefineResult(
            tokens=toks, lyrics=lyrs, beats=beats, expected_beats=exp_bl,
            engine="Dolce 单节",
        )
    finally:
        shutil.rmtree(td, ignore_errors=True)


def refine_bar_region(image_path: str, box: tuple[int, int, int, int],
                      meter: tuple[int, int], key: str = "C", octave: int = 5,
                      engine: str = "auto",
                      prev_tokens: str = "", next_tokens: str = "") -> BarRefineResult:
    """单小节混合精修总入口：裁图后按所选引擎（auto / vlm / cv / dolce）识别并打分择优。"""
    td = tempfile.mkdtemp(prefix="h2b_ref_")
    try:
        crop_png = os.path.join(td, "crop.png")
        crop_image_box(image_path, box, crop_png)

        if engine == "vlm":
            return refine_bar_with_vlm(
                crop_png, meter, key=key, octave=octave,
                prev_tokens=prev_tokens, next_tokens=next_tokens,
            )
        if engine == "cv":
            return refine_bar_with_cv(crop_png, meter, key=key, octave=octave)
        if engine == "dolce":
            return refine_bar_with_dolce(crop_png, meter, key=key, octave=octave)

        # auto 混合精修：若已启用 VLM，优先调用 VLM；否则双离线引擎交叉重识按节拍严密度择优！
        cfg = load_vlm_config()
        if vlm_ready(cfg):
            try:
                res_v = refine_bar_with_vlm(
                    crop_png, meter, key=key, octave=octave,
                    prev_tokens=prev_tokens, next_tokens=next_tokens, cfg=cfg,
                )
                if res_v.tokens:
                    return res_v
            except Exception as e:
                vlm_err = str(e)
            else:
                vlm_err = "VLM 未返回有效音符"
        else:
            vlm_err = ""

        cands: list[BarRefineResult] = []
        errs: list[str] = []
        for fn in (refine_bar_with_cv, refine_bar_with_dolce):
            try:
                r = fn(crop_png, meter, key=key, octave=octave)
                if r.tokens:
                    cands.append(r)
            except Exception as e:
                errs.append(str(e))
        if not cands:
            raise RuntimeError(f"单节重识未识别出音符：{'；'.join(([vlm_err] if vlm_err else []) + errs)}")

        exp_bl = meter[0] * 4.0 / max(meter[1], 1)
        # 节拍偏差最小者胜；若 CV 与 Dolce 同为满拍（偏差 <= 0.05），优先选 CV（直接读取高低音点像素，不依赖页眉调号）
        best = min(
            cands,
            key=lambda c: (
                round(abs(c.beats - exp_bl), 3),
                0 if "CV" in c.engine else 1,
                0 if c.lyrics else 1,
            ),
        )
        if vlm_err:
            best.warnings.append(f"VLM 不可用已自动回退离线引擎：{vlm_err}")
        return best
    finally:
        shutil.rmtree(td, ignore_errors=True)
