"""织体模板（M2+）：声部连接 + 全拍号适配 + humanize + 终止收尾

核心改进：
  1. 声部连接（voice_lead）：相邻和弦尽量保留共同音、最小化移动距离，避免"块状大跳"。
  2. 拍号适配：完整支持 4/4、3/4（华尔兹）、2/4、6/8，绝不出现音符越出小节线或 1.5 拍错位。
  3. 零同音重叠：同一音高在前一个音释放前绝不重复触发，避免 MIDI note-off 截断。
  4. 贝斯级进全走调内音阶：只在和弦变化时加入过门音，绝不出现调外刺耳低音。
  5. 鼓过门替换末拍原节奏、末小节自然收尾不打乱鼓、crash 不与闭镲同击。
"""

from __future__ import annotations

import random

from events import Track

# GM 鼓映射
KICK, SNARE, SIDESTICK = 36, 38, 37
HAT, OPEN_HAT, RIDE, CRASH = 42, 46, 51, 49
TOM1, TOM2, TOM3 = 50, 47, 43

STYLES = {
    # move = 织体活跃度基准；density（旋律密度）会在这个基准上反向调节
    "pop":     {"piano": "half",    "bass": "root_fifth", "drum": "pop",    "move": 0.55},
    "ballad":  {"piano": "flowing", "bass": "root",       "drum": "ballad", "move": 0.34},
    "lyrical": {"piano": "flowing", "bass": "root",       "drum": "ballad", "move": 0.48},
    "guofeng": {"piano": "guofeng", "bass": "root",       "drum": "ballad", "move": 0.42},
    "bright":  {"piano": "broken",  "bass": "octave",     "drum": "bright", "move": 0.88},
}


# ---------------------------------------------------------------- 声部排列与连接

def voicing(pcs: tuple[int, ...], lo: int = 50, hi: int = 69) -> list[int]:
    """把和弦排成根音最低的密集排列，落在 [lo, hi]。"""
    if not pcs:
        return [60, 64, 67]
    root = lo + ((pcs[0] - lo) % 12)
    notes = [root]
    for pc in pcs[1:]:
        n = root + ((pc - root) % 12)
        if n - root < 3:
            n += 12
        notes.append(n)
    while max(notes) > hi and min(notes) - 12 >= 36:
        notes = [n - 12 for n in notes]
    return sorted(set(notes))


def voice_lead(pcs: tuple[int, ...], prev: list[int] | None = None,
               lo: int = 50, hi: int = 69) -> list[int]:
    """按最小声部移动从所有转位中选最平顺的和弦排列。"""
    unique_pcs = []
    for p in pcs:
        pc = p % 12
        if pc not in unique_pcs:
            unique_pcs.append(pc)
    if not unique_pcs:
        return [60, 64, 67]

    # 对 4 音以上和弦限制为最多 4 音（保留根、三、七/五音）
    core = unique_pcs[:4]
    candidates: list[list[int]] = []
    # 生成各转位的密集排列，并平移到合适八度
    for inv in range(len(core)):
        rotated = core[inv:] + core[:inv]
        for base_oct in range(36, 72, 12):
            first = base_oct + ((rotated[0] - base_oct) % 12)
            chord_notes = [first]
            cur = first
            for pc in rotated[1:]:
                nxt = cur + ((pc - cur) % 12)
                if nxt == cur:
                    nxt += 12
                chord_notes.append(nxt)
                cur = nxt
            if chord_notes[0] >= lo - 2 and chord_notes[-1] <= hi + 2:
                candidates.append(chord_notes)

    if not candidates:
        return voicing(pcs, lo=lo, hi=hi)

    center = (lo + hi) / 2.0
    if not prev:
        # 首和弦倾向居中且根音在低位
        def init_score(c: list[int]) -> float:
            mid = sum(c) / len(c)
            root_bonus = -1.5 if (c[0] % 12) == core[0] else 0.0
            return abs(mid - center) + root_bonus
        return min(candidates, key=init_score)

    prev_s = sorted(prev)
    prev_set = set(prev_s)

    def move_cost(c: list[int]) -> float:
        # 逐音配对距离 + 中心漂移惩罚 - 共同音奖励
        k = min(len(c), len(prev_s))
        dist = sum(abs(c[i] - prev_s[i]) for i in range(k))
        if len(c) != len(prev_s):
            dist += abs(sum(c) / len(c) - sum(prev_s) / len(prev_s))
        common = len(prev_set.intersection(c))
        mid_pen = abs(sum(c) / len(c) - center) * 0.22
        low_pen = 2.0 if c[0] < lo else 0.0
        return dist - 1.2 * common + mid_pen + low_pen

    return min(candidates, key=move_cost)


def _bass_note(root_pc: int, lo: int = 36, hi: int = 50) -> int:
    """把根音放在干净的低音区 [lo, hi]（默认 C2..D3）。"""
    b = lo + ((root_pc - lo) % 12)
    while b > hi:
        b -= 12
    return b


def _piano_bass(root_pc: int, lo: int = 43, hi: int = 55) -> int:
    """钢琴左手低音（G2..G3），饱满不浑浊。"""
    b = lo + ((root_pc - lo) % 12)
    while b > hi:
        b -= 12
    return b


# ---------------------------------------------------------------- 人性化工具

def _jit(rng: random.Random, tempo: int, ms: float) -> float:
    """把毫秒抖动换算成拍。"""
    return rng.uniform(-ms, ms) / 1000.0 * tempo / 60.0


def _ms_to_beats(ms: float, tempo: int) -> float:
    return ms / 1000.0 * tempo / 60.0


def _piano_hit(track: Track, t: float, dur: float, pitches: list[int],
               vel: int, rng: random.Random, tempo: int,
               jitter: float = 5.0, roll_ms: float = 0.0) -> None:
    """写入一组钢琴和弦音，可选轻琶音滚奏（roll_ms），确保时值合理不截断。"""
    base_t = max(0.0, t + _jit(rng, tempo, jitter))
    ordered = sorted(set(pitches))
    for idx, p in enumerate(ordered):
        offset = _ms_to_beats(roll_ms * idx, tempo) if roll_ms > 0 else 0.0
        when = base_t + offset
        d = max(0.06, (dur - offset) * rng.uniform(0.95, 0.99))
        # 高音略亮一点，低音略稳
        v_bias = 2 if idx == 0 else (1 if idx == len(ordered) - 1 else -1)
        v = int(max(18, min(115, vel + v_bias + rng.uniform(-3.5, 3.5))))
        track.add(when, d, p, v)


# ---------------------------------------------------------------- 钢琴织体

