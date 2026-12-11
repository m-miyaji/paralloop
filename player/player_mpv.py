# SPDX-License-Identifier: MIT
"""mpv control for paralloop (Raspberry Pi 5, Raspberry Pi OS trixie, mpv 0.40).

Same interface as player_omx.OmxPlayer, so that sync.py can drive either player.
mpv runs on the console (DRM/KMS, no desktop) and is controlled through its JSON IPC
socket. Python 3.7+ compatible (only the standard library).

Notes from testing on a Pi5 1GB (2026-11-30):
- Display: the video goes straight onto the primary plane (drmprime-overlay interop, no GL
  scaling); mpv's own drawing layer (OSD, normally transparent) is kept at 1280x720 and scaled
  by the hardware. With a 3840x2160 drawing layer, 4K60 HEVC dropped frames (memory bandwidth).
- Speed: with the default audio pitch correction, small speed changes (0.999 / 1.001) do not
  take effect while audio plays. --audio-pitch-correction=no (resample the audio) makes them
  work. Speeding up drops a frame whenever the video falls one frame behind (60 fps on 60 Hz).
- The speed is kept across seeks, pause/play and the loop seam (unlike omxplayer).
- seek(0) settles in ~45 ms while playing; paused + seek(0) waits at exactly 0.000 and
  moves ~8 ms after play(). pause() stops within ~2 ms, play() moves within ~1-9 ms.
- --loop-file=inf: time-pos passes 0 ~30 ms (+16..+40) after the end (2026-12-05; first
  taken as "no gap, last frame skipped"); with audio the sound clicks (accepted for v0.2).
- time-pos is the time of the frame being shown (one frame steps, 1/60 s at 60 fps).
"""
import json
import logging
import os
import signal
import socket
import subprocess
import threading
import time

log = logging.getLogger("player")

MPV = "/usr/bin/mpv"
SOCK = "/run/paralloop/mpv.sock"

MPV_ARGS = [
    "--no-config", "--really-quiet", "--no-terminal", "--idle=no", "--keep-open=no",
    "--loop-file=inf", "--osd-level=0", "--no-input-default-bindings", "--input-vo-keyboard=no",
    "--vo=gpu", "--gpu-context=drm", "--hwdec=drm", "--gpu-hwdec-interop=drmprime-overlay",
    "--drm-drmprime-video-plane=primary", "--drm-draw-plane=overlay",
    "--drm-draw-surface-size=1280x720",
    "--audio-pitch-correction=no", "--volume=100",
]


class PlayerError(Exception):
    pass


