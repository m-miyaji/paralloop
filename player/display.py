# SPDX-License-Identifier: MIT
"""Screen output (HDMI) for paralloop: which mode to use, and switching to it.

The choice is made by one function, choose_output(kind, modes), so that a later version can
replace the rule (e.g. "follow the monitor's own aspect ratio") in one place
(v0.2 specification, 2026-11-30).

- Raspberry Pi 3B+ (Buster, firmware display): EDID via `tvservice -d` + `edidparser`, switch
  with `tvservice -e`, console framebuffer resized with `fbset`. Needs hdmi_force_hotplug=1.
- Raspberry Pi 5 (trixie, KMS): connector status from /sys/class/drm, modes from `kmsprint -m`.
  Nothing is switched here: mpv sets the mode itself (--drm-connector, --drm-mode).
  HDMI0 (HDMI-A-1) is used; HDMI1 (HDMI-A-2) only if nothing is on HDMI0.
Python 3.7 compatible.
"""
import glob
import logging
import os
import re
import subprocess
import time

log = logging.getLogger("display")


class Mode(object):
    """One display mode. group/code: 'CEA'/'DMT' and the code (3B+ firmware); index: kmsprint's
    mode number (Pi5)."""

    def __init__(self, w, h, hz, interlaced=False, group=None, code=None, index=None, preferred=False):
        self.w, self.h, self.hz, self.interlaced = w, h, float(hz), interlaced
        self.group, self.code, self.index, self.preferred = group, code, index, preferred

    def text(self):
        return "%dx%d @ %sHz" % (self.w, self.h, hz_text(self.hz))

    def __repr__(self):
        tag = "%s %s" % (self.group, self.code) if self.group else "#%s" % self.index
        return "Mode(%s%s, %s)" % (self.text(), "i" if self.interlaced else "", tag)


def hz_text(hz):
    return ("%d" % round(hz)) if abs(hz - round(hz)) < 0.005 else ("%.2f" % hz)


def _near(hz, want):
    return abs(hz - want) < 0.1


VIDEO_4K = (3840, 2160)


def choose_output(kind, modes, video=None):
    """The mode to use, or None. The only place where the rule lives.

    video: (width, height) of the video as shown, or None (not known yet).

    pi3 (2026-11-30):
      1. 1920x1080p60 (CEA 16 first: HDMI audio; else DMT 82)
      2. else the largest progressive mode with width <= 1920 and height <= 1200
         (same size: higher refresh first, then CEA)
    pi5 (2026-11-30; 4K video: 2026-12-05):
      0. a 3840x2160 video and the display takes 3840x2160: 3840x2160 at its highest refresh
         (a 4K30 display gets 2160p30 rather than 1080p60; 60.00 before 59.94)
      1. 3840x2160p60 (60.00 before 59.94)
      2. else 1920x1080p60 (60.00 before 59.94)
      3. else the largest progressive mode with width <= 3840 and height <= 2160
         (same size: higher refresh first)
    """
    prog = [m for m in modes if not m.interlaced]
    if kind == "pi5" and video is not None and tuple(video) == VIDEO_4K:
        c = [m for m in prog if (m.w, m.h) == VIDEO_4K]
        if c:
            return max(c, key=lambda m: (round(m.hz, 2), m.preferred))
    if kind == "pi3":
        for want in (("CEA", 16), ("DMT", 82)):
            for m in prog:
                if (m.group, m.code) == want:
                    return m
        small = [m for m in prog if m.w <= 1920 and m.h <= 1200]
        if small:
            return max(small, key=lambda m: (m.w * m.h, m.hz, m.group == "CEA"))
        return None
    if kind == "pi5":
        for w, h in ((3840, 2160), (1920, 1080)):
            c = [m for m in prog if (m.w, m.h) == (w, h) and (_near(m.hz, 60) or _near(m.hz, 59.94))]
            if c:
                return min(c, key=lambda m: (abs(m.hz - 60.0), not m.preferred))
        small = [m for m in prog if m.w <= 3840 and m.h <= 2160]
        if small:
            return max(small, key=lambda m: (m.w * m.h, m.hz, m.preferred))
        return None
    raise ValueError("unknown kind %r" % kind)


