"""实时试听引擎：真实采样渲染试听（与成品完全一致）+ 单音即时反馈

两套职责清晰分离：
  1. AudioPreview（默认整曲/片段试听）：
     - 直接调用 pipeline.render_song_wav()（与『生成音频』共用同一套 sfizz + FluidSynth + 混音），
       保证试听音色、混响、即兴加花、动态平衡与最终成品 **100% 一致**！
     - 带内容哈希缓存：同一编排从任意小节跳播、反复试听均为毫秒级秒开；
     - 用 Windows MCI 精确毫秒级定位播放，驱动谱面零漂移平滑游标。
  2. MidiPreview（点选/改音高时的单音即时反馈）：
     - 点谱面音符或按键盘改音高时零延迟轻响一下（winmm MIDI），也可作为备用。
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import shutil
import tempfile
import threading
import time

import pipeline

_winmm = ctypes.WinDLL("winmm", use_last_error=True)
_winmm.midiOutOpen.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint,
                               ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t]
_winmm.midiOutOpen.restype = ctypes.c_uint
_winmm.midiOutShortMsg.argtypes = [ctypes.c_void_p, ctypes.c_uint]
_winmm.midiOutShortMsg.restype = ctypes.c_uint
_winmm.midiOutReset.argtypes = [ctypes.c_void_p]
_winmm.midiOutClose.argtypes = [ctypes.c_void_p]
_winmm.mciSendStringW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
_winmm.mciSendStringW.restype = ctypes.c_uint
_winmm.mciGetErrorStringW.argtypes = [ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_uint]
_winmm.mciGetErrorStringW.restype = ctypes.c_int

MIDI_MAPPER = 0xFFFFFFFF
OK = 0
MMSYSERR_ALLOCATED = 4


def _msg(status: int, d1: int = 0, d2: int = 0) -> int:
    b1 = max(0, min(127, int(d1)))
    b2 = max(0, min(127, int(d2)))
    return status | (b1 << 8) | (b2 << 16)


def _open_midi_with_retry(retries: int = 6, wait_s: float = 0.03) -> tuple[ctypes.c_void_p | None, int]:
    rc = -1
    for i in range(retries):
        h = ctypes.c_void_p()
        rc = _winmm.midiOutOpen(ctypes.byref(h), MIDI_MAPPER, 0, 0, 0)
        if rc == OK:
            return h, OK
        if rc != MMSYSERR_ALLOCATED or i == retries - 1:
            break
        time.sleep(wait_s)
    return None, rc


def _safe_close(h: ctypes.c_void_p | None) -> None:
    if not h:
        return
    try:
        for c in range(16):
            _winmm.midiOutShortMsg(h, _msg(0xB0 | c, 123, 0))
        _winmm.midiOutReset(h)
        _winmm.midiOutClose(h)
    except Exception:
        pass


def _mci(cmd: str) -> tuple[int, str]:
    buf = ctypes.create_unicode_buffer(1024)
    rc = _winmm.mciSendStringW(cmd, buf, 1024, None)
    if rc != 0:
        err_buf = ctypes.create_unicode_buffer(512)
        _winmm.mciGetErrorStringW(rc, err_buf, 512)
        return int(rc), err_buf.value or f"MCI 错误码 {rc}"
    return 0, buf.value


def song_signature(song) -> str:
    """对多轨 Song 的全部音符与速度计算确定性哈希，用于试听 WAV 缓存命中。"""
    h = hashlib.sha256()
    h.update(f"{song.tempo}|{song.meter}".encode("utf-8"))
    for t in song.tracks:
        h.update(f"|T:{t.name}:{t.channel}:{t.program}".encode("utf-8"))
        for e in t.events:
            h.update(f",{round(e.start, 4)},{round(e.dur, 4)},{e.pitch},{e.vel}".encode("utf-8"))
        for cc in getattr(t, "ccs", []):
            h.update(f";{round(cc.start, 4)},{cc.cc},{cc.val}".encode("utf-8"))
    return h.hexdigest()[:16]


class AudioPreview:
    """与成品完全一致的真采样 WAV 试听器（带缓存 + 任意小节秒级定位 + 精确游标）。"""

    ALIAS = "h2bprev"

    def __init__(self) -> None:
        self._dir = tempfile.mkdtemp(prefix="h2b_prev_")
        self._cache: dict[str, str] = {}
        self._lock = threading.Lock()
        self._render_seq = 0
        self._current_wav: str = ""
        self.tempo = 100
        self.bar_len = 4.0
        self.total_ms = 0
        self._playing = False

    def cached_wav(self, song) -> str | None:
        sig = song_signature(song)
        with self._lock:
            path = self._cache.get(sig)
        if path and os.path.exists(path):
            return path
        return None

    def render_for_preview(self, song, progress=None) -> str:
        """若缓存未命中则用 pipeline.render_song_wav 渲染（与成品完全同一套引擎）。"""
        sig = song_signature(song)
        with self._lock:
            existing = self._cache.get(sig)
        if existing and os.path.exists(existing):
            return existing
        os.makedirs(self._dir, exist_ok=True)
        out_wav = os.path.join(self._dir, f"prev_{sig}.wav")
        # 原子写入临时文件再替换，避免并发试听线程读写同一 WAV 冲突
        fd, tmp_wav = tempfile.mkstemp(prefix=f"tmp_{sig}_", suffix=".wav", dir=self._dir)
        os.close(fd)
        try:
            pipeline.render_song_wav(song, tmp_wav, progress=progress)
            try:
                os.replace(tmp_wav, out_wav)
            except OSError:
                # 若旧文件恰好被 MCI 占用，直接使用本次渲染文件
                out_wav = tmp_wav
        except Exception:
            try:
                if os.path.exists(tmp_wav):
                    os.remove(tmp_wav)
            except OSError:
                pass
            raise
        # 最多保留最近 6 份缓存避免占盘（不驱逐当前正在播放的文件）
        to_remove: list[str] = []
        with self._lock:
            self._cache[sig] = out_wav
            while len(self._cache) > 6:
                victim_k = next(
                    (k for k, p in self._cache.items() if k != sig and p != self._current_wav),
                    None,
                )
                if victim_k is None:
                    break
                old_p = self._cache.pop(victim_k, "")
                if old_p:
                    to_remove.append(old_p)
        for old_p in to_remove:
            try:
                if os.path.exists(old_p):
                    os.remove(old_p)
            except OSError:
                pass
        return out_wav

    def play_wav(self, wav_path: str, tempo: int, meter: tuple[int, int],
                 start_bar: int = 0, bars: int = 0,
                 start_beat: float | None = None,
                 end_beat: float | None = None) -> str:
        """在主线程中用 MCI 打开并从指定小节/拍位毫秒处起播（MCI 必须在主线程调用）。"""
        self.stop()
        self.tempo = max(1, int(tempo))
        self.bar_len = meter[0] * 4.0 / max(meter[1], 1)

        rc, err = _mci(f'open "{wav_path}" type waveaudio alias {self.ALIAS}')
        if rc != 0:
            return f"试听打开失败：{err}"
        _mci(f"set {self.ALIAS} time format milliseconds")
        rc_len, len_s = _mci(f"status {self.ALIAS} length")
        try:
            self.total_ms = int(len_s) if rc_len == 0 else 0
        except ValueError:
            self.total_ms = 0

        spb_ms = 60_000.0 / self.tempo
        sb = float(start_beat) if start_beat is not None else (start_bar * self.bar_len)
        from_ms = max(0, int(round(sb * spb_ms)))
        if self.total_ms > 0 and from_ms >= self.total_ms:
            from_ms = max(0, self.total_ms - 500)

        def _clamped_to(raw_to: int) -> int:
            t_ms = max(from_ms + 200, raw_to)
            if self.total_ms > 0:
                t_ms = min(self.total_ms, t_ms)
            return t_ms

        if end_beat is not None and end_beat > sb:
            to_ms = _clamped_to(int(round(end_beat * spb_ms)) + 450)
            cmd = f"play {self.ALIAS} from {from_ms} to {to_ms}" if to_ms > from_ms else f"play {self.ALIAS} from {from_ms}"
        elif bars > 0:
            to_ms = _clamped_to(int(round((sb + bars * self.bar_len) * spb_ms)) + 450)
            cmd = f"play {self.ALIAS} from {from_ms} to {to_ms}" if to_ms > from_ms else f"play {self.ALIAS} from {from_ms}"
        else:
            cmd = f"play {self.ALIAS} from {from_ms}"

        rc, err = _mci(cmd)
        if rc != 0:
            _mci(f"close {self.ALIAS}")
            return f"试听播放失败：{err}"
        with self._lock:
            self._current_wav = wav_path
        self._playing = True
        return ""

    def stop(self) -> None:
        with self._lock:
            self._render_seq += 1
            self._current_wav = ""
        self._playing = False
        _mci(f"stop {self.ALIAS}")
        _mci(f"close {self.ALIAS}")

    def next_seq(self) -> int:
        with self._lock:
            self._render_seq += 1
            return self._render_seq

    def is_current_seq(self, seq: int) -> bool:
        with self._lock:
            return seq == self._render_seq

    def playing(self) -> bool:
        if not self._playing:
            return False
        rc, mode = _mci(f"status {self.ALIAS} mode")
        if rc != 0 or mode.strip().lower() != "playing":
            self._playing = False
            _mci(f"close {self.ALIAS}")
            return False
        return True

    def current_beat(self) -> float | None:
        if not self.playing():
            return None
        rc, pos_s = _mci(f"status {self.ALIAS} position")
        if rc != 0:
            return None
        try:
            ms = float(pos_s)
        except ValueError:
            return None
        return (ms / 1000.0) * self.tempo / 60.0

    def close(self) -> None:
        self.stop()
        if os.path.isdir(self._dir):
            shutil.rmtree(self._dir, ignore_errors=True)


class MidiPreview:
    """轻量 winmm MIDI：专用于点选/改音符时的零延迟单音反馈。"""

    def __init__(self) -> None:
        self._handle: ctypes.c_void_p | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.error = ""

    def play_note(self, pitches: list[int], dur: float = 0.28, vel: int = 88) -> None:
        if not pitches:
            return
        self.stop()
        h, _rc = _open_midi_with_retry(retries=2, wait_s=0.02)
        if h is None:
            return
        ev = self._stop = threading.Event()
        with self._lock:
            self._handle = h

        def run() -> None:
            try:
                with self._lock:
                    cur_h = self._handle
                    if cur_h:
                        _winmm.midiOutShortMsg(cur_h, _msg(0xC0, 0))
                        _winmm.midiOutShortMsg(cur_h, _msg(0xB0, 7, 108))
                        for p in pitches:
                            _winmm.midiOutShortMsg(cur_h, _msg(0x90, p, vel))
                ev.wait(max(0.08, dur))
                with self._lock:
                    cur_h = self._handle
                    if cur_h:
                        for p in pitches:
                            _winmm.midiOutShortMsg(cur_h, _msg(0x80, p, 0))
                if not ev.is_set():
                    ev.wait(0.15)
            finally:
                with self._lock:
                    cur_h = self._handle
                    self._handle = None
                _safe_close(cur_h)

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            h = self._handle
            if h:
                try:
                    for c in range(16):
                        _winmm.midiOutShortMsg(h, _msg(0xB0 | c, 123, 0))
                    _winmm.midiOutReset(h)
                except Exception:
                    pass
        th = self._thread
        if th and th.is_alive():
            th.join(timeout=1.0)
        self._thread = None

    def close(self) -> None:
        self.stop()
