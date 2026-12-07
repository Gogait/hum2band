# hum2band 项目架构、使用说明与 Agent 交接手册

> 更新日期：2026-12-06　｜　项目根目录：仓库根目录
> 本文档面向**人类使用者**与**接手继续开发的 AI Agent**。新 Agent 接手前请通读本手册，特别是 **§1 四大铁律**、**§6 已踩深坑清单** 与 **§7 必跑回归验证**。

---

## 一、项目定位与四大开发铁律

**一句话定位**：全离线中文简谱 / 五线谱 → 可视化原谱与歌词校对 → 智能配和弦与即兴伴奏编排 → 出版级伴奏谱预览/下载（简谱 & 五线谱）+ 真采样成品音频（MP3/WAV/MIDI）。

### 新 Agent 必须遵守的四大铁律

1. **旋律零改动铁律**：伴奏生成、重配和弦、换变奏种子只动伴奏层，绝不允许改动用户在 `① 原谱编辑器` 中确认的任何一个主旋律音符、时值、记号或对齐歌词（由 `jianpu.melody_fingerprint()` 在 `gui.py` 中强制断言校验）。
2. **全离线、自包含、零外部依赖**：
   - 主程序运行在内置 `python311\python.exe`（**纯标准库 + numpy，没有 Pillow/PIL、没有 PyQt**），不 import、不引用项目目录之外的任何代码。
   - 识谱子进程运行在内置 `.venv-omr\Scripts\python.exe`（`portable.py` 负责目录整体搬迁后自动修复 `pyvenv.cfg`）。
3. **多类型简谱零回退原则**：本工具服务于**所有类型**的简谱（拍照纸质谱、曲中变拍谱、高清印刷密集十六分谱、多段歌词反复谱等）。优化某一种谱型时，**绝不允许破坏另一类谱型的准确率**；新增或修改识别逻辑后必须同时回归测试不同风格样谱。
4. **试听与成品走唯一渲染链**：`pipeline.render_song_wav()` 是试听与成品导出的唯一音频渲染入口（钢琴走 `sfizz` + Salamander 真实采样，贝斯/鼓/弦乐走 `FluidSynth` + GeneralUserGS），确保所听即所得。

---

## 二、快速使用指南

### 1. 图形界面（推荐）
- 双击根目录 **`界面.cmd`** 启动（依次尝试 `python311\python.exe`、`.venv\Scripts\python.exe`、系统 Python 3.11，日志写入 `out\界面日志.txt`）。
- 标准工作流：
  1. **上传或新建曲谱**：点击顶部 `上传乐谱(图/PDF/XML)…`（支持 PNG/JPG/PDF/MusicXML/MXL/MIDI/简谱 `.txt` 及 `.123/.abc/.jcx/.jly`），顶部下拉框默认选 **`自动择优(推荐)`**（也可手动切换 `简谱-拍照/变拍`、`简谱-印刷/密集`、`五线谱(homr)`、`五线谱/PDF(Dolce)`）。
  2. **① 原谱编辑器（纯简谱·无伴奏）**：核对识谱结果、对照原图、仅听原谱；点选任意音符改音高/时值/延音/连音/反复线；点选下方歌词槽位改字，少量错位可直接用 **`←左移本节` / `右移本节→` / `←左移全曲` / `右移全曲→` / `整节歌词…`** 纠偏（支持 `Ctrl+Z` 撤销），无需重新识谱抽卡。
  3. **② 伴奏编辑器（锁原谱·改伴奏）**：点击 `✨ 确认原谱 → 生成 / 重新生成伴奏` 进入。可单改任意小节和弦或左手伴奏音符，勾选/取消 **`执行反复`** 控制是否按 `|:` `:|` `[1.` `[2.` 反复演奏；点击 **`👁 预览/下载伴奏谱(简谱/五线谱)`** 打开非模态预览窗，支持在 **`简谱伴奏谱` / `五线谱伴奏谱` / `简谱+五线谱混排`** 间一键切换，并支持修改器改动后自动刷新，满意后下载 **PDF / 高清 PNG / SVG / MusicXML**。
  4. **右侧编排与生成**：调整风格、织体、贝斯、鼓型、即兴强度、开口定音前奏与 `执行反复记号` 开关，点 **`生成音频`** 输出 `.wav` / `.mp3` / `.h2b.json` 与自检报告，或点 **`导出 MIDI`**。

