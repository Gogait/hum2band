# dolce-cli 0.9.0

识谱命令行：简谱、五线谱的图片或 PDF → 文本谱 / 123 / MusicXML 等。自包含：解压即用，不联网、不装依赖，也不要 Node。
本包目标平台 **win32/x64**。

```bat
dolce.exe omr 图片.jpg                   :: 默认输出诗歌本文本谱到 stdout
dolce.exe omr 图片.jpg -f 123 -o 曲.123      :: 换格式、写文件
dolce.exe omr 合唱.pdf -f musicxml -o 合唱.musicxml   :: 五线谱
dolce.exe omr a.jpg b.pdf 谱子目录\ -o 出目录\   :: 批量：一个进程跑完（一个文件一首）
dolce.exe omr 图片.jpg --kind=jianpu --profile   :: 指定路线、附带每首耗时
dolce.exe omr 图片.jpg -l 歌词.txt --lyrics-report 核对.json   :: 简谱参照歌词互证
dolce.exe convert 曲.123 -f musicxml -o 曲.musicxml          :: 格式互转（支持 -o 扩展名推断）
dolce.exe convert 曲.123 -o 曲.pdf                            :: 排版导出矢量 PDF / PNG / SVG / PPTX
dolce.exe convert 曲.123 -o 曲.mid                            :: 导出标准 MIDI（含演唱顺序与逐遍歌词）
dolce.exe split 歌本.pdf -o 歌谱\        :: 歌本切分：整本 PDF / 页图目录 → 一首一张图，按目录核对缺漏
dolce.exe --help                         :: 全部参数
```

输入：图片（jpg / png / webp / bmp / tif）与 PDF；一个文件一首（几页的 PDF 是一首）。路线缺省自动：先按五线谱认，
一页谱表都没有再走简谱；`--kind=staff|jianpu` 指定。
格式：`shige`（诗歌本文本谱，缺省）、`tomato`（番茄简谱）、`123`、`jpwabc`、`abc`、`jly`、`jcx`、`musicxml`。

格式转换与导出（`convert`）：支持 `.123` / `.abc` / `.jcx` / `.jpwabc` / `.jps` / `.jly` / `.musicxml` / `.mxl` / `.mid`
互转为上述谱面格式，或导出 `midi`（按演唱顺序展开、带声部名与逐遍歌词，`--tempo` / `--no-lyrics` / `--metronome`）
以及排版成品 `pdf` / `png` / `svg` / `pptx`（`--view=auto|jianpu|expanded|staff|mixed`、`--paper`、`--landscape`、`--dpi`）。

参照歌词互证（`-l` / `--lyrics`，只配单张简谱）：给同一首诗歌的歌词文本（.txt / .lrc，UTF-8 / UTF-16 / GBK 都认），
形近字按歌词选字、补回漏读的字；两边对不上的（版本用字、字多字少、疑漏弧、反复顺序对不上）只报到 stderr、不改，
`--lyrics-report` 另落 JSON。

歌本切分（`split`）：分页的诗歌集切成一首一张 `曲号 曲名.jpg`——一页多首按标题切开、一首跨页按序拼接，
去掉页码，拼缝处用本首的系统间距，边距照源图。输入是扫描 PDF（取每页内嵌的原图，不重新渲染）或页图目录（按文件名自然序）。
自动认书内目录页核对缺号、重号、起始页，报告写到输出目录的 `切分报告.txt`；认错目录页时用 `--toc-pages 3-15` 指定，
`--dry-run` 只出报告不写图。转曲矢量 PDF 出 `曲号 曲名.png`（`--dpi`，缺省 300）；加 `--recognize` 切完逐首识别（回原书取矢量对象），
`-f` 选格式（缺省 `musicxml`），与图片同名放在一起。

环境变量：`OMR_MODELS` 指定模型目录（缺省包内 `models/`）。

识谱程序动态链接 VC++ 运行库，本包已把它们放在同目录内置，不必另装 Microsoft Visual C++ 可再发行组件。
输出编码为 UTF-8，用 `-o` 写文件最稳；直接看 stdout 的话先 `chcp 65001`。
