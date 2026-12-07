"""谱面视图：用 tkinter Canvas 自绘简谱 / 五线谱

关键修复与优化：
  1. 简谱：
     - 去掉主旋律文本中残留的 ASCII `'` / `,`，只画标准高低八度圆点；
     - 八度点居中对准数字（避开前置 `#` / `b`），低八度点画在减时线下方不重叠；
     - 3 拍音只画 `1 - -` 不再多画附点；正确处理附点八分(0.75)与附点十六分(0.375)减时线；
     - 延音线不溢出小节线；休止符 `0` 也可点击选中/编辑/删除；
     - 伴奏行低音相对当前调与八度定位，不再跑偏两个八度。
  2. 五线谱：
     - 矢量自绘高音/低音谱号，彻底告别 Tk 8.6 下 `𝄞/𝄢` 显示方块或错位的问题；
     - 修复中央 C（C4）缺下加线（`<=` 误写成 `<`）；
     - 区分升号调号与降号调号位置，支持全部大调与小调；
     - 终止双竖线只画在全曲最后一小节，不再每行末尾都画终止线；
     - 按时值绘制全/二分/四分/八分/十六分休止符，且均可点选；
     - 修复附点八分/十六分漏符尾、线音附点偏位、二度音程音符头重叠。
  3. 交互与性能：
     - 窗口缩放防抖重绘（60ms）；
     - 支持精确到拍的平滑播放游标 + 自动滚动跟随当前小节；
     - 高亮当前选中起始小节，低置信度和弦柔和提示。
"""

from __future__ import annotations

import math
import tkinter as tk

import jianpu

BG = "#ffffff"
INK = "#1f2329"
GRAY = "#7a838c"
LINE = "#c9ced6"
CHORD = "#2c5f8a"
ACCENT = "#2f8f5b"
SEL_BAR_BG = "#f2f8f5"
OVERFLOW_BG = "#fde8e8"
OVERFLOW_SEL_BG = "#fbd2d2"
OVERFLOW_BORDER = "#d93025"
OVERFLOW_TEXT = "#c5221f"
UNDERFLOW_BG = "#fff8eb"
UNDERFLOW_TEXT = "#b85c00"
LYRIC_SEL_BG = "#c7f0da"
LYRIC_SEL_OUTLINE = "#1976d2"
CURSOR = "#d64545"

# 大调名 → (主音音高类, 主音字母序号 C=0…B=6)
KEY_MAJOR = {
    "C": (0, 0), "D": (2, 1), "E": (4, 2), "F": (5, 3), "G": (7, 4),
    "A": (9, 5), "B": (11, 6),
    "F#": (6, 3), "C#": (1, 0),
    "bB": (10, 6), "bE": (3, 2), "bA": (8, 5), "bD": (1, 1), "bG": (6, 4),
}
LETTER_PC = (0, 2, 4, 5, 7, 9, 11)
MAJOR_STEPS = (0, 2, 4, 5, 7, 9, 11)
SHARP_ORDER = (3, 0, 4, 1, 5, 2, 6)       # F C G D A E B
FLAT_ORDER = (6, 2, 5, 1, 4, 0, 3)        # B E A D G C F
TREBLE_BASE = 30                           # E4 = 4*7 + 2
BASS_BASE = 18                             # G2 = 2*7 + 4
# 升号/降号分开记录标准五线谱调号位置
TREBLE_SHARP_SIG = {3: 38, 0: 35, 4: 39, 1: 36, 5: 33, 2: 37, 6: 34}
TREBLE_FLAT_SIG  = {6: 34, 2: 37, 5: 33, 1: 36, 4: 32, 0: 35, 3: 31}
BASS_SHARP_SIG   = {3: 24, 0: 21, 4: 25, 1: 22, 5: 19, 2: 23, 6: 20}
BASS_FLAT_SIG    = {6: 20, 2: 23, 5: 19, 1: 22, 4: 18, 0: 21, 3: 17}

_ALTER_CACHE: dict[str, tuple[int, ...]] = {}


def _major_key_of(key: str) -> str:
    return jianpu.key_info(key)[3]


def _key_alters(key: str) -> tuple[int, ...]:
    """调号：大调/关系大调 7 个音级相对自然音的升降（-1/0/+1）。"""
    mk = _major_key_of(key)
    if mk in _ALTER_CACHE:
        return _ALTER_CACHE[mk]
    tonic_pc, tonic_letter = KEY_MAJOR.get(mk, (0, 0))
    out = []
    for i in range(7):
        target = (tonic_pc + MAJOR_STEPS[i]) % 12
        letter = (tonic_letter + i) % 7
        diff = (target - LETTER_PC[letter]) % 12
        if diff > 6:
            diff -= 12
        out.append(diff)
    _ALTER_CACHE[mk] = tuple(out)
    return _ALTER_CACHE[mk]


def _spell(pitch: int, key: str, octave: int) -> tuple[int, int, int]:
    """MIDI 音高 → (五线谱级数, 总升降, 调号内升降)。按简谱音级拼写。"""
    mk = _major_key_of(key)
    tok = jianpu.midi_to_token(pitch, key, octave)
    acc = tok[0] if tok and tok[0] in "#b" else ""
    rest = tok[len(acc):]
    deg = int(rest[0]) if rest and rest[0].isdigit() else 1
    extra = 1 if acc == "#" else (-1 if acc == "b" else 0)
    alter = _key_alters(mk)
    key_acc = alter[max(0, min(6, deg - 1))]
    total = key_acc + extra
    tonic_letter = KEY_MAJOR.get(mk, (0, 0))[1]
    letter = (tonic_letter + deg - 1) % 7
    natural = pitch - total
    oct_letter = natural // 12 - 1
    return oct_letter * 7 + letter, total, key_acc


def _acc_text(total: int, key_acc: int) -> str:
    if total == key_acc:
        return ""
    if total == 0:
        return "♮"
    if total > 0:
        return "♯" * total
    return "♭" * (-total)


def _is_dotted_staff(dur: float) -> bool:
    for base in (0.0625, 0.125, 0.25, 0.5, 1.0, 2.0, 4.0):
        if abs(dur - base * 1.5) < 1e-5:
            return True
    return False


def _is_dotted_jianpu(dur: float) -> bool:
    # 简谱中 3 拍用 `1 - -`（延音线）而非附点；仅 1.5 / 0.75 / 0.375 / 0.1875 / 0.09375 用附点
    for base in (0.0625, 0.125, 0.25, 0.5, 1.0):
        if abs(dur - base * 1.5) < 1e-5:
            return True
    return False


def _base_dur(dur: float) -> float:
    for base in (0.0625, 0.125, 0.25, 0.5, 1.0, 2.0, 4.0):
        if abs(dur - base * 1.5) < 1e-5:
            return base
    return dur


def _underlines(dur: float) -> int:
    b = _base_dur(dur)
    if b <= 0.0625 + 1e-6:
        return 4
    if b <= 0.125 + 1e-6:
        return 3
    if b <= 0.25 + 1e-6:
        return 2
    if b <= 0.5 + 1e-6:
        return 1
    return 0


def _stem_flags(dur: float) -> int:
    return _underlines(dur)


def _parse_tok_parts(tok: str) -> tuple[str, str, int]:
    """把 midi_to_token 结果拆为 (升降号, 纯数字, 八度偏移)。"""
    acc = tok[0] if tok and tok[0] in "#b" else ""
    rest = tok[len(acc):]
    shift = rest.count("'") - rest.count(",")
    digit = rest.rstrip("',") or "1"
    return acc, digit, shift


def chord_voicing(chord, lh_shift: int = 0) -> list[int]:
    """默认左手和弦排列（供五线谱/简谱显示、试听与转可编辑左手共用）。"""
    sh = max(-24, min(24, int(lh_shift or 0)))
    root = 48 + chord.root_pc
    if root > 52:
        root -= 12
    pcs = sorted({(pc - chord.root_pc) % 12 for pc in chord.pcs})
    out = [root + iv for iv in pcs]
    if max(out) > 64:
        out = [p - 12 for p in out]
    if sh:
        shifted = [p + sh for p in out]
        if min(shifted) >= 21 and max(shifted) <= 108:
            out = shifted
        else:
            out = [max(21, min(108, p)) for p in shifted]
    return sorted(set(out))


def _custom_lh_bars(score, spans: list[tuple[float, float, tuple[int, int]]]) -> set[int]:
    if getattr(score, "lh_custom_bars", None):
        return set(score.lh_custom_bars)
    out: set[int] = set()
    for n in score.notes:
        if n.voice == "LH" and n.pitches:
            out.add(jianpu.bar_index_of(spans, n.start))
    return out


def bar_fill_beats(score, spans: list[tuple[float, float, tuple[int, int]]],
                   bars: int, is_lh: bool = False) -> list[float]:
    """每小节内真实占用的拍数：跨小节延音严格按小节线裁剪后再累加。

    绝不能「按起音所在小节 + 整段时值」统计：跨小节连音（`~`）在解析后是同一个 Note，
    它的后半段属于下一小节，若整段计入起始小节，会让完全正常的小节被误判为超拍爆红。
    """
    fill = [0.0] * max(0, int(bars))
    if not spans or not fill:
        return fill
    n_sp = len(spans)
    for n in score.notes:
        if is_lh != (n.voice == "LH"):
            continue
        n_lo = float(n.start)
        n_hi = n_lo + float(n.dur)
        if n_hi - n_lo <= 1e-9:
            continue
        b = max(0, min(n_sp - 1, jianpu.bar_index_of(spans, n_lo)))
        while b < min(len(fill), n_sp):
            lo, hi, _ = spans[b]
            seg = min(n_hi, hi) - max(n_lo, lo)
            if seg > 1e-9:
                fill[b] += seg
            if n_hi <= hi + 1e-9:
                break
            b += 1
    return [round(v, 4) for v in fill]