def _pedalize_slot(track: Track, ev_start_idx: int, slot_end: float,
                   is_final: bool = False) -> None:
    """用精确物理延音实现真钢琴和弦同步踏板效果（所有槽内分解音饱满共鸣至换和弦前 0.06 拍齐齐抬指）。

    效果等同于真人踩延音踏板 + 换和弦干净换踏板：
      - 同一槽内低音与分解琶音自然重叠共鸣（不再干瘪断音）；
      - 若同音高在槽内重复按键，前一个音自动提前 0.04 拍抬指防截断；
      - 换和弦瞬间全部齐齐止音，绝不串音糊和声，且 100% 避开 Salamander SFZ 在
        sfizz_render 下对 CC64=0 的无限尾音缺陷。
    """
    evs = track.events[ev_start_idx:]
    if not evs:
        return
    release_at = slot_end - (0.04 if is_final else 0.06)
    # 按音高分组，确保同音高重击前先抬指
    by_pitch: dict[int, list] = {}
    for e in evs:
        by_pitch.setdefault(e.pitch, []).append(e)
    for plist in by_pitch.values():
        plist.sort(key=lambda x: x.start)
        for idx, e in enumerate(plist):
            cap = release_at
            has_next = idx + 1 < len(plist)
            if has_next:
                cap = min(cap, plist[idx + 1].start - 0.04)
            target_dur = cap - e.start
            if has_next:
                # 无论是延音还是缩短，都严格在下一个同音高起音前抬指，彻底避免同音重叠截断
                e.dur = max(0.05, target_dur)
            elif target_dur > e.dur:
                e.dur = target_dur
            elif e.start + e.dur > release_at and release_at > e.start + 0.05:
                e.dur = release_at - e.start


def _open_arp_notes(lh: int, pcs: tuple[int, ...], hi_cap: int = 72) -> list[int]:
    """构造 1-5-8-9-10 宽广钢琴流动琶音池（跨 1.5~2 个八度，极具真钢琴呼吸感）。"""
    root_pc = pcs[0] % 12
    # 找五度、三度、七度/九度音级
    fifth_pc = next((p % 12 for p in pcs if (p - root_pc) % 12 in (7, 6, 8)), (root_pc + 7) % 12)
    third_pc = next((p % 12 for p in pcs if (p - root_pc) % 12 in (3, 4, 2, 5)), (root_pc + 4) % 12)
    color_pc = next((p % 12 for p in pcs if (p - root_pc) % 12 in (2, 11, 10, 9)), None)

    n1 = lh
    n5 = n1 + ((fifth_pc - n1) % 12 or 7)
    n8 = n1 + 12
    # 十度（高八度三度）或色彩九度，严格不超过 hi_cap 防撞主旋律
    n10 = n8 + ((third_pc - n8) % 12 or 4)
    if n10 > hi_cap:
        n10 -= 12
    if color_pc is not None:
        n9 = n8 + ((color_pc - n8) % 12)
        if n9 > hi_cap:
            n9 -= 12
    else:
        n9 = n8 + ((fifth_pc - n8) % 12)
        if n9 > hi_cap:
            n9 = n10
    seq = [n1, n5, n8, n10, n9]
    return [max(24, min(hi_cap, p)) for p in seq]