class Output(object):
    """Result of ensure_output(): the mode chosen (or None) and, on a Pi5, the connector."""

    def __init__(self, mode=None, connector=None, note="", modes=None):
        self.mode, self.connector, self.note = mode, connector, note
        self.modes = list(modes or [])           # all modes of the connector (Pi5), to choose again

    def text(self):
        if self.mode is None:
            return "Output: unknown"
        s = "Output: %s" % self.mode.text()
        if self.connector == "HDMI-A-2":
            s += " (HDMI1)"
        return s

    def mpv_args(self):
        """mpv options that select the connector and the mode (Pi5)."""
        args = []
        if self.connector:
            args.append("--drm-connector=%s" % self.connector)
        if self.mode is not None:
            args.append("--drm-mode=%dx%d@%.2f" % (self.mode.w, self.mode.h, self.mode.hz))
        return args


def for_video(output, kind, video):
    """Pi5: choose again once the video's size is known (choose_output rule 0, a 4K video on a
    4K30 display). Returns the Output to use: the same one if the choice does not change. Nothing
    is switched here; mpv sets the mode when it starts."""
    if kind != "pi5" or output is None or not output.modes:
        return output
    mode = choose_output(kind, output.modes, video)
    if mode is None or output.mode is None or mode.index == output.mode.index:
        return output
    log.info("display: %dx%d video -> %s instead of %s", video[0], video[1], mode, output.mode)
    return Output(mode, output.connector, "%s, for the %dx%d video" % (output.note, video[0], video[1]),
                  output.modes)


def ensure_output(kind, sleep, timeout=60.0, poll=1.0):
    if kind == "pi3":
        return _ensure_pi3(sleep, timeout, poll)
    return _ensure_pi5(sleep, timeout, poll)


def _out(cmd):
    try:
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _run(cmd):
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("%s failed: %s", cmd[0], e)


# ---------------------------------------------------------------- Raspberry Pi 5 (KMS)
DRM_GLOB = "/sys/class/drm/card*-%s"
PI5_CONNECTORS = ("HDMI-A-1", "HDMI-A-2")        # HDMI0, HDMI1
_KMS_CONN_RE = re.compile(r"^Connector \d+ \(\d+\) (\S+) \((\w+)\)")
_KMS_MODE_RE = re.compile(r"^\s+(\d+) (\d+)x(\d+)(i?)@([\d.]+)\s.*?\s([PD|]*)\s*(\S*)\s*$")


def connector_status(name):
    for p in glob.glob(DRM_GLOB % name):
        try:
            with open(os.path.join(p, "status")) as f:
                return f.read().strip()
        except OSError:
            pass
    return "missing"


def parse_kmsprint(text, connector):
    """`kmsprint -m` output -> [Mode] of the given connector."""
    modes, inside = [], False
    for line in text.splitlines():
        c = _KMS_CONN_RE.match(line)
        if c:
            inside = c.group(1) == connector
            continue
        if not inside:
            continue
        m = _KMS_MODE_RE.match(line)
        if m:
            modes.append(Mode(int(m.group(2)), int(m.group(3)), float(m.group(5)), m.group(4) == "i",
                              index=int(m.group(1)), preferred="P" in m.group(6)))
    return modes


def _ensure_pi5(sleep, timeout, poll):
    t0 = time.monotonic()
    first = True
    while True:
        status = {c: connector_status(c) for c in PI5_CONNECTORS}
        conn = next((c for c in PI5_CONNECTORS if status[c] == "connected"), None)
        if conn:
            modes = parse_kmsprint(_out(["kmsprint", "-m"]), conn)
            mode = choose_output("pi5", modes)
            log.info("display: %s connected (%s), %d modes -> chosen %s", conn, status, len(modes), mode)
            return Output(mode, conn, "%s%s" % (conn, "" if first else ", after %.1f s" % (time.monotonic() - t0)),
                          modes)
        if first:
            log.info("no display connected (%s); waiting up to %.0f s", status, timeout)
            first = False
        if time.monotonic() - t0 >= timeout:
            log.warning("no display after %.0f s; mpv will use its default output", timeout)
            return Output(None, None, "no display after %.0f s" % timeout)
        sleep(poll)


# ---------------------------------------------------------------- Raspberry Pi 3B+ (firmware)
EDID_FILE = "/tmp/paralloop_edid.bin"
OVERSCAN = 0           # disable_overscan=1 in config.txt: the console framebuffer is the full mode

_MODE_RE = re.compile(r"found (CEA|DMT) format: code (\d+), (\d+)x(\d+)([pi]) @ (\d+) ?Hz")
_PREF_RE = re.compile(r"found preferred (CEA|DMT) detail timing format: (\d+)x(\d+)([pi])? @ (\d+) ?Hz \((\d+)\)")
_TVS_RE = re.compile(r"(\d+)x(\d+) @ ([\d.]+)Hz")