class NotationCanvas:
    def __init__(self, parent: tk.Widget, on_pick, on_double=None, on_right=None) -> None:
        self.canvas = tk.Canvas(parent, background=BG, highlightthickness=0)
        self.on_pick = on_pick
        self.on_double = on_double
        self.on_right = on_right
        self.mode = "jianpu"
        self.zoom = 1.0
        self.hits: list[tuple[float, float, float, float, str, object]] = []
        # bar_boxes: (bx, ytop, bx+bw, ybot)
        self.bar_boxes: list[tuple[float, float, float, float]] = []
        # bar_lh_y: 每小节左右手分界 Y 坐标（用于双击空白区区分插入右手/左手）
        self.bar_lh_y: list[float] = []
        # bar_note_x: (note_x0, note_x1) 每小节音符有效水平范围，供平滑游标与点击拍位计算使用
        self.bar_note_x: list[tuple[float, float]] = []
        self._note_boxes: dict[int, tuple[float, float]] = {}
        self._lyric_boxes: dict[tuple[int, int], tuple[float, float, float, float]] = {}
        self._lh_auto_boxes: dict[tuple[int, int], tuple[float, float]] = {}
        # 2D 空间导航节点表：[{"kind", "payload", "cx", "cy", "sys", "row_key", "bar"}]
        self._nav_nodes: list[dict] = []
        self._bar_len = 4.0
        self._bar_spans: list[tuple[float, float, tuple[int, int]]] = []
        self._cursor: int | None = None
        self._cursor_pos: tuple[int, float] | None = None
        self._last = None
        self._resize_job: str | None = None
        self._last_width = 0
        self.canvas.bind("<Button-1>", self._click)
        self.canvas.bind("<Double-Button-1>", self._double_click)
        self.canvas.bind("<Button-3>", self._right_click)
        self.canvas.bind("<Motion>", self._motion)
        self.canvas.bind("<Configure>", self._on_resize)

    # ------------------------------------------------------------ 对外

    def draw(self, score, harmony, mode: str | None = None,
             zoom: float | None = None, selected=None,
             selected_bar: int | None = None,
             selected_lh: tuple[int, int] | None = None,
             auto_lh_notes: list | None = None,
             pure_melody: bool = False,
             active_verse: int = 1,
             sel_target: str = "note") -> None:
        self.mode = mode or self.mode
        self.zoom = zoom or self.zoom
        self._last = (score, harmony, selected, selected_bar, selected_lh,
                      auto_lh_notes, pure_melody, active_verse, sel_target)
        c = self.canvas
        try:
            prev_y = c.yview()[0]
        except tk.TclError:
            prev_y = 0.0
        c.delete("all")
        self.hits.clear()
        self.bar_boxes.clear()
        self.bar_lh_y.clear()
        self.bar_note_x.clear()
        self._note_boxes.clear()
        self._lyric_boxes.clear()
        self._lh_auto_boxes.clear()
        self._nav_nodes.clear()
        self._cursor = None
        if score is None:
            self._bar_spans = []
            c.configure(scrollregion=(0, 0, 100, 100))
            return
        width = c.winfo_width()
        if width < 200:
            width = 960
        self._last_width = width
        bar_len = score.meter[0] * 4.0 / max(score.meter[1], 1)
        self._bar_len = bar_len
        spans = list(jianpu.bar_spans_of(score))
        if not pure_melody:
            while len(spans) < len(harmony or []):
                last_end = spans[-1][1] if spans else 0.0
                spans.append((round(last_end, 6), round(last_end + bar_len, 6), score.meter))
        self._bar_spans = spans
        bars = max(len(spans), 1)
        eff_harmony = [] if pure_melody else (harmony or [])
        eff_auto_lh = None if pure_melody else auto_lh_notes
        if self.mode == "staff":
            self._draw_staff(score, eff_harmony, spans, bars, width,
                             selected, selected_bar, selected_lh, eff_auto_lh,
                             pure_melody=pure_melody, active_verse=active_verse,
                             sel_target=sel_target)
        else:
            self._draw_jianpu(score, eff_harmony, spans, bars, width,
                              selected, selected_bar, selected_lh, eff_auto_lh,
                              pure_melody=pure_melody, active_verse=active_verse,
                              sel_target=sel_target)
        bbox = c.bbox("all")
        if bbox:
            c.configure(scrollregion=(0, 0, max(width, bbox[2] + 16), bbox[3] + 24))
            if prev_y > 0.0:
                c.yview_moveto(prev_y)
        if self._cursor_pos is not None:
            self.show_cursor(self._cursor_pos[0], self._cursor_pos[1], scroll=False)

    def _add_nav(self, kind: str, payload, cx: float, cy: float,
                 sys_idx: int, row_key: tuple, bar_idx: int) -> None:
        self._nav_nodes.append({
            "kind": kind, "payload": payload, "cx": float(cx), "cy": float(cy),
            "sys": int(sys_idx), "row_key": row_key, "bar": int(bar_idx),
        })

    def get_lyric_box(self, note, verse: int) -> tuple[float, float, float, float] | None:
        if note is None:
            return None
        return self._lyric_boxes.get((id(note), int(verse)))

    def _same_nav_item(self, node: dict, kind: str, payload) -> bool:
        if node["kind"] != kind:
            return False
        p = node["payload"]
        if kind == "note":
            return p is payload
        if kind == "lyric":
            return isinstance(p, tuple) and isinstance(payload, tuple) and (p[0] is payload[0]) and (int(p[1]) == int(payload[1]))
        if kind == "lh_auto":
            if isinstance(p, tuple) and isinstance(payload, tuple) and len(p) >= 2 and len(payload) >= 2:
                return p[0] == payload[0] and p[1] == payload[1]
        return p == payload

    def navigate_2d(self, cur_kind: str | None, cur_payload,
                    direction: str, allowed_row_prefixes: tuple[str, ...] | None = None) -> tuple[str, object] | None:
        """上下左右 4 方向空间导航：支持音符、歌词（多段）与左手伴奏无缝切换。"""
        nodes = self._nav_nodes
        if allowed_row_prefixes is not None:
            nodes = [nd for nd in nodes if nd["row_key"][0] in allowed_row_prefixes]
        if not nodes:
            return None

        cur_node = None
        if cur_kind is not None and cur_payload is not None:
            for nd in nodes:
                if self._same_nav_item(nd, cur_kind, cur_payload):
                    cur_node = nd
                    break
        if cur_node is None:
            pick = nodes[0] if direction in ("right", "down") else nodes[-1]
            return pick["kind"], pick["payload"]

        if direction in ("left", "right"):
            # 同层（同 row_key）按谱面先后顺次移动，跨行平滑衔接
            rk = cur_node["row_key"]
            same_layer = [nd for nd in nodes if nd["row_key"] == rk]
            same_layer.sort(key=lambda nd: (nd["sys"], nd["bar"], nd["cx"]))
            idx = next((i for i, nd in enumerate(same_layer) if nd is cur_node), -1)
            if idx < 0:
                return None
            nxt = idx + (1 if direction == "right" else -1)
            if 0 <= nxt < len(same_layer):
                return same_layer[nxt]["kind"], same_layer[nxt]["payload"]
            return None

        # up / down：按 (sys, 行纵坐标顺序) 划分横向视觉行带，上下换行并就近对准水平坐标 cx
        bands_map: dict[tuple[int, tuple], list[dict]] = {}
        for nd in nodes:
            bands_map.setdefault((nd["sys"], nd["row_key"]), []).append(nd)
        band_keys = sorted(
            bands_map.keys(),
            key=lambda bk: (bk[0], sum(x["cy"] for x in bands_map[bk]) / len(bands_map[bk])),
        )
        cur_bk = (cur_node["sys"], cur_node["row_key"])
        if cur_bk not in band_keys:
            return None
        b_idx = band_keys.index(cur_bk)
        tgt_idx = b_idx + (1 if direction == "down" else -1)
        if not (0 <= tgt_idx < len(band_keys)):
            return None
        cand_list = bands_map[band_keys[tgt_idx]]
        best = min(cand_list, key=lambda nd: abs(nd["cx"] - cur_node["cx"]))
        return best["kind"], best["payload"]

    def scroll_to_item(self, kind: str, payload) -> None:
        """键盘上下左右移动选中后自动滚屏保持目标可见。"""
        if kind == "note":
            self.scroll_to_note(payload)
        elif kind == "lyric" and isinstance(payload, tuple) and len(payload) == 2:
            bb = self._lyric_boxes.get((id(payload[0]), int(payload[1])))
            if bb:
                self._ensure_visible(bb[1] - 36, bb[3] + 36)
        elif kind == "lh_auto" and isinstance(payload, tuple) and len(payload) >= 2:
            yb = self._lh_auto_boxes.get((int(payload[0]), int(payload[1])))
            if yb:
                self._ensure_visible(yb[0] - 36, yb[1] + 36)

    def scroll_to_note(self, note) -> None:
        """键盘左右切音符时自动滚屏保持选中音符可见。"""
        if note is None:
            return
        yb = self._note_boxes.get(id(note))
        if yb:
            self._ensure_visible(yb[0] - 32, yb[1] + 32)

    def show_cursor(self, bar: int, frac: float = 0.0, scroll: bool = True) -> None:
        """在指定小节与小节内比例 frac (0..1) 处显示平滑播放游标。"""
        self.hide_cursor()
        if 0 <= bar < len(self.bar_boxes):
            x0, y0, x1, y1 = self.bar_boxes[bar]
            if bar < len(self.bar_note_x):
                nx0, nx1 = self.bar_note_x[bar]
                cx = nx0 + max(0.0, min(1.0, frac)) * max(1.0, nx1 - nx0)
            else:
                cx = x0 + 2
            self._cursor = self.canvas.create_line(
                cx, y0 + 2, cx, y1 - 2, fill=CURSOR, width=2)
            self._cursor_pos = (bar, frac)
            if scroll:
                self._ensure_visible(y0, y1)

    def _ensure_visible(self, y0: float, y1: float) -> None:
        c = self.canvas
        sr = c.cget("scrollregion")
        if not sr:
            return
        try:
            parts = [float(v) for v in str(sr).split()]
            total_h = parts[3] - parts[1]
        except (ValueError, IndexError):
            return
        if total_h <= 1:
            return
        top_f, bot_f = c.yview()
        vis_y0 = top_f * total_h
        vis_y1 = bot_f * total_h
        if y0 < vis_y0 or y1 > vis_y1:
            target = max(0.0, min(1.0, (y0 - 24) / total_h))
            c.yview_moveto(target)

    def hide_cursor(self) -> None:
        if self._cursor is not None:
            self.canvas.delete(self._cursor)
            self._cursor = None
        self._cursor_pos = None

    # ------------------------------------------------------------ 交互

    def _hit_test(self, x: float, y: float) -> tuple[str | None, object]:
        for x0, y0, x1, y1, kind, payload in reversed(self.hits):
            if x0 <= x <= x1 and y0 <= y <= y1:
                return kind, payload
        for i, (x0, y0, x1, y1) in enumerate(self.bar_boxes):
            if x0 <= x <= x1 and y0 <= y <= y1:
                beat_in_bar = 0.0
                bl = (self._bar_spans[i][1] - self._bar_spans[i][0]
                      if i < len(self._bar_spans) else self._bar_len)
                if i < len(self.bar_note_x):
                    nx0, nx1 = self.bar_note_x[i]
                    frac = max(0.0, min(0.99, (x - nx0) / max(1.0, nx1 - nx0)))
                    beat_in_bar = round(frac * bl * 2.0) / 2.0
                    beat_in_bar = max(0.0, min(max(0.0, bl - 0.5), beat_in_bar))
                if i < len(self.bar_lh_y) and y >= self.bar_lh_y[i]:
                    return "lh_bar", (i, beat_in_bar)
                return "bar", (i, beat_in_bar)
        return None, None

    def _click(self, event: tk.Event) -> None:
        x = self.canvas.canvasx(event.x)
        y = self.canvas.canvasy(event.y)
        kind, payload = self._hit_test(x, y)
        if kind is not None:
            self.on_pick(kind, payload)

    def _double_click(self, event: tk.Event) -> None:
        if self.on_double is None:
            return
        x = self.canvas.canvasx(event.x)
        y = self.canvas.canvasy(event.y)
        kind, payload = self._hit_test(x, y)
        if kind is not None:
            self.on_double(kind, payload)

    def _right_click(self, event: tk.Event) -> None:
        if self.on_right is None:
            return
        x = self.canvas.canvasx(event.x)
        y = self.canvas.canvasy(event.y)
        kind, payload = self._hit_test(x, y)
        self.on_right(event, kind, payload)

    def _motion(self, event: tk.Event) -> None:
        x = self.canvas.canvasx(event.x)
        y = self.canvas.canvasy(event.y)
        for x0, y0, x1, y1, _kind, _payload in reversed(self.hits):
            if x0 <= x <= x1 and y0 <= y <= y1:
                self.canvas.configure(cursor="hand2")
                return
        self.canvas.configure(cursor="")

    def _on_resize(self, event: tk.Event) -> None:
        if not self._last:
            return
        if abs(event.width - self._last_width) < 6:
            return
        if self._resize_job:
            try:
                self.canvas.after_cancel(self._resize_job)
            except tk.TclError:
                pass
        self._resize_job = self.canvas.after(60, self._do_resize)

    def _do_resize(self) -> None:
        self._resize_job = None
        if self._last:
            score, harmony, selected, selected_bar, selected_lh, auto_lh, pure_melody, active_verse, sel_target = self._last
            self.draw(score, harmony, selected=selected,
                      selected_bar=selected_bar, selected_lh=selected_lh,
                      auto_lh_notes=auto_lh, pure_melody=pure_melody,
                      active_verse=active_verse, sel_target=sel_target)

    def _beat_group_size(self, meter: tuple[int, int]) -> float:
        """按拍号返回成组连线的节拍单元（6/8 为 1.5 拍附点四分，其余为 1.0 拍四分）。"""
        return 1.5 if meter == (6, 8) else 1.0

    def _draw_jianpu_beams(self, c: tk.Canvas,
                           items: list[tuple[float, float, int, float]],
                           base: float, meter: tuple[int, int],
                           z: float, color: str = INK) -> None:
        """把同拍内的减时线连成整体节奏型（前八后十六、前十六后八、四十六、附点八分+十六分、切分等）。

        items 每项: (x0, x1, n_ul, rel_beat_in_bar)
        """
        if not items:
            return
        g_size = self._beat_group_size(meter)
        lw = max(1.2, 1.45 * z)

        # 按拍分组（同拍内连续含减时线的音符作为一个节奏组）
        runs: list[list[tuple[float, float, int, float]]] = []
        cur: list[tuple[float, float, int, float]] = []
        cur_gid = -1
        for it in items:
            x0, x1, n_ul, rel_b = it
            if n_ul <= 0:
                if cur:
                    runs.append(cur)
                    cur = []
                    cur_gid = -1
                continue
            gid = int(math.floor((rel_b + 1e-5) / g_size))
            if cur and gid != cur_gid:
                runs.append(cur)
                cur = []
            cur.append(it)
            cur_gid = gid
        if cur:
            runs.append(cur)

        for run in runs:
            max_lvl = max(it[2] for it in run)
            for lvl in range(max_lvl):
                uy = base + 12.5 * z + lvl * 3.6 * z
                # 找出本层需要画线的连续子段（lvl=0 为整组贯通八分线，lvl=1 为连续十六分线等）
                i = 0
                n_r = len(run)
                while i < n_r:
                    if run[i][2] <= lvl:
                        i += 1
                        continue
                    j = i
                    while j + 1 < n_r and run[j + 1][2] > lvl:
                        j += 1
                    lx0 = run[i][0]
                    lx1 = max(run[j][1], run[j][0] + 9.0 * z)
                    c.create_line(lx0, uy, lx1, uy, fill=color, width=lw)
                    i = j + 1

    def _draw_staff_beamed_run(self, c: tk.Canvas,
                               run: list[dict],
                               top: int, base_step: int, ls: int,
                               stem_len: float, z: float,
                               ink_color: str = INK) -> None:
        """为五线谱同一拍内的八分/十六分/三十二分音符组绘制专业连杠（符杠 + 统一符干 + 附点半杠）。"""
        if len(run) < 2:
            return
        bot_y = top + 4 * ls
        w = max(4.2, 5.4 * z)
        all_steps = [st for item in run for st in item["steps"]]
        avg_step = sum(all_steps) / max(1, len(all_steps))
        up = avg_step < base_step + 4

        # 计算各音符干 X 与符头极值 Y
        xs: list[float] = []
        y_near: list[float] = []
        y_far: list[float] = []
        for item in run:
            sx = item["x"] + (w - 1 if up else -w + 1)
            ys = [bot_y - (s - base_step) * ls / 2 for s in item["steps"]]
            xs.append(sx)
            if up:
                y_near.append(min(ys))
                y_far.append(max(ys))
            else:
                y_near.append(max(ys))
                y_far.append(min(ys))

        # 符杠起止端 Y（温和斜率 <= 1.25 * ls，并确保组内每个音符干长 >= 2.5 * ls）
        min_stem = max(2.5 * ls, (stem_len - 0.5) * ls)
        y0 = y_near[0] - stem_len * ls if up else y_near[0] + stem_len * ls
        y1 = y_near[-1] - stem_len * ls if up else y_near[-1] + stem_len * ls
        max_slope = 1.25 * ls
        if abs(y1 - y0) > max_slope:
            mid = (y0 + y1) * 0.5
            half = max_slope * 0.5 * (1 if y1 > y0 else -1)
            y0, y1 = mid - half, mid + half

        span_x = max(1.0, xs[-1] - xs[0])
        def beam_y(px: float) -> float:
            return y0 + (y1 - y0) * ((px - xs[0]) / span_x)

        # 若中间音符顶穿符杠，整体平移符杠留出舒适干长
        if up:
            shift = min(0.0, *(y_near[k] - min_stem - beam_y(xs[k]) for k in range(len(run))))
            y0 += shift
            y1 += shift
        else:
            shift = max(0.0, *(y_near[k] + min_stem - beam_y(xs[k]) for k in range(len(run))))
            y0 += shift
            y1 += shift

        # 画每根符干连接到符杠
        stem_w = max(1, int(1.3 * z))
        for k in range(len(run)):
            by = beam_y(xs[k])
            c.create_line(xs[k], y_far[k], xs[k], by, fill=ink_color, width=stem_w)
            if up:
                run[k]["top_y"] = min(run[k]["top_y"], by - 2 * z)

        # 主符杠（八分杠）
        bw = max(2.5, 3.2 * z)
        c.create_line(xs[0], y0, xs[-1], y1, fill=ink_color, width=bw)

        # 次级符杠（十六分/三十二分连续杠 + 单独十六分短半杠，如附点八分+十六分 / 切分）
        max_flags = max(item["flags"] for item in run)
        step_off = 4.6 * z if up else -4.6 * z
        for lvl in range(1, max_flags):
            dy = lvl * step_off
            i = 0
            nr = len(run)
            while i < nr:
                if run[i]["flags"] <= lvl:
                    i += 1
                    continue
                j = i
                while j + 1 < nr and run[j + 1]["flags"] > lvl:
                    j += 1
                if j > i:
                    c.create_line(xs[i], beam_y(xs[i]) + dy, xs[j], beam_y(xs[j]) + dy,
                                  fill=ink_color, width=max(2.0, 2.6 * z))
                else:
                    # 单个十六分音符：朝组内邻音伸出短半杠
                    if i == 0:
                        stub_x = xs[i] + min(10.0 * z, (xs[i + 1] - xs[i]) * 0.45)
                    elif i == nr - 1:
                        stub_x = xs[i] - min(10.0 * z, (xs[i] - xs[i - 1]) * 0.45)
                    else:
                        # 中间位置：向距离更近的一侧（或向右）伸半杠
                        dl = xs[i] - xs[i - 1]
                        dr = xs[i + 1] - xs[i]
                        if dr <= dl:
                            stub_x = xs[i] + min(9.5 * z, dr * 0.45)
                        else:
                            stub_x = xs[i] - min(9.5 * z, dl * 0.45)
                    c.create_line(xs[i], beam_y(xs[i]) + dy, stub_x, beam_y(stub_x) + dy,
                                  fill=ink_color, width=max(2.0, 2.6 * z))
                i = j + 1

    def _hit(self, x0, y0, x1, y1, kind, payload) -> None:
        self.hits.append((x0, y0, x1, y1, kind, payload))

    # ------------------------------------------------------------ 专业音乐符号矢量绘制

    def _draw_barline(self, c: tk.Canvas, x: float, y0: float, y1: float,
                      style: str, z: float, default_color: str = LINE,
                      default_w: float = 1.0) -> None:
        """绘制标准小节线、反复记号（|:  :|  :||:）与双纵线（||）。"""
        mid = (y0 + y1) * 0.5
        dot_off = max(4.0 * z, (y1 - y0) * 0.16)
        r = max(1.6, 1.8 * z)
        if style == "|:":
            c.create_line(x, y0, x, y1, fill=INK, width=max(2.4, 2.8 * z))
            c.create_line(x + 4 * z, y0, x + 4 * z, y1, fill=INK, width=1.2)
            for dy in (-dot_off, dot_off):
                c.create_oval(x + 7.5 * z - r, mid + dy - r,
                              x + 7.5 * z + r, mid + dy + r, fill=INK, outline=INK)
        elif style == ":|":
            for dy in (-dot_off, dot_off):
                c.create_oval(x - 7.5 * z - r, mid + dy - r,
                              x - 7.5 * z + r, mid + dy + r, fill=INK, outline=INK)
            c.create_line(x - 4 * z, y0, x - 4 * z, y1, fill=INK, width=1.2)
            c.create_line(x, y0, x, y1, fill=INK, width=max(2.4, 2.8 * z))
        elif style == ":||:":
            for dy in (-dot_off, dot_off):
                c.create_oval(x - 7.5 * z - r, mid + dy - r,
                              x - 7.5 * z + r, mid + dy + r, fill=INK, outline=INK)
                c.create_oval(x + 7.5 * z - r, mid + dy - r,
                              x + 7.5 * z + r, mid + dy + r, fill=INK, outline=INK)
            c.create_line(x - 4 * z, y0, x - 4 * z, y1, fill=INK, width=1.1)
            c.create_line(x, y0, x, y1, fill=INK, width=max(2.4, 2.8 * z))
            c.create_line(x + 4 * z, y0, x + 4 * z, y1, fill=INK, width=1.1)
        elif style == "||":
            c.create_line(x - 3 * z, y0, x - 3 * z, y1, fill=INK, width=1.2)
            c.create_line(x, y0, x, y1, fill=INK, width=1.2)
        else:
            c.create_line(x, y0, x, y1, fill=default_color, width=default_w)

    def _draw_fermata(self, c: tk.Canvas, cx: float, y: float, z: float) -> None:
        """矢量自由延长号 𝄐（半圆拱 + 中心圆点）。"""
        w = 7.5 * z
        h = 6.0 * z
        pts = [cx - w, y, cx - w * 0.55, y - h, cx, y - h * 1.15,
               cx + w * 0.55, y - h, cx + w, y]
        c.create_line(*pts, fill=INK, width=max(1.3, 1.5 * z), smooth=True)
        r = max(1.5, 1.6 * z)
        c.create_oval(cx - r, y - h * 0.35 - r, cx + r, y - h * 0.35 + r,
                      fill=INK, outline=INK)

    def _draw_accent(self, c: tk.Canvas, cx: float, y: float, z: float) -> None:
        """矢量重音记号 >。"""
        w = 4.6 * z
        h = 2.8 * z
        c.create_line(cx - w, y - h, cx + w, y, cx - w, y + h,
                      fill="#b84a14", width=max(1.2, 1.4 * z))

    def _draw_staccato(self, c: tk.Canvas, cx: float, y: float, z: float) -> None:
        """矢量跳音/断奏记号 ▼。"""
        w = 2.6 * z
        h = 3.6 * z
        c.create_polygon(cx - w, y - h, cx + w, y - h, cx, y + 1.0 * z,
                         fill="#2c5f8a", outline="#2c5f8a")

    def _draw_dynamic(self, c: tk.Canvas, cx: float, y: float, dyn: str, z: float) -> None:
        """力度记号（pp / p / mp / mf / f / ff）。"""
        c.create_text(cx, y, anchor="center", text=dyn,
                      font=("Times New Roman", max(8, int(10 * z)), "bold italic"),
                      fill="#1f5a8a")

    def _draw_volta(self, c: tk.Canvas, bx: float, bw: float, y: float,
                    label: str, z: float) -> None:
        """房子记号（1. / 2. 反复跳越框）。"""
        x0, x1 = bx + 2 * z, bx + bw - 3 * z
        c.create_line(x0, y + 7 * z, x0, y, x1, y, fill=INK, width=1.1)
        c.create_text(x0 + 4 * z, y + 6 * z, anchor="w", text=label,
                      font=("Microsoft YaHei UI", max(7, int(8 * z)), "bold"), fill=INK)

    def _draw_slurs_and_tuplets(self, c: tk.Canvas,
                                anchors: list[tuple[object, float, float, int, float, float]],
                                z: float) -> None:
        """绘制连音线/圆滑线弧线（支持跨小节、跨行自动续弧）与三连音括号。

        anchors 每项: (note, cx, top_y, sys_idx, sys_x0, sys_x1)
        """
        stack: list[tuple[float, float, int, float, float]] = []
        lw = max(1.2, 1.35 * z)
        for note, cx, top_y, s_idx, sx0, sx1 in anchors:
            sc_s = int(getattr(note, "slur_start", 0) or 0)
            sc_e = int(getattr(note, "slur_end", 0) or 0)
            for _ in range(sc_s):
                stack.append((cx, top_y, s_idx, sx0, sx1))
            for _ in range(sc_e):
                if not stack:
                    break
                x0, y0, s0, s0_x0, s0_x1 = stack.pop()
                if s0 == s_idx:
                    if abs(cx - x0) < 2.0:
                        continue
                    ya = min(y0, top_y) - 3.5 * z
                    span = max(8.0, cx - x0)
                    lift = min(13.5 * z, max(5.5 * z, span * 0.14))
                    xm = (x0 + cx) * 0.5
                    pts = [x0 + 1.5 * z, ya,
                           x0 + span * 0.25, ya - lift * 0.88,
                           xm, ya - lift,
                           cx - span * 0.25, ya - lift * 0.88,
                           cx - 1.5 * z, ya]
                    c.create_line(*pts, fill=INK, width=lw, smooth=True)
                else:
                    # 跨行连音线：上行尾出弧 + 下行首入弧
                    r_end = min(s0_x1, x0 + 36 * z)
                    ya0 = y0 - 3.5 * z
                    c.create_line(x0 + 1.5 * z, ya0, (x0 + r_end) * 0.5, ya0 - 7 * z,
                                  r_end, ya0 - 4 * z, fill=INK, width=lw, smooth=True)
                    l_beg = max(sx0, cx - 32 * z)
                    ya1 = top_y - 3.5 * z
                    c.create_line(l_beg, ya1 - 4 * z, (l_beg + cx) * 0.5, ya1 - 7 * z,
                                  cx - 1.5 * z, ya1, fill=INK, width=lw, smooth=True)

        # 三连音 / 连音组括号（相邻 tuplet>0 音符自动分组）
        i = 0
        n_anc = len(anchors)
        while i < n_anc:
            tup = int(getattr(anchors[i][0], "tuplet", 0) or 0)
            if tup <= 1:
                i += 1
                continue
            s_idx = anchors[i][3]
            grp = [anchors[i]]
            j = i + 1
            while j < n_anc and len(grp) < tup:
                if int(getattr(anchors[j][0], "tuplet", 0) or 0) == tup and anchors[j][3] == s_idx:
                    grp.append(anchors[j])
                    j += 1
                else:
                    break
            if len(grp) >= 2:
                gx0 = grp[0][1] - 4 * z
                gx1 = grp[-1][1] + 4 * z
                gy = min(g[2] for g in grp) - 11 * z
                gm = (gx0 + gx1) * 0.5
                c.create_line(gx0, gy + 4 * z, gx0, gy, gm - 7 * z, gy, fill=CHORD, width=1.1)
                c.create_line(gm + 7 * z, gy, gx1, gy, gx1, gy + 4 * z, fill=CHORD, width=1.1)
                c.create_text(gm, gy, anchor="center", text=str(tup),
                              font=("Consolas", max(7, int(8.5 * z)), "bold"), fill=CHORD)
            i = j

    def _draw_tie_arcs(self, c: tk.Canvas,
                       tie_chains: dict[int, list[tuple[float, float, int, float, float]]],
                       z: float) -> None:
        """为跨小节延音线绘制标准同音连音弧 `⌒`（支持同行跨小节线与跨行续弧）。"""
        lw = max(1.2, 1.35 * z)
        for pts_list in tie_chains.values():
            if len(pts_list) < 2:
                continue
            for idx in range(len(pts_list) - 1):
                x0, y0, s0, s0_x0, s0_x1 = pts_list[idx]
                x1, y1, s1, s1_x0, s1_x1 = pts_list[idx + 1]
                if s0 == s1:
                    if x1 - x0 < 4.0:
                        continue
                    ya = min(y0, y1) - 2.5 * z
                    span = max(10.0, x1 - x0)
                    lift = min(13.0 * z, max(5.5 * z, span * 0.13))
                    xm = (x0 + x1) * 0.5
                    pts = [x0 + 2.0 * z, ya,
                           x0 + span * 0.25, ya - lift * 0.88,
                           xm, ya - lift,
                           x1 - span * 0.25, ya - lift * 0.88,
                           x1 - 2.0 * z, ya]
                    c.create_line(*pts, fill=INK, width=lw, smooth=True)
                else:
                    r_end = min(s0_x1, x0 + 38 * z)
                    ya0 = y0 - 2.5 * z
                    c.create_line(x0 + 2.0 * z, ya0, (x0 + r_end) * 0.5, ya0 - 7 * z,
                                  r_end, ya0 - 3.5 * z, fill=INK, width=lw, smooth=True)
                    l_beg = max(s1_x0, x1 - 34 * z)
                    ya1 = y1 - 2.5 * z
                    c.create_line(l_beg, ya1 - 3.5 * z, (l_beg + x1) * 0.5, ya1 - 7 * z,
                                  x1 - 2.0 * z, ya1, fill=INK, width=lw, smooth=True)

    def _bar_notes_with_ties(self, score, spans: list[tuple[float, float, tuple[int, int]]],
                             bars: int, is_lh: bool = False) -> list[list[tuple[object, float, float, bool]]]:
        """按小节整理音符并自动补齐跨小节延音续段：(原Note, 本小节起点, 本小节显示时值, 是否跨节续音)。"""
        buckets: list[list[tuple[object, float, float, bool]]] = [[] for _ in range(bars)]
        for n in sorted(score.notes, key=lambda m: (m.start, m.dur)):
            if is_lh and n.voice != "LH":
                continue
            if not is_lh and n.voice == "LH":
                continue
            b0 = jianpu.bar_index_of(spans, n.start)
            if not (0 <= b0 < bars):
                continue
            n_end = n.start + n.dur
            lo0, hi0, _ = spans[b0]
            seg0_dur = round(min(n.dur, max(0.125, hi0 - n.start)), 6)
            buckets[b0].append((n, n.start, seg0_dur, False))
            if n.pitches and n_end > hi0 + 1e-4:
                b = b0 + 1
                while b < bars:
                    lo_b, hi_b, _ = spans[b]
                    if n_end <= lo_b + 1e-4:
                        break
                    seg_b = round(min(hi_b - lo_b, n_end - lo_b), 6)
                    if seg_b >= 0.125:
                        buckets[b].append((n, lo_b, seg_b, True))
                    b += 1
        for b in range(bars):
            buckets[b].sort(key=lambda it: (it[1], 0 if it[3] else 1))
        return buckets

    # ------------------------------------------------------------ 公共小件

    def _brace(self, x: float, y0: float, y1: float) -> None:
        mid = (y0 + y1) / 2
        pts = [x + 7, y0, x + 2, y0 + 4, x + 2, y0 + 12, x - 1, mid - 9,
               x - 4, mid - 2, x - 1, mid, x - 4, mid + 2, x - 1, mid + 9,
               x + 2, y1 - 12, x + 2, y1 - 4, x + 7, y1]
        self.canvas.create_line(*pts, fill=INK, width=1.4, smooth=True)

    def _tempo_mark(self, x: float, y: float, tempo: int, z: float, font) -> None:
        c = self.canvas
        o = c.create_oval(x, y - 4 * z, x + 7 * z, y + 2 * z, fill=INK, outline=INK)
        c.create_line(x + 7 * z, y - 4 * z, x + 7 * z, y - 14 * z,
                      fill=INK, width=max(1, int(1.4 * z)))
        t = c.create_text(x + 12 * z, y - 1, anchor="w", text=f"= {tempo}",
                          font=font, fill="#4a5560")
        bb1, bb2 = c.bbox(o), c.bbox(t)
        if bb1 and bb2:
            self._hit(min(bb1[0], bb2[0]) - 3, min(bb1[1], bb2[1]) - 6,
                      max(bb1[2], bb2[2]) + 4, max(bb1[3], bb2[3]) + 3, "tempo", tempo)

    def _draw_treble_clef(self, c: tk.Canvas, x: float, top: float, ls: float) -> None:
        """矢量高音谱号（G 谱号），在所有 Windows 字体和缩放下都清晰锐利。"""
        # G4 在第 2 线（自下而上）= top + 3 * ls
        gy = top + 3.0 * ls
        w = max(1.4, ls * 0.20)
        # 中心螺旋绕第 2 线
        pts = [
            x + 1.05 * ls, gy + 0.35 * ls,
            x + 0.45 * ls, gy + 0.50 * ls,
            x + 0.15 * ls, gy - 0.15 * ls,
            x + 0.65 * ls, gy - 0.70 * ls,
            x + 1.35 * ls, gy - 0.25 * ls,
            x + 1.35 * ls, gy + 0.60 * ls,
            x + 0.55 * ls, gy + 0.95 * ls,
            x - 0.05 * ls, gy + 0.30 * ls,
            x + 0.05 * ls, gy - 0.75 * ls,
            x + 0.95 * ls, top + 0.40 * ls,
            x + 1.10 * ls, top - 0.65 * ls,
            x + 0.75 * ls, top - 1.15 * ls,
            x + 0.52 * ls, top - 0.40 * ls,
            x + 0.72 * ls, top + 4.70 * ls,
            x + 0.45 * ls, top + 5.15 * ls,
            x + 0.15 * ls, top + 4.95 * ls,
        ]
        c.create_line(*pts, fill=INK, width=w, smooth=True)
        # 底部小圆点
        r = max(1.6, ls * 0.22)
        c.create_oval(x + 0.15 * ls - r, top + 4.90 * ls - r,
                      x + 0.15 * ls + r, top + 4.90 * ls + r,
                      fill=INK, outline=INK)

    def _draw_bass_clef(self, c: tk.Canvas, x: float, top: float, ls: float) -> None:
        """矢量低音谱号（F 谱号），两点夹住第 4 线（F3）。"""
        fy = top + 1.0 * ls
        w = max(1.6, ls * 0.24)
        # 起始实心圆点在第 4 线上
        r0 = max(2.2, ls * 0.30)
        c.create_oval(x + 0.10 * ls, fy - r0, x + 0.10 * ls + 2 * r0, fy + r0,
                      fill=INK, outline=INK)
        pts = [
            x + 0.25 * ls, fy,
            x + 0.30 * ls, top + 0.15 * ls,
            x + 0.95 * ls, top + 0.05 * ls,
            x + 1.30 * ls, top + 0.85 * ls,
            x + 1.15 * ls, top + 2.00 * ls,
            x + 0.55 * ls, top + 2.95 * ls,
            x + 0.05 * ls, top + 3.45 * ls,
        ]
        c.create_line(*pts, fill=INK, width=w, smooth=True)
        # 右侧两点（第 3 间与第 4 间）
        rd = max(1.5, ls * 0.19)
        dx = x + 1.62 * ls
        for dy in (top + 0.50 * ls, top + 1.50 * ls):
            c.create_oval(dx - rd, dy - rd, dx + rd, dy + rd, fill=INK, outline=INK)

    def _chord_at(self, c: tk.Canvas, x: float, y: float, text: str, font,
                  bar: int, last_bb):
        """画一个和弦名；和上一个重叠时上移半行。"""
        tid = c.create_text(x, y, anchor="w", text=text, font=font, fill=CHORD)
        bb = c.bbox(tid)
        if bb is None:
            return last_bb
        if (last_bb and bb[0] < last_bb[2] + 4
                and abs(bb[1] - last_bb[1]) < 12 * self.zoom):
            c.move(tid, 0, -14 * self.zoom)
            bb = c.bbox(tid)
        if bb:
            self._hit(bb[0] - 2, bb[1] - 2, bb[2] + 4, bb[3] + 2, "chord", bar)
        return bb

    def _chord_spans(self, bar_chords, bar_len: float):
        chs = list(bar_chords or [])
        if not chs:
            return []
        step = bar_len / len(chs)
        return [(i * step, step, ch) for i, ch in enumerate(chs)]

    def _bass_pitch(self, chord, score) -> int:
        """简谱伴奏行根音：跟随和弦与整体左手八度偏移。"""
        v = chord_voicing(chord, getattr(score, "lh_shift", 0))
        return v[0] if v else 48

    def _bar_notes_map(self, score, spans: list[tuple[float, float, tuple[int, int]]],
                       bars: int, is_lh: bool = False) -> list[list]:
        buckets: list[list] = [[] for _ in range(bars)]
        for n in sorted(score.notes, key=lambda m: (m.start, m.dur)):
            if is_lh and n.voice != "LH":
                continue
            if not is_lh and n.voice == "LH":
                continue
            b = jianpu.bar_index_of(spans, n.start)
            if 0 <= b < bars:
                buckets[b].append(n)
        return buckets

    def _bucket_notes(self, notes: list | None,
                      spans: list[tuple[float, float, tuple[int, int]]],
                      bars: int) -> list[list]:
        buckets: list[list] = [[] for _ in range(bars)]
        if not notes:
            return buckets
        for n in sorted(notes, key=lambda m: (m.start, m.dur)):
            b = jianpu.bar_index_of(spans, n.start)
            if 0 <= b < bars:
                buckets[b].append(n)
        return buckets

    def _pack_systems(self, bar_notes: list[list], avail_w: float, z: float,
                      is_staff: bool = False,
                      lh_notes: list[list] | None = None,
                      has_lyrics: bool = False) -> list[list[tuple[int, float]]]:
        """自适应折行 + 按小节左右手最大密度与歌词字宽分配宽度，彻底杜绝重叠。"""
        min_ws: list[float] = []
        for idx, notes in enumerate(bar_notes):
            lh_bar = lh_notes[idx] if (lh_notes and idx < len(lh_notes)) else []
            bar_has_lyr = has_lyrics and any(bool(getattr(n, "lyrics", None)) for n in notes)
            if is_staff:
                units = max(4, len(notes), len(lh_bar))
                unit_px = 31.0 if bar_has_lyr else 25.0
            else:
                def _jp_units(lst):
                    u = 0
                    for n in lst:
                        dashes = (int(round(n.dur)) - 1) if (n.dur >= 2.0 - 1e-5 and abs(n.dur - round(n.dur)) < 1e-5) else 0
                        chord_extra = max(0, len(n.pitches) - 1) * 0.9
                        u += 1 + max(0, dashes) + chord_extra
                    return u
                units = max(4.0, _jp_units(notes), _jp_units(lh_bar))
                unit_px = 30.0 if bar_has_lyr else 24.0
            mw = max(128.0 * z, (units * unit_px + 28.0) * z)
            min_ws.append(mw)

        systems: list[list[tuple[int, float]]] = []
        cur: list[tuple[int, float]] = []
        cur_w = 0.0
        for b, mw in enumerate(min_ws):
            if cur and (len(cur) >= 4 or cur_w + mw > avail_w):
                # 把本行按最小宽度权重撑满 avail_w
                tot = sum(w for _, w in cur) or 1.0
                systems.append([(bi, avail_w * w / tot) for bi, w in cur])
                cur = []
                cur_w = 0.0
            cur.append((b, mw))
            cur_w += mw
        if cur:
            tot = sum(w for _, w in cur) or 1.0
            systems.append([(bi, avail_w * w / tot) for bi, w in cur])
        return systems

    def _layout_bar_notes(self, notes: list, bar_start: float, bar_len: float,
                          nx0: float, nx1: float, z: float) -> list[tuple[object, float]]:
        """计算小节内每个音符的水平坐标：兼顾拍位比例与最小防重叠间距。"""
        if not notes:
            return []
        span = max(20.0, nx1 - nx0)
        xs = [nx0 + ((n.start - bar_start) / max(bar_len, 1e-9)) * span for n in notes]
        # 计算最小安全间距（若音符特别多则等比微缩，绝不超出小节右界）
        min_gap = min(20.0 * z, (span - 8.0 * z) / max(1, len(notes)))
        for i in range(1, len(xs)):
            if xs[i] < xs[i - 1] + min_gap:
                xs[i] = xs[i - 1] + min_gap
        # 若最右音符挤过 nx1，整体柔和回压
        overflow = xs[-1] - (nx1 - 6.0 * z)
        if overflow > 0 and len(xs) > 1:
            span_used = max(1.0, xs[-1] - xs[0])
            target_span = max(1.0, (nx1 - 6.0 * z) - xs[0])
            ratio = target_span / span_used
            xs = [xs[0] + (x - xs[0]) * ratio for x in xs]
        return list(zip(notes, xs))

    def _draw_note_lyrics(self, c: tk.Canvas, note, cx: float, lyric_y0: float,
                          verses: list[int], selected, active_verse: int, z: float,
                          max_slot_w: float = 0.0,
                          sys_idx: int = 0, bar_idx: int = 0,
                          sel_target: str = "note") -> None:
        """在单个旋律音符正下方绘制多段对齐歌词，并注册可点击/双击/右键编辑热区与键盘导航节点。"""
        if not verses or not getattr(note, "pitches", None):
            return
        # 密集小节自动微缩字号，彻底防止相邻汉字横向遮挡
        base_pt = 9.2 * z
        if max_slot_w > 0 and max_slot_w < 22.0 * z:
            base_pt = max(6.8, base_pt * (max_slot_w / (22.0 * z)))
        font_lyr = ("Microsoft YaHei UI", max(7, int(round(base_pt))))
        font_lyr_b = ("Microsoft YaHei UI", max(7, int(round(base_pt))), "bold")
        lyr_map = getattr(note, "lyrics", None) or {}
        row_step = 18.0 * z
        half_w = min(8.0 * z, max(4.5 * z, (max_slot_w * 0.44) if max_slot_w > 0 else 8.0 * z))
        for vi, v in enumerate(verses):
            ly = lyric_y0 + vi * row_step
            syl = (lyr_map.get(v) or "").strip()
            is_sel = (selected is note and v == active_verse)
            is_lyr_focus = is_sel and (sel_target == "lyric")
            self._add_nav("lyric", (note, v), cx, ly, sys_idx, ("lyric", v), bar_idx)
            if syl:
                tid = c.create_text(
                    cx, ly, anchor="center", text=syl,
                    font=font_lyr_b if is_sel else font_lyr,
                    fill="#0d47a1" if is_lyr_focus else ("#1b5e3b" if is_sel else "#2c3640"),
                )
                bb = c.bbox(tid)
                if bb:
                    self._lyric_boxes[(id(note), int(v))] = (float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3]))
                    if is_sel:
                        pill = c.create_rectangle(
                            bb[0] - 2.5, bb[1] - 1.5, bb[2] + 2.5, bb[3] + 1.5,
                            fill="#dceeff" if is_lyr_focus else LYRIC_SEL_BG,
                            outline=LYRIC_SEL_OUTLINE if is_lyr_focus else ACCENT,
                            width=2.0 if is_lyr_focus else 1.3,
                        )
                        c.tag_lower(pill, tid)
                    hx0 = max(bb[0] - 1, cx - half_w) if max_slot_w > 0 else (bb[0] - 2)
                    hx1 = min(bb[2] + 1, cx + half_w) if max_slot_w > 0 else (bb[2] + 2)
                    if hx1 <= hx0 + 2:
                        hx0, hx1 = bb[0], bb[2]
                    self._hit(hx0, bb[1] - 1, hx1, bb[3] + 1, "lyric", (note, v))
            else:
                self._lyric_boxes[(id(note), int(v))] = (cx - 6 * z, ly - 6 * z, cx + 6 * z, ly + 6 * z)
                if is_sel:
                    c.create_rectangle(
                        cx - 6.5 * z, ly - 6.5 * z, cx + 6.5 * z, ly + 6.5 * z,
                        fill="#e3f2fd" if is_lyr_focus else "#f0f9f4",
                        outline=LYRIC_SEL_OUTLINE if is_lyr_focus else ACCENT,
                        dash=() if is_lyr_focus else (2, 2),
                        width=1.8 if is_lyr_focus else 1.0,
                    )
                    c.create_text(cx, ly, anchor="center", text="·",
                                  font=font_lyr, fill=LYRIC_SEL_OUTLINE if is_lyr_focus else ACCENT)
                self._hit(cx - half_w, ly - 6.5 * z, cx + half_w, ly + 6.5 * z, "lyric", (note, v))

    # ------------------------------------------------------------ 简谱

    def _draw_jianpu(self, score, harmony,
                     spans: list[tuple[float, float, tuple[int, int]]], bars: int,
                     width: int, selected, selected_bar: int | None,
                     selected_lh: tuple[int, int] | None = None,
                     auto_lh_notes: list | None = None,
                     pure_melody: bool = False,
                     active_verse: int = 1,
                     sel_target: str = "note") -> None:
        c = self.canvas
        z = self.zoom
        ml, mr = 48, 16
        custom_lh = set() if pure_melody else _custom_lh_bars(score, spans)
        has_bass = (not pure_melody) and (bool(harmony) or bool(custom_lh) or bool(auto_lh_notes))
        bar_styles = getattr(score, "bar_styles", {}) or {}
        endings = getattr(score, "endings", {}) or {}
        verses = jianpu.verse_numbers(score)
        n_verses = len(verses)
        lyric_h = int(18.0 * z * n_verses + (14 * z if n_verses else 0))
        font_title = ("Microsoft YaHei UI", max(11, int(14 * z)), "bold")
        font_head = ("Microsoft YaHei UI", max(9, int(11 * z)))
        font_small = ("Microsoft YaHei UI", max(7, int(8 * z)))
        font_chord = ("Microsoft YaHei UI", max(8, int(10 * z)), "bold")
        font_num = ("Consolas", max(10, int(14 * z)), "bold")
        font_lh_num = ("Consolas", max(9, int(11.5 * z)), "bold")

        # 可点击标题、调号、拍号、速度
        t_id = c.create_text(width * 0.5, 16 * z, anchor="center", fill=INK,
                             font=font_title, text=score.title or "未命名")
        tbb = c.bbox(t_id)
        if tbb:
            self._hit(tbb[0] - 6, tbb[1] - 3, tbb[2] + 6, tbb[3] + 3, "title", score.title)

        hy = int(38 * z)
        k_id = c.create_text(ml, hy, anchor="w", fill="#2c5f8a", font=font_head,
                             text=f"1 = {score.key}")
        kbb = c.bbox(k_id)
        if kbb:
            self._hit(kbb[0] - 4, kbb[1] - 3, kbb[2] + 4, kbb[3] + 3, "key", score.key)

        mx = (kbb[2] + 18 * z) if kbb else (ml + 78 * z)
        m_id = c.create_text(mx, hy, anchor="w", fill="#2c5f8a", font=font_head,
                             text=f"{score.meter[0]}/{score.meter[1]}")
        mbb = c.bbox(m_id)
        if mbb:
            self._hit(mbb[0] - 4, mbb[1] - 3, mbb[2] + 4, mbb[3] + 3, "meter", score.meter)

        tx = (mbb[2] + 22 * z) if mbb else (ml + 168 * z)
        self._tempo_mark(tx, hy + 4 * z, score.tempo, z, font_head)

        chord_h = int(20 * z) if pure_melody else int(24 * z)
        row_gap = (int(98 * z) + lyric_h) if has_bass else (int(34 * z) + lyric_h)
        top = int(58 * z)
        sys_h = chord_h + row_gap + int(50 * z)
        bar_notes = self._bar_notes_map(score, spans, bars, is_lh=False)
        bar_mel_segs = self._bar_notes_with_ties(score, spans, bars, is_lh=False)
        lh_notes = self._bar_notes_map(score, spans, bars, is_lh=True) if has_bass else [[] for _ in range(bars)]
        auto_lh_by_bar = self._bucket_notes(auto_lh_notes, spans, bars) if has_bass else [[] for _ in range(bars)]
        eff_lh = [lh_notes[b] if b in custom_lh else auto_lh_by_bar[b] for b in range(bars)] if has_bass else None
        # 小节时值检测统一用「按小节线裁剪后的真实占用拍数」，跨小节延音不再重复计入起始小节
        rh_fill = bar_fill_beats(score, spans, bars, is_lh=False)
        lh_fill = bar_fill_beats(score, spans, bars, is_lh=True) if has_bass else [0.0] * bars
        systems = self._pack_systems(bar_notes, max(260.0, width - ml - mr), z,
                                     is_staff=False, lh_notes=eff_lh, has_lyrics=bool(verses))

        mel_anchors: list[tuple[object, float, float, int, float, float]] = []
        tie_chains: dict[int, list[tuple[float, float, int, float, float]]] = {}
        total_rh_notes = sum(len(bn) for bn in bar_notes)

        for s, sys_bars in enumerate(systems):
            b0 = sys_bars[0][0]
            ytop = top + s * (sys_h + (30 * z if pure_melody else 40 * z))
            mel_base = ytop + chord_h + 34 * z
            lyric_y0 = mel_base + 40 * z
            bass_base = mel_base + row_gap
            ybot = (bass_base + 24 * z) if has_bass else (mel_base + 38 * z + lyric_h)
            sys_x0 = float(ml)
            sys_x1 = float(ml) + sum(bw for _, bw in sys_bars)

            c.create_text(ml - 12, ytop + 9 * z, anchor="e", text=f"({b0 + 1})",
                          font=font_small, fill=GRAY)
            if has_bass:
                self._brace(ml - 14, mel_base - 24 * z, ybot - 4 * z)
            if n_verses >= 2:
                sys_has_v = {
                    v: any(bool((getattr(n, "lyrics", None) or {}).get(v))
                           for b_idx, _ in sys_bars for n in bar_notes[b_idx])
                    for v in verses
                }
                for vi, v in enumerate(verses):
                    if sys_has_v.get(v):
                        c.create_text(
                            ml - 18 if has_bass else ml - 8,
                            lyric_y0 + vi * 18.0 * z,
                            anchor="e", text=f"{v}.", font=font_small, fill=GRAY,
                        )

            last_bb = None
            bx = float(ml)
            for i, (b, bw) in enumerate(sys_bars):
                b_lo, b_hi, bm = spans[b] if b < len(spans) else (b * 4.0, (b + 1) * 4.0, score.meter)
                bar_len = max(0.25, b_hi - b_lo)
                prev_m = spans[b - 1][2] if b > 0 and b - 1 < len(spans) else score.meter
                meter_changed = (b > 0 and bm != prev_m)
                left_style = bar_styles.get(b, "|")
                m_pad = (24 * z if meter_changed else 0.0) + (8 * z if left_style in ("|:", ":||:") else 0.0)

                b_notes = bar_notes[b]
                expected_bl = bm[0] * 4.0 / max(bm[1], 1)
                rh_dur_sum = rh_fill[b] if b < len(rh_fill) else 0.0
                lh_dur_sum = (lh_fill[b] if (has_bass and b in custom_lh and b < len(lh_fill)) else 0.0)
                actual_disp = max(round(bar_len, 4), rh_dur_sum)
                is_overflow = (actual_disp > expected_bl + 0.04) or (has_bass and b in custom_lh and lh_dur_sum > expected_bl + 0.04)
                is_underflow = (not is_overflow) and (b < bars - 1) and bool(b_notes) and (bar_len < expected_bl - 0.05)

                if is_overflow:
                    c.create_rectangle(
                        bx + 1, ytop, bx + bw - 1, ybot - 2,
                        fill=OVERFLOW_SEL_BG if (selected_bar is not None and b == selected_bar) else OVERFLOW_BG,
                        outline=OVERFLOW_BORDER, width=2.2,
                    )
                elif selected_bar is not None and b == selected_bar:
                    c.create_rectangle(bx + 1, ytop, bx + bw - 1, ybot - 2,
                                       fill=SEL_BAR_BG, outline="")
                elif is_underflow:
                    c.create_rectangle(bx + 1, ytop, bx + bw - 1, ybot - 2,
                                       fill=UNDERFLOW_BG, outline="")
                self.bar_boxes.append((bx, ytop, bx + bw, ybot))
                self.bar_lh_y.append((mel_base + bass_base) * 0.5 if has_bass else ybot + 10)
                nx0, nx1 = bx + 12 * z + m_pad, bx + bw - 10 * z
                self.bar_note_x.append((nx0, nx1))
                step_px = max(8.0, (nx1 - nx0) / max(bar_len, 1e-9))

                # 每小节右上角小节号 / 超拍爆红徽标 / 缺拍提示
                if is_overflow:
                    ov_val = max(actual_disp, lh_dur_sum)
                    lbl_txt = f"⚠{b + 1} 超拍 {ov_val:g}/{expected_bl:g}"
                    tid_ov = c.create_text(
                        bx + bw - 4 * z, ytop + 8 * z, anchor="e",
                        text=lbl_txt,
                        font=("Microsoft YaHei UI", max(7, int(7.8 * z)), "bold"),
                        fill=OVERFLOW_TEXT,
                    )
                    obb = c.bbox(tid_ov)
                    if obb:
                        pill_ov = c.create_rectangle(
                            obb[0] - 2, obb[1] - 1, obb[2] + 2, obb[3] + 1,
                            fill="#ffdad6", outline=OVERFLOW_BORDER, width=1.0,
                        )
                        c.tag_lower(pill_ov, tid_ov)
                elif is_underflow:
                    lbl_txt = f"{b + 1}(缺 {bar_len:g}/{expected_bl:g})"
                    c.create_text(bx + bw - 5 * z, ytop + 8 * z, anchor="e",
                                  text=lbl_txt, font=("Microsoft YaHei UI", max(7, int(7.5 * z)), "bold"),
                                  fill=UNDERFLOW_TEXT)
                elif i > 0:
                    c.create_text(bx + bw - 5 * z, ytop + 8 * z, anchor="e",
                                  text=f"{b + 1}", font=("Microsoft YaHei UI", max(7, int(7.5 * z))),
                                  fill="#b4bcc4")

                # 反复跳越房子记号 [1. / [2.
                if b in endings:
                    self._draw_volta(c, bx, bw, ytop + 2 * z, endings[b], z)

                # 左小节线（含反复记号 |: / :| / :||: / ||，可点击/右键编辑）
                bl_y0, bl_y1 = mel_base - 26 * z, ybot - 4 * z
                self._draw_barline(c, bx, bl_y0, bl_y1, left_style, z, default_color=LINE, default_w=1.0)
                if b > 0:
                    self._hit(bx - 5, ytop + 4, bx + 5, ybot - 4, "barline", b)
                if i == len(sys_bars) - 1:
                    end_style = bar_styles.get(b + 1, "")
                    if end_style in (":|", ":||:", "||"):
                        self._draw_barline(c, bx + bw, bl_y0, bl_y1, end_style, z, default_color=INK, default_w=1.3)
                    elif b == bars - 1:
                        c.create_line(bx + bw - 4, bl_y0, bx + bw - 4, bl_y1, fill=INK, width=1.2)
                        c.create_line(bx + bw, bl_y0, bx + bw, bl_y1, fill=INK, width=2.8)
                    else:
                        c.create_line(bx + bw, bl_y0, bx + bw, bl_y1, fill=INK, width=1.3)

                # 曲中变拍号标记
                if meter_changed:
                    mx_off = 12 * z + (8 * z if left_style in ("|:", ":||:") else 0.0)
                    mt_id = c.create_text(bx + mx_off, mel_base - 2 * z, anchor="center",
                                          text=f"{bm[0]}\n{bm[1]}",
                                          font=("Consolas", max(8, int(9 * z)), "bold"),
                                          fill=CHORD, justify="center")
                    mbb2 = c.bbox(mt_id)
                    if mbb2:
                        self._hit(mbb2[0] - 2, mbb2[1] - 2, mbb2[2] + 2, mbb2[3] + 2,
                                  "bar_meter", b)

                # 和弦行（纯原谱模式下隐藏）
                ch_spans = [] if pure_melody else self._chord_spans(
                    harmony[b] if harmony and b < len(harmony) else [], bar_len)
                for beat0, _dur, ch in ch_spans:
                    cx = nx0 + beat0 * step_px
                    last_bb = self._chord_at(c, cx, ytop + 10 * z, ch.name,
                                             font_chord, b, last_bb)

                # 空白手打提示
                if pure_melody and b == 0 and total_rh_notes == 0:
                    c.create_text((nx0 + nx1) * 0.5, mel_base, anchor="center",
                                  text="按键盘 1-7 / 0 或下方按钮手打录入简谱音符",
                                  font=("Microsoft YaHei UI", max(8, int(9.5 * z))),
                                  fill="#9aa2ab")

                # 旋律行（右手，防重叠布局 + 成组连线节奏型 + 跨小节延音线 + 专业符号）
                bar_right = bx + bw - 6 * z
                segs_b = bar_mel_segs[b]
                # 构造轻量显示代理，使跨小节延音续段在目标小节正常画出并连出延音弧 `⌒`
                disp_notes = []
                disp_orig: dict[int, tuple[object, bool]] = {}
                for orig_n, seg_s, seg_d, is_cont in segs_b:
                    if not is_cont and abs(seg_d - orig_n.dur) < 1e-5:
                        disp_notes.append(orig_n)
                        disp_orig[id(orig_n)] = (orig_n, False)
                    else:
                        proxy = jianpu.Note(
                            seg_s, seg_d, list(orig_n.pitches), orig_n.voice,
                            slur_start=0 if is_cont else orig_n.slur_start,
                            slur_end=orig_n.slur_end if is_cont else 0,
                            fermata=orig_n.fermata if (not is_cont or seg_s + seg_d >= orig_n.start + orig_n.dur - 1e-4) else False,
                            staccato=False if is_cont else orig_n.staccato,
                            accent=False if is_cont else orig_n.accent,
                            tuplet=orig_n.tuplet,
                            grace=[] if is_cont else list(orig_n.grace),
                            dynamic="" if is_cont else orig_n.dynamic,
                            lyrics={} if is_cont else dict(orig_n.lyrics),
                        )
                        disp_notes.append(proxy)
                        disp_orig[id(proxy)] = (orig_n, is_cont)
                laid = self._layout_bar_notes(disp_notes, b_lo, bar_len, nx0, nx1, z)
                mel_ul_items: list[tuple[float, float, int, float]] = []
                for ni, (dnote, x) in enumerate(laid):
                    orig_n, is_cont = disp_orig[id(dnote)]
                    nxt_x = laid[ni + 1][1] - 4 * z if ni + 1 < len(laid) else bar_right
                    anc = self._jianpu_note(
                        c, x, mel_base, dnote, score, step_px,
                        min(bar_right, nxt_x), font_num,
                        None if sel_target == "lyric" else selected,
                        hit_kind="note", hit_payload=orig_n,
                        is_selected=(selected is orig_n and sel_target != "lyric"),
                        draw_ul=False,
                    )
                    if anc is not None:
                        if not is_cont:
                            mel_anchors.append((orig_n, anc[0], anc[1], s, sys_x0, sys_x1))
                            self._add_nav("note", orig_n, anc[0], mel_base, s, ("rh", 0), b)
                        if is_cont or (orig_n.pitches and orig_n.start + orig_n.dur > b_hi + 1e-4):
                            tie_chains.setdefault(id(orig_n), []).append((anc[0], anc[1], s, sys_x0, sys_x1))
                        mel_ul_items.append((anc[2], anc[3], anc[4], max(0.0, dnote.start - b_lo)))
                        if verses and not is_cont:
                            slot_w = min(
                                (laid[ni + 1][1] - x) if ni + 1 < len(laid) else (bar_right - x),
                                (x - laid[ni - 1][1]) if ni > 0 else 999.0,
                            )
                            self._draw_note_lyrics(
                                c, orig_n, anc[0], lyric_y0, verses, selected, active_verse, z,
                                max_slot_w=slot_w, sys_idx=s, bar_idx=b, sel_target=sel_target,
                            )
                self._draw_jianpu_beams(c, mel_ul_items, mel_base, bm, z, color=INK)

                # 伴奏行（纯原谱模式下隐藏；同拍成组连线 + 纵向堆叠真实和弦！）
                if has_bass:
                    lh_ul_items: list[tuple[float, float, int, float]] = []
                    if b in custom_lh:
                        lh_laid = self._layout_bar_notes(lh_notes[b], b_lo, bar_len, nx0, nx1, z)
                        for ni, (note, x) in enumerate(lh_laid):
                            nxt_x = lh_laid[ni + 1][1] - 3 * z if ni + 1 < len(lh_laid) else bar_right
                            f_use = font_lh_num if len(note.pitches) > 1 else font_num
                            anc = self._jianpu_note(c, x, bass_base, note, score, step_px,
                                                    min(bar_right, nxt_x), f_use, selected,
                                                    ink_color="#2c5f8a", draw_ul=False)
                            if anc is not None:
                                lh_ul_items.append((anc[2], anc[3], anc[4], max(0.0, note.start - b_lo)))
                                self._add_nav("note", note, anc[0], bass_base, s, ("lh", 0), b)
                        self._draw_jianpu_beams(c, lh_ul_items, bass_base, bm, z, color="#2c5f8a")
                    elif auto_lh_by_bar[b]:
                        alh_laid = self._layout_bar_notes(auto_lh_by_bar[b], b_lo, bar_len, nx0, nx1, z)
                        for si, (anote, x) in enumerate(alh_laid):
                            nxt_x = alh_laid[si + 1][1] - 3 * z if si + 1 < len(alh_laid) else bar_right
                            f_use = font_lh_num if len(anote.pitches) > 1 else font_num
                            pl = (b, si, round(anote.start - b_lo, 6), anote.dur, list(anote.pitches))
                            anc = self._jianpu_note(
                                c, x, bass_base, anote, score, step_px,
                                min(bar_right, nxt_x), f_use, selected=None,
                                ink_color="#34495e",
                                hit_kind="lh_auto",
                                hit_payload=pl,
                                is_selected=(selected_lh == (b, si)),
                                draw_ul=False,
                            )
                            if anc is not None:
                                lh_ul_items.append((anc[2], anc[3], anc[4], max(0.0, anote.start - b_lo)))
                                self._lh_auto_boxes[(b, si)] = (bass_base - 18 * z, bass_base + 18 * z)
                                self._add_nav("lh_auto", pl, anc[0], bass_base, s, ("lh", 0), b)
                        self._draw_jianpu_beams(c, lh_ul_items, bass_base, bm, z, color="#34495e")
                    else:
                        lh_shift = int(getattr(score, "lh_shift", 0) or 0)
                        for si, (beat0, dur, ch) in enumerate(ch_spans):
                            x = nx0 + beat0 * step_px
                            voicing = chord_voicing(ch, lh_shift)
                            pl = (b, si, beat0, dur, voicing)
                            self._jianpu_bass(
                                c, x, bass_base, voicing[0], dur, score, step_px,
                                bar_right, font_num, z,
                                lh_payload=pl,
                                is_selected=(selected_lh == (b, si)),
                            )
                            self._lh_auto_boxes[(b, si)] = (bass_base - 18 * z, bass_base + 18 * z)
                            self._add_nav("lh_auto", pl, x + 6 * z, bass_base, s, ("lh", 0), b)
                bx += bw

        # 全曲连音线、跨小节延音弧与三连音括号（支持跨小节与跨行）
        if mel_anchors:
            self._draw_slurs_and_tuplets(c, mel_anchors, z)
        if tie_chains:
            self._draw_tie_arcs(c, tie_chains, z)

    def _draw_octave_dots(self, c: tk.Canvas, cx: float, base: float,
                          shift: int, n_underlines: int, z: float) -> None:
        r = 1.6 * z
        for i in range(max(0, shift)):
            cy = base - 16 * z - i * 6 * z
            c.create_oval(cx - r, cy - r, cx + r, cy + r, fill=INK, outline=INK)
        low_start = base + 12 * z + n_underlines * 3.5 * z + 3.5 * z
        for i in range(max(0, -shift)):
            cy = low_start + i * 6 * z
            c.create_oval(cx - r, cy - r, cx + r, cy + r, fill=INK, outline=INK)

    def _jianpu_note(self, c: tk.Canvas, x: float, base: float, note, score,
                     step_px: float, bar_right: float, font_num, selected,
                     ink_color: str = INK,
                     hit_kind: str = "note", hit_payload=None,
                     is_selected: bool = False,
                     draw_ul: bool = True) -> tuple[float, float, float, float, int] | None:
        z = self.zoom
        n_ul = _underlines(note.dur)
        is_lh = (note.voice == "LH" or hit_kind == "lh_auto")
        pill_fill = "#dcebf7" if is_lh else "#dcf4e6"
        pill_out = CHORD if is_lh else ACCENT
        sel_now = is_selected or (selected is note)
        h_payload = hit_payload if hit_payload is not None else note

        # 倚音（上标小字 + 细短连弧）
        grace = getattr(note, "grace", None) or []
        if grace and not is_lh:
            g_font = ("Consolas", max(7, int(8.5 * z)), "bold")
            g_str = "".join(_parse_tok_parts(jianpu.midi_to_token(gp, score.key, score.octave))[1]
                            for gp in grace[:3])
            gx = x - max(7.0 * z, len(g_str) * 5.5 * z)
            gy = base - 7.5 * z
            gid = c.create_text(gx, gy, anchor="w", text=g_str, font=g_font, fill="#4a5560")
            gbb = c.bbox(gid)
            if gbb:
                c.create_line(gbb[0], gbb[3] + 0.5, gbb[2], gbb[3] + 0.5, fill="#4a5560", width=1.0)
                c.create_line(gbb[2], gbb[3], (gbb[2] + x) * 0.5, base - 1.5 * z, x + 1 * z, base - 4 * z,
                              fill="#4a5560", width=1.0, smooth=True)

        if not note.pitches:
            tid = c.create_text(x, base, anchor="w", text="0", font=font_num,
                                fill="#9aa2ab")
            bb = c.bbox(tid)
            if bb:
                if hit_kind == "note":
                    self._note_boxes[id(note)] = (bb[1], bb[3])
                self._hit(bb[0] - 4, bb[1] - 4, bb[2] + 4, bb[3] + 4, hit_kind, h_payload)
                if sel_now:
                    pill = c.create_rectangle(bb[0] - 4, bb[1] - 3, bb[2] + 4, bb[3] + 3,
                                              fill=pill_fill, outline=pill_out, width=2)
                    c.tag_lower(pill, tid)
                ul_x1 = self._jianpu_dur(c, bb[0], bb[2], base, note.dur, step_px,
                                         bar_right, font_num, z, draw_ul=draw_ul)
                cx = (bb[0] + bb[2]) * 0.5
                top_y = bb[1] - 2 * z
                if getattr(note, "fermata", False):
                    self._draw_fermata(c, cx, top_y - 3 * z, z)
                return (cx, top_y, float(bb[0]), ul_x1, n_ul)
            return None

        parsed = [_parse_tok_parts(jianpu.midi_to_token(p, score.key, score.octave))
                  for p in sorted(set(note.pitches))]
        if len(parsed) == 1:
            acc, digit, shift = parsed[0]
            txt = f"{acc}{digit}"
            tid = c.create_text(x, base, anchor="w", text=txt, font=font_num, fill=ink_color)
            bb = c.bbox(tid)
            if not bb:
                return None
            if hit_kind == "note":
                self._note_boxes[id(note)] = (bb[1], bb[3])
            self._hit(bb[0] - 4, bb[1] - 4, bb[2] + 4, bb[3] + 4, hit_kind, h_payload)
            if sel_now:
                pill = c.create_rectangle(bb[0] - 4, bb[1] - 3, bb[2] + 4, bb[3] + 3,
                                          fill=pill_fill, outline=pill_out, width=2)
                c.tag_lower(pill, tid)
            dot_cx = bb[0] + (bb[2] - bb[0]) * (0.72 if acc else 0.5)
            self._draw_octave_dots(c, dot_cx, base, shift, n_ul, z)
            ul_x1 = self._jianpu_dur(c, bb[0], bb[2], base, note.dur, step_px,
                                     bar_right, font_num, z, draw_ul=draw_ul)
            top_y = base - 16 * z - max(0, shift) * 6 * z
        else:
            # 专业钢琴简谱纵排柱式和弦（低音在下，高音在上，一目了然且不拥挤！）
            stack_notes = parsed[:4]
            f_stack = ("Consolas", max(8, int(10.5 * z)), "bold")
            row_step = 11.5 * z
            tids = []
            bbs = []
            for idx, (a, d, sh) in enumerate(stack_notes):
                sy = base - idx * row_step
                # 纵排和弦用精简上标/下标提示高/低八度，避免与纵排邻音碰撞
                oct_tag = ("'" * min(1, sh)) if sh > 0 else ("," * min(1, -sh)) if (idx == 0 and sh < 0) else ""
                t = c.create_text(x, sy, anchor="w", text=f"{a}{d}{oct_tag}", font=f_stack, fill=ink_color)
                tids.append(t)
                b_i = c.bbox(t)
                if b_i:
                    bbs.append(b_i)
            if not bbs:
                return None
            bb = (min(b[0] for b in bbs), min(b[1] for b in bbs),
                  max(b[2] for b in bbs), max(b[3] for b in bbs))
            # 左侧细竖括弧提示这是一个同时奏响的和弦
            c.create_line(bb[0] - 2 * z, bb[1] + 1, bb[0] - 2 * z, bb[3] - 1,
                          fill="#6b859e", width=1.1)
            if hit_kind == "note":
                self._note_boxes[id(note)] = (bb[1], bb[3])
            self._hit(bb[0] - 4, bb[1] - 3, bb[2] + 4, bb[3] + 3, hit_kind, h_payload)
            if sel_now:
                pill = c.create_rectangle(bb[0] - 4, bb[1] - 2, bb[2] + 4, bb[3] + 2,
                                          fill=pill_fill, outline=pill_out, width=2)
                c.tag_lower(pill, tids[0])
            dot_cx = (bb[0] + bb[2]) * 0.5
            shift = stack_notes[0][2]
            ul_x1 = self._jianpu_dur(c, bb[0], bb[2], base, note.dur, step_px,
                                     bar_right, font_num, z, draw_ul=draw_ul)
            top_y = bb[1] - 2 * z

        if not is_lh:
            mark_y = top_y - 4 * z
            if getattr(note, "staccato", False):
                self._draw_staccato(c, dot_cx, mark_y, z)
                mark_y -= 7 * z
            if getattr(note, "accent", False):
                self._draw_accent(c, dot_cx, mark_y - 2 * z, z)
                mark_y -= 7 * z
            if getattr(note, "fermata", False):
                self._draw_fermata(c, dot_cx, mark_y - 2 * z, z)
                mark_y -= 9 * z
            dyn = getattr(note, "dynamic", "") or ""
            if dyn:
                low_y = base + 16 * z + n_ul * 3.5 * z + max(0, -shift) * 6 * z + 7 * z
                self._draw_dynamic(c, dot_cx, low_y, dyn, z)
        return (dot_cx, top_y, float(bb[0]), ul_x1, n_ul)

    def _jianpu_dur(self, c: tk.Canvas, x0: float, x1: float, base: float,
                    dur: float, step_px: float, bar_right: float,
                    font_num, z: float, draw_ul: bool = True) -> float:
        n_ul = _underlines(dur)
        ul_end = max(float(x1), float(x0) + 9 * z)
        if _is_dotted_jianpu(dur):
            dt = c.create_text(x1 + 2 * z, base - 1, anchor="w", text="·",
                               font=font_num, fill=INK)
            dbb = c.bbox(dt)
            if dbb:
                ul_end = max(ul_end, float(dbb[2]))
        if draw_ul:
            for i in range(n_ul):
                uy = base + 12.5 * z + i * 3.6 * z
                c.create_line(x0, uy, ul_end, uy, fill=INK, width=max(1.2, 1.4 * z))
        # 多拍延音线（2 拍 1 个 `-`，3 拍 2 个 `-`，4 拍 3 个 `-`；支持 2.5/3.5 等复合拍不丢 `-`），严禁越出小节线
        if dur >= 2.0 - 1e-5:
            dashes = int(math.floor(dur + 1e-5)) - 1
            for k in range(1, dashes + 1):
                dx = x0 + k * step_px
                if dx < bar_right - 4 * z:
                    c.create_text(dx, base, anchor="w", text="-",
                                  font=font_num, fill=INK)
        return ul_end

    def _jianpu_bass(self, c: tk.Canvas, x: float, base: float, pitch: int,
                     dur: float, score, step_px: float, bar_right: float,
                     font_num, z: float, lh_payload=None,
                     is_selected: bool = False) -> None:
        tok = jianpu.midi_to_token(pitch, score.key, score.octave)
        acc, digit, shift = _parse_tok_parts(tok)
        txt = f"{acc}{digit}"
        tid = c.create_text(x, base, anchor="w", text=txt, font=font_num, fill="#4a5562")
        bb = c.bbox(tid)
        if bb:
            if lh_payload is not None:
                self._hit(bb[0] - 4, bb[1] - 4, bb[2] + 4, bb[3] + 4, "lh_auto", lh_payload)
            if is_selected:
                pill = c.create_rectangle(bb[0] - 4, bb[1] - 3, bb[2] + 4, bb[3] + 3,
                                          fill="#dcebf7", outline=CHORD, width=2)
                c.tag_lower(pill, tid)
            dot_cx = bb[0] + (bb[2] - bb[0]) * (0.72 if acc else 0.5)
            self._draw_octave_dots(c, dot_cx, base, shift, _underlines(dur), z)
            self._jianpu_dur(c, bb[0], bb[2], base, dur, step_px,
                             bar_right, font_num, z)

    # ------------------------------------------------------------ 五线谱

    def _draw_staff(self, score, harmony,
                    spans: list[tuple[float, float, tuple[int, int]]], bars: int,
                    width: int, selected, selected_bar: int | None,
                    selected_lh: tuple[int, int] | None = None,
                    auto_lh_notes: list | None = None,
                    pure_melody: bool = False,
                    active_verse: int = 1,
                    sel_target: str = "note") -> None:
        c = self.canvas
        z = self.zoom
        ml, mr = 58, 18
        ls = max(6, int(8 * z))                     # 线间距
        custom_lh = set() if pure_melody else _custom_lh_bars(score, spans)
        bar_styles = getattr(score, "bar_styles", {}) or {}
        endings = getattr(score, "endings", {}) or {}
        verses = jianpu.verse_numbers(score)
        n_verses = len(verses)
        lyric_h = int(18.0 * z * n_verses + (16 * z if n_verses else 0))
        font_title = ("Microsoft YaHei UI", max(11, int(14 * z)), "bold")
        font_head = ("Microsoft YaHei UI", max(9, int(11 * z)))
        font_small = ("Microsoft YaHei UI", max(7, int(8 * z)))
        font_chord = ("Microsoft YaHei UI", max(8, int(10 * z)), "bold")
        font_sig = ("Segoe UI Symbol", max(10, int(13 * z)))
        font_num = ("Times New Roman", max(10, int(13 * z)), "bold")

        t_id = c.create_text(width * 0.5, 16 * z, anchor="center", fill=INK,
                             font=font_title, text=score.title or "未命名")
        tbb = c.bbox(t_id)
        if tbb:
            self._hit(tbb[0] - 6, tbb[1] - 3, tbb[2] + 6, tbb[3] + 3, "title", score.title)

        hy = int(42 * z)
        self._tempo_mark(ml, hy, score.tempo, z, font_head)
        k_id = c.create_text(ml + 92 * z, hy - 2 * z, anchor="w",
                             text=f"调：{score.key}", font=font_small, fill="#2c5f8a")
        kbb = c.bbox(k_id)
        if kbb:
            self._hit(kbb[0] - 4, kbb[1] - 3, kbb[2] + 4, kbb[3] + 3, "key", score.key)
        mx = (kbb[2] + 14 * z) if kbb else (ml + 150 * z)
        m_id = c.create_text(mx, hy - 2 * z, anchor="w",
                             text=f"拍：{score.meter[0]}/{score.meter[1]}",
                             font=font_small, fill="#2c5f8a")
        mbb = c.bbox(m_id)
        if mbb:
            self._hit(mbb[0] - 4, mbb[1] - 3, mbb[2] + 4, mbb[3] + 3, "meter", score.meter)

        alter = _key_alters(score.key)
        sig = [(i, a) for i, a in enumerate(alter) if a]
        is_sharp = bool(sig and sig[0][1] > 0)
        order = SHARP_ORDER if is_sharp else FLAT_ORDER
        sig_letters = order[:len(sig)]
        sig_txt = "♯" if is_sharp else "♭"
        t_sig_tbl = TREBLE_SHARP_SIG if is_sharp else TREBLE_FLAT_SIG
        b_sig_tbl = BASS_SHARP_SIG if is_sharp else BASS_FLAT_SIG
        sig_w = len(sig_letters) * 9 * z
        clef_zone = 26 * z + sig_w + 26 * z

        top = int(56 * z)
        treble_off = (38 * z) if pure_melody else (52 * z)
        # 五线谱高音下加线/下符干可达 4*ls + 36*z，低音上加线/和弦可达 bass_top - 40*z；给足安全边距彻底杜绝遮挡
        mel_lyr_pad = (38 * z) if n_verses else 0.0
        bass_lyr_pad = (58 * z) if n_verses else (42 * z)
        staff_gap = mel_lyr_pad + lyric_h + bass_lyr_pad
        sys_h = (treble_off + 4 * ls + 36 * z + mel_lyr_pad + lyric_h) if pure_melody else (
            treble_off + 4 * ls + staff_gap + 4 * ls + 34 * z
        )
        music_x = ml + clef_zone
        bar_notes = self._bar_notes_map(score, spans, bars, is_lh=False)
        bar_mel_segs = self._bar_notes_with_ties(score, spans, bars, is_lh=False)
        lh_notes = [[] for _ in range(bars)] if pure_melody else self._bar_notes_map(score, spans, bars, is_lh=True)
        auto_lh_by_bar = [[] for _ in range(bars)] if pure_melody else self._bucket_notes(auto_lh_notes, spans, bars)
        eff_lh = None if pure_melody else [lh_notes[b] if b in custom_lh else auto_lh_by_bar[b] for b in range(bars)]
        # 小节时值检测统一用「按小节线裁剪后的真实占用拍数」，跨小节延音不再重复计入起始小节
        rh_fill = bar_fill_beats(score, spans, bars, is_lh=False)
        lh_fill = [0.0] * bars if pure_melody else bar_fill_beats(score, spans, bars, is_lh=True)
        systems = self._pack_systems(bar_notes, max(240.0, width - music_x - mr), z,
                                     is_staff=True, lh_notes=eff_lh, has_lyrics=bool(verses))

        mel_anchors: list[tuple[object, float, float, int, float, float]] = []
        tie_chains: dict[int, list[tuple[float, float, int, float, float]]] = {}

        for s, sys_bars in enumerate(systems):
            b0 = sys_bars[0][0]
            ytop = top + s * (sys_h + (26 * z if pure_melody else 34 * z))
            treble_top = ytop + treble_off
            lyric_y0 = treble_top + 4 * ls + mel_lyr_pad + 6 * z
            bass_top = treble_top + 4 * ls + staff_gap
            staff_bot = (treble_top + 4 * ls) if pure_melody else (bass_top + 4 * ls)
            x_end = music_x + sum(bw for _, bw in sys_bars)

            if n_verses >= 2:
                sys_has_v = {
                    v: any(bool((getattr(n, "lyrics", None) or {}).get(v))
                           for b_idx, _ in sys_bars for n in bar_notes[b_idx])
                    for v in verses
                }
                for vi, v in enumerate(verses):
                    if sys_has_v.get(v):
                        c.create_text(
                            music_x - 8 * z,
                            lyric_y0 + vi * 18.0 * z,
                            anchor="e", text=f"{v}.", font=font_small, fill=GRAY,
                        )

            c.create_text(ml - 10, ytop + 12 * z, anchor="e",
                          text=f"({b0 + 1})", font=font_small, fill=GRAY)
            if not pure_melody:
                self._brace(ml - 2, treble_top, staff_bot)

            # 选中底色与超拍爆红底色（画在五线下面）
            bx_bg = float(music_x)
            bar_ov_flags: dict[int, tuple[bool, bool, float, float]] = {}
            for b, bw in sys_bars:
                b_lo_bg, b_hi_bg, bm_bg = spans[b] if b < len(spans) else (b * 4.0, (b + 1) * 4.0, score.meter)
                bl_bg = max(0.25, b_hi_bg - b_lo_bg)
                exp_bg = bm_bg[0] * 4.0 / max(bm_bg[1], 1)
                rh_sum_bg = rh_fill[b] if b < len(rh_fill) else 0.0
                lh_sum_bg = (lh_fill[b] if ((not pure_melody) and b in custom_lh and b < len(lh_fill)) else 0.0)
                act_bg = max(round(bl_bg, 4), rh_sum_bg)
                ov_bg = (act_bg > exp_bg + 0.04) or ((not pure_melody) and b in custom_lh and lh_sum_bg > exp_bg + 0.04)
                uf_bg = (not ov_bg) and (b < bars - 1) and bool(bar_notes[b]) and (bl_bg < exp_bg - 0.05)
                bar_ov_flags[b] = (ov_bg, uf_bg, max(act_bg, lh_sum_bg), exp_bg)
                if ov_bg:
                    c.create_rectangle(
                        bx_bg + 1, ytop, bx_bg + bw - 1, staff_bot + 6 * z,
                        fill=OVERFLOW_SEL_BG if (selected_bar is not None and b == selected_bar) else OVERFLOW_BG,
                        outline=OVERFLOW_BORDER, width=2.2,
                    )
                elif selected_bar is not None and b == selected_bar:
                    c.create_rectangle(bx_bg + 1, ytop, bx_bg + bw - 1, staff_bot + 6 * z,
                                       fill=SEL_BAR_BG, outline="")
                elif uf_bg:
                    c.create_rectangle(bx_bg + 1, ytop, bx_bg + bw - 1, staff_bot + 6 * z,
                                       fill=UNDERFLOW_BG, outline="")
                bx_bg += bw

            for i in range(5):
                c.create_line(ml, treble_top + i * ls, x_end, treble_top + i * ls,
                              fill=INK)
                if not pure_melody:
                    c.create_line(ml, bass_top + i * ls, x_end, bass_top + i * ls, fill=INK)

            # 矢量高音 / 低音谱号
            self._draw_treble_clef(c, ml + 4 * z, treble_top, ls)
            if not pure_melody:
                self._draw_bass_clef(c, ml + 4 * z, bass_top, ls)

            # 调号
            xacc = ml + 26 * z
            sig_targets = ((treble_top, TREBLE_BASE, t_sig_tbl),) if pure_melody else (
                (treble_top, TREBLE_BASE, t_sig_tbl),
                (bass_top, BASS_BASE, b_sig_tbl),
            )
            for letter in sig_letters:
                for ttop, base, table in sig_targets:
                    step = table[letter]
                    y = ttop + 4 * ls - (step - base) * ls / 2
                    c.create_text(xacc, y, anchor="center", text=sig_txt,
                                  font=font_sig, fill=INK)
                xacc += 9 * z

            # 拍号（仅第一行）
            if s == 0:
                xt = ml + 26 * z + sig_w + 6 * z
                for ttop in ((treble_top,) if pure_melody else (treble_top, bass_top)):
                    c.create_text(xt, ttop + 1.2 * ls, anchor="w",
                                  text=str(score.meter[0]), font=font_num, fill=INK)
                    c.create_text(xt, ttop + 3.2 * ls, anchor="w",
                                  text=str(score.meter[1]), font=font_num, fill=INK)

            last_bb = None
            bx = float(music_x)
            for i, (b, bw) in enumerate(sys_bars):
                b_lo, b_hi, bm = spans[b] if b < len(spans) else (b * 4.0, (b + 1) * 4.0, score.meter)
                bar_len = max(0.25, b_hi - b_lo)
                prev_m = spans[b - 1][2] if b > 0 and b - 1 < len(spans) else score.meter
                meter_changed = (b > 0 and bm != prev_m)
                left_style = bar_styles.get(b, "|")
                m_pad = (18 * z if meter_changed else 0.0) + (8 * z if left_style in ("|:", ":||:") else 0.0)

                self.bar_boxes.append((bx, ytop, bx + bw, staff_bot + 6 * z))
                self.bar_lh_y.append(staff_bot + 20 if pure_melody else (treble_top + 4 * ls + bass_top) * 0.5)
                nx0, nx1 = bx + 12 * z + m_pad, bx + bw - 12 * z
                self.bar_note_x.append((nx0, nx1))
                ov_b, uf_b, ov_val_b, exp_val_b = bar_ov_flags.get(b, (False, False, bar_len, bar_len))
                if ov_b:
                    tid_ov = c.create_text(
                        bx + bw - 4 * z, ytop + 8 * z, anchor="e",
                        text=f"⚠{b + 1} 超拍 {ov_val_b:g}/{exp_val_b:g}",
                        font=("Microsoft YaHei UI", max(7, int(7.6 * z)), "bold"),
                        fill=OVERFLOW_TEXT,
                    )
                    obb = c.bbox(tid_ov)
                    if obb:
                        pill_ov = c.create_rectangle(
                            obb[0] - 2, obb[1] - 1, obb[2] + 2, obb[3] + 1,
                            fill="#ffdad6", outline=OVERFLOW_BORDER, width=1.0,
                        )
                        c.tag_lower(pill_ov, tid_ov)
                elif uf_b:
                    c.create_text(
                        bx + bw - 4 * z, ytop + 8 * z, anchor="e",
                        text=f"{b + 1}(缺 {bar_len:g}/{exp_val_b:g})",
                        font=("Microsoft YaHei UI", max(7, int(7.4 * z)), "bold"),
                        fill=UNDERFLOW_TEXT,
                    )
                if b in endings:
                    self._draw_volta(c, bx, bw, ytop + 2 * z, endings[b], z)
                self._draw_barline(c, bx, treble_top, staff_bot, left_style, z,
                                   default_color="#aeb6c0", default_w=1.0)
                if b > 0:
                    self._hit(bx - 5, ytop + 4, bx + 5, staff_bot + 4, "barline", b)
                if i == len(sys_bars) - 1:
                    end_style = bar_styles.get(b + 1, "")
                    if end_style in (":|", ":||:", "||"):
                        self._draw_barline(c, bx + bw, treble_top, staff_bot, end_style, z,
                                           default_color=INK, default_w=1.3)
                    elif b == bars - 1:
                        c.create_line(bx + bw - 4, treble_top, bx + bw - 4, staff_bot,
                                      fill=INK, width=1.2)
                        c.create_line(bx + bw, treble_top, bx + bw, staff_bot,
                                      fill=INK, width=3.0)
                    else:
                        c.create_line(bx + bw, treble_top, bx + bw, staff_bot,
                                      fill=INK, width=1.3)

                # 曲中变拍号
                if meter_changed:
                    for ttop in ((treble_top,) if pure_melody else (treble_top, bass_top)):
                        t1 = c.create_text(bx + 8 * z + (6 * z if left_style in ("|:", ":||:") else 0),
                                           ttop + 1.2 * ls, anchor="center",
                                           text=str(bm[0]), font=font_num, fill=CHORD)
                        t2 = c.create_text(bx + 8 * z + (6 * z if left_style in ("|:", ":||:") else 0),
                                           ttop + 3.2 * ls, anchor="center",
                                           text=str(bm[1]), font=font_num, fill=CHORD)
                        b1, b2 = c.bbox(t1), c.bbox(t2)
                        if b1 and b2:
                            self._hit(min(b1[0], b2[0]) - 2, min(b1[1], b2[1]) - 2,
                                      max(b1[2], b2[2]) + 2, max(b1[3], b2[3]) + 2,
                                      "bar_meter", b)

                ch_spans = [] if pure_melody else self._chord_spans(
                    harmony[b] if harmony and b < len(harmony) else [], bar_len)

                for beat0, _dur, ch in ch_spans:
                    cx = nx0 + beat0 * max(1.0, nx1 - nx0) / max(bar_len, 1e-9)
                    last_bb = self._chord_at(c, cx, ytop + 12 * z, ch.name,
                                             font_chord, b, last_bb)

                # 旋律（高音谱表，防重叠布局 + 专业节拍连杠 + 跨小节延音线 + 专业符号）
                segs_b = bar_mel_segs[b]
                disp_notes = []
                disp_orig: dict[int, tuple[object, bool]] = {}
                for orig_n, seg_s, seg_d, is_cont in segs_b:
                    if not is_cont and abs(seg_d - orig_n.dur) < 1e-5:
                        disp_notes.append(orig_n)
                        disp_orig[id(orig_n)] = (orig_n, False)
                    else:
                        proxy = jianpu.Note(
                            seg_s, seg_d, list(orig_n.pitches), orig_n.voice,
                            slur_start=0 if is_cont else orig_n.slur_start,
                            slur_end=orig_n.slur_end if is_cont else 0,
                            fermata=orig_n.fermata if (not is_cont or seg_s + seg_d >= orig_n.start + orig_n.dur - 1e-4) else False,
                            staccato=False if is_cont else orig_n.staccato,
                            accent=False if is_cont else orig_n.accent,
                            tuplet=orig_n.tuplet,
                            grace=[] if is_cont else list(orig_n.grace),
                            dynamic="" if is_cont else orig_n.dynamic,
                            lyrics={} if is_cont else dict(orig_n.lyrics),
                        )
                        disp_notes.append(proxy)
                        disp_orig[id(proxy)] = (orig_n, is_cont)
                laid = self._layout_bar_notes(disp_notes, b_lo, bar_len, nx0, nx1, z)
                rh_ancs = self._draw_staff_voice_bar(
                    c, laid, b_lo, bm, treble_top, TREBLE_BASE, ls, score,
                    None if sel_target == "lyric" else selected, z,
                    stem_len=3.4, ink_color=INK, is_melody=True,
                )
                for idx_a, (n_ref, ax, ay) in enumerate(rh_ancs):
                    orig_n, is_cont = disp_orig.get(id(n_ref), (n_ref, False))
                    if not is_cont:
                        mel_anchors.append((orig_n, ax, ay, s, music_x, x_end))
                        self._add_nav("note", orig_n, ax, treble_top + 2 * ls, s, ("rh", 0), b)
                    if is_cont or (orig_n.pitches and orig_n.start + orig_n.dur > b_hi + 1e-4):
                        tie_chains.setdefault(id(orig_n), []).append((ax, ay, s, music_x, x_end))
                    if verses and not is_cont:
                        slot_w = min(
                            (rh_ancs[idx_a + 1][1] - ax) if idx_a + 1 < len(rh_ancs) else (bx + bw - ax),
                            (ax - rh_ancs[idx_a - 1][1]) if idx_a > 0 else 999.0,
                        )
                        self._draw_note_lyrics(
                            c, orig_n, ax, lyric_y0, verses, selected, active_verse, z,
                            max_slot_w=slot_w, sys_idx=s, bar_idx=b, sel_target=sel_target,
                        )

                # 左手和弦伴奏（纯原谱模式下隐藏；自动与手工左手均享专业节拍连杠！）
                if not pure_melody:
                    if b in custom_lh:
                        lh_laid = self._layout_bar_notes(lh_notes[b], b_lo, bar_len, nx0, nx1, z)
                        self._draw_staff_voice_bar(
                            c, lh_laid, b_lo, bm, bass_top, BASS_BASE, ls, score, selected, z,
                            stem_len=3.0, ink_color="#1f4c73", is_melody=False,
                        )
                        for note_lh, lx in lh_laid:
                            self._add_nav("note", note_lh, lx, bass_top + 2 * ls, s, ("lh", 0), b)
                    elif auto_lh_by_bar[b]:
                        alh_laid = self._layout_bar_notes(auto_lh_by_bar[b], b_lo, bar_len, nx0, nx1, z)
                        self._draw_staff_voice_bar(
                            c, alh_laid, b_lo, bm, bass_top, BASS_BASE, ls, score, None, z,
                            stem_len=2.8, ink_color=INK, is_melody=False,
                            auto_bar=b, selected_lh=selected_lh,
                        )
                        for si, (anote, lx) in enumerate(alh_laid):
                            pl = (b, si, round(anote.start - b_lo, 6), anote.dur, list(anote.pitches))
                            self._lh_auto_boxes[(b, si)] = (bass_top - 12 * z, bass_top + 4 * ls + 12 * z)
                            self._add_nav("lh_auto", pl, lx, bass_top + 2 * ls, s, ("lh", 0), b)
                    else:
                        lh_shift = int(getattr(score, "lh_shift", 0) or 0)
                        for si, (beat0, dur, ch) in enumerate(ch_spans):
                            x = nx0 + beat0 * max(1.0, nx1 - nx0) / max(bar_len, 1e-9)
                            pitches = chord_voicing(ch, lh_shift)
                            pl = (b, si, beat0, dur, pitches)
                            self._staff_note(
                                c, x, pitches, dur, bass_top, BASS_BASE, ls,
                                score, None, None, z, stem_len=3.0,
                                hit_kind="lh_auto",
                                hit_payload=pl,
                                is_selected=(selected_lh == (b, si)),
                            )
                            self._lh_auto_boxes[(b, si)] = (bass_top - 12 * z, bass_top + 4 * ls + 12 * z)
                            self._add_nav("lh_auto", pl, x, bass_top + 2 * ls, s, ("lh", 0), b)
                bx += bw

        if mel_anchors:
            self._draw_slurs_and_tuplets(c, mel_anchors, z)
        if tie_chains:
            self._draw_tie_arcs(c, tie_chains, z)

    def _draw_staff_voice_bar(self, c: tk.Canvas, laid: list[tuple[object, float]],
                              b_lo: float, meter: tuple[int, int],
                              top: int, base_step: int, ls: int, score, selected, z: float,
                              stem_len: float = 3.4, ink_color: str = INK,
                              is_melody: bool = True,
                              auto_bar: int | None = None,
                              selected_lh: tuple[int, int] | None = None) -> list[tuple[object, float, float]]:
        """把一个小节的一行五线谱音符分组连杠绘制（前八后十六、前十六后八、四十六、附点八分+十六分均连杠）。"""
        g_size = self._beat_group_size(meter)
        # 先找出可连杠的连续区间（同拍内连续 >=2 个带符尾的非休止音符）
        beamed_groups: list[list[int]] = []
        cur: list[int] = []
        cur_gid = -1
        for idx, (note, _x) in enumerate(laid):
            flags = _stem_flags(note.dur) if note.pitches else 0
            if flags <= 0:
                if len(cur) >= 2:
                    beamed_groups.append(cur)
                cur = []
                cur_gid = -1
                continue
            gid = int(math.floor((max(0.0, note.start - b_lo) + 1e-5) / g_size))
            if cur and gid != cur_gid:
                if len(cur) >= 2:
                    beamed_groups.append(cur)
                cur = []
            cur.append(idx)
            cur_gid = gid
        if len(cur) >= 2:
            beamed_groups.append(cur)

        beamed_set = {i for g in beamed_groups for i in g}
        run_info: dict[int, dict] = {}
        anchors: list[tuple[object, float, float]] = []

        for idx, (note, x) in enumerate(laid):
            if not note.pitches:
                if auto_bar is None:
                    self._rest(c, x, top, ls, note.dur, note, selected, z)
                    if is_melody:
                        if getattr(note, "fermata", False):
                            self._draw_fermata(c, x, top - 4 * z, z)
                        anchors.append((note, x, top - 2 * z))
                continue

            in_beam = idx in beamed_set
            hk = "lh_auto" if auto_bar is not None else None
            hp = (auto_bar, idx, round(note.start - b_lo, 6), note.dur, list(note.pitches)) if auto_bar is not None else None
            sel_flag = (selected_lh == (auto_bar, idx)) if auto_bar is not None else False
            note_arg = None if auto_bar is not None else note

            # 为连杠音符统一先跳过独立符干/符尾，只画符头/升降/加线/命中框
            anc = self._staff_note(
                c, x, note.pitches, note.dur, top, base_step, ls,
                score, selected if auto_bar is None else None, note_arg, z,
                stem_len=stem_len, ink_color=ink_color,
                hit_kind=hk, hit_payload=hp, is_selected=sel_flag,
                draw_stem=not in_beam, draw_marks=not in_beam,
            )
            if in_beam:
                steps_only = [_spell(p, score.key, score.octave)[0] for p in sorted(set(note.pitches))]
                run_info[idx] = {
                    "note": note, "x": x, "steps": steps_only,
                    "flags": _stem_flags(note.dur),
                    "top_y": anc[1] if anc else (top - 3 * z),
                }
            elif anc is not None and is_melody:
                anchors.append((note, anc[0], anc[1]))

        # 为每个连杠组画统一符干 + 符杠，并在最终 top_y 上绘制表情符号与连音锚点
        bot_y = top + 4 * ls
        for grp in beamed_groups:
            items = [run_info[i] for i in grp if i in run_info]
            if len(items) >= 2:
                self._draw_staff_beamed_run(c, items, top, base_step, ls, stem_len, z, ink_color=ink_color)
            if is_melody:
                for it in items:
                    nt = it["note"]
                    ax, ay = it["x"], it["top_y"]
                    mark_y = ay - 3 * z
                    if getattr(nt, "staccato", False):
                        self._draw_staccato(c, ax, mark_y, z)
                        mark_y -= 7 * z
                    if getattr(nt, "accent", False):
                        self._draw_accent(c, ax, mark_y - 2 * z, z)
                        mark_y -= 7 * z
                    if getattr(nt, "fermata", False):
                        self._draw_fermata(c, ax, mark_y - 2 * z, z)
                        mark_y -= 9 * z
                    dyn = getattr(nt, "dynamic", "") or ""
                    if dyn:
                        self._draw_dynamic(c, ax, bot_y + 15 * z, dyn, z)
                    anchors.append((nt, ax, ay))

        # 保持按原始音符顺序返回旋律锚点（确保跨音符连音线与三连音括号顺序严格正确）
        order_map = {id(n): i for i, (n, _x) in enumerate(laid)}
        anchors.sort(key=lambda a: order_map.get(id(a[0]), 0))
        return anchors

    def _voicing(self, chord, lh_shift: int = 0) -> list[int]:
        return chord_voicing(chord, lh_shift)

    def _rest(self, c: tk.Canvas, x: float, top: float, ls: float,
              dur: float, note, selected, z: float) -> None:
        """按时值画休止符，并注册可点选命中框。"""
        y_mid = top + 2 * ls
        if dur >= 4.0 - 1e-5:
            # 全休止：挂在第 4 线（top + ls）下方
            item = c.create_rectangle(x - 5 * z, top + ls, x + 5 * z, top + ls + 0.48 * ls,
                                      fill=INK, outline=INK)
        elif dur >= 2.0 - 1e-5:
            # 二分休止：坐在第 3 线（top + 2*ls）上方
            item = c.create_rectangle(x - 5 * z, top + 2 * ls - 0.48 * ls,
                                      x + 5 * z, top + 2 * ls, fill=INK, outline=INK)
        elif dur >= 1.0 - 1e-5:
            # 四分休止
            item = c.create_line(x - 1 * z, y_mid - 1.1 * ls, x + 2.5 * z, y_mid - 0.3 * ls,
                                 x - 2.5 * z, y_mid + 0.3 * ls, x + 1.5 * z, y_mid + 1.1 * ls,
                                 fill=INK, width=max(1.5, 1.8 * z))
        else:
            # 八分/十六分休止
            flags = _stem_flags(dur)
            item = c.create_line(x + 2 * z, y_mid - 0.8 * ls, x - 2 * z, y_mid + 1.1 * ls,
                                 fill=INK, width=max(1.3, 1.5 * z))
            for k in range(max(1, flags)):
                fy = y_mid - 0.6 * ls + k * 0.65 * ls
                c.create_oval(x - 2.5 * z, fy - 1.8 * z, x + 1.0 * z, fy + 1.8 * z,
                              fill=INK, outline=INK)
        if _is_dotted_staff(dur):
            c.create_oval(x + 7 * z, y_mid - 0.5 * ls - 1.5, x + 7 * z + 3, y_mid - 0.5 * ls + 1.5,
                          fill=INK, outline=INK)
        bb = c.bbox(item)
        if bb and note is not None:
            self._note_boxes[id(note)] = (bb[1], bb[3])
            self._hit(bb[0] - 5, bb[1] - 5, bb[2] + 5, bb[3] + 5, "note", note)
            if selected is note:
                pill = c.create_rectangle(bb[0] - 6, bb[1] - 5, bb[2] + 6, bb[3] + 5,
                                          fill="#dcf4e6", outline=ACCENT, width=2)
                c.tag_lower(pill, item)

    def _staff_note(self, c: tk.Canvas, x: float, pitches, dur: float, top: int,
                    base_step: int, ls: int, score, selected, note, z: float,
                    stem_len: float = 3.4, ink_color: str = INK,
                    hit_kind: str | None = None, hit_payload=None,
                    is_selected: bool = False,
                    draw_stem: bool = True, draw_marks: bool = True) -> tuple[float, float] | None:
        steps = []
        for p in sorted(set(pitches)):
            step, total, key_acc = _spell(p, score.key, score.octave)
            steps.append((step, total, key_acc))
        if not steps:
            return None
        hollow = dur >= 2.0 - 1e-5
        w, h = max(4.2, 5.4 * z), max(3.2, 3.6 * z)
        bot_y = top + 4 * ls
        avg = sum(s for s, _t, _k in steps) / len(steps)
        up = avg < base_step + 4

        # 倚音（五线谱小符头 + 斜杠短符干）
        grace = (getattr(note, "grace", None) or []) if note is not None else []
        if grace and note.voice != "LH":
            for gi, gp in enumerate(grace[:2]):
                g_step, _gt, _gk = _spell(gp, score.key, score.octave)
                gx = x - (11 * z + (len(grace[:2]) - 1 - gi) * 7 * z)
                gy = bot_y - (g_step - base_step) * ls / 2
                gw, gh = w * 0.62, h * 0.62
                c.create_oval(gx - gw, gy - gh, gx + gw, gy + gh, fill="#4a5560", outline="#4a5560")
                c.create_line(gx + gw, gy, gx + gw, gy - 2.1 * ls, fill="#4a5560", width=1.0)
                c.create_line(gx + gw - 3 * z, gy - 1.3 * ls, gx + gw + 4 * z, gy - 1.9 * ls,
                              fill="#4a5560", width=1.0)

        # 处理相邻二度音程符头左右错开
        x_offs: list[float] = [0.0] * len(steps)
        for idx in range(1, len(steps)):
            if steps[idx][0] - steps[idx - 1][0] == 1 and x_offs[idx - 1] == 0.0:
                x_offs[idx] = (w * 1.7) if up else (-w * 1.7)

        all_bbs = []
        for idx, (step, total, key_acc) in enumerate(steps):
            nx = x + x_offs[idx]
            y = bot_y - (step - base_step) * ls / 2
            # 加线（修复：包含中央 C `step == base_step - 2` 和上加一线 `base_step + 10`）
            if step <= base_step - 2:
                st = base_step - 2
                while st >= step:
                    ly = bot_y - (st - base_step) * ls / 2
                    c.create_line(nx - w - 4 * z, ly, nx + w + 4 * z, ly, fill=GRAY)
                    st -= 2
            elif step >= base_step + 10:
                st = base_step + 10
                while st <= step:
                    ly = bot_y - (st - base_step) * ls / 2
                    c.create_line(nx - w - 4 * z, ly, nx + w + 4 * z, ly, fill=GRAY)
                    st += 2

            acc = _acc_text(total, key_acc)
            if acc:
                c.create_text(x - w - 5 * z, y, anchor="e", text=acc,
                              font=("Segoe UI Symbol", max(9, int(12 * z))),
                              fill=ink_color)
            oval = c.create_oval(nx - w, y - h, nx + w, y + h,
                                 fill=ink_color if not hollow else BG, outline=ink_color,
                                 width=max(1, int(1.3 * z)))
            bb = c.bbox(oval)
            if bb:
                all_bbs.append(bb)

            if _is_dotted_staff(dur):
                # 音符在线上时，附点上移半间，避免被谱线挡住
                on_line = ((step - base_step) % 2 == 0)
                dy = y - (ls * 0.35 if on_line else 0.0)
                dx = max(nx, x) + w + 4 * z
                c.create_oval(dx, dy - 1.7 * z, dx + 3.4 * z, dy + 1.7 * z,
                              fill=ink_color, outline=ink_color)

        top_anchor_y = top - 3 * z
        if all_bbs:
            hx0 = min(b[0] for b in all_bbs)
            hy0 = min(b[1] for b in all_bbs)
            hx1 = max(b[2] for b in all_bbs)
            hy1 = max(b[3] for b in all_bbs)
            top_anchor_y = min(top - 3 * z, hy0 - 4 * z)
            if note is not None:
                self._note_boxes[id(note)] = (hy0, hy1)
                self._hit(hx0 - 6, hy0 - 5, hx1 + 6, hy1 + 5, "note", note)
                if selected is note:
                    out_col = CHORD if note.voice == "LH" else ACCENT
                    c.create_rectangle(hx0 - 8, hy0 - 6, hx1 + 8, hy1 + 6,
                                       outline=out_col, width=2)
            elif hit_kind is not None:
                self._hit(hx0 - 6, hy0 - 5, hx1 + 6, hy1 + 5, hit_kind, hit_payload)
                if is_selected:
                    c.create_rectangle(hx0 - 8, hy0 - 6, hx1 + 8, hy1 + 6,
                                       outline=CHORD, width=2)

        if draw_stem and dur < 4.0 - 1e-5:
            ys = [bot_y - (s - base_step) * ls / 2 for s, _t, _k in steps]
            stem_x = x + (w - 1 if up else -w + 1)
            if up:
                y_start, y_end = max(ys), min(ys) - stem_len * ls
                top_anchor_y = min(top_anchor_y, y_end - 2 * z)
            else:
                y_start, y_end = min(ys), max(ys) + stem_len * ls
            c.create_line(stem_x, y_start, stem_x, y_end, fill=ink_color,
                          width=max(1, int(1.3 * z)))
            for k in range(_stem_flags(dur)):
                fy = y_end + (k * 5 * z if up else -k * 5 * z)
                c.create_line(stem_x, fy, stem_x + 7 * z,
                              fy + (7 * z if up else -7 * z), fill=ink_color, width=1.4)

        # 五线谱专业演奏符号（跳音/重音/延长号/力度）
        if draw_marks and note is not None and note.voice != "LH":
            mark_y = top_anchor_y - 3 * z
            if getattr(note, "staccato", False):
                self._draw_staccato(c, x, mark_y, z)
                mark_y -= 7 * z
            if getattr(note, "accent", False):
                self._draw_accent(c, x, mark_y - 2 * z, z)
                mark_y -= 7 * z
            if getattr(note, "fermata", False):
                self._draw_fermata(c, x, mark_y - 2 * z, z)
                mark_y -= 9 * z
            dyn = getattr(note, "dynamic", "") or ""
            if dyn:
                self._draw_dynamic(c, x, bot_y + 15 * z, dyn, z)
        return (x, top_anchor_y)
