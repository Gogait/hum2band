# 第三方组件与资源许可声明

本仓库（hum2band）自身代码以 MIT 许可证发布（见 `LICENSE`）。
以下第三方组件、字体、音源、模型与工具分别遵循其原始许可证。完整许可证文本见 `third_party/licenses/`。

## 一、随仓库分发的组件

| 组件 | 位置 | 许可证 | 版权 / 来源 |
|---|---|---|---|
| Dolce（dolce-cli 0.9.0） | `vendor/dolce/` | MIT | Copyright (c) 2026 lodebar2026，<https://github.com/lodebar2026/dolce>；许可证原文见 `vendor/dolce/LICENSE` |
| Bravura / BravuraText 音乐字体 | `vendor/dolce/Bravura*.otf` | SIL Open Font License 1.1 | Copyright © Steinberg Media Technologies GmbH，<https://github.com/steinbergmedia/bravura>；文本见 `third_party/licenses/OFL-1.1.txt` |
| PP-OCRv4 / PP-OCRv6 识别模型 | `vendor/dolce/models/` | Apache-2.0 | PaddleOCR，<https://github.com/PaddlePaddle/PaddleOCR>；文本见 `third_party/licenses/Apache-2.0.txt` |
| sfizz（sfizz_render / sfizz.dll） | `vendor/sfizz/` | BSD 2-Clause | Copyright (c) 2021-2023 sfizz contributors，<https://github.com/sfztools/sfizz>；文本见 `third_party/licenses/sfizz-BSD-2-Clause.txt` |
| FluidSynth 2.6.2 | `vendor/fluidsynth/` | LGPL-2.1-or-later | <https://github.com/FluidSynth/fluidsynth>；文本见 `third_party/licenses/LGPL-2.1.txt` |
| SDL3 | `vendor/fluidsynth/.../SDL3.dll` | zlib | Copyright (C) Sam Lantinga，<https://github.com/libsdl-org/SDL>；文本见 `third_party/licenses/SDL3-zlib.txt` |
| libsndfile | `vendor/fluidsynth/.../sndfile.dll` | LGPL-2.1-or-later | <https://github.com/libsndfile/libsndfile>；文本见 `third_party/licenses/LGPL-2.1.txt` |
| GeneralUser GS v2.0.3 | `vendor/soundfonts/GeneralUserGS.sf2` | GeneralUser GS License v2.0 | S. Christian Collins，<https://github.com/mrbumpy409/GeneralUser-GS>；文本见 `third_party/licenses/GeneralUser-GS.txt` |

### LGPL 组件说明

`vendor/fluidsynth/` 中的 FluidSynth、libsndfile 以动态链接库形式分发，未做修改。
如需重新链接或获取源码，请访问上述上游仓库；本仓库对这两个库的调用仅通过其公开 C 接口与命令行程序完成。

## 二、由 `scripts/setup_assets.ps1` 另行下载的资源（不随仓库分发）

| 资源 | 许可证 | 说明 |
|---|---|---|
| Salamander Grand Piano v3 | CC BY 3.0 | 作者 Alexander Holm，<https://archive.org/details/SalamanderGrandPianoV3>；SFZ 重制版 <https://github.com/sfzinstruments/SalamanderGrandPiano>。使用时须保留署名。文本见 `third_party/licenses/CC-BY-3.0.txt` |
| FFmpeg（gyan.dev essentials 构建） | GPL-3.0-or-later（含 x264/x265 等 GPL 组件） | <https://www.gyan.dev/ffmpeg/builds/>；源码见 <https://www.ffmpeg.org/download.html>。仅在本机下载使用，不由本仓库再分发 |
| Python 3.11 | PSF License | <https://www.python.org/> |

## 三、运行时通过 pip 安装的可选依赖（识谱环境 `.venv-omr`）

| 包 | 许可证 |
|---|---|
| PyMuPDF | **AGPL-3.0**（或商业授权） |
| homr | MIT |
| rapidocr / onnxruntime / opencv-python-headless | Apache-2.0 / MIT / Apache-2.0 |
| numpy | BSD-3-Clause |
| pillow / shapely / pyclipper / requests 等 | 各自许可证见包内元数据 |

> **注意**：PyMuPDF 采用 AGPL-3.0。若你将本项目与识谱环境打包后闭源或商业分发，
> 需要自行评估 AGPL 义务，或替换为其他 PDF 渲染库（如 pypdfium2）。

## 四、示例乐谱

`examples/` 下的简谱均为公有领域作品（《小星星》《茉莉花》《生日快乐》旋律、《送别》）。
仓库不附带任何受版权保护的扫描谱、歌词或音频成品。使用者导入的乐谱版权由使用者自行负责。
