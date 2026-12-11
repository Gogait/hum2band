# hum2band 项目架构、使用说明与 Agent 交接手册

> 更新日期：2026-12-07　｜　项目根目录：仓库根目录（克隆后的 `hum2band/`）
> 本文档面向**人类使用者**与**接手继续开发的 AI Agent**。新 Agent 接手前请通读本手册，特别是 **§1 四大铁律**、**§6 已踩深坑清单** 与 **§7 必跑回归验证**。

---

## 一、项目定位与四大开发铁律

**一句话定位**：全离线中文简谱 / 五线谱 → 可视化原谱与歌词校对（含单小节框选重识 & 项目存档）→ 智能配和弦与即兴伴奏编排 → 出版级伴奏谱预览/下载（简谱 & 五线谱）+ 真采样成品音频（MP3/WAV/MIDI）。

### 新 Agent 必须遵守的四大铁律

1. **旋律零改动铁律**：伴奏生成、重配和弦、换变奏种子只动伴奏层，绝不允许改动用户在 `① 原谱编辑器` 中确认的任何一个主旋律音符、时值、记号或对齐歌词（由 `jianpu.melody_fingerprint()` 在 `gui.py` 中强制断言校验）。
2. **全离线、自包含、零外部依赖**：
   - 主程序运行在内置 `python311\python.exe`（**纯标准库 + numpy，没有 Pillow/PIL、没有 PyQt**），不 import、不引用项目目录之外的任何代码。
   - 识谱子进程运行在内置 `.venv-omr\Scripts\python.exe`（`portable.py` 负责目录整体搬迁后自动修复 `pyvenv.cfg`）。
   - VLM 多模态单节精修（`vlm_refine.py`）默认关闭，开启后优先支持本地离线 Ollama，可选云端 API，绝不影响纯离线主流程。
3. **多类型简谱零回退原则**：本工具服务于**所有类型**的简谱（拍照纸质谱、曲中变拍谱、高清印刷密集十六分谱、多段歌词反复谱等）。优化某一种谱型时，**绝不允许破坏另一类谱型的准确率**；新增或修改识别逻辑后必须同时回归测试不同风格样谱。
4. **试听与成品走唯一渲染链**：`pipeline.render_song_wav()` 是试听与成品导出的唯一音频渲染入口（钢琴走 `sfizz` + Salamander 真实采样，贝斯/鼓/弦乐走 `FluidSynth` + GeneralUserGS），确保所听即所得。

---

## 二、快速使用指南

### 1. 图形界面（推荐）
- 双击根目录 **`界面.cmd`** 启动（实际执行 `python311\python.exe -E -s src\gui.py`，日志写入 `out\界面日志.txt`）。
- 标准工作流：
  1. **上传、新建或继续项目**：
     - 点击顶部 `上传乐谱…`（支持 PNG/JPG/PDF/MusicXML/MXL/MIDI/项目 `.h2bproj`/简谱 `.txt` 及 `.123/.abc/.jcx/.jly`），顶部下拉框默认选 **`自动择优(推荐)`**（并行双引擎择优 + 跨引擎单节互救）。
     - 支持 **`新建空白`** 从零手打简谱（`手打连输` 模式下按 `0-7` 顺次录谱并自动延展小节）。
     - 支持 **`💾 保存项目` / `📂 打开项目`**（`.h2bproj` 保存完整原谱、对齐歌词、手工左手、和弦、编排参数与原图框选信息，随时中断再续）。
  2. **① 原谱编辑器（纯简谱·无伴奏）**：
     - 核对识谱结果、对照原图、仅听原谱；支持 **`↑↓←→` 方向键**在音符与多段歌词间 2D 移动、`Ctrl+Z` / `Ctrl+Y` 撤销重做。
     - 双击或按 `Enter` 原地打开微型改字框逐音改歌词，`Shift+←/→` 单字左右微调，亦支持 **`←左移本节` / `右移本节→` / `←左移全曲` / `右移全曲→` / `整节歌词…`** 批量纠偏。
     - 遇到超拍/缺拍或识谱有误的小节，点击 **`🔍重识本节`** 或对照原图中的 **`⚡ 定位下一个超/缺拍小节`**，拖拽红框单独精修并一键替换（支持 `VLM / CV 2x / Dolce` 引擎）。
  3. **② 伴奏编辑器（锁原谱·改伴奏）**：
     - 点击 `✨ 确认原谱 → 生成 / 重新生成伴奏` 进入（自动锁定原谱保护）。
     - 可单改任意小节和弦或左手伴奏音符，勾选/取消 **`执行反复`** 控制是否按 `|:` `:|` `[1.` `[2.` 反复演奏。
     - 点击 **`👁 预览/下载伴奏谱(简谱/五线谱)`** 打开非模态预览窗，支持在 **`简谱伴奏谱` / `五线谱伴奏谱` / `简谱+五线谱混排`** 间一键切换，支持修改器改动后自动刷新，满意后下载 **PDF / 高清 PNG / SVG / MusicXML**。
  4. **右侧编排与生成**：调整风格、织体、贝斯、鼓型、即兴强度、开口定音前奏与 `执行反复记号` 开关，点 **`生成音频`** 并行渲染输出 `.wav` / `.mp3` / `.h2b.json` 与自检报告，或点 **`导出 MIDI`**。

