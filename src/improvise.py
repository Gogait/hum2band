"""即兴加花引擎（M3）：空隙检测 + 候选加花生成 + 规则打分采样

三条铁律（承立项书 §4.4）：
  1. 绝不抢旋律：只在休止空隙（≥1 拍）、句尾长音后半段（≥2 拍）、乐句交界处加花，
     且不得覆盖旋律起音，不得与旋律或和弦产生半音摩擦（b9 / 小二度）。
  2. 宁缺毋滥：每 8 小节硬上限控制（按 improv 档位调节），末小节只做轻收尾不做忙乱跑动。
  3. 同一 seed 完全复现，换 seed 出不同变奏（softmax 打分采样）。
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

import jianpu
from events import Event, Track


@dataclass
class Gap:
    bar: int
    start: float
    end: float
    kind: str                  # "rest" | "hold" | "phrase" | "interlude"
    chord_pcs: tuple[int, ...]
    next_pcs: tuple[int, ...] | None
    held_pitch: int | None = None
    next_mel_pitch: int | None = None


@dataclass
class Fill:
    bar: int
    beat: float
    kind: str                  # "arp" | "run" | "echo" | "pickup" | "interlude"
    notes: list[Event] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "bar": self.bar + 1,
            "beat": round(self.beat, 3),
            "kind": self.kind,
            "notes": len(self.notes),
        }


def _melody_notes(score) -> list:
    by_voice: dict[str, list] = {}
    for n in score.notes:
        if n.pitches:
            by_voice.setdefault(n.voice, []).append(n)
    if not by_voice:
        return []
    v = "RH" if "RH" in by_voice else max(by_voice, key=lambda k: len(by_voice[k]))
    return sorted(by_voice[v], key=lambda n: (n.start, n.dur))


def _chord_at(slots: list[tuple[float, float, object]], t: float):
    for i, (s, d, ch) in enumerate(slots):
        if s - 1e-6 <= t < s + d - 1e-6:
            nxt = slots[i + 1][2] if i + 1 < len(slots) else None
            return ch, nxt
    if slots:
        return slots[-1][2], None
    return None, None


def _bar_of(spans: list[tuple[float, float, tuple[int, int]]] | None,
            bar_len: float, t: float) -> int:
    if spans:
        return jianpu.bar_index_of(spans, t)
    return max(0, int(t / max(bar_len, 1e-6) + 1e-6))


def find_gaps(score, slots: list[tuple[float, float, object]],
              bar_len: float, bars: int,
              spans: list[tuple[float, float, tuple[int, int]]] | None = None) -> list[Gap]:
    """扫描旋律找出所有安全可加花的空隙窗口（含变拍支持与长休止间奏）。"""
    mel = _melody_notes(score)
    if not mel or not slots:
        return []
    total_beats = spans[-1][1] if spans else bars * bar_len
    last_bar_start = spans[-1][0] if spans else (bars - 1) * bar_len
    gaps: list[Gap] = []

    for idx, n in enumerate(mel):
        n_end = n.start + n.dur
        nxt = mel[idx + 1] if idx + 1 < len(mel) else None
        nxt_start = nxt.start if nxt is not None else total_beats
        nxt_pitch = max(nxt.pitches) if (nxt is not None and nxt.pitches) else None
        cur_pitch = max(n.pitches)

        # 1) 句尾长音：旋律持续 >= 2 拍，后半段可轻加花（避开最后一小节尾声）
        if n.dur >= 2.0 - 1e-6 and n.start < last_bar_start - 1e-6:
            win_start = n.start + max(1.0, n.dur * 0.5)
            win_end = min(n_end - 0.12, last_bar_start - 0.05)
            if win_end - win_start >= 0.75:
                ch, nch = _chord_at(slots, win_start)
                if ch is not None:
                    b = _bar_of(spans, bar_len, win_start)
                    gaps.append(Gap(
                        bar=b, start=win_start, end=win_end, kind="hold",
                        chord_pcs=ch.pcs, next_pcs=nch.pcs if nch else None,
                        held_pitch=cur_pitch, next_mel_pitch=nxt_pitch,
                    ))

        # 2) 休止空隙：长间奏（>= 3.5 拍）拆成优美钢琴间奏乐句；短休止（1~3.5 拍）做加花
        rest_len = nxt_start - n_end
        if rest_len >= 3.5 - 1e-6 and n_end < last_bar_start - 1e-6:
            # 按和声槽分段，让长间奏处钢琴右手自然唱出柔和过门旋律
            seg_t = n_end + 0.15
            seg_limit = min(nxt_start - 0.15, last_bar_start - 0.05)
            while seg_t + 1.5 <= seg_limit:
                seg_end = min(seg_limit, seg_t + 3.6)
                ch, nch = _chord_at(slots, seg_t)
                if ch is not None:
                    b = _bar_of(spans, bar_len, seg_t)
                    gaps.append(Gap(
                        bar=b, start=seg_t, end=seg_end, kind="interlude",
                        chord_pcs=ch.pcs, next_pcs=nch.pcs if nch else None,
                        held_pitch=None, next_mel_pitch=nxt_pitch,
                    ))
                seg_t += 4.0
        elif rest_len >= 1.0 - 1e-6 and n_end < last_bar_start - 1e-6:
            win_start = n_end + 0.08
            win_end = min(nxt_start - 0.10, last_bar_start - 0.05)
            if win_end - win_start >= 0.75:
                ch, nch = _chord_at(slots, win_start)
                if ch is not None:
                    b = _bar_of(spans, bar_len, win_start)
                    gaps.append(Gap(
                        bar=b, start=win_start, end=win_end, kind="rest",
                        chord_pcs=ch.pcs, next_pcs=nch.pcs if nch else None,
                        held_pitch=None, next_mel_pitch=nxt_pitch,
                    ))

    # 3) 乐句交界（每 4 小节末拍）若尚无窗口且此处旋律不忙，补一个过门窗口
    covered_bars = {g.bar for g in gaps}
    for b in range(3, bars - 1, 4):
        if b in covered_bars:
            continue
        b_hi = spans[b][1] if (spans and b < len(spans)) else (b + 1) * bar_len
        b_lo = spans[b][0] if (spans and b < len(spans)) else b * bar_len
        if b_hi - b_lo < 1.5:
            continue
        win_start = b_hi - 1.0
        win_end = b_hi - 0.08
        # 检查旋律在窗口内有没有起音
        busy = any(win_start - 0.15 <= m.start < win_end + 0.05 for m in mel)
        if busy:
            continue
        # 找出此时正响着的旋律音（若有）
        held = None
        for m in mel:
            if m.start <= win_start < m.start + m.dur:
                held = max(m.pitches)
                break
        nxt_p = None
        for m in mel:
            if m.start >= win_end:
                nxt_p = max(m.pitches)
                break
        ch, nch = _chord_at(slots, win_start)
        if ch is not None:
            gaps.append(Gap(
                bar=b, start=win_start, end=win_end, kind="phrase",
                chord_pcs=ch.pcs, next_pcs=nch.pcs if nch else None,
                held_pitch=held, next_mel_pitch=nxt_p,
            ))

    gaps.sort(key=lambda g: g.start)
    return gaps


def _scale_pitches(scale_pcs: set[int], lo: int, hi: int) -> list[int]:
    return [p for p in range(lo, hi + 1) if (p % 12) in scale_pcs]


def _chord_pitches(chord_pcs: tuple[int, ...], lo: int, hi: int) -> list[int]:
    s = {pc % 12 for pc in chord_pcs}
    return [p for p in range(lo, hi + 1) if (p % 12) in s]


def _safe_pitch(p: int, chord_pcs: tuple[int, ...], held_pitch: int | None) -> bool:
    """检查音高是否安全：无 b9 / 小二度冲突，不与持续旋律音打架。"""
    pc = p % 12
    # 绝不比和弦音高半音（b9 刺耳）
    if pc not in chord_pcs and any((pc - c) % 12 == 1 for c in chord_pcs):
        return False
    if held_pitch is not None:
        diff = abs(p - held_pitch)
        if diff < 3:                           # 同音或二度碰撞
            return False
        if (p - held_pitch) % 12 in (1, 11):   # 跨八度小二度/大七度摩擦
            return False
    return True


def _candidates_for_gap(gap: Gap, scale_pcs: set[int], style: str,
                        tempo: int, rng: random.Random,
                        energy: float = 0.5,
                        rising_next: bool = False) -> list[tuple[str, list[Event]]]:
    """为一个空隙生成 3~5 个风格与情绪层级匹配、绝不冲突的候选加花。"""
    span = gap.end - gap.start
    if span < 0.7:
        return []

    # 选择音区：若旋律正拖长音，加花避开它（高潮时可略向高音区舒展，低潮保持温柔中音）
    if gap.held_pitch is not None:
        hi = min(76 if energy >= 0.72 else 74, gap.held_pitch - 3)
        lo = max(53, hi - 14)
    else:
        lo, hi = (57, 77) if energy >= 0.70 else (57, 73)
    if hi - lo < 6:
        lo, hi = 52, 65

    c_notes = [p for p in _chord_pitches(gap.chord_pcs, lo, hi)
               if _safe_pitch(p, gap.chord_pcs, gap.held_pitch)]
    s_notes = [p for p in _scale_pitches(scale_pcs, lo, hi)
               if _safe_pitch(p, gap.chord_pcs, gap.held_pitch)]
    if len(c_notes) < 2:
        return []

    # 步长与力度随情绪能量自然推进：铺垫用慢八分轻触，推进/高潮用流畅十六分渐强扫弦跑动
    fast = (
        style == "bright"
        or rising_next
        or (energy >= 0.68 and tempo <= 118 and span >= 0.9)
        or (style == "pop" and tempo <= 108 and span >= 1.2)
    )
    step = 0.25 if (fast and span >= 0.95 and (rising_next or energy >= 0.68 or rng.random() < 0.45)) else 0.5
    max_n = min(8 if (rising_next or energy >= 0.72) else 6, max(2, int(span / step)))
    vel_base = int(max(36, min(72, (38 if gap.kind == "hold" else 42) + energy * 24 + (4 if rising_next else 0))))
    out: list[tuple[str, list[Event]]] = []

    # 候选 1：上行渐强和弦琶音（经典钢琴推进加花；高潮/乐段跃升前可扫至 6~7 音）
    if len(c_notes) >= 3:
        n_cnt = min(max_n, len(c_notes), 7 if (rising_next or energy >= 0.72) else 5)
        start_idx = max(0, min(len(c_notes) - n_cnt, len(c_notes) // 4))
        seq = c_notes[start_idx:start_idx + n_cnt]
        # 靠齐空隙末尾，自然引入下一句
        t0 = gap.end - len(seq) * step
        if t0 < gap.start:
            t0 = gap.start
        evs = []
        for i, p in enumerate(seq):
            t = t0 + i * step
            if t + 0.08 > gap.end:
                break
            d = min(step * 1.18, gap.end - t)
            v = vel_base + int((i / max(1, len(seq) - 1)) * (11 if rising_next else 7))
            evs.append(Event(t, d, p, min(80, v)))
        if len(evs) >= 2:
            out.append(("arp", evs))

    # 候选 2：下行轻盈琶音（抒情温柔感）
    if len(c_notes) >= 3:
        n_cnt = min(max_n, len(c_notes), 4)
        seq = list(reversed(c_notes[-n_cnt:]))
        t0 = gap.start + min(0.25, max(0.0, span - len(seq) * step))
        evs = []
        for i, p in enumerate(seq):
            t = t0 + i * step
            if t + 0.08 > gap.end:
                break
            d = min(step * 1.15, gap.end - t)
            v = vel_base + 4 - i * 2
            evs.append(Event(t, d, p, max(32, v)))
        if len(evs) >= 2:
            out.append(("arp", evs))

    # 候选 3：调内音阶跑动（导向下一个和弦音或下一句起点）
    if len(s_notes) >= 4:
        target = None
        if gap.next_pcs:
            nxt_c = _chord_pitches(gap.next_pcs, lo, hi)
            if nxt_c:
                target = nxt_c[len(nxt_c) // 2]
        if target is None:
            target = c_notes[-1]
        # 找最接近 target 的音阶索引，向前倒推 3~4 步形成级进跑动
        ti = min(range(len(s_notes)), key=lambda i: abs(s_notes[i] - target))
        n_cnt = min(max_n, 4)
        if ti >= n_cnt:
            seq = s_notes[ti - n_cnt:ti]            # 上行级进接近
        elif ti + n_cnt < len(s_notes):
            seq = list(reversed(s_notes[ti + 1:ti + 1 + n_cnt]))  # 下行级进接近
        else:
            seq = s_notes[:n_cnt]
        t0 = gap.end - len(seq) * step
        if t0 < gap.start:
            t0 = gap.start
        evs = []
        for i, p in enumerate(seq):
            t = t0 + i * step
            if t + 0.08 > gap.end:
                break
            d = min(step * 0.92, gap.end - t)
            v = vel_base - 2 + i * 2
            evs.append(Event(t, d, p, max(32, min(64, v))))
        if len(evs) >= 2:
            out.append(("run", evs))

    # 候选 4：精致两音/三音回声（不喧宾夺主，适合任何风格）
    if len(c_notes) >= 2:
        p1 = c_notes[len(c_notes) // 2]
        p2 = c_notes[min(len(c_notes) - 1, len(c_notes) // 2 + 1)]
        e_step = 0.5
        if span >= 1.0:
            t0 = gap.end - 1.0
            evs = [
                Event(t0, 0.45, p1, vel_base - 2),
                Event(t0 + e_step, min(0.48, gap.end - (t0 + e_step)), p2, vel_base + 2),
            ]
            out.append(("echo", evs))

    # 候选 5：长休止间奏的歌唱性高音区抒情乐句（拱形呼吸，如真人钢琴间奏）
    if gap.kind == "interlude" and len(c_notes) >= 3 and span >= 1.8:
        hi_c = [p for p in _chord_pitches(gap.chord_pcs, 60, 77)
                if _safe_pitch(p, gap.chord_pcs, None)]
        hi_s = [p for p in _scale_pitches(scale_pcs, 60, 77)
                if _safe_pitch(p, gap.chord_pcs, None)]
        pool = hi_c if len(hi_c) >= 3 else c_notes
        if len(pool) >= 3:
            # 轻盈上行再缓缓落回：0.5 + 0.5 + 1.0 + 0.5 + 1.0
            mid = len(pool) // 2
            p0 = pool[max(0, mid - 1)]
            p1 = pool[mid]
            p2 = pool[min(len(pool) - 1, mid + 1)]
            # 尽量选一个调内级进过渡音连回 p1
            pass_p = next((p for p in hi_s if p1 < p < p2), p1)
            motif = [(0.0, 0.48, p0, 52), (0.5, 0.48, p1, 56),
                     (1.0, 0.95, p2, 60), (2.0, 0.48, pass_p, 54),
                     (2.5, 0.95, p1, 50)]
            evs = []
            for off, d, p, v in motif:
                t = gap.start + off
                if t + 0.15 > gap.end:
                    break
                evs.append(Event(t, min(d, gap.end - t), p, v))
            if len(evs) >= 3:
                out.append(("interlude", evs))

    return out


def _score_candidate(kind: str, evs: list[Event], gap: Gap, style: str) -> float:
    """给候选加花打分（越高越好）。"""
    score = 0.0
    if not evs:
        return -10.0
    # 首音和尾音落在和弦音上加分
    if (evs[0].pitch % 12) in gap.chord_pcs:
        score += 1.5
    if (evs[-1].pitch % 12) in gap.chord_pcs:
        score += 1.0
    # 尾音自然衔接到下一个和弦音加分
    if gap.next_pcs:
        nxt_set = set(gap.next_pcs)
        dist = min(
            (min((evs[-1].pitch - pc) % 12, (pc - evs[-1].pitch) % 12) for pc in nxt_set),
            default=6,
        )
        if dist in (1, 2):
            score += 1.6
    # 风格偏好
    if gap.kind == "interlude" and kind == "interlude":
        score += 2.6
    if style in ("ballad", "lyrical", "guofeng") and kind in ("arp", "echo", "interlude"):
        score += 1.3
    elif style == "bright" and kind in ("run", "arp"):
        score += 1.0
    elif style == "pop" and kind in ("arp", "run", "echo"):
        score += 0.8
    # 句界优先跑动/琶音
    if gap.kind == "phrase" and kind in ("run", "arp"):
        score += 0.8
    # 大跳扣分
    for a, b in zip(evs, evs[1:]):
        if abs(b.pitch - a.pitch) > 9:
            score -= 1.5
    return score


def _softmax_pick(scored: list[tuple[float, str, list[Event]]],
                  rng: random.Random, temp: float = 0.9) -> tuple[str, list[Event]]:
    mx = max(s for s, _, _ in scored)
    weights = [math.exp((s - mx) / max(temp, 0.1)) for s, _, _ in scored]
    total = sum(weights)
    r = rng.random() * total
    acc = 0.0
    for w, (_, kind, evs) in zip(weights, scored):
        acc += w
        if r <= acc:
            return kind, evs
    return scored[0][1], scored[0][2]


def add_piano_fills(piano: Track, score, slots: list[tuple[float, float, object]],
                    bar_len: float, bars: int, scale_pcs: set[int],
                    style: str, rng: random.Random,
                    improv: float = 0.5,
                    spans: list[tuple[float, float, tuple[int, int]]] | None = None,
                    energies: list[float] | None = None) -> list[Fill]:
    """在钢琴轨的旋律空隙处添加随情绪推进的即兴加花，返回本次添加的 Fill 记录。

    improv: 0.0 = 关闭，0.5 = 适中（每 8 小节最多 2~3 次），1.0 = 活跃（每 8 小节最多 4~5 次）。
    """
    improv = max(0.0, min(1.0, float(improv)))
    if improv <= 1e-4 or piano is None:
        return []

    gaps = find_gaps(score, slots, bar_len, bars, spans=spans)
    if not gaps:
        return []

    # 8 小节预算上限，防止过度炫技
    max_per_8 = 2 if improv < 0.4 else (3 if improv < 0.75 else 5)
    prob = 0.45 + 0.45 * improv

    fills: list[Fill] = []
    used_per_window: dict[int, int] = {}
    last_fill_bar = -99

    for gap in gaps:
        win8 = gap.bar // 8
        e_now = energies[gap.bar] if (energies and 0 <= gap.bar < len(energies)) else 0.52
        e_nxt = energies[gap.bar + 1] if (energies and 0 <= gap.bar + 1 < len(energies)) else e_now
        rising_next = (e_nxt > e_now + 0.07) or (gap.bar % 4 == 3 and e_now >= 0.52)

        # 长间奏乐句或推向高潮前的乐句交界允许突破冷却，增强推进感
        if gap.kind != "interlude" and not (rising_next and gap.kind == "phrase"):
            if used_per_window.get(win8, 0) >= max_per_8:
                continue
            if gap.bar - last_fill_bar <= 1 and improv < 0.85:
                continue
        # 低能量开头克制加花，高潮/乐段跃升前提高推进加花概率
        if gap.kind == "interlude":
            p_use = 0.88
        else:
            p_use = prob + (0.18 if rising_next else 0.0) + (0.12 if gap.kind in ("rest", "phrase") else -0.05)
            if e_now < 0.36:
                p_use *= 0.65
        if rng.random() > p_use:
            continue

        cands = _candidates_for_gap(
            gap, scale_pcs, style, score.tempo, rng,
            energy=e_now, rising_next=rising_next,
        )
        if not cands:
            continue
        scored = [(_score_candidate(k, evs, gap, style), k, evs) for k, evs in cands]
        kind, evs = _softmax_pick(scored, rng, temp=0.85)

        # 写入钢琴轨前处理同音高冲突：
        #   - 若伴奏长音已响 >= 0.25 拍，先抬指释放再弹加花音；
        #   - 若与加花同拍撞音，则让加花接管该琴键（移去重复的伴奏单音），避免加花被吞成残片。
        clean_evs: list[Event] = []
        trims: list[tuple[Event, float]] = []
        removals: list[Event] = []
        for e in evs:
            for ex in piano.events:
                if ex.pitch != e.pitch:
                    continue
                if ex.start + ex.dur <= e.start + 1e-4 or ex.start >= e.start + e.dur - 1e-4:
                    continue
                if e.start - ex.start >= 0.25:
                    trims.append((ex, max(0.08, e.start - ex.start - 0.05)))
                elif ex.pitch >= 55:
                    removals.append(ex)
            clean_evs.append(e)

        if len(clean_evs) >= 2:
            if removals:
                rem_ids = {id(x) for x in removals}
                piano.events = [x for x in piano.events if id(x) not in rem_ids]
            for ex, new_dur in trims:
                ex.dur = min(ex.dur, new_dur)
            piano.events.extend(clean_evs)
            b_lo = spans[gap.bar][0] if (spans and 0 <= gap.bar < len(spans)) else gap.bar * bar_len
            fills.append(Fill(bar=gap.bar, beat=clean_evs[0].start - b_lo,
                              kind=kind, notes=clean_evs))
            used_per_window[win8] = used_per_window.get(win8, 0) + 1
            last_fill_bar = gap.bar

    return fills


def check_fills_clean(fills: list[Fill], score, beat_offset: float = 0.0) -> dict:
    """自检：验证所有即兴加花与旋律零起音碰撞、零半音冲突（兼容定音前奏偏移）。"""
    mel = _melody_notes(score)
    onset_hits = 0
    clashes = 0
    total_notes = 0
    for f in fills:
        for e in f.notes:
            total_notes += 1
            es = e.start - beat_offset
            for m in mel:
                if abs(es - m.start) < 0.08:
                    onset_hits += 1
                if m.start <= es < m.start + m.dur:
                    for mp in m.pitches:
                        if abs(e.pitch - mp) < 2 or (e.pitch - mp) % 12 in (1, 11):
                            clashes += 1
    return {
        "fills": len(fills),
        "notes": total_notes,
        "onset_collisions": onset_hits,
        "clashes": clashes,
    }
