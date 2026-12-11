# SPDX-License-Identifier: MIT
"""On-screen texts of paralloop (v0.2 specification, 2026-11-30).

Every error says what happened and, in a line or two, what to do next, for people who have not
read the manual. Lines are kept short (about 50 characters at most) so that they can be read
from a distance. Each function returns a list of lines. Python 3.7 compatible.
"""

APP = "paralloop"

# where the CONDUCTOR / ENSEMBLE ports are, per kind of player: only the two ports next to the
# LAN jack are used, upper = CONDUCTOR, lower = ENSEMBLE (2026-12-04)
PORT_HINTS = {
    "pi3": ("Use the USB ports next to the LAN jack:",
            "CONDUCTOR: upper port. ENSEMBLE: lower port."),
    "pi5": ("Use the blue USB ports:",
            "CONDUCTOR: upper port. ENSEMBLE: lower port."),
}


def model_name(kind, model=""):
    """Short name for the screens: 'Raspberry Pi 3B+', 'Raspberry Pi 5' (3A+ named as such)."""
    if model.startswith("Raspberry Pi 3 Model A Plus"):
        return "Raspberry Pi 3A+"
    return {"pi3": "Raspberry Pi 3B+", "pi5": "Raspberry Pi 5"}.get(kind, model or "unknown")


def info(version, kind, model, role, output, video):
    """The 4-second screen before playback."""
    return ["%s %s / %s" % (APP, version, model_name(kind, model)),
            "Role: %s" % role,
            output,
            "Video: %s" % video]


def unsupported_model(model):
    return ["Unsupported model: %s." % (model or "unknown"),
            "Use Raspberry Pi 3B+ or 5."]


def no_usb():
    return ["No USB drive found.",
            "Insert a USB drive (FAT32 or exFAT)."]


def no_video(kind, model, can_play):
    return ["No playable video file found on the USB drive.",
            "Put the video in the top folder of the drive",
            "as .mp4, .mov, .mkv or .m4v.",
            "",
            "%s can play:" % model_name(kind, model),
            can_play]


def multiple_usb():
    return ["Multiple USB drives found.",
            "Use only one USB drive and restart."]


def usb_removed():
    return ["USB drive removed.",
            "Insert it again and restart."]


def unknown_port(kind):
    return ["Unknown USB port.",
            "Plug the USB drive straight into the player",
            "(no USB hub), then restart.",
            ""] + list(PORT_HINTS.get(kind, ()))


def unplayable(kind, model, filename, found, can_play, portrait=False):
    """found: 'H.265, 3840x2160, 60fps' or None (the file could not be read as a video)."""
    lines = ["This video cannot be played.",
             "File : %s" % _short(filename, 44),
             "Found: %s" % (found or "no readable video stream"),
             "",
             "%s can play:" % model_name(kind, model),
             can_play]
    if portrait:
        lines += ["",
                  "Portrait videos are not supported.",
                  "Rotate 90° and export as landscape,",
                  "then turn the monitor to portrait."]
    return lines


def conductor_not_found():
    return ["Conductor not found. Waiting...",
            "Check the LAN cables and that the conductor is on."]


def multiple_conductors(kind):
    return ["Multiple conductors found.",
            "Use only one conductor and restart.",
            ""] + list(PORT_HINTS.get(kind, ()))


def version_mismatch(version, proto, others=()):
    """others: protos heard from other players."""
    lines = ["Version mismatch.",
             "This player: %s %s (proto %s)" % (APP, version, proto)]
    other = sorted(set(str(p) for p in others))
    if other:
        lines.append("Another player: proto %s" % ", ".join(other))
    lines.append("Use the same version on all players.")
    return lines


def _short(name, n):
    """Shorten a long file name in the middle so that the line stays readable."""
    if len(name) <= n:
        return name
    keep = n - 3
    return name[:keep - keep // 2] + "..." + name[-(keep // 2):]