### 2. 命令行 / 拖拽模式
- 把任意支持的乐谱文件直接拖到 **`hum2band.cmd`** 上即可自动生成到 `out\`。
- 或手动执行（支持 `--omr-mode auto|jianpu_cv|jianpu_dolce|jianpu_ocr|staff|dolce` 与 `--no-repeats`）：
  ```powershell
  .\python311\python.exe -E -s src\cli.py examples\小星星.txt -o out\小星星 --analyze
  ```

---

## 三、目录结构与核心模块地图

```text
hum2band/
├── 界面.cmd                 # 启动 tkinter GUI
├── hum2band.cmd             # 拖拽/命令行一键生成伴奏
├── PROJECT_GUIDE.md         # 本交接与架构手册
├── README.md                # 产品说明与快速开始
├── examples/                # 内置示例简谱（小星星、茉莉花、生日快乐、送别）
├── projects/                # 用户保存的 .h2bproj 乐谱项目默认目录
├── out/                     # 默认成品输出目录 + 界面日志.txt + recent_projects.json + vlm_config.json
├── python311/               # 内置便携 Python 3.11（主程序：纯标准库 + numpy）
├── .venv-omr/               # 内置识谱虚拟环境（PyMuPDF + OpenCV + RapidOCR + homr）
├── vendor/
│   ├── bin/ffmpeg.exe       # WAV → MP3 转码
│   ├── dolce/               # GitHub 开源 Dolce (MIT) Rust+ONNX 引擎 + Bravura 音乐字体
│   ├── sfizz/               # SFZ 采样渲染器
│   ├── instruments/         # Salamander Grand Piano V3 采样库
│   ├── fluidsynth/          # GM 音源渲染器
│   └── soundfonts/          # GeneralUserGS.sf2
└── src/                     # 全部 Python 源码（共 19 个模块 + 1 个离线字形权重）
    └── jianpu_glyph_net.npz # 轻量 CNN+MLP 简谱字形分类器权重（191 KB）