def piano_slot(track: Track, start: float, dur: float, pcs: tuple[int, ...],
               style: str, density: float, rng: random.Random, tempo: int,
               texture: str = "", meter: tuple[int, int] = (4, 4),
               prev_voicing: list[int] | None = None,
               is_final: bool = False, energy: float = 0.5,
               octave_shift: int = 0, bass_pc: int | None = None,
               mel_lo: int | None = None, phrase_pos: float = 0.5,
               next_bass_pc: int | None = None, is_push: bool = False,
               scale_pcs: set[int] | None = None) -> list[int]:
    """一个和声槽位的真钢琴级四层情绪推进织体：
    Tier 1(铺垫诉说) → Tier 2(流动叙事) → Tier 3(切分推进) → Tier 4(高潮爆发)，
    含乐句渐强呼吸、小节末推进过门与级进低音过渡、旋律音区自适应避让与同步延音踏板。
    """
    cfg = STYLES.get(style, STYLES["pop"])
    sh = max(-24, min(24, int(octave_shift)))
    # 旋律音区自适应避让：高潮时略放宽上界增强辉煌感，但始终低于旋律 >=2 半音绝不撞音
    hi_bonus = 3 if energy >= 0.74 else 0
    mel_cap = (mel_lo - 2) if (mel_lo is not None and mel_lo >= 58) else (71 + hi_bonus)
    rh_hi = max(58, min(92, min(69 + hi_bonus + sh, mel_cap + (sh if sh < 0 else 0))))
    rh_lo = max(32, min(rh_hi - 10, 50 + sh))
    lh_lo = max(24, min(68, 38 + sh))
    lh_hi = max(lh_lo + 11, min(80, 51 + sh))

    rh = voice_lead(pcs, prev_voicing, lo=rh_lo, hi=rh_hi)
    low_pc = bass_pc if bass_pc is not None else pcs[0]
    lh = _piano_bass(low_pc, lo=lh_lo, hi=lh_hi)
    if lh >= rh[0] - 2 and lh - 12 >= 24:
        lh -= 12

    ev_mark = len(track.events)
    slot_end = start + dur

    # 末小节：温暖深沉的八度低音 + 缓缓滚奏展开收尾和弦 + 高音点睛共鸣
    if is_final:
        deep_lh = lh - 12 if lh - 12 >= 31 else lh
        final_notes = sorted(set([deep_lh, lh] + rh))
        _piano_hit(track, start, max(0.6, dur * 0.96), final_notes,
                   54, rng, tempo, jitter=2.5, roll_ms=30.0)
        _pedalize_slot(track, ev_mark, slot_end, is_final=True)
        return rh

    # 四层情绪推进分级：随 energy 自然演进，让听众明确听出「起→承→转→高潮」
    tier = 1 if energy < 0.39 else (2 if energy < 0.59 else (3 if energy < 0.74 else 4))

    # 活跃度与乐句呼吸弧线
    move = cfg["move"] + (energy - 0.5) * 0.34 + (0.48 - density) * 0.45
    move = max(0.0, min(1.0, move))
    if texture in ("block", "half", "broken", "flowing", "guofeng"):
        mode = texture
    elif cfg["piano"] in ("flowing", "guofeng"):
        mode = cfg["piano"]
    else:
        mode = "block" if move < 0.25 else ("half" if move < 0.62 else "broken")

    # 宽广真实的演奏力度动态（Tier 1 温柔 42..52 → Tier 4 高潮饱满 72..86）
    arch = 4.0 * phrase_pos * (1.0 - phrase_pos)
    push_boost = 4 if is_push else 0
    vel_base = int(max(36, min(86, 36 + energy * 40 + arch * 6 + push_boost)))
    arp_hi = min(74 + hi_bonus + sh, mel_cap) if sh <= 0 else min(86, 74 + sh)
    arp = _open_arp_notes(lh, pcs, hi_cap=max(lh + 12, arp_hi))
    # 低音八度柱石：中后段推进与高潮自动加厚低音八度，主歌开头保持干净单低音
    deep_lh = lh - 12 if (lh - 12 >= 29 and tier >= 3) else lh
    bass_pillar = sorted({deep_lh, lh}) if deep_lh < lh else (sorted({lh, arp[1]}) if tier >= 2 else [lh])
    inner_full = sorted(set(rh[:4])) if rh else [arp[1], arp[2], arp[3]]
    inner_dyad = sorted(set([inner_full[0], inner_full[-1]])) if len(inner_full) >= 2 else inner_full
    inner_upper = sorted(set(inner_full[-2:])) if len(inner_full) >= 2 else inner_full
    # 高潮声部增厚：叠加高八度根/五音（严格不越过 mel_cap）
    climax_chord = sorted(set(inner_full + ([arp[3]] if arp[3] <= rh_hi else []) + ([arp[4]] if arp[4] <= rh_hi else [])))

    # 辅助：小节末推进低音过渡音（级进滑入下一小节低音）
    def _emit_push_bass(at_t: float, d_beat: float, vel_p: int) -> None:
        if next_bass_pc is None or (next_bass_pc % 12) == (low_pc % 12):
            return
        nb = _piano_bass(next_bass_pc, lo=lh_lo, hi=lh_hi)
        appr = _diatonic_approach(lh, nb, scale_pcs)
        if appr != lh:
            _piano_hit(track, at_t, d_beat, [appr], vel_p, rng, tempo, jitter=3.0)

    # ---------------- 3/4 华尔兹 ----------------
    if meter[0] == 3 and meter[1] == 4 and dur >= 2.5:
        if tier == 1 and mode != "broken":
            # 铺垫：轻柔宽广的滚奏 1 拍 + 温柔 3 拍呼应
            _piano_hit(track, start, 1.92, sorted(set([lh] + inner_dyad)), vel_base,
                       rng, tempo, jitter=3.5, roll_ms=22.0)
            _piano_hit(track, start + 2.0, 0.88, inner_upper, vel_base - 6, rng, tempo, jitter=5.0)
        elif tier >= 4:
            # 高潮华尔兹：深沉八度低音 + 饱满双拍推进和弦 + 流动连接
            _piano_hit(track, start, 0.96, bass_pillar, vel_base + 6, rng, tempo, jitter=3.0)
            _piano_hit(track, start + 0.5, 0.48, [arp[1], arp[2]], vel_base - 2, rng, tempo, jitter=4.0)
            _piano_hit(track, start + 1.0, 0.92, climax_chord, vel_base + 3, rng, tempo, jitter=4.0, roll_ms=10.0)
            _piano_hit(track, start + 1.5, 0.48, [arp[3]], vel_base - 3, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 2.0, 0.50, climax_chord, vel_base + 1, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 2.5, 0.44, inner_upper, vel_base + (3 if is_push else -3), rng, tempo, jitter=4.5)
            if is_push:
                _emit_push_bass(start + 2.5, 0.44, vel_base)
        elif mode == "block":
            _piano_hit(track, start, min(dur * 0.92, 2.80), sorted(set(bass_pillar + inner_full)),
                       vel_base + 1, rng, tempo, jitter=4.0, roll_ms=18.0)
            _piano_hit(track, start + 2.0, 0.85, inner_upper, vel_base - 6, rng, tempo, jitter=5.0)
        elif mode in ("flowing", "guofeng", "broken"):
            _piano_hit(track, start, 0.95, bass_pillar, vel_base + 4, rng, tempo, jitter=3.5)
            _piano_hit(track, start + 0.5, 0.48, [arp[1]], vel_base - 4, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 1.0, 0.95, inner_full, vel_base, rng, tempo, jitter=4.5, roll_ms=8.0)
            _piano_hit(track, start + 1.5, 0.48, [arp[3]], vel_base - 5, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 2.0, 0.88, inner_dyad, vel_base - 2, rng, tempo, jitter=5.0)
            _piano_hit(track, start + 2.5, 0.44, [arp[2]] if not is_push else inner_upper,
                       vel_base + (2 if is_push else -6), rng, tempo, jitter=5.0)
            if is_push:
                _emit_push_bass(start + 2.5, 0.44, vel_base - 2)
        else:
            _piano_hit(track, start, 0.96, bass_pillar, vel_base + 4, rng, tempo, jitter=3.5)
            _piano_hit(track, start + 1.0, 0.88, inner_full, vel_base - 1, rng, tempo, jitter=5.0)
            _piano_hit(track, start + 2.0, 0.84, inner_dyad, vel_base - 4, rng, tempo, jitter=5.0)
            if is_push:
                _emit_push_bass(start + 2.5, 0.44, vel_base - 2)
        _pedalize_slot(track, ev_mark, slot_end, is_final=False)
        return rh

    # ---------------- 6/8 复合二拍 ----------------
    if meter == (6, 8) and dur >= 2.5:
        if tier == 1:
            _piano_hit(track, start, 1.44, sorted(set([lh] + inner_dyad)), vel_base,
                       rng, tempo, 3.5, roll_ms=20.0)
            _piano_hit(track, start + 1.5, 1.40, sorted(set([arp[1]] + inner_upper)), vel_base - 5,
                       rng, tempo, 4.5, roll_ms=14.0)
        elif tier >= 4:
            _piano_hit(track, start, 0.96, bass_pillar, vel_base + 6, rng, tempo, 3.0)
            _piano_hit(track, start + 0.5, 0.48, climax_chord, vel_base + 2, rng, tempo, 4.0)
            _piano_hit(track, start + 1.0, 0.48, [arp[3], arp[4]], vel_base - 1, rng, tempo, 4.5)
            _piano_hit(track, start + 1.5, 0.96, sorted(set([lh] + climax_chord)), vel_base + 4, rng, tempo, 3.5, roll_ms=8.0)
            _piano_hit(track, start + 2.0, 0.48, inner_full, vel_base, rng, tempo, 4.5)
            _piano_hit(track, start + 2.5, 0.45, inner_upper, vel_base + (3 if is_push else -2), rng, tempo, 4.5)
            if is_push:
                _emit_push_bass(start + 2.5, 0.44, vel_base)
        elif mode == "block":
            _piano_hit(track, start, 1.42, sorted(set([lh] + inner_full)), vel_base + 1,
                       rng, tempo, 4.5, roll_ms=16.0)
            _piano_hit(track, start + 1.5, 1.40, sorted(set([arp[1]] + inner_full)), vel_base - 3,
                       rng, tempo, 5.0, roll_ms=12.0)
        elif mode == "half":
            _piano_hit(track, start, 0.95, bass_pillar, vel_base + 4, rng, tempo, 3.5)
            _piano_hit(track, start + 0.5, 0.48, inner_full, vel_base - 2, rng, tempo, 5.0)
            _piano_hit(track, start + 1.0, 0.46, inner_upper, vel_base - 5, rng, tempo, 5.0)
            _piano_hit(track, start + 1.5, 0.95, [arp[1], arp[2]], vel_base + 1, rng, tempo, 3.5)
            _piano_hit(track, start + 2.0, 0.48, inner_full, vel_base - 2, rng, tempo, 5.0)
            _piano_hit(track, start + 2.5, 0.46, inner_upper, vel_base - 4, rng, tempo, 5.0)
        else:
            _piano_hit(track, start, 0.95, bass_pillar, vel_base + 4, rng, tempo, 3.5)
            _piano_hit(track, start + 0.5, 0.48, [arp[1], arp[2]], vel_base - 2, rng, tempo, 4.5)
            _piano_hit(track, start + 1.0, 0.48, inner_upper, vel_base - 4, rng, tempo, 4.5)
            _piano_hit(track, start + 1.5, 0.95, inner_full, vel_base + 1, rng, tempo, 4.0, roll_ms=8.0)
            _piano_hit(track, start + 2.0, 0.48, [arp[2]], vel_base - 4, rng, tempo, 4.5)
            _piano_hit(track, start + 2.5, 0.46, inner_dyad, vel_base - 4, rng, tempo, 4.5)
        _pedalize_slot(track, ev_mark, slot_end, is_final=False)
        return rh

    # ---------------- 4/4、2/4 及任意槽位：四层情绪演进 ----------------
    # Tier 1 铺垫诉说（所有抒情/流行/古风自动进入留白呼吸感，不再一上来就满打满算）
    if tier == 1 and mode in ("flowing", "half", "block", "guofeng") and dur >= 1.8:
        open_ch = sorted(set([lh, arp[1], arp[2], arp[4]])) if mode == "guofeng" else sorted(set([lh] + inner_dyad))
        if dur >= 3.5:
            _piano_hit(track, start, 2.40, open_ch, vel_base + 1, rng, tempo, jitter=3.0, roll_ms=22.0)
            _piano_hit(track, start + 1.5, 0.95, [arp[3]], vel_base - 6, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 2.5, 1.35, inner_upper, vel_base - 4, rng, tempo, jitter=4.5, roll_ms=10.0)
            if is_push:
                _piano_hit(track, start + 3.5, 0.45, inner_full, vel_base + 2, rng, tempo, jitter=4.0)
                _emit_push_bass(start + 3.5, 0.45, vel_base - 1)
        else:
            _piano_hit(track, start, dur * 0.90, open_ch, vel_base, rng, tempo, jitter=3.0, roll_ms=18.0)
            if dur >= 2.0:
                _piano_hit(track, start + 1.0, 0.88, inner_upper, vel_base - 5, rng, tempo, jitter=4.5)
                if is_push:
                    _emit_push_bass(start + 1.5, 0.45, vel_base - 2)
        _pedalize_slot(track, ev_mark, slot_end, is_final=False)
        return rh

    # Tier 4 高潮爆发（双手深低音八度柱石 + 强劲切分推进 + 饱满高潮和弦 + 句末十六分/八分强推）
    if tier >= 4 and mode != "guofeng" and dur >= 1.8:
        if dur >= 3.5:
            # 1 拍重低音八度 + 饱满高潮和弦，2 拍反拍切分推进，3 拍重申，4 拍渐强推入下一小节
            _piano_hit(track, start, 0.95, bass_pillar, vel_base + 7, rng, tempo, jitter=2.8)
            _piano_hit(track, start, 0.95, climax_chord, vel_base + 4, rng, tempo, jitter=3.5, roll_ms=8.0)
            _piano_hit(track, start + 0.5, 0.48, [arp[1], arp[2]], vel_base - 1, rng, tempo, jitter=4.0)
            _piano_hit(track, start + 1.0, 0.52, climax_chord, vel_base + 3, rng, tempo, jitter=4.0)
            _piano_hit(track, start + 1.5, 0.55, inner_upper, vel_base + 2, rng, tempo, jitter=4.0)
            _piano_hit(track, start + 2.0, 0.95, bass_pillar, vel_base + 5, rng, tempo, jitter=3.0)
            _piano_hit(track, start + 2.5, 0.52, climax_chord, vel_base + 4, rng, tempo, jitter=4.0, roll_ms=7.0)
            if is_push:
                # 高潮句末强推：3.0 / 3.5 / 3.75 渐强三连推 + 过渡低音
                _piano_hit(track, start + 3.0, 0.48, inner_full, vel_base + 3, rng, tempo, jitter=3.5)
                _piano_hit(track, start + 3.5, 0.24, climax_chord, vel_base + 6, rng, tempo, jitter=3.0)
                _piano_hit(track, start + 3.75, 0.22, sorted(set(inner_upper + [arp[4]])), vel_base + 8, rng, tempo, jitter=2.8)
                _emit_push_bass(start + 3.5, 0.45, vel_base + 4)
            else:
                _piano_hit(track, start + 3.0, 0.50, [arp[1], arp[3]], vel_base, rng, tempo, jitter=4.0)
                _piano_hit(track, start + 3.5, 0.45, climax_chord, vel_base + 4, rng, tempo, jitter=4.0)
        else:
            _piano_hit(track, start, 0.92, bass_pillar, vel_base + 6, rng, tempo, jitter=3.0)
            _piano_hit(track, start, 0.92, climax_chord, vel_base + 3, rng, tempo, jitter=3.5, roll_ms=8.0)
            _piano_hit(track, start + 0.5, 0.46, [arp[1], arp[2]], vel_base - 1, rng, tempo, jitter=4.0)
            _piano_hit(track, start + 1.0, 0.50, climax_chord, vel_base + 3, rng, tempo, jitter=4.0)
            if dur >= 2.0:
                _piano_hit(track, start + 1.5, 0.45, inner_upper, vel_base + (5 if is_push else 2), rng, tempo, jitter=4.0)
                if is_push:
                    _emit_push_bass(start + 1.5, 0.45, vel_base + 3)
        _pedalize_slot(track, ev_mark, slot_end, is_final=False)
        return rh

    if mode == "block":
        # 音乐会/声乐伴奏厚实柱式和弦（四部和声柱 + 温柔内声部律动呼吸 + 推进推拍）
        if dur >= 3.5:
            _piano_hit(track, start, 1.92, sorted(set(bass_pillar + inner_full)), vel_base + 2,
                       rng, tempo, jitter=3.5, roll_ms=14.0 if tier < 3 else 8.0)
            _piano_hit(track, start + 1.0, 0.90, inner_dyad, vel_base - 5, rng, tempo, jitter=5.0)
            _piano_hit(track, start + 2.0, 1.90, sorted(set([lh] + inner_full)), vel_base + 1,
                       rng, tempo, jitter=4.0, roll_ms=10.0 if tier < 3 else 6.0)
            _piano_hit(track, start + 3.0, 0.50 if is_push else 0.88, inner_upper, vel_base - 3, rng, tempo, jitter=5.0)
            if is_push:
                _piano_hit(track, start + 3.5, 0.45, inner_full, vel_base + 3, rng, tempo, jitter=4.0)
                _emit_push_bass(start + 3.5, 0.45, vel_base + 1)
        elif dur >= 1.8:
            _piano_hit(track, start, dur * 0.92, sorted(set(bass_pillar + inner_full)), vel_base + 1,
                       rng, tempo, jitter=3.5, roll_ms=12.0)
            _piano_hit(track, start + 1.0, max(0.35, dur - 1.08), inner_dyad, vel_base - 4,
                       rng, tempo, jitter=5.0)
            if is_push and dur >= 2.0:
                _piano_hit(track, start + 1.5, 0.45, inner_upper, vel_base + 2, rng, tempo, jitter=4.0)
                _emit_push_bass(start + 1.5, 0.45, vel_base)
        else:
            _piano_hit(track, start, max(0.25, dur - 0.08), sorted(set([lh] + inner_full)), vel_base,
                       rng, tempo, jitter=4.0, roll_ms=10.0)

    elif mode == "guofeng":
        # 古风雅韵双手钢琴织体：随 tier 从空灵点彩演进至流水大滚奏与磅礴五声浪涌
        open_ch = sorted(set(([deep_lh] if tier >= 3 else []) + [lh, arp[1], arp[2], arp[4]]))
        open_hi = sorted(set([arp[2], arp[4]])) if arp[4] != arp[2] else sorted(set([arp[1], arp[3]]))
        open_mid = sorted(set([arp[1], arp[2], arp[3]]))
        if dur >= 3.5:
            _piano_hit(track, start, 1.45, open_ch, vel_base + 4, rng, tempo, jitter=3.5,
                       roll_ms=22.0 if tier <= 2 else 15.0)
            _piano_hit(track, start + 0.5, 0.50, [arp[1]], vel_base - 5, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 1.0, 0.90, open_hi, vel_base - 1, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 1.5, 0.48, [arp[3]], vel_base - 5, rng, tempo, jitter=5.0)
            _piano_hit(track, start + 2.0, 1.45, sorted(set(bass_pillar + [arp[1]])), vel_base + 2, rng, tempo, jitter=4.0)
            _piano_hit(track, start + 2.5, 0.90, open_mid, vel_base, rng, tempo, jitter=4.5, roll_ms=10.0)
            if tier >= 3 or is_push:
                _piano_hit(track, start + 3.0, 0.48, [arp[2], arp[3]], vel_base + 1, rng, tempo, jitter=4.5)
                _piano_hit(track, start + 3.5, 0.45, open_hi, vel_base + 3, rng, tempo, jitter=4.5)
                if is_push:
                    _emit_push_bass(start + 3.5, 0.45, vel_base)
            else:
                _piano_hit(track, start + 3.5, 0.45, open_hi, vel_base - 4, rng, tempo, jitter=5.0)
        elif dur >= 1.8:
            _piano_hit(track, start, 1.05, open_ch[:4], vel_base + 3, rng, tempo, jitter=3.5, roll_ms=16.0)
            _piano_hit(track, start + 1.0, 0.88, open_mid, vel_base - 1, rng, tempo, jitter=4.5, roll_ms=8.0)
            if dur >= 2.0:
                _piano_hit(track, start + 1.5, 0.44, [arp[4]], vel_base + (2 if is_push else -5), rng, tempo, jitter=5.0)
                if is_push:
                    _emit_push_bass(start + 1.5, 0.44, vel_base)
        else:
            _piano_hit(track, start, max(0.25, dur - 0.06), open_ch[:3], vel_base, rng, tempo, jitter=4.0, roll_ms=12.0)

    elif mode == "flowing":
        # 专业流行/抒情双手钢琴织体：Tier 2 温柔流水 → Tier 3 切分推进（2.5/3.5 反拍强推）
        variant = 0 if tier >= 3 else rng.choice((0, 1, 2))
        if dur >= 3.5:
            _piano_hit(track, start, 1.40, bass_pillar, vel_base + 5, rng, tempo, jitter=3.5)
            _piano_hit(track, start + 0.5, 0.55, [arp[1]], vel_base - 3, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 1.0, 0.95, inner_full, vel_base + 2, rng, tempo, jitter=4.5, roll_ms=9.0)
            _piano_hit(track, start + 1.5, 0.50, [arp[4] if variant != 2 else arp[3]], vel_base - 4,
                       rng, tempo, jitter=4.5)
            if variant == 0:
                # 现代抒情切分推进：2.5 拍提前推入完整和弦 + 3.5 拍预推过门
                _piano_hit(track, start + 2.0, 0.55, bass_pillar if tier >= 3 else [arp[0], arp[2]], vel_base + 2, rng, tempo, jitter=4.0)
                _piano_hit(track, start + 2.5, 0.95, inner_full, vel_base + 3, rng, tempo, jitter=4.5, roll_ms=7.0)
                _piano_hit(track, start + 3.0, 0.50, [arp[1], arp[2]] if tier >= 3 else [arp[1]], vel_base - 2, rng, tempo, jitter=5.0)
                _piano_hit(track, start + 3.5, 0.46, inner_full if is_push else inner_upper,
                           vel_base + (4 if is_push else -2), rng, tempo, jitter=4.5)
            elif variant == 1:
                _piano_hit(track, start + 2.0, 0.95, [arp[1], arp[2]], vel_base, rng, tempo, jitter=4.0)
                _piano_hit(track, start + 2.5, 0.55, [arp[3]], vel_base - 5, rng, tempo, jitter=4.5)
                _piano_hit(track, start + 3.0, 0.88, inner_full, vel_base, rng, tempo, jitter=4.5, roll_ms=9.0)
                _piano_hit(track, start + 3.5, 0.46, inner_upper if is_push else [arp[4]],
                           vel_base + (3 if is_push else -5), rng, tempo, jitter=5.0)
            else:
                _piano_hit(track, start + 2.0, 1.00, sorted(set([lh] + inner_dyad)), vel_base + 1,
                           rng, tempo, jitter=4.0, roll_ms=10.0)
                _piano_hit(track, start + 2.5, 0.50, [arp[2]], vel_base - 5, rng, tempo, jitter=4.5)
                _piano_hit(track, start + 3.0, 0.50, inner_upper, vel_base - 2, rng, tempo, jitter=4.5)
                _piano_hit(track, start + 3.5, 0.46, inner_full if is_push else [arp[3]],
                           vel_base + (3 if is_push else -5), rng, tempo, jitter=5.0)
            if is_push:
                _emit_push_bass(start + 3.5, 0.46, vel_base + 1)
        elif dur >= 1.8:
            _piano_hit(track, start, 0.96, bass_pillar, vel_base + 4, rng, tempo, jitter=3.5)
            _piano_hit(track, start + 0.5, 0.50, [arp[1]], vel_base - 4, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 1.0, 0.88, inner_full, vel_base + 1, rng, tempo, jitter=4.5, roll_ms=8.0)
            if dur >= 2.0:
                _piano_hit(track, start + 1.5, 0.45, inner_full if is_push else inner_upper,
                           vel_base + (3 if is_push else -4), rng, tempo, jitter=5.0)
                if is_push:
                    _emit_push_bass(start + 1.5, 0.45, vel_base)
        else:
            _piano_hit(track, start, dur * 0.48, [lh], vel_base + 2, rng, tempo, jitter=3.5)
            _piano_hit(track, start + dur * 0.5, dur * 0.46, inner_full, vel_base - 1, rng, tempo, jitter=4.5)

    elif mode == "half":
        # 现代流行半分解和弦：随 tier 自动切换切分推进力度与句末过门
        cells = 2 if dur >= 3.5 else 1
        cell_dur = dur / cells
        variant = 2 if tier >= 3 else rng.choice((0, 1, 2))
        for ci in range(cells):
            cs = start + ci * cell_dur
            last_cell = (ci == cells - 1)
            b_hit = bass_pillar if ci == 0 else ([arp[1], arp[2]] if variant == 1 else [lh, arp[1]])
            v_cell = vel_base + (4 if ci == 0 else 0)
            if cell_dur >= 1.8:
                _piano_hit(track, cs, 0.96, b_hit, v_cell + 3, rng, tempo, jitter=3.5)
                if variant == 2:
                    _piano_hit(track, cs + 0.5, 0.52, [arp[1]], v_cell - 4, rng, tempo, jitter=5.0)
                    _piano_hit(track, cs + 1.0, 0.52, inner_full, v_cell + 2, rng, tempo, jitter=4.5, roll_ms=7.0)
                    _piano_hit(track, cs + 1.5, 0.45, inner_full if (last_cell and is_push) else inner_upper,
                               v_cell + (4 if (last_cell and is_push) else -2), rng, tempo, jitter=4.5)
                elif variant == 1:
                    _piano_hit(track, cs + 0.5, 0.52, inner_dyad, v_cell - 4, rng, tempo, jitter=4.5)
                    _piano_hit(track, cs + 1.0, 0.90, inner_full, v_cell + 1, rng, tempo, jitter=4.5, roll_ms=9.0)
                    if last_cell and is_push:
                        _piano_hit(track, cs + 1.5, 0.44, inner_upper, v_cell + 3, rng, tempo, jitter=4.5)
                else:
                    _piano_hit(track, cs + 1.0, 0.88, inner_full, v_cell + 1, rng, tempo, jitter=4.5, roll_ms=8.0)
                    if move > 0.36 or (last_cell and is_push):
                        _piano_hit(track, cs + 1.5, 0.44, inner_upper,
                                   v_cell + (3 if (last_cell and is_push) else -4), rng, tempo, jitter=5.0)
                if last_cell and is_push:
                    _emit_push_bass(cs + 1.5, 0.44, v_cell + 1)
            else:
                _piano_hit(track, cs, cell_dur * 0.48, [lh, arp[1]], v_cell + 1, rng, tempo, jitter=3.5)
                _piano_hit(track, cs + cell_dur * 0.5, cell_dur * 0.48, inner_full,
                           v_cell - 1, rng, tempo, jitter=4.5)

    else:
        # 轻快律动织体：低音跃动 + 清脆切分和弦柱 + 句末渐强推进
        if dur >= 3.5:
            _piano_hit(track, start, 0.48, bass_pillar, vel_base + 4, rng, tempo, jitter=3.5)
            _piano_hit(track, start + 0.5, 0.46, inner_full, vel_base + 1, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 1.0, 0.46, [arp[1]], vel_base - 3, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 1.5, 0.52, inner_full, vel_base + 2, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 2.0, 0.48, [lh, arp[1]], vel_base + 2, rng, tempo, jitter=3.5)
            _piano_hit(track, start + 2.5, 0.46, inner_dyad, vel_base, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 3.0, 0.46, [arp[2]], vel_base - 2, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 3.5, 0.45, inner_full, vel_base + (4 if is_push else 1), rng, tempo, jitter=4.5)
            if is_push:
                _emit_push_bass(start + 3.5, 0.45, vel_base + 2)
        elif dur >= 1.8:
            _piano_hit(track, start, 0.48, bass_pillar, vel_base + 3, rng, tempo, jitter=3.5)
            _piano_hit(track, start + 0.5, 0.46, inner_full, vel_base + 1, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 1.0, 0.46, [arp[1]], vel_base - 3, rng, tempo, jitter=4.5)
            _piano_hit(track, start + 1.5, 0.45, inner_dyad, vel_base + (3 if is_push else 0), rng, tempo, jitter=4.5)
            if is_push:
                _emit_push_bass(start + 1.5, 0.45, vel_base + 1)
        else:
            _piano_hit(track, start, dur * 0.48, [lh], vel_base + 2, rng, tempo, jitter=3.5)
            _piano_hit(track, start + dur * 0.5, dur * 0.46, inner_full, vel_base, rng, tempo, jitter=4.5)

    _pedalize_slot(track, ev_mark, slot_end, is_final=False)
    return rh