### 2. 命令行 / 拖拽模式
- 把任意支持的乐谱文件直接拖到 **`hum2band.cmd`** 上即可自动生成到 `out\`。
- 或手动执行：
  ```powershell
  # 内置 Python 未下载时，把 python311\python.exe 换成你的 python / py -3.11
  .\python311\python.exe -E -s src\cli.py examples\小星星.txt -o out\小星星 --analyze
  ```

---

## 三、目录结构与核心模块地图

```text
hum2band/
├── 界面.cmd                 # 启动 tkinter GUI
├── hum2band.cmd             # 拖拽/命令行一键生成伴奏
├── README.md                # 使用说明
├── PROJECT_GUIDE.md         # 本架构与开发手册
├── scripts/setup_assets.ps1 # 一键下载大体积资源与识谱环境
├── examples/                # 内置示例简谱（小星星、茉莉花、生日快乐、送别）
├── out/                     # 默认成品输出目录（运行时自动创建）
├── python311/               # 可选：便携 Python 3.11（未内置时可用系统 Python）
├── .venv-omr/               # 可选：识谱虚拟环境（由 setup 脚本创建）
├── vendor/
│   ├── bin/ffmpeg.exe       # WAV → MP3 转码
│   ├── dolce/               # GitHub 开源 Dolce (MIT) Rust+ONNX 引擎 + Bravura 音乐字体
│   ├── sfizz/               # SFZ 采样渲染器
│   ├── instruments/         # Salamander Grand Piano V3 采样库
│   ├── fluidsynth/          # GM 音源渲染器
│   └── soundfonts/          # GeneralUserGS.sf2
└── src/                     # 全部 Python 源码（共 17 个模块）
```

### `src/` 全部模块职责速查

| 模块 | 行数 | 职责与核心接口 |
|---|---:|---|
| [jianpu.py](src/jianpu.py) | ~1260 | **核心数据模型与文本语法**：`Note`（含多段对齐歌词 `lyrics: dict[int, str]`、连音/延长/跳音/重音/三连音/倚音/力度）、`Score`（含 `bar_spans`、`bar_styles`、`endings`）、`parse()` / `dumps()`（支持 `@w1`/`@w2` 按小节逐音对齐歌词）、`melody_fingerprint()`、`shift_lyrics()`、`apply_bar_lyrics()`、`expand_repeats()`（展开反复记号与 1./2. 房子）。 |
| [importer.py](src/importer.py) | ~1070 | **统一多格式导入 & 双引擎 OMR 调度**：`import_file()` 统一导入 txt / MusicXML / MXL / MIDI / PDF / 图片 / Dolce 文本格式；`import_musicxml()` 完整保留多段 `<lyric>`、`<slur>`、`<repeat>`、`<ending>`、`<fermata>`；`_score_jianpu_candidate()` 实现**双引擎客观打分择优**（`auto` 模式下同时跑 CV 精分割与 Dolce 简谱并择优）。 |
| [jianpu_ocr.py](src/jianpu_ocr.py) | ~1520 | **CV 精分割简谱 OCR（运行在 `.venv-omr`）**：PDF 拆页（`--pdf-pages`）、五线谱/简谱判别（`--detect-type`）、快速页眉提取（`--header-only`）、拍照/变拍简谱精分割（`--ocr-jianpu`），擅长曲中 `2/4↔4/4` 变拍、高音点、长休止、连续同音延音弧与按 X 坐标逐音对齐多段歌词。 |
| [dolce_bridge.py](src/dolce_bridge.py) | ~420 | **Dolce 离线引擎桥接层**：封装 `vendor/dolce/dolce.exe` 做高密度简谱/五线谱 OMR（`omr_to_musicxml`）、多格式转换（`convert_to_musicxml`）、以及出版级完整伴奏谱排版预览与导出（`score_to_123`、`render_preview_pages`、`export_publication`）。内置 `_dolce_octave_for_key()` 精准校准八度。 |
| [musicxml_merge.py](src/musicxml_merge.py) | ~118 | 合并多页 `homr` 产出的多个 MusicXML 文件。 |
| [arrange.py](src/arrange.py) | ~1280 | **配和弦与多轨总装**：大/小调判别、Viterbi 动态规划配和弦（结合对齐歌词句尾标点辅助终止式 `_lyric_hints`）、多轨编排 `build_song()`、纯原谱播放 `build_score_only()`、抽取可编辑/可制谱左手伴奏 `extract_piano_score_notes()`。 |
| [patterns.py](src/patterns.py) | ~688 | **织体模板库**：流水分解、古风空灵、柱式、半分解、分解、贝斯与鼓组节奏型、声部连接与 humanize。 |
| [improvise.py](src/improvise.py) | ~493 | **即兴加花引擎**：检测旋律空隙点（长音/休止/句尾），按规则打分采样生成琶音/经过音/回声加花，避免与旋律抢拍。 |
| [events.py](src/events.py) | ~156 | 多轨 MIDI 事件模型（`Event`、`CCEvent`、`Track`、`Song`）与标准 SMF Format 1 写入（`write_smf`）。 |
| [pipeline.py](src/pipeline.py) | ~258 | **唯一音频渲染管线**：`render_song_wav()` 与 `generate()`（支持 `follow_repeats` 开关），供 GUI 试听、成品渲染与 CLI 共用。 |
| [render.py](src/render.py) | ~241 | 调用 `sfizz_render.exe`（钢琴）、`fluidsynth.exe`（乐队）、numpy 混音归一化与 `ffmpeg.exe` 转 MP3。 |
| [preview.py](src/preview.py) | ~290 | 实时试听与缓存管理（`AudioPreview` 带哈希缓存秒开跳播 + `MidiPreview` 单音即时反馈）。 |
| [analyze.py](src/analyze.py) | ~399 | 成品客观自检（响度、削波、节拍对齐、和声契合度、即兴冲突检测）。 |
| [notation.py](src/notation.py) | ~2000 | **tkinter Canvas 交互式谱面渲染**：自绘简谱与五线谱双视图、矢量谱号/符杠/圆滑线/跨小节延音弧/反复线/跳房子、多段可点击对齐歌词（自动避让防重叠）与平滑播放游标。 |
| [gui.py](src/gui.py) | ~5080 | **主图形界面**：`① 原谱编辑器`（含手打连输、专业符号、歌词速改/左右移纠偏）、`② 伴奏编辑器`（锁原谱改伴奏、执行反复开关、`👁 预览/下载伴奏谱` 非模态多页预览窗）、`③ 简谱源码` 与右侧编排/自检面板。 |
| [cli.py](src/cli.py) | ~127 | 命令行入口，支持直接传入图片/PDF/XML/MIDI/简谱。 |
| [portable.py](src/portable.py) | ~92 | 自动修复 `.venv-omr\pyvenv.cfg` 指向当前目录的 `python311`，确保绿色免安装搬迁。 |

---

## 四、核心数据流与中间格式

```mermaid
flowchart LR
    A["输入：图片/PDF/MusicXML/MIDI/简谱"] --> B["importer.py\n(双引擎自动择优 / 专用模式)"]
    B --> C["jianpu.Score\n(唯一乐谱 IR：音符+小节线+反复+对齐歌词)"]
    C <--> D["gui.py + notation.py\n(①原谱/歌词修改器 & ②伴奏修改器)"]
    C --> E["arrange.py + patterns.py + improvise.py\n(配和弦 + 反复展开 + 即兴伴奏)"]
    E --> F["events.Song\n(多轨 MIDI 事件)"]
    F --> G["pipeline.py + render.py\n(sfizz + FluidSynth → WAV/MP3/MIDI)"]
    C & E --> H["dolce_bridge.py\n(Bravura 预览 & 下载 PDF/PNG/SVG/XML)"]