```

### `src/` 全部 19 个模块职责速查

| 模块 | 行数 | 职责与核心接口 |
|---|---:|---|
| [jianpu.py](src/jianpu.py) | ~1284 | **核心数据模型与文本语法**：`Note`（含多段对齐歌词 `lyrics: dict[int, str]`、连音/延长/跳音/重音/三连音/倚音/力度）、`Score`（含 `bar_spans`、`bar_styles`、`endings`）、`parse()`（自动去 UTF-8 BOM）/ `dumps()`（含 `@w1`/`@w2` 逐音对齐歌词）、二分查找 `bar_index_of()`、`melody_fingerprint()`、`shift_lyrics()`、`move_single_lyric()`、`expand_repeats()`。 |
| [importer.py](src/importer.py) | ~1346 | **统一多格式导入 & 并行双引擎 OMR 调度**：`import_file()` 统一导入 txt / MusicXML / MXL（含 `META-INF/container.xml`）/ MIDI（含调号元事件 `0x59`）/ PDF / 图片 / Dolce 文本格式；`auto` 模式**并行**跑 CV 精分割与 Dolce 简谱，由 `_score_jianpu_candidate()` 客观评分择优，并用 `_heal_bars_from_secondary()` 对节拍异常小节做跨引擎单节互救。 |
| [jianpu_ocr.py](src/jianpu_ocr.py) | ~3546 | **CV 精分割简谱 OCR（运行在 `.venv-omr`）**：PDF 拆页（`--pdf-pages`）、五线谱/简谱判别（`--detect-type`）、快速页眉提取（`--header-only`）、整页简谱精分割（`--ocr-jianpu`，含去斜纠偏与原图坐标反算 `bar_bboxes`）、单小节裁图 2x 重识（`--ocr-bar-crop`）。单页复用单个 `RapidOCR` 实例加速识别。 |
| [jianpu_glyph_clf.py](src/jianpu_glyph_clf.py) | ~146 | **离线简谱字形微分类器（纯 numpy）**：加载 `src/jianpu_glyph_net.npz`（轻量 Conv+MLP），在 `jianpu_ocr.py` 中对 0-7 数字、升/降/还原号等小连通域做高速高置信度辅助判别。 |
| [vlm_refine.py](src/vlm_refine.py) | ~465 | **单小节混合精修引擎**：支持本地 Ollama / OpenAI 兼容 / Gemini 多模态 VLM 精修单个框选小节，以及纯离线 `CV 2x 精分割` / `Dolce 单节` 回退与节拍验收（`refine_bar_region()`），配置持久化在 `out/vlm_config.json`。 |
| [dolce_bridge.py](src/dolce_bridge.py) | ~424 | **Dolce 离线引擎桥接层**：封装 `vendor/dolce/dolce.exe` 做高密度简谱/五线谱 OMR（`omr_to_musicxml`）、多格式转换（`convert_to_musicxml`）、以及出版级完整伴奏谱排版预览与导出（`score_to_123`、`render_preview_pages`、`export_publication`）。内置 `_dolce_octave_for_key()` 精准校准八度。 |
| [musicxml_merge.py](src/musicxml_merge.py) | ~125 | 合并多页 `homr` 产出的多个 MusicXML 文件（支持跨页 `<divisions>` 统一缩放与新建声部保留 `<divisions>`）。 |
| [arrange.py](src/arrange.py) | ~1387 | **配和弦与多轨总装**：大/小调判别（按变拍 `bar_spans_of` 检强拍）、Viterbi 动态规划配和弦（结合对齐歌词句尾标点 `_lyric_hints`）、段落能量弧线 `bar_energies()`、定音前奏 `_add_pitch_cue_intro()`、多轨编排 `build_song()`、纯原谱播放 `build_score_only()`、抽取左手谱面音符 `extract_piano_score_notes()`。 |
| [patterns.py](src/patterns.py) | ~831 | **织体模板库**：流水分解、古风空灵、柱式、半分解、分解、贝斯（根音/根五/八度）与鼓组节奏型、声部连接、踏板延音防同音重叠与 humanize。 |
| [improvise.py](src/improvise.py) | ~513 | **即兴加花引擎**：检测旋律空隙点（长音/休止/句尾/长间奏），按环形音级距离与和声规则打分采样生成琶音/经过音/回声/间奏乐句，避免与旋律抢拍。 |
| [events.py](src/events.py) | ~173 | 多轨 MIDI 事件模型（`Event`、`CCEvent`、`Track`、`Song`）与标准 SMF Format 1 写入（`write_smf`）；内置力度/音高/时间夹紧与同音重叠区间清理，杜绝 `sfizz` 卡死。 |
| [pipeline.py](src/pipeline.py) | ~268 | **唯一音频渲染管线**：`render_song_wav()`（多轨 `ThreadPoolExecutor` 并行调用 `sfizz` / `FluidSynth`）与 `generate()`（支持 `follow_repeats`、`with_melody`），供 GUI 试听、成品渲染与 CLI 共用。 |
| [render.py](src/render.py) | ~263 | 调用 `sfizz_render.exe`（钢琴）、`fluidsynth.exe`（乐队）、numpy 混音归一化（房间混响 IR 缓存 `_ROOM_IR_CACHE`）与 `ffmpeg.exe` 转 MP3。 |
| [preview.py](src/preview.py) | ~327 | 线程安全实时试听与缓存管理（`AudioPreview` 带锁与原子写缓存秒开跳播，不淘汰在播 WAV + `MidiPreview` 单音即时反馈）。 |
| [analyze.py](src/analyze.py) | ~412 | 成品客观自检（向量化响度/起音分析、削波、节拍对齐、支持 `beat_offset` 的和声契合度、即兴冲突检测、单次读入分轨 WAV）。 |
| [notation.py](src/notation.py) | ~2255 | **tkinter Canvas 交互式谱面渲染**：自绘简谱与五线谱双视图、矢量谱号/符杠/圆滑线/跨小节延音弧（点击/选中统一回指原始 `Note`）/反复线/跳房子、2D 方向键导航、多段可点击对齐歌词与平滑播放游标。 |
| [gui.py](src/gui.py) | ~6771 | **主图形界面**：`① 原谱编辑器`（手打连输、专业符号、原地改字框、单节框选重识 & VLM 设置）、`② 伴奏编辑器`（锁原谱改伴奏、执行反复开关、非模态 `👁 预览/下载伴奏谱`）、`③ 简谱源码`、`.h2bproj` 项目读写、每画布按需懒重绘与全线程安全队列调度。 |
| [cli.py](src/cli.py) | ~131 | 命令行入口，支持直接传入图片/PDF/XML/MIDI/简谱，`--omr-mode` 全模式同步与 `--no-repeats` 开关。 |
| [portable.py](src/portable.py) | ~88 | 自动修复 `.venv-omr\pyvenv.cfg` 指向当前目录的 `python311`，确保绿色免安装搬迁。 |

---

## 四、核心数据流与中间格式

```mermaid
flowchart LR
    A["输入：图片/PDF/MusicXML/MIDI/简谱/.h2bproj"] --> B["importer.py\n(并行双引擎自动择优 + 跨节互救)"]
    B --> C["jianpu.Score\n(唯一乐谱 IR：音符+小节线+反复+对齐歌词)"]
    C <--> D["gui.py + notation.py + vlm_refine.py\n(①原谱/歌词/框选精修 & ②伴奏修改器)"]
    C --> E["arrange.py + patterns.py + improvise.py\n(配和弦 + 反复展开 + 即兴伴奏)"]
    E --> F["events.Song\n(多轨 MIDI 事件 + 同音重叠防死锁)"]
    F --> G["pipeline.py + render.py\n(并行 sfizz + FluidSynth → WAV/MP3/MIDI)"]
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