# ---------------------------------------------------------------- 贝斯

def _diatonic_approach(cur_b: int, next_b: int,
                       scale_pcs: set[int] | None) -> int:
    """找一个贴近 next_b 且属于当前调内音阶的经过音（绝不弹调外怪音）。"""
    # 候选：半音/全音上下相邻（优先调内全音，其次调内半音）
    candidates = [next_b - 2, next_b + 2, next_b - 1, next_b + 1]
    valid = [p for p in candidates if 33 <= p <= 52 and p != cur_b and p != next_b]
    if scale_pcs:
        in_scale = [p for p in valid if (p % 12) in scale_pcs]
        if in_scale:
            # 优先与 cur_b 过渡平顺（距离小）且靠近 next_b
            return min(in_scale, key=lambda p: (abs(p - next_b), abs(p - cur_b)))
    if valid:
        return min(valid, key=lambda p: abs(p - cur_b))
    return cur_b


def bass_slot(track: Track, start: float, dur: float, root_pc: int,
              style: str, rng: random.Random, tempo: int,
              next_root_pc: int | None = None, mode: str = "",
              meter: tuple[int, int] = (4, 4),
              scale_pcs: set[int] | None = None,
              is_final: bool = False, energy: float = 0.5) -> None:
    """贝斯：无重叠、调内经过音、全拍号适配，并随乐段情绪动态调节律动与力度。"""
    cfg = STYLES.get(style, STYLES["pop"])
    b = _bass_note(root_pc, lo=36, hi=47)
    fifth = b + 7 if b + 7 <= 52 else b - 5
    up = b + 12 if b + 12 <= 57 else fifth
    if mode in ("root", "root_fifth", "octave"):
        pass
    elif energy < 0.38:
        mode = "root"
    elif energy >= 0.76:
        mode = "octave" if cfg["bass"] != "root" else "root_fifth"
    else:
        mode = cfg["bass"]
    v_shift = int((energy - 0.5) * 16)

    if is_final:
        track.add(start, max(0.4, dur * 0.90), b, int(76 + rng.uniform(-2, 2)))
        return

    # 只有在和弦真正切换且槽位足够长时，才在末尾半拍加调内经过音
    add_approach = (next_root_pc is not None and (next_root_pc % 12) != (root_pc % 12)
                    and dur >= 2.0)
    avail = dur - 0.5 if add_approach else dur

    hits: list[tuple[float, float, int, int]] = []
    if meter[0] == 3 and meter[1] == 4 and dur >= 2.5:
        if mode == "root":
            hits.append((0.0, avail * 0.92, b, 76))
        elif mode == "root_fifth":
            hits.append((0.0, 1.88, b, 78))
            hits.append((2.0, min(0.88, avail - 2.02), fifth, 70))
        else:
            hits.append((0.0, 0.90, b, 80))
            hits.append((1.0, 0.88, up, 72))
            hits.append((2.0, min(0.88, avail - 2.02), fifth, 70))
    elif meter == (6, 8) and dur >= 2.5:
        if mode == "root":
            hits.append((0.0, avail * 0.92, b, 76))
        else:
            second = fifth if mode == "root_fifth" else up
            hits.append((0.0, 1.40, b, 78))
            hits.append((1.5, min(1.38, avail - 1.52), second, 71))
    else:
        if mode == "root":
            hits.append((0.0, max(0.2, avail - 0.06), b, 76))
        elif mode == "root_fifth":
            if dur >= 3.5:
                hits.append((0.0, 1.88, b, 78))
                hits.append((2.0, max(0.2, avail - 2.06), fifth, 71))
            else:
                half = dur * 0.5
                hits.append((0.0, half - 0.06, b, 78))
                hits.append((half, max(0.2, avail - half - 0.06), fifth, 70))
        else:  # octave
            if dur >= 3.5:
                hits.append((0.0, 0.90, b, 80))
                hits.append((1.0, 0.88, up, 73))
                hits.append((2.0, 0.90, b, 77))
                if avail > 3.05:
                    hits.append((3.0, max(0.2, avail - 3.06), up, 72))
            else:
                half = dur * 0.5
                hits.append((0.0, half - 0.06, b, 80))
                hits.append((half, max(0.2, avail - half - 0.06), up, 72))

    for off, d, pitch, vel in hits:
        if d > 0.08:
            track.add(start + off, d, pitch, int(max(30, min(115, vel + v_shift + rng.uniform(-3, 3)))))

    if add_approach:
        nb = _bass_note(next_root_pc, lo=36, hi=47)
        lead = _diatonic_approach(b, nb, scale_pcs)
        track.add(start + dur - 0.5, 0.42, lead, int(max(30, min(110, 64 + v_shift + rng.uniform(-3, 3)))))