```

### 简谱文本扩展语法（`jianpu.py`）
- 头部元信息：`@title`、`@tempo`、`@meter`、`@key`、`@octave`、`@chords`、`@lh_shift`、`@lh_bars`
- 曲中记号：`[M:2/4]` 变拍、`[D:mf]` 力度、`[1.` / `[2.` 跳房子、`|:` / `:|` / `:||:` / `||` 反复与双纵线
- 音符修饰：`#`/`b` 升降、`'`/`, ` 高低八度点、`_`/`__` 减时线、`.` 附点、`-` 延音线、`~` 同音连音、`(...)` 圆滑线、`^` 延长号、`!` 跳音、`>` 重音、`3(...)` 三连音、`{5}` 倚音
- **逐音对齐多段歌词**：紧跟在每一行主旋律下方，用 `@w1`、`@w2` 按 `|` 分小节、空格分音符，`/` 表示无字/拖腔：
  ```text
  1_. 6,__ 1_. 2__ 3_ (3__ 2__) 3 | 2__ 3__ 5__ 5__ (3__ 2__) 1_ 2- |
  @w1 春 风 又 绿 / 江 南 岸， | 杨 柳 依 依 / 绿 水 边， |
  @w2 春 风 又 绿 / 江 南 岸， | 桃 花 依 旧 / 笑 春 风， |
  ```

---

## 五、多引擎识谱体系与演进路线（防卡死架构）

当前 `importer.py` 对简谱采用**可插拔多引擎架构**，顶部下拉框提供 5 种模式：

| 模式 | 底层引擎 | 最适用场景 |
|---|---|---|
| **`自动择优(推荐)`** (`auto`) | 同时跑 `CV精分割` + `Dolce`，由 `_score_jianpu_candidate()` 客观评分自动选优 | 日常默认，兼顾拍照变拍谱与高清密集印刷谱 |
| **`简谱-拍照/变拍`** (`jianpu_cv`) | `src/jianpu_ocr.py`（OpenCV + RapidOCR PP-OCRv6） | 拍照纸质书、轻微弯曲/阴影、曲中 `2/4↔4/4` 变拍、高音点、长休止、连续跨小节延音 |
| **`简谱-印刷/密集`** (`jianpu_dolce`) | `vendor/dolce/dolce.exe`（Rust + ONNX）+ RapidOCR 页眉融合 | 高清电子谱/截图、密集十六分音符、双减时线下低音点、反复跳房子、多段歌词 |
| **`五线谱(homr)`** (`staff`) | `.venv-omr` 内置 `homr` | 标准五线谱图片 / 扫描 PDF |
| **`五线谱/PDF(Dolce)`** (`dolce`) | `vendor/dolce/dolce.exe --kind=auto` | 矢量 PDF、五线谱/简谱混排 |

### 后续如何突破传统 OMR 上限
1. **核心差异**：纯 OMR 工具的终点只是“图→音符”，一旦识别错 5% 就没法用；而 `hum2band` 的核心壁垒是「**旋律保真即兴伴奏 + 可视化快速修改器 + 出版级伴奏谱**」，OMR 只是入口适配器之一。
2. **下一步识谱升级（第 3 引擎插件）**：在 `importer.py` 中可直接新增 **VLM（多模态大模型）引擎**（支持云端 API 如 Gemini / Qwen-VL，或本地 6–8GB 显存 Ollama 跑 Qwen2.5-VL / Qwen3-VL）：
   - 既可作为手写谱/脏拍照谱的独立模式，也可做**混合精修**：先用 CV/Dolce 秒出初稿，仅把节拍校验报错的小节裁图送 VLM 精修，速度、成本和准确率三赢。
3. **哼唱输入（v2 路线）**：接入 YIN / Basic Pitch 音高跟踪直接产出 `jianpu.Score`，彻底绕开视觉识谱，复用全部编曲、修改器、预览与渲染能力。

---

## 六、已踩深坑清单（新 Agent 修改代码前必读！）

1. **Dolce 八度基准陷阱（极易引入“整曲掉八度”Bug）**：
   - 实测 Dolce `.123` / MusicXML 引擎中：**`bB / B` 调的无点 `1` 在第 3 八度（`Bb3=58 / B3=59`），其余调（`C..A`）在第 4 八度（`C4=60..A4=69`）**。
   - **规矩**：`dolce_bridge.py` 导出左手伴奏 `V:2` 以及 `staff / musicxml` 视图右手时，**必须**用 `_dolce_octave_for_key(key)` 编码；`importer.py` 从 Dolce MusicXML 导入简谱时，也必须用 `_dolce_octave_for_key(xml_key)` 计算移调差值，绝不能硬编码 `4` 或直接用 `score.octave=5`！
2. **Dolce `w:` 歌词前移陷阱**：
   - 在 Dolce `.123` 格式中，若第 1 行音乐（如纯前奏）没有紧跟 `w:` 行，Dolce 会把第 1 行和第 2 行合并后再套用第 2 行的 `w:`，导致歌词整体前移到前奏里！
   - **规矩**：凡有歌词的曲子，第 1 段在每行音乐后都必须输出 `w:`（无词行输出全 `/` 占位）。
3. **跨小节延音线（`~`）**：
   - `jianpu.parse()` 会把跨小节同音连音合并成单个长 `Note`（如 `2' - ~ | [M:2/4] 2' -` 合并成 4 拍）。
   - **规矩**：`notation.py`（`_bar_notes_with_ties`）和 `dolce_bridge.py`（`carry_notes`）在遍历每个小节时，都必须检查并补画从上一小节延音跨入本小节的续段与连音弧，否则后一小节会变成空白或 `0 0`。
4. **拍照谱减时线提取（`jianpu_ocr.py`）**：
   - 绝不能用全行 Y 投影切分减时线（拍照谱轻微弯曲会导致单行投影变高而被整行丢弃）。
   - 绝不能把 4px 厚的抗锯齿单横线拆成双横线（仅 `uh >= max(6, int(bar_h * 0.22))` 才拆双线），且音符中心匹配容差保持 `±1px`，否则「前八后十六」左侧八分会被误加一条横线导致全曲多处 `3.75 拍`。
5. **连续同音延音弧（`jianpu_ocr.py`）**：
   - 多条相连的同音延音弧（如 `1'- 1'- | 1'- 1'-`）在连通域里会连成 1 条宽弧覆盖 3～4 个同音，必须全部记为连续延音 `~` 而非圆滑线 `(...)`；圆滑线起首两同音（如 `3' 3'_ 2'__ 3'__`）也应附着起音延音 `~`。
6. **主程序环境不安装 Pillow（PIL）**：
   - GUI 预览图只用 Tk 原生 `tk.PhotoImage(file=png)`；完整伴奏谱预览缩放通过调整 Dolce `--dpi` 原生矢量重渲染实现（既零依赖又绝对锐利）。
7. **OpenCV 中文路径坑**：
   - `jianpu_ocr.py` 必须用 `np.fromfile` + `cv2.imdecode` 读图；`importer.py` 临时工作目录内一律使用纯 ASCII 文件名。
8. **RapidOCR 返回值为 NumPy 数组**：
   - 判断必须用 `if boxes is None:`，绝不能写 `boxes or []`（会抛 `ValueError: truth value of an array is ambiguous`）。
9. **画布歌词与五线谱音符防遮挡（`notation.py`）**：
   - 五线谱高音下加线可达 `4*ls + 36*z`，低音上加线可达 `bass_top - 40*z`；修改布局时务必维持安全边距并跑自动化像素重叠检测（保证 `vs_note == 0` 且 `vs_lyric == 0`）。
10. **反复展开后的试听游标映射（`gui.py`）**：
    - `follow_repeats_var` 开启时，播放音频是展开后的 `exp_score`，`_tick_cursor()` 通过 `self._preview_bar_map[exp_bar]` 映射回原谱小节号，才能在第二遍时正确跳回 `|:` 并跳过 `[1.` 房子。

---

## 七、标准回归验证命令（改代码后必跑）

```powershell
# 1. 全模块语法编译检查
.\python311\python.exe -c "
import os, py_compile
for fn in sorted(os.listdir('src')):
    if fn.endswith('.py'):
        py_compile.compile(os.path.join('src', fn), doraise=True)
print('ALL COMPILED OK')
"

# 2. 验证内置示例、反复展开、歌词读写往返、Dolce 绝对音高零偏移
.\python311\python.exe -c "
import sys, os, tempfile, xml.etree.ElementTree as ET
sys.path.insert(0, 'src')
import jianpu, arrange, dolce_bridge
STEP = {'C':0,'D':2,'E':4,'F':5,'G':7,'A':9,'B':11}
sc = jianpu.parse(open('examples/小星星.txt', encoding='utf-8').read())
assert jianpu.melody_fingerprint(sc) == jianpu.melody_fingerprint(jianpu.parse(jianpu.dumps(sc)))
h = arrange.assign_chords(sc)
song = arrange.build_song(sc, h, style='auto', seed=0, parts={'piano':True,'melody':True,'bass':False,'drums':False,'strings':False}, intro='none')
lh = arrange.extract_piano_score_notes(song, sc)
with tempfile.TemporaryDirectory() as td:
    xmlp = os.path.join(td, 't.musicxml')
    dolce_bridge.export_publication(sc, h, xmlp, fmt='musicxml', view='staff', lh_notes=lh)
    parts = ET.parse(xmlp).getroot().findall('.//part')
    def ps(el):
        return [12*(int(n.findtext('pitch/octave'))+1)+STEP[n.findtext('pitch/step')]+int(round(float(n.findtext('pitch/alter') or 0)))
                for n in el.findall('.//note') if n.find('pitch') is not None]
    assert ps(parts[0])[:6] == [n.pitches[0] for n in sc.notes if n.pitches][:6]
    assert ps(parts[1])[:4] == [p for n in lh[:4] for p in n.pitches][:4]
print('CORE REGRESSION OK')
"
```

若改动涉及识谱（`jianpu_ocr.py` / `importer.py` / `dolce_bridge.py`），必须同时用**至少两类不同简谱原图**回归（请使用自己有权使用的乐谱素材）：
- **拍照变拍谱**：确认 `auto` 选中 CV 引擎、全部 `2/4↔4/4` 变拍与跨小节/同音延音线完好、小节时值零警告。
- **高清密集多段歌词谱**：确认 `auto` 选中 Dolce 引擎、密集十六分无误、反复展开正确、多段歌词逐音对齐。