## 五、多引擎识谱体系与混合精修架构

当前 `importer.py` + `vlm_refine.py` 对简谱采用**可插拔多引擎 + 单节混合精修架构**，顶部下拉框提供 5 种整页模式：

| 模式 | 底层引擎 | 最适用场景 |
|---|---|---|
| **`自动择优(推荐)`** (`auto`) | **并行**跑 `CV精分割` + `Dolce`，由 `_score_jianpu_candidate()` 客观评分自动选优，并对异常小节执行 `_heal_bars_from_secondary()` 跨引擎互救 | 日常默认，兼顾拍照变拍谱与高清密集印刷谱 |
| **`简谱-拍照/变拍`** (`jianpu_cv`) | `src/jianpu_ocr.py`（OpenCV + RapidOCR + `JianpuGlyphNet`） | 拍照纸质书、轻微弯曲/阴影、曲中 `2/4↔4/4` 变拍、高音点、长休止、连续跨小节延音 |
| **`简谱-印刷/密集`** (`jianpu_dolce`) | `vendor/dolce/dolce.exe`（Rust + ONNX）+ RapidOCR 页眉融合 | 高清电子谱/截图、密集十六分音符、双减时线下低音点、反复跳房子、多段歌词 |
| **`五线谱(homr)`** (`staff`) | `.venv-omr` 内置 `homr` | 标准五线谱图片 / 扫描 PDF |
| **`五线谱/PDF(Dolce)`** (`dolce`) | `vendor/dolce/dolce.exe --kind=auto` | 矢量 PDF、五线谱/简谱混排 |

### 已落地的混合精修能力与后续演进
1. **单小节框选混合精修（已实现，`vlm_refine.py`）**：
   - 在 `① 原谱编辑器` 点击 `🔍重识本节` 或对照原图中拖框定位任意小节，可选 **`自动精修(VLM优先)` / `VLM大模型精修` / `CV精分割(2x离线)` / `Dolce单节(离线)`**。
   - 支持本地 Ollama（如 `qwen2.5vl:7b`，零成本离线）、通义千问 Qwen-VL、Gemini、OpenAI 兼容接口；未启用 VLM 时自动走离线 CV 2x / Dolce 交叉择优。
