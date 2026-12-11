# SPDX-License-Identifier: MIT
"""Text messages on a console of their own (tty7) for paralloop.

Boot messages (kernel and systemd) go to tty1 and stay visible until
paralloop shows its first message. At that point the screen is switched to
tty7, which only paralloop writes to, so later boot lines cannot land on top
of the message. tty7 is outside systemd-logind's auto-spawned gettys
(NAutoVTs=6 -> tty1..tty6), so no login prompt appears there.

Uses the largest console font shipped with Raspberry Pi OS Lite
(Terminus Bold 32x16) via setfont, doubled (64x32) when the console is 2560 pixels
wide or more (a Pi5 on a 4K display), hides the cursor, disables blanking and
prints lines centred on the screen. No extra packages needed.
omxplayer draws on a video layer above the console, so text shown here is
hidden while a video plays (-b blanks the rest) and visible again after.
Python 3.7 compatible.
"""
import fcntl
import logging
import os
import struct
import subprocess
import termios

log = logging.getLogger("screen")

TTY = "/dev/tty7"
BOOT_TTY = "1"          # VT to return to when paralloop stops
FONT = "/usr/share/consolefonts/Lat15-TerminusBold32x16.psf.gz"
DOUBLE_FONT_WIDTH = 2560


class Screen(object):
    def __init__(self, tty=TTY, font=FONT):
        self.tty = tty
        self.vt = tty.replace("/dev/tty", "")
        self.font = font
        self.fd = None
        self.current = None
        self.switched = False

    def setup(self):
        """Prepare the message console (font, no cursor, no blanking). Does not switch to it yet."""
        try:
            self.fd = os.open(self.tty, os.O_WRONLY | os.O_NOCTTY)
        except OSError as e:
            log.warning("cannot open %s: %s (messages only in the log)", self.tty, e)
            self.fd = None
            return
        if os.path.exists(self.font):
            w = _fb_width()
            double = ["-d"] if w and w >= DOUBLE_FONT_WIDTH else []
            _run(["setfont", "-C", self.tty] + double + [self.font])
            log.info("console %s px wide, font %s%s", w, os.path.basename(self.font), " doubled" if double else "")
        _run(["setterm", "--term", "linux", "--blank", "0", "--powerdown", "0",
              "--powersave", "off", "--cursor", "off"], stdout_tty=self.tty)
        _run(["stty", "-F", self.tty, "-echo"])
        self._write("\033[0m\033[H\033[2J\033[3J\033[?25l")

    def close(self):
        """Return the display to the boot console (tty1)."""
        if self.switched:
            _run(["chvt", BOOT_TTY])
            self.switched = False

    def _write(self, s):
        if self.fd is None:
            return
        try:
            os.write(self.fd, s.encode("utf-8", "replace"))
        except OSError as e:
            log.warning("write to %s failed: %s", self.tty, e)

    def size(self):
        if self.fd is not None:
            try:
                rows, cols, _, _ = struct.unpack("HHHH", fcntl.ioctl(self.fd, termios.TIOCGWINSZ, b"\0" * 8))
                if rows and cols:
                    return rows, cols
            except OSError:
                pass
        return 30, 114

    def clear(self):
        self.current = None
        self._write("\033[0m\033[H\033[2J\033[3J\033[?25l")

    def show(self, lines):
        """Clear the screen and show the given lines as a block centred on the screen (lines
        left-aligned inside the block, so that "File :" / "Found:" line up).

        The first call switches the display to the message console. Repeated
        calls with the same text are no-ops.
        """
        if isinstance(lines, str):
            lines = [lines]
        lines = list(lines)
        if lines == self.current:
            return
        log.info("screen: %s", " | ".join(lines))
        rows, cols = self.size()
        out = ["\033[0m\033[H\033[2J\033[3J\033[?25l"]   # home, clear screen and scrollback, cursor off
        top = max(1, (rows - len(lines)) // 2 + 1)
        width = min(cols, max(len(t) for t in lines) if lines else 0)
        col = max(1, (cols - width) // 2 + 1)       # the block is centred, its lines start together
        for i, text in enumerate(lines):
            out.append("\033[%d;%dH%s" % (top + i, col, text[:cols]))
        out.append("\033[%d;1H" % rows)
        self._write("".join(out))
        self.current = lines
        if not self.switched and self.fd is not None:
            _run(["chvt", self.vt])
            self.switched = True


def _fb_width():
    try:
        with open("/sys/class/graphics/fb0/virtual_size") as f:
            return int(f.read().strip().split(",")[0])
    except (OSError, ValueError):
        return None


def _run(cmd, stdout_tty=None):
    try:
        if stdout_tty:
            with open(stdout_tty, "w") as out:
                subprocess.run(cmd, stdout=out, stderr=subprocess.DEVNULL, timeout=10)
        else:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("%s failed: %s", cmd[0], e)