class MpvPlayer(object):
    # timing used by sync.py (measured on a Pi5)
    KIND = "mpv"
    HEAD_POS = 0.0            # paused + seek(0) waits at exactly 0.000
    PLAY_LATENCY = 0.008      # play() -> the position moves after ~1-9 ms
    HEAD_SEEK_DELAY = 0.045   # seek(0) while playing settles at 0 after ~45 ms
    SEAM = 0.030              # --loop-file: time-pos passes 0 this long after the end (measured 2026-12-05 on
                              # a Pi5, 1080p HEVC: +16..+40 ms, mean ~+30; earlier taken as -1/60 = last frame skipped)
    ARM_AT_PLAY = True        # paused + seek(0) shows frame 0 at once: during a hold, keep the last frame
                              # and seek to the head together with play() (passes 0 HEAD_SEEK_DELAY later)
    DISPLAY_LAG = 0.058       # playing: the frame on the screen is this far behind time-pos (frames queued
                              # before display). Filmed 2026-12-03 against 3B+: 3-4 frames behind, logs ~0.
    END_GUARD = 0.045         # pause this long before the end: stops on the frame shown at dur-0.045 s (3597 of
                              # 0..3599 at 60 fps), the last frame omxplayer shows too (sync.py times the pause)

    def __init__(self, extra_args=None, cwd=None, sock_path=SOCK):
        self.extra_args = list(extra_args or [])
        self.cwd = cwd
        self.sock_path = sock_path
        self.proc = None
        self.sock = None
        self.rfile = None
        self.lock = threading.Lock()
        self.rid = 0
        self.rate_k = 1000       # current speed x1000 as last set (mpv keeps it across seek / pause / loop)

    # ---- lifecycle -------------------------------------------------------
    def start(self, path, audio="hdmi", connect_timeout=15.0):
        """Start mpv playing `path` (looping). `audio` is accepted for compatibility; mpv uses
        ALSA's default device, which is the first HDMI port on a Pi5."""
        if self.is_running():
            raise PlayerError("already running")
        d = os.path.dirname(self.sock_path)
        if d:
            os.makedirs(d, exist_ok=True)
        try:
            os.unlink(self.sock_path)
        except FileNotFoundError:
            pass
        cmd = [MPV] + MPV_ARGS + self.extra_args + ["--input-ipc-server=" + self.sock_path, "--", path]
        log.info("starting: %s", " ".join(cmd))
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, cwd=self.cwd, start_new_session=True)
        t0 = time.monotonic()
        self._connect(connect_timeout)
        self.rate_k = 1000
        log.info("IPC connected after %.2fs (pid %d)", time.monotonic() - t0, self.proc.pid)

    def _connect(self, timeout):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            if not self.is_running():
                raise PlayerError("mpv exited during startup (rc=%s)" % self.proc.returncode)
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(2.0)
                s.connect(self.sock_path)
                self.sock, self.rfile = s, s.makefile("rb")
                if self._get("duration") is None:            # wait until the file is loaded
                    raise PlayerError("file not loaded yet")
                return
            except (OSError, PlayerError) as e:
                last = e
                self._close_sock()
                time.sleep(0.1)
        self.stop()
        raise PlayerError("could not connect to mpv IPC within %.0fs: %s" % (timeout, last))

    def is_running(self):
        return self.proc is not None and self.proc.poll() is None

    def stop(self, timeout=3.0):
        """Quit mpv (IPC quit, then SIGTERM, then SIGKILL). No-op if already stopped."""
        if self.proc is None:
            return
        if self.is_running() and self.sock is not None:
            try:
                self._cmd("quit")
            except Exception:
                pass
        try:
            self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            log.warning("mpv did not quit, sending SIGTERM")
            _killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout)
            except subprocess.TimeoutExpired:
                log.warning("sending SIGKILL")
                _killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
        log.info("mpv stopped (rc=%s)", self.proc.returncode)
        self._close_sock()

    def _close_sock(self):
        for x in (self.rfile, self.sock):
            try:
                if x is not None:
                    x.close()
            except OSError:
                pass
        self.sock = self.rfile = None

    # ---- IPC -------------------------------------------------------------
    def _cmd(self, *args):
        """Send one command and return its reply (events in between are skipped)."""
        if self.sock is None:
            raise PlayerError("not connected")
        with self.lock:
            self.rid += 1
            rid = self.rid
            self.sock.sendall((json.dumps({"command": list(args), "request_id": rid}) + "\n").encode())
            while True:
                line = self.rfile.readline()
                if not line:
                    raise PlayerError("mpv closed the IPC connection")
                m = json.loads(line.decode("utf-8", "replace"))
                if m.get("request_id") == rid:
                    return m

    def _get(self, prop):
        try:
            m = self._cmd("get_property", prop)
        except (OSError, ValueError, PlayerError) as e:
            log.debug("get %s failed: %s", prop, e)
            return None
        return m.get("data") if m.get("error") == "success" else None

    def _set(self, prop, value):
        try:
            m = self._cmd("set_property", prop, value)
        except (OSError, ValueError, PlayerError) as e:
            log.warning("set %s failed: %s", prop, e)
            return False
        if m.get("error") != "success":
            log.warning("set %s=%s: %s", prop, value, m.get("error"))
            return False
        return True

    # ---- queries ---------------------------------------------------------
    def position(self):
        """Current position in seconds (time of the displayed frame), or None."""
        p = self._get("time-pos")
        return float(p) if p is not None else None

    def duration(self):
        d = self._get("duration")
        return float(d) if d is not None else None

    def position_at(self):
        """(position seconds or None, monotonic time at the middle of the IPC call), while playing:
        the position of the frame on the screen (time-pos - DISPLAY_LAG), as sync.py compares it
        with other players."""
        t0 = time.monotonic()
        p = self.position()
        if p is not None:
            p -= self.DISPLAY_LAG
        return p, (t0 + time.monotonic()) / 2.0

    # ---- control ---------------------------------------------------------
    MIN_K, MAX_K = 995, 1005          # speed limits: 0.995 .. 1.005 (+-0.5 %), same as the omxplayer side

    @classmethod
    def quantize(cls, rate):
        """Rate -> k (rate x1000, integer) in MIN_K..MAX_K, never 1000 (same steps as OmxPlayer,
        so that both kinds of units correct alike)."""
        k = int(round(rate * 1000.0))
        k = max(cls.MIN_K, min(cls.MAX_K, k))
        if k == 1000:
            k = 1001 if rate >= 1.0 else 999
        return k

    def set_rate(self, rate, force=False):
        """Set the playback speed (quantized like OmxPlayer). Returns the k applied, or None."""
        k = self.quantize(rate)
        if k == self.rate_k and not force:
            return k
        if not self._set("speed", k / 1000.0):
            return None
        self.rate_k = k
        return k

    def seek(self, seconds):
        """Absolute, frame-exact seek. mpv keeps the speed."""
        try:
            m = self._cmd("seek", float(seconds), "absolute+exact")
        except (OSError, ValueError, PlayerError) as e:
            log.warning("seek %.3f failed: %s", seconds, e)
            return False
        return m.get("error") == "success"

    def pause(self):
        return self._set("pause", True)

    def play(self):
        """Resume after pause. mpv keeps the speed."""
        return self._set("pause", False)

    def note_wrap(self):
        """The loop seam was passed. mpv keeps the speed, so nothing to do."""
        pass

    def reset_rate(self):
        """Back to exactly 1.0 (e.g. before a fresh start)."""
        if self._set("speed", 1.0):
            self.rate_k = 1000


def _killpg(pid, sig):
    try:
        os.killpg(pid, sig)
    except OSError:
        pass