2. **哼唱输入（v2 路线）**：接入 YIN / Basic Pitch 音高跟踪直接产出 `jianpu.Score`，彻底绕开视觉识谱，复用全部编曲、修改器、预览与渲染能力。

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
   - **规矩**：`notation.py`（`_build_disp_notes`）和 `dolce_bridge.py`（`carry_notes`）在遍历每个小节时，都必须补画从上一小节延音跨入本小节的续段与连音弧；且 `notation.py` 绘制续段代理节点时，点击热区（`hit_payload`）、选中态与 `_note_boxes` **必须回指原始 `orig_n`**，绝不能绑定临时代理对象。
4. **`sfizz_render.exe` 同音重叠卡死陷阱（2026-12-07 排查修复）**：
   - `sfizz_render.exe` 在不传 `--use-eot` 时，一旦 MIDI 轨中出现**同音高二次 Note-On 叠在前一次 Note-Off 之前**（如 `arrange._add_pitch_cue_intro` 双重触发或 `patterns._pedalize_slot` 未截断同音），以及 `vel=128 & 0x7F == 0` 变成 Note-Off，会触发 stuck-note 导致渲染卡死 >120 秒！
   - **规矩**：`events._note_track()` 强制夹紧 `vel` 到 `1..127`、`pitch` 到 `0..127`、`on >= 0`，并按音高清理所有同音重叠区间；`patterns._pedalize_slot()` 同样截断同音后继起音前 0.03 拍。
5. **拍照谱减时线提取（`jianpu_ocr.py`）**：
   - 绝不能用全行 Y 投影切分减时线（拍照谱轻微弯曲会导致单行投影变高而被整行丢弃）。
   - 绝不能把 4px 厚的抗锯齿单横线拆成双横线（仅 `uh >= max(6, int(bar_h * 0.22))` 才拆双线），且音符中心匹配容差保持 `±1px`，否则「前八后十六」左侧八分会被误加一条横线导致全曲多处 `3.75 拍`。
6. **连续同音延音弧与倾斜坐标反变换（`jianpu_ocr.py`）**：
   - 多条相连的同音延音弧（如 `1'- 1'- | 1'- 1'-`）在连通域里会连成 1 条宽弧覆盖 3～4 个同音，必须全部记为连续延音 `~` 而非圆滑线 `(...)`；同时需排除跳房子横框（`volta_set`），防止把 `[1.` / `[2.` 错合并为跨 `:|` 连音弧。
   - 页面纠偏按 `+_skew_deg` 旋转后，将 `bar_bboxes` 映射回原图坐标必须使用 **`-_skew_deg`** 逆矩阵 `M_inv`（不可再用正角导致偏移加倍）。
7. **`python311` 没有 Pillow（PIL）**：
   - GUI 预览图只用 Tk 原生 `tk.PhotoImage(file=png)`；完整伴奏谱预览缩放通过调整 Dolce `--dpi` 原生矢量重渲染实现（既零依赖又绝对锐利）；注意用实例属性（如 `self._img_photo`、`state["photos"]`）持有引用防止 Tk 图片被 GC 回收。
8. **OpenCV 中文路径坑**：
   - `jianpu_ocr.py` 必须用 `np.fromfile` + `cv2.imdecode` 读图（且校验非空字节防崩）；`importer.py` 临时工作目录内一律使用纯 ASCII 文件名。
9. **RapidOCR 返回值为 NumPy 数组**：
   - 判断必须用 `if boxes is None:`，绝不能写 `boxes or []`（会抛 `ValueError: truth value of an array is ambiguous`）。
10. **画布歌词与五线谱音符防遮挡（`notation.py`）**：
    - 五线谱高音下加线可达 `4*ls + 36*z`，低音上加线可达 `bass_top - 40*z`；修改布局时务必维持安全边距并保证无重叠。
