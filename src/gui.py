"""hum2band 图形界面（纯标准库 tkinter，零第三方 GUI 依赖）

流程：
  载入简谱自动完成初次编排 → 左侧可视化谱面/简谱文本双向编辑 + 右侧和弦/乐器/即兴实时调整
  → 实时 MIDI 试听（平滑游标 + 单音反馈） → 确认后离线渲染成品 WAV / MP3 + 自检报告。
"""

from __future__ import annotations

import copy
import ctypes
import datetime
import json
import os
import queue
import shutil
import sys
import tempfile
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import arrange
import dolce_bridge
import events
import importer
import jianpu
import notation
import pipeline
import preview
import render
import vlm_refine

EXAMPLES = os.path.join(ROOT, "examples")
OUT_DIR = os.path.join(ROOT, "out")
PROJECTS_DIR = os.path.join(ROOT, "projects")
RECENT_PROJECTS_PATH = os.path.join(OUT_DIR, "recent_projects.json")
LOG_PATH = os.path.join(OUT_DIR, "界面日志.txt")

NOTE_DUR_BUTTONS = (
    (0.0625, "64分"),
    (0.125, "32分"),
    (0.25, "16分"),
    (0.5, "8分"),
    (1.0, "4分"),
    (2.0, "2分"),
    (4.0, "全"),
)
PITCH_STEP_BUTTONS = (
    ("-8度", "down8", 4),
    ("-5度", "down5", 4),
    ("-半音", "flat", 5),
    ("+半音", "sharp", 5),
    ("+5度", "up5", 4),
    ("+8度", "up8", 4),
    ("休/音", "toggle_rest", 5),
)
REFINE_ENGINES = [
    ("自动精修(VLM优先)", "auto"),
    ("VLM大模型精修", "vlm"),
    ("CV精分割(2x离线)", "cv"),
    ("Dolce单节(离线)", "dolce"),
]
REFINE_ENGINE_MAP = dict(REFINE_ENGINES)

FONT_UI = ("Microsoft YaHei UI", 10)
FONT_UI_B = ("Microsoft YaHei UI", 10, "bold")
FONT_UI_S = ("Microsoft YaHei UI", 9)
FONT_MONO = ("Consolas", 10)
FONT_MONO_S = ("Consolas", 9)
FONT_TITLE = ("Microsoft YaHei UI", 15, "bold")

STYLE_ITEMS = [("默认（自动）", "auto"), ("流行", "pop"),
               ("抒情", "ballad"), ("流动抒情", "lyrical"),
               ("古风雅韵", "guofeng"), ("轻快", "bright")]
TEXTURE_ITEMS = [("自动", ""), ("流水分解", "flowing"), ("古风空灵", "guofeng"),
                 ("柱式", "block"), ("半分解", "half"), ("分解", "broken")]
BASS_ITEMS = [("自动", ""), ("根音", "root"),
              ("根音+五度", "root_fifth"), ("八度", "octave")]
DRUM_ITEMS = [("自动", ""), ("基本", "pop"),
              ("抒情", "ballad"), ("密集", "bright")]
IMPROV_ITEMS = [("适中", 0.5), ("活跃", 0.9), ("关闭", 0.0)]
INTRO_ITEMS = [("给音和弦(定音)", "cue"), ("2小节前奏", "2bar"),
               ("4小节前奏", "4bar"), ("无前奏", "none")]
LISTEN_ITEMS = [("与成品一致", "exact"), ("仅听原谱", "score"), ("仅听伴奏", "backing")]
OMR_ITEMS = [
    ("自动择优(推荐)", "auto"),
    ("简谱-拍照/变拍", "jianpu_cv"),
    ("简谱-印刷/密集", "jianpu_dolce"),
    ("五线谱(homr)", "staff"),
    ("五线谱/PDF(Dolce)", "dolce"),
]
PART_ITEMS = [("piano", "钢琴伴奏", True), ("melody", "主旋律", True),
              ("bass", "贝斯", False), ("drums", "鼓", False),
              ("strings", "弦乐铺底", False)]
DYN_ITEMS = ["无", "pp", "p", "mp", "mf", "f", "ff"]
BARLINE_ITEMS = [("普通 |", "|"), ("反复起 |:", "|:"), ("反复止 :|", ":|"),
                 ("双反复 :||:", ":||:"), ("双纵线 ||", "||")]
BARLINE_MAP = dict(BARLINE_ITEMS)
BARLINE_REV = {v: k for k, v in BARLINE_ITEMS}
VOLTA_ITEMS = [("无", ""), ("1. 房子", "1."), ("2. 房子", "2.")]
VOLTA_MAP = dict(VOLTA_ITEMS)
VOLTA_REV = {v: k for k, v in VOLTA_ITEMS}

# 独立映射，避免不同下拉框文案冲突
STYLE_MAP = dict(STYLE_ITEMS)
TEXTURE_MAP = dict(TEXTURE_ITEMS)
BASS_MAP = dict(BASS_ITEMS)
DRUM_MAP = dict(DRUM_ITEMS)
IMPROV_MAP = dict(IMPROV_ITEMS)
INTRO_MAP = dict(INTRO_ITEMS)
LISTEN_MAP = dict(LISTEN_ITEMS)
OMR_MAP = dict(OMR_ITEMS)

SHIFT_SCOPE_ITEMS = [("整曲", "all"), ("右手", "rh"), ("左手", "lh")]
SHIFT_SCOPE_MAP = dict(SHIFT_SCOPE_ITEMS)
PRESETS = [
    ("钢琴+旋律", {"piano": True, "melody": True,  "bass": False, "drums": False, "strings": False}),
    ("纯钢琴伴奏", {"piano": True, "melody": False, "bass": False, "drums": False, "strings": False}),
    ("完整乐队",  {"piano": True, "melody": True,  "bass": True,  "drums": True,  "strings": False}),
    ("抒情弦乐",  {"piano": True, "melody": True,  "bass": True,  "drums": False, "strings": True}),
]

_winmm = ctypes.WinDLL("winmm")
_winmm.mciSendStringW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
_winmm.mciSendStringW.restype = ctypes.c_uint
_winmm.mciGetErrorStringW.argtypes = [ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_uint]
_winmm.mciGetErrorStringW.restype = ctypes.c_int


