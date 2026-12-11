# SPDX-License-Identifier: MIT
"""omxplayer control for paralloop (Buster / omxplayer 20190723).

Launches omxplayer and keeps one persistent D-Bus connection (python3-dbus)
to its private session bus. Python 3.7 compatible.

Notes from testing:
- Properties must be accessed with org.freedesktop.DBus.Properties.Get/Set.
- Get('Rate') always returns 1; omxplayer truncates rate*1000 to an integer,
  so the value sent is k/1000 plus a little (e.g. 1.0011 for 1.001).
- Moving between 1.0 and another rate makes an audible click, so set_rate()
  never selects 1.000 (it uses 0.999 / 1.001 instead).
- SetPosition, Pause->Play and the --loop seam all reset the rate to 1.0;
  the caller must set the rate again afterwards (rate_k tracks this).
- SetPosition(0) lands exactly on 0; playback passes 0 about 0.28 s after the
  call. Paused + SetPosition(0) waits at -0.200 and passes 0 0.20 s after Play.
"""
import logging
import os
import signal
import subprocess
import time

import dbus
import dbus.bus

log = logging.getLogger("player")

OMXPLAYER = "/usr/bin/omxplayer"
BUS_NAME = "org.mpris.MediaPlayer2.omxplayer"
OBJ_PATH = "/org/mpris/MediaPlayer2"
IF_PLAYER = "org.mpris.MediaPlayer2.Player"
IF_ROOT = "org.mpris.MediaPlayer2"
IF_PROPS = "org.freedesktop.DBus.Properties"


class PlayerError(Exception):
    pass