11. **反复展开、小节线索引与左手序列化规则（`jianpu.py` / `gui.py`）**：
    - `follow_repeats_var` 开启时，播放音频是展开后的 `exp_score`，`_tick_cursor()` 通过 `self._preview_bar_map[exp_bar]` 映射回原谱小节号。
    - `score.bar_styles` 中：`|:` 落在第 `b` 小节**左边界 `b`**，`:|` / `||` / `:||:` 落在第 `b` 小节**右边界 `b + 1`**。
    - `jianpu.dumps()` 对重叠音符会跳过（`if n.start < beat - 1e-5: continue`），因此 `gui.py` 修改手工左手超拍时必须通过 `_pack_lh_notes_in_bar()` 保持严格顺序不重叠、不越界，绝不能只压缩 `start` 不调整 `dur`。
12. **Tkinter 线程安全与按需重绘（`gui.py`）**：
    - 后台线程（渲染、导入、单节精修、完整伴奏谱预览）**禁止**直接调用 `widget.after(...)` 或操作 Tk 控件，统一 `self.q.put(...)` 交由主线程 `_poll()` 派发。
    - `_refresh_notation()` 按 `_canvas_dirty` 只重绘当前可见 Tab 画布，切换 Tab 时懒刷新另一画布。

---

## 七、标准回归验证命令（改代码后必跑）

```powershell
# 1. 全模块语法编译检查
.\python311\python.exe -m compileall -q src

# 2. 验证内置示例、零旋律改动、MIDI 防重叠、歌词读写往返、Dolce 多调绝对音高零偏移
.\python311\python.exe -c "
import sys, os, tempfile, xml.etree.ElementTree as ET
sys.path.insert(0, 'src')
import jianpu, arrange, dolce_bridge, events
STEP = {'C':0,'D':2,'E':4,'F':5,'G':7,'A':9,'B':11}
with open('examples/小星星.txt', encoding='utf-8-sig') as f:
    sc = jianpu.parse(f.read())
assert jianpu.melody_fingerprint(sc) == jianpu.melody_fingerprint(jianpu.parse(jianpu.dumps(sc)))
h = arrange.assign_chords(sc)
song = arrange.build_song(sc, h, style='auto', seed=0, parts={'piano':True,'melody':True,'bass':False,'drums':False,'strings':False}, intro='cue')
lh = arrange.extract_piano_score_notes(song, sc)
for k in ('C', 'bB', 'B', 'A', 'F#'):
    sk = jianpu.parse(f'@title T\n@key {k}\n@meter 4/4\n@octave 5\n1 2 3 4 | 5 6 7 1\' |\n')
    with tempfile.TemporaryDirectory() as td:
        xmlp = os.path.join(td, 't.musicxml')
        dolce_bridge.export_publication(sk, [], xmlp, fmt='musicxml', view='jianpu', include_accompaniment=False, include_chords=False)
        parts = ET.parse(xmlp).getroot().findall('.//part')
        ps = [12*(int(n.findtext('pitch/octave'))+1)+STEP[n.findtext('pitch/step')]+int(round(float(n.findtext('pitch/alter') or 0)))
              for n in parts[0].findall('.//note') if n.find('pitch') is not None]
        assert ps == [n.pitches[0] for n in sk.notes if n.pitches], f'Key {k} drift!'
print('CORE REGRESSION OK')
"

# 3. 命令行端到端渲染 + 客观自检（5 轨并行渲染 + WAV + 自检报告）
.\python311\python.exe -E -s src\cli.py examples\小星星.txt -o "$env:TEMP\h2b_smoke" --no-mp3 --analyze
```

若改动涉及识谱（`jianpu_ocr.py` / `importer.py` / `dolce_bridge.py` / `vlm_refine.py`），必须同时用**至少两类不同简谱原图**回归：
- **拍照变拍谱**（如《月下独酌》）：确认 `auto` 选中 CV 引擎、全部小节 0 警告、`2/4↔4/4` 变拍与跨小节/同音延音线完好。
- **高清密集多段歌词谱**（如《战士的第二故乡》）：确认 `auto` 选中 Dolce 引擎、全部小节 0 警告、密集十六分无误、反复展开与多段歌词精准对齐。
- **单小节框选重识**：确认 `vlm_refine.refine_bar_region(..., engine='cv')` 不会在局部裁图中误注入 `[M:2/4]`，且全休止小节不导致 `bar_bboxes` 错位。
