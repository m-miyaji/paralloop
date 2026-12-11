#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""paralloop: loop a video from a USB drive on several Raspberry Pis, in sync.

Runs as a systemd service (root). Works out the kind of player (Raspberry Pi 3B+: omxplayer,
Raspberry Pi 5: mpv), sets up the HDMI output, waits for a USB drive with a playable video,
shows version / model / role / output / video for 4 seconds, then plays as CONDUCTOR
(broadcasts its position) or ENSEMBLE (follows the conductor), see sync.py. Problems are shown
on screen with what to do next (messages.py). Python 3.7 compatible.
"""
import argparse
import logging
import os
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import display  # noqa: E402
import media  # noqa: E402
import messages  # noqa: E402
import role as roles  # noqa: E402
from screen import Screen  # noqa: E402
import sync  # noqa: E402


class PlayerStartError(Exception):
    """The player program did not come up (e.g. a broken file)."""


INFO_SECONDS = 4.0
POLL = 1.0

log = logging.getLogger("paralloop")
_stop = False


class Stop(Exception):
    pass


def _version():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")) as f:
            return f.read().strip()
    except OSError:
        return "unknown"


def _on_signal(signum, frame):
    global _stop
    _stop = True


def _sleep(seconds):
    """Sleep in small steps so SIGTERM is handled promptly."""
    end = time.monotonic() + seconds
    while not _stop:
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(0.2, left))
    raise Stop()


def _uptime():
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError):
        return -1.0


class Unit(object):
    """What kind of player this is: kind ('pi3' / 'pi5'), model string, HDMI output."""

    def __init__(self, kind, model, output=None):
        self.kind, self.model, self.output = kind, model, output


def wait_for_video(screen, unit):
    """Wait until exactly one USB drive with a video file is present.

    Returns (usb_device, role, video_path). Shows the waiting messages meanwhile.
    A drive on a USB port with no known role stops with the unknown-port message.
    A drive is (re)examined when the set of drives changes; mounting is retried
    while the drive settles.
    """
    examined = None      # drives dict already found to have no video
    prev = None
    while True:
        drives = media.find_usb_drives()
        if drives != prev:
            log.info("USB drives: %s", drives or "none")
        if not drives:
            if media.is_mounted():
                media.unmount(lazy=True)
            examined = None
            screen.show(messages.no_usb())
        elif len(drives) > 1:
            screen.show(messages.multiple_usb())
            log.info("halted: %d USB drives", len(drives))
            halt()
        elif drives == prev and drives != examined:
            # same drive seen on two polls in a row: settled, examine it
            (dev, partitions), = drives.items()
            role = roles.role_for(dev, unit.model)
            if role is None:
                screen.show(messages.unknown_port(unit.kind))
                log.info("halted: unknown USB port %s", dev)
                halt()
            if media.mount_partitions(partitions) is None:
                log.info("mount failed, will retry")
            else:
                video = media.pick_video()
                if video:
                    return dev, role, video
                examined = drives
                screen.show(messages.no_video(unit.kind, unit.model, media.can_play_text(unit.kind)))
        prev = drives
        _sleep(POLL)


def halt():
    """Stay idle (message stays on screen) until the service is stopped."""
    while True:
        _sleep(3600)


def player_factory_for(unit, genlog_dir):
    """A function that makes a new player object for this kind of unit."""
    if unit.kind == "pi3":
        from player_omx import OmxPlayer, PlayerError
        extra, cwd = [], None
        if genlog_dir:
            os.makedirs(genlog_dir, exist_ok=True)
            extra, cwd = ["--genlog"], genlog_dir
        return (lambda: OmxPlayer(extra_args=extra, cwd=cwd)), PlayerError
    from player_mpv import MpvPlayer, PlayerError
    extra = unit.output.mpv_args() if unit.output else []
    return (lambda: MpvPlayer(extra_args=extra)), PlayerError


def play(screen, unit, usb_dev, role, video, genlog_dir, found_at):
    """Show the info screen, then play as CONDUCTOR or ENSEMBLE (sync.py).

    Returns only through an exception: Stop (signal), sync.PlayerExited (systemd restarts
    us) or halts with a message (unplayable file, USB drive removed, ...).
    """
    log.info("selected: %s (USB %s, role %s)", video, usb_dev, role)
    ok, problem, vinfo = media.probe_video(video, unit.kind)
    found = media.found_text(vinfo) if vinfo else None

    def unplayable(why):
        screen.show(messages.unplayable(unit.kind, unit.model, os.path.basename(video), found,
                                        media.can_play_text(unit.kind), portrait=(problem == "portrait")))
        log.info("halted: video cannot be played (%s)", why)
        halt()

    if not ok:
        unplayable(problem)
    unit.output = display.for_video(unit.output, unit.kind, (vinfo["dw"], vinfo["dh"]))
    info = messages.info(_version(), unit.kind, unit.model, role, unit.output.text(), found)
    screen.show(info)
    _sleep(INFO_SECONDS)

    player_factory, PlayerError = player_factory_for(unit, genlog_dir)
    last_check = [0.0]

    def usb_check():
        """Raise sync.Removed if the USB drive is gone (checked at most once a second)."""
        now = time.monotonic()
        if now - last_check[0] < 1.0:
            return
        last_check[0] = now
        if usb_dev not in media.find_usb_drives():
            raise sync.Removed()

    try:
        if role == roles.CONDUCTOR:
            sync.Conductor(player_factory, video, usb_check, _sleep, sync.unit_id()).run(found_at)
        else:
            sync.Ensemble(player_factory, video, usb_check, _sleep, screen, info).run()
    except sync.MultipleConductors:
        screen.show(messages.multiple_conductors(unit.kind))
        log.info("halted: multiple conductors")
        halt()
    except sync.VersionMismatch as e:
        screen.show(messages.version_mismatch(_version(), sync.PROTO, e.protos()))
        log.info("halted: version mismatch (others: proto %s)", e.protos())
        halt()
    except PlayerError as e:
        # the player did not come up (exited during start-up, no control channel): e.g. a broken file
        log.error("%s", e)
        unplayable("the player did not start")
    except sync.Removed:
        log.info("USB drive %s removed during playback", usb_dev)
        media.unmount(lazy=True)
        screen.show(messages.usb_removed())
        log.info("halted: USB removed")
        halt()


def main(argv=None):
    ap = argparse.ArgumentParser(description="paralloop")
    ap.add_argument("--debug-genlog", metavar="DIR",
                    help="3B+ only: pass --genlog to omxplayer; omxplayer.log is written in DIR")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s.%(msecs)03d %(name)s: %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    log.info("paralloop %s starting (uptime %.2fs)", _version(), _uptime())
    if os.geteuid() != 0:
        log.warning("not running as root; mounting will probably fail")
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    screen = Screen()
    model = roles.model()
    unit = Unit(roles.kind(model), model)
    log.info("model %r -> %s", model, unit.kind or "unsupported")
    try:
        if unit.kind is None:
            screen.setup()
            screen.show(messages.unsupported_model(model))
            log.info("halted: unsupported model")
            halt()
        unit.output = display.ensure_output(unit.kind, _sleep)
        log.info("HDMI: %s -> %s", unit.output.note, unit.output.text())
        screen.setup()
        usb_dev, role, video = wait_for_video(screen, unit)
        play(screen, unit, usb_dev, role, video, args.debug_genlog, time.monotonic())
    except Stop:
        log.info("stopped by signal")
        screen.clear()
        screen.close()
        return 0
    except sync.PlayerExited as e:
        log.error("%s", e)
        return 2   # non-zero: systemd restarts the service
    return 0


if __name__ == "__main__":
    sys.exit(main())
