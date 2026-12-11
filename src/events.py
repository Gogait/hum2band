"""多轨音符事件模型 + 多轨 SMF 写入

改造自 score2audio/src/midi_io.py：原版把所有音符写进**单个轨道、单个通道**，
那样只能渲染一架钢琴，写不出贝斯和鼓。这里按"一首歌 = 若干轨，每轨一个通道 + 一个音色"重写。

约定：
  - 时间单位统一为**拍**（和 score2audio 一致），写入时按 PPQ=480 换成 tick
  - 鼓固定走通道 10（SMF 里索引 9），音高按 GM 鼓映射
  - 同一 tick 先 note-off 再 note-on，避免叠音卡住
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

PPQ = 480
DRUM_CHANNEL = 10


@dataclass
class Event:
    start: float   # 拍
    dur: float     # 拍
    pitch: int
    vel: int = 80


@dataclass
class CCEvent:
    start: float   # 拍
    cc: int        # 64 = 延音踏板
    val: int       # 0..127


@dataclass
class Track:
    name: str
    channel: int = 1
    program: int = 0
    events: list[Event] = field(default_factory=list)
    ccs: list[CCEvent] = field(default_factory=list)

    def add(self, start: float, dur: float, pitch: int, vel: int = 80) -> None:
        self.events.append(Event(float(start), float(dur), int(pitch), int(vel)))

    def add_cc(self, start: float, cc: int, val: int) -> None:
        self.ccs.append(CCEvent(max(0.0, float(start)), int(cc) & 0x7F, max(0, min(127, int(val)))))


@dataclass
class Song:
    title: str = "untitled"
    tempo: int = 100
    meter: tuple[int, int] = (4, 4)
    tracks: list[Track] = field(default_factory=list)
    fills: list = field(default_factory=list)
    mode: str = "major"
    intro_beats: float = 0.0

    def length_beats(self) -> float:
        end = 0.0
        for t in self.tracks:
            for e in t.events:
                end = max(end, e.start + e.dur)
        return end

    def track(self, name: str) -> Track | None:
        for t in self.tracks:
            if t.name == name:
                return t
        return None


def _varint(n: int) -> bytes:
    n = max(0, int(n))
    out = bytearray([n & 0x7F])
    n >>= 7
    while n:
        out.insert(0, (n & 0x7F) | 0x80)
        n >>= 7
    return bytes(out)


def _chunk(tag: bytes, body: bytes) -> bytes:
    return tag + struct.pack(">I", len(body)) + body


def _meta_track(song: Song) -> bytes:
    body = bytearray()
    body += _varint(0) + b"\xff\x51\x03" + struct.pack(">I", int(60_000_000 / max(song.tempo, 1)))[1:]
    nn, dd = song.meter
    body += _varint(0) + b"\xff\x58\x04" + bytes([nn, max(0, dd.bit_length() - 1), 24, 8])
    body += _varint(0) + b"\xff\x2f\x00"
    return _chunk(b"MTrk", bytes(body))


def _note_track(t: Track) -> bytes:
    body = bytearray()
    name = t.name.encode("utf-8")[:127]
    body += _varint(0) + b"\xff\x03" + _varint(len(name)) + name

    ch = max(1, min(16, t.channel)) - 1
    if t.channel != DRUM_CHANNEL:
        body += _varint(0) + bytes([0xC0 | ch, t.program & 0x7F])

    # kind: 0=note-off, 1=CC, 2=note-on（同 tick 先抬键、再踩踏板/控制、再落键）
    # 按音高清理同音重叠区间，保证永不向 sfizz/FluidSynth 写出叠音死锁（stuck note）
    by_pitch: dict[int, list[tuple[int, int, int]]] = {}
    for e in t.events:
        on = max(0, int(round(e.start * PPQ)))
        off = max(on + 1, int(round((e.start + max(0.0, e.dur)) * PPQ)))
        pitch = max(0, min(127, int(e.pitch)))
        vel = max(1, min(127, int(e.vel)))
        by_pitch.setdefault(pitch, []).append((on, off, vel))

    raw: list[tuple[int, int, int, int]] = []
    for pitch, ivs in by_pitch.items():
        ivs.sort(key=lambda x: (x[0], x[1]))
        cleaned: list[list[int]] = []
        for on, off, vel in ivs:
            if cleaned and on <= cleaned[-1][0]:
                # 同 tick 重复触发：合并为单次起音，取较大力度与较长时值
                cleaned[-1][1] = max(cleaned[-1][1], off)
                cleaned[-1][2] = max(cleaned[-1][2], vel)
            else:
                if cleaned and cleaned[-1][1] > on:
                    cleaned[-1][1] = max(cleaned[-1][0] + 1, on)
                cleaned.append([on, max(on + 1, off), vel])
        for on, off, vel in cleaned:
            raw.append((on, 2, pitch, vel))
            raw.append((off, 0, pitch, 0))
    for cc in t.ccs:
        tick = max(0, int(round(cc.start * PPQ)))
        raw.append((tick, 1, max(0, min(127, int(cc.cc))), max(0, min(127, int(cc.val)))))
    raw.sort(key=lambda x: (x[0], x[1]))

    last = 0
    for tick, kind, d1, d2 in raw:
        body += _varint(tick - last)
        last = tick
        if kind == 1:
            body += bytes([0xB0 | ch, d1, d2])
        else:
            body += bytes([(0x90 if kind == 2 else 0x80) | ch, d1, d2])
    body += _varint(0) + b"\xff\x2f\x00"
    return _chunk(b"MTrk", bytes(body))


def write_smf(song: Song, path: str) -> str:
    """写 SMF format 1：轨道 0 只放速度/拍号，之后每个非空轨道一个 chunk。"""
    chunks = [_meta_track(song)]
    for t in song.tracks:
        if t.events:
            chunks.append(_note_track(t))
    header = b"MThd" + struct.pack(">IHHH", 6, 1, len(chunks), PPQ)
    with open(path, "wb") as f:
        f.write(header + b"".join(chunks))
    return path


def subset(song: Song, names: list[str], title: str | None = None) -> Song:
    """只保留指定轨道，用于分引擎渲染（钢琴走 sfizz，贝斯鼓走 FluidSynth）。"""
    want = set(names)
    return Song(
        title=title or song.title,
        tempo=song.tempo,
        meter=song.meter,
        tracks=[Track(t.name, t.channel, t.program, list(t.events), list(t.ccs))
                for t in song.tracks if t.name in want],
        mode=song.mode,
        intro_beats=song.intro_beats,
    )
