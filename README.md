# hum2band（随哼）

把一份简谱变成一首**可编辑、可试听、带即兴伴奏的成品**：上传图片 / PDF / MusicXML / MIDI / 简谱文本，先得到一份可逐音校对的原谱，再自动配和弦、编配贝斯与鼓、在句尾长音处加花，最后导出伴奏谱（简谱 / 五线谱 PDF、PNG、SVG、MusicXML）与真实采样的 WAV / MP3 / MIDI。

全程离线运行，不上传任何乐谱或音频。

## 功能

- **多格式导入**：PNG / JPG / PDF / MusicXML / MXL / MIDI / 简谱 `.txt`（以及 `.123`、`.abc`、`.jcx`、`.jly`）
- **双引擎识谱**：OpenCV 精分割 + RapidOCR 适合拍照、变拍、密集十六分谱；Dolce 引擎适合高清印刷谱与矢量 PDF；`自动择优` 会同时运行并客观打分
- **原谱编辑器**：点选音符改音高、时值、延音、连音、反复线；歌词逐字对齐，支持整节 / 全曲左右移动纠偏；`Ctrl+Z` 撤销
- **旋律保真**：伴奏生成、重配和弦、换变奏只改伴奏层，主旋律由指纹校验强制锁定
- **配和弦与编曲**：Viterbi 动态规划配和弦，多种织体模板（分解、柱式、半分解、古风等），贝斯与鼓组可单独开关
- **即兴加花**：按旋律空隙点（长音、休止、句尾）决定加花位置，避免抢拍
- **伴奏谱预览与导出**：简谱 / 五线谱 / 混排三种视图，导出 PDF、高清 PNG、SVG、MusicXML
- **真实采样渲染**：钢琴走 sfizz + Salamander Grand Piano，乐队声部走 FluidSynth + GeneralUser GS
- **客观自检**：响度、削波、节拍对齐、和声契合度、即兴冲突检测

## 快速开始（Windows）

> 需要 Windows 10/11 x64。Python 3.11 为可选前置：脚本会优先使用本机已装的 3.11，找不到时自动下载便携版到项目目录。

```powershell
git clone https://github.com/Gogait/hum2band.git
cd hum2band

# 1. 一键准备：下载 Salamander 钢琴采样、FFmpeg，并创建识谱环境
powershell -ExecutionPolicy Bypass -File scripts\setup_assets.ps1

# 2. 启动图形界面
.\界面.cmd
```

也可以把乐谱文件直接拖到 `hum2band.cmd` 上，成品输出到 `out\`。

### 命令行

```powershell
# 处理示例简谱并输出伴奏与分析报告
.\python311\python.exe -E -s src\cli.py examples\小星星.txt -o out\小星星 --analyze
```

如果本机没有内置 `python311`，把 `.\python311\python.exe` 换成 `py -3.11` 或 `python` 即可。

### 只装最小依赖（跳过识谱）

不需要图片 / PDF 识谱时，可以跳过 `.venv-omr`：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup_assets.ps1 -SkipOmr
```

## 使用流程

1. **上传或新建曲谱**：选择识别模式（默认 `自动择优`）。
2. **① 原谱编辑器**：对照原图核对识谱结果，改音符、改歌词，只播放原谱。
3. **② 伴奏编辑器**：确认原谱后生成伴奏，可单独修改任意小节的和弦或左手音符，切换是否执行反复。
4. **右侧编排**：选风格、织体、贝斯、鼓型、即兴强度，生成音频或导出 MIDI / 伴奏谱。

更细的架构、模块职责、回归命令与踩坑记录见 [PROJECT_GUIDE.md](PROJECT_GUIDE.md)。

## 简谱文本格式（示例）

```text
@title 小星星
@tempo 96
@meter 4/4
@key C
@octave 5

1 1 5 5 | 6 6 5 - | 4 4 3 3 | 2 2 1 - |
```

支持变拍 `[M:2/4]`、力度 `[D:mf]`、跳房子 `[1.` / `[2.`、反复 `|:` `:|`、升降号、高低八度点、减时线、附点、延音、连音、圆滑线、三连音、倚音，以及 `@w1` / `@w2` 按小节逐音对齐的多段歌词。

## 目录结构

```text
hum2band/
├── 界面.cmd                 # 启动图形界面
├── hum2band.cmd             # 拖拽 / 命令行生成伴奏
├── scripts/setup_assets.ps1 # 下载大体积资源 + 创建识谱环境
├── examples/                # 公有领域示例简谱
├── src/                     # 全部 Python 源码
├── vendor/
│   ├── dolce/               # Dolce 识谱引擎（MIT）+ Bravura 字体（OFL）
│   ├── sfizz/               # SFZ 采样渲染器（BSD-2-Clause）
│   ├── fluidsynth/          # GM 音源渲染器（LGPL-2.1）
│   └── soundfonts/          # GeneralUser GS（GeneralUser GS License v2.0）
├── third_party/licenses/    # 第三方许可证原文
├── out/                     # 成品输出（运行时生成）
└── projects/                # 工程文件（运行时生成）
```

仓库不包含以下大体积资源，由 `setup_assets.ps1` 按需下载：

- `vendor/instruments/`：Salamander Grand Piano v3 采样（约 700 MB，CC BY 3.0）
- `vendor/bin/ffmpeg.exe`：WAV → MP3 转码（GPL 构建，仅本机使用）
- `python311/`、`.venv-omr/`：Python 运行时与识谱依赖

## 可选：多模态精修（VLM）

识谱结果可在界面里对个别小节做混合精修，支持：

- 本地 Ollama（如 `qwen2.5vl`）
- OpenAI 兼容接口（通义千问 DashScope、OpenAI 等）
- Google Gemini

该功能默认关闭，密钥只保存在本机 `out/vlm_config.json`，不会上传到本仓库。

## 第三方组件

见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。特别说明：

- 可选识谱环境会安装 **PyMuPDF（AGPL-3.0）**，闭源或商业打包前请自行评估许可，或替换 PDF 渲染库。
- 识谱、渲染依赖的第三方程序均以未修改的官方二进制形式提供，遵循其各自许可证。

## 版权与免责

- 本仓库示例乐谱均为公有领域作品；仓库不附带任何受版权保护的扫描谱、歌词或音频。
- 导入、处理、导出他人乐谱前，请确认你拥有相应授权。
- 本项目按 MIT 许可证「按原样」提供，不附带任何担保。

## License

[MIT](LICENSE)