def _write_log(msg: str) -> None:
    try:
        os.makedirs(OUT_DIR, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(msg.rstrip() + "\n")
    except OSError:
        pass


def _hide_console() -> None:
    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:
        pass


class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.q: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.current: str | None = None
        self.current_text_path: str | None = None
        self.current_project_path: str | None = None
        self._dirty: bool = False
        self.busy = False
        self.score: jianpu.Score | None = None
        self.harmony: list[list[arrange.Chord]] | None = None
        self.arranged_source: str | None = None
        self.arrange_engine = ""
        self._preview_job: str | None = None
        self._text_job: str | None = None
        self._listen_job: str | None = None
        self._cursor_job: str | None = None
        self._poll_job: str | None = None
        self.sel_note: jianpu.Note | None = None
        self.sel_lh_auto: tuple[int, int, float, float, list[int]] | None = None
        self.sel_lyric_note: jianpu.Note | None = None
        self.sel_target: str = "note"      # "note" | "lyric"
        self.sel_verse: int = 1
        self.sel_voice: str = "RH"
        self.sel_bar = 0
        self.sel_beat_in_bar = 0.0
        self.input_dur: float = 1.0
        self._regen_count = 0
        self._preview_intro_beats: float = 0.0
        self._preview_spans: list[tuple[float, float, tuple[int, int]]] = []
        self._preview_bar_map: list[int] = []
        self.follow_repeats_var = tk.BooleanVar(value=True)
        self.arranged_lh_notes: list[jianpu.Note] = []
        self.source_image_path: str = ""
        self.source_pages: list[str] = []
        self.bar_bboxes: list[dict] = []
        self._img_win: tk.Toplevel | None = None
        self._img_win_ctrl: dict | None = None
        self._img_photo: tk.PhotoImage | None = None
        self._src_preview_dir: str | None = None
        self._img_refine_seq: int = 0
        self._inline_lyr_widget: tk.Widget | None = None
        self._full_preview_win: tk.Toplevel | None = None
        self._full_preview_state: dict | None = None
        self._full_preview_dir: str | None = None
        self._full_preview_job: str | None = None
        self._full_preview_seq: int = 0
        self._bar_clipboard: tuple[str, list[tuple[float, jianpu.Note]]] | None = None
        self._canvas_dirty: dict[str, bool] = {"pure": True, "accomp": True}
        self._chord_pool_cache: tuple[str, list[str]] | None = None
        self.view_score: jianpu.Score | None = None
        self._suppress_edit = False
        self._suppress_chord_edit = False
        self._undo_stack: list[tuple[str, list[list[str]] | None]] = []
        self._redo_stack: list[tuple[str, list[list[str]] | None]] = []
        self.view_mode = "jianpu"
        self.zoom = 1.0
        self.audio_preview = preview.AudioPreview()
        self.preview = preview.MidiPreview()

        self._build_style()
        self._build_menu()
        self._build_layout()
        self._bind_keys()
        self._load_example()
        self.backend_label.configure(text="离线 · 内置 Python 3.11 · numpy")
        self._log("就绪。" + self._backend_line())
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_job = self.root.after(100, self._poll)

    def _on_close(self) -> None:
        if self._dirty and (self.view_score or self.score) is not None:
            ans = messagebox.askyesnocancel(
                "保存当前项目",
                "当前乐谱有未保存的修改，关闭前是否保存为项目文件，方便下次继续编辑？",
                parent=self.root,
            )
            if ans is None:
                return
            if ans:
                if not self.save_project(save_as=False):
                    return
        self._cancel_jobs()
        for fn in (
            lambda: self._stop_preview(silent=True),
            self.audio_preview.close,
            self.preview.close,
            lambda: self.stop(silent=True),
        ):
            try:
                fn()
            except Exception:
                pass
        for d_attr in ("_full_preview_dir", "_src_preview_dir"):
            d_path = getattr(self, d_attr, None)
            if d_path and os.path.isdir(d_path):
                shutil.rmtree(d_path, ignore_errors=True)
                setattr(self, d_attr, None)
        self.root.destroy()

    def _cancel_jobs(self) -> None:
        for attr in ("_preview_job", "_text_job", "_listen_job", "_cursor_job",
                     "_full_preview_job", "_poll_job"):
            jid = getattr(self, attr, None)
            if jid:
                try:
                    self.root.after_cancel(jid)
                except tk.TclError:
                    pass
                setattr(self, attr, None)

    def _close_source_image_window(self) -> None:
        if self._img_win is not None:
            try:
                if self._img_win.winfo_exists():
                    self._img_win.destroy()
            except tk.TclError:
                pass
        self._img_win = None
        self._img_win_ctrl = None
        self._img_photo = None

    def _reset_session_state(self, *, clear_source_img: bool = True,
                             clear_undo: bool = True) -> None:
        """统一重置切换曲谱/载入项目/新建/重置时的全部会话与输出状态，防止残留串曲。"""
        for attr in ("_preview_job", "_text_job", "_listen_job"):
            jid = getattr(self, attr, None)
            if jid:
                try:
                    self.root.after_cancel(jid)
                except tk.TclError:
                    pass
                setattr(self, attr, None)
        self._stop_preview(silent=True)
        self.stop(silent=True)
        self._close_inline_lyric_editor()
        if clear_source_img:
            self._close_source_image_window()
            self.source_image_path = ""
            self.source_pages = []
            self.bar_bboxes = []
            self.btn_src_img.configure(state="disabled")
            self.btn_src_img_pure.configure(state="disabled")
        self.current = None
        self.btn_play.configure(state="disabled")
        self.file_label.configure(text="尚未生成")
        self._set_readonly_text(self.analysis, "")
        self.arranged_lh_notes = []
        self._regen_count = 0
        self.sel_note = None
        self.sel_lh_auto = None
        self.sel_lyric_note = None
        self.sel_target = "note"
        self.sel_verse = 1
        self.sel_voice = "RH"
        self.sel_bar = 0
        self.sel_beat_in_bar = 0.0
        self.start_bar_var.set(1)
        self._chord_pool_cache = None
        self._canvas_dirty = {"pure": True, "accomp": True}
        if clear_undo:
            self._undo_stack.clear()
            self._redo_stack.clear()

    # ------------------------------------------------------------ 外观

    def _build_style(self) -> None:
        s = ttk.Style(self.root)
        try:
            s.theme_use("clam")
        except tk.TclError:
            pass
        s.configure(".", font=FONT_UI, background="#f4f5f7", foreground="#1f2329")
        for name in ("TFrame", "TLabelframe", "TLabelframe.Label", "TLabel"):
            s.configure(name, background="#f4f5f7", foreground="#1f2329")
        s.configure("TLabelframe.Label", font=FONT_UI_B, foreground="#2c3e50")
        s.configure("TButton", padding=(9, 4))
        s.configure("Accent.TButton", font=("Microsoft YaHei UI", 12, "bold"),
                    padding=(12, 8))
        s.configure("Small.TButton", font=FONT_UI_S, padding=(5, 2))
        s.configure("ActiveSmall.TButton", font=("Microsoft YaHei UI", 9, "bold"),
                    padding=(5, 2), background="#d4efe0", foreground="#1b5e3b")
        s.configure("TEntry", padding=3)
        s.configure("TCombobox", padding=3)
        s.configure("TCheckbutton", background="#f4f5f7")
        s.configure("Horizontal.TProgressbar", troughcolor="#e3e6ea",
                    background="#2f8f5b", bordercolor="#e3e6ea", lightcolor="#2f8f5b",
                    darkcolor="#2f8f5b")
        self.root.configure(bg="#f4f5f7")

    def _build_menu(self) -> None:
        bar = tk.Menu(self.root)
        m_file = tk.Menu(bar, tearoff=0)
        m_file.add_command(label="新建空白简谱（从零手打）…",
                           accelerator="Ctrl+N", command=self.new_blank_score)
        m_file.add_command(label="上传/导入乐谱（图片/PDF/MusicXML/MIDI/简谱）…",
                           accelerator="Ctrl+O", command=self.open_file)
        m_file.add_separator()
        m_file.add_command(label="打开已保存的乐谱项目 (.h2bproj)…",
                           accelerator="Ctrl+Shift+O", command=self.open_project_dialog)
        m_file.add_command(label="保存项目（下次可继续修改）",
                           accelerator="Ctrl+S", command=self.save_project)
        m_file.add_command(label="项目另存为…",
                           accelerator="Ctrl+Shift+S", command=lambda: self.save_project(save_as=True))
        m_file.add_separator()
        m_file.add_command(label="导出简谱纯文本 (.txt)…", command=self.save_file_as)
        m_file.add_command(label="预览并下载完整伴奏谱（含歌词与即兴伴奏）…",
                           command=self.open_full_score_preview)
        m_file.add_command(label="直接导出专业乐谱 PDF / PNG / SVG / MusicXML…",
                           command=self.export_pro_score)
        m_file.add_command(label="导出 MIDI…", command=self.export_midi)
        m_file.add_separator()
        m_file.add_command(label="退出", command=self._on_close)
        bar.add_cascade(label="文件", menu=m_file)

        m_edit = tk.Menu(bar, tearoff=0)
        m_edit.add_command(label="撤销谱面编辑", accelerator="Ctrl+Z", command=self.undo_score)
        m_edit.add_command(label="重做谱面编辑", accelerator="Ctrl+Y", command=self.redo_score)
        m_edit.add_separator()
        m_edit.add_command(label="🔍 选中原图重识当前小节…", command=self._open_re_recognize_bar)
        m_edit.add_command(label="⚙ VLM 多模态识谱精修设置…", command=self._open_vlm_settings)
        m_edit.add_separator()
        m_edit.add_command(label="在当前位置插入小节线 (|)", command=self._split_bar_at_selection)
        m_edit.add_command(label="删除当前小节后小节线（合并下节）", command=self._merge_bar_next)
        m_edit.add_command(label="修改当前小节拍号…", command=self._edit_bar_meter)
        m_edit.add_command(label="按主拍号重排全部小节线", command=self._rebar_by_meter)
        m_edit.add_separator()
        m_edit.add_command(label="复制当前小节", command=self._copy_bar)
        m_edit.add_command(label="粘贴到当前小节", command=self._paste_bar)
        m_edit.add_separator()
        m_edit.add_command(label="整曲下降八度 (-12 半音)",
                           command=lambda: self.transpose_all(-12, "all"))
        m_edit.add_command(label="整曲升高八度 (+12 半音)",
                           command=lambda: self.transpose_all(12, "all"))
        m_edit.add_command(label="整体移调（自定义半音数）…",
                           command=self.transpose_dialog)
        m_edit.add_separator()
        m_edit.add_command(label="仅右手旋律降八度 (-12)",
                           command=lambda: self.transpose_all(-12, "rh"))
        m_edit.add_command(label="仅右手旋律升八度 (+12)",
                           command=lambda: self.transpose_all(12, "rh"))
        m_edit.add_command(label="仅左手伴奏降八度 (-12)",
                           command=lambda: self.transpose_all(-12, "lh"))
        m_edit.add_command(label="仅左手伴奏升八度 (+12)",
                           command=lambda: self.transpose_all(12, "lh"))
        m_edit.add_separator()
        m_edit.add_command(label="还原全部左手为自动伴奏",
                           command=lambda: self._reset_custom_lh(bar=None))
        m_edit.add_command(label="重新自动配和弦（忽略 @chords）",
                           command=lambda: self.arrange_now(force_auto=True))
        bar.add_cascade(label="编辑", menu=m_edit)

        m_help = tk.Menu(bar, tearoff=0)
        m_help.add_command(label="简谱语法", command=self.show_syntax)
        m_help.add_command(label="使用说明", command=self.show_guide)
        m_help.add_command(label="关于", command=self.show_about)
        bar.add_cascade(label="帮助", menu=m_help)
        self.root.config(menu=bar)

    def _build_layout(self) -> None:
        self.root.title("hum2band · 简谱即兴伴奏")
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.root.geometry(f"{min(1320, sw - 40)}x{min(900, sh - 80)}")
        self.root.minsize(1040, 660)

        head = ttk.Frame(self.root, padding=(14, 8, 14, 2))
        head.grid(row=0, column=0, columnspan=2, sticky="ew")
        ttk.Label(head, text="hum2band", font=FONT_TITLE).pack(side="left")
        ttk.Label(head, text="  简谱 → 可编辑编排与即兴加花 → 音频｜全离线",
                  foreground="#5b6570").pack(side="left")
        self.backend_label = ttk.Label(head, text="", foreground="#5b6570")
        self.backend_label.pack(side="right")

        body = ttk.Frame(self.root, padding=(14, 4, 14, 6))
        body.grid(row=1, column=0, sticky="nsew")
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(1, weight=1)
        body.columnconfigure(0, weight=7, minsize=560)
        body.columnconfigure(1, weight=5, minsize=460)
        body.rowconfigure(0, weight=1)

        self._build_editor(body)
        self._build_side(body)

        self.log = tk.Text(self.root, height=4, font=FONT_MONO_S, wrap="none",
                           background="#fbfcfd", relief="flat", state="disabled")
        self.log.grid(row=2, column=0, sticky="nsew", padx=14, pady=(0, 2))
        sb = ttk.Scrollbar(self.root, orient="vertical", command=self.log.yview)
        sb.grid(row=2, column=1, sticky="ns", pady=(0, 2), padx=(0, 14))
        self.log.configure(yscrollcommand=sb.set)

        bar = ttk.Frame(self.root, padding=(14, 0, 14, 8))
        bar.grid(row=3, column=0, columnspan=2, sticky="ew")
        self.btn_play = ttk.Button(bar, text="▶ 播放成品", command=self.play, state="disabled")
        self.btn_play.pack(side="left")
        self.btn_stop = ttk.Button(bar, text="■ 停止", command=self.stop_all, state="normal")
        self.btn_stop.pack(side="left", padx=(8, 0))
        ttk.Button(bar, text="打开输出文件夹", command=self.open_folder).pack(
            side="left", padx=(8, 0))
        self.file_label = ttk.Label(bar, text="尚未生成", foreground="#5b6570")
        self.file_label.pack(side="left", padx=(14, 0))

    def _build_editor(self, parent: ttk.Frame) -> None:
        box = ttk.Labelframe(parent, text=" 双模式专业谱面编辑器（原谱与伴奏分离） ", padding=6)
        box.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        box.columnconfigure(0, weight=1)
        box.rowconfigure(1, weight=1)

        top = ttk.Frame(box)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        self.btn_import = ttk.Button(top, text="上传乐谱…",
                                     command=self.open_file)
        self.btn_import.pack(side="left")
        ttk.Button(top, text="📂 打开项目", style="Small.TButton",
                   command=self.open_project_dialog).pack(side="left", padx=(4, 0))
        ttk.Button(top, text="💾 保存项目", style="Small.TButton",
                   command=self.save_project).pack(side="left", padx=(3, 0))
        ttk.Button(top, text="新建空白", style="Small.TButton",
                   command=self.new_blank_score).pack(side="left", padx=(3, 0))
        ttk.Label(top, text="识谱", font=FONT_UI_S, foreground="#5b6570").pack(
            side="left", padx=(6, 2))
        self.omr_mode_var = tk.StringVar(value=OMR_ITEMS[0][0])
        ttk.Combobox(top, textvariable=self.omr_mode_var, state="readonly", width=12,
                     values=[x[0] for x in OMR_ITEMS]).pack(side="left")
        ttk.Label(top, text="示例:").pack(side="left", padx=(6, 0))
        self.example_var = tk.StringVar()
        self.example_box = ttk.Combobox(top, textvariable=self.example_var,
                                        state="readonly", width=9,
                                        values=self._example_names())
        self.example_box.pack(side="left")
        self.example_box.bind("<<ComboboxSelected>>", lambda _e: self._load_example())

        nb = ttk.Notebook(box)
        nb.grid(row=1, column=0, sticky="nsew")
        self.left_nb = nb

        self.tab_pure = ttk.Frame(nb, padding=4)
        nb.add(self.tab_pure, text=" ① 原谱编辑器(纯简谱·无伴奏) ")
        self._build_pure_tab(self.tab_pure)

        self.tab_accomp = ttk.Frame(nb, padding=4)
        nb.add(self.tab_accomp, text=" ② 伴奏编辑器(仅改伴奏·锁原谱) ")
        self._build_score_tab(self.tab_accomp)

        self.tab_text = ttk.Frame(nb, padding=4)
        nb.add(self.tab_text, text=" ③ 简谱源码 ")
        self._build_text_tab(self.tab_text)

        nb.bind("<<NotebookTabChanged>>", lambda _e: self._on_tab_changed())

    def _active_tab_kind(self) -> str:
        try:
            cur = self.left_nb.select()
        except Exception:
            return "pure"
        if cur == str(self.tab_pure):
            return "pure"
        if cur == str(self.tab_accomp):
            return "accomp"
        return "text"

    def _active_canvas(self) -> notation.NotationCanvas:
        return self.pure_notation if self._active_tab_kind() == "pure" else self.notation

    def _on_tab_changed(self) -> None:
        kind = self._active_tab_kind()
        if kind == "pure":
            self.sel_voice = "RH"
            self.sel_lh_auto = None
            if self.sel_note is not None and self.sel_note.voice == "LH":
                self.sel_note = None
        elif kind == "accomp":
            # 切入伴奏编辑器时自动聚焦左手，确保原谱受保护
            self.sel_voice = "LH"
            if self.sel_note is not None and self.sel_note.voice != "LH":
                self.sel_note = None
        self._update_note_tools()
        self._refresh_notation()

    def _guard_rh_edit(self, reason: str = "修改原谱") -> bool:
        """铁律保护：在②伴奏编辑器中严禁改动原谱主旋律，任何原谱改动仅允许在①原谱编辑器进行。"""
        if self._active_tab_kind() == "accomp":
            msg = f"🔒 原谱受保护：如需{reason}，请切回『① 原谱编辑器』；此处仅修改伴奏。"
            self.note_label.configure(text="🔒 原谱受保护(请去①改原谱)", foreground="#b05a1a")
            self._log(msg)
            return False
        return True

    def _build_pure_tab(self, view: ttk.Frame) -> None:
        """① 纯简谱原谱编辑器：零伴奏展示、识谱校对、从零手打简谱 + 全套专业音乐符号 + 底部重新生成伴奏。"""
        view.columnconfigure(0, weight=1)
        view.rowconfigure(1, weight=1)

        bar = ttk.Frame(view)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 3))
        ttk.Label(bar, text="显示").pack(side="left")
        self.mode_var = tk.StringVar(value="jianpu")
        ttk.Radiobutton(bar, text="简谱", value="jianpu", variable=self.mode_var,
                        command=self._set_view_mode).pack(side="left", padx=(4, 0))
        ttk.Radiobutton(bar, text="五线谱", value="staff", variable=self.mode_var,
                        command=self._set_view_mode).pack(side="left")
        ttk.Button(bar, text="－", width=3, command=lambda: self._zoom(-1)).pack(
            side="left", padx=(6, 0))
        ttk.Button(bar, text="＋", width=3, command=lambda: self._zoom(1)).pack(
            side="left", padx=(2, 0))
        ttk.Button(bar, text="撤销", style="Small.TButton",
                   command=self.undo_score).pack(side="left", padx=(6, 0))
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=5, pady=2)
        ttk.Label(bar, text="原谱移调", font=FONT_UI_S, foreground="#2f6f52").pack(side="left")
        ttk.Button(bar, text="↓8度", style="Small.TButton", width=4,
                   command=lambda: self.transpose_all(-12, "rh")).pack(side="left", padx=(3, 0))
        ttk.Button(bar, text="↑8度", style="Small.TButton", width=4,
                   command=lambda: self.transpose_all(12, "rh")).pack(side="left", padx=(2, 0))
        ttk.Button(bar, text="降半音", style="Small.TButton", width=5,
                   command=lambda: self.transpose_all(-1, "all")).pack(side="left", padx=(2, 0))
        ttk.Button(bar, text="升半音", style="Small.TButton", width=5,
                   command=lambda: self.transpose_all(1, "all")).pack(side="left", padx=(2, 0))
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=5, pady=2)
        self.btn_src_img_pure = ttk.Button(bar, text="对照原图", style="Small.TButton",
                                           state="disabled", command=self._toggle_source_image)
        self.btn_src_img_pure.pack(side="left")
        ttk.Button(bar, text="▶ 仅听原谱", style="Small.TButton",
                   command=self._play_pure_melody).pack(side="left", padx=(4, 0))
        ttk.Button(bar, text="■", style="Small.TButton", width=2,
                   command=self._stop_preview).pack(side="left", padx=(2, 0))
        ttk.Checkbutton(bar, text="执行反复", variable=self.follow_repeats_var).pack(
            side="left", padx=(6, 0))

        cwrap = ttk.Frame(view)
        cwrap.grid(row=1, column=0, sticky="nsew")
        cwrap.columnconfigure(0, weight=1)
        cwrap.rowconfigure(0, weight=1)
        self.pure_notation = notation.NotationCanvas(
            cwrap, self._pure_pick, on_double=self._pure_double_pick, on_right=self._pure_right_pick)
        pcvs = self.pure_notation.canvas
        pcvs.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(cwrap, orient="vertical", command=pcvs.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        hsb = ttk.Scrollbar(cwrap, orient="horizontal", command=pcvs.xview)
        hsb.grid(row=1, column=0, sticky="ew")
        pcvs.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        pcvs.bind("<MouseWheel>", lambda e: self._on_canvas_wheel(pcvs, e))
        pcvs.configure(takefocus=True)
        pcvs.bind("<Delete>", lambda _e: self._on_pure_delete_key())
        pcvs.bind("<BackSpace>", lambda _e: self._on_pure_delete_key())
        pcvs.bind("<Up>", lambda _e: self._nav_move("up"))
        pcvs.bind("<Down>", lambda _e: self._nav_move("down"))
        pcvs.bind("<Left>", lambda _e: self._nav_move("left"))
        pcvs.bind("<Right>", lambda _e: self._nav_move("right"))
        pcvs.bind("<Control-Up>", lambda _e: self._pure_note_edit("sharp"))
        pcvs.bind("<Control-Down>", lambda _e: self._pure_note_edit("flat"))
        pcvs.bind("<Alt-Up>", lambda _e: self._pure_note_edit("up5"))
        pcvs.bind("<Alt-Down>", lambda _e: self._pure_note_edit("down5"))
        pcvs.bind("<Shift-Up>", lambda _e: self._pure_note_edit("up8"))
        pcvs.bind("<Shift-Down>", lambda _e: self._pure_note_edit("down8"))
        pcvs.bind("<Shift-Left>", lambda _e: self._on_pure_shift_lr(-1))
        pcvs.bind("<Shift-Right>", lambda _e: self._on_pure_shift_lr(1))
        pcvs.bind("<Return>", lambda _e: self._on_pure_enter_key())
        pcvs.bind("<F2>", lambda _e: self._on_pure_enter_key())
        pcvs.bind("<plus>", lambda _e: self._pure_note_edit("long"))
        pcvs.bind("<equal>", lambda _e: self._pure_note_edit("long"))
        pcvs.bind("<minus>", lambda _e: self._pure_note_edit("short"))
        pcvs.bind("<parenleft>", lambda _e: self._toggle_symbol("slur_start"))
        pcvs.bind("<parenright>", lambda _e: self._toggle_symbol("slur_end"))
        pcvs.bind("<space>", lambda _e: self._toggle_pure_preview())
        pcvs.bind("<Control-z>", lambda _e: self.undo_score())
        pcvs.bind("<Control-y>", lambda _e: self.redo_score())
        for d in "01234567":
            pcvs.bind(f"<Key-{d}>", lambda _e, deg=int(d): self._pure_input_degree(deg))
            pcvs.bind(f"<KP_{d}>", lambda _e, deg=int(d): self._pure_input_degree(deg))

        # ---- 原谱精修编辑栏（5 行：音高8度/5度/半音 + 时值64分~全音符 + 符号 + 小节/重识 + 歌词） ----
        dock = ttk.Frame(view, padding=(0, 4, 0, 0))
        dock.grid(row=2, column=0, sticky="ew")
        dock.columnconfigure(0, weight=1)

        # 行 1：方向键切换状态 + 音高调整（-8度/-5度/-半音/+半音/+5度/+8度/休止）+ 插入/删音/+小节
        r1 = ttk.Frame(dock)
        r1.grid(row=0, column=0, sticky="ew")
        ttk.Button(r1, text="◀", style="Small.TButton", width=2,
                   command=lambda: self._nav_move("left")).pack(side="left")
        ttk.Button(r1, text="▶", style="Small.TButton", width=2,
                   command=lambda: self._nav_move("right")).pack(side="left", padx=(2, 4))
        self.pure_note_label = ttk.Label(r1, text="原谱 · 第 1 节", width=16,
                                         foreground="#2f6f52", font=FONT_UI_S)
        self.pure_note_label.pack(side="left")
        ttk.Label(r1, text="音高:", font=FONT_UI_S, foreground="#5b6570").pack(side="left", padx=(2, 2))
        self.pure_note_buttons: list[ttk.Button] = []
        for text, act, w in PITCH_STEP_BUTTONS:
            b = ttk.Button(r1, text=text, style="Small.TButton", width=w,
                           state="disabled", command=lambda a=act: self._pure_note_edit(a))
            b.pack(side="left", padx=(2, 0))
            self.pure_note_buttons.append(b)
        ttk.Separator(r1, orient="vertical").pack(side="left", fill="y", padx=5, pady=2)
        ttk.Button(r1, text="前插", style="Small.TButton", width=4,
                   command=lambda: self._pure_note_edit("insert_before")).pack(side="left", padx=(2, 0))
        ttk.Button(r1, text="后插", style="Small.TButton", width=4,
                   command=lambda: self._pure_note_edit("insert")).pack(side="left", padx=(2, 0))
        b_pdel = ttk.Button(r1, text="删音", style="Small.TButton", width=4,
                            state="disabled", command=lambda: self._pure_note_edit("delete"))
        b_pdel.pack(side="left", padx=(2, 0))
        self.pure_note_buttons.append(b_pdel)
        ttk.Button(r1, text="+小节", style="Small.TButton", width=5,
                   command=self._append_empty_bar).pack(side="left", padx=(3, 0))

        # 行 2：时值直选（64分 / 32分 / 16分 / 8分 / 4分 / 2分 / 全 + 附点）+ 手打连输开关
        r2 = ttk.Frame(dock)
        r2.grid(row=1, column=0, sticky="ew", pady=(3, 0))
        ttk.Label(r2, text="时值:", font=FONT_UI_S, foreground="#5b6570").pack(side="left")
        self.pure_dur_buttons: dict[float, ttk.Button] = {}
        for dur_val, lbl in NOTE_DUR_BUTTONS:
            b = ttk.Button(r2, text=lbl, style="Small.TButton", width=5 if len(lbl) >= 3 else 4,
                           command=lambda dv=dur_val: self._pure_set_dur(dv))
            b.pack(side="left", padx=(2, 0))
            self.pure_dur_buttons[dur_val] = b
        self.btn_pure_dot = ttk.Button(r2, text="附点 ·", style="Small.TButton", width=5,
                                       state="disabled", command=self._pure_toggle_dot)
        self.btn_pure_dot.pack(side="left", padx=(5, 0))
        self.pure_note_buttons.append(self.btn_pure_dot)
        ttk.Separator(r2, orient="vertical").pack(side="left", fill="y", padx=6, pady=2)
        self.append_mode_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(r2, text="手打连输(按0-7)", variable=self.append_mode_var).pack(
            side="left", padx=(2, 4))
        ttk.Label(r2, text="↑↓←→键移动选中", font=FONT_UI_S, foreground="#7a838c").pack(side="right", padx=(4, 2))

        # 行 3：全套专业音乐符号（连音线/延长号/跳音/重音/三连音/倚音/力度/反复小节线/房子）
        r3 = ttk.Frame(dock)
        r3.grid(row=2, column=0, sticky="ew", pady=(3, 0))
        ttk.Label(r3, text="符号：", font=FONT_UI_S, foreground="#2c5f8a").pack(side="left")
        self.sym_buttons: dict[str, ttk.Button] = {}
        for key, lbl, cmd in (
            ("slur_pair", "连两音(· ·)", self._toggle_slur_pair),
            ("slur_start", "连起(", lambda: self._toggle_symbol("slur_start")),
            ("slur_end", "连止)", lambda: self._toggle_symbol("slur_end")),
            ("fermata", "延长𝄐", lambda: self._toggle_symbol("fermata")),
            ("staccato", "跳音▼", lambda: self._toggle_symbol("staccato")),
            ("accent", "重音>", lambda: self._toggle_symbol("accent")),
            ("tuplet", "三连音", self._toggle_triplet),
            ("grace", "倚音…", self._edit_grace_dialog),
        ):
            b = ttk.Button(r3, text=lbl, style="Small.TButton", command=cmd)
            b.pack(side="left", padx=(2, 0))
            self.sym_buttons[key] = b
        ttk.Label(r3, text="力度", font=FONT_UI_S, foreground="#5b6570").pack(side="left", padx=(5, 1))
        self.pure_dyn_var = tk.StringVar(value="无")
        cb_dyn = ttk.Combobox(r3, textvariable=self.pure_dyn_var, state="readonly", width=3,
                              values=DYN_ITEMS)
        cb_dyn.pack(side="left")
        cb_dyn.bind("<<ComboboxSelected>>", lambda _e: self._apply_note_dynamic())
        ttk.Label(r3, text="线", font=FONT_UI_S, foreground="#5b6570").pack(side="left", padx=(4, 1))
        self.pure_barline_var = tk.StringVar(value=BARLINE_ITEMS[0][0])
        cb_bl = ttk.Combobox(r3, textvariable=self.pure_barline_var, state="readonly", width=7,
                             values=[x[0] for x in BARLINE_ITEMS])
        cb_bl.pack(side="left")
        cb_bl.bind("<<ComboboxSelected>>", lambda _e: self._apply_barline_style())
        self.pure_volta_var = tk.StringVar(value=VOLTA_ITEMS[0][0])
        cb_vlt = ttk.Combobox(r3, textvariable=self.pure_volta_var, state="readonly", width=5,
                              values=[x[0] for x in VOLTA_ITEMS])
        cb_vlt.pack(side="left", padx=(2, 0))
        cb_vlt.bind("<<ComboboxSelected>>", lambda _e: self._apply_bar_volta())

        # 行 4：本小节行内简谱文本速改 + 单节框选重识 + 专业小节线编辑
        r4 = ttk.Frame(dock)
        r4.grid(row=3, column=0, sticky="ew", pady=(3, 0))
        self.pure_bar_edit_lbl = ttk.Label(r4, text="原谱第 1 节", font=FONT_UI_S, foreground="#2f6f52")
        self.pure_bar_edit_lbl.pack(side="left")
        self.pure_bar_edit_var = tk.StringVar(value="")
        self.pure_bar_edit_entry = ttk.Entry(r4, textvariable=self.pure_bar_edit_var,
                                             font=FONT_MONO, width=22)
        self.pure_bar_edit_entry.pack(side="left", fill="x", expand=True, padx=(4, 4))
        self.pure_bar_edit_entry.bind("<Return>", lambda _e: self._apply_pure_bar_edit())
        ttk.Button(r4, text="改本节", style="Small.TButton",
                   command=self._apply_pure_bar_edit).pack(side="left")
        self.btn_refine_bar = ttk.Button(r4, text="🔍重识本节", style="Small.TButton",
                                         command=self._open_re_recognize_bar)
        self.btn_refine_bar.pack(side="left", padx=(3, 0))
        ttk.Button(r4, text="插线|", style="Small.TButton",
                   command=self._split_bar_at_selection).pack(side="left", padx=(3, 0))
        ttk.Button(r4, text="合并下节", style="Small.TButton",
                   command=self._merge_bar_next).pack(side="left", padx=(2, 0))
        ttk.Button(r4, text="拍号", style="Small.TButton",
                   command=self._edit_bar_meter).pack(side="left", padx=(2, 0))
        ttk.Button(r4, text="复制", style="Small.TButton",
                   command=self._copy_bar).pack(side="left", padx=(2, 0))
        ttk.Button(r4, text="粘贴", style="Small.TButton",
                   command=self._paste_bar).pack(side="left", padx=(2, 0))

        # 行 5：歌词逐音速改（换字 / 删字 / 单字改位置 / 整节或全曲左移右移）
        r5 = ttk.Frame(dock)
        r5.grid(row=4, column=0, sticky="ew", pady=(3, 0))
        ttk.Label(r5, text="歌词:", font=FONT_UI_S, foreground="#2f6f52").pack(side="left")
        self.pure_verse_var = tk.StringVar(value="第1段")
        self.pure_verse_box = ttk.Combobox(
            r5, textvariable=self.pure_verse_var, state="readonly", width=5,
            values=["第1段", "第2段", "+新增段"],
        )
        self.pure_verse_box.pack(side="left")
        self.pure_verse_box.bind("<<ComboboxSelected>>", lambda _e: self._on_verse_select())
        self.pure_lyr_var = tk.StringVar(value="")
        self.pure_lyr_entry = ttk.Entry(r5, textvariable=self.pure_lyr_var, font=FONT_UI_S, width=8)
        self.pure_lyr_entry.pack(side="left", padx=(3, 2))
        self.pure_lyr_entry.bind("<Return>", lambda _e: self._apply_note_lyric(advance=True))
        ttk.Button(r5, text="换字→", style="Small.TButton",
                   command=lambda: self._apply_note_lyric(advance=True)).pack(side="left")
        ttk.Button(r5, text="删此字", style="Small.TButton",
                   command=self._delete_current_lyric).pack(side="left", padx=(2, 0))
        ttk.Separator(r5, orient="vertical").pack(side="left", fill="y", padx=4, pady=2)
        ttk.Button(r5, text="←移此字", style="Small.TButton",
                   command=lambda: self._move_single_lyric(-1)).pack(side="left")
        ttk.Button(r5, text="移此字→", style="Small.TButton",
                   command=lambda: self._move_single_lyric(1)).pack(side="left", padx=(2, 0))
        ttk.Separator(r5, orient="vertical").pack(side="left", fill="y", padx=4, pady=2)
        ttk.Button(r5, text="←推本节", style="Small.TButton",
                   command=lambda: self._shift_lyric(-1, "bar")).pack(side="left")
        ttk.Button(r5, text="推本节→", style="Small.TButton",
                   command=lambda: self._shift_lyric(1, "bar")).pack(side="left", padx=(2, 0))
        ttk.Button(r5, text="←推全曲", style="Small.TButton",
                   command=lambda: self._shift_lyric(-1, "song")).pack(side="left", padx=(3, 0))
        ttk.Button(r5, text="推全曲→", style="Small.TButton",
                   command=lambda: self._shift_lyric(1, "song")).pack(side="left", padx=(2, 0))
        ttk.Button(r5, text="整节…", style="Small.TButton",
                   command=self._edit_bar_lyrics_dialog).pack(side="left", padx=(3, 0))

        # ---- 底部醒目动作条：原谱保护声明 + 一键生成/重新生成伴奏 ----
        cta = ttk.Frame(view, padding=(0, 6, 0, 2))
        cta.grid(row=3, column=0, sticky="ew")
        ttk.Label(
            cta,
            text="🔒 仅你可修改原谱｜伴奏生成只创作伴奏，绝不改动你的原简谱",
            font=FONT_UI_S, foreground="#2f6f52",
        ).pack(side="left")
        self.btn_regen_from_pure = ttk.Button(
            cta, text="✨ 确认原谱 → 生成 / 重新生成伴奏",
            style="Accent.TButton",
            command=lambda: self.regenerate_accompaniment(switch_tab=True),
        )
        self.btn_regen_from_pure.pack(side="right")

    def _build_score_tab(self, view: ttk.Frame) -> None:
        """② 伴奏编排编辑器：查看双行全谱，专注修改和弦与左手伴奏；原谱主旋律只读受保护。"""
        view.columnconfigure(0, weight=1)
        view.rowconfigure(1, weight=1)

        bar = ttk.Frame(view)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 3))
        ttk.Label(bar, text="显示").pack(side="left")
        ttk.Radiobutton(bar, text="简谱", value="jianpu", variable=self.mode_var,
                        command=self._set_view_mode).pack(side="left", padx=(4, 0))
        ttk.Radiobutton(bar, text="五线谱", value="staff", variable=self.mode_var,
                        command=self._set_view_mode).pack(side="left")
        ttk.Button(bar, text="－", width=3, command=lambda: self._zoom(-1)).pack(
            side="left", padx=(6, 0))
        ttk.Button(bar, text="＋", width=3, command=lambda: self._zoom(1)).pack(
            side="left", padx=(2, 0))
        ttk.Button(bar, text="撤销", style="Small.TButton",
                   command=self.undo_score).pack(side="left", padx=(6, 0))
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6, pady=2)
        ttk.Label(bar, text="左手伴奏移动", font=FONT_UI_S, foreground="#2c5f8a").pack(side="left")
        ttk.Button(bar, text="↓8度", style="Small.TButton", width=4,
                   command=lambda: self.transpose_all(-12, "lh")).pack(side="left", padx=(4, 0))
        ttk.Button(bar, text="↑8度", style="Small.TButton", width=4,
                   command=lambda: self.transpose_all(12, "lh")).pack(side="left", padx=(2, 0))
        ttk.Button(bar, text="降半音", style="Small.TButton", width=5,
                   command=lambda: self.transpose_all(-1, "lh")).pack(side="left", padx=(2, 0))
        ttk.Button(bar, text="升半音", style="Small.TButton", width=5,
                   command=lambda: self.transpose_all(1, "lh")).pack(side="left", padx=(2, 0))
        ttk.Button(bar, text="👁 预览/下载伴奏谱(简谱/五线谱)", style="Small.TButton",
                   command=self.open_full_score_preview).pack(side="right", padx=(6, 0))
        ttk.Label(bar, text="🔒原谱锁定", font=FONT_UI_S, foreground="#2f6f52").pack(side="right")

        cwrap = ttk.Frame(view)
        cwrap.grid(row=1, column=0, sticky="nsew")
        cwrap.columnconfigure(0, weight=1)
        cwrap.rowconfigure(0, weight=1)
        self.notation = notation.NotationCanvas(
            cwrap, self._pick, on_double=self._double_pick, on_right=self._right_pick)
        cvs = self.notation.canvas
        cvs.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(cwrap, orient="vertical", command=cvs.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        hsb = ttk.Scrollbar(cwrap, orient="horizontal", command=cvs.xview)
        hsb.grid(row=1, column=0, sticky="ew")
        cvs.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        cvs.bind("<MouseWheel>", lambda e: self._on_canvas_wheel(cvs, e))
        cvs.configure(takefocus=True)
        cvs.bind("<Delete>", lambda _e: self._note_edit("delete"))
        cvs.bind("<BackSpace>", lambda _e: self._note_edit("delete"))
        cvs.bind("<Up>", lambda _e: self._nav_move("up"))
        cvs.bind("<Down>", lambda _e: self._nav_move("down"))
        cvs.bind("<Left>", lambda _e: self._nav_move("left"))
        cvs.bind("<Right>", lambda _e: self._nav_move("right"))
        cvs.bind("<Control-Up>", lambda _e: self._note_edit("sharp"))
        cvs.bind("<Control-Down>", lambda _e: self._note_edit("flat"))
        cvs.bind("<Alt-Up>", lambda _e: self._note_edit("up5"))
        cvs.bind("<Alt-Down>", lambda _e: self._note_edit("down5"))
        cvs.bind("<Shift-Up>", lambda _e: self._note_edit("up8"))
        cvs.bind("<Shift-Down>", lambda _e: self._note_edit("down8"))
        cvs.bind("<plus>", lambda _e: self._note_edit("long"))
        cvs.bind("<equal>", lambda _e: self._note_edit("long"))
        cvs.bind("<minus>", lambda _e: self._note_edit("short"))
        cvs.bind("<space>", lambda _e: self._toggle_preview())
        cvs.bind("<Control-z>", lambda _e: self.undo_score())
        cvs.bind("<Control-y>", lambda _e: self.redo_score())
        for d in "01234567":
            cvs.bind(f"<Key-{d}>", lambda _e, deg=int(d): self._set_note_degree(deg))
            cvs.bind(f"<KP_{d}>", lambda _e, deg=int(d): self._set_note_degree(deg))

        tr = ttk.Frame(view)
        tr.grid(row=2, column=0, sticky="ew", pady=(4, 0))
        ttk.Label(tr, text="从第").pack(side="left")
        self.start_bar_var = tk.IntVar(value=1)
        self.start_spin = ttk.Spinbox(tr, from_=1, to=999, width=4,
                                      textvariable=self.start_bar_var)
        self.start_spin.pack(side="left", padx=(4, 2))
        ttk.Label(tr, text="小节").pack(side="left")
        self.listen_mode_var = tk.StringVar(value=LISTEN_ITEMS[0][0])
        ttk.Combobox(tr, textvariable=self.listen_mode_var, state="readonly", width=9,
                     values=[x[0] for x in LISTEN_ITEMS]).pack(side="left", padx=(6, 0))
        self.btn_listen = ttk.Button(tr, text="▶ 试听", command=self._play_preview)
        self.btn_listen.pack(side="left", padx=(6, 0))
        ttk.Button(tr, text="■ 停止", command=self._stop_preview).pack(
            side="left", padx=(4, 0))
        ttk.Checkbutton(tr, text="执行反复", variable=self.follow_repeats_var).pack(
            side="left", padx=(6, 0))
        self.auto_listen_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(tr, text="边改边听", variable=self.auto_listen_var).pack(
            side="left", padx=(6, 0))
        self.preview_state = ttk.Label(tr, text="", foreground="#7a838c",
                                       font=FONT_UI_S)
        self.preview_state.pack(side="left", padx=(8, 0))

        # ---- 伴奏（左手/和弦）可视化速改面板（严禁改原谱，专注调优伴奏） ----
        dock = ttk.Frame(view, padding=(0, 4, 0, 0))
        dock.grid(row=3, column=0, sticky="ew")
        dock.columnconfigure(0, weight=1)

        r1 = ttk.Frame(dock)
        r1.grid(row=0, column=0, sticky="ew")
        ttk.Button(r1, text="◀", style="Small.TButton", width=2,
                   command=lambda: self._nav_move("left")).pack(side="left")
        ttk.Button(r1, text="▶", style="Small.TButton", width=2,
                   command=lambda: self._nav_move("right")).pack(side="left", padx=(2, 6))
        self.note_label = ttk.Label(r1, text="点击下方伴奏音符或和弦编辑", width=20,
                                    foreground="#2c5f8a", font=FONT_UI_S)
        self.note_label.pack(side="left")
        ttk.Label(r1, text="左手音高:", font=FONT_UI_S, foreground="#5b6570").pack(side="left", padx=(2, 2))
        self.note_buttons: list[ttk.Button] = []
        for text, act, w in PITCH_STEP_BUTTONS:
            b = ttk.Button(r1, text=text, style="Small.TButton", width=w,
                           state="disabled", command=lambda a=act: self._note_edit(a))
            b.pack(side="left", padx=(2, 0))
            self.note_buttons.append(b)
        self.btn_invert = ttk.Button(r1, text="转位", style="Small.TButton", width=4,
                                     state="disabled", command=lambda: self._note_edit("invert"))
        self.btn_invert.pack(side="left", padx=(4, 0))

        r2 = ttk.Frame(dock)
        r2.grid(row=1, column=0, sticky="ew", pady=(3, 0))
        ttk.Label(r2, text="左手时值:", font=FONT_UI_S, foreground="#5b6570").pack(side="left")
        self.dur_buttons: dict[float, ttk.Button] = {}
        for dur_val, lbl in NOTE_DUR_BUTTONS:
            b = ttk.Button(r2, text=lbl, style="Small.TButton", width=5 if len(lbl) >= 3 else 4,
                           state="disabled",
                           command=lambda dv=dur_val: self._set_note_dur(dv))
            b.pack(side="left", padx=(2, 0))
            self.dur_buttons[dur_val] = b
            self.note_buttons.append(b)
        self.btn_lh_dot = ttk.Button(r2, text="附点 ·", style="Small.TButton", width=5,
                                     state="disabled", command=self._toggle_note_dot)
        self.btn_lh_dot.pack(side="left", padx=(4, 0))
        self.note_buttons.append(self.btn_lh_dot)
        ttk.Separator(r2, orient="vertical").pack(side="left", fill="y", padx=5, pady=2)
        ttk.Button(r2, text="前插左手", style="Small.TButton",
                   command=lambda: self._note_edit("insert_before")).pack(side="left", padx=(2, 0))
        ttk.Button(r2, text="后插左手", style="Small.TButton",
                   command=lambda: self._note_edit("insert")).pack(side="left", padx=(2, 0))
        b_del = ttk.Button(r2, text="删左手", style="Small.TButton",
                           state="disabled", command=lambda: self._note_edit("delete"))
        b_del.pack(side="left", padx=(2, 0))
        self.note_buttons.append(b_del)
        self.btn_lh_auto = ttk.Button(r2, text="还原自动左手", style="Small.TButton",
                                      state="disabled",
                                      command=lambda: self._reset_custom_lh(bar=self.sel_bar))
        self.btn_lh_auto.pack(side="left", padx=(4, 0))

        r3 = ttk.Frame(dock)
        r3.grid(row=2, column=0, sticky="ew", pady=(4, 0))
        self.bar_edit_lbl = ttk.Label(r3, text="左手第 1 节", font=FONT_UI_S, foreground="#2c5f8a")
        self.bar_edit_lbl.pack(side="left")
        self.bar_edit_var = tk.StringVar(value="")
        self.bar_edit_entry = ttk.Entry(r3, textvariable=self.bar_edit_var, font=FONT_MONO, width=26)
        self.bar_edit_entry.pack(side="left", fill="x", expand=True, padx=(4, 4))
        self.bar_edit_entry.bind("<Return>", lambda _e: self._apply_bar_edit())
        ttk.Button(r3, text="改左手本节", style="Small.TButton",
                   command=self._apply_bar_edit).pack(side="left")
        ttk.Label(r3, text="和弦：", font=FONT_UI_S, foreground="#5b6570").pack(
            side="left", padx=(8, 0))
        self.bar_chord_var = tk.StringVar(value="")
        self.bar_chord_box = ttk.Combobox(r3, textvariable=self.bar_chord_var, width=9)
        self.bar_chord_box.pack(side="left", padx=(2, 2))
        self.bar_chord_box.bind("<<ComboboxSelected>>", lambda _e: self._apply_bar_chord())
        self.bar_chord_box.bind("<Return>", lambda _e: self._apply_bar_chord())
        ttk.Button(r3, text="应用", style="Small.TButton", width=4,
                   command=self._apply_bar_chord).pack(side="left")

        # 底部伴奏专属工具条 + 醒目『重新生成伴奏』按钮
        r4 = ttk.Frame(dock)
        r4.grid(row=3, column=0, sticky="ew", pady=(5, 0))
        ttk.Button(r4, text="🔄 重新生成伴奏（不改原谱）", style="Accent.TButton",
                   command=lambda: self.regenerate_accompaniment(switch_tab=False)).pack(side="left")
        ttk.Button(r4, text="🎲 换一版变奏", style="Small.TButton",
                   command=self._reroll).pack(side="left", padx=(6, 0))
        ttk.Separator(r4, orient="vertical").pack(side="left", fill="y", padx=6, pady=2)
        self.show_full_lh_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(r4, text="实谱左手", variable=self.show_full_lh_var,
                        command=self._refresh_notation).pack(side="left")
        self.btn_src_img = ttk.Button(r4, text="对照原图", style="Small.TButton",
                                      state="disabled", command=self._toggle_source_image)
        self.btn_src_img.pack(side="left", padx=(4, 0))
        ttk.Button(r4, text="改本节歌词…", style="Small.TButton",
                   command=self._edit_bar_lyrics_dialog).pack(side="left", padx=(4, 0))
        ttk.Button(r4, text="👁 预览/下载完整伴奏谱", style="Small.TButton",
                   command=self.open_full_score_preview).pack(side="left", padx=(4, 0))

    def _on_canvas_wheel(self, cvs: tk.Canvas, event: tk.Event) -> None:
        top_f, bot_f = cvs.yview()
        if top_f <= 0.0 and bot_f >= 1.0:
            return
        step = -1 if event.delta > 0 else 1
        cvs.yview_scroll(step, "units")

    def _build_text_tab(self, tab: ttk.Frame) -> None:
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)
        tip = ttk.Label(
            tab, foreground="#7a838c",
            text="| 小节线  |: :| 反复  (1 2) 连音线  1^ 延长号  1! 跳音  1> 重音  3(1 2 3) 三连音  {5} 倚音  [D:mf] 力度",
        )
        tip.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
        self.editor = tk.Text(tab, font=("Consolas", 11), wrap="none", undo=True,
                              background="#ffffff", relief="flat", padx=8, pady=6,
                              insertbackground="#2f8f5b")
        self.editor.grid(row=1, column=0, sticky="nsew")
        sb = ttk.Scrollbar(tab, orient="vertical", command=self.editor.yview)
        sb.grid(row=1, column=1, sticky="ns")
        self.editor.configure(yscrollcommand=sb.set)
        self.editor.bind("<<Modified>>", self._on_text_edit)

    def _build_side(self, parent: ttk.Frame) -> None:
        wrap = ttk.Frame(parent)
        wrap.grid(row=0, column=1, sticky="nsew")
        wrap.columnconfigure(0, weight=1)
        wrap.rowconfigure(0, weight=1)
        canvas = tk.Canvas(wrap, borderwidth=0, highlightthickness=0,
                           background="#f4f5f7")
        canvas.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(wrap, orient="vertical", command=canvas.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        canvas.configure(yscrollcommand=vsb.set)

        side = ttk.Frame(canvas)
        win = canvas.create_window((0, 0), window=side, anchor="nw")
        side.bind("<Configure>",
                  lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(win, width=e.width))

        def wheel(event: tk.Event) -> None:
            if isinstance(event.widget, (tk.Text, ttk.Entry, ttk.Combobox, ttk.Spinbox)):
                return
            if str(event.widget).startswith(str(canvas)):
                top_f, bot_f = canvas.yview()
                if top_f <= 0.0 and bot_f >= 1.0:
                    return
                canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

        canvas.bind_all("<MouseWheel>", wheel)
        side.columnconfigure(0, weight=1)

        # ---- ① 编排 ----
        arr = ttk.Labelframe(side, text=" ① 编排（和弦、乐器、织体均可直接修改） ", padding=8)
        arr.grid(row=0, column=0, sticky="ew")
        arr.columnconfigure(0, weight=1)

        row = ttk.Frame(arr)
        row.grid(row=0, column=0, sticky="ew")
        ttk.Button(row, text="解析并编排", command=self.arrange_now).pack(side="left")
        ttk.Button(row, text="自动重配", style="Small.TButton",
                   command=lambda: self.arrange_now(force_auto=True)).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="写入谱面", style="Small.TButton",
                   command=self.write_chords_to_score).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="重置", style="Small.TButton",
                   command=self.reset_arrange).pack(side="left", padx=(6, 0))

        self.arrange_status = ttk.Label(arr, text="就绪", foreground="#7a838c", font=FONT_UI_S)
        self.arrange_status.grid(row=1, column=0, sticky="w", pady=(4, 0))

        ttk.Label(arr, text="和弦（每行一小节，可直接编辑；支持 G7/Dm7/Fm 等，两和弦用 / 隔开）",
                  font=FONT_UI_S, foreground="#5b6570").grid(row=2, column=0, sticky="w",
                                                             pady=(4, 2))
        ch_frame = ttk.Frame(arr)
        ch_frame.grid(row=3, column=0, sticky="ew")
        ch_frame.columnconfigure(0, weight=1)
        self.chords = tk.Text(ch_frame, height=6, font=FONT_MONO, wrap="none",
                              background="#ffffff", relief="flat", padx=6, pady=4,
                              undo=True)
        self.chords.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(ch_frame, orient="vertical", command=self.chords.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.chords.configure(yscrollcommand=sb.set)
        self.chords.bind("<<Modified>>", self._on_chord_edit)

        # 快捷编制预设
        preset_row = ttk.Frame(arr)
        preset_row.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(preset_row, text="快捷编制：", font=FONT_UI_S,
                  foreground="#5b6570").pack(side="left")
        for pname, pdict in PRESETS:
            ttk.Button(preset_row, text=pname, style="Small.TButton",
                       command=lambda d=pdict: self._apply_preset(d)).pack(
                side="left", padx=(4, 0))

        parts = ttk.Frame(arr)
        parts.grid(row=5, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(parts, text="乐器：", font=FONT_UI_B).grid(row=0, column=0, sticky="w")
        self.part_vars: dict[str, tk.BooleanVar] = {}
        for i, (key, label, default) in enumerate(PART_ITEMS):
            var = tk.BooleanVar(value=default)
            self.part_vars[key] = var
            cb = ttk.Checkbutton(parts, text=label, variable=var,
                                 command=self._refresh_preview)
            cb.grid(row=0, column=1 + i, sticky="w", padx=(4, 4))

        opt = ttk.Frame(arr)
        opt.grid(row=6, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(opt, text="织体").pack(side="left")
        self.texture_var = tk.StringVar(value="自动")
        cb_tex = ttk.Combobox(opt, textvariable=self.texture_var, state="readonly", width=6,
                              values=[x[0] for x in TEXTURE_ITEMS])
        cb_tex.pack(side="left", padx=(3, 8))
        ttk.Label(opt, text="贝斯").pack(side="left")
        self.bass_var = tk.StringVar(value="自动")
        cb_bass = ttk.Combobox(opt, textvariable=self.bass_var, state="readonly", width=8,
                               values=[x[0] for x in BASS_ITEMS])
        cb_bass.pack(side="left", padx=(3, 8))
        ttk.Label(opt, text="鼓型").pack(side="left")
        self.drum_var = tk.StringVar(value="自动")
        cb_drum = ttk.Combobox(opt, textvariable=self.drum_var, state="readonly", width=5,
                               values=[x[0] for x in DRUM_ITEMS])
        cb_drum.pack(side="left", padx=(3, 8))
        ttk.Label(opt, text="即兴").pack(side="left")
        self.improv_var = tk.StringVar(value="适中")
        cb_imp = ttk.Combobox(opt, textvariable=self.improv_var, state="readonly", width=5,
                              values=[x[0] for x in IMPROV_ITEMS])
        cb_imp.pack(side="left", padx=(3, 0))
        for cb in (cb_tex, cb_bass, cb_drum, cb_imp):
            cb.bind("<<ComboboxSelected>>", lambda _e: self._refresh_preview())

        opt2 = ttk.Frame(arr)
        opt2.grid(row=7, column=0, sticky="ew", pady=(5, 0))
        ttk.Label(opt2, text="开口定音前奏：", font=FONT_UI_S, foreground="#2c5f8a").pack(side="left")
        self.intro_var = tk.StringVar(value=INTRO_ITEMS[0][0])
        cb_intro = ttk.Combobox(opt2, textvariable=self.intro_var, state="readonly", width=13,
                                values=[x[0] for x in INTRO_ITEMS])
        cb_intro.pack(side="left", padx=(2, 8))
        cb_intro.bind("<<ComboboxSelected>>", lambda _e: self._refresh_preview())
        ttk.Label(opt2, text="（开口前先给第一个音的相关和弦定音）",
                  font=FONT_UI_S, foreground="#7a838c").pack(side="left")

        self.preview_label = ttk.Label(arr, text="编排预览：—", font=FONT_UI_S,
                                       foreground="#2f6f52", wraplength=440)
        self.preview_label.grid(row=8, column=0, sticky="w", pady=(6, 0))

        # ---- ② 生成 ----
        gen = ttk.Labelframe(side, text=" ② 生成 ", padding=8)
        gen.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        gen.columnconfigure(1, weight=1)
        gen.columnconfigure(3, weight=1)

        ttk.Label(gen, text="风格").grid(row=0, column=0, sticky="w")
        self.style_var = tk.StringVar(value=STYLE_ITEMS[0][0])
        cb_style = ttk.Combobox(gen, textvariable=self.style_var, state="readonly", width=11,
                                values=[s[0] for s in STYLE_ITEMS])
        cb_style.grid(row=0, column=1, sticky="w", padx=(6, 10))
        cb_style.bind("<<ComboboxSelected>>", lambda _e: self._refresh_preview())

        ttk.Label(gen, text="速度").grid(row=0, column=2, sticky="w")
        self.tempo_var = tk.StringVar(value="0")
        sp_tempo = ttk.Spinbox(gen, from_=0, to=240, increment=2, width=7,
                               textvariable=self.tempo_var, command=self._refresh_preview)
        sp_tempo.grid(row=0, column=3, sticky="w", padx=(6, 0))
        sp_tempo.bind("<Return>", lambda _e: self._refresh_preview())
        sp_tempo.bind("<FocusOut>", lambda _e: self._refresh_preview())
        ttk.Label(gen, text="0=跟随谱面", font=FONT_UI_S,
                  foreground="#7a838c").grid(row=0, column=4, sticky="w", padx=(6, 0))

        ttk.Label(gen, text="种子").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.seed_var = tk.StringVar(value="0")
        sp_seed = ttk.Spinbox(gen, from_=0, to=9999, width=7,
                              textvariable=self.seed_var, command=self._refresh_preview)
        sp_seed.grid(row=1, column=1, sticky="w", padx=(6, 10), pady=(6, 0))
        sp_seed.bind("<Return>", lambda _e: self._refresh_preview())
        sp_seed.bind("<FocusOut>", lambda _e: self._refresh_preview())
        ttk.Button(gen, text="换一版变奏", style="Small.TButton",
                   command=self._reroll).grid(row=1, column=2, sticky="w", pady=(6, 0))
        ttk.Checkbutton(gen, text="执行反复记号", variable=self.follow_repeats_var).grid(
            row=1, column=3, columnspan=2, sticky="w", padx=(6, 0), pady=(6, 0))

        ttk.Label(gen, text="输出目录").grid(row=2, column=0, sticky="w", pady=(6, 0))
        self.out_var = tk.StringVar(value=OUT_DIR)
        ttk.Entry(gen, textvariable=self.out_var).grid(
            row=2, column=1, columnspan=3, sticky="ew", padx=(6, 6), pady=(6, 0))
        ttk.Button(gen, text="…", width=3, command=self.pick_outdir).grid(
            row=2, column=4, sticky="w", pady=(6, 0))

        btns = ttk.Frame(gen)
        btns.grid(row=3, column=0, columnspan=5, sticky="ew", pady=(10, 4))
        self.btn_gen = ttk.Button(btns, text="生成音频", style="Accent.TButton",
                                  command=self.generate, state="disabled")
        self.btn_gen.pack(side="left")
        self.btn_score_preview = ttk.Button(btns, text="👁 预览/下载伴奏谱",
                                            command=self.open_full_score_preview)
        self.btn_score_preview.pack(side="left", padx=(8, 0))
        self.btn_midi = ttk.Button(btns, text="导出 MIDI", command=self.export_midi,
                                   state="disabled")
        self.btn_midi.pack(side="left", padx=(8, 0))

        self.pbar = ttk.Progressbar(gen, mode="determinate", maximum=100)
        self.pbar.grid(row=4, column=0, columnspan=5, sticky="ew")
        self.status = ttk.Label(gen, text="就绪", foreground="#5b6570")
        self.status.grid(row=5, column=0, columnspan=5, sticky="w", pady=(4, 0))

        # ---- 自检 ----
        abox = ttk.Labelframe(side, text=" 自检指标（混音前测和声，混音后测电平与即兴合规） ",
                              padding=8)
        abox.grid(row=2, column=0, sticky="nsew", pady=(8, 0))
        abox.columnconfigure(0, weight=1)
        abox.rowconfigure(0, weight=1)
        self.analysis = tk.Text(abox, height=10, font=FONT_MONO_S, wrap="none",
                                background="#fbfcfd", relief="flat", state="disabled")
        self.analysis.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(abox, orient="vertical", command=self.analysis.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.analysis.configure(yscrollcommand=sb.set)

    def _bind_keys(self) -> None:
        self.root.bind("<Control-Return>", lambda _e: self.generate())
        self.root.bind("<Control-n>", lambda _e: self.new_blank_score())
        self.root.bind("<Control-r>", lambda _e: self.arrange_now())
        self.root.bind("<F5>", lambda _e: self._play_smart())
        self.root.bind("<Escape>", lambda _e: self.stop_all())
        self.root.bind("<Control-o>", lambda _e: self.open_file())
        self.root.bind("<Control-O>", lambda _e: self.open_project_dialog())
        self.root.bind("<Control-s>", lambda _e: self.save_project())
        self.root.bind("<Control-S>", lambda _e: self.save_project(save_as=True))
        self.root.bind("<Control-z>", lambda e: self._on_global_undo_redo(e, False))
        self.root.bind("<Control-Z>", lambda e: self._on_global_undo_redo(e, False))
        self.root.bind("<Control-y>", lambda e: self._on_global_undo_redo(e, True))
        self.root.bind("<Control-Y>", lambda e: self._on_global_undo_redo(e, True))
        # 全局上下左右方向键：只要当前焦点不在文本输入框/下拉框内，直接驱动谱面四向移动选中！
        for key_sym, direction in (("Up", "up"), ("Down", "down"), ("Left", "left"), ("Right", "right")):
            self.root.bind(f"<{key_sym}>", lambda e, d=direction: self._on_global_arrow(e, d))

    def _on_global_undo_redo(self, event: tk.Event, is_redo: bool) -> str | None:
        w = event.widget
        if w is not None:
            if w.winfo_class() in ("Entry", "TEntry", "Text", "TCombobox", "Combobox", "Spinbox", "TSpinbox"):
                return None
            if w.winfo_toplevel() is not self.root:
                return None
            if w in (self.pure_notation.canvas, self.notation.canvas):
                return None
        if self._active_tab_kind() not in ("pure", "accomp"):
            return None
        if is_redo:
            self.redo_score()
        else:
            self.undo_score()
        return "break"

    def _flush_pending_text(self) -> None:
        if self._text_job:
            try:
                self.root.after_cancel(self._text_job)
            except tk.TclError:
                pass
            self._text_job = None
            self._on_text_sync()

    # ------------------------------------------------------------ 小工具

    def _safe_int(self, var: tk.Variable, default: int = 0,
                  lo: int | None = None, hi: int | None = None) -> int:
        try:
            v = int(float(str(var.get()).strip()))
        except (tk.TclError, ValueError):
            v = default
        if lo is not None:
            v = max(lo, v)
        if hi is not None:
            v = min(hi, v)
        return v

    def _effective_score(self, base: jianpu.Score | None) -> jianpu.Score | None:
        """应用界面速度覆盖后的 Score 副本（不破坏原谱面速度）。"""
        if base is None:
            return None
        t_over = self._safe_int(self.tempo_var, 0, 0, 300)
        if t_over and t_over != base.tempo:
            sc = copy.copy(base)
            sc.tempo = max(20, t_over)
            return sc
        return base

    def _backend_line(self) -> str:
        b = render.backend_report()
        ok = all([b["sfizz"], b["fluidsynth"], b["soundfont"], b["ffmpeg"]])
        omr = "识谱环境(图片/PDF)就绪" if importer.omr_available() else "仅文本/XML/MIDI（未检测到 .venv-omr）"
        return (f" 渲染资源齐全 · {omr}。" if ok else f" 注意：缺少渲染资源 {b} · {omr}")

    def _example_names(self) -> list[str]:
        if not os.path.isdir(EXAMPLES):
            return []
        return [f for f in sorted(os.listdir(EXAMPLES)) if f.lower().endswith(".txt")]

    def _log(self, msg: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", msg.rstrip() + "\n")
        try:
            if int(self.log.index("end-1c").split(".")[0]) > 500:
                self.log.delete("1.0", "100.0")
        except (tk.TclError, ValueError):
            pass
        self.log.see("end")
        self.log.configure(state="disabled")
        _write_log(msg)

    def _set_readonly_text(self, widget: tk.Text, text: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.configure(state="disabled")

    def _set_chord_text(self, text: str) -> None:
        """更新和弦文本框，始终保持可编辑状态，并屏蔽 <<Modified>> 避免递归触发。"""
        self._suppress_chord_edit = True
        try:
            self.chords.configure(state="normal")
            self.chords.delete("1.0", "end")
            if text:
                self.chords.insert("1.0", text)
            self.chords.edit_modified(False)
        finally:
            self._suppress_chord_edit = False

    def _set_editor(self, text: str) -> None:
        self._suppress_edit = True
        try:
            self.editor.delete("1.0", "end")
            self.editor.insert("1.0", text)
            self.editor.edit_modified(False)
        finally:
            self._suppress_edit = False

    def _get_text(self, widget: tk.Text) -> str:
        return widget.get("1.0", "end-1c")

    def _apply_preset(self, preset: dict[str, bool]) -> None:
        for k, v in preset.items():
            if k in self.part_vars:
                self.part_vars[k].set(v)
        self._refresh_preview()

    def _reroll(self) -> None:
        nxt = (self._safe_int(self.seed_var, 0, 0, 9999) + 1) % 10000
        self.seed_var.set(str(nxt))
        self._log(f"变奏种子 → {nxt}")
        self._refresh_preview()

    def _load_example(self) -> None:
        if self.busy:
            messagebox.showinfo("正在忙", "请等当前识别或渲染任务完成。")
            return
        names = self._example_names()
        if not names:
            return
        name = self.example_var.get() or names[0]
        if name not in names:
            name = names[0]
        self.example_var.set(name)
        path = os.path.join(EXAMPLES, name)
        try:
            with open(path, encoding="utf-8-sig") as f:
                text = f.read()
        except OSError as e:
            self._log(f"读取示例失败：{e}")
            return
        self._reset_session_state(clear_source_img=True, clear_undo=True)
        self.current_text_path = path
        self.current_project_path = None
        self._dirty = False
        self.append_mode_var.set(False)
        self._set_editor(text)
        self._log(f"载入示例：{name}")
        self.arrange_now(quiet=True)
        self._update_window_title()

    # ------------------------------------------------------------ 文件与项目保存/打开

    def _update_window_title(self) -> None:
        sc = self.view_score or self.score
        t = (sc.title if sc else "") or "未命名"
        proj_tag = f" [{os.path.basename(self.current_project_path)}]" if self.current_project_path else ""
        dirty_tag = " *" if self._dirty else ""
        self.root.title(f"hum2band · {t}{proj_tag}{dirty_tag}")

    def _load_recent_projects(self) -> list[dict]:
        if not os.path.exists(RECENT_PROJECTS_PATH):
            return []
        try:
            with open(RECENT_PROJECTS_PATH, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return [x for x in data if isinstance(x, dict) and os.path.exists(str(x.get("path") or ""))]
        except Exception:
            pass
        return []

    def _record_recent_project(self, path: str, title: str, bars: int = 0) -> None:
        os.makedirs(OUT_DIR, exist_ok=True)
        abs_p = os.path.abspath(path)
        items = [x for x in self._load_recent_projects() if os.path.abspath(str(x.get("path") or "")) != abs_p]
        items.insert(0, {
            "path": abs_p,
            "title": title or os.path.splitext(os.path.basename(abs_p))[0],
            "bars": int(bars),
            "saved_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        })
        try:
            with open(RECENT_PROJECTS_PATH, "w", encoding="utf-8") as f:
                json.dump(items[:20], f, ensure_ascii=False, indent=2)
        except OSError:
            pass

    def _build_project_payload(self) -> dict:
        self._flush_pending_text()
        score = self.view_score or self.score
        if score is not None and self._active_tab_kind() != "text":
            self._sync_text_from_score(score)
        title = (score.title if score else "") or "未命名乐谱"
        bars = arrange.bar_count(score) if score else 0
        h_raw = [[c.name for c in bar] for bar in self.harmony] if self.harmony else []
        return {
            "version": 1,
            "saved_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "title": title,
            "bars": bars,
            "score_text": self._get_text(self.editor),
            "harmony": h_raw,
            "arrange_engine": self.arrange_engine,
            "source_image_path": self.source_image_path,
            "source_pages": list(self.source_pages),
            "bar_bboxes": list(self.bar_bboxes),
            "settings": {
                "style": self.style_var.get(),
                "texture": self.texture_var.get(),
                "bass": self.bass_var.get(),
                "drum": self.drum_var.get(),
                "improv": self.improv_var.get(),
                "intro": self.intro_var.get(),
                "tempo": self.tempo_var.get(),
                "seed": self.seed_var.get(),
                "parts": {k: bool(v.get()) for k, v in self.part_vars.items()},
                "follow_repeats": bool(self.follow_repeats_var.get()),
                "view_mode": self.view_mode,
                "sel_bar": int(self.sel_bar),
                "sel_verse": int(self.sel_verse),
            },
        }

    def save_project(self, save_as: bool = False) -> bool:
        """把当前乐谱（含音符、歌词、和弦、手工左手、编排参数与原图对照信息）保存为 .h2bproj 项目文件。"""
        self._flush_pending_text()
        score = self.view_score or self.score
        if score is None:
            messagebox.showinfo("提示", "当前没有可保存的乐谱。")
            return False
        os.makedirs(PROJECTS_DIR, exist_ok=True)
        path = None if save_as else self.current_project_path
        if not path:
            safe_title = "".join("_" if c in '<>:"/\\|?*' else c for c in (score.title or "未命名乐谱")).strip(" .") or "未命名乐谱"
            path = filedialog.asksaveasfilename(
                title="保存乐谱项目（下次打开可继续修改）",
                initialdir=PROJECTS_DIR,
                initialfile=f"{safe_title}.h2bproj",
                defaultextension=".h2bproj",
                filetypes=[("hum2band 乐谱项目", "*.h2bproj"), ("全部文件", "*.*")],
            )
            if not path:
                return False
        payload = self._build_project_payload()
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        except OSError as e:
            messagebox.showerror("保存项目失败", str(e))
            return False
        self.current_project_path = path
        self._dirty = False
        self._record_recent_project(path, payload["title"], payload["bars"])
        self._update_window_title()
        self.status.configure(text=f"已保存项目：{os.path.basename(path)}（下次可随时打开继续修改）")
        self._log(f"💾 已保存乐谱项目：{path}")
        return True

    def load_project(self, path: str) -> bool:
        """打开已保存的 .h2bproj 乐谱项目并完整恢复原谱、歌词、和弦、伴奏设置与原图框选信息。"""
        if self.busy:
            messagebox.showinfo("正在忙", "请等当前识别或渲染任务完成。")
            return False
        if not path or not os.path.exists(path):
            messagebox.showerror("打开失败", f"找不到项目文件：{path}")
            return False
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            text = str(data.get("score_text") or "")
            sc = jianpu.parse(text)
        except Exception as e:
            messagebox.showerror("项目损坏或无法读取", f"读取项目失败：{e}")
            return False

        self._reset_session_state(clear_source_img=True, clear_undo=True)
        self.current_project_path = os.path.abspath(path)
        self.current_text_path = None
        self._dirty = False

        # 恢复原图与逐小节裁剪框信息
        src_img = str(data.get("source_image_path") or "")
        src_pages = [p for p in (data.get("source_pages") or []) if isinstance(p, str) and os.path.exists(p)]
        if not src_img and src_pages:
            src_img = src_pages[0]
        self.source_image_path = src_img if (src_img and os.path.exists(src_img)) else ""
        self.source_pages = src_pages if src_pages else ([self.source_image_path] if self.source_image_path else [])
        self.bar_bboxes = list(data.get("bar_bboxes") or [])
        img_state = "normal" if self.source_image_path else "disabled"
        self.btn_src_img.configure(state=img_state)
        self.btn_src_img_pure.configure(state=img_state)

        # 恢复编排参数
        st = data.get("settings") or {}
        for attr, key in (
            ("style_var", "style"), ("texture_var", "texture"),
            ("bass_var", "bass"), ("drum_var", "drum"),
            ("improv_var", "improv"), ("intro_var", "intro"),
            ("tempo_var", "tempo"), ("seed_var", "seed"),
        ):
            val = st.get(key)
            if val is not None and hasattr(self, attr):
                try:
                    getattr(self, attr).set(str(val))
                except Exception:
                    pass
        for pk, pv in (st.get("parts") or {}).items():
            if pk in self.part_vars:
                self.part_vars[pk].set(bool(pv))
        if "follow_repeats" in st:
            self.follow_repeats_var.set(bool(st["follow_repeats"]))
        if st.get("view_mode") in ("jianpu", "staff"):
            self.view_mode = st["view_mode"]
            self.mode_var.set(self.view_mode)

        self.score = sc
        self.view_score = sc
        self.sel_bar = max(0, min(max(0, arrange.bar_count(sc) - 1), int(st.get("sel_bar") or 0)))
        self.sel_verse = max(1, int(st.get("sel_verse") or 1))
        self.start_bar_var.set(self.sel_bar + 1)
        self._set_editor(text)

        h_raw = data.get("harmony") or []
        bars = arrange.bar_count(sc)
        has_pitched = any(n.voice != "LH" and n.pitches for n in sc.notes)
        if h_raw and has_pitched:
            try:
                self.harmony = arrange.harmony_from_raw(h_raw, bars)
                self.arrange_engine = str(data.get("arrange_engine") or "已保存和弦")
            except Exception:
                self.harmony = arrange.assign_chords(sc)
                self.arrange_engine = "Viterbi 自动"
        else:
            self.harmony = arrange.assign_chords(sc) if has_pitched else None
            self.arrange_engine = "Viterbi 自动" if self.harmony else ""
        self.arranged_source = text.strip()
        self._fill_chord_editor()
        if self.harmony:
            self.arrange_status.configure(
                text=f"{len(self.harmony)} 小节 · {self.arrange_engine} · {sc.key} 调 {sc.meter[0]}/{sc.meter[1]}",
                foreground="#2f6f52",
            )
        else:
            self.arrange_status.configure(text="空白乐谱（录入音符后生成伴奏）", foreground="#7a838c")
            self.preview_label.configure(text="编排预览：—")
        self.btn_gen.configure(state="normal" if (self.harmony and not self.busy) else "disabled")
        self.btn_midi.configure(state="normal" if self.harmony else "disabled")
        self.left_nb.select(self.tab_pure)
        if self.harmony:
            self._refresh_preview(redraw_notation=True, trigger_listen=False)
        else:
            self._refresh_notation()
        self._update_note_tools()
        self._record_recent_project(path, sc.title, bars)
        self._update_window_title()
        self.status.configure(text=f"已打开项目「{sc.title}」（{bars} 小节），可继续修改")
        self._log(f"📂 已打开乐谱项目：{path}（{bars} 小节）")
        return True

    def open_project_dialog(self) -> None:
        """打开项目列表窗口：展示 projects/ 与最近保存的项目，一键打开继续编辑，亦可浏览任意目录。"""
        if self.busy:
            messagebox.showinfo("正在忙", "请等当前任务完成。")
            return
        os.makedirs(PROJECTS_DIR, exist_ok=True)
        # 汇总最近项目 + projects/ 目录下所有 .h2bproj
        seen: set[str] = set()
        entries: list[dict] = []
        for it in self._load_recent_projects():
            p = os.path.abspath(str(it.get("path") or ""))
            if os.path.exists(p) and p not in seen:
                seen.add(p)
                entries.append(it)
        try:
            for fn in sorted(os.listdir(PROJECTS_DIR)):
                if not fn.lower().endswith(".h2bproj"):
                    continue
                p = os.path.abspath(os.path.join(PROJECTS_DIR, fn))
                if p in seen:
                    continue
                seen.add(p)
                mtime = datetime.datetime.fromtimestamp(os.path.getmtime(p)).strftime("%Y-%m-%d %H:%M")
                title = os.path.splitext(fn)[0]
                bars = 0
                try:
                    with open(p, encoding="utf-8") as f:
                        d = json.load(f)
                    title = str(d.get("title") or title)
                    bars = int(d.get("bars") or 0)
                except Exception:
                    pass
                entries.append({"path": p, "title": title, "bars": bars, "saved_at": mtime})
        except OSError:
            pass

        if not entries:
            p = filedialog.askopenfilename(
                title="打开乐谱项目 (.h2bproj)",
                initialdir=PROJECTS_DIR,
                filetypes=[("hum2band 乐谱项目", "*.h2bproj"), ("全部文件", "*.*")],
            )
            if p:
                self.load_project(p)
            return

        dlg = tk.Toplevel(self.root)
        dlg.title("打开已保存的乐谱项目（继续编辑）")
        dlg.geometry("560x380")
        self._attach_owned_window(dlg)
        dlg.grab_set()

        frm = ttk.Frame(dlg, padding=12)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="双击或选中一个已保存的项目继续编辑：", font=FONT_UI_B).pack(anchor="w", pady=(0, 6))

        lb_wrap = ttk.Frame(frm)
        lb_wrap.pack(fill="both", expand=True)
        lb = tk.Listbox(lb_wrap, font=FONT_UI, activestyle="none", selectmode="browse")
        lb.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(lb_wrap, orient="vertical", command=lb.yview)
        sb.pack(side="right", fill="y")
        lb.configure(yscrollcommand=sb.set)

        for it in entries:
            b_str = f"{it['bars']}小节" if it.get("bars") else ""
            lb.insert("end", f"  {it['title']}   {b_str}   [{it.get('saved_at', '')}]   — {os.path.basename(it['path'])}")
        lb.selection_set(0)

        def _open_sel(_e=None) -> None:
            sel = lb.curselection()
            if not sel:
                return
            p = entries[sel[0]]["path"]
            dlg.destroy()
            self.load_project(p)

        def _browse() -> None:
            p = filedialog.askopenfilename(
                title="浏览其他位置的乐谱项目 (.h2bproj)",
                initialdir=PROJECTS_DIR,
                filetypes=[("hum2band 乐谱项目", "*.h2bproj"), ("全部文件", "*.*")],
            )
            if p:
                dlg.destroy()
                self.load_project(p)

        lb.bind("<Double-Button-1>", _open_sel)
        bf = ttk.Frame(frm)
        bf.pack(fill="x", pady=(10, 0))
        ttk.Button(bf, text="打开选中项目", style="Accent.TButton", command=_open_sel).pack(side="left")
        ttk.Button(bf, text="浏览其他文件…", command=_browse).pack(side="left", padx=(8, 0))
        ttk.Button(bf, text="取消", command=dlg.destroy).pack(side="right")

    def open_file(self) -> None:
        if self.busy:
            messagebox.showinfo("正在忙", "请等当前识别或渲染任务完成。")
            return
        path = filedialog.askopenfilename(
            title="上传/导入乐谱（图片 / PDF / MusicXML / MIDI / 项目 / 简谱）",
            initialdir=EXAMPLES,
            filetypes=[
                ("所有受支持的乐谱与项目",
                 "*.h2bproj *.png *.jpg *.jpeg *.bmp *.webp *.tif *.tiff *.pdf "
                 "*.musicxml *.xml *.mxl *.mid *.midi *.txt *.jp *.jianpu "
                 "*.123 *.abc *.jpwabc *.jcx *.jps *.jly"),
                ("hum2band 乐谱项目", "*.h2bproj"),
                ("乐谱图片 (PNG/JPG)", "*.png *.jpg *.jpeg *.bmp *.webp *.tif *.tiff"),
                ("PDF 乐谱", "*.pdf"),
                ("MusicXML / MXL", "*.musicxml *.xml *.mxl"),
                ("MIDI 文件", "*.mid *.midi"),
                ("简谱 / 123 / ABC / Muse / 番茄谱", "*.txt *.jp *.jianpu *.123 *.abc *.jpwabc *.jcx *.jps *.jly"),
                ("全部文件", "*.*"),
            ])
        if not path:
            return
        if path.lower().endswith(".h2bproj"):
            self.load_project(path)
            return
        self.import_path(path)

    def import_path(self, path: str, omr_mode: str | None = None, pages: str = "all") -> None:
        """统一导入入口：txt/MusicXML/MIDI 瞬时完成，PDF/图片走后台线程识别不卡界面。"""
        kind = importer.file_kind(path)
        if kind == "unknown":
            messagebox.showerror("格式不支持", f"不支持的文件格式：{os.path.basename(path)}")
            return

        self._stop_preview(silent=True)
        self.stop(silent=True)

        if kind in ("jianpu", "dolce_text", "musicxml", "midi"):
            try:
                res = importer.import_file(path)
            except Exception as e:                   # noqa: BLE001
                messagebox.showerror("导入失败", str(e))
                return
            self._apply_import_result(res, path if kind == "jianpu" else None)
            return

        # PDF / 图片：检查识谱环境，并在多页 PDF 时允许用户指定页码
        if not importer.omr_available():
            messagebox.showerror(
                "缺少识谱环境",
                "未找到内置识谱环境 .venv-omr，无法识别图片或 PDF。\n"
                "仍可直接导入 MusicXML (.musicxml/.mxl)、MIDI (.mid) 或简谱 (.txt)。")
            return

        mode = omr_mode or OMR_MAP.get(self.omr_mode_var.get(), "auto")
        if kind == "pdf" and pages == "all":
            try:
                omr_py = importer.portable.omr_python(importer.ROOT)
                ocr_py = os.path.join(importer.HERE, "jianpu_ocr.py")
                r = importer._run_omr([omr_py, ocr_py, "--pdf-pages", path, "--count"], timeout=30)
                total_p = int((r.stdout or "1").strip().splitlines()[-1])
            except Exception:
                total_p = 1
            if total_p > 3:
                spec = simpledialog.askstring(
                    "选择 PDF 页码",
                    f"该 PDF 共 {total_p} 页。输入页码范围（如 1-2 或 all 全部）：",
                    initialvalue="1-2", parent=self.root)
                if spec is None:
                    return
                pages = spec.strip() or "1-2"

        self.busy = True
        self.btn_gen.configure(state="disabled")
        self.btn_import.configure(state="disabled")
        self.pbar["value"] = 5
        self.status.configure(text=f"正在识别 {os.path.basename(path)} …")
        self._log(f"—— 开始识别：{os.path.basename(path)}（模式={self.omr_mode_var.get()}，页={pages}） ——")

        def run_imp() -> None:
            def cb(frac: float, msg: str) -> None:
                self.q.put(("import_progress", frac, msg))
            try:
                res = importer.import_file(path, mode=mode, pages=pages, progress=cb)
                self.q.put(("import_done", res))
            except Exception as e:                   # noqa: BLE001
                self.q.put(("import_error", f"{type(e).__name__}: {e}"))

        threading.Thread(target=run_imp, daemon=True).start()

    def _apply_import_result(self, res: importer.ImportResult,
                             save_path: str | None = None) -> None:
        self._reset_session_state(clear_source_img=True, clear_undo=True)
        self.current_text_path = save_path
        self.current_project_path = None
        self._dirty = False
        self.source_image_path = res.source_image or ""
        self.source_pages = list(getattr(res, "source_pages", None) or ([] if not self.source_image_path else [self.source_image_path]))
        self.bar_bboxes = list(getattr(res, "bar_bboxes", None) or [])
        img_state = "normal" if (self.source_image_path and os.path.exists(self.source_image_path)) else "disabled"
        self.btn_src_img.configure(state=img_state)
        self.btn_src_img_pure.configure(state=img_state)
        self.append_mode_var.set(False)
        self._set_editor(res.text)
        self._log(res.summary)
        for w in res.warnings[:6]:
            self._log(f"提示：{w}")
        self.arrange_now(quiet=True)
        # 导入识别后自动停留在『① 原谱编辑器（纯简谱·无伴奏）』供用户核对/修改，确认后再生成伴奏
        self.left_nb.select(self.tab_pure)
        if res.kind in ("musicxml", "pdf-staff", "image-staff"):
            self.mode_var.set("staff")
            self._set_view_mode()
        elif res.kind in ("jianpu", "pdf-jianpu", "image-jianpu", "image-dolce", "pdf-dolce"):
            self.mode_var.set("jianpu")
            self._set_view_mode()
        self._update_window_title()
        self.status.configure(text=res.summary + "｜请先在①原谱编辑器核对，报错小节可点『🔍重识本节』")
        self._log("已进入『① 原谱编辑器』：方向键↑↓←→移动选音/选字；报错小节可点『🔍重识本节』框选原图单独精修。")

    def new_blank_score(self, title: str | None = None, key: str | None = None,
                        meter: tuple[int, int] | None = None, tempo: int | None = None,
                        bars: int = 4, interactive: bool = True) -> None:
        """从零新建一份空白纯简谱，支持直接手打全篇简谱与专业音乐符号。"""
        if self.busy:
            messagebox.showinfo("正在忙", "请等当前识别或渲染任务完成。")
            return
        if interactive and title is None:
            dlg = tk.Toplevel(self.root)
            dlg.title("新建空白简谱（从零手打）")
            dlg.resizable(False, False)
            self._attach_owned_window(dlg)
            dlg.grab_set()
            res_box: dict[str, object] = {}

            frm = ttk.Frame(dlg, padding=14)
            frm.pack(fill="both", expand=True)
            v_title = tk.StringVar(value="未命名简谱")
            v_key = tk.StringVar(value="C")
            v_meter = tk.StringVar(value="4/4")
            v_tempo = tk.StringVar(value="80")
            v_bars = tk.StringVar(value="4")

            rows = [
                ("曲名：", ttk.Entry(frm, textvariable=v_title, width=18)),
                ("调号 (1=)：", ttk.Combobox(frm, textvariable=v_key, state="readonly", width=16,
                                             values=["C", "G", "D", "A", "E", "F", "bB", "bE", "bA", "Am", "Em", "Dm"])),
                ("拍号：", ttk.Combobox(frm, textvariable=v_meter, state="readonly", width=16,
                                        values=["4/4", "3/4", "2/4", "6/8"])),
                ("速度 (BPM)：", ttk.Spinbox(frm, from_=40, to=200, textvariable=v_tempo, width=16)),
                ("初始小节数：", ttk.Spinbox(frm, from_=1, to=32, textvariable=v_bars, width=16)),
            ]
            for r_i, (lbl, wdg) in enumerate(rows):
                ttk.Label(frm, text=lbl).grid(row=r_i, column=0, sticky="w", pady=4)
                wdg.grid(row=r_i, column=1, sticky="ew", padx=(8, 0), pady=4)

            def _ok() -> None:
                m_parts = v_meter.get().split("/")
                res_box["ok"] = True
                res_box["title"] = v_title.get().strip() or "未命名简谱"
                res_box["key"] = v_key.get().strip() or "C"
                res_box["meter"] = (int(m_parts[0]), int(m_parts[1]))
                try:
                    res_box["tempo"] = max(30, min(240, int(v_tempo.get())))
                except ValueError:
                    res_box["tempo"] = 80
                try:
                    res_box["bars"] = max(1, min(64, int(v_bars.get())))
                except ValueError:
                    res_box["bars"] = 4
                dlg.destroy()

            bf = ttk.Frame(frm)
            bf.grid(row=len(rows), column=0, columnspan=2, pady=(10, 0))
            ttk.Button(bf, text="开始手打简谱", style="Accent.TButton", command=_ok).pack(side="left", padx=4)
            ttk.Button(bf, text="取消", command=dlg.destroy).pack(side="left", padx=4)
            dlg.bind("<Return>", lambda _e: _ok())
            dlg.bind("<Escape>", lambda _e: dlg.destroy())
            self.root.wait_window(dlg)
            if not res_box.get("ok"):
                return
            title = str(res_box["title"])
            key = str(res_box["key"])
            meter = res_box["meter"]  # type: ignore[assignment]
            tempo = int(res_box["tempo"])  # type: ignore[arg-type]
            bars = int(res_box["bars"])  # type: ignore[arg-type]

        title = title or "未命名简谱"
        key = key or "C"
        meter = meter or (4, 4)
        tempo = int(tempo or 80)
        bars = max(1, int(bars))
        bl = meter[0] * 4.0 / max(meter[1], 1)

        self._reset_session_state(clear_source_img=True, clear_undo=True)
        self.current_text_path = None
        self.current_project_path = None
        self._dirty = False

        sc = jianpu.Score(
            title=title, tempo=tempo, meter=meter, key=key, octave=5,
            notes=[],
            bar_spans=[(round(i * bl, 6), round((i + 1) * bl, 6), meter) for i in range(bars)],
        )
        self.score = sc
        self.view_score = sc
        self.harmony = None
        self.input_dur = 1.0
        self.append_mode_var.set(True)
        self._sync_text_from_score(sc)
        self._set_chord_text("")
        self.arrange_status.configure(text="手打原谱中（录完后点下方『生成/重新生成伴奏』）", foreground="#2f6f52")
        self.preview_label.configure(text="编排预览：等待录入原谱后生成伴奏")
        self.btn_gen.configure(state="disabled")
        self.btn_midi.configure(state="disabled")
        self.left_nb.select(self.tab_pure)
        self.mode_var.set("jianpu")
        self.view_mode = "jianpu"
        self._refresh_notation()
        self._update_note_tools()
        self._update_window_title()
        self.pure_notation.canvas.focus_set()
        self._log(f"已新建空白简谱「{title}」（1={key} {meter[0]}/{meter[1]} ♩={tempo}），已开启『手打连输』，直接按 1-7 / 0 录谱！")

    def regenerate_accompaniment(self, keep_custom_lh: bool = False,
                                 switch_tab: bool = True) -> bool:
        """重新生成伴奏（严格保证：绝不改动用户纯简谱原旋律的任意一个音符、时值、专业符号或小节线）。"""
        if self.busy:
            messagebox.showinfo("正在忙", "请等当前识别或渲染任务完成。")
            return False
        score = self.view_score or self.score
        if score is None:
            messagebox.showinfo("提示", "请先上传乐谱或手打录入简谱。")
            return False
        rh_notes = [n for n in score.notes if n.voice != "LH"]
        if not rh_notes:
            messagebox.showinfo("原谱为空", "请先在『① 原谱编辑器』录入至少一个音符，再生成伴奏。")
            return False

        # 铁律校验：记录生成前的纯旋律指纹，生成结束后断言 100% 字节级一致
        melody_before = jianpu.melody_fingerprint(score)
        snap_notes = copy.deepcopy(score.notes)
        snap_lh_bars = set(score.lh_custom_bars)
        snap_chords_raw = copy.deepcopy(score.chords_raw)
        snap_seed = self.seed_var.get()
        snap_regen = self._regen_count
        snap_sel_note = self.sel_note

        self._push_undo()
        self._stop_preview(silent=True)

        # 仅更新伴奏层（和弦 + 自动左手 + 变奏种子），绝不触碰原谱任何 RH 音符或小节结构
        if not keep_custom_lh:
            score.notes = [n for n in score.notes if n.voice != "LH"]
            score.lh_custom_bars.clear()
            if self.sel_note is not None and self.sel_note.voice == "LH":
                self.sel_note = None
        score.chords_raw = []

        if self._regen_count > 0:
            nxt_seed = (self._safe_int(self.seed_var, 0, 0, 9999) + 1) % 10000
            self.seed_var.set(str(nxt_seed))
        self._regen_count += 1

        try:
            harmony = arrange.assign_chords(score)
            mode, _ = arrange.detect_mode(score)
            engine = "Viterbi 智能伴奏（小调）" if mode == "minor" else "Viterbi 智能伴奏"
        except Exception as e:                       # noqa: BLE001
            score.notes = snap_notes
            score.lh_custom_bars = snap_lh_bars
            score.chords_raw = snap_chords_raw
            self.seed_var.set(snap_seed)
            self._regen_count = snap_regen
            self.sel_note = snap_sel_note
            if self._undo_stack:
                self._undo_stack.pop()
            messagebox.showerror("伴奏生成失败", str(e))
            return False

        # 严格校验：用户原谱 100% 未被修改
        melody_after = jianpu.melody_fingerprint(score)
        if melody_after != melody_before:
            raise AssertionError("内部保护触发：伴奏生成意外修改了原谱旋律！")

        self._dirty = True
        self.score = score
        self.view_score = score
        self.harmony = harmony
        self.arrange_engine = engine
        self.sel_lh_auto = None
        self._fill_chord_editor()
        self._sync_text_from_score(score)
        self.arrange_status.configure(
            text=f"{len(harmony)} 小节 · {engine} · 原谱已锁定保护",
            foreground="#2f6f52",
        )
        self.btn_gen.configure(state="normal" if not self.busy else "disabled")
        self.btn_midi.configure(state="normal")
        self._refresh_preview(redraw_notation=True, trigger_listen=False)
        self._update_note_tools()
        self._update_window_title()
        if switch_tab:
            self.left_nb.select(self.tab_accomp)
        seed_now = self._safe_int(self.seed_var, 0, 0, 9999)
        self._log(
            f"✨ 已重新生成伴奏（种子={seed_now}，{len(harmony)} 小节，原谱旋律 100% 未改动）。"
            f"和弦：{' '.join(arrange.harmony_labels(harmony))}"
        )
        self.status.configure(text=f"伴奏已生成（种子={seed_now}｜原谱 100% 受保护）")
        return True

    def save_file_as(self) -> None:
        self._flush_pending_text()
        path = filedialog.asksaveasfilename(
            title="导出简谱纯文本", initialdir=EXAMPLES, defaultextension=".txt",
            filetypes=[("简谱文本", "*.txt")])
        if path:
            self._write(path)

    def _write(self, path: str) -> None:
        self._flush_pending_text()
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(self._get_text(self.editor))
        except OSError as e:
            messagebox.showerror("保存失败", str(e))
            return
        self.current_text_path = path
        self._log(f"已保存：{path}")

    def pick_outdir(self) -> None:
        d = filedialog.askdirectory(title="选择输出目录", initialdir=self.out_var.get())
        if d:
            self.out_var.set(d)

    def open_folder(self) -> None:
        target = os.path.dirname(self.current) if self.current else self.out_var.get()
        if os.path.isdir(target):
            os.startfile(target)       # noqa: S606 - Windows 资源管理器
        else:
            messagebox.showinfo("提示", f"目录还不存在：{target}")

    # ------------------------------------------------------------ 撤销/重做快照

    def _push_undo(self) -> None:
        text = self._get_text(self.editor)
        h_raw = [[c.name for c in bar] for bar in self.harmony] if self.harmony else None
        self._undo_stack.append((text, h_raw))
        if len(self._undo_stack) > 40:
            self._undo_stack.pop(0)
        self._redo_stack.clear()

    def _restore_snapshot(self, snap: tuple[str, list[list[str]] | None]) -> None:
        self._stop_preview(silent=True)
        text, h_raw = snap
        self._set_editor(text)
        score = jianpu.parse(text)
        self._dirty = True
        self.score = score
        self.view_score = score
        self.sel_note = None
        self.sel_lh_auto = None
        self.sel_lyric_note = None
        self._chord_pool_cache = None
        bars = arrange.bar_count(score)
        if not any(n.voice != "LH" and n.pitches for n in score.notes):
            self.harmony = None
            self.arranged_lh_notes = []
        elif h_raw:
            try:
                self.harmony = arrange.harmony_from_raw(h_raw, bars)
            except ValueError:
                self.harmony = arrange.assign_chords(score)
        else:
            self.harmony = arrange.assign_chords(score)
        self.arranged_source = text.strip()
        self._fill_chord_editor()
        self.btn_gen.configure(state="normal" if (self.harmony and not self.busy) else "disabled")
        self.btn_midi.configure(state="normal" if self.harmony else "disabled")
        if self.harmony:
            self._refresh_preview(redraw_notation=True, trigger_listen=False)
        else:
            self._refresh_notation()
        self._update_note_tools()
        self._update_window_title()

    def undo_score(self) -> None:
        if not self._undo_stack:
            return
        cur_h = [[c.name for c in bar] for bar in self.harmony] if self.harmony else None
        self._redo_stack.append((self._get_text(self.editor), cur_h))
        self._restore_snapshot(self._undo_stack.pop())
        self._log("已撤销一步谱面编辑。")

    def redo_score(self) -> None:
        if not self._redo_stack:
            return
        cur_h = [[c.name for c in bar] for bar in self.harmony] if self.harmony else None
        self._undo_stack.append((self._get_text(self.editor), cur_h))
        self._restore_snapshot(self._redo_stack.pop())
        self._log("已重做一步谱面编辑。")

    # ------------------------------------------------------------ 谱面编辑 / 同步

    def _bar_len(self) -> float:
        sc = self.view_score or self.score
        if sc is None:
            return 4.0
        return sc.meter[0] * 4.0 / max(sc.meter[1], 1)

    def _set_view_mode(self) -> None:
        self.view_mode = self.mode_var.get()
        self._refresh_notation()

    def _zoom(self, delta: int) -> None:
        self.zoom = max(0.7, min(1.8, round(self.zoom + delta * 0.1, 2)))
        self._refresh_notation()

    def _on_text_edit(self, _e=None) -> None:
        try:
            self.editor.edit_modified(False)
        except tk.TclError:
            pass
        if self._suppress_edit:
            return
        if self._text_job:
            try:
                self.root.after_cancel(self._text_job)
            except tk.TclError:
                pass
        self._text_job = self.root.after(450, self._on_text_sync)

    def _on_text_sync(self) -> None:
        """文本页被手动编辑后的防抖同步：保留同调同小节数的手动和弦，仅在调或小节数变时重配。"""
        self._text_job = None
        text = self._get_text(self.editor)
        try:
            score = jianpu.parse(text)
        except Exception:
            return
        self._dirty = True
        self._stop_preview(silent=True)
        self._chord_pool_cache = None
        if not score.notes:
            self.score = None
            self.view_score = None
            self.harmony = None
            self.arranged_lh_notes = []
            self.sel_note = None
            self.sel_lh_auto = None
            self.sel_lyric_note = None
            self._set_chord_text("")
            self.btn_gen.configure(state="disabled")
            self.btn_midi.configure(state="disabled")
            self.arrange_status.configure(text="源码中尚无音符", foreground="#7a838c")
            self.preview_label.configure(text="编排预览：—")
            self._update_note_tools()
            self._refresh_notation(force_all=True)
            self._update_window_title()
            return

        old_key = self.score.key if self.score else None
        old_bars = len(self.harmony) if self.harmony else 0
        new_bars = arrange.bar_count(score)

        self.score = score
        self.view_score = score
        self.sel_note = None
        self.sel_lh_auto = None
        self.sel_lyric_note = None
        self._update_note_tools()

        # 若谱面写了 @chords，或调性/小节数发生变化，则同步更新和声
        need_reharmony = (
            self.harmony is None
            or new_bars != old_bars
            or (old_key is not None and score.key != old_key)
            or bool(score.chords_raw)
        )
        if need_reharmony:
            try:
                if score.chords_raw:
                    self.harmony = arrange.harmony_from_raw(score.chords_raw, new_bars)
                    self.arrange_engine = "谱面 @chords"
                else:
                    self.harmony = arrange.assign_chords(score)
                    self.arrange_engine = "Viterbi 自动配和弦"
                self._fill_chord_editor()
                self.arrange_status.configure(
                    text=f"{new_bars} 小节 · {self.arrange_engine} · {score.key} 调 {score.meter[0]}/{score.meter[1]}",
                    foreground="#2f6f52")
                self.btn_gen.configure(state="normal" if not self.busy else "disabled")
                self.btn_midi.configure(state="normal")
            except ValueError as e:
                self.arrange_status.configure(text=f"和弦有误：{e}", foreground="#b03a2e")
        self.arranged_source = text.strip()
        self._refresh_preview(redraw_notation=True, trigger_listen=False)
        self._update_window_title()

    def _bar_spans(self, score: jianpu.Score | None = None) -> list[tuple[float, float, tuple[int, int]]]:
        sc = score or self.view_score or self.score
        if sc is None:
            return [(0.0, 4.0, (4, 4))]
        return jianpu.bar_spans_of(sc)

    def _bar_bounds(self, bar: int, score: jianpu.Score | None = None) -> tuple[float, float, tuple[int, int]]:
        spans = self._bar_spans(score)
        if 0 <= bar < len(spans):
            return spans[bar]
        if spans:
            return spans[-1]
        return (0.0, 4.0, (4, 4))

    def _clear_custom_lh_bar(self, score: jianpu.Score, bar: int) -> None:
        """按变拍安全边界清除指定小节的手工左手音符并退出手工模式。"""
        lo, hi, _bm = self._bar_bounds(bar, score)
        score.notes = [
            n for n in score.notes
            if not (n.voice == "LH" and lo - 1e-5 <= n.start < hi - 1e-5)
        ]
        score.lh_custom_bars.discard(bar)
        if not score.lh_custom_bars and not any(n.voice == "LH" and n.pitches for n in score.notes):
            score.notes = [n for n in score.notes if n.voice != "LH"]
        if self.sel_note is not None and self.sel_note not in score.notes:
            self.sel_note = None

    @staticmethod
    def _pack_lh_notes_in_bar(lh_bar: list[jianpu.Note], lo: float, hi: float) -> float:
        """把本小节左手音符顺序排入 [lo, hi)，保证绝不重叠（防止 jianpu.dumps 静默丢音）且不越界到下节。"""
        if not lh_bar:
            return 0.0
        bar_cap = max(0.0625, round(hi - lo, 6))
        raw_tot = round(sum(max(0.0625, float(m.dur)) for m in lh_bar), 6)
        if raw_tot <= bar_cap + 1e-5:
            cur = 0.0
            for m in lh_bar:
                m.start = round(lo + cur, 6)
                cur = round(cur + float(m.dur), 6)
            return raw_tot

        # 左手超拍：按 1/16 拍（64分音符）网格等比压回本小节内，杜绝重叠丢音与串节
        unit = 0.0625
        total_units = max(len(lh_bar), int(round(bar_cap / unit)))
        if len(lh_bar) <= total_units:
            scale = total_units / max(raw_tot, 1e-6)
            exact = [max(0.0625, float(m.dur)) * scale for m in lh_bar]
            units = [max(1, int(x)) for x in exact]
            diff = total_units - sum(units)
            if diff > 0:
                order = sorted(range(len(lh_bar)), key=lambda i: exact[i] - int(exact[i]), reverse=True)
                for i in order[:diff]:
                    units[i] += 1
            elif diff < 0:
                order = sorted(range(len(lh_bar)), key=lambda i: units[i], reverse=True)
                rem = -diff
                while rem > 0:
                    changed = False
                    for i in order:
                        if units[i] > 1 and rem > 0:
                            units[i] -= 1
                            rem -= 1
                            changed = True
                    if not changed:
                        break
            cur = 0.0
            for m, u in zip(lh_bar, units):
                d = round(u * unit, 6)
                m.start = round(lo + cur, 6)
                m.dur = d
                cur = round(cur + d, 6)
        else:
            step = round(bar_cap / len(lh_bar), 6)
            for idx, m in enumerate(lh_bar):
                m.start = round(lo + idx * step, 6)
                m.dur = step
        return raw_tot

    def _repack_bar(self, score: jianpu.Score, bar_idx: int, voice: str = "RH") -> tuple[float, float]:
        """严锁小节边界重排：仅重排第 bar_idx 小节内指定声部音符，绝不把音符推入下一小节或从下一小节拉回！

        返回 (该小节当前总拍数, 该小节拍号标准拍数)。若总拍数超出标准拍数，画布与状态栏自动爆红提示。
        """
        spans = list(jianpu.bar_spans_of(score))
        if not spans:
            return 0.0, 4.0
        if not score.bar_spans:
            score.bar_spans = list(spans)
        b = max(0, min(len(spans) - 1, int(bar_idx)))
        lo, hi, bm = spans[b]
        expected_bl = bm[0] * 4.0 / max(bm[1], 1)

        if voice == "LH":
            lh_bar = sorted(
                (m for m in score.notes if m.voice == "LH" and lo - 1e-5 <= m.start < hi - 1e-5),
                key=lambda m: (m.start, m.dur),
            )
            tot = self._pack_lh_notes_in_bar(lh_bar, lo, hi)
            score.notes.sort(key=lambda m: (m.voice, m.start, m.dur))
            return tot, expected_bl

        # 先记录全曲所有音符原本所属的小节号（RH + LH 同步），确保后续小节纹丝不动
        orig_bar = {id(m): jianpu.bar_index_of(spans, m.start) for m in score.notes}
        # 若上一小节有跨小节延音线延续到本小节，本小节起音从延音结束后排起
        carry_end = lo
        for m in score.notes:
            if m.voice != "LH" and orig_bar.get(id(m), -1) < b:
                if m.start + m.dur > lo + 1e-4:
                    carry_end = max(carry_end, min(hi, m.start + m.dur))

        bar_rh = sorted(
            (m for m in score.notes if m.voice != "LH" and orig_bar.get(id(m), -1) == b),
            key=lambda m: (m.start, m.dur),
        )
        cur = carry_end
        for m in bar_rh:
            m.start = round(cur, 6)
            cur = round(cur + float(m.dur), 6)
        actual_len = round(cur - lo, 6)
        # 末尾音符越过小节线时，先区分「合法跨小节延音」与「本小节真的塞不下」：
        # 合法延音的越界段正好落在下一小节首个音符之前（不与后一小节重叠），此时绝不能拉宽小节线，
        # 否则会把后面所有小节整体推移并误报超拍。
        keep_hi: float | None = None
        if cur > hi + 1e-5 and all(m.start < hi - 1e-5 for m in bar_rh):
            nxt_start = min(
                (m.start for m in score.notes
                 if m.voice != "LH" and orig_bar.get(id(m), -1) > b and m.start >= hi - 1e-5),
                default=None,
            )
            if nxt_start is not None and cur <= nxt_start + 1e-4:
                keep_hi = hi
        # 空小节保持拍号标准宽度，避免塌陷；非空小节精确记录实际拍长（超拍即爆红，缺拍提示缺拍，绝不推入下节！）
        if keep_hi is not None:
            new_len = round(keep_hi - lo, 6)
            actual_len = new_len
        else:
            new_len = expected_bl if (not bar_rh and carry_end <= lo + 1e-5) else max(0.0625, actual_len)
        new_hi = round(lo + new_len, 6)
        delta = round(new_hi - hi, 6)

        if abs(delta) > 1e-6:
            new_spans: list[tuple[float, float, tuple[int, int]]] = []
            for idx, (s_lo, s_hi, s_bm) in enumerate(spans):
                if idx < b:
                    new_spans.append((s_lo, s_hi, s_bm))
                elif idx == b:
                    new_spans.append((s_lo, new_hi, s_bm))
                else:
                    new_spans.append((round(max(0.0, s_lo + delta), 6),
                                      round(max(0.0625, s_hi + delta), 6), s_bm))
            score.bar_spans = new_spans
            for m in score.notes:
                if orig_bar.get(id(m), -1) > b:
                    m.start = round(max(0.0, m.start + delta), 6)
            if delta < 0:
                # 本小节变短时，同步收拢本小节的手工左手，防止尾音落到下一小节
                bar_lh = sorted(
                    (m for m in score.notes if m.voice == "LH" and orig_bar.get(id(m), -1) == b),
                    key=lambda m: (m.start, m.dur),
                )
                if bar_lh:
                    self._pack_lh_notes_in_bar(bar_lh, lo, new_hi)
            if score.sections:
                score.sections = [
                    (round(max(0.0, sb + delta), 6) if sb >= hi - 1e-5 else sb, sn)
                    for sb, sn in score.sections
                ]
        score.notes.sort(key=lambda m: (m.voice, m.start, m.dur))
        return actual_len, expected_bl

    def _refresh_notation(self, force_all: bool = False) -> None:
        self._close_inline_lyric_editor()
        self._canvas_dirty["pure"] = True
        self._canvas_dirty["accomp"] = True
        score = self.view_score or self.score
        if score is None:
            self.pure_notation.draw(None, None, self.view_mode, self.zoom, pure_melody=True)
            self.notation.draw(None, None, self.view_mode, self.zoom)
            self._canvas_dirty["pure"] = False
            self._canvas_dirty["accomp"] = False
            return
        bars = arrange.bar_count(score)
        if self.sel_bar >= bars:
            self.sel_bar = max(0, bars - 1)
        tab = self._active_tab_kind()

        # ① 纯原谱画布：绝对不画和弦、不画左手伴奏，只显示用户原简谱、对齐歌词与专业符号
        if force_all or tab == "pure":
            rh_sel = self.sel_note if (self.sel_note is not None and self.sel_note.voice != "LH") else self.sel_lyric_note
            self.pure_notation.draw(
                score, [], self.view_mode, self.zoom,
                selected=rh_sel, selected_bar=self.sel_bar, pure_melody=True,
                active_verse=self.sel_verse, sel_target=self.sel_target,
            )
            self._canvas_dirty["pure"] = False

        # ② 伴奏编排画布：完整双行（上方受保护原谱与对齐歌词 + 下方实谱/手工左手与和弦）
        if force_all or tab == "accomp":
            if not score.notes:
                self.notation.draw(score, [], self.view_mode, self.zoom, selected_bar=self.sel_bar,
                                   active_verse=self.sel_verse, sel_target=self.sel_target)
            else:
                harmony = self.harmony if (self.harmony and len(self.harmony) == bars) else None
                if harmony is None:
                    try:
                        harmony = arrange.assign_chords(score)
                    except Exception:
                        harmony = []
                sel_lh = (self.sel_lh_auto[0], self.sel_lh_auto[1]) if self.sel_lh_auto else None
                lh_sel = self.sel_note if (self.sel_note is not None and self.sel_note.voice == "LH") else self.sel_lyric_note
                auto_lh = self.arranged_lh_notes if self.show_full_lh_var.get() else None
                self.notation.draw(score, harmony, self.view_mode, self.zoom,
                                   selected=lh_sel, selected_bar=self.sel_bar,
                                   selected_lh=sel_lh, auto_lh_notes=auto_lh,
                                   active_verse=self.sel_verse, sel_target=self.sel_target)
            self._canvas_dirty["accomp"] = False

        self.start_spin.configure(to=max(1, bars))
        if self._safe_int(self.start_bar_var, 1) > bars:
            self.start_bar_var.set(bars)

    # ------------------------------------------------------------ ① 原谱编辑器（纯简谱·手打·专业符号）

    def _pure_pick(self, kind: str, payload) -> None:
        self._close_inline_lyric_editor()
        self.pure_notation.canvas.focus_set()
        self.sel_voice = "RH"
        self.sel_lh_auto = None
        if kind == "note":
            self.sel_target = "note"
            self.sel_note = payload
            self.sel_lyric_note = payload if payload.pitches else None
            spans = self._bar_spans()
            self.sel_bar = jianpu.bar_index_of(spans, payload.start)
            b_lo = spans[self.sel_bar][0] if self.sel_bar < len(spans) else 0.0
            self.sel_beat_in_bar = round(max(0.0, payload.start - b_lo), 4)
            self.start_bar_var.set(self.sel_bar + 1)
            self._update_note_tools()
            self._refresh_notation()
            if payload.pitches:
                self.preview.play_note(payload.pitches)
        elif kind == "lyric":
            note_obj, v_num = payload
            self.sel_target = "lyric"
            self.sel_note = note_obj
            self.sel_lyric_note = note_obj
            self.sel_verse = int(v_num)
            spans = self._bar_spans()
            self.sel_bar = jianpu.bar_index_of(spans, note_obj.start)
            b_lo = spans[self.sel_bar][0] if self.sel_bar < len(spans) else 0.0
            self.sel_beat_in_bar = round(max(0.0, note_obj.start - b_lo), 4)
            self.start_bar_var.set(self.sel_bar + 1)
            self._update_note_tools()
            self._refresh_notation()
            # 保持焦点在画布，方便立刻用上下左右键选词、Delete 删字、Shift+左右移字、Enter/双击原地换字！
            self.pure_notation.canvas.focus_set()
        elif kind in ("bar", "lh_bar"):
            bar_idx, beat_in = payload if isinstance(payload, tuple) else (int(payload), 0.0)
            self.sel_target = "note"
            self.sel_note = None
            self.sel_bar = int(bar_idx)
            self.sel_beat_in_bar = float(beat_in)
            self.start_bar_var.set(self.sel_bar + 1)
            self._update_note_tools()
            self._refresh_notation()
        elif kind == "barline":
            self.sel_target = "note"
            self.sel_bar = max(0, int(payload) - 1)
            self.start_bar_var.set(self.sel_bar + 1)
            self._update_note_tools()
            self._refresh_notation()
        elif kind == "bar_meter":
            self._edit_bar_meter(int(payload))
        elif kind in ("title", "key", "meter", "tempo"):
            self._edit_meta(kind)

    def _pure_double_pick(self, kind: str, payload) -> None:
        self.pure_notation.canvas.focus_set()
        self.sel_voice = "RH"
        self.sel_lh_auto = None
        if kind == "note":
            self.sel_target = "note"
            self.sel_note = payload
            self.sel_lyric_note = payload if payload.pitches else None
            self._update_note_tools()
            self._edit_note_dialog(payload)
        elif kind == "lyric":
            note_obj, v_num = payload
            self.sel_target = "lyric"
            self.sel_note = note_obj
            self.sel_lyric_note = note_obj
            self.sel_verse = int(v_num)
            self._update_note_tools()
            self._refresh_notation()
            self._open_inline_lyric_editor(note_obj, int(v_num))
        elif kind in ("bar", "lh_bar"):
            bar_idx, beat_in = payload if isinstance(payload, tuple) else (int(payload), 0.0)
            self._insert_note_at(int(bar_idx), float(beat_in), voice="RH")
        elif kind == "bar_meter":
            self._edit_bar_meter(int(payload))
        elif kind == "barline":
            self._merge_bar_next(max(0, int(payload) - 1))
        elif kind in ("title", "key", "meter", "tempo"):
            self._edit_meta(kind)

    def _pure_right_pick(self, event: tk.Event, kind: str | None, payload) -> None:
        self.pure_notation.canvas.focus_set()
        self.sel_voice = "RH"
        menu = tk.Menu(self.root, tearoff=0)
        if kind == "lyric" and payload is not None:
            note_obj, v_num = payload
            self.sel_target = "lyric"
            self.sel_note = note_obj
            self.sel_lyric_note = note_obj
            self.sel_verse = int(v_num)
            spans = self._bar_spans()
            bar_idx = jianpu.bar_index_of(spans, note_obj.start)
            self.sel_bar = bar_idx
            self._update_note_tools()
            self._refresh_notation()
            cur_syl = (note_obj.lyrics or {}).get(int(v_num), "") or "空"
            menu.add_command(
                label=f"换字（第 {v_num} 段，当前：{cur_syl}）…",
                command=lambda n=note_obj, v=int(v_num): self._open_inline_lyric_editor(n, v),
            )
            menu.add_command(
                label="删掉这个字不要 (Delete)",
                command=lambda n=note_obj, v=int(v_num): self._clear_note_lyric(n, v),
            )
            menu.add_separator()
            menu.add_command(
                label="← 只左移这一个字 (Shift+←)",
                command=lambda n=note_obj, v=int(v_num): self._move_single_lyric(-1, note=n, verse=v),
            )
            menu.add_command(
                label="→ 只右移这一个字 (Shift+→)",
                command=lambda n=note_obj, v=int(v_num): self._move_single_lyric(1, note=n, verse=v),
            )
            menu.add_separator()
            menu.add_command(
                label=f"编辑第 {bar_idx + 1} 小节整节歌词（第 {v_num} 段）…",
                command=lambda b=bar_idx, v=int(v_num): self._edit_bar_lyrics_dialog(bar=b, verse=v),
            )
            menu.add_command(
                label="← 歌词从此左推一音（本小节）",
                command=lambda n=note_obj, v=int(v_num): self._shift_lyric(-1, "bar", note=n, verse=v),
            )
            menu.add_command(
                label="→ 歌词从此右推一音（本小节）",
                command=lambda n=note_obj, v=int(v_num): self._shift_lyric(1, "bar", note=n, verse=v),
            )
            menu.add_command(
                label="← 歌词从此左推一音（到曲尾）",
                command=lambda n=note_obj, v=int(v_num): self._shift_lyric(-1, "song", note=n, verse=v),
            )
            menu.add_command(
                label="→ 歌词从此右推一音（到曲尾）",
                command=lambda n=note_obj, v=int(v_num): self._shift_lyric(1, "song", note=n, verse=v),
            )
        elif kind == "note" and payload is not None:
            self.sel_note = payload
            self.sel_lyric_note = payload if payload.pitches else None
            spans = self._bar_spans()
            bar_idx = jianpu.bar_index_of(spans, payload.start)
            self.sel_bar = bar_idx
            self._update_note_tools()
            self._refresh_notation()
            menu.add_command(label="编辑该音符（音高/八度/时值/符号）…",
                             command=lambda n=payload: self._edit_note_dialog(n))
            if payload.pitches:
                menu.add_command(
                    label=f"编辑此处歌词（第 {self.sel_verse} 段）…",
                    command=lambda n=payload, v=self.sel_verse: self._edit_single_lyric_dialog(n, v),
                )
                menu.add_command(
                    label="← 歌词从此左移一音（本节）",
                    command=lambda n=payload, v=self.sel_verse: self._shift_lyric(-1, "bar", note=n, verse=v),
                )
                menu.add_command(
                    label="→ 歌词从此右移一音（本节）",
                    command=lambda n=payload, v=self.sel_verse: self._shift_lyric(1, "bar", note=n, verse=v),
                )
                menu.add_separator()
            menu.add_command(label="连音线：连接本音与下音 (· ·)", command=self._toggle_slur_pair)
            menu.add_command(label="切换延长号 (𝄐)", command=lambda: self._toggle_symbol("fermata"))
            menu.add_command(label="切换跳音 (▼)", command=lambda: self._toggle_symbol("staccato"))
            menu.add_command(label="切换重音 (>)", command=lambda: self._toggle_symbol("accent"))
            menu.add_command(label="设置/清除三连音 3()", command=self._toggle_triplet)
            menu.add_command(label="设置/清除倚音 {5}…", command=self._edit_grace_dialog)
            menu.add_separator()
            menu.add_command(label="降八度 (↓8)", command=lambda: self._pure_note_edit("down8"))
            menu.add_command(label="升八度 (↑8)", command=lambda: self._pure_note_edit("up8"))
            menu.add_command(label="在后面插入音符", command=lambda: self._pure_note_edit("insert"))
            menu.add_command(label="切换音符 / 休止", command=lambda: self._pure_note_edit("toggle_rest"))
            menu.add_command(label="删除该音符", command=lambda: self._pure_note_edit("delete"))
            menu.add_separator()
            menu.add_command(label=f"在第 {bar_idx + 1} 小节前插入空小节",
                             command=lambda b=bar_idx: self._insert_empty_bar(b))
            menu.add_command(label=f"删除第 {bar_idx + 1} 小节",
                             command=lambda b=bar_idx: self._delete_bar(b))
        elif kind in ("bar", "lh_bar"):
            bar_idx, beat_in = payload if isinstance(payload, tuple) else (int(payload), 0.0)
            self.sel_bar = int(bar_idx)
            self.sel_beat_in_bar = float(beat_in)
            menu.add_command(
                label=f"在第 {bar_idx + 1} 小节第 {beat_in + 1:g} 拍插入音符",
                command=lambda b=bar_idx, bt=beat_in: self._insert_note_at(b, bt, voice="RH"))
            menu.add_command(label=f"在第 {bar_idx + 1} 小节前插入空小节",
                             command=lambda b=bar_idx: self._insert_empty_bar(b))
            menu.add_command(label=f"删除第 {bar_idx + 1} 小节",
                             command=lambda b=bar_idx: self._delete_bar(b))
        elif kind == "barline":
            b_right = int(payload)
            b_left = max(0, b_right - 1)
            menu.add_command(label=f"删除此小节线（合并第 {b_left + 1}/{b_right + 1} 节）",
                             command=lambda b=b_left: self._merge_bar_next(b))
            menu.add_command(label=f"修改第 {b_right + 1} 小节拍号…",
                             command=lambda b=b_right: self._edit_bar_meter(b))
        menu.add_separator()
        menu.add_command(label=f"🔍 选中原图重识第 {self.sel_bar + 1} 小节…",
                         command=lambda b=self.sel_bar: self._open_re_recognize_bar(b))
        menu.add_command(label="在此处插入小节线 (|)", command=self._split_bar_at_selection)
        menu.add_command(label="合并下一小节（删小节线）", command=self._merge_bar_next)
        menu.add_command(label="修改当前小节拍号…", command=self._edit_bar_meter)
        menu.add_command(label="末尾新增一个小节", command=self._append_empty_bar)
        menu.add_separator()
        menu.add_command(label="修改曲名 / 调号 / 拍号 / 速度",
                         command=lambda: self._edit_meta("title"))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _pure_input_degree(self, deg: int) -> None:
        """① 原谱编辑器按 0..7 键：手打连输模式下顺次追加新音符；校对模式下原地改选中音。"""
        score = self.view_score or self.score
        if score is None:
            self.new_blank_score(interactive=False)
            score = self.score
            if score is None:
                return
        self.sel_voice = "RH"
        self.sel_lh_auto = None

        rh_notes = sorted((m for m in score.notes if m.voice != "LH"), key=lambda m: (m.start, m.dur))
        append_mode = bool(self.append_mode_var.get()) or (not rh_notes)
        if not append_mode and self.sel_note is not None and self.sel_note in score.notes and self.sel_note.voice != "LH":
            self._set_note_degree(deg)
            return

        # 手打连输：紧接当前选中音之后（或全曲末尾/当前空小节起点）追加一个新音符，并自动扩展小节
        self._push_undo()
        do_pc = jianpu.key_info(score.key)[0]
        dur = float(self.input_dur or 1.0)
        if deg == 0:
            pitches: list[int] = []
        else:
            oct_use = score.octave
            if self.sel_note is not None and self.sel_note.pitches:
                oct_use = max(2, min(7, (max(self.sel_note.pitches) - do_pc) // 12 - 1))
            pitches = [max(21, min(108, 12 * (oct_use + 1) + do_pc + jianpu.SEMITONES[deg]))]

        if self.sel_note is not None and self.sel_note in score.notes and self.sel_note.voice != "LH":
            spans = self._bar_spans(score)
            cur_bar = jianpu.bar_index_of(spans, self.sel_note.start)
            is_last_note = (self.sel_note is rh_notes[-1])
            lo_b, _hi_b, bm_b = spans[cur_bar]
            exp_b = bm_b[0] * 4.0 / max(bm_b[1], 1)
            rh_fill_all = notation.bar_fill_beats(score, spans, len(spans), is_lh=False)
            cur_sum = round(rh_fill_all[cur_bar] if cur_bar < len(rh_fill_all) else 0.0, 6)
            if is_last_note and cur_sum + dur > exp_b + 1e-4:
                # 在全曲最末音继续连输且当前小节已满 → 自动顺接下一小节
                next_bar = cur_bar + 1
                if not score.bar_spans:
                    score.bar_spans = list(spans)
                if next_bar >= len(score.bar_spans):
                    bl = score.meter[0] * 4.0 / max(score.meter[1], 1)
                    last_end = score.bar_spans[-1][1]
                    score.bar_spans.append((round(last_end, 6), round(last_end + bl, 6), score.meter))
                ins_start = round(score.bar_spans[next_bar][0], 6)
                new_n = jianpu.Note(ins_start, dur, pitches, "RH")
                score.notes.append(new_n)
                self._repack_bar(score, next_bar, "RH")
            else:
                # 在已有小节内紧跟选中音插入：按小节内顺序显式定位，避免跨小节延音把新音推到下节
                bar_notes = sorted(
                    (m for m in rh_notes if jianpu.bar_index_of(spans, m.start) == cur_bar),
                    key=lambda m: (m.start, m.dur),
                )
                ref_i = bar_notes.index(self.sel_note) if self.sel_note in bar_notes else len(bar_notes) - 1
                new_n = jianpu.Note(round(lo_b, 6), dur, pitches, "RH")
                bar_notes.insert(ref_i + 1, new_n)
                for idx_m, bm_n in enumerate(bar_notes):
                    bm_n.start = round(lo_b + idx_m * 1e-4, 6)
                score.notes.append(new_n)
                self._repack_bar(score, cur_bar, "RH")
        elif rh_notes:
            spans = self._bar_spans(score)
            last_bar = jianpu.bar_index_of(spans, rh_notes[-1].start)
            lo_b, _hi_b, bm_b = spans[last_bar]
            exp_b = bm_b[0] * 4.0 / max(bm_b[1], 1)
            rh_fill_all = notation.bar_fill_beats(score, spans, len(spans), is_lh=False)
            cur_sum = round(rh_fill_all[last_bar] if last_bar < len(rh_fill_all) else 0.0, 6)
            if cur_sum + dur > exp_b + 1e-4:
                next_bar = last_bar + 1
                if not score.bar_spans:
                    score.bar_spans = list(spans)
                if next_bar >= len(score.bar_spans):
                    bl = score.meter[0] * 4.0 / max(score.meter[1], 1)
                    last_end = score.bar_spans[-1][1]
                    score.bar_spans.append((round(last_end, 6), round(last_end + bl, 6), score.meter))
                new_n = jianpu.Note(round(score.bar_spans[next_bar][0], 6), dur, pitches, "RH")
                score.notes.append(new_n)
                self._repack_bar(score, next_bar, "RH")
            else:
                bar_notes = sorted(
                    (m for m in rh_notes if jianpu.bar_index_of(spans, m.start) == last_bar),
                    key=lambda m: (m.start, m.dur),
                )
                new_n = jianpu.Note(round(lo_b, 6), dur, pitches, "RH")
                bar_notes.append(new_n)
                for idx_m, bm_n in enumerate(bar_notes):
                    bm_n.start = round(lo_b + idx_m * 1e-4, 6)
                score.notes.append(new_n)
                self._repack_bar(score, last_bar, "RH")
        else:
            lo, _hi, _bm = self._bar_bounds(self.sel_bar, score)
            ins_start = round(lo, 6)
            new_n = jianpu.Note(ins_start, dur, pitches, "RH")
            score.notes.append(new_n)
            self._repack_bar(score, self.sel_bar, "RH")

        spans = self._bar_spans(score)
        self.sel_note = new_n
        self.sel_lyric_note = new_n if new_n.pitches else None
        self.sel_target = "note"
        self.sel_bar = jianpu.bar_index_of(spans, new_n.start)
        self._after_mutation(score)
        if new_n.pitches:
            self.preview.play_note(new_n.pitches)
        self.pure_notation.scroll_to_note(new_n)
        self.pure_notation.canvas.focus_set()

    def _pure_set_dur(self, dur_val: float) -> None:
        self.input_dur = float(dur_val)
        if self.sel_note is not None and self.sel_note.voice != "LH":
            self._set_note_dur(dur_val)
        else:
            self._update_note_tools()
        self.pure_notation.canvas.focus_set()

    def _pure_toggle_dot(self) -> None:
        self.sel_voice = "RH"
        self.sel_lh_auto = None
        if self.sel_note is not None and self.sel_note.voice != "LH":
            self._toggle_note_dot()
        self.pure_notation.canvas.focus_set()

    def _pure_note_edit(self, action: str) -> None:
        self.sel_voice = "RH"
        self.sel_lh_auto = None
        if self.sel_note is not None and self.sel_note.voice == "LH":
            self.sel_note = None
        self._note_edit(action)
        self.pure_notation.canvas.focus_set()

    def _append_empty_bar(self) -> None:
        """在原谱末尾新增一个空白小节，方便从零手打续写乐曲。"""
        score = self.view_score or self.score
        if score is None:
            return
        self._push_undo()
        spans = list(jianpu.bar_spans_of(score))
        bl = score.meter[0] * 4.0 / max(score.meter[1], 1)
        last_end = spans[-1][1] if spans else 0.0
        spans.append((round(last_end, 6), round(last_end + bl, 6), score.meter))
        score.bar_spans = spans
        self.sel_bar = len(spans) - 1
        self.sel_note = None
        self._after_mutation(score)
        self._log(f"已在原谱末尾新增第 {len(spans)} 小节。")

    def _toggle_slur_pair(self) -> None:
        """一键用连音线连接当前音符与下一个音符（再次点击取消）。"""
        score = self.view_score or self.score
        n = self.sel_note
        if score is None or n is None or n.voice == "LH":
            messagebox.showinfo("提示", "请先在『① 原谱编辑器』点选要连线的起始音符。")
            return
        rh = sorted((m for m in score.notes if m.voice != "LH"), key=lambda m: (m.start, m.dur))
        if n not in rh:
            return
        idx = rh.index(n)
        if idx + 1 >= len(rh):
            messagebox.showinfo("提示", "当前已是最后一个音符，没有下一个音符可连。")
            return
        nxt = rh[idx + 1]
        self._push_undo()
        if n.slur_start > 0 and nxt.slur_end > 0:
            n.slur_start = max(0, n.slur_start - 1)
            nxt.slur_end = max(0, nxt.slur_end - 1)
            self._log("已取消两音连音线。")
        else:
            n.slur_start += 1
            nxt.slur_end += 1
            self._log("已添加两音连音线 (· ·)。")
        self._after_mutation(score)

    def _toggle_symbol(self, attr: str) -> None:
        """切换当前原谱音符的专业符号：连起( / 连止) / 延长号𝄐 / 跳音▼ / 重音>。"""
        score = self.view_score or self.score
        n = self.sel_note
        if score is None or n is None or n.voice == "LH":
            messagebox.showinfo("提示", "请先在『① 原谱编辑器』点选一个原谱音符。")
            return
        self._push_undo()
        if attr in ("slur_start", "slur_end"):
            cur = int(getattr(n, attr, 0) or 0)
            setattr(n, attr, 0 if cur > 0 else 1)
        else:
            setattr(n, attr, not bool(getattr(n, attr, False)))
        self._after_mutation(score)

    def _toggle_triplet(self) -> None:
        """为当前小节内当前音符及后续最多 2 个音符设置/取消三连音 3(...)（同步按 2/3 ↔ 3/2 换算实际时值）。"""
        score = self.view_score or self.score
        n = self.sel_note
        if score is None or n is None or n.voice == "LH":
            messagebox.showinfo("提示", "请先在『① 原谱编辑器』点选三连音起始音符。")
            return
        spans = self._bar_spans(score)
        b = jianpu.bar_index_of(spans, n.start)
        lo, hi, _bm = spans[b]
        bar_rh = sorted(
            (m for m in score.notes if m.voice != "LH" and lo - 1e-5 <= m.start < hi - 1e-5),
            key=lambda m: (m.start, m.dur),
        )
        if n not in bar_rh:
            return
        idx = bar_rh.index(n)
        grp = bar_rh[idx:idx + 3]
        self._push_undo()
        turn_off = (n.tuplet == 3)
        for g in grp:
            if turn_off:
                if g.tuplet == 3:
                    g.dur = round(g.dur * 1.5, 6)
                g.tuplet = 0
            else:
                if g.tuplet != 3:
                    g.dur = round(g.dur * (2.0 / 3.0), 6)
                g.tuplet = 3
        self._repack_bar(score, b, "RH")
        self._after_mutation(score)
        self._log("已取消三连音标记。" if turn_off else f"已为 {len(grp)} 个音符添加三连音 3(...)。")

    def _edit_grace_dialog(self) -> None:
        """为当前原谱音符添加/清除倚音（如输入 `5` 或 `6 5`，留空清除）。"""
        score = self.view_score or self.score
        n = self.sel_note
        if score is None or n is None or n.voice == "LH":
            messagebox.showinfo("提示", "请先在『① 原谱编辑器』点选一个原谱音符。")
            return
        cur = " ".join(jianpu.midi_to_token(p, score.key, score.octave) for p in (n.grace or []))
        val = simpledialog.askstring(
            "设置倚音",
            "输入倚音简谱音符（如 5 或 6 5 或 1'，留空则清除倚音）：",
            initialvalue=cur, parent=self.root)
        if val is None:
            return
        val = val.strip()
        self._push_undo()
        if not val:
            n.grace = []
        else:
            probe = jianpu.parse(
                f"@key {score.key}\n@octave {score.octave}\n{val}\n"
            )
            gps = [p for m in probe.notes for p in m.pitches]
            if not gps:
                self._undo_stack.pop()
                messagebox.showerror("格式有误", f"无法解析倚音：{val}")
                return
            n.grace = gps[:3]
        self._after_mutation(score)

    def _apply_note_dynamic(self) -> None:
        score = self.view_score or self.score
        n = self.sel_note
        if score is None or n is None or n.voice == "LH":
            return
        val = self.pure_dyn_var.get()
        self._push_undo()
        n.dynamic = "" if val == "无" else val
        self._after_mutation(score)

    def _apply_barline_style(self) -> None:
        score = self.view_score or self.score
        if score is None:
            return
        st = BARLINE_MAP.get(self.pure_barline_var.get(), "|")
        b = max(0, self.sel_bar)
        self._push_undo()
        if st == "|":
            if score.bar_styles.get(b) == "|:":
                score.bar_styles.pop(b, None)
            if score.bar_styles.get(b + 1) in (":|", "||", ":||:"):
                score.bar_styles.pop(b + 1, None)
        elif st == "|:":
            score.bar_styles[b] = "|:"
        else:
            # `:|`、`||`、`:||:` 均属于第 b 小节的右侧小节线（索引 b + 1）
            score.bar_styles[b + 1] = st
        self._after_mutation(score)
        self._log(f"已设置第 {b + 1} 小节线记号为 {st}。")

    def _apply_bar_volta(self) -> None:
        score = self.view_score or self.score
        if score is None:
            return
        v = VOLTA_MAP.get(self.pure_volta_var.get(), "")
        b = max(0, self.sel_bar)
        self._push_undo()
        if not v:
            score.endings.pop(b, None)
        else:
            score.endings[b] = v
        self._after_mutation(score)

    def _replace_bar_from_tokens(self, bar_idx: int, raw_tokens: str,
                                 lyrics_lines: list[str] | None = None,
                                 push_undo: bool = True) -> bool:
        """用简谱记号串严格替换第 bar_idx 小节（绝不推动后续小节，超拍自动爆红提示）。"""
        score = self.view_score or self.score
        if score is None:
            return False
        raw = (raw_tokens or "").strip()
        if not raw:
            return False
        spans = list(jianpu.bar_spans_of(score))
        b = max(0, min(len(spans) - 1, int(bar_idx)))
        lo, hi, bm = spans[b]
        probe = jianpu.parse(
            f"@key {score.key}\n@octave {score.octave}\n@meter {bm[0]}/{bm[1]}\n{raw}\n"
        )
        if not probe.notes:
            return False
        if push_undo:
            self._push_undo()
        if not score.bar_spans:
            score.bar_spans = list(spans)

        # 保留本小节已有歌词（若未传入新歌词，按音符序自动继承旧歌词避免意外丢失）
        old_bar_rh = sorted(
            (m for m in score.notes if m.voice != "LH" and lo - 1e-5 <= m.start < hi - 1e-5),
            key=lambda m: (m.start, m.dur),
        )
        old_pitched_lyrics = [dict(m.lyrics) for m in old_bar_rh if m.pitches]
        # 原小节若有小节内起音、越过小节线的延音，其落在下一小节的续音段必须原样保留，
        # 否则『改本节』会静默吃掉下一小节的连音尾巴（末小节不生成越界续音）。
        carry_out = (
            [
                (round(m.start + m.dur - hi, 6), list(m.pitches))
                for m in old_bar_rh if m.pitches and m.start + m.dur > hi + 1e-5
            ]
            if b + 1 < len(spans)
            else []
        )

        kept = [
            m for m in score.notes
            if not (m.voice != "LH" and lo - 1e-5 <= m.start < hi - 1e-5)
        ]
        new_notes = []
        p_idx = 0
        for idx_p, pn in enumerate(probe.notes):
            nn = copy.copy(pn)
            nn.start = round(lo + idx_p * 1e-4, 6)
            nn.pitches = list(pn.pitches)
            nn.grace = list(pn.grace)
            nn.voice = "RH"
            nn.lyrics = {}
            if not lyrics_lines and nn.pitches and p_idx < len(old_pitched_lyrics):
                nn.lyrics = dict(old_pitched_lyrics[p_idx])
            if nn.pitches:
                p_idx += 1
            new_notes.append(nn)

        # 把原跨小节延音的续音段接回去：尾音同音高则并回同一个连音音符（保留延音弧线），
        # 音高已被改写则单独补一个续音音符，绝不让下一小节凭空少一段时值。
        for rem, pitches in carry_out:
            if rem <= 1e-4 or not new_notes:
                continue
            tail = new_notes[-1]
            if tail.pitches == pitches:
                tail.dur = round(tail.dur + rem, 6)
            else:
                new_notes.append(jianpu.Note(round(hi, 6), rem, list(pitches), "RH"))

        kept.extend(new_notes)
        score.notes = kept
        actual_len, exp_bl = self._repack_bar(score, b, "RH")

        if lyrics_lines:
            for vi, lyr_txt in enumerate(lyrics_lines, 1):
                if lyr_txt and lyr_txt.strip():
                    jianpu.apply_bar_lyrics(score, b, vi, lyr_txt.strip())

        self.sel_note = new_notes[0] if new_notes else None
        self.sel_target = "note"
        self.sel_voice = "RH"
        self.sel_bar = b
        self.sel_lh_auto = None
        self._after_mutation(score)
        if actual_len > exp_bl + 0.04:
            self._log(f"⚠ 第 {b + 1} 小节总时值超拍：{actual_len:g}/{exp_bl:g} 拍（已爆红提示，未推动后续小节）。")
        return True

    def _apply_pure_bar_edit(self) -> None:
        """① 原谱编辑器行内『改本节』：仅修改原谱当前小节旋律（严锁小节不推后，超拍爆红）。"""
        raw = self.pure_bar_edit_var.get().strip()
        if not raw:
            return
        if not self._replace_bar_from_tokens(self.sel_bar, raw, lyrics_lines=None, push_undo=True):
            messagebox.showerror("格式有误", f"无法解析本小节简谱：{raw}")
            return
        if self.sel_note and self.sel_note.pitches:
            self.preview.play_note(self.sel_note.pitches)
        self.pure_notation.canvas.focus_set()

    def _play_pure_melody(self) -> None:
        """仅试听纯简谱原旋律（零伴奏），支持按『执行反复』开关展开反复记号。"""
        score = self._effective_score(self.view_score or self.score)
        if score is None or not any(n.voice != "LH" and n.pitches for n in score.notes):
            messagebox.showinfo("提示", "当前原谱还没有音符。")
            return
        self._cancel_listen_job()
        self.stop(silent=True)
        play_score = score
        bar_map = list(range(len(jianpu.bar_spans_of(score))))
        if self.follow_repeats_var.get() and jianpu.has_repeats(score):
            play_score, _, bar_map = jianpu.expand_repeats(score)
        play_spans = list(jianpu.bar_spans_of(play_score))
        song = arrange.build_score_only(play_score, include_lh=False)
        bar = max(0, self.sel_bar)
        cached = self.audio_preview.cached_wav(song)
        if cached:
            self._start_audio_preview(cached, song.tempo, song.meter, bar, 0,
                                      intro_beats=0.0, play_spans=play_spans, bar_map=bar_map)
            return
        seq = self.audio_preview.next_seq()
        self._stop_cursor()
        self.preview_state.configure(text="渲染纯原谱试听中…")

        def run_ren() -> None:
            try:
                wav_path = self.audio_preview.render_for_preview(song)
                self.q.put(("preview_ready", seq, wav_path, song.tempo, song.meter,
                            bar, 0, 0.0, play_spans, bar_map))
            except Exception as e:                   # noqa: BLE001
                self.q.put(("preview_error", seq, f"{type(e).__name__}: {e}"))

        threading.Thread(target=run_ren, daemon=True).start()

    def _toggle_pure_preview(self) -> None:
        if self.audio_preview.playing():
            self._stop_preview()
        else:
            self._play_pure_melody()

    # ------------------------------------------------------------ ② 伴奏编辑器交互（严格锁定原谱）

    def _pick(self, kind: str, payload) -> None:
        self.notation.canvas.focus_set()
        if kind == "lyric":
            note_obj, v_num = payload
            self.sel_lyric_note = note_obj
            self.sel_verse = int(v_num)
            self.sel_lh_auto = None
            spans = self._bar_spans()
            self.sel_bar = jianpu.bar_index_of(spans, note_obj.start)
            self.start_bar_var.set(self.sel_bar + 1)
            self._update_note_tools()
            cur_syl = (note_obj.lyrics or {}).get(int(v_num), "") or "空"
            self.note_label.configure(
                text=f"歌词第{v_num}段·第{self.sel_bar + 1}节[{cur_syl}] (双击改/右键移)",
                foreground="#2f6f52",
            )
            self._refresh_notation()
            return
        if kind == "note":
            if payload.voice != "LH":
                # ② 伴奏编辑器内点击原谱主旋律：仅试听定位，严禁修改原谱！
                spans = self._bar_spans()
                self.sel_note = None
                self.sel_lh_auto = None
                self.sel_voice = "LH"
                self.sel_bar = jianpu.bar_index_of(spans, payload.start)
                self.start_bar_var.set(self.sel_bar + 1)
                self._update_note_tools()
                self.note_label.configure(
                    text=f"🔒 原谱第 {self.sel_bar + 1} 节已锁(去①改原谱)",
                    foreground="#b05a1a",
                )
                self._refresh_notation()
                if payload.pitches:
                    self.preview.play_note(payload.pitches)
                return
            self.sel_note = payload
            self.sel_lh_auto = None
            self.sel_voice = "LH"
            spans = self._bar_spans()
            self.sel_bar = jianpu.bar_index_of(spans, payload.start)
            b_lo = spans[self.sel_bar][0] if self.sel_bar < len(spans) else 0.0
            self.sel_beat_in_bar = round(max(0.0, payload.start - b_lo), 4)
            self.start_bar_var.set(self.sel_bar + 1)
            self._update_note_tools()
            self._refresh_notation()
            if payload.pitches:
                self.preview.play_note(payload.pitches)
        elif kind == "lh_auto":
            bar_idx, span_idx, beat0, dur, pitches = payload
            self.sel_note = None
            self.sel_lh_auto = (int(bar_idx), int(span_idx), float(beat0),
                                float(dur), list(pitches))
            self.sel_voice = "LH"
            self.sel_bar = int(bar_idx)
            self.sel_beat_in_bar = float(beat0)
            self.start_bar_var.set(self.sel_bar + 1)
            self._update_note_tools()
            self._refresh_notation()
            if pitches:
                self.preview.play_note(pitches)
        elif kind in ("bar", "lh_bar"):
            bar_idx, beat_in = payload if isinstance(payload, tuple) else (int(payload), 0.0)
            self.sel_note = None
            self.sel_lh_auto = None
            self.sel_voice = "LH"
            self.sel_bar = int(bar_idx)
            self.sel_beat_in_bar = float(beat_in)
            self.start_bar_var.set(self.sel_bar + 1)
            self._update_note_tools()
            self._refresh_notation()
        elif kind == "barline":
            bar_idx = int(payload)
            self.sel_bar = max(0, bar_idx - 1)
            self.start_bar_var.set(self.sel_bar + 1)
            self._update_note_tools()
            self._refresh_notation()
        elif kind == "bar_meter":
            self._guard_rh_edit("修改拍号")
        elif kind == "chord":
            self.sel_bar = int(payload)
            self.sel_lh_auto = None
            self.sel_voice = "LH"
            self.start_bar_var.set(self.sel_bar + 1)
            self._update_note_tools()
            self._refresh_notation()
            self.bar_chord_box.focus_set()
            self.bar_chord_box.selection_range(0, "end")
        elif kind in ("title", "key", "meter", "tempo"):
            if self._guard_rh_edit("修改曲谱调号/拍号"):
                self._edit_meta(kind)

    def _double_pick(self, kind: str, payload) -> None:
        self.notation.canvas.focus_set()
        if kind == "lyric":
            note_obj, v_num = payload
            self.sel_lyric_note = note_obj
            self.sel_verse = int(v_num)
            self._update_note_tools()
            self._edit_single_lyric_dialog(note_obj, int(v_num))
            return
        if kind == "note":
            if payload.voice != "LH":
                self._guard_rh_edit("修改原谱音符")
                return
            self.sel_note = payload
            self.sel_lh_auto = None
            self.sel_voice = "LH"
            self._update_note_tools()
            self._edit_note_dialog(payload)
        elif kind == "lh_auto":
            bar_idx, span_idx, beat0, dur, pitches = payload
            score = self.view_score or self.score
            if score is None:
                return
            self._push_undo()
            snap_notes = copy.deepcopy(score.notes)
            snap_bars = set(score.lh_custom_bars)
            n = self._materialize_lh_bar(int(bar_idx), int(span_idx), push_undo=False)
            if n is not None:
                self._update_note_tools()
                if not self._edit_note_dialog(n, push_undo=False):
                    self._undo_stack.pop()
                    score.notes = snap_notes
                    score.lh_custom_bars = snap_bars
                    self.sel_note = None
                    self.sel_lh_auto = (int(bar_idx), int(span_idx), float(beat0),
                                        float(dur), list(pitches))
                    self._update_note_tools()
                    self._refresh_notation()
        elif kind == "bar":
            self._guard_rh_edit("插入原谱音符")
        elif kind == "lh_bar":
            bar_idx, beat_in = payload if isinstance(payload, tuple) else (int(payload), 0.0)
            self._insert_note_at(int(bar_idx), float(beat_in), voice="LH")
        elif kind in ("bar_meter", "barline"):
            self._guard_rh_edit("调整原谱小节线")
        elif kind == "chord":
            self._edit_chord(int(payload))
        elif kind in ("title", "key", "meter", "tempo"):
            self._guard_rh_edit("修改原谱信息")

    def _right_pick(self, event: tk.Event, kind: str | None, payload) -> None:
        self.notation.canvas.focus_set()
        score = self.view_score or self.score
        custom_lh = arrange.custom_lh_bars_of(score) if score else set()
        menu = tk.Menu(self.root, tearoff=0)
        if kind == "lyric" and payload is not None:
            note_obj, v_num = payload
            self.sel_target = "lyric"
            self.sel_lyric_note = note_obj
            self.sel_verse = int(v_num)
            spans = self._bar_spans()
            bar_idx = jianpu.bar_index_of(spans, note_obj.start)
            self.sel_bar = bar_idx
            self._update_note_tools()
            self._refresh_notation()
            cur_syl = (note_obj.lyrics or {}).get(int(v_num), "") or "空"
            menu.add_command(
                label=f"换字（第 {v_num} 段，当前：{cur_syl}）…",
                command=lambda n=note_obj, v=int(v_num): self._open_inline_lyric_editor(n, v),
            )
            menu.add_command(
                label="删掉这个字不要 (Delete)",
                command=lambda n=note_obj, v=int(v_num): self._clear_note_lyric(n, v),
            )
            menu.add_separator()
            menu.add_command(
                label="← 只左移这一个字 (Shift+←)",
                command=lambda n=note_obj, v=int(v_num): self._move_single_lyric(-1, note=n, verse=v),
            )
            menu.add_command(
                label="→ 只右移这一个字 (Shift+→)",
                command=lambda n=note_obj, v=int(v_num): self._move_single_lyric(1, note=n, verse=v),
            )
            menu.add_separator()
            menu.add_command(
                label=f"编辑第 {bar_idx + 1} 小节整节歌词（第 {v_num} 段）…",
                command=lambda b=bar_idx, v=int(v_num): self._edit_bar_lyrics_dialog(bar=b, verse=v),
            )
            menu.add_command(
                label="← 歌词从此左推一音（本小节）",
                command=lambda n=note_obj, v=int(v_num): self._shift_lyric(-1, "bar", note=n, verse=v),
            )
            menu.add_command(
                label="→ 歌词从此右推一音（本小节）",
                command=lambda n=note_obj, v=int(v_num): self._shift_lyric(1, "bar", note=n, verse=v),
            )
            menu.add_command(
                label="← 歌词从此左推一音（到曲尾）",
                command=lambda n=note_obj, v=int(v_num): self._shift_lyric(-1, "song", note=n, verse=v),
            )
            menu.add_command(
                label="→ 歌词从此右推一音（到曲尾）",
                command=lambda n=note_obj, v=int(v_num): self._shift_lyric(1, "song", note=n, verse=v),
            )
        elif kind == "note" and payload is not None:
            is_lh = (payload.voice == "LH")
            spans = self._bar_spans()
            bar_idx = jianpu.bar_index_of(spans, payload.start)
            self.sel_bar = bar_idx
            if not is_lh:
                # ② 伴奏编辑器：右键原谱音符绝不提供修改原谱操作，引导前往①原谱编辑器
                menu.add_command(
                    label="🔒 原谱受保护 — 前往『① 原谱编辑器』修改原谱",
                    command=lambda n=payload: (
                        self.left_nb.select(self.tab_pure),
                        self._pure_pick("note", n),
                    ),
                )
                menu.add_separator()
                menu.add_command(label=f"修改第 {bar_idx + 1} 小节和弦记号…",
                                 command=lambda b=bar_idx: self._edit_chord(b))
                menu.add_command(label="🔄 重新生成伴奏（不改原谱）",
                                 command=lambda: self.regenerate_accompaniment(switch_tab=False))
            else:
                self.sel_note = payload
                self.sel_lh_auto = None
                self.sel_voice = "LH"
                self._update_note_tools()
                self._refresh_notation()
                menu.add_command(label="编辑左手和弦/音符…",
                                 command=lambda n=payload: self._edit_note_dialog(n))
                if len(payload.pitches) >= 2:
                    menu.add_command(label="和弦转位（低音移高八度）",
                                     command=lambda: self._note_edit("invert"))
                menu.add_command(label="左手降八度 (↓8)", command=lambda: self._note_edit("down8"))
                menu.add_command(label="左手升八度 (↑8)", command=lambda: self._note_edit("up8"))
                menu.add_command(label="在后面插入左手音符", command=lambda: self._note_edit("insert"))
                menu.add_command(label="切换左手音符 / 休止", command=lambda: self._note_edit("toggle_rest"))
                menu.add_command(label="删除该左手音符", command=lambda: self._note_edit("delete"))
                menu.add_separator()
                menu.add_command(label=f"还原第 {bar_idx + 1} 小节为自动左手",
                                 command=lambda b=bar_idx: self._reset_custom_lh(bar=b))
                menu.add_command(label=f"修改第 {bar_idx + 1} 小节和弦记号…",
                                 command=lambda b=bar_idx: self._edit_chord(b))
        elif kind == "lh_auto" and payload is not None:
            bar_idx, span_idx, beat0, dur, pitches = payload
            self.sel_note = None
            self.sel_lh_auto = (int(bar_idx), int(span_idx), float(beat0),
                                float(dur), list(pitches))
            self.sel_voice = "LH"
            self.sel_bar = int(bar_idx)
            self._update_note_tools()
            self._refresh_notation()
            menu.add_command(
                label="直接编辑左手和弦音（音高/构成音/时值）…",
                command=lambda b=int(bar_idx), s=int(span_idx): self._double_pick(
                    "lh_auto", (b, s, beat0, dur, pitches)))
            menu.add_command(label="左手和弦降八度 (↓8)",
                             command=lambda: self._note_edit("down8"))
            menu.add_command(label="左手和弦升八度 (↑8)",
                             command=lambda: self._note_edit("up8"))
            menu.add_command(label="左手和弦转位（低音移高八度）",
                             command=lambda: self._note_edit("invert"))
            menu.add_command(label="本小节左手改为休止 (0)",
                             command=lambda: self._note_edit("toggle_rest"))
            menu.add_separator()
            menu.add_command(label=f"修改第 {int(bar_idx) + 1} 小节和弦记号…",
                             command=lambda b=int(bar_idx): self._edit_chord(b))
        elif kind in ("bar", "lh_bar"):
            bar_idx, beat_in = payload if isinstance(payload, tuple) else (int(payload), 0.0)
            self.sel_bar = int(bar_idx)
            self.sel_beat_in_bar = float(beat_in)
            self.sel_voice = "LH"
            menu.add_command(
                label=f"在第 {bar_idx + 1} 小节第 {beat_in + 1:g} 拍插入左手伴奏音符",
                command=lambda b=bar_idx, bt=beat_in: self._insert_note_at(b, bt, voice="LH"))
            menu.add_command(label=f"修改第 {bar_idx + 1} 小节和弦记号…",
                             command=lambda b=bar_idx: self._edit_chord(b))
            if bar_idx in custom_lh:
                menu.add_command(label=f"还原第 {bar_idx + 1} 小节为自动左手",
                                 command=lambda b=bar_idx: self._reset_custom_lh(bar=b))
        elif kind == "chord":
            bar_idx = int(payload)
            menu.add_command(label=f"修改第 {bar_idx + 1} 小节和弦记号…",
                             command=lambda b=bar_idx: self._edit_chord(b))
            menu.add_command(label=f"在第 {bar_idx + 1} 小节插入左手和弦",
                             command=lambda b=bar_idx: self._insert_note_at(b, 0.0, voice="LH"))
            if bar_idx in custom_lh:
                menu.add_command(label=f"还原第 {bar_idx + 1} 小节为自动左手",
                                 command=lambda b=bar_idx: self._reset_custom_lh(bar=b))
        menu.add_separator()
        menu.add_command(label="🔄 重新生成伴奏（不改原谱）",
                         command=lambda: self.regenerate_accompaniment(switch_tab=False))
        menu.add_command(label="左手伴奏整体降八度 (-12)", command=lambda: self.transpose_all(-12, "lh"))
        menu.add_command(label="左手伴奏整体升八度 (+12)", command=lambda: self.transpose_all(12, "lh"))
        if custom_lh:
            menu.add_command(label="还原全部左手为自动伴奏",
                             command=lambda: self._reset_custom_lh(bar=None))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _edit_meta(self, field: str) -> None:
        score = self.view_score or self.score
        if score is None:
            return
        if field == "title":
            val = simpledialog.askstring("修改曲名", "输入新的曲名：",
                                         initialvalue=score.title, parent=self.root)
            if not val or not val.strip():
                return
            self._push_undo()
            score.title = val.strip()
        elif field == "key":
            val = simpledialog.askstring(
                "修改调号",
                "输入调名（支持 C/D/E/F/G/A/B、bB/bE/bA/F# 以及 Am/Em/Dm 等小调）：",
                initialvalue=score.key, parent=self.root)
            if not val or not val.strip():
                return
            self._push_undo()
            score.key = val.strip()
            # 改调后重配调内和弦，保持和声一致
            self.harmony = None
        elif field == "meter":
            val = simpledialog.askstring(
                "修改拍号", "输入拍号（如 4/4、3/4、2/4、6/8）：",
                initialvalue=f"{score.meter[0]}/{score.meter[1]}", parent=self.root)
            if not val or "/" not in val:
                return
            try:
                a_s, b_s = val.split("/", 1)
                a, b = int(a_s.strip()), int(b_s.strip())
                if a <= 0 or b not in (1, 2, 4, 8, 16):
                    raise ValueError
            except ValueError:
                messagebox.showerror("拍号有误", "请输入合法拍号，如 4/4、3/4、2/4、6/8。")
                return
            self._push_undo()
            old_meter = score.meter
            score.meter = (a, b)
            new_bl = a * 4.0 / b
            if score.bar_spans:
                if not score.notes:
                    n_b = len(score.bar_spans)
                    score.bar_spans = [
                        (round(i * new_bl, 6), round((i + 1) * new_bl, 6), (a, b))
                        for i in range(n_b)
                    ]
                else:
                    match_new = sum(
                        1 for lo_s, hi_s, _ in score.bar_spans
                        if abs((hi_s - lo_s) - new_bl) <= 0.05
                    )
                    if match_new >= max(1, len(score.bar_spans) // 2):
                        score.bar_spans = [
                            (lo_s, hi_s, (a, b) if bm_s == old_meter else bm_s)
                            for lo_s, hi_s, bm_s in score.bar_spans
                        ]
                    else:
                        score.bar_spans = []
            self.harmony = None
        elif field == "tempo":
            val = simpledialog.askinteger(
                "修改速度", "输入速度（每分钟拍数 20~260）：",
                initialvalue=score.tempo, minvalue=20, maxvalue=260, parent=self.root)
            if val is None:
                return
            self._push_undo()
            score.tempo = int(val)
        self._after_mutation(score)
        self._log(f"已更新谱面：{score.title}｜1={score.key}｜{score.meter[0]}/{score.meter[1]}｜♩={score.tempo}")

    def _edit_note_dialog(self, note: jianpu.Note, push_undo: bool = True) -> bool:
        """双击任意音符/休止弹出的快速编辑框：可一步改音级、升降、八度、和弦与时值。"""
        score = self.view_score or self.score
        if score is None or note not in score.notes:
            return False
        if not note.pitches:
            cur_tok = "0"
        elif len(note.pitches) == 1:
            cur_tok = jianpu.midi_to_token(note.pitches[0], score.key, score.octave)
        else:
            cur_tok = "[" + " ".join(
                jianpu.midi_to_token(p, score.key, score.octave) for p in note.pitches
            ) + "]"
        cur_marks = jianpu.dur_marks(note.dur)
        cur_expr = f"{cur_tok}{cur_marks}"
        val = simpledialog.askstring(
            "编辑左手和弦/音符" if note.voice == "LH" else "编辑音符",
            "输入简谱音符/和弦记号（含升降/八度/时值）：\n"
            "例：1  5_  #4  b7  1'  6,  2-  3.  0（休止）  [1, 3, 5,]---",
            initialvalue=cur_expr, parent=self.root)
        if not val or not val.strip():
            return False
        probe = jianpu.parse(
            f"@key {score.key}\n@octave {score.octave}\n@meter {score.meter[0]}/{score.meter[1]}\n{val.strip()}\n"
        )
        if not probe.notes:
            messagebox.showerror("格式有误", f"无法解析音符：{val}")
            return False
        new_n = probe.notes[0]
        if push_undo:
            self._push_undo()
        old_dur = note.dur
        note.pitches = list(new_n.pitches)
        note.dur = new_n.dur
        if abs(new_n.dur - old_dur) > 1e-6:
            spans = self._bar_spans(score)
            b = jianpu.bar_index_of(spans, note.start)
            self._repack_bar(score, b, note.voice)
        self._after_mutation(score)
        if note.pitches:
            self.preview.play_note(note.pitches)
        return True

    def _materialize_lh_bar(self, bar: int, pick_span: int = 0,
                            push_undo: bool = True) -> jianpu.Note | None:
        """把第 bar 小节的自动左手伴奏转成可逐音编辑的 @voice LH 音符（保留完整分解/半分解/柱式全音符）。"""
        score = self.view_score or self.score
        if score is None:
            return None
        if not self.harmony:
            self.arrange_now(quiet=True)
        lo, hi, _bm = self._bar_bounds(bar, score)
        bl = max(0.25, hi - lo)
        if push_undo:
            self._push_undo()
        score.notes = [
            m for m in score.notes
            if not (m.voice == "LH" and lo - 1e-5 <= m.start < hi - 1e-5)
        ]
        created: list[jianpu.Note] = []
        # 优先使用实际编排出来的该小节全音符（所听即所见，改其中 1 个音时其余伴奏音全部保留！）
        bar_arranged = [
            n for n in (self.arranged_lh_notes if self.show_full_lh_var.get() else [])
            if lo - 1e-5 <= n.start < hi - 1e-5
        ]
        if bar_arranged:
            for an in sorted(bar_arranged, key=lambda m: (m.start, m.dur)):
                nn = jianpu.Note(round(an.start, 6), round(an.dur, 6), list(an.pitches), "LH")
                score.notes.append(nn)
                created.append(nn)
        else:
            chs = (self.harmony[bar] if (self.harmony and 0 <= bar < len(self.harmony))
                   else [arrange.parse_chord(score.key.rstrip("m") or "C")])
            lh_shift = int(getattr(score, "lh_shift", 0) or 0)
            step = bl / max(1, len(chs))
            for idx, ch in enumerate(chs):
                voicing = notation.chord_voicing(ch, lh_shift)
                nn = jianpu.Note(round(lo + idx * step, 6), round(step, 6), list(voicing), "LH")
                score.notes.append(nn)
                created.append(nn)
        score.lh_custom_bars.add(bar)
        score.notes.sort(key=lambda m: (m.voice, m.start, m.dur))
        self.sel_lh_auto = None
        self.sel_voice = "LH"
        self.sel_bar = bar
        self.sel_note = created[min(max(0, pick_span), len(created) - 1)] if created else None
        return self.sel_note

    # ------------------------------------------------------------ 小节线 / 拍号 / 复制粘贴 / 原图对照 / 导出专业谱

    def _split_bar_at_selection(self) -> None:
        """在当前选中音符前（或本小节中点）手动插入小节线 `|`，把 1 小节拆成 2 小节。"""
        if not self._guard_rh_edit("插入小节线"):
            return
        score = self.view_score or self.score
        if score is None:
            return
        spans = list(jianpu.bar_spans_of(score))
        b = max(0, min(len(spans) - 1, self.sel_bar))
        lo, hi, bm = spans[b]
        cut = None
        if self.sel_note is not None and lo + 0.05 < self.sel_note.start < hi - 0.05:
            cut = round(self.sel_note.start, 6)
        elif lo + 0.05 < lo + self.sel_beat_in_bar < hi - 0.05:
            cut = round(lo + self.sel_beat_in_bar, 6)
        else:
            mid = round((lo + hi) * 0.5, 6)
            if mid > lo + 0.05 and mid < hi - 0.05:
                cut = mid
        if cut is None:
            messagebox.showinfo("提示", "当前小节太短，无法再拆小节线。")
            return
        self._push_undo()
        spans[b:b + 1] = [(lo, cut, bm), (cut, hi, bm)]
        score.bar_spans = spans
        if self.harmony and b < len(self.harmony):
            self.harmony.insert(b + 1, list(self.harmony[b]))
        score.lh_custom_bars = {
            (idx + 1 if idx > b else idx) for idx in score.lh_custom_bars
        }
        if b in score.lh_custom_bars:
            score.lh_custom_bars.add(b + 1)
        if score.endings:
            score.endings = {
                (k + 1 if k > b else k): v for k, v in score.endings.items()
            }
        if score.bar_styles:
            score.bar_styles = {
                (k + 1 if k > b else k): v for k, v in score.bar_styles.items()
            }
        self.sel_lh_auto = None
        self._after_mutation(score)
        self._log(f"已在第 {b + 1} 小节第 {cut - lo:g} 拍处插入小节线（拆为第 {b + 1}/{b + 2} 小节）。")

    def _merge_bar_next(self, bar: int | None = None) -> None:
        """删除当前小节右侧的小节线，把相邻两小节合并成一小节。"""
        if not self._guard_rh_edit("合并小节"):
            return
        score = self.view_score or self.score
        if score is None:
            return
        spans = list(jianpu.bar_spans_of(score))
        b = self.sel_bar if bar is None else int(bar)
        if not (0 <= b < len(spans) - 1):
            messagebox.showinfo("提示", "最后一小节后面没有可合并的小节线。")
            return
        self._push_undo()
        lo1, _hi1, bm1 = spans[b]
        _lo2, hi2, _bm2 = spans[b + 1]
        spans[b:b + 2] = [(lo1, hi2, bm1)]
        score.bar_spans = spans
        if self.harmony and b + 1 < len(self.harmony):
            self.harmony.pop(b + 1)
        new_lh: set[int] = set()
        for idx in score.lh_custom_bars:
            if idx == b + 1:
                new_lh.add(b)
            elif idx > b + 1:
                new_lh.add(idx - 1)
            else:
                new_lh.add(idx)
        score.lh_custom_bars = new_lh
        if score.endings:
            score.endings = {
                (k - 1 if k > b + 1 else k): v
                for k, v in score.endings.items() if k != b + 1
            }
        if score.bar_styles:
            score.bar_styles = {
                (k - 1 if k > b + 1 else k): v
                for k, v in score.bar_styles.items() if k != b + 1
            }
        self.sel_bar = b
        self.sel_lh_auto = None
        self._after_mutation(score)
        self._log(f"已删除第 {b + 1}/{b + 2} 小节间的小节线并合并。")

    def _edit_bar_meter(self, bar: int | None = None) -> None:
        """修改指定小节的拍号（支持曲中临时变拍如 2/4、3/4、4/4、6/8）。"""
        if not self._guard_rh_edit("修改拍号"):
            return
        score = self.view_score or self.score
        if score is None:
            return
        spans = list(jianpu.bar_spans_of(score))
        b = self.sel_bar if bar is None else max(0, min(len(spans) - 1, int(bar)))
        cur_m = spans[b][2]
        val = simpledialog.askstring(
            "修改本小节拍号",
            f"第 {b + 1} 小节当前拍号 {cur_m[0]}/{cur_m[1]}。\n"
            "输入新拍号（如 2/4、3/4、4/4、6/8；在末尾加 + 如 4/4+ 表示从本节起往后全部生效）：",
            initialvalue=f"{cur_m[0]}/{cur_m[1]}", parent=self.root)
        if not val or "/" not in val:
            return
        apply_rest = val.strip().endswith("+")
        clean = val.strip().rstrip("+").strip()
        try:
            a_s, b_s = clean.split("/", 1)
            a, den = int(a_s.strip()), int(b_s.strip())
            if a <= 0 or den not in (1, 2, 4, 8, 16):
                raise ValueError
        except ValueError:
            messagebox.showerror("拍号有误", "请输入合法拍号，如 2/4、3/4、4/4、6/8。")
            return
        self._push_undo()
        if apply_rest:
            for idx in range(b, len(spans)):
                lo, hi, _ = spans[idx]
                spans[idx] = (lo, hi, (a, den))
            if b == 0:
                score.meter = (a, den)
        else:
            lo, hi, _ = spans[b]
            spans[b] = (lo, hi, (a, den))
            if b == 0:
                score.meter = (a, den)
        score.bar_spans = spans
        self._after_mutation(score)
        self._log(f"已将第 {b + 1} 小节{'及之后' if apply_rest else ''}拍号改为 {a}/{den}。")

    def _rebar_by_meter(self) -> None:
        """清除自定义小节线，按主拍号重新均匀切分全部小节。"""
        if not self._guard_rh_edit("重排小节线"):
            return
        score = self.view_score or self.score
        if score is None:
            return
        self._push_undo()
        score.bar_spans = []
        self.harmony = None
        self.sel_lh_auto = None
        self._after_mutation(score)
        self._log(f"已按主拍号 {score.meter[0]}/{score.meter[1]} 重排全部小节线。")

    def _copy_bar(self) -> None:
        """复制当前小节（右手或左手）的音符到剪贴板（保留完整专业符号与歌词）。"""
        score = self.view_score or self.score
        if score is None:
            return
        b = self.sel_bar
        lo, hi, _bm = self._bar_bounds(b, score)
        is_lh = (self.sel_voice == "LH")
        if is_lh and b not in arrange.custom_lh_bars_of(score):
            src = [n for n in self.arranged_lh_notes if lo - 1e-5 <= n.start < hi - 1e-5]
        else:
            src = [n for n in score.notes
                   if ((n.voice == "LH") == is_lh) and lo - 1e-5 <= n.start < hi - 1e-5]
        items = [(round(n.start - lo, 6), copy.deepcopy(n))
                 for n in sorted(src, key=lambda m: (m.start, m.dur))]
        self._bar_clipboard = ("LH" if is_lh else "RH", items)
        self._log(f"已复制{'左手' if is_lh else '右手'}第 {b + 1} 小节（{len(items)} 个音符）。")

    def _paste_bar(self) -> None:
        """把剪贴板中的小节音符粘贴替换到当前小节。"""
        score = self.view_score or self.score
        if score is None or not self._bar_clipboard:
            messagebox.showinfo("剪贴板为空", "请先选中一个小节并点『复制节』。")
            return
        voice, items = self._bar_clipboard
        if not items:
            return
        if voice != "LH" and not self._guard_rh_edit("粘贴原谱小节"):
            return
        b = self.sel_bar
        lo, hi, _bm = self._bar_bounds(b, score)
        self._push_undo()
        kept = [
            m for m in score.notes
            if not (((m.voice == "LH") == (voice == "LH")) and lo - 1e-5 <= m.start < hi - 1e-5)
        ]
        pasted: list[jianpu.Note] = []
        for idx_p, (_rel_s, tmpl) in enumerate(items):
            nn = copy.deepcopy(tmpl)
            nn.start = round(lo + idx_p * 1e-4, 6)
            nn.voice = voice
            pasted.append(nn)
        if voice == "LH":
            score.lh_custom_bars.add(b)
        kept.extend(pasted)
        score.notes = kept
        self._repack_bar(score, b, voice)
        self.sel_note = pasted[0] if pasted else None
        self.sel_voice = voice
        self.sel_lh_auto = None
        self._after_mutation(score)
        self._log(f"已粘贴到{'左手' if voice == 'LH' else '右手'}第 {b + 1} 小节。")

    def _attach_owned_window(self, win: tk.Toplevel, owner: tk.Misc | None = None,
                             allow_maximize: bool = False) -> None:
        """把子窗口绑定为主窗口（或父子窗口）的原生 Owned 窗口：
        - 点击/操作主窗口时，子窗口始终保持在主窗口前面，不会被主窗口遮挡；
        - 绝不使用 `-topmost` 全局置顶，切换到其他软件时正常退到其他软件后面；
        - Windows 下为大图预览/对照窗口保留标题栏最大化按钮（WS_MAXIMIZEBOX）。
        """
        parent = owner.winfo_toplevel() if owner is not None else self.root
        win.transient(parent)
        try:
            win.attributes("-topmost", False)
        except Exception:
            pass
        if allow_maximize and os.name == "nt":
            done_flag = {"ok": False}

            def _restore_maxbox(_e=None) -> None:
                if done_flag["ok"]:
                    return
                try:
                    if not win.winfo_exists() or not win.winfo_ismapped():
                        return
                    u32 = ctypes.windll.user32
                    hwnd = u32.GetParent(win.winfo_id()) or win.winfo_id()
                    if not hwnd:
                        return
                    GWL_STYLE = -16
                    WS_MAXIMIZEBOX = 0x00010000
                    SWP_NOMOVE = 0x0002
                    SWP_NOSIZE = 0x0001
                    SWP_NOZORDER = 0x0004
                    SWP_FRAMECHANGED = 0x0020
                    st = u32.GetWindowLongW(hwnd, GWL_STYLE)
                    u32.SetWindowLongW(hwnd, GWL_STYLE, st | WS_MAXIMIZEBOX)
                    u32.SetWindowPos(
                        hwnd, 0, 0, 0, 0, 0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED,
                    )
                    done_flag["ok"] = True
                except Exception:
                    pass

            win.bind("<Map>", _restore_maxbox, add="+")
            win.after(30, _restore_maxbox)

    def _open_vlm_settings(self, parent: tk.Misc | None = None) -> None:
        """配置 VLM 多模态大模型精修接口（本地 Ollama / 通义千问 Qwen-VL / Gemini / OpenAI 兼容）。"""
        cfg = vlm_refine.load_vlm_config()
        owner = parent.winfo_toplevel() if parent is not None else self.root
        dlg = tk.Toplevel(owner)
        dlg.title("VLM 多模态识谱精修设置（用于单小节裁图高精度重识）")
        dlg.geometry("560x340")
        dlg.resizable(False, False)
        self._attach_owned_window(dlg, owner=owner)
        dlg.grab_set()

        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(1, weight=1)

        v_enabled = tk.BooleanVar(value=bool(cfg.get("enabled")))
        v_preset = tk.StringVar(value="")
        v_provider = tk.StringVar(value=str(cfg.get("provider") or "ollama"))
        v_endpoint = tk.StringVar(value=str(cfg.get("endpoint") or ""))
        v_model = tk.StringVar(value=str(cfg.get("model") or ""))
        v_key = tk.StringVar(value=str(cfg.get("api_key") or ""))

        ttk.Checkbutton(
            frm, text="启用 VLM 混合精修（『自动精修』将优先用 VLM 识别框选小节，未启用则离线交叉精修）",
            variable=v_enabled,
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))

        ttk.Label(frm, text="快速预设：").grid(row=1, column=0, sticky="w", pady=4)
        cb_pre = ttk.Combobox(frm, textvariable=v_preset, state="readonly",
                              values=list(vlm_refine.VLM_PRESETS.keys()))
        cb_pre.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=4)

        def _on_preset(_e=None) -> None:
            p = vlm_refine.VLM_PRESETS.get(v_preset.get())
            if p:
                v_provider.set(p["provider"])
                v_endpoint.set(p["endpoint"])
                v_model.set(p["model"])
                v_enabled.set(True)

        cb_pre.bind("<<ComboboxSelected>>", _on_preset)

        ttk.Label(frm, text="协议类型：").grid(row=2, column=0, sticky="w", pady=4)
        ttk.Combobox(frm, textvariable=v_provider, state="readonly",
                     values=["ollama", "openai", "gemini"]).grid(row=2, column=1, sticky="ew", padx=(8, 0), pady=4)

        ttk.Label(frm, text="接口地址 (URL)：").grid(row=3, column=0, sticky="w", pady=4)
        ttk.Entry(frm, textvariable=v_endpoint, font=FONT_MONO_S).grid(row=3, column=1, sticky="ew", padx=(8, 0), pady=4)

        ttk.Label(frm, text="模型名称：").grid(row=4, column=0, sticky="w", pady=4)
        ttk.Entry(frm, textvariable=v_model, font=FONT_MONO_S).grid(row=4, column=1, sticky="ew", padx=(8, 0), pady=4)

        ttk.Label(frm, text="API Key（Ollama 可留空）：").grid(row=5, column=0, sticky="w", pady=4)
        ttk.Entry(frm, textvariable=v_key, show="*", font=FONT_MONO_S).grid(row=5, column=1, sticky="ew", padx=(8, 0), pady=4)

        ttk.Label(
            frm,
            text="说明：本地 Ollama 运行 `ollama pull qwen2.5vl:7b` 即可全免费离线精修；云端 API 仅上传当前单小节裁图。",
            font=FONT_UI_S, foreground="#5b6570", wraplength=510,
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=(8, 6))

        def _save() -> None:
            vlm_refine.save_vlm_config({
                "enabled": bool(v_enabled.get()),
                "provider": v_provider.get().strip() or "ollama",
                "endpoint": v_endpoint.get().strip(),
                "model": v_model.get().strip(),
                "api_key": v_key.get().strip(),
            })
            self._log(f"已保存 VLM 精修设置（启用={v_enabled.get()}，模型={v_model.get().strip()}）。")
            dlg.destroy()

        bf = ttk.Frame(frm)
        bf.grid(row=7, column=0, columnspan=2, sticky="e", pady=(6, 0))
        ttk.Button(bf, text="保存设置", style="Accent.TButton", command=_save).pack(side="left", padx=4)
        ttk.Button(bf, text="取消", command=dlg.destroy).pack(side="left", padx=4)

    def _open_re_recognize_bar(self, bar_idx: int | None = None) -> None:
        """一键进入『选中错误小节重新识别』模式：打开对照原图并自动定位/允许拖框重识目标小节。"""
        b = self.sel_bar if bar_idx is None else int(bar_idx)
        if not self.source_image_path or not os.path.exists(self.source_image_path):
            pick = filedialog.askopenfilename(
                title="请选择本曲的原始乐谱图片（用于框选重识第 %d 小节）" % (b + 1),
                filetypes=[("乐谱图片", "*.png *.jpg *.jpeg *.bmp *.webp *.tif *.tiff"), ("全部文件", "*.*")],
            )
            if not pick:
                return
            self.source_image_path = os.path.abspath(pick)
            self.source_pages = [self.source_image_path]
            self.btn_src_img.configure(state="normal")
            self.btn_src_img_pure.configure(state="normal")
        self._toggle_source_image(crop_for_bar=b)

    def _toggle_source_image(self, crop_for_bar: int | None = None) -> None:
        """打开/聚焦『对照原图 & 框选单小节重识』窗口（支持翻页、缩放、鼠标拖框裁剪与 VLM/CV/Dolce 混合精修）。"""
        pages = [p for p in self.source_pages if p and os.path.exists(p)]
        if not pages and self.source_image_path and os.path.exists(self.source_image_path):
            pages = [self.source_image_path]
        if not pages:
            messagebox.showinfo("无原图", "请先上传一张乐谱图片或 PDF，再点『对照原图』或『🔍重识本节』。")
            return

        if self._img_win is not None and self._img_win.winfo_exists():
            self._img_win.lift()
            if crop_for_bar is not None and self._img_win_ctrl:
                self._img_win_ctrl["focus_bar"](int(crop_for_bar))
            return

        win = tk.Toplevel(self.root)
        win.title(f"对照原图 & 框选重识小节 · {os.path.basename(pages[0])}")
        win.geometry("760x860")
        self._attach_owned_window(win, allow_maximize=True)
        self._img_win = win

        score0 = self.view_score or self.score
        n_bars0 = arrange.bar_count(score0) if score0 else 1
        target_bar = max(0, min(n_bars0 - 1, self.sel_bar if crop_for_bar is None else int(crop_for_bar)))

        state: dict = {
            "pages": pages,
            "page_idx": 0,
            "scale": 1,
            "raw_img": None,
            "orig_size": (1, 1),
            "crop_box": None,       # 原图像素坐标 (x0, y0, x1, y1)
            "drag_start": None,
            "rect_id": None,
            "last_result": None,    # vlm_refine.BarRefineResult
        }

        # 顶栏 1：翻页 + 缩放 + 提示
        tb1 = ttk.Frame(win, padding=(6, 4))
        tb1.pack(fill="x")
        lbl_page = ttk.Label(tb1, text="", font=FONT_UI_S)
        lbl_page.pack(side="left", padx=(2, 6))
        btn_prev_p = ttk.Button(tb1, text="◀ 上一页", style="Small.TButton")
        btn_prev_p.pack(side="left", padx=2)
        btn_next_p = ttk.Button(tb1, text="下一页 ▶", style="Small.TButton")
        btn_next_p.pack(side="left", padx=2)
        lbl_z = ttk.Label(tb1, text="鼠标左键拖拽红框框选错误小节", font=FONT_UI_S, foreground="#2f6f52")
        lbl_z.pack(side="left", padx=10)
        ttk.Button(tb1, text="⚙ VLM设置", style="Small.TButton",
                   command=lambda: self._open_vlm_settings(parent=win)).pack(side="right", padx=2)
        btn_zoom_out = ttk.Button(tb1, text="缩小", style="Small.TButton")
        btn_zoom_out.pack(side="right", padx=2)
        btn_zoom_in = ttk.Button(tb1, text="放大", style="Small.TButton")
        btn_zoom_in.pack(side="right", padx=2)

        # 顶栏 2：目标小节 + 引擎选择 + 立即识别框选小节 + 一键精修报错小节
        tb2 = ttk.Frame(win, padding=(6, 2, 6, 4))
        tb2.pack(fill="x")
        ttk.Label(tb2, text="目标小节: 第", font=FONT_UI_S).pack(side="left")
        v_bar = tk.IntVar(value=target_bar + 1)
        sp_bar = ttk.Spinbox(tb2, from_=1, to=max(1, n_bars0), width=4, textvariable=v_bar)
        sp_bar.pack(side="left", padx=2)
        ttk.Label(tb2, text="节", font=FONT_UI_S).pack(side="left", padx=(0, 8))

        ttk.Label(tb2, text="引擎:", font=FONT_UI_S).pack(side="left")
        v_eng = tk.StringVar(value=REFINE_ENGINES[0][0])
        ttk.Combobox(tb2, textvariable=v_eng, state="readonly", width=16,
                     values=[x[0] for x in REFINE_ENGINES]).pack(side="left", padx=(2, 6))

        btn_run_ref = ttk.Button(tb2, text="🔍 识别框选小节", style="Accent.TButton")
        btn_run_ref.pack(side="left", padx=(2, 4))
        btn_batch_ref = ttk.Button(tb2, text="⚡ 定位下一个超/缺拍小节", style="Small.TButton")
        btn_batch_ref.pack(side="left", padx=(2, 0))

        # 画布区
        wrap = ttk.Frame(win)
        wrap.pack(fill="both", expand=True)
        wrap.columnconfigure(0, weight=1)
        wrap.rowconfigure(0, weight=1)
        cvs = tk.Canvas(wrap, background="#2b2f36", highlightthickness=0, cursor="crosshair")
        cvs.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(wrap, orient="vertical", command=cvs.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        hsb = ttk.Scrollbar(wrap, orient="horizontal", command=cvs.xview)
        hsb.grid(row=1, column=0, sticky="ew")
        cvs.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

        # 底部识别结果确认与一键替换条
        bot = ttk.Frame(win, padding=(8, 6))
        bot.pack(fill="x")
        lbl_res_info = ttk.Label(bot, text="请在原图上拖出一个红框框住目标小节，然后点『🔍 识别框选小节』。",
                                 font=FONT_UI_S, foreground="#5b6570")
        lbl_res_info.pack(anchor="w")
        bot_row = ttk.Frame(bot)
        bot_row.pack(fill="x", pady=(4, 0))
        ttk.Label(bot_row, text="识别结果:", font=FONT_UI_S).pack(side="left")
        v_res_toks = tk.StringVar(value="")
        ent_res = ttk.Entry(bot_row, textvariable=v_res_toks, font=FONT_MONO)
        ent_res.pack(side="left", fill="x", expand=True, padx=(4, 6))
        btn_apply_res = ttk.Button(bot_row, text="✅ 替换目标小节", style="Accent.TButton", state="disabled")
        btn_apply_res.pack(side="right")

        def _ensure_png(img_path: str) -> str:
            if img_path.lower().endswith((".png", ".gif")):
                return img_path
            ff = str(render.FFMPEG) if render.FFMPEG.exists() else None
            if ff:
                if not self._src_preview_dir or not os.path.isdir(self._src_preview_dir):
                    self._src_preview_dir = tempfile.mkdtemp(prefix="h2b_srcimg_")
                key_h = f"{os.path.abspath(img_path)}|{os.path.getmtime(img_path) if os.path.exists(img_path) else 0}"
                tmp_png = os.path.join(self._src_preview_dir, f"p_{abs(hash(key_h)) & 0xFFFFFFFF:08x}.png")
                if os.path.exists(tmp_png):
                    return tmp_png
                try:
                    import subprocess
                    kw = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
                    subprocess.run([ff, "-y", "-i", img_path, tmp_png],
                                   capture_output=True, timeout=20, **kw)
                    if os.path.exists(tmp_png):
                        return tmp_png
                except Exception:
                    pass
            return img_path

        def _draw_crop_rect() -> None:
            if state["rect_id"] is not None:
                try:
                    cvs.delete(state["rect_id"])
                except tk.TclError:
                    pass
                state["rect_id"] = None
            box = state["crop_box"]
            if not box:
                return
            sub = max(1, int(state["scale"]))
            x0, y0, x1, y1 = box
            cx0, cy0 = 8 + x0 / sub, 8 + y0 / sub
            cx1, cy1 = 8 + x1 / sub, 8 + y1 / sub
            state["rect_id"] = cvs.create_rectangle(
                cx0, cy0, cx1, cy1, outline="#ff3b30", width=2.5, dash=(6, 3),
            )

        def _render_img(sub: int) -> None:
            raw_img = state["raw_img"]
            if raw_img is None:
                return
            sub = max(1, min(4, sub))
            state["scale"] = sub
            disp = raw_img if sub == 1 else raw_img.subsample(sub, sub)
            self._img_photo = disp
            cvs.delete("all")
            state["rect_id"] = None
            cvs.create_image(8, 8, anchor="nw", image=disp)
            cvs.configure(scrollregion=(0, 0, disp.width() + 16, disp.height() + 16))
            _draw_crop_rect()
            lbl_z.configure(text=f"缩放 {int(100 / sub)}%｜左键拖拽红框框选小节（滚轮翻页）")

        def _load_page(p_idx: int) -> None:
            p_idx = max(0, min(len(state["pages"]) - 1, p_idx))
            if p_idx != state["page_idx"]:
                state["crop_box"] = None
            state["page_idx"] = p_idx
            src_png = _ensure_png(state["pages"][p_idx])
            try:
                raw_img = tk.PhotoImage(file=src_png)
            except Exception as e:
                messagebox.showerror("无法打开原图", f"读取原图失败：{e}", parent=win)
                return
            state["raw_img"] = raw_img
            state["orig_size"] = (raw_img.width(), raw_img.height())
            lbl_page.configure(text=f"第 {p_idx + 1}/{len(state['pages'])} 页")
            btn_prev_p.configure(state="normal" if p_idx > 0 else "disabled")
            btn_next_p.configure(state="normal" if p_idx + 1 < len(state["pages"]) else "disabled")
            init_sub = 2 if raw_img.width() > 1100 else 1
            _render_img(init_sub)

        def _focus_bar(b_idx: int) -> None:
            sc_cur = self.view_score or self.score
            nb = arrange.bar_count(sc_cur) if sc_cur else 1
            b_idx = max(0, min(nb - 1, int(b_idx)))
            sp_bar.configure(to=max(1, nb))
            v_bar.set(b_idx + 1)
            self.sel_bar = b_idx
            self._refresh_notation()
            # 若有记录该小节在原图中的坐标，自动翻到对应页、画出预选框并滚动居中！
            if 0 <= b_idx < len(self.bar_bboxes):
                bb = self.bar_bboxes[b_idx]
                p_i = int(bb.get("page") or 0)
                if p_i != state["page_idx"] and 0 <= p_i < len(state["pages"]):
                    _load_page(p_i)
                state["crop_box"] = (int(bb["x0"]), int(bb["y0"]), int(bb["x1"]), int(bb["y1"]))
                _draw_crop_rect()
                sub = max(1, int(state["scale"]))
                img_h = max(1, state["orig_size"][1] / sub)
                frac_y = max(0.0, min(1.0, (bb["y0"] / sub - 80) / img_h))
                cvs.yview_moveto(frac_y)
                lbl_res_info.configure(
                    text=f"已自动预框选第 {b_idx + 1} 小节（可重新拖拽微调红框），点击『🔍 识别框选小节』即可精修。",
                    foreground="#2f6f52",
                )
            else:
                lbl_res_info.configure(
                    text=f"目标：第 {b_idx + 1} 小节。请在原图上按住左键拖出一个红框框住该小节，再点『🔍 识别框选小节』。",
                    foreground="#5b6570",
                )

        def _on_press(e: tk.Event) -> None:
            cx, cy = cvs.canvasx(e.x), cvs.canvasy(e.y)
            state["drag_start"] = (cx, cy)

        def _on_drag(e: tk.Event) -> None:
            if not state["drag_start"]:
                return
            x0, y0 = state["drag_start"]
            x1, y1 = cvs.canvasx(e.x), cvs.canvasy(e.y)
            if state["rect_id"] is not None:
                try:
                    cvs.coords(state["rect_id"], x0, y0, x1, y1)
                    return
                except tk.TclError:
                    state["rect_id"] = None
            state["rect_id"] = cvs.create_rectangle(
                x0, y0, x1, y1, outline="#ff3b30", width=2.5, dash=(6, 3),
            )

        def _on_release(e: tk.Event) -> None:
            if not state["drag_start"]:
                return
            sx0, sy0 = state["drag_start"]
            sx1, sy1 = cvs.canvasx(e.x), cvs.canvasy(e.y)
            state["drag_start"] = None
            if abs(sx1 - sx0) < 10 or abs(sy1 - sy0) < 10:
                return
            sub = max(1, int(state["scale"]))
            ow, oh = state["orig_size"]
            ox0 = max(0, min(ow - 2, int(round((min(sx0, sx1) - 8) * sub))))
            oy0 = max(0, min(oh - 2, int(round((min(sy0, sy1) - 8) * sub))))
            ox1 = max(ox0 + 12, min(ow, int(round((max(sx0, sx1) - 8) * sub))))
            oy1 = max(oy0 + 12, min(oh, int(round((max(sy0, sy1) - 8) * sub))))
            state["crop_box"] = (ox0, oy0, ox1, oy1)
            _draw_crop_rect()
            b_num = max(1, self._safe_int(v_bar, 1))
            lbl_res_info.configure(
                text=f"已框选区域 ({ox1 - ox0}×{oy1 - oy0}px) → 对应第 {b_num} 小节，点击『🔍 识别框选小节』开始精修。",
                foreground="#2c5f8a",
            )

        def _run_refine() -> None:
            sc_cur = self.view_score or self.score
            if sc_cur is None:
                return
            box = state["crop_box"]
            if not box:
                messagebox.showinfo("请先框选区域", "请先在原图上按住鼠标左键拖出一个红框框住要重识的小节。", parent=win)
                return
            spans = self._bar_spans(sc_cur)
            b_idx = max(0, min(len(spans) - 1, self._safe_int(v_bar, 1) - 1))
            _lo, _hi, bm = spans[b_idx]
            prev_t = self._format_bar_tokens(sc_cur, b_idx - 1, "RH")[0] if b_idx > 0 else ""
            next_t = self._format_bar_tokens(sc_cur, b_idx + 1, "RH")[0] if b_idx + 1 < len(spans) else ""
            eng = REFINE_ENGINE_MAP.get(v_eng.get(), "auto")
            img_p = state["pages"][state["page_idx"]]
            key_snap = sc_cur.key
            oct_snap = sc_cur.octave
            self._img_refine_seq += 1
            req_seq = self._img_refine_seq

            btn_run_ref.configure(state="disabled")
            btn_apply_res.configure(state="disabled")
            lbl_res_info.configure(text=f"正在使用【{v_eng.get()}】精修第 {b_idx + 1} 小节……", foreground="#c96a1b")

            def _bg() -> None:
                try:
                    res = vlm_refine.refine_bar_region(
                        img_p, box, meter=bm, key=key_snap, octave=oct_snap,
                        engine=eng, prev_tokens=prev_t, next_tokens=next_t,
                    )
                    self.q.put(("bar_refine_done", req_seq, b_idx, res))
                except Exception as ex:  # noqa: BLE001
                    self.q.put(("bar_refine_error", req_seq, b_idx, str(ex)))

            threading.Thread(target=_bg, daemon=True).start()

        def _apply_refined() -> None:
            toks = v_res_toks.get().strip()
            if not toks:
                return
            sc_cur = self.view_score or self.score
            if sc_cur is None:
                return
            spans = self._bar_spans(sc_cur)
            b_idx = max(0, min(len(spans) - 1, self._safe_int(v_bar, 1) - 1))
            res_obj = state.get("last_result")
            lyrs = list(res_obj.lyrics) if (res_obj is not None and getattr(res_obj, "lyrics", None)) else None
            if self._replace_bar_from_tokens(b_idx, toks, lyrics_lines=lyrs, push_undo=True):
                self._log(f"✅ 已用单节重识结果替换第 {b_idx + 1} 小节：{toks}")
                lbl_res_info.configure(
                    text=f"✅ 已成功替换第 {b_idx + 1} 小节！（支持 Ctrl+Z 撤销）",
                    foreground="#2f6f52",
                )
            else:
                messagebox.showerror("解析失败", f"无法解析简谱记号：{toks}", parent=win)

        def _jump_next_bad_bar() -> None:
            sc_cur = self.view_score or self.score
            if sc_cur is None:
                return
            spans = self._bar_spans(sc_cur)
            rh_fill = notation.bar_fill_beats(sc_cur, spans, len(spans), is_lh=False)
            cur_b = max(0, self._safe_int(v_bar, 1) - 1)
            bad_bars = []
            for bi, (_lo_i, _hi_i, bm_i) in enumerate(spans):
                exp_i = bm_i[0] * 4.0 / max(bm_i[1], 1)
                act_i = rh_fill[bi] if bi < len(rh_fill) else 0.0
                if abs(act_i - exp_i) > 0.05 and not (bi == len(spans) - 1 and 0 < act_i <= exp_i + 0.04):
                    bad_bars.append(bi)
            if not bad_bars:
                lbl_res_info.configure(text="🎉 全曲所有小节拍数全部正常，没有超拍/缺拍小节！", foreground="#2f6f52")
                return
            nxt_list = [x for x in bad_bars if x > cur_b]
            pick_b = nxt_list[0] if nxt_list else bad_bars[0]
            _focus_bar(pick_b)

        def _on_refine_done(req_seq: int, b_idx: int, res: vlm_refine.BarRefineResult) -> None:
            if req_seq != self._img_refine_seq or not win.winfo_exists():
                return
            btn_run_ref.configure(state="normal")
            state["last_result"] = res
            v_bar.set(b_idx + 1)
            v_res_toks.set(res.tokens)
            btn_apply_res.configure(state="normal" if res.tokens else "disabled")
            ok_flag = abs(res.beats - res.expected_beats) <= 0.05
            tag = "✓ 节拍严密" if ok_flag else f"⚠ {res.beats:g}/{res.expected_beats:g} 拍（可微调后再替换）"
            warn_s = f"｜{res.warnings[0]}" if res.warnings else ""
            lbl_res_info.configure(
                text=f"[{res.engine}] 第 {b_idx + 1} 节识别完成：{tag}{warn_s}",
                foreground="#2f6f52" if ok_flag else "#c5221f",
            )

        def _on_refine_err(req_seq: int, b_idx: int, err: str) -> None:
            if req_seq != self._img_refine_seq or not win.winfo_exists():
                return
            btn_run_ref.configure(state="normal")
            lbl_res_info.configure(text=f"第 {b_idx + 1} 节重识失败：{err[:140]}", foreground="#c5221f")

        def _on_img_close() -> None:
            self._img_refine_seq += 1
            self._img_win = None
            self._img_win_ctrl = None
            self._img_photo = None
            state["raw_img"] = None
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", _on_img_close)

        btn_prev_p.configure(command=lambda: _load_page(state["page_idx"] - 1))
        btn_next_p.configure(command=lambda: _load_page(state["page_idx"] + 1))
        btn_zoom_out.configure(command=lambda: _render_img(state["scale"] + 1))
        btn_zoom_in.configure(command=lambda: _render_img(state["scale"] - 1))
        btn_run_ref.configure(command=_run_refine)
        btn_apply_res.configure(command=_apply_refined)
        btn_batch_ref.configure(command=_jump_next_bad_bar)
        ent_res.bind("<Return>", lambda _e: _apply_refined())
        cvs.bind("<ButtonPress-1>", _on_press)
        cvs.bind("<B1-Motion>", _on_drag)
        cvs.bind("<ButtonRelease-1>", _on_release)
        cvs.bind("<MouseWheel>", lambda e: cvs.yview_scroll(-1 if e.delta > 0 else 1, "units"))

        self._img_win_ctrl = {
            "focus_bar": _focus_bar,
            "on_done": _on_refine_done,
            "on_error": _on_refine_err,
        }
        _load_page(0)
        _focus_bar(target_bar)

    # ------------------------------------------------------------ 歌词逐音编辑与一键纠偏

    def _on_verse_select(self) -> None:
        score = self.view_score or self.score
        val = (self.pure_verse_var.get() or "").strip()
        if val == "+新增段":
            vs = jianpu.verse_numbers(score) if score else []
            nxt = (max(vs) + 1) if vs else 2
            self.sel_verse = nxt
        else:
            digits = "".join(ch for ch in val if ch.isdigit())
            if digits:
                self.sel_verse = max(1, int(digits))
        self._update_note_tools()
        self._refresh_notation()

    def _active_lyric_note(self) -> jianpu.Note | None:
        score = self.view_score or self.score
        if score is None:
            return None
        if (self.sel_target == "lyric" and self.sel_lyric_note is not None
                and self.sel_lyric_note in score.notes
                and self.sel_lyric_note.voice != "LH" and self.sel_lyric_note.pitches):
            return self.sel_lyric_note
        if (self.sel_note is not None and self.sel_note in score.notes
                and self.sel_note.voice != "LH" and self.sel_note.pitches):
            return self.sel_note
        if (self.sel_lyric_note is not None and self.sel_lyric_note in score.notes
                and self.sel_lyric_note.voice != "LH" and self.sel_lyric_note.pitches):
            return self.sel_lyric_note
        spans = self._bar_spans(score)
        if 0 <= self.sel_bar < len(spans):
            lo, hi, _m = spans[self.sel_bar]
            ns = [n for n in jianpu.rh_lyric_notes(score) if lo - 1e-5 <= n.start < hi - 1e-5]
            if ns:
                return ns[0]
        return None

    def _apply_note_lyric(self, advance: bool = True,
                          note_override: jianpu.Note | None = None) -> None:
        score = self.view_score or self.score
        note = note_override if (note_override is not None and score is not None and note_override in score.notes) else self._active_lyric_note()
        if score is None or note is None:
            messagebox.showinfo("提示", "请先点击选择一个主旋律音符或歌词位置。")
            return
        raw = self.pure_lyr_var.get().strip()
        v = max(1, int(self.sel_verse or 1))
        self._push_undo()
        if raw in ("", "/", "_"):
            note.lyrics.pop(v, None)
        else:
            # 支持一次输入多字（如直接粘贴一小句），按字顺次填入后续音符
            toks = jianpu.tokenize_lyric_input(raw)
            if len(toks) > 1:
                all_ns = jianpu.rh_lyric_notes(score)
                start_i = next((i for i, n in enumerate(all_ns) if n is note), -1)
                if start_i >= 0:
                    for offset, syl in enumerate(toks):
                        if start_i + offset >= len(all_ns):
                            break
                        tn = all_ns[start_i + offset]
                        if syl:
                            tn.lyrics[v] = syl
                        else:
                            tn.lyrics.pop(v, None)
                    nxt_i = min(len(all_ns) - 1, start_i + len(toks))
                    note = all_ns[nxt_i]
                    advance = False
            else:
                syl = toks[0] if toks else raw
                if syl:
                    note.lyrics[v] = syl
                else:
                    note.lyrics.pop(v, None)
        if advance:
            all_ns = jianpu.rh_lyric_notes(score)
            cur_i = next((i for i, n in enumerate(all_ns) if n is note), -1)
            if 0 <= cur_i < len(all_ns) - 1:
                nxt = all_ns[cur_i + 1]
                self.sel_lyric_note = nxt
                if self._active_tab_kind() == "pure":
                    self.sel_note = nxt
                self.sel_bar = jianpu.bar_index_of(self._bar_spans(score), nxt.start)
            else:
                self.sel_bar = jianpu.bar_index_of(self._bar_spans(score), note.start)
        else:
            self.sel_lyric_note = note
            if self._active_tab_kind() == "pure":
                self.sel_note = note
            self.sel_bar = jianpu.bar_index_of(self._bar_spans(score), note.start)
        self._after_mutation(score)
        if self._active_tab_kind() == "pure":
            self.pure_lyr_entry.focus_set()
            self.pure_lyr_entry.selection_range(0, "end")

    def _clear_note_lyric(self, note: jianpu.Note, verse: int) -> None:
        score = self.view_score or self.score
        if score is None or note is None:
            return
        self._push_undo()
        note.lyrics.pop(int(verse), None)
        self._after_mutation(score)
        self._log(f"已删掉第 {verse} 段此处歌词。")
        self._active_canvas().canvas.focus_set()

    def _delete_current_lyric(self) -> None:
        """一键直接删掉当前选中音符/歌词位置的这个字（不动音符）。"""
        note = self._active_lyric_note()
        if note is None:
            messagebox.showinfo("提示", "请先选中要删除的歌词或音符。")
            return
        v = max(1, int(self.sel_verse or 1))
        if not (note.lyrics or {}).get(v):
            self._log("当前位置没有歌词可删。")
            return
        self._clear_note_lyric(note, v)

    def _move_single_lyric(self, delta: int, note: jianpu.Note | None = None,
                           verse: int | None = None) -> None:
        """单独修改当前这一个字的位置（左移/右移一个音符，选中框跟随这个字移动）。"""
        score = self.view_score or self.score
        target = note or self._active_lyric_note()
        if score is None or target is None:
            messagebox.showinfo("提示", "请先选中要改位置的歌词或音符。")
            return
        v = max(1, int(self.sel_verse if verse is None else verse))
        self._push_undo()
        dst = jianpu.move_single_lyric(score, target, v, delta)
        if dst is None:
            self._undo_stack.pop()
            self._log("已到达首/尾音符或此处无字可移。")
            return
        self.sel_lyric_note = dst
        if self._active_tab_kind() == "pure":
            self.sel_note = dst
        self.sel_target = "lyric"
        self.sel_verse = v
        self.sel_bar = jianpu.bar_index_of(self._bar_spans(score), dst.start)
        self._after_mutation(score)
        cvs = self._active_canvas()
        cvs.scroll_to_item("lyric", (dst, v))
        cvs.canvas.focus_set()
        self._log(f"已将单字{'右移一音 →' if delta > 0 else '← 左移一音'}（支持 Ctrl+Z 撤销）。")

    def _close_inline_lyric_editor(self) -> None:
        w = getattr(self, "_inline_lyr_widget", None)
        if w is not None:
            try:
                w.destroy()
            except tk.TclError:
                pass
            self._inline_lyr_widget = None

    def _open_inline_lyric_editor(self, note: jianpu.Note, verse: int) -> None:
        """在谱面该歌词位置原地弹出微型改字框：直接换字、清空即删字、回车保存并跳下一个字！"""
        self._close_inline_lyric_editor()
        score = self.view_score or self.score
        if score is None or note is None:
            return
        cvs_obj = self._active_canvas()
        bb = cvs_obj.get_lyric_box(note, int(verse))
        if not bb:
            self._edit_single_lyric_dialog(note, int(verse))
            return
        cvs = cvs_obj.canvas
        cx = (bb[0] + bb[2]) * 0.5
        cy = (bb[1] + bb[3]) * 0.5
        var = tk.StringVar(value=(note.lyrics or {}).get(int(verse), ""))
        ent = tk.Entry(
            cvs, textvariable=var, font=("Microsoft YaHei UI", 10, "bold"),
            width=6, justify="center", relief="solid", bd=1,
            bg="#fffef0", fg="#0d47a1", insertbackground="#0d47a1",
        )
        win_id = cvs.create_window(cx, cy, window=ent, anchor="center")
        self._inline_lyr_widget = ent
        committed = {"done": False}

        def _commit(advance: bool = False) -> None:
            if committed["done"]:
                return
            committed["done"] = True
            val = var.get().strip()
            try:
                cvs.delete(win_id)
            except tk.TclError:
                pass
            self._close_inline_lyric_editor()
            self.sel_lyric_note = note
            self.sel_note = note
            self.sel_target = "lyric"
            self.sel_verse = int(verse)
            self.pure_lyr_var.set(val)
            self._apply_note_lyric(advance=advance)
            cvs.focus_set()

        def _cancel(_e=None) -> str:
            committed["done"] = True
            try:
                cvs.delete(win_id)
            except tk.TclError:
                pass
            self._close_inline_lyric_editor()
            cvs.focus_set()
            return "break"

        ent.bind("<Return>", lambda _e: (_commit(advance=True), "break")[1])
        ent.bind("<Tab>", lambda _e: (_commit(advance=True), "break")[1])
        ent.bind("<Escape>", _cancel)
        ent.bind("<FocusOut>", lambda _e: _commit(advance=False))
        ent.focus_set()
        ent.selection_range(0, "end")

    def _edit_single_lyric_dialog(self, note: jianpu.Note, verse: int) -> None:
        score = self.view_score or self.score
        if score is None or note is None:
            return
        cur = (note.lyrics or {}).get(int(verse), "")
        tok_disp = jianpu.midi_to_token(max(note.pitches), score.key, score.octave) if note.pitches else "0"
        val = simpledialog.askstring(
            f"修改歌词（第 {verse} 段）",
            f"音符 [{tok_disp}] 的歌词（留空或填 / 清空；也可一次输入多字顺次填入）：",
            initialvalue=cur,
            parent=self.root,
        )
        if val is None:
            return
        self.sel_lyric_note = note
        self.sel_target = "lyric"
        self.sel_verse = int(verse)
        self.pure_lyr_var.set(val)
        self._apply_note_lyric(advance=False, note_override=note)

    def _edit_bar_lyrics_dialog(self, bar: int | None = None, verse: int | None = None) -> None:
        score = self.view_score or self.score
        if score is None:
            return
        b = self.sel_bar if bar is None else int(bar)
        v = max(1, int(self.sel_verse if verse is None else verse))
        cur = jianpu.format_bar_lyrics(score, b, v)
        if not cur:
            messagebox.showinfo("提示", f"第 {b + 1} 小节没有可配歌词的主旋律音符。")
            return
        val = simpledialog.askstring(
            f"编辑第 {b + 1} 小节整节歌词（第 {v} 段）",
            f"每音对应一字（用 / 表示拖腔/无字，空格可省略，例如：人 都 说 咱 岛 儿 / 小，）：",
            initialvalue=cur,
            parent=self.root,
        )
        if val is None:
            return
        self._push_undo()
        jianpu.apply_bar_lyrics(score, b, v, val)
        self._after_mutation(score)
        self._log(f"已更新第 {b + 1} 小节第 {v} 段歌词。")

    def _shift_lyric(self, delta: int, scope: str = "bar",
                     note: jianpu.Note | None = None, verse: int | None = None) -> None:
        score = self.view_score or self.score
        target = note or self._active_lyric_note()
        if score is None or target is None:
            messagebox.showinfo("提示", "请先点击要纠偏起始位置的音符或歌词。")
            return
        v = self.sel_verse if verse is None else int(verse)
        self._push_undo()
        moved = jianpu.shift_lyrics(score, target, verse=v, delta=delta, scope=scope)
        if not moved:
            self._undo_stack.pop()
            self._log("当前范围没有可移动的歌词。")
            return
        self._after_mutation(score)
        dir_txt = "右移一音 →" if delta > 0 else "← 左移一音"
        sc_txt = "本小节" if scope == "bar" else "至曲尾"
        self._log(f"已将第 {v} 段歌词（{sc_txt}）{dir_txt}；如需撤销按 Ctrl+Z。")

    # ------------------------------------------------------------ 完整伴奏谱提前预览与多格式下载

    def _ensure_full_accompaniment_lh(self, score: jianpu.Score) -> tuple[list, list[jianpu.Note]]:
        """确保拿到最新的和弦与完整即兴伴奏左手谱面音符（自动融合用户手改左手与即兴加花织体）。"""
        bars = arrange.bar_count(score)
        harmony = self.harmony
        if not harmony or len(harmony) != bars:
            try:
                harmony = arrange.assign_chords(score)
                self.harmony = harmony
            except Exception:
                harmony = []
        lh_auto = list(self.arranged_lh_notes or [])
        if not lh_auto and harmony:
            try:
                style, texture, bass_mode, drum_mode, improv, _intro = self._opts()
                parts = dict(self._parts())
                parts["piano"] = True
                eff_score = self._effective_score(score)
                song = arrange.build_song(
                    eff_score, harmony, style=style,
                    seed=self._safe_int(self.seed_var, 0, 0, 9999),
                    parts=parts, texture=texture,
                    bass_mode=bass_mode, drum_mode=drum_mode,
                    improv=improv, intro="none",
                )
                lh_auto = arrange.extract_piano_score_notes(song, score)
                self.arranged_lh_notes = lh_auto
            except Exception:
                lh_auto = []
        merged_lh = dolce_bridge.merge_lh_notes(score, lh_auto)
        return harmony, merged_lh

    def _schedule_full_preview_refresh(self) -> None:
        """若完整伴奏谱预览窗口正打开，在编辑音符/歌词/伴奏后自动防抖刷新（或提示刷新）。"""
        if self._full_preview_win is None or not self._full_preview_win.winfo_exists():
            return
        st = self._full_preview_state
        if not st:
            return
        if st["auto_refresh"].get():
            if self._full_preview_job:
                try:
                    self.root.after_cancel(self._full_preview_job)
                except tk.TclError:
                    pass
            self._full_preview_job = self.root.after(550, lambda: st["render_fn"]())
        else:
            try:
                st["status_lbl"].configure(text="⚠ 谱面/歌词已修改，点击『🔄 刷新预览』查看最新效果", foreground="#b05a1a")
            except tk.TclError:
                pass

    def open_full_score_preview(self) -> None:
        """非模态『完整伴奏谱预览与下载』窗口：可提前预览带歌词与即兴伴奏的出版级全谱，
        并可随时切回修改器微调错位歌词或音符、一键刷新，满意后再下载 PDF / PNG / SVG / MusicXML。
        """
        score = self.view_score or self.score
        if score is None or not score.notes:
            messagebox.showinfo("提示", "请先上传/载入或编写曲谱。")
            return
        if not dolce_bridge.available():
            messagebox.showerror("缺少组件", "未找到内置 Dolce 排版引擎（vendor/dolce/dolce.exe）。")
            return

        if self._full_preview_win is not None and self._full_preview_win.winfo_exists():
            self._full_preview_win.lift()
            self._full_preview_win.focus_force()
            if self._full_preview_state and "render_fn" in self._full_preview_state:
                self._full_preview_state["render_fn"]()
            return

        win = tk.Toplevel(self.root)
        win.title(f"完整伴奏谱预览与下载 — {score.title or '未命名'}")
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        win.geometry(f"{min(1060, sw - 80)}x{min(860, sh - 90)}")
        win.minsize(780, 560)
        self._attach_owned_window(win, allow_maximize=True)
        self._full_preview_win = win

        paper_map = [
            ("A4 分页", "A4"),
            ("高清长图", "long"),
            ("B5 紧凑", "B5"),
        ]
        zoom_steps = [82, 100, 118, 140, 165]

        view_var = tk.StringVar(value="staff" if self.view_mode == "staff" else "jianpu")
        paper_var = tk.StringVar(value=paper_map[0][0])
        inc_accomp_var = tk.BooleanVar(value=True)
        inc_chords_var = tk.BooleanVar(value=True)
        inc_lyrics_var = tk.BooleanVar(value=True)
        auto_ref_var = tk.BooleanVar(value=True)

        state: dict = {
            "zoom_idx": 1,
            "photos": [],
            "rendering": False,
            "pending_rerender": False,
            "auto_refresh": auto_ref_var,
        }

        # ---- 顶部控制条（醒目的简谱 / 五线谱 / 混排切换） ----
        ctrl1 = ttk.Frame(win, padding=(10, 8, 10, 4))
        ctrl1.pack(fill="x")
        ttk.Label(ctrl1, text="谱面制式：", font=FONT_UI_B, foreground="#2c5f8a").pack(side="left")
        ttk.Radiobutton(ctrl1, text="简谱伴奏谱", value="jianpu", variable=view_var).pack(side="left", padx=(4, 6))
        ttk.Radiobutton(ctrl1, text="五线谱伴奏谱", value="staff", variable=view_var).pack(side="left", padx=(0, 6))
        ttk.Radiobutton(ctrl1, text="简谱+五线谱混排", value="mixed", variable=view_var).pack(side="left", padx=(0, 10))
        ttk.Separator(ctrl1, orient="vertical").pack(side="left", fill="y", padx=4, pady=2)
        ttk.Label(ctrl1, text="纸张：").pack(side="left", padx=(4, 0))
        cb_paper = ttk.Combobox(ctrl1, textvariable=paper_var, state="readonly", width=10,
                                values=[x[0] for x in paper_map])
        cb_paper.pack(side="left", padx=(2, 8))
        ttk.Checkbutton(ctrl1, text="含即兴伴奏", variable=inc_accomp_var).pack(side="left", padx=4)
        ttk.Checkbutton(ctrl1, text="含和弦", variable=inc_chords_var).pack(side="left", padx=4)
        ttk.Checkbutton(ctrl1, text="含歌词", variable=inc_lyrics_var).pack(side="left", padx=4)

        ctrl2 = ttk.Frame(win, padding=(10, 0, 10, 6))
        ctrl2.pack(fill="x")
        lbl_zoom = ttk.Label(ctrl2, text="清晰度 100%", font=FONT_UI_S, foreground="#5b6570")
        ttk.Button(ctrl2, text="🔄 刷新预览", style="Small.TButton",
                   command=lambda: _render_async()).pack(side="left")
        ttk.Checkbutton(ctrl2, text="修改器改动后自动刷新", variable=auto_ref_var).pack(
            side="left", padx=(8, 12))
        ttk.Button(ctrl2, text="✏️ 去修改错位歌词 / 音符", style="Small.TButton",
                   command=lambda: (self.root.lift(), self.left_nb.select(self.tab_pure))).pack(side="left")
        ttk.Button(ctrl2, text="＋ 放大", style="Small.TButton",
                   command=lambda: _step_zoom(1)).pack(side="right", padx=(3, 0))
        ttk.Button(ctrl2, text="－ 缩小", style="Small.TButton",
                   command=lambda: _step_zoom(-1)).pack(side="right", padx=(6, 0))
        lbl_zoom.pack(side="right", padx=(6, 0))

        # ---- 中间可滚动多页画布 ----
        wrap = ttk.Frame(win)
        wrap.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        wrap.columnconfigure(0, weight=1)
        wrap.rowconfigure(0, weight=1)
        cvs = tk.Canvas(wrap, background="#dde2e8", highlightthickness=0)
        cvs.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(wrap, orient="vertical", command=cvs.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        hsb = ttk.Scrollbar(wrap, orient="horizontal", command=cvs.xview)
        hsb.grid(row=1, column=0, sticky="ew")
        cvs.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        cvs.bind("<MouseWheel>", lambda e: cvs.yview_scroll(-1 if e.delta > 0 else 1, "units"))

        # ---- 底部下载条 ----
        bot = ttk.Frame(win, padding=(10, 6, 10, 10))
        bot.pack(fill="x")
        status_lbl = ttk.Label(bot, text="正在生成完整伴奏谱预览…", foreground="#2f6f52", font=FONT_UI_S)
        status_lbl.pack(side="left")
        state["status_lbl"] = status_lbl

        def _opts_now() -> tuple[str, str, bool, bool, bool]:
            p_dict = dict(paper_map)
            return (
                view_var.get() or "jianpu",
                p_dict.get(paper_var.get(), "A4"),
                bool(inc_accomp_var.get()),
                bool(inc_chords_var.get()),
                bool(inc_lyrics_var.get()),
            )

        def _download(fmt: str) -> None:
            sc_now = self.view_score or self.score
            if sc_now is None:
                return
            view_k, paper_k, inc_a, inc_c, inc_l = _opts_now()
            harmony_now, lh_now = self._ensure_full_accompaniment_lh(sc_now)
            ext_map = {
                "pdf": (".pdf", [("出版级矢量 PDF（完整伴奏谱）", "*.pdf")]),
                "png": (".png", [("高清乐谱图片 PNG", "*.png")]),
                "svg": (".svg", [("矢量图 SVG", "*.svg")]),
                "musicxml": (".musicxml", [("MusicXML 乐谱文件", "*.musicxml")]),
            }
            def_ext, ftypes = ext_map[fmt]
            suffix = "_即兴伴奏谱" if inc_a else "_旋律歌词谱"
            path = filedialog.asksaveasfilename(
                title=f"下载完整伴奏谱 ({fmt.upper()})",
                initialdir=self.out_var.get() or OUT_DIR,
                initialfile=pipeline._safe_name((sc_now.title or "乐谱") + suffix),
                defaultextension=def_ext,
                filetypes=ftypes,
                parent=win,
            )
            if not path:
                return
            try:
                out = dolce_bridge.export_publication(
                    sc_now, harmony_now, path,
                    fmt=fmt, view=view_k, paper=paper_k, dpi=260,
                    lh_notes=lh_now if inc_a else None,
                    include_lyrics=inc_l, include_chords=inc_c,
                    include_accompaniment=inc_a,
                )
            except Exception as e:                   # noqa: BLE001
                messagebox.showerror("下载失败", str(e), parent=win)
                return
            files = dolce_bridge._collect_output_files(path)
            msg = f"已下载：{out}" if len(files) <= 1 else f"已下载共 {len(files)} 页，首页：{files[0]}"
            status_lbl.configure(text=f"✔ {msg}", foreground="#2f6f52")
            self._log(f"已下载完整伴奏谱：{msg}")
            messagebox.showinfo("下载成功", msg, parent=win)

        ttk.Button(bot, text="⬇ 下载 MusicXML", style="Small.TButton",
                   command=lambda: _download("musicxml")).pack(side="right", padx=(4, 0))
        ttk.Button(bot, text="⬇ 下载 SVG", style="Small.TButton",
                   command=lambda: _download("svg")).pack(side="right", padx=(4, 0))
        ttk.Button(bot, text="⬇ 下载高清 PNG", style="Small.TButton",
                   command=lambda: _download("png")).pack(side="right", padx=(4, 0))
        ttk.Button(bot, text="⬇ 下载 PDF 打印谱", style="Accent.TButton",
                   command=lambda: _download("pdf")).pack(side="right", padx=(4, 0))

        def _finish_ui(req_seq: int, pages: list[str], err: str,
                       inc_a: bool, n_bars: int, n_lyrs: int, run_dir: str) -> None:
            if req_seq != self._full_preview_seq:
                if os.path.isdir(run_dir):
                    shutil.rmtree(run_dir, ignore_errors=True)
                return
            state["rendering"] = False
            if not win.winfo_exists():
                return
            if err:
                status_lbl.configure(text=f"预览失败：{err[:120]}", foreground="#b03a2e")
            else:
                cvs.delete("all")
                state["photos"].clear()
                y_cur = 18
                max_w = 0
                for idx_p, p_path in enumerate(pages, 1):
                    try:
                        ph = tk.PhotoImage(file=p_path)
                    except tk.TclError:
                        continue
                    state["photos"].append(ph)
                    pw, ph_h = ph.width(), ph.height()
                    max_w = max(max_w, pw + 44)
                    x0 = 22
                    # 纸张阴影与白底
                    cvs.create_rectangle(x0 + 4, y_cur + 4, x0 + pw + 4, y_cur + ph_h + 4,
                                         fill="#bec6d0", outline="")
                    cvs.create_rectangle(x0, y_cur, x0 + pw, y_cur + ph_h,
                                         fill="#ffffff", outline="#c6cdd6")
                    cvs.create_image(x0, y_cur, anchor="nw", image=ph)
                    if len(pages) > 1:
                        cvs.create_text(x0 + pw - 8, y_cur + ph_h + 12, anchor="e",
                                        text=f"第 {idx_p} / {len(pages)} 页",
                                        font=FONT_UI_S, fill="#5b6570")
                        y_cur += ph_h + 32
                    else:
                        y_cur += ph_h + 22
                cvs.configure(scrollregion=(0, 0, max(600, max_w), max(400, y_cur)))
                status_lbl.configure(
                    text=f"已就绪：共 {len(pages)} 页｜{n_bars} 小节｜{n_lyrs} 处歌词"
                         f"{'｜含完整即兴伴奏' if inc_a else '｜仅旋律'}（修改器改完可随时刷新）",
                    foreground="#2f6f52",
                )
            prev_dir = state.get("last_run_dir")
            if prev_dir and prev_dir != run_dir and os.path.isdir(prev_dir):
                shutil.rmtree(prev_dir, ignore_errors=True)
            state["last_run_dir"] = run_dir
            if state["pending_rerender"]:
                _render_async()

        def _render_async() -> None:
            if not win.winfo_exists():
                return
            if state["rendering"]:
                state["pending_rerender"] = True
                return
            sc_now = self.view_score or self.score
            if sc_now is None:
                return
            state["rendering"] = True
            state["pending_rerender"] = False
            view_k, paper_k, inc_a, inc_c, inc_l = _opts_now()
            dpi = zoom_steps[state["zoom_idx"]]
            lbl_zoom.configure(text=f"清晰度 {dpi}%")
            status_lbl.configure(text="正在排版渲染完整伴奏谱预览…", foreground="#2c5f8a")
            win.title(f"完整伴奏谱预览与下载 — {sc_now.title or '未命名'}")

            harmony_now, lh_now = self._ensure_full_accompaniment_lh(sc_now)
            sc_snap = copy.deepcopy(sc_now)
            harm_snap = copy.deepcopy(harmony_now)
            lh_snap = copy.deepcopy(lh_now) if inc_a else None
            n_bars = len(jianpu.bar_spans_of(sc_snap))
            n_lyrs = sum(len(n.lyrics) for n in sc_snap.notes if n.voice != "LH" and n.lyrics)

            if not self._full_preview_dir or not os.path.isdir(self._full_preview_dir):
                self._full_preview_dir = tempfile.mkdtemp(prefix="h2b_prev_")
            self._full_preview_seq += 1
            req_seq = self._full_preview_seq
            run_dir = os.path.join(self._full_preview_dir, f"r_{req_seq}_{dpi}")

            def _worker() -> None:
                try:
                    pages = dolce_bridge.render_preview_pages(
                        sc_snap, harm_snap, run_dir,
                        view=view_k, paper=paper_k, dpi=dpi,
                        lh_notes=lh_snap,
                        include_lyrics=inc_l, include_chords=inc_c,
                        include_accompaniment=inc_a,
                    )
                    err = ""
                except Exception as e:               # noqa: BLE001
                    pages = []
                    err = str(e)
                self.q.put(("full_preview_done", req_seq, pages, err, inc_a, n_bars, n_lyrs, run_dir))

            threading.Thread(target=_worker, daemon=True).start()

        def _step_zoom(delta: int) -> None:
            nxt = max(0, min(len(zoom_steps) - 1, state["zoom_idx"] + delta))
            if nxt != state["zoom_idx"]:
                state["zoom_idx"] = nxt
                _render_async()

        cb_paper.bind("<<ComboboxSelected>>", lambda _e: _render_async())
        for bv in (view_var, inc_accomp_var, inc_chords_var, inc_lyrics_var):
            bv.trace_add("write", lambda *_a: _render_async())

        def _on_prev_close() -> None:
            if self._full_preview_job:
                try:
                    self.root.after_cancel(self._full_preview_job)
                except tk.TclError:
                    pass
                self._full_preview_job = None
            self._full_preview_seq += 1
            state["photos"].clear()
            self._full_preview_win = None
            self._full_preview_state = None
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", _on_prev_close)
        state["render_fn"] = _render_async
        state["on_done"] = _finish_ui
        self._full_preview_state = state
        _render_async()

    def export_pro_score(self) -> None:
        """用 GitHub 开源 Dolce (Bravura SMuFL 音乐字体) 导出出版级 PDF / PNG / SVG / MusicXML（含对齐歌词与即兴伴奏）。"""
        score = self.view_score or self.score
        if score is None:
            messagebox.showinfo("提示", "请先载入或编写曲谱。")
            return
        if not dolce_bridge.available():
            messagebox.showerror("缺少组件", "未找到内置 Dolce 排版引擎（vendor/dolce/dolce.exe）。")
            return
        path = filedialog.asksaveasfilename(
            title="导出完整专业排版乐谱（含歌词与即兴伴奏）",
            initialdir=self.out_var.get() or OUT_DIR,
            initialfile=pipeline._safe_name((score.title or "乐谱") + "_即兴伴奏谱"),
            defaultextension=".pdf",
            filetypes=[
                ("出版级矢量 PDF", "*.pdf"),
                ("高清乐谱 PNG", "*.png"),
                ("矢量 SVG", "*.svg"),
                ("MusicXML (.musicxml)", "*.musicxml"),
            ])
        if not path:
            return
        ext = os.path.splitext(path)[1].lower().lstrip(".") or "pdf"
        fmt = "musicxml" if ext in ("xml", "musicxml") else ext
        view = "staff" if self.view_mode == "staff" else "jianpu"
        harmony_now, lh_list = self._ensure_full_accompaniment_lh(score)
        try:
            out = dolce_bridge.export_publication(
                score, harmony_now, path, fmt=fmt, view=view,
                lh_notes=lh_list if self.show_full_lh_var.get() else None,
                include_lyrics=True, include_chords=True,
                include_accompaniment=bool(self.show_full_lh_var.get()),
            )
        except Exception as e:                       # noqa: BLE001
            messagebox.showerror("导出失败", str(e))
            return
        self._log(f"已用 Dolce 导出专业乐谱：{out}")
        messagebox.showinfo("导出成功", f"已导出：{out}")

    def _reset_custom_lh(self, bar: int | None = None) -> None:
        """还原单小节或全部小节的左手为自动伴奏织体。"""
        score = self.view_score or self.score
        if score is None:
            return
        custom = arrange.custom_lh_bars_of(score)
        if bar is None:
            if not custom and not any(n.voice == "LH" for n in score.notes):
                return
            self._push_undo()
            score.notes = [n for n in score.notes if n.voice != "LH"]
            score.lh_custom_bars.clear()
            if self.sel_note is not None and self.sel_note.voice == "LH":
                self.sel_note = None
            self.sel_lh_auto = None
            self.sel_voice = "RH"
            self._after_mutation(score)
            self._log("已还原全部小节的左手为自动伴奏。")
            return

        if bar not in custom:
            return
        self._push_undo()
        self._clear_custom_lh_bar(score, bar)
        self.sel_lh_auto = None
        self._after_mutation(score)
        self._log(f"已还原第 {bar + 1} 小节左手为自动伴奏。")

    def transpose_dialog(self) -> None:
        """自定义整体移调/移八度弹窗（支持选择范围 整曲/仅右手/仅左手 与正负半音数）。"""
        score = self.view_score or self.score
        if score is None or not score.notes:
            messagebox.showinfo("提示", "请先载入或录入曲谱。")
            return
        in_accomp = (self._active_tab_kind() == "accomp")
        dlg = tk.Toplevel(self.root)
        dlg.title("整体移动 / 移调")
        dlg.resizable(False, False)
        self._attach_owned_window(dlg)
        dlg.grab_set()
        res_box: dict[str, object] = {}

        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)
        v_scope = tk.StringVar(value="左手" if in_accomp else "整曲")
        v_semi = tk.StringVar(value="-12")

        ttk.Label(frm, text="作用范围：").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Combobox(
            frm, textvariable=v_scope, state="readonly", width=16,
            values=[x[0] for x in SHIFT_SCOPE_ITEMS],
        ).grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=4)
        ttk.Label(frm, text="移动半音数：").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Spinbox(frm, from_=-24, to=24, textvariable=v_semi, width=16).grid(
            row=1, column=1, sticky="ew", padx=(8, 0), pady=4)
        ttk.Label(
            frm, text="说明：-12=降八度，+12=升八度，-2=降大二度，+2=升大二度",
            font=FONT_UI_S, foreground="#5b6570",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 8))

        def _ok() -> None:
            try:
                semi = max(-24, min(24, int(v_semi.get().strip())))
            except ValueError:
                messagebox.showerror("输入有误", "请输入 -24 到 +24 之间的整数半音数。", parent=dlg)
                return
            res_box["ok"] = True
            res_box["semi"] = semi
            res_box["scope"] = SHIFT_SCOPE_MAP.get(v_scope.get(), "all")
            dlg.destroy()

        bf = ttk.Frame(frm)
        bf.grid(row=3, column=0, columnspan=2)
        ttk.Button(bf, text="应用移调", style="Accent.TButton", command=_ok).pack(side="left", padx=4)
        ttk.Button(bf, text="取消", command=dlg.destroy).pack(side="left", padx=4)
        dlg.bind("<Return>", lambda _e: _ok())
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        self.root.wait_window(dlg)
        if not res_box.get("ok") or int(res_box["semi"]) == 0:  # type: ignore[arg-type]
            return
        self.transpose_all(int(res_box["semi"]), str(res_box["scope"]))  # type: ignore[arg-type]

    def transpose_all(self, semitones: int, scope: str = "all") -> None:
        """整体移八度或整体移调（支持 整曲 / 仅右手 / 仅左手，同步移倚音，支持撤销）。"""
        score = self.view_score or self.score
        if score is None or not score.notes:
            return
        delta = int(semitones)
        if delta == 0:
            return
        sc = scope or "all"
        if sc in ("all", "rh") and not self._guard_rh_edit("移调原谱"):
            return
        is_octave = (delta % 12 == 0)

        rh_notes = [n for n in score.notes if n.voice != "LH"]
        lh_notes = [n for n in score.notes if n.voice == "LH"]

        # 音域安全检查（含倚音），避免音程被边界压扁
        check_notes: list[jianpu.Note] = []
        if sc in ("all", "rh"):
            check_notes.extend(rh_notes)
        if sc in ("all", "lh"):
            check_notes.extend(lh_notes)
        all_p = [p for n in check_notes for p in (list(n.pitches) + list(getattr(n, "grace", None) or []))]
        if all_p:
            if min(all_p) + delta < 21 or max(all_p) + delta > 108:
                direction = "下降" if delta < 0 else "升高"
                self._log(f"已达钢琴音域边界（A0..C8），无法继续整体{direction}。")
                messagebox.showinfo("已达音域边界",
                                    f"音高已接近钢琴极限，无法继续{direction} {abs(delta)} 半音。")
                return

        if sc in ("all", "lh") and is_octave:
            new_lh_shift = int(getattr(score, "lh_shift", 0) or 0) + delta
            if new_lh_shift < -24 or new_lh_shift > 24:
                self._log("左手伴奏已达八度偏移边界（±2 个八度）。")
                if sc == "lh" and not lh_notes:
                    messagebox.showinfo("已达音域边界", "左手伴奏已达 ±2 个八度极限。")
                    return
                new_lh_shift = max(-24, min(24, new_lh_shift))
        else:
            new_lh_shift = int(getattr(score, "lh_shift", 0) or 0)

        self._push_undo()
        if sc in ("all", "rh"):
            for n in rh_notes:
                if n.pitches:
                    n.pitches = [p + delta for p in n.pitches]
                if getattr(n, "grace", None):
                    n.grace = [gp + delta for gp in n.grace]
        if sc in ("all", "lh"):
            for n in lh_notes:
                if n.pitches:
                    n.pitches = [p + delta for p in n.pitches]
                if getattr(n, "grace", None):
                    n.grace = [gp + delta for gp in n.grace]
            if is_octave:
                score.lh_shift = new_lh_shift

        # 非八度移调时，同步移调号与和弦（保证简谱数字清晰、五线谱调号正确、和声完全吻合）
        if not is_octave:
            if sc == "all":
                score.key = jianpu.transpose_key(score.key, delta)
                if self.harmony:
                    self.harmony = [
                        [arrange.transpose_chord(c, delta) for c in bar]
                        for bar in self.harmony
                    ]
                    if score.chords_raw:
                        score.chords_raw = [[c.name for c in bar] for bar in self.harmony]
            elif sc == "lh" and self.harmony:
                self.harmony = [
                    [arrange.transpose_chord(c, delta) for c in bar]
                    for bar in self.harmony
                ]
                if score.chords_raw:
                    score.chords_raw = [[c.name for c in bar] for bar in self.harmony]

        self.sel_lh_auto = None
        self._after_mutation(score)
        scope_zh = {"all": "整曲", "rh": "仅右手旋律", "lh": "仅左手伴奏"}.get(sc, sc)
        if is_octave:
            octs = abs(delta) // 12
            dir_zh = "下降" if delta < 0 else "升高"
            self._log(f"已整体移动（{scope_zh}）：{dir_zh} {octs} 个八度（{delta:+d} 半音）。")
        else:
            dir_zh = "降低" if delta < 0 else "升高"
            self._log(f"已整体移调（{scope_zh}）：{dir_zh} {abs(delta)} 半音（当前 1={score.key}）。")

    def _insert_note_at(self, bar: int, beat_in_bar: float, voice: str | None = None) -> None:
        """在任意小节指定拍位插入一个新音符（严格锁在本小节内，绝不推动后续小节，超拍爆红）。"""
        score = self.view_score or self.score
        if score is None:
            return
        self._push_undo()
        spans = list(jianpu.bar_spans_of(score))
        b = max(0, min(len(spans) - 1, int(bar)))
        lo, hi, _bm = spans[b]
        target = round(min(hi - 1e-4, max(lo, lo + beat_in_bar)), 6)
        v = voice or (self.sel_note.voice if self.sel_note else self.sel_voice) or "RH"
        do_pc = jianpu.key_info(score.key)[0]
        if v == "LH":
            if b not in arrange.custom_lh_bars_of(score):
                self._materialize_lh_bar(b, 0, push_undo=False)
            chs = self.harmony[b] if (self.harmony and 0 <= b < len(self.harmony)) else []
            pitches = (notation.chord_voicing(chs[0], score.lh_shift) if chs
                       else [max(24, 12 * score.octave + do_pc)])
            score.lh_custom_bars.add(b)
        else:
            pitches = [12 * (score.octave + 1) + do_pc]
        ins_dur = float(self.input_dur or 1.0)
        new_n = jianpu.Note(target, ins_dur, pitches, v)
        score.notes.append(new_n)
        actual_len, exp_bl = self._repack_bar(score, b, v)
        self.sel_note = new_n
        self.sel_target = "note"
        self.sel_lh_auto = None
        self.sel_voice = v
        self.sel_bar = b
        self._after_mutation(score)
        if actual_len > exp_bl + 0.04:
            self._log(f"⚠ 第 {b + 1} 小节超拍 ({actual_len:g}/{exp_bl:g} 拍)，已爆红提示（未推入下一小节）。")
        self.preview.play_note(new_n.pitches)

    def _insert_empty_bar(self, bar: int) -> None:
        if not self._guard_rh_edit("插入空小节"):
            return
        score = self.view_score or self.score
        if score is None:
            return
        spans = list(jianpu.bar_spans_of(score))
        b = max(0, min(len(spans), int(bar)))
        ins_meter = spans[b][2] if b < len(spans) else score.meter
        ins_bl = round(ins_meter[0] * 4.0 / max(ins_meter[1], 1), 6)
        cut = spans[b][0] if b < len(spans) else (spans[-1][1] if spans else 0.0)
        self._push_undo()
        for m in score.notes:
            if m.start >= cut - 1e-5:
                m.start = round(m.start + ins_bl, 6)
        score.bar_spans = (
            spans[:b]
            + [(round(cut, 6), round(cut + ins_bl, 6), ins_meter)]
            + [(round(s_lo + ins_bl, 6), round(s_hi + ins_bl, 6), s_bm)
               for s_lo, s_hi, s_bm in spans[b:]]
        )
        score.lh_custom_bars = {
            (idx + 1 if idx >= b else idx) for idx in score.lh_custom_bars
        }
        if score.endings:
            score.endings = {
                (k + 1 if k >= b else k): v for k, v in score.endings.items()
            }
        if score.bar_styles:
            score.bar_styles = {
                (k + 1 if (k > b or (k == b and st in ("|:", ":||:"))) else k): st
                for k, st in score.bar_styles.items()
            }
        if score.sections:
            score.sections = [
                (round(sb + ins_bl, 6) if sb >= cut - 1e-5 else sb, sn)
                for sb, sn in score.sections
            ]
        score.notes.append(jianpu.Note(round(cut, 6), ins_bl, [], "RH"))
        score.notes.sort(key=lambda m: (m.voice, m.start, m.dur))
        if self.harmony and len(self.harmony) == len(spans):
            ref_ch = self.harmony[min(b, len(self.harmony) - 1)]
            self.harmony.insert(b, list(ref_ch))
        else:
            self.harmony = None
        self.sel_bar = b
        self.sel_lh_auto = None
        self._after_mutation(score)
        self._log(f"已在第 {b + 1} 小节前插入空小节。")

    def _delete_bar(self, bar: int) -> None:
        if not self._guard_rh_edit("删除小节"):
            return
        score = self.view_score or self.score
        if score is None:
            return
        spans = list(jianpu.bar_spans_of(score))
        if len(spans) <= 1:
            messagebox.showinfo("提示", "至少需要保留 1 个小节。")
            return
        b = max(0, min(len(spans) - 1, int(bar)))
        lo, hi, _bm = spans[b]
        del_bl = round(hi - lo, 6)
        has_rh = any(m.voice != "LH" for m in score.notes)
        has_rem_rh = any(
            m.voice != "LH" and not (lo - 1e-5 <= m.start < hi - 1e-5)
            for m in score.notes
        )
        if has_rh and not has_rem_rh:
            messagebox.showinfo("提示", "删除后原谱将没有任何音符，无法删除。")
            return
        self._push_undo()
        kept = []
        for m in score.notes:
            if lo - 1e-5 <= m.start < hi - 1e-5:
                continue
            if m.start < lo - 1e-5 and m.start + m.dur > lo + 1e-5:
                m.dur = round(max(0.0625, lo - m.start), 6)
            elif m.start >= hi - 1e-5:
                m.start = round(max(0.0, m.start - del_bl), 6)
            kept.append(m)
        score.notes = kept
        score.bar_spans = (
            spans[:b]
            + [(round(max(0.0, s_lo - del_bl), 6), round(max(0.0625, s_hi - del_bl), 6), s_bm)
               for s_lo, s_hi, s_bm in spans[b + 1:]]
        )
        score.lh_custom_bars = {
            (idx - 1 if idx > b else idx) for idx in score.lh_custom_bars if idx != b
        }
        if score.endings:
            score.endings = {
                (k - 1 if k > b else k): v for k, v in score.endings.items() if k != b
            }
        if score.bar_styles:
            new_st: dict[int, str] = {}
            for k, st in score.bar_styles.items():
                if k == b and st == "|:":
                    continue
                if k == b + 1 and st in (":|", "||", ":||:"):
                    continue
                nk = k - 1 if k > b else k
                new_st[nk] = st
            score.bar_styles = new_st
        if score.sections:
            score.sections = [
                (round(max(0.0, sb - del_bl), 6) if sb >= hi - 1e-5 else sb, sn)
                for sb, sn in score.sections
                if not (lo - 1e-5 <= sb < hi - 1e-5)
            ]
        if self.harmony and b < len(self.harmony):
            self.harmony.pop(b)
        else:
            self.harmony = None
        self.sel_note = None
        self.sel_lh_auto = None
        self.sel_lyric_note = None
        self.sel_bar = min(b, max(0, len(score.bar_spans) - 1))
        self._after_mutation(score)
        self._log(f"已删除第 {b + 1} 小节。")

    def _set_note_degree(self, deg: int) -> None:
        """1 键改音级 0..7（①原谱页改原谱；②伴奏页严格仅改左手伴奏，不触碰原谱）。"""
        score = self.view_score or self.score
        if score is None:
            return
        in_accomp = (self._active_tab_kind() == "accomp")
        if in_accomp:
            self.sel_voice = "LH"
            if self.sel_note is not None and self.sel_note.voice != "LH":
                self._guard_rh_edit("修改原谱音高")
                return
        if self.sel_lh_auto is not None:
            bar_i, span_i = self.sel_lh_auto[0], self.sel_lh_auto[1]
            self._push_undo()
            n = self._materialize_lh_bar(bar_i, span_i, push_undo=False)
            if n is None:
                self._undo_stack.pop()
                return
            pushed = True
        else:
            n = self.sel_note
            pushed = False
            if n is None or n not in score.notes:
                v_ins = "LH" if in_accomp else self.sel_voice
                self._insert_note_at(self.sel_bar, self.sel_beat_in_bar, voice=v_ins)
                n = self.sel_note
                if n is None:
                    return
                pushed = True
        if not pushed:
            self._push_undo()
        if deg == 0:
            n.pitches = []
        else:
            do_pc = jianpu.key_info(score.key)[0]
            if len(n.pitches) >= 2:
                # 多音和弦：保持和弦结构，把根音平移到目标音级
                low = min(n.pitches)
                cur_base = (low - do_pc) // 12 - 1
                cur_oct = max(1, min(6, cur_base))
                target_low = max(21, min(96, 12 * (cur_oct + 1) + do_pc + jianpu.SEMITONES[deg]))
                diff = target_low - low
                n.pitches = sorted({max(21, min(108, p + diff)) for p in n.pitches})
            else:
                cur_oct = score.octave - (1 if n.voice == "LH" else 0)
                if n.pitches:
                    cur_base = (max(n.pitches) - do_pc) // 12 - 1
                    cur_oct = max(1, min(7, cur_base))
                p = max(21, min(108, 12 * (cur_oct + 1) + do_pc + jianpu.SEMITONES[deg]))
                n.pitches = [p]
            self.preview.play_note(n.pitches)
        self._after_mutation(score)

    def _on_global_arrow(self, event: tk.Event, direction: str) -> str | None:
        """全局上下左右方向键：若当前不在文本输入控件内，直接移动谱面选中项并拦截默认焦点切换。"""
        w = event.widget
        if w is not None:
            cls = w.winfo_class()
            if cls in ("Entry", "TEntry", "Text", "TCombobox", "Combobox", "Spinbox", "TSpinbox"):
                return None
            # 若焦点的顶层窗是弹窗（非主窗口），不劫持弹窗方向键
            if w.winfo_toplevel() is not self.root:
                return None
        kind = self._active_tab_kind()
        if kind not in ("pure", "accomp"):
            return None
        # 如果事件源本身就是画布，画布绑定会处理，避免触发两次
        if w in (self.pure_notation.canvas, self.notation.canvas):
            return None
        self._nav_move(direction)
        return "break"

    def _nav_move(self, direction: str) -> None:
        """使用上下左右 4 个键在谱面音符、歌词与左手伴奏间流畅移动选择。"""
        score = self.view_score or self.score
        if score is None:
            return
        self._close_inline_lyric_editor()
        tab = self._active_tab_kind()
        if tab == "pure":
            cvs = self.pure_notation
            if self.sel_target == "lyric" and (self.sel_lyric_note or self.sel_note):
                cur_kind = "lyric"
                cur_pl = (self.sel_lyric_note or self.sel_note, int(self.sel_verse or 1))
            elif self.sel_note is not None and self.sel_note.voice != "LH":
                cur_kind = "note"
                cur_pl = self.sel_note
            else:
                cur_kind, cur_pl = None, None
            nxt = cvs.navigate_2d(cur_kind, cur_pl, direction, allowed_row_prefixes=("rh", "lyric"))
            if nxt is None:
                return
            nk, npl = nxt
            self._pure_pick(nk, npl)
            cvs.scroll_to_item(nk, npl)
            return

        if tab == "accomp":
            cvs = self.notation
            if self.sel_note is not None and self.sel_note.voice == "LH":
                cur_kind, cur_pl = "note", self.sel_note
            elif self.sel_lh_auto is not None:
                cur_kind, cur_pl = "lh_auto", self.sel_lh_auto
            else:
                cur_kind, cur_pl = None, None
            nxt = cvs.navigate_2d(cur_kind, cur_pl, direction, allowed_row_prefixes=("lh",))
            if nxt is None:
                return
            nk, npl = nxt
            self._pick(nk, npl)
            cvs.scroll_to_item(nk, npl)

    def _on_pure_delete_key(self) -> None:
        if self.sel_target == "lyric":
            self._delete_current_lyric()
        else:
            self._pure_note_edit("delete")

    def _on_pure_enter_key(self) -> None:
        if self.sel_target == "lyric":
            note = self._active_lyric_note()
            if note is not None:
                self._open_inline_lyric_editor(note, int(self.sel_verse or 1))
        elif self.sel_note is not None and self.sel_note.voice != "LH":
            self._edit_note_dialog(self.sel_note)

    def _on_pure_shift_lr(self, delta: int) -> None:
        if self.sel_target == "lyric":
            self._move_single_lyric(delta)

    def _toggle_preview(self) -> None:
        if self.audio_preview.playing():
            self._stop_preview()
        else:
            self._play_preview()

    def _format_bar_tokens(self, score: jianpu.Score, bar: int,
                           voice: str = "RH") -> tuple[str, float]:
        """把第 bar 小节内指定声部（右手/左手）的音符转成简谱记号串，并返回总拍数。"""
        lo, hi, _bm = self._bar_bounds(bar, score)
        bl = max(0.25, hi - lo)
        if voice == "LH" and bar not in arrange.custom_lh_bars_of(score):
            # 优先展示实际编排出的该小节全部左手伴奏音符（所听即所见）
            bar_arr = [
                n for n in (self.arranged_lh_notes if self.show_full_lh_var.get() else [])
                if lo - 1e-5 <= n.start < hi - 1e-5
            ]
            if bar_arr:
                notes = sorted(bar_arr, key=lambda m: (m.start, m.dur))
            else:
                chs = self.harmony[bar] if (self.harmony and 0 <= bar < len(self.harmony)) else []
                if not chs:
                    return "", 0.0
                step = bl / len(chs)
                lh_shift = int(getattr(score, "lh_shift", 0) or 0)
                notes = [
                    jianpu.Note(round(lo + i * step, 6), step,
                                notation.chord_voicing(ch, lh_shift), "LH")
                    for i, ch in enumerate(chs)
                ]
        else:
            notes = sorted(
                (n for n in score.notes
                 if ((n.voice == "LH") == (voice == "LH")) and lo - 1e-5 <= n.start < hi - 1e-5),
                key=lambda m: (m.start, m.dur),
            )
        toks: list[str] = []
        total_d = 0.0
        for n in notes:
            if getattr(n, "dynamic", ""):
                toks.append(f"[D:{n.dynamic}]")
            pre = "(" * int(getattr(n, "slur_start", 0) or 0)
            if getattr(n, "grace", None):
                g_str = " ".join(jianpu.midi_to_token(gp, score.key, score.octave) for gp in n.grace)
                pre += "{" + g_str + "}"
            if not n.pitches:
                base = "0"
            elif len(n.pitches) == 1:
                base = jianpu.midi_to_token(n.pitches[0], score.key, score.octave)
            else:
                base = "[" + " ".join(
                    jianpu.midi_to_token(p, score.key, score.octave) for p in n.pitches
                ) + "]"
            suf = ""
            if getattr(n, "fermata", False):
                suf += "^"
            if getattr(n, "staccato", False):
                suf += "!"
            if getattr(n, "accent", False):
                suf += ">"
            suf += ")" * int(getattr(n, "slur_end", 0) or 0)
            seg_dur = float(n.dur)
            tail_tie = False
            if n.start + n.dur > hi + 1e-5:
                # 跨小节延音：本小节只写小节线以内的时值段并补 `~`，
                # 绝不能把属于下一小节的续音段算进本小节（否则正常小节会被误判超拍）
                seg_dur = max(0.0625, round(hi - n.start, 6))
                tail_tie = True
            if getattr(n, "tuplet", 0) == 3:
                written_d = round(seg_dur * 1.5, 6)
                pieces = jianpu._format_token(base, written_d)
                p_txt = " ".join(p for _, p in pieces)
                if tail_tie and not p_txt.endswith("~"):
                    p_txt += "~"
                toks.append(f"3({pre}{p_txt}{suf})")
                total_d += seg_dur
            else:
                pieces = jianpu._format_token(base, seg_dur)
                for pi, (d, piece) in enumerate(pieces):
                    p_txt = (pre if pi == 0 else "") + piece + (suf if pi == len(pieces) - 1 else "")
                    if tail_tie and pi == len(pieces) - 1 and not p_txt.endswith("~"):
                        p_txt += "~"
                    toks.append(p_txt)
                    total_d += d
        return " ".join(toks), round(total_d, 3)

    def _refresh_bar_dock(self) -> None:
        """同步①原谱编辑器与②伴奏编辑器的行内小节速改条、专业符号与和弦下拉框。"""
        score = self.view_score or self.score
        if score is None:
            self.pure_bar_edit_lbl.configure(text="原谱第 1 节", foreground="#7a838c")
            self.pure_bar_edit_var.set("")
            self.bar_edit_lbl.configure(text="左手第 1 节", foreground="#7a838c")
            self.bar_edit_var.set("")
            self.bar_chord_var.set("")
            self.btn_lh_auto.configure(state="disabled")
            return
        spans = self._bar_spans(score)
        bars = len(spans)
        b = max(0, min(bars - 1, self.sel_bar))
        _lo, _hi, bm = spans[b]
        expected_bl = bm[0] * 4.0 / max(bm[1], 1)

        # ---- ① 原谱编辑器行内速改条（始终只展示纯原谱 RH；超拍直接爆红提示！） ----
        # 小节拍数一律取「按小节线裁剪后的真实占用拍数」：含上一小节延进来的续音段、
        # 不含本小节延出去的续音段，跨小节连音小节不再被误判为超拍/缺拍。
        rh_fill = notation.bar_fill_beats(score, spans, bars, is_lh=False)
        lh_fill = notation.bar_fill_beats(score, spans, bars, is_lh=True)
        rh_tok_str, _rh_tok_sum = self._format_bar_tokens(score, b, voice="RH")
        rh_dur_sum = rh_fill[b] if b < len(rh_fill) else 0.0
        rh_over = (rh_dur_sum > expected_bl + 0.04)
        rh_ok = (abs(rh_dur_sum - expected_bl) < 0.05) or (b == bars - 1 and 0 < rh_dur_sum <= expected_bl + 0.04) or (rh_dur_sum == 0 and not score.notes)
        if rh_over:
            rh_lbl_txt = f"⚠第 {b + 1} 节超拍! ({rh_dur_sum:g}/{expected_bl:g}拍)"
            rh_fg = "#c5221f"
        elif rh_ok:
            rh_lbl_txt = f"原谱第 {b + 1} 节 ({rh_dur_sum:g}/{expected_bl:g}拍 {bm[0]}/{bm[1]} ✓)"
            rh_fg = "#2f6f52"
        else:
            rh_lbl_txt = f"原谱第 {b + 1} 节 (缺 {rh_dur_sum:g}/{expected_bl:g}拍)"
            rh_fg = "#c96a1b"
        self.pure_bar_edit_lbl.configure(text=rh_lbl_txt, foreground=rh_fg)
        self.pure_bar_edit_var.set(rh_tok_str)
        # 同步当前小节的反复线 & 房子下拉框（右线 :|/||/:||: 在 b+1，左线 |: 在 b）
        styles_map = getattr(score, "bar_styles", {}) or {}
        r_bl = styles_map.get(b + 1, "")
        l_bl = styles_map.get(b, "")
        if r_bl in (":|", "||", ":||:"):
            cur_bl = r_bl
        elif l_bl == "|:":
            cur_bl = l_bl
        else:
            cur_bl = "|"
        self.pure_barline_var.set(BARLINE_REV.get(cur_bl, BARLINE_ITEMS[0][0]))
        cur_vlt = (getattr(score, "endings", {}) or {}).get(b, "")
        self.pure_volta_var.set(VOLTA_REV.get(cur_vlt, VOLTA_ITEMS[0][0]))

        # ---- ② 伴奏编辑器行内速改条（始终只操作左手伴奏 LH 与和弦，不改原谱；超拍爆红！） ----
        custom_lh = arrange.custom_lh_bars_of(score)
        self.btn_lh_auto.configure(state="normal" if b in custom_lh else "disabled")
        lh_tok_str, lh_tok_sum = self._format_bar_tokens(score, b, voice="LH")
        lh_dur_sum = (lh_fill[b] if (b in custom_lh and b < len(lh_fill)) else lh_tok_sum)
        lh_over = (b in custom_lh and lh_dur_sum > expected_bl + 0.04)
        lh_ok = (abs(lh_dur_sum - expected_bl) < 0.05) or (lh_dur_sum == 0)
        hand_lbl = "左手(手工)" if b in custom_lh else "左手(自动)"
        if lh_over:
            lh_lbl_txt = f"⚠{hand_lbl}第 {b + 1} 节超拍! ({lh_dur_sum:g}/{expected_bl:g}拍)"
            lh_fg = "#c5221f"
        elif lh_ok:
            lh_lbl_txt = f"{hand_lbl}第 {b + 1} 节 ({lh_dur_sum:g}/{expected_bl:g}拍 {bm[0]}/{bm[1]} ✓)"
            lh_fg = "#2c5f8a"
        else:
            lh_lbl_txt = f"{hand_lbl}第 {b + 1} 节 ({lh_dur_sum:g}/{expected_bl:g}拍 ⚠)"
            lh_fg = "#c96a1b"
        self.bar_edit_lbl.configure(text=lh_lbl_txt, foreground=lh_fg)
        self.bar_edit_var.set(lh_tok_str)

        # 填充调内常用和弦下拉选项（按谱面特征缓存，避免每次方向键选音都重跑 detect_mode）
        rh_cnt = sum(1 for n in score.notes if n.voice != "LH" and n.pitches)
        cache_key = f"{score.key}|{rh_cnt}|{score.meter}"
        if self._chord_pool_cache is None or self._chord_pool_cache[0] != cache_key:
            mode, tonic = arrange.detect_mode(score)
            pool = arrange.diatonic_minor(tonic) if mode == "minor" else arrange.diatonic(tonic)
            names = [c.name for c in pool]
            dom_idx = 5 if mode == "minor" else 4
            if dom_idx < len(pool):
                d7 = pool[dom_idx].name + "7"
                if d7 not in names:
                    names.append(d7)
            self._chord_pool_cache = (cache_key, names)
        else:
            names = self._chord_pool_cache[1]
        self.bar_chord_box.configure(values=names)
        if self.harmony and b < len(self.harmony):
            self.bar_chord_var.set("/".join(c.name for c in self.harmony[b]))
        else:
            self.bar_chord_var.set("")

    def _apply_bar_edit(self) -> None:
        """② 伴奏编辑器行内『改左手本节』：仅替换当前小节的左手伴奏，严格不触碰原谱主旋律！"""
        score = self.view_score or self.score
        if score is None:
            return
        raw = self.bar_edit_var.get().strip()
        if not raw:
            return
        b = max(0, self.sel_bar)
        lo, hi, bm = self._bar_bounds(b, score)
        probe = jianpu.parse(
            f"@key {score.key}\n@octave {score.octave}\n@meter {bm[0]}/{bm[1]}\n{raw}\n"
        )
        if not probe.notes:
            messagebox.showerror("格式有误", f"无法解析本小节左手简谱：{raw}")
            return
        voice = "LH"

        self._push_undo()
        kept = [
            m for m in score.notes
            if not (m.voice == "LH" and lo - 1e-5 <= m.start < hi - 1e-5)
        ]
        new_notes = []
        for idx_p, pn in enumerate(probe.notes):
            nn = jianpu.Note(round(lo + idx_p * 1e-4, 6), pn.dur, list(pn.pitches), voice)
            new_notes.append(nn)
        score.lh_custom_bars.add(b)
        kept.extend(new_notes)
        score.notes = kept
        actual_len, exp_bl = self._repack_bar(score, b, "LH")
        self.sel_note = new_notes[0] if new_notes else None
        self.sel_voice = "LH"
        self.sel_lh_auto = None
        self._after_mutation(score)
        if actual_len > exp_bl + 0.04:
            self._log(f"⚠ 第 {b + 1} 小节左手超拍 ({actual_len:g}/{exp_bl:g} 拍)，已自动收拢在本小节内以防丢音。")
        if self.sel_note and self.sel_note.pitches:
            self.preview.play_note(self.sel_note.pitches)
        self.notation.canvas.focus_set()

    def _apply_bar_chord(self) -> None:
        """从行内和弦框直接更新当前小节和弦（零弹窗）。"""
        if not self.harmony:
            self.arrange_now(quiet=True)
            if not self.harmony:
                return
        b = max(0, min(len(self.harmony) - 1, self.sel_bar))
        raw = self.bar_chord_var.get().strip()
        if not raw:
            return
        syms = [s.strip() for s in raw.replace("|", "/").split("/") if s.strip()]
        if not 1 <= len(syms) <= 2:
            messagebox.showerror("和弦有误", "一小节最多两个和弦，用 / 隔开。")
            return
        try:
            new_chords = arrange.chords_from_symbols(syms)
        except ValueError as e:
            messagebox.showerror("和弦有误", str(e))
            return
        self._push_undo()
        self._dirty = True
        self._stop_preview(silent=True)
        self.harmony[b] = new_chords
        score = self.view_score or self.score
        synced_lh = False
        if score is not None and b in arrange.custom_lh_bars_of(score):
            self._clear_custom_lh_bar(score, b)
            self._sync_text_from_score(score)
            synced_lh = True
        self.sel_lh_auto = None
        self._fill_chord_editor()
        self._update_note_tools()
        self._refresh_notation()
        self._schedule_preview_refresh()
        self._update_window_title()
        self._log(f"第 {b + 1} 小节和弦改为 {'/'.join(c.name for c in new_chords)}"
                  + ("（左手已同步为新和弦）" if synced_lh else ""))
        self._maybe_auto_listen(b, 1)
        self.notation.canvas.focus_set()

    def _set_note_dur(self, new_dur: float, already_pushed: bool = False) -> None:
        """直接设置选中音符的时值（64分/32分/16分/8分/4分/2分/全），严锁当前小节绝不往后推，超拍爆红！"""
        score = self.view_score or self.score
        if score is None:
            return
        in_accomp = (self._active_tab_kind() == "accomp")
        if in_accomp and self.sel_note is not None and self.sel_note.voice != "LH":
            self._guard_rh_edit("修改原谱时值")
            return
        pushed = already_pushed
        snap_mat = None
        if self.sel_lh_auto is not None:
            snap_mat = (copy.deepcopy(score.notes), set(score.lh_custom_bars), self.sel_lh_auto)
            if not pushed:
                self._push_undo()
                pushed = True
            n = self._materialize_lh_bar(self.sel_lh_auto[0], self.sel_lh_auto[1], push_undo=False)
        else:
            n = self.sel_note
        if n is None or n not in score.notes:
            if snap_mat is not None:
                score.notes, score.lh_custom_bars, self.sel_lh_auto = snap_mat
                self.sel_note = None
                if pushed and not already_pushed and self._undo_stack:
                    self._undo_stack.pop()
            return
        old = float(n.dur)
        if abs(float(new_dur) - old) < 1e-6:
            if snap_mat is not None:
                score.notes, score.lh_custom_bars, self.sel_lh_auto = snap_mat
                self.sel_note = None
            if pushed and not already_pushed and self._undo_stack:
                self._undo_stack.pop()
            return
        if not pushed:
            self._push_undo()
        spans = self._bar_spans(score)
        b = jianpu.bar_index_of(spans, n.start)
        n.dur = float(new_dur)
        actual_len, exp_bl = self._repack_bar(score, b, n.voice)
        self.sel_bar = b
        self._after_mutation(score)
        if actual_len > exp_bl + 0.04:
            self._log(f"⚠ 第 {b + 1} 小节总时值已超拍：{actual_len:g}/{exp_bl:g} 拍（已爆红提示，未推动后续小节）。")
        self._active_canvas().canvas.focus_set()

    def _toggle_note_dot(self) -> None:
        """为当前选中音符切换附点（×1.5 ↔ ÷1.5），严锁小节不往后推。"""
        score = self.view_score or self.score
        if score is None:
            return
        if self._active_tab_kind() == "accomp" and self.sel_note is not None and self.sel_note.voice != "LH":
            self._guard_rh_edit("修改原谱附点")
            return
        pushed = False
        n = self.sel_note
        if self.sel_lh_auto is not None:
            self._push_undo()
            pushed = True
            n = self._materialize_lh_bar(self.sel_lh_auto[0], self.sel_lh_auto[1], push_undo=False)
            if n is None:
                if self._undo_stack:
                    self._undo_stack.pop()
                return
        if n is None or n not in score.notes:
            return
        cur = float(n.dur)
        base = notation._base_dur(cur)
        is_dot = any(abs(cur - bv * 1.5) < 1e-5 for bv in (0.0625, 0.125, 0.25, 0.5, 1.0, 2.0, 4.0))
        new_dur = round(base, 6) if is_dot else round(base * 1.5, 6)
        self._set_note_dur(new_dur, already_pushed=pushed)

    def _schedule_preview_refresh(self) -> None:
        if self._preview_job:
            try:
                self.root.after_cancel(self._preview_job)
            except tk.TclError:
                pass
        self._preview_job = self.root.after(
            220, lambda: self._refresh_preview(redraw_notation=True, trigger_listen=False))

    def _edit_chord(self, bar: int) -> None:
        if not self.harmony:
            self.arrange_now(quiet=True)
            if not self.harmony:
                return
        if not (0 <= bar < len(self.harmony)):
            return
        cur = "/".join(c.name for c in self.harmony[bar])
        new = simpledialog.askstring(
            "修改和弦",
            f"第 {bar + 1} 小节（最多两个和弦用 / 隔开，支持 G7/Dm7/Fmaj7/Fm 等）",
            initialvalue=cur, parent=self.root)
        if not new:
            return
        syms = [s.strip() for s in new.replace("|", "/").split("/") if s.strip()]
        if not 1 <= len(syms) <= 2:
            messagebox.showerror("和弦有误", "一小节最多两个和弦，用 / 隔开。")
            return
        try:
            new_chords = arrange.chords_from_symbols(syms)
        except ValueError as e:
            messagebox.showerror("和弦有误", str(e))
            return
        self._push_undo()
        self._dirty = True
        self._stop_preview(silent=True)
        self.harmony[bar] = new_chords
        score = self.view_score or self.score
        if score is not None and bar in arrange.custom_lh_bars_of(score):
            self._clear_custom_lh_bar(score, bar)
            self._sync_text_from_score(score)
        self.sel_lh_auto = None
        self._fill_chord_editor()
        self._refresh_preview(redraw_notation=True, trigger_listen=False)
        self._update_note_tools()
        self._update_window_title()
        self._log(f"第 {bar + 1} 小节和弦改为 {'/'.join(c.name for c in new_chords)}")
        self._maybe_auto_listen(bar, 1)

    def _update_note_tools(self) -> None:
        score = self.view_score or self.score
        n = self.sel_note
        lh_auto = self.sel_lh_auto
        spans = self._bar_spans(score) if score else [(0.0, 4.0, (4, 4))]

        # ---- 同步 ① 原谱编辑器工具栏（仅针对 RH 原谱音符 + 专业符号） ----
        for b in self.pure_dur_buttons.values():
            b.configure(style="Small.TButton")
        if hasattr(self, "btn_pure_dot"):
            self.btn_pure_dot.configure(style="Small.TButton")
        for b in self.sym_buttons.values():
            b.configure(style="Small.TButton")

        rh_n = n if (n is not None and n.voice != "LH") else None
        active_dur = rh_n.dur if rh_n is not None else self.input_dur
        active_base = notation._base_dur(active_dur)
        active_is_dot = any(abs(active_dur - bv * 1.5) < 1e-5 for bv in (0.0625, 0.125, 0.25, 0.5, 1.0, 2.0, 4.0))
        for dv, b in self.pure_dur_buttons.items():
            if abs(dv - active_base) < 1e-5:
                b.configure(style="ActiveSmall.TButton")
                break
        if active_is_dot and hasattr(self, "btn_pure_dot"):
            self.btn_pure_dot.configure(style="ActiveSmall.TButton")
        if score is None or rh_n is None:
            self.pure_note_label.configure(text=f"原谱 · 第 {self.sel_bar + 1} 节", foreground="#2f6f52")
            for b in self.pure_note_buttons:
                b.configure(state="disabled")
            self.pure_dyn_var.set("无")
        else:
            bar_num = jianpu.bar_index_of(spans, rh_n.start) + 1
            if rh_n.pitches:
                tok = jianpu.midi_to_token(max(rh_n.pitches), score.key, score.octave)
                disp = tok + jianpu.dur_marks(rh_n.dur)
            else:
                disp = "0" + jianpu.dur_marks(rh_n.dur)
            if self.sel_target == "lyric":
                cur_syl_tag = (getattr(rh_n, "lyrics", None) or {}).get(self.sel_verse, "") or "空"
                self.pure_note_label.configure(
                    text=f"歌词第{self.sel_verse}段 · [{cur_syl_tag}]",
                    foreground="#1976d2",
                )
            else:
                self.pure_note_label.configure(text=f"原谱 · 第 {bar_num} 节 · {disp}", foreground="#2f6f52")
            for b in self.pure_note_buttons:
                b.configure(state="normal")
            # 高亮当前音符已激活的专业音乐符号
            if getattr(rh_n, "slur_start", 0):
                self.sym_buttons["slur_start"].configure(style="ActiveSmall.TButton")
            if getattr(rh_n, "slur_end", 0):
                self.sym_buttons["slur_end"].configure(style="ActiveSmall.TButton")
            if getattr(rh_n, "fermata", False):
                self.sym_buttons["fermata"].configure(style="ActiveSmall.TButton")
            if getattr(rh_n, "staccato", False):
                self.sym_buttons["staccato"].configure(style="ActiveSmall.TButton")
            if getattr(rh_n, "accent", False):
                self.sym_buttons["accent"].configure(style="ActiveSmall.TButton")
            if getattr(rh_n, "tuplet", 0) > 1:
                self.sym_buttons["tuplet"].configure(style="ActiveSmall.TButton")
            if getattr(rh_n, "grace", None):
                self.sym_buttons["grace"].configure(style="ActiveSmall.TButton")
            self.pure_dyn_var.set(rh_n.dynamic if (rh_n.dynamic in DYN_ITEMS) else "无")

        # 同步歌词速改栏（段号列表 + 当前选中音符的歌词）
        if score is not None and hasattr(self, "pure_verse_box"):
            vs = jianpu.verse_numbers(score) or [1]
            if self.sel_verse not in vs:
                vs = sorted(set(vs + [self.sel_verse]))
            v_labels = [f"第{v}段" for v in vs] + ["+新增段"]
            self.pure_verse_box.configure(values=v_labels)
            self.pure_verse_var.set(f"第{self.sel_verse}段")
            lyr_target = rh_n or self.sel_lyric_note
            cur_syl = (getattr(lyr_target, "lyrics", None) or {}).get(self.sel_verse, "") if lyr_target else ""
            self.pure_lyr_var.set(cur_syl)

        # ---- 同步 ② 伴奏编辑器工具栏（仅针对 LH 左手伴奏音符） ----
        for b in self.dur_buttons.values():
            b.configure(style="Small.TButton")
        if hasattr(self, "btn_lh_dot"):
            self.btn_lh_dot.configure(style="Small.TButton")

        lh_n = n if (n is not None and n.voice == "LH") else None
        if score is None or (lh_n is None and lh_auto is None):
            self.note_label.configure(
                text=f"左手伴奏 · 第 {self.sel_bar + 1} 节",
                foreground="#2c5f8a",
            )
            for b in self.note_buttons:
                b.configure(state="disabled")
            self.btn_invert.configure(state="disabled")
            self._refresh_bar_dock()
            return

        if lh_n is not None:
            pitches = lh_n.pitches
            dur = lh_n.dur
            bar_num = jianpu.bar_index_of(spans, lh_n.start) + 1
        else:
            bar_i, _si, _b0, dur, pitches = lh_auto
            bar_num = bar_i + 1

        if pitches:
            tok = jianpu.midi_to_token(min(pitches), score.key, score.octave)
            if len(pitches) == 1:
                disp = tok + jianpu.dur_marks(dur)
            else:
                disp = "[" + " ".join(
                    jianpu.midi_to_token(p, score.key, score.octave) for p in pitches
                ) + "]"
        else:
            disp = "0" + jianpu.dur_marks(dur)

        lh_base = notation._base_dur(dur)
        lh_is_dot = any(abs(dur - bv * 1.5) < 1e-5 for bv in (0.0625, 0.125, 0.25, 0.5, 1.0, 2.0, 4.0))
        for dv, b in self.dur_buttons.items():
            if abs(dv - lh_base) < 1e-5:
                b.configure(style="ActiveSmall.TButton")
                break
        if lh_is_dot and hasattr(self, "btn_lh_dot"):
            self.btn_lh_dot.configure(style="ActiveSmall.TButton")

        self.note_label.configure(
            text=f"左手 · 第 {bar_num} 节 · {disp}",
            foreground="#2c5f8a",
        )
        for b in self.note_buttons:
            b.configure(state="normal")
        self.btn_invert.configure(state="normal" if len(pitches) >= 2 else "disabled")
        self._refresh_bar_dock()

    def _note_edit(self, action: str) -> None:
        score = self.view_score or self.score
        if score is None:
            return
        in_accomp = (self._active_tab_kind() == "accomp")
        if in_accomp:
            self.sel_voice = "LH"
            if self.sel_note is not None and self.sel_note.voice != "LH":
                self._guard_rh_edit("修改原谱音符")
                return

        # 若当前选中的是自动左手和弦，点击任何编辑按钮时自动实体化本小节左手并立即生效
        pushed = False
        snap_mat = None
        if self.sel_lh_auto is not None:
            snap_mat = (copy.deepcopy(score.notes), set(score.lh_custom_bars), self.sel_lh_auto)
            self._push_undo()
            pushed = True
            self._materialize_lh_bar(self.sel_lh_auto[0], self.sel_lh_auto[1], push_undo=False)

        def _rollback_mat() -> None:
            if snap_mat is not None:
                score.notes, score.lh_custom_bars, self.sel_lh_auto = snap_mat
                self.sel_note = None
            if self._undo_stack:
                self._undo_stack.pop()

        if action in ("insert", "insert_before"):
            if not pushed:
                self._push_undo()
            do_pc = jianpu.key_info(score.key)[0]
            default_pitch = 12 * (score.octave + 1) + do_pc
            spans = self._bar_spans(score)
            if self.sel_note is not None and self.sel_note in score.notes:
                ref = self.sel_note
                ins_dur = float(ref.dur) if ref.dur > 0 else float(self.input_dur or 1.0)
                voice = ref.voice
                b = jianpu.bar_index_of(spans, ref.start)
                lo_b, hi_b, _bm_b = spans[b]
                pitches = list(ref.pitches) if ref.pitches else [default_pitch - (12 if voice == "LH" else 0)]
                bar_v_notes = sorted(
                    (m for m in score.notes if m.voice == voice and lo_b - 1e-5 <= m.start < hi_b - 1e-5),
                    key=lambda m: (m.start, m.dur),
                )
                ref_i = bar_v_notes.index(ref) if ref in bar_v_notes else len(bar_v_notes) - 1
                new_n = jianpu.Note(round(lo_b, 6), ins_dur, pitches, voice)
                bar_v_notes.insert(ref_i if action == "insert_before" else ref_i + 1, new_n)
                for idx_m, bm_n in enumerate(bar_v_notes):
                    bm_n.start = round(lo_b + idx_m * 1e-4, 6)
            else:
                voice = self.sel_voice or "RH"
                b = max(0, min(len(spans) - 1, self.sel_bar))
                if voice == "LH" and b not in arrange.custom_lh_bars_of(score):
                    self._materialize_lh_bar(b, 0, push_undo=False)
                lo_b, hi_b, _bm_b = spans[b]
                ins_dur = float(self.input_dur or 1.0)
                p0 = default_pitch - (12 if voice == "LH" else 0)
                bar_v_notes = sorted(
                    (m for m in score.notes if m.voice == voice and lo_b - 1e-5 <= m.start < hi_b - 1e-5),
                    key=lambda m: (m.start, m.dur),
                )
                new_n = jianpu.Note(round(lo_b, 6), ins_dur, [p0], voice)
                if action == "insert_before":
                    bar_v_notes.insert(0, new_n)
                else:
                    bar_v_notes.append(new_n)
                for idx_m, bm_n in enumerate(bar_v_notes):
                    bm_n.start = round(lo_b + idx_m * 1e-4, 6)
                if voice == "LH":
                    score.lh_custom_bars.add(b)
            score.notes.append(new_n)
            actual_len, exp_bl = self._repack_bar(score, b, voice)
            self.sel_note = new_n
            self.sel_target = "note"
            self.sel_bar = b
            self._after_mutation(score)
            if actual_len > exp_bl + 0.04:
                self._log(f"⚠ 第 {b + 1} 小节超拍 ({actual_len:g}/{exp_bl:g} 拍)，已爆红提示（未推入下一小节）。")
            self.preview.play_note(new_n.pitches)
            self._active_canvas().canvas.focus_set()
            return

        n = self.sel_note
        if n is None or n not in score.notes:
            if pushed:
                _rollback_mat()
            return

        if not pushed:
            self._push_undo()
        if action in ("flat", "sharp", "down5", "up5", "down8", "up8"):
            delta_map = {"flat": -1, "sharp": 1, "down5": -7, "up5": 7, "down8": -12, "up8": 12}
            d = delta_map[action]
            if not n.pitches:
                do_pc = jianpu.key_info(score.key)[0]
                base_p = 12 * (score.octave + 1) + do_pc - (12 if n.voice == "LH" else 0)
                n.pitches = [max(21, min(108, base_p + d))]
            else:
                shifted = [p + d for p in n.pitches]
                if min(shifted) < 21 or max(shifted) > 108:
                    _rollback_mat()
                    return
                n.pitches = sorted(set(shifted))
            self.preview.play_note(n.pitches)
        elif action == "invert":
            if len(n.pitches) < 2:
                _rollback_mat()
                return
            ps = sorted(n.pitches)
            raised = sorted(ps[1:] + [ps[0] + 12])
            if max(raised) > (72 if n.voice == "LH" else 96):
                raised = [p - 12 for p in raised]
            if min(raised) < 21:
                raised = [p + 12 for p in raised]
            n.pitches = sorted(set(raised))
            self.preview.play_note(n.pitches)
        elif action == "toggle_rest":
            if n.pitches:
                n.pitches = []
            else:
                do_pc = jianpu.key_info(score.key)[0]
                n.pitches = [12 * (score.octave + 1) + do_pc - (12 if n.voice == "LH" else 0)]
                self.preview.play_note(n.pitches)
        elif action in ("short", "long"):
            old = float(n.dur)
            steps = [0.0625, 0.125, 0.25, 0.5, 1.0, 2.0, 4.0]
            if action == "long":
                bigger = [d for d in steps if d > old + 1e-6]
                new = bigger[0] if bigger else old
            else:
                smaller = [d for d in steps if d < old - 1e-6]
                new = smaller[-1] if smaller else old
            if abs(new - old) < 1e-9:
                _rollback_mat()
                return
            spans = self._bar_spans(score)
            b = jianpu.bar_index_of(spans, n.start)
            n.dur = new
            actual_len, exp_bl = self._repack_bar(score, b, n.voice)
            self.sel_bar = b
            if actual_len > exp_bl + 0.04:
                self._log(f"⚠ 第 {b + 1} 小节超拍 ({actual_len:g}/{exp_bl:g} 拍)，已爆红提示（未推入下一小节）。")
        elif action == "delete":
            voice = n.voice
            spans = self._bar_spans(score)
            b = jianpu.bar_index_of(spans, n.start)
            lo, hi, bm = spans[b] if b < len(spans) else (0.0, 4.0, score.meter)
            exp_bl = bm[0] * 4.0 / max(bm[1], 1)
            ordered = sorted(
                (m for m in score.notes if m.voice == voice),
                key=lambda m: (m.start, m.dur),
            )
            cur_idx = ordered.index(n) if n in ordered else -1
            score.notes.remove(n)
            self._repack_bar(score, b, voice)
            if voice == "LH" and not any(
                m.voice == "LH" and lo - 1e-5 <= m.start < hi - 1e-5 for m in score.notes
            ):
                rest_n = jianpu.Note(round(lo, 6), exp_bl, [], "LH")
                score.notes.append(rest_n)
                self._repack_bar(score, b, "LH")
                self.sel_note = rest_n
                self.sel_bar = b
            else:
                rem = sorted(
                    (m for m in score.notes if m.voice == voice),
                    key=lambda m: (m.start, m.dur),
                )
                if rem and cur_idx >= 0:
                    self.sel_note = rem[min(cur_idx, len(rem) - 1)]
                    self.sel_bar = jianpu.bar_index_of(self._bar_spans(score), self.sel_note.start)
                else:
                    self.sel_note = None
        self._after_mutation(score)
        self._active_canvas().canvas.focus_set()

    def _after_mutation(self, score: jianpu.Score) -> None:
        self._dirty = True
        self._stop_preview(silent=True)
        self.score = score
        self.view_score = score
        self._reconcile_harmony(score)
        self._sync_text_from_score(score)
        self._refresh_notation()
        self._update_note_tools()
        self._schedule_preview_refresh()
        self._schedule_full_preview_refresh()
        self._maybe_auto_listen(self.sel_bar, 2)
        self._update_window_title()

    def _sync_text_from_score(self, score: jianpu.Score) -> None:
        chords_line = None
        if self.harmony and (score.chords_raw or self.arrange_engine == "谱面 @chords"):
            chords_line = " | ".join(arrange.harmony_labels(self.harmony))
        text = jianpu.dumps(score, chords_line=chords_line)
        if self._text_job:
            try:
                self.root.after_cancel(self._text_job)
            except tk.TclError:
                pass
            self._text_job = None
        self._set_editor(text)
        self.arranged_source = text.strip()

    def _reconcile_harmony(self, score: jianpu.Score) -> None:
        """小节数增减时尽量保留用户已改过的和弦，只补齐新增小节或裁去多余末尾。"""
        if not any(n.voice != "LH" and n.pitches for n in score.notes):
            self.harmony = None
            self.arranged_lh_notes = []
            self._set_chord_text("")
            return
        bars = arrange.bar_count(score)
        if not self.harmony:
            try:
                self.harmony = arrange.assign_chords(score)
                self._fill_chord_editor()
                self.arrange_status.configure(
                    text=f"{bars} 小节 · 已自动配和弦", foreground="#2f6f52")
                self.btn_gen.configure(state="normal" if not self.busy else "disabled")
                self.btn_midi.configure(state="normal")
            except Exception as e:                  # noqa: BLE001
                self.harmony = None
                self._log(f"重新配和弦失败：{e}")
        elif len(self.harmony) != bars:
            old_n = len(self.harmony)
            if bars < old_n:
                self.harmony = self.harmony[:bars]
            else:
                try:
                    auto_h = arrange.assign_chords(score)
                    self.harmony = self.harmony + auto_h[old_n:bars]
                except Exception:
                    self.harmony = self.harmony + [self.harmony[-1]] * (bars - old_n)
            self._fill_chord_editor()
            self.arrange_status.configure(
                text=f"{bars} 小节 · 已同步小节数（保留已有和弦）", foreground="#2f6f52")
            self.btn_gen.configure(state="normal" if not self.busy else "disabled")
            self.btn_midi.configure(state="normal")
        else:
            self._fill_chord_editor()

    # ------------------------------------------------------------ 实时试听

    def _start_bar(self) -> int:
        return max(0, self._safe_int(self.start_bar_var, 1, 1, 999) - 1)

    def _preview_song(self):
        score = self._effective_score(self.view_score or self.score)
        if score is None:
            return None, [], []
        lmode = LISTEN_MAP.get(self.listen_mode_var.get(), "exact")
        do_rep = bool(self.follow_repeats_var.get()) and jianpu.has_repeats(score)
        if lmode == "score":
            play_sc, _, bmap = jianpu.expand_repeats(score) if do_rep else (
                score, None, list(range(len(jianpu.bar_spans_of(score)))))
            return arrange.build_score_only(play_sc, include_lh=False), list(jianpu.bar_spans_of(play_sc)), bmap

        bars = arrange.bar_count(score)
        harmony = None
        if self.score is not None and self.harmony:
            try:
                h_edit = self._read_chord_editor()
                if len(h_edit) == bars:
                    harmony = h_edit
            except ValueError:
                harmony = self.harmony if len(self.harmony) == bars else None
        try:
            if harmony is None:
                harmony = arrange.assign_chords(score)
            play_sc, play_h, bmap = (
                jianpu.expand_repeats(score, harmony) if do_rep
                else (score, harmony, list(range(len(jianpu.bar_spans_of(score)))))
            )
            style, texture, bass_mode, drum_mode, improv, intro = self._opts()
            parts = self._parts()
            if lmode == "backing":
                parts["melody"] = False
                if not any(parts.values()):
                    parts["piano"] = True
            # 与成品一致：使用与『生成音频』完全相同的乐器勾选、风格、种子、织体、即兴、定音前奏与渲染引擎
            style_used = arrange.resolve_style(style, play_sc.tempo, play_sc.meter, score=play_sc)
            song = arrange.build_song(
                play_sc, play_h, style=style_used,
                seed=self._safe_int(self.seed_var, 0, 0, 9999),
                parts=parts, texture=texture,
                bass_mode=bass_mode, drum_mode=drum_mode, improv=improv,
                intro=intro,
            )
            return song, list(jianpu.bar_spans_of(play_sc)), bmap
        except Exception as e:                      # noqa: BLE001
            self._log(f"试听编排失败：{e}")
            return None, [], []

    def _play_preview(self, bars: int = 0, from_bar: int | None = None) -> None:
        self._cancel_listen_job()
        self.stop(silent=True)
        song, play_spans, bar_map = self._preview_song()
        if song is None:
            return
        bar = self._start_bar() if from_bar is None else max(0, from_bar)
        intro_b = float(getattr(song, "intro_beats", 0.0) or 0.0)
        # 优先命中已渲染缓存（同一编排从任意小节跳播均毫秒级秒开！）
        cached = self.audio_preview.cached_wav(song)
        if cached:
            self._start_audio_preview(cached, song.tempo, song.meter, bar, bars,
                                      intro_beats=intro_b, play_spans=play_spans, bar_map=bar_map)
            return

        seq = self.audio_preview.next_seq()
        self._stop_cursor()
        self.preview_state.configure(text="渲染试听中(与成品同音源)…")

        def run_ren() -> None:
            try:
                wav_path = self.audio_preview.render_for_preview(song)
                self.q.put(("preview_ready", seq, wav_path, song.tempo, song.meter,
                            bar, bars, intro_b, play_spans, bar_map))
            except Exception as e:                   # noqa: BLE001
                self.q.put(("preview_error", seq, f"{type(e).__name__}: {e}"))

        threading.Thread(target=run_ren, daemon=True).start()

    def _start_audio_preview(self, wav_path: str, tempo: int,
                             meter: tuple[int, int], bar: int, bars: int,
                             intro_beats: float = 0.0,
                             play_spans: list | None = None,
                             bar_map: list[int] | None = None) -> None:
        spans = list(play_spans) if play_spans else self._bar_spans()
        bmap = list(bar_map) if bar_map else list(range(len(spans)))
        self._preview_spans = spans
        self._preview_bar_map = bmap
        self._preview_intro_beats = max(0.0, float(intro_beats))
        # 把起始小节（原谱索引）映射到展开后的首次出现位置
        exp_bar = next((i for i, orig_b in enumerate(bmap) if orig_b == bar), min(bar, max(0, len(spans) - 1)))
        # 从第 1 小节完整试听时，从 0.0 拍开始先播放『开口定音前奏』；从第 2+ 小节跳播时精准定位到该小节
        if bar == 0 and bars == 0 and self._preview_intro_beats > 0:
            sb = 0.0
        else:
            sb = self._preview_intro_beats + (spans[exp_bar][0] if 0 <= exp_bar < len(spans) else (exp_bar * self._bar_len()))
        eb = None
        if bars > 0 and spans:
            end_idx = min(len(spans) - 1, exp_bar + bars - 1)
            eb = self._preview_intro_beats + spans[end_idx][1]
        err = self.audio_preview.play_wav(
            wav_path, tempo, meter, start_bar=exp_bar, bars=bars,
            start_beat=sb, end_beat=eb,
        )
        if err:
            self._log(err)
            self.preview_state.configure(text="试听失败")
            return
        self._stop_cursor()
        rep_tag = f"（已展开反复，共 {len(spans)} 节）" if len(spans) > len(set(bmap)) else ""
        if bar == 0 and bars == 0 and self._preview_intro_beats > 0:
            self.preview_state.configure(text="定音前奏中…")
            self._log(f"真实音源试听（含开口定音前奏）{rep_tag}：先给首个音相关和弦定音，随后进入第 1 小节")
        else:
            self.preview_state.configure(text=f"第 {bar + 1} 小节起")
            self._log(f"真实音源试听（与成品一致）{rep_tag}：第 {bar + 1} 小节起"
                      + (f"，{bars} 小节" if bars else "，到结尾"))
        self._tick_cursor()

    def _cancel_listen_job(self) -> None:
        if self._listen_job:
            try:
                self.root.after_cancel(self._listen_job)
            except tk.TclError:
                pass
            self._listen_job = None

    def _maybe_auto_listen(self, bar: int | None = None, bars: int = 2) -> None:
        if not self.auto_listen_var.get():
            return
        self._cancel_listen_job()
        target = self.sel_bar if bar is None else bar
        self._listen_job = self.root.after(
            750, lambda: self._play_preview(bars=bars, from_bar=target))

    def _stop_cursor(self) -> None:
        if self._cursor_job:
            try:
                self.root.after_cancel(self._cursor_job)
            except tk.TclError:
                pass
            self._cursor_job = None

    def _tick_cursor(self) -> None:
        beat = self.audio_preview.current_beat()
        if beat is None and not self.audio_preview._playing:
            self._cursor_job = None
            self.pure_notation.hide_cursor()
            self.notation.hide_cursor()
            self.preview_state.configure(text="")
            return
        if beat is not None:
            tab = self._active_tab_kind()
            if self._preview_intro_beats > 0 and beat < self._preview_intro_beats - 1e-4:
                if tab == "pure":
                    self.pure_notation.show_cursor(0, 0.0, scroll=True)
                elif tab == "accomp":
                    self.notation.show_cursor(0, 0.0, scroll=True)
                self.preview_state.configure(text="🎹 定音前奏中… 准备开口")
            else:
                mel_beat = max(0.0, beat - self._preview_intro_beats)
                spans = self._preview_spans or self._bar_spans()
                bmap = self._preview_bar_map
                exp_bar = jianpu.bar_index_of(spans, mel_beat)
                lo, hi, _bm = spans[exp_bar] if 0 <= exp_bar < len(spans) else (0.0, 4.0, (4, 4))
                frac = max(0.0, min(1.0, (mel_beat - lo) / max(0.25, hi - lo)))
                vis_bar = bmap[exp_bar] if (bmap and 0 <= exp_bar < len(bmap)) else exp_bar
                pass_num = (bmap[:exp_bar + 1].count(vis_bar)) if (bmap and 0 <= exp_bar < len(bmap)) else 1
                if tab == "pure":
                    self.pure_notation.show_cursor(vis_bar, frac, scroll=True)
                elif tab == "accomp":
                    self.notation.show_cursor(vis_bar, frac, scroll=True)
                pass_txt = f"（反复第{pass_num}遍）" if pass_num > 1 else ""
                self.preview_state.configure(text=f"第 {vis_bar + 1} 小节{pass_txt}")
        self._cursor_job = self.root.after(50, self._tick_cursor)

    def _stop_preview(self, silent: bool = False) -> None:
        self._cancel_listen_job()
        was = self.audio_preview.playing()
        self.audio_preview.stop()
        self.preview.stop()
        self._stop_cursor()
        self.pure_notation.hide_cursor()
        self.notation.hide_cursor()
        self.preview_state.configure(text="")
        if was and not silent:
            self._log("停止试听")

    # ------------------------------------------------------------ 编排

    def reset_arrange(self, quiet: bool = False) -> None:
        if self.busy:
            if not quiet:
                messagebox.showinfo("正在忙", "请等当前识别或渲染任务完成。")
            return
        self._reset_session_state(clear_source_img=False, clear_undo=True)
        self.score = None
        self.view_score = None
        self.harmony = None
        self.arranged_source = None
        self.arrange_engine = ""
        self._set_chord_text("")
        self.arrange_status.configure(text="先点『解析并编排』", foreground="#7a838c")
        self.preview_label.configure(text="编排预览：—")
        self.btn_gen.configure(state="disabled")
        self.btn_midi.configure(state="disabled")
        self.status.configure(text="等待编排")
        self._update_note_tools()
        self._refresh_notation(force_all=True)
        self._update_window_title()
        if not quiet:
            self._log("已重置编排。")

    def arrange_now(self, force_auto: bool = False, quiet: bool = False) -> None:
        if self.busy:
            if not quiet:
                messagebox.showinfo("正在忙", "请等当前识别或渲染任务完成。")
            return
        if self._text_job:
            try:
                self.root.after_cancel(self._text_job)
            except tk.TclError:
                pass
            self._text_job = None
        text = self._get_text(self.editor).strip()
        if not text:
            if not quiet:
                messagebox.showwarning("没有内容", "先写点简谱，或从示例里选一个。")
            return
        try:
            score = jianpu.parse(text)
        except Exception as e:
            if not quiet:
                messagebox.showerror("解析失败", str(e))
            else:
                self._log(f"解析失败：{e}")
            return
        if not score.notes:
            if not quiet:
                messagebox.showerror("解析失败", "没有解析出任何音符。")
            return

        bars = arrange.bar_count(score)
        try:
            raw_bars = [] if force_auto else (score.chords_raw or pipeline.read_chord_bars(text))
            if raw_bars:
                harmony = arrange.harmony_from_raw(raw_bars, bars)
                engine = "谱面 @chords"
            else:
                harmony = arrange.assign_chords(score)
                mode, _ = arrange.detect_mode(score)
                engine = "Viterbi 自动（小调）" if mode == "minor" else "Viterbi 自动"
        except ValueError as e:
            if not quiet:
                messagebox.showerror("配和弦失败", str(e))
            else:
                self._log(f"配和弦失败：{e}")
            return

        self.score = score
        self.view_score = score
        self.harmony = harmony
        self._chord_pool_cache = None
        self.arranged_source = text
        self.arrange_engine = engine
        self._fill_chord_editor()
        self.arrange_status.configure(
            text=f"{len(harmony)} 小节 · {engine} · {score.key} 调 {score.meter[0]}/{score.meter[1]}",
            foreground="#2f6f52")
        self.btn_gen.configure(state="normal" if not self.busy else "disabled")
        self.btn_midi.configure(state="normal")
        self._refresh_preview(redraw_notation=True, trigger_listen=False)
        self._update_note_tools()
        if not quiet:
            self._log(f"编排完成：{len(harmony)} 小节，{engine}。"
                      f"和弦：{' '.join(arrange.harmony_labels(harmony))}")
            if score.lyrics:
                n = sum(1 for c in "".join(score.lyrics) if not c.isspace())
                self._log(f"歌词 {n} 字：已用于句尾终止式（不显示歌词，只辅助配和弦）")
            for w in score.warnings:
                self._log(f"提示：{w}")

    def _fill_chord_editor(self) -> None:
        if not self.harmony:
            self._set_chord_text("")
            return
        width = max(2, len(str(len(self.harmony))))
        lines = [f"{i + 1:>{width}} {label}"
                 for i, label in enumerate(arrange.harmony_labels(self.harmony))]
        self._set_chord_text("\n".join(lines))

    def _read_chord_editor(self) -> list[list[arrange.Chord]]:
        """把界面上编辑过的和弦读回来。格式：`3 C` 或 `3 Am/G` 或 `3 Am G`。"""
        if not self.score or not self.harmony:
            raise ValueError("还没有编排，先点『解析并编排』")
        bars = arrange.bar_count(self.score)
        raw = [ln.strip() for ln in self._get_text(self.chords).splitlines() if ln.strip()]
        if len(raw) != bars:
            raise ValueError(f"和弦有 {len(raw)} 行，谱面是 {bars} 小节，行数必须一致")
        out: list[list[arrange.Chord]] = []
        for i, line in enumerate(raw, 1):
            toks = line.split()
            if toks and toks[0].replace("|", "").replace(".", "").isdigit():
                toks = toks[1:]
            if not toks:
                raise ValueError(f"第 {i} 行没有和弦")
            syms = [s for s in "/".join(toks).split("/") if s]
            if not 1 <= len(syms) <= 2:
                raise ValueError(f"第 {i} 行最多两个和弦（用 / 隔开）")
            try:
                out.append(arrange.chords_from_symbols(syms))
            except ValueError as e:
                raise ValueError(f"第 {i} 行：{e}") from e
        return out

    def _parts(self) -> dict[str, bool]:
        return {k: bool(v.get()) for k, v in self.part_vars.items()}

    def _opts(self) -> tuple[str, str, str, str, float, str]:
        return (
            STYLE_MAP.get(self.style_var.get(), "auto"),
            TEXTURE_MAP.get(self.texture_var.get(), ""),
            BASS_MAP.get(self.bass_var.get(), ""),
            DRUM_MAP.get(self.drum_var.get(), ""),
            IMPROV_MAP.get(self.improv_var.get(), 0.5),
            INTRO_MAP.get(self.intro_var.get(), "cue"),
        )

    def _build_preview(self):
        if not self.score or not self.harmony:
            return None, None
        harmony = self._read_chord_editor()
        parts = self._parts()
        style, texture, bass_mode, drum_mode, improv, intro = self._opts()
        eff_score = self._effective_score(self.score)
        song = arrange.build_song(
            eff_score, harmony, style=style,
            seed=self._safe_int(self.seed_var, 0, 0, 9999),
            parts=parts, texture=texture,
            bass_mode=bass_mode, drum_mode=drum_mode, improv=improv,
            intro=intro,
        )
        return harmony, song

    def _on_chord_edit(self, _e=None) -> None:
        try:
            self.chords.edit_modified(False)
        except tk.TclError:
            pass
        if self._suppress_chord_edit:
            return
        self._dirty = True
        self._update_window_title()
        if self._preview_job:
            try:
                self.root.after_cancel(self._preview_job)
            except tk.TclError:
                pass
        self._preview_job = self.root.after(420, self._refresh_preview)

    def _refresh_preview(self, redraw_notation: bool = True,
                         trigger_listen: bool = True) -> None:
        self._preview_job = None
        if not self.score:
            self.preview_label.configure(text="编排预览：—")
            return
        try:
            harmony, song = self._build_preview()
        except ValueError as e:
            self.preview_label.configure(text=f"编排有误：{e}", foreground="#b03a2e")
            return
        if song is None:
            return
        counts = "｜".join(
            f"{arrange.PART_NAMES.get(t.name, t.name)} {len(t.events)} 音"
            for t in song.tracks)
        fills_txt = f"｜加花 {len(song.fills)} 处" if song.fills else ""
        intro_txt = f"定音前奏 {song.intro_beats:g} 拍｜" if song.intro_beats > 0 else ""
        self.preview_label.configure(
            text=f"编排预览：{intro_txt}{counts}{fills_txt}（{song.tempo} BPM）",
            foreground="#2f6f52")
        self.harmony = harmony
        self.arranged_lh_notes = arrange.extract_piano_score_notes(song, self.score)
        if redraw_notation:
            self._refresh_notation()
        self._schedule_full_preview_refresh()
        if trigger_listen:
            self._maybe_auto_listen(self.sel_bar, 2)

    def write_chords_to_score(self) -> None:
        """把当前和弦写回谱面的 @chords 行，方便保存/复现这次编排。"""
        try:
            harmony = self._read_chord_editor()
        except ValueError as e:
            messagebox.showerror("和弦有误", str(e))
            return
        labels = " | ".join(arrange.harmony_labels(harmony))
        lines = self._get_text(self.editor).splitlines()
        lines = [ln for ln in lines if not ln.strip().lower().startswith("@chords")]
        at = [i for i, ln in enumerate(lines) if ln.strip().startswith("@")]
        pos = (at[-1] + 1) if at else 0
        lines.insert(pos, "@chords " + labels)
        text = "\n".join(lines) + "\n"
        self._set_editor(text)
        if self.score is not None:
            self.score.chords_raw = [[c.name for c in bar] for bar in harmony]
        self._dirty = True
        self.arranged_source = text.strip()
        self.arrange_engine = "谱面 @chords"
        self._refresh_notation()
        self._update_window_title()
        self._log("已把当前和弦写入谱面 @chords 行。")

    # ------------------------------------------------------------ 生成

    def generate(self) -> None:
        if self.busy:
            return
        self._stop_preview(silent=True)
        self.stop(silent=True)       # 释放可能占用输出 MP3 的 MCI 句柄
        self._flush_pending_text()

        if not self.score or not self.harmony:
            self.arrange_now()
            if not self.score or not self.harmony:
                return

        text = self._get_text(self.editor).strip()
        if text != (self.arranged_source or ""):
            self._on_text_sync()
            if not self.score or not self.harmony:
                return

        try:
            harmony = self._read_chord_editor()
            self._build_preview()
        except ValueError as e:
            messagebox.showerror("编排有误", str(e))
            return
        parts = self._parts()
        if not any(parts.values()):
            messagebox.showwarning("没有乐器", "至少勾选一件乐器。")
            return

        title = self.score.title or "untitled"
        out_dir = self.out_var.get().strip() or OUT_DIR
        prefix = os.path.join(out_dir, pipeline._safe_name(title))
        style, texture, bass_mode, drum_mode, improv, intro = self._opts()
        seed = self._safe_int(self.seed_var, 0, 0, 9999)
        tempo = self._safe_int(self.tempo_var, 0, 0, 300)
        follow_rep = bool(self.follow_repeats_var.get())

        self.busy = True
        self.btn_gen.configure(state="disabled")
        self.pbar["value"] = 0
        self.status.configure(text="开始生成…")
        self._log(f"—— 生成「{title}」 风格={self.style_var.get()} 前奏={self.intro_var.get()} 即兴={self.improv_var.get()} "
                  f"反复={'执行' if follow_rep else '不执行'} 种子={seed} 速度={tempo or '谱面'} "
                  f"乐器={'/'.join(k for k, v in parts.items() if v)} ——")
        self.worker = threading.Thread(
            target=self._worker,
            args=(text, prefix, style, seed, tempo, harmony, parts,
                  texture, bass_mode, drum_mode, improv, intro, follow_rep), daemon=True)
        self.worker.start()

    def _worker(self, text: str, prefix: str, style: str, seed: int, tempo: int,
                harmony, parts: dict, texture: str, bass_mode: str,
                drum_mode: str, improv: float, intro: str = "cue",
                follow_repeats: bool = True) -> None:
        def cb(frac: float, msg: str) -> None:
            self.q.put(("progress", frac, msg))
        try:
            res = pipeline.generate(
                text, out_prefix=prefix, style=style, seed=seed,
                tempo=tempo, want_mp3=True, keep_stems=False,
                want_analysis=True, parts=parts, harmony=harmony,
                texture=texture, bass_mode=bass_mode, drum_mode=drum_mode,
                improv=improv, intro=intro, follow_repeats=follow_repeats,
                source_path=self.current_text_path or "<editor>",
                progress=cb,
            )
            self.q.put(("done", res))
        except Exception as e:                       # noqa: BLE001
            self.q.put(("error", f"{type(e).__name__}: {e}"))

    def _poll(self) -> None:
        try:
            while True:
                item = self.q.get_nowait()
                kind = item[0]
                if kind == "progress":
                    self.pbar["value"] = item[1] * 100
                    self.status.configure(text=item[2])
                    self._log(item[2])
                elif kind == "done":
                    self._finish(item[1])
                elif kind == "error":
                    self.busy = False
                    self.btn_gen.configure(state="normal" if self.harmony else "disabled")
                    self.btn_import.configure(state="normal")
                    self.status.configure(text="失败")
                    self._log("出错：" + item[1])
                    messagebox.showerror("生成失败", item[1])
                elif kind == "import_progress":
                    self.pbar["value"] = item[1] * 100
                    self.status.configure(text=item[2])
                    self._log(item[2])
                elif kind == "import_done":
                    self.busy = False
                    self.btn_import.configure(state="normal")
                    self.pbar["value"] = 100
                    self._apply_import_result(item[1])
                elif kind == "import_error":
                    self.busy = False
                    self.btn_gen.configure(state="normal" if self.harmony else "disabled")
                    self.btn_import.configure(state="normal")
                    self.status.configure(text="识别失败")
                    self._log("导入失败：" + item[1])
                    messagebox.showerror("乐谱识别失败", item[1])
                elif kind == "preview_ready":
                    _k, seq, wav_path, tempo, meter, bar, bars = item[:7]
                    intro_b = float(item[7]) if len(item) > 7 else 0.0
                    p_spans = item[8] if len(item) > 8 else None
                    p_bmap = item[9] if len(item) > 9 else None
                    if self.audio_preview.is_current_seq(seq):
                        self._start_audio_preview(wav_path, tempo, meter, bar, bars,
                                                  intro_beats=intro_b, play_spans=p_spans, bar_map=p_bmap)
                elif kind == "preview_error":
                    _k, seq, msg = item
                    if self.audio_preview.is_current_seq(seq):
                        self.preview_state.configure(text="试听失败")
                        self._log("试听渲染失败：" + msg)
                elif kind == "bar_refine_done":
                    _k, req_seq, b_idx, res = item
                    if self._img_win_ctrl and "on_done" in self._img_win_ctrl:
                        self._img_win_ctrl["on_done"](req_seq, b_idx, res)
                elif kind == "bar_refine_error":
                    _k, req_seq, b_idx, err = item
                    if self._img_win_ctrl and "on_error" in self._img_win_ctrl:
                        self._img_win_ctrl["on_error"](req_seq, b_idx, err)
                elif kind == "full_preview_done":
                    _k, req_seq, pages, err, inc_a, n_bars, n_lyrs, run_dir = item
                    if self._full_preview_state and "on_done" in self._full_preview_state:
                        self._full_preview_state["on_done"](
                            req_seq, pages, err, inc_a, n_bars, n_lyrs, run_dir
                        )
                    elif os.path.isdir(run_dir):
                        shutil.rmtree(run_dir, ignore_errors=True)
        except queue.Empty:
            pass
        self._poll_job = self.root.after(100, self._poll)

    def _finish(self, res: pipeline.Result) -> None:
        self.busy = False
        self.btn_gen.configure(state="normal" if self.harmony else "disabled")
        self.pbar["value"] = 100
        self.current = res.mp3 or res.wav
        fills_n = len(res.doc["arrange"].get("fills", []))
        self.status.configure(
            text=f"完成：{res.doc['render']['seconds']} 秒 / {res.doc['score']['bars']} 小节 / 加花 {fills_n} 处")
        self._set_readonly_text(self.analysis, res.report_text or "（未启用自检）")
        self.btn_play.configure(state="normal")
        self.file_label.configure(text=self.current)
        self._log(f"产物：{self.current}")
        if res.analysis and not res.analysis.get("passed", True):
            self._log("自检有项目未通过，见右侧指标。")

    def export_midi(self) -> None:
        self._flush_pending_text()
        try:
            harmony = self._read_chord_editor()
            eff_score = self._effective_score(self.score)
            if eff_score is None:
                song = None
            else:
                if self.follow_repeats_var.get() and jianpu.has_repeats(eff_score):
                    eff_score, harmony, _ = jianpu.expand_repeats(eff_score, harmony)
                style, texture, bass_mode, drum_mode, improv, intro = self._opts()
                song = arrange.build_song(
                    eff_score, harmony, style=style,
                    seed=self._safe_int(self.seed_var, 0, 0, 9999),
                    parts=self._parts(), texture=texture,
                    bass_mode=bass_mode, drum_mode=drum_mode,
                    improv=improv, intro=intro,
                )
        except ValueError as e:
            messagebox.showerror("编排有误", str(e))
            return
        if song is None:
            messagebox.showinfo("先编排", "请先点『解析并编排』。")
            return
        out_dir = self.out_var.get().strip() or OUT_DIR
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, pipeline._safe_name(song.title) + ".mid")
        try:
            events.write_smf(song, path)
        except OSError as e:
            messagebox.showerror("导出失败", str(e))
            return
        self._log(f"已导出 MIDI：{path}")
        messagebox.showinfo("导出成功", path)

    # ------------------------------------------------------------ 播放（MCI）

    def _mci(self, cmd: str) -> tuple[int, str]:
        buf = ctypes.create_unicode_buffer(1024)
        rc = _winmm.mciSendStringW(cmd, buf, 1024, None)
        if rc != 0:
            err_buf = ctypes.create_unicode_buffer(512)
            _winmm.mciGetErrorStringW(rc, err_buf, 512)
            return int(rc), err_buf.value or f"MCI 错误码 {rc}"
        return 0, buf.value

    def _play_smart(self) -> None:
        if self.current and os.path.exists(self.current):
            self.play()
        else:
            self._play_preview()

    def play(self) -> None:
        if not self.current or not os.path.exists(self.current):
            return
        self._stop_preview(silent=True)
        self._mci("close h2bplay")
        kind = "mpegvideo" if self.current.lower().endswith(".mp3") else "waveaudio"
        rc, err = self._mci(f'open "{self.current}" type {kind} alias h2bplay')
        if rc != 0:
            self._log("播放失败：" + err)
            return
        self._mci("setaudio h2bplay volume to 1000")
        rc, err = self._mci("play h2bplay")
        if rc != 0:
            self._mci("close h2bplay")
            self._log("播放失败：" + err)
            return
        self._log("播放成品：" + os.path.basename(self.current))

    def stop(self, silent: bool = False) -> None:
        rc, _ = self._mci("stop h2bplay")
        self._mci("close h2bplay")
        if rc == 0 and not silent:
            self._log("停止播放")

    def stop_all(self) -> None:
        self._stop_preview()
        self.stop()

    # ------------------------------------------------------------ 帮助

    def show_syntax(self) -> None:
        messagebox.showinfo(
            "简谱语法",
            "头部指令：\n"
            "@title 曲名   @tempo 100   @meter 4/4   @key C（或 Am/Bb/F#）   @octave 5\n\n"
            "音符：1 2 3 4 5 6 7 0（0 是休止）\n"
            "升降：#4  b7       八度：1'  1''  1,  1,,\n"
            "时值：1-（两拍）1--（三拍）  1 - -（同义）  1_（八分）1__（十六分）  1.（附点）\n"
            "连音：1~1 或 1~ | 1（同音合并）     和弦：[1 3 5]\n"
            "小节线：|\n"
            "手写和声：@chords C | F/G | Am7 | G7（支持七和弦、副属和弦、一小节两和弦）\n"
            "段落标记：@section 主歌 / @section 副歌（调节伴奏能量起伏）\n"
            "歌词（可选）：@lyric 一闪一闪亮晶晶（仅用句尾标点辅助配和弦终止式）\n\n"
            "快捷键：Ctrl+R 编排，Ctrl+Enter 生成，Ctrl+Z 撤销，F5 播放，Esc 停止")

    def show_guide(self) -> None:
        messagebox.showinfo(
            "使用说明",
            "1. 载入示例或打开简谱后自动完成初次编排，可直接点『▶ 试听』或编辑\n"
            "2. 左栏『谱面编辑器』支持简谱/五线谱切换：点音符/休止选中后可改升降、八度、\n"
            "   时值、切换休止、插入新音符或删除，支持 Ctrl+Z 撤销，并实时同步简谱文本\n"
            "3. 点谱面上的和弦名，或直接在右侧和弦框里编辑每小节和弦（如 `5 Am/G`、`8 G7`）\n"
            "4. 右侧可一键切换编制预设（纯钢琴 / 钢琴+旋律 / 完整乐队 / 抒情弦乐），\n"
            "   调节织体、贝斯、鼓型与『即兴』加花程度；点『换一版变奏』换 seed 听不同加花\n"
            "5. 谱面下方可从任意小节实时试听，带平滑游标；勾『边改边听』自动回放改动处\n"
            "6. 点『生成音频』用 Salamander 采样钢琴 + FluidSynth 渲染成品 WAV/MP3")

    def show_about(self) -> None:
        messagebox.showinfo(
            "关于",
            "hum2band 2.0\n简谱 → 可编辑谱面/编排 → 即兴伴奏音频\n\n"
            "内置 Python 3.11 + numpy，音源 sfizz(Salamander) + FluidSynth(GM)，\n"
            "支持大小调自动识别、声部连接、全拍号织体与 M3 即兴加花，完全离线运行。")


def main() -> None:
    _write_log("—— 界面启动 ——")
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    try:
        root = tk.Tk()
        App(root)
        root.after(300, _hide_console)
        root.mainloop()
    except Exception:
        import traceback
        msg = traceback.format_exc()
        _write_log("启动失败：\n" + msg)
        try:
            ctypes.windll.user32.MessageBoxW(0, msg[-1500:], "hum2band 启动失败", 0x10)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