def tv_state():
    return _out(["tvservice", "-s"]).strip()


def current_mode():
    """('CEA'|'DMT', code) of the current HDMI output, or None (composite / off / unknown)."""
    m = re.search(r"\[HDMI (CEA|DMT) \((\d+)\)", tv_state())
    return (m.group(1), int(m.group(2))) if m else None


def parse_edid(text):
    """edidparser output -> ([Mode], preferred Mode or None)."""
    modes = [Mode(int(m.group(3)), int(m.group(4)), int(m.group(6)), m.group(5) == "i",
                  group=m.group(1), code=int(m.group(2))) for m in _MODE_RE.finditer(text)]
    p = _PREF_RE.search(text)
    pref = None
    if p:
        pref = Mode(int(p.group(2)), int(p.group(3)), int(p.group(5)), p.group(4) == "i",
                    group=p.group(1), code=int(p.group(6)), preferred=True)
    return modes, pref


def edid_choice():
    """Read the display's EDID (tvservice -d) and pick the mode with choose_output():
    a Mode or None if the EDID cannot be read. Works even when the firmware gave up on the
    display at boot (it then lists only a fallback 640x480)."""
    try:
        os.remove(EDID_FILE)
    except OSError:
        pass
    if "Written" not in _out(["tvservice", "-d", EDID_FILE]) or not os.path.exists(EDID_FILE):
        return None
    modes, pref = parse_edid(_out(["edidparser", EDID_FILE]))
    choice = choose_output("pi3", modes)
    log.info("display: %d modes, preferred %s -> chosen %s", len(modes), pref, choice)
    return choice


def fb_size():
    try:
        with open("/sys/class/graphics/fb0/virtual_size") as f:
            w, h = f.read().strip().split(",")
            return int(w), int(h)
    except (OSError, ValueError):
        return None


def tvservice_mode():
    """The current output as a Mode (size and refresh from `tvservice -s`), or None."""
    m = _TVS_RE.search(tv_state())
    return Mode(int(m.group(1)), int(m.group(2)), float(m.group(3))) if m else None


def _ensure_pi3(sleep, timeout, poll):
    """Make sure the output is HDMI in the chosen mode, even if the display (or HDMI switcher)
    was not ready when the Pi booted. With hdmi_force_hotplug=1 a display that was late at boot
    leaves the firmware in a fallback 640x480; wait until the display's EDID can be read,
    switch with `tvservice -e` and resize the console framebuffer. No resolution is written in
    config.txt: it always comes from the display's EDID."""
    t0 = time.monotonic()
    log.info("output at start: %s", tv_state())
    first = True
    while True:
        choice = edid_choice()
        if choice:
            if current_mode() == (choice.group, choice.code):
                note = "already in the chosen mode %s %d (%dx%d)%s" % (
                    choice.group, choice.code, choice.w, choice.h,
                    "" if first else ", after %.1f s" % (time.monotonic() - t0))
                return Output(tvservice_mode() or choice, None, note)
            log.info("switching to %s %d (%dx%d)", choice.group, choice.code, choice.w, choice.h)
            _run(["tvservice", "-e", "%s %d" % (choice.group, choice.code)])
            fw, fh = max(640, choice.w - OVERSCAN), max(480, choice.h - OVERSCAN)
            size = None
            for _ in range(5):              # the firmware may reset the framebuffer a moment after the switch
                time.sleep(1.0)
                _run(["fbset", "-xres", str(fw), "-yres", str(fh), "-vxres", str(fw), "-vyres", str(fh), "-depth", "32"])
                time.sleep(0.3)
                size = fb_size()
                if size == (fw, fh):
                    break
            log.info("now: %s (console framebuffer %s, wanted %dx%d)", tv_state(), size, fw, fh)
            return Output(tvservice_mode() or choice, None,
                          "switched to %s %d after %.1f s" % (choice.group, choice.code, time.monotonic() - t0))
        if first:
            log.info("display EDID not readable yet; waiting up to %.0f s", timeout)
            first = False
        if time.monotonic() - t0 >= timeout:
            log.warning("no display EDID after %.0f s; continuing with: %s", timeout, tv_state())
            return Output(tvservice_mode(), None, "no EDID after %.0f s" % timeout)
        sleep(poll)