class OmxPlayer(object):
    # timing used by sync.py (measured on a 3B+)
    KIND = "omxplayer"
    HEAD_POS = -0.2           # paused + SetPosition(0) waits here; passes 0 0.2 s after Play
    PLAY_LATENCY = 0.02       # Play -> the position moves: when the D-Bus call returns, 12-20 ms after it
                              # starts (mixed with mpv, 2026-12-03: the 3B+ started 20-35 ms late with 0.0)
    HEAD_SEEK_DELAY = 0.277   # SetPosition(0) while playing passes 0 this long after the call (0.28 in v0.1
                              # tests). Filmed 2026-12-03 against mpv as 0.23 while mpv's SEAM was taken as
                              # -1/60; mpv's real seam is ~+0.03 (2026-12-05), so the same timing is 0.277
    SEAM = 0.20               # --loop: passes 0 this long after reaching the end
    ARM_AT_PLAY = False       # paused + SetPosition(0) keeps the last frame on screen: arm early
    END_GUARD = 0.12          # pause this long before the end (before --loop wraps)

    def __init__(self, extra_args=None, cwd=None):
        self.extra_args = list(extra_args or [])
        self.cwd = cwd
        self.proc = None
        self.bus = None
        self.props = None
        self.player = None
        self.root = None
        self.rate_k = 1000       # current rate x1000 as omxplayer applies it (1000 after start / reset)
        # The launcher script names these files after $USER (root if unset).
        self.user = os.environ.get("USER") or "root"
        self.addr_file = "/tmp/omxplayerdbus." + self.user
        self.pid_file = self.addr_file + ".pid"

    # ---- lifecycle -------------------------------------------------------
    def start(self, path, audio="hdmi", connect_timeout=15.0):
        if self.is_running():
            raise PlayerError("already running")
        self._clear_stale_bus()
        cmd = [OMXPLAYER, "-o", audio, "--no-osd", "--no-keys", "-b", "--loop"] + self.extra_args + [path]
        env = dict(os.environ, USER=self.user)
        log.info("starting: %s", " ".join(cmd))
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, env=env, cwd=self.cwd,
                                     start_new_session=True)
        t0 = time.monotonic()
        self._connect(connect_timeout)
        log.info("D-Bus connected after %.2fs (pid %d)", time.monotonic() - t0, self.proc.pid)

    def _clear_stale_bus(self):
        """Remove the previous run's bus address/pid files (and its leftover dbus-daemon)."""
        pid = None
        try:
            with open(self.pid_file) as f:
                pid = int(f.read().strip())
        except (OSError, ValueError):
            pass
        if pid and _cmdline(pid).startswith("dbus-daemon"):
            try:
                os.kill(pid, signal.SIGTERM)
                log.info("stopped leftover omxplayer dbus-daemon (pid %d)", pid)
            except OSError:
                pass
        for f in (self.addr_file, self.pid_file):
            try:
                os.remove(f)
                log.info("removed stale %s", f)
            except FileNotFoundError:
                pass

    def _connect(self, timeout):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            if not self.is_running():
                raise PlayerError("omxplayer exited during startup (rc=%s)" % self.proc.returncode)
            try:
                if self.bus is None:
                    addr = _read(self.addr_file)
                    if not addr:
                        raise PlayerError("no bus address yet")
                    self.bus = dbus.bus.BusConnection(addr)
                obj = self.bus.get_object(BUS_NAME, OBJ_PATH, introspect=False)
                props = dbus.Interface(obj, IF_PROPS)
                props.Get(IF_PLAYER, "Position", timeout=1.0)
                self.props = props
                self.player = dbus.Interface(obj, IF_PLAYER)
                self.root = dbus.Interface(obj, IF_ROOT)
                return
            except (dbus.exceptions.DBusException, PlayerError) as e:
                last = e
                time.sleep(0.1)
        self.stop()
        raise PlayerError("could not connect to omxplayer D-Bus within %.0fs: %s" % (timeout, last))

    def is_running(self):
        return self.proc is not None and self.proc.poll() is None

    def stop(self, timeout=3.0):
        """Quit omxplayer (D-Bus Quit, then SIGTERM, then SIGKILL). No-op if already stopped."""
        if self.proc is None or (self.proc.returncode is not None and self.bus is None):
            return
        if self.is_running() and self.root is not None:
            try:
                self.root.Quit(timeout=1.0)
            except dbus.exceptions.DBusException:
                pass
        try:
            self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            log.warning("omxplayer did not quit, sending SIGTERM")
            _killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout)
            except subprocess.TimeoutExpired:
                log.warning("sending SIGKILL")
                _killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
        log.info("omxplayer stopped (rc=%s)", self.proc.returncode)
        self.props = self.player = self.root = None
        if self.bus is not None:
            try:
                self.bus.close()
            except Exception:
                pass
            self.bus = None

    # ---- queries ---------------------------------------------------------
    def position(self):
        """Current position in seconds, or None if it could not be read."""
        if self.props is None:
            return None
        try:
            return int(self.props.Get(IF_PLAYER, "Position", timeout=1.0)) / 1e6
        except dbus.exceptions.DBusException as e:
            log.debug("Position failed: %s", e)
            return None

    def duration(self):
        if self.props is None:
            return None
        try:
            return int(self.props.Get(IF_PLAYER, "Duration", timeout=1.0)) / 1e6
        except dbus.exceptions.DBusException:
            return None

    def position_at(self):
        """(position seconds or None, monotonic time at the middle of the D-Bus call)."""
        t0 = time.monotonic()
        p = self.position()
        return p, (t0 + time.monotonic()) / 2.0

    # ---- control (persistent connection) ---------------------------------
    MIN_K, MAX_K = 995, 1005          # rate limits: 0.995 .. 1.005 (+-0.5 %)

    @classmethod
    def quantize(cls, rate):
        """Rate -> k (rate x1000, integer) in MIN_K..MAX_K, never 1000."""
        k = int(round(rate * 1000.0))
        k = max(cls.MIN_K, min(cls.MAX_K, k))
        if k == 1000:
            k = 1001 if rate >= 1.0 else 999
        return k

    def set_rate(self, rate, force=False):
        """Set the playback rate (quantized to 0.001, never 1.000, within +-0.5 %).

        Returns the k actually applied (rate x1000), or None on failure. Sends
        k/1000 + 0.0001 so that omxplayer's truncation lands on k. Do not call
        while paused.
        """
        k = self.quantize(rate)
        if k == self.rate_k and not force:
            return k
        if self.props is None:
            return None
        try:
            reply = self.props.Set(IF_PLAYER, "Rate", dbus.Double((k + 0.1) / 1000.0), timeout=1.0)
        except dbus.exceptions.DBusException as e:
            log.warning("set_rate %d failed: %s", k, e)
            return None
        got = int(round(float(reply) * 1000.0)) if reply is not None else None
        if got != k:
            log.warning("set_rate: asked k=%d, omxplayer replied %s", k, reply)
        self.rate_k = got if got is not None else k
        return self.rate_k

    def seek(self, seconds):
        """Absolute seek (SetPosition). Resets the rate to 1.0 inside omxplayer."""
        if self.player is None:
            return False
        try:
            self.player.SetPosition(dbus.ObjectPath("/not/used"), dbus.Int64(int(seconds * 1e6)), timeout=2.0)
        except dbus.exceptions.DBusException as e:
            log.warning("seek %.3f failed: %s", seconds, e)
            return False
        self.rate_k = 1000
        return True

    def pause(self):
        if self.player is None:
            return False
        try:
            self.player.Pause(timeout=2.0)
            return True
        except dbus.exceptions.DBusException as e:
            log.warning("pause failed: %s", e)
            return False

    def play(self):
        """Resume after pause. Resets the rate to 1.0 inside omxplayer."""
        if self.player is None:
            return False
        try:
            self.player.Play(timeout=2.0)
        except dbus.exceptions.DBusException as e:
            log.warning("play failed: %s", e)
            return False
        self.rate_k = 1000
        return True

    def note_wrap(self):
        """Call when the --loop seam has been passed (omxplayer reset the rate to 1.0)."""
        self.rate_k = 1000


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _cmdline(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except OSError:
        return ""


def _killpg(pid, sig):
    try:
        os.killpg(pid, sig)
    except OSError:
        pass