# ---------------------------------------------------------------- 鼓组

def _drum_hit(track: Track, t: float, pitch: int, vel: int,
              rng: random.Random, tempo: int, jitter_ms: float = 0.0) -> None:
    when = max(0.0, t + (_jit(rng, tempo, jitter_ms) if jitter_ms else 0.0))
    track.add(when, 0.09, pitch, int(max(1, min(127, vel + rng.randint(-3, 3)))))


def drum_bar(track: Track, start: float, bar_len: float, style: str,
             rng: random.Random, tempo: int,
             fill: bool = False, crash: bool = False,
             meter: tuple[int, int] = (4, 4), mode: str = "",
             is_final: bool = False, energy: float = 0.5) -> None:
    """一小节的鼓。全拍号精准对齐，过门替换末拍不打架，末小节干净收尾。"""
    cfg = STYLES.get(style, STYLES["pop"])
    mode = mode if mode in ("pop", "ballad", "bright") else cfg["drum"]

    # 末小节：干净收尾（底鼓 + 镲片），不打喧闹的过门
    if is_final:
        _drum_hit(track, start, KICK, 88 if mode != "ballad" else 76, rng, tempo)
        _drum_hit(track, start, CRASH if mode != "ballad" else RIDE, 76, rng, tempo)
        return

    # 定义一拍长度和过门切入点（过门期间跳过原节奏，避免撞车）
    if meter == (6, 8):
        beat = 1.5                       # 复合拍一大拍 = 附点四分 (1.5 拍)
        fill_cut = bar_len - 1.0 if fill else bar_len + 1.0
    else:
        beat = bar_len / max(meter[0], 1)
        fill_cut = bar_len - beat if fill else bar_len + 1.0

    def add_groove(t: float, pitch: int, vel: int, jit: float = 0.0) -> None:
        if t < -1e-6 or t >= bar_len - 1e-4 or t >= fill_cut - 1e-4:
            return
        if crash and pitch == HAT and t < 1e-4:
            return                       # 第 1 拍有 crash 时不叠闭镲
        _drum_hit(track, start + t, pitch, vel, rng, tempo, jit)

    if crash:
        _drum_hit(track, start, CRASH, 84 if mode != "ballad" else 72, rng, tempo)

    v_boost = int((energy - 0.5) * 10)

    if meter == (3, 4):
        # 3/4 华尔兹
        add_groove(0.0, KICK, (92 if mode != "ballad" else 78) + v_boost)
        add_groove(beat, SNARE if mode != "ballad" else SIDESTICK,
                   (80 if mode != "ballad" else 68) + v_boost)
        if mode == "bright":
            add_groove(2 * beat, SNARE, 72 + v_boost)
        for i in range(6 if mode == "bright" else 3):
            step = beat / 2 if mode == "bright" else beat
            add_groove(i * step, HAT, 48 if i == 0 else 40, 5.0)

    elif meter == (2, 4):
        # 2/4 拍（绝不越过 2.0 拍）
        add_groove(0.0, KICK, (96 if mode != "ballad" else 82) + v_boost)
        add_groove(beat, SNARE if mode != "ballad" else SIDESTICK,
                   (86 if mode != "ballad" else 72) + v_boost)
        for i in range(4):
            add_groove(i * beat / 2, HAT, 50 if i % 2 == 0 else 38, 5.0)

    elif meter == (6, 8):
        # 6/8 拍（6 个八分音符，强拍在 0 和 1.5）
        add_groove(0.0, KICK, (92 if mode != "ballad" else 78) + v_boost)
        add_groove(1.5, SNARE if mode != "ballad" else SIDESTICK,
                   (80 if mode != "ballad" else 68) + v_boost)
        if mode == "bright" and rng.random() < 0.45:
            add_groove(1.0, KICK, 72 + v_boost, 3.0)
        for i in range(6):
            add_groove(i * 0.5, HAT, 50 if i in (0, 3) else 38, 5.0)

    elif mode == "ballad":
        add_groove(0.0, KICK, 82 + v_boost)
        add_groove(2 * beat, SIDESTICK if energy < 0.6 else SNARE, 74 + v_boost)
        if rng.random() < 0.4:
            add_groove(2.5 * beat, KICK, 66 + v_boost, 3.0)
        for i in range(4):
            add_groove(i * beat, RIDE if energy >= 0.65 else HAT,
                       44 if i % 2 == 0 else 36, 5.0)
        if rng.random() < 0.45:
            add_groove(3.5 * beat, HAT, 30, 5.0)

    elif mode == "bright":
        for t, v in ((0.0, 98), (1.5 * beat, 78), (2 * beat, 92)):
            add_groove(t, KICK, v + v_boost)
        for t in (1 * beat, 3 * beat):
            add_groove(t, SNARE, 90 + v_boost)
        for i in range(8):
            add_groove(i * beat / 2, HAT, 50 if i % 2 == 0 else 38, 5.0)
        if rng.random() < 0.25:
            add_groove(3.5 * beat, OPEN_HAT, 44, 5.0)

    else:  # pop
        add_groove(0.0, KICK, 98 + v_boost)
        add_groove(2 * beat, KICK, 90 + v_boost)
        if rng.random() < 0.32:
            add_groove(2.5 * beat, KICK, 68 + v_boost, 3.0)
        for t in (1 * beat, 3 * beat):
            add_groove(t, SNARE, 88 + v_boost)
        if rng.random() < 0.30:
            add_groove(3.75 * beat, SNARE, 28, 6.0)
        for i in range(8):
            add_groove(i * beat / 2, HAT, 50 if i % 2 == 0 else 40, 5.0)

    # 乐句末过门（多种变化，已让出末拍空间）
    if fill:
        base = start + fill_cut
        span = bar_len - fill_cut
        kind = rng.choice((0, 1, 2))
        if mode == "ballad":
            # 抒情轻过门
            _drum_hit(track, base, SNARE, 56, rng, tempo, 5.0)
            _drum_hit(track, base + span * 0.5, TOM1, 64, rng, tempo, 5.0)
            _drum_hit(track, base + span * 0.75, TOM2, 70, rng, tempo, 5.0)
        elif kind == 0:
            _drum_hit(track, base, SNARE, 66, rng, tempo, 4.0)
            _drum_hit(track, base + span * 0.25, SNARE, 74, rng, tempo, 4.0)
            _drum_hit(track, base + span * 0.50, TOM1, 82, rng, tempo, 4.0)
            _drum_hit(track, base + span * 0.75, TOM2, 88, rng, tempo, 4.0)
        elif kind == 1:
            _drum_hit(track, base, SNARE, 78, rng, tempo, 4.0)
            _drum_hit(track, base + span * 0.50, SNARE, 72, rng, tempo, 4.0)
            _drum_hit(track, base + span * 0.75, TOM3, 86, rng, tempo, 4.0)
        else:
            _drum_hit(track, base, TOM1, 76, rng, tempo, 4.0)
            _drum_hit(track, base + span * 0.33, TOM2, 82, rng, tempo, 4.0)
            _drum_hit(track, base + span * 0.67, TOM3, 88, rng, tempo, 4.0)


# ---------------------------------------------------------------- 弦乐铺底

def strings_slot(track: Track, start: float, dur: float, pcs: tuple[int, ...],
                 rng: random.Random, tempo: int, vel: int = 44,
                 prev_voicing: list[int] | None = None,
                 is_final: bool = False, energy: float = 0.5) -> list[int]:
    """弦乐铺底：带声部连接的柔和长音，低能量克制薄铺、高潮叠高八度宽广烘托。"""
    notes = voice_lead(pcs, prev_voicing, lo=50, hi=67 if energy < 0.72 else 71)
    if energy < 0.42:
        pad = sorted(set(notes[:3]))
    elif energy >= 0.74:
        pad = sorted(set(notes + [notes[0] + 12, notes[-1] + 12]))
    else:
        pad = sorted(set(notes + [notes[0] + 12]))
    ratio = 0.94 if is_final else 0.98
    for p in pad:
        track.add(start, max(0.25, dur * ratio), p,
                  int(max(18, min(92, vel + rng.uniform(-2, 2)))))
    return notes
