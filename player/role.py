# SPDX-License-Identifier: MIT
"""CONDUCTOR / ENSEMBLE role from the USB port the drive is plugged into.

Only the two ports next to the LAN jack are used, on both models: upper = CONDUCTOR,
lower = ENSEMBLE (2026-12-04: a USB 3 drive on a Pi5's black USB 2 port
stopped reading after seconds to minutes; the other ports are refused, "Unknown USB port").
- Raspberry Pi 3 Model B Plus: the two ports next to the LAN jack (table below, measured
  2026-11-28); the two ports at the edge are not used.
- Raspberry Pi 3 Model A Plus: always CONDUCTOR (it has only one USB port).
- Raspberry Pi 5: the two blue (USB 3) ports next to the LAN jack (table below, measured
  2026-11-30); the two black (USB 2) ports are not used. A blue port shows up under a
  different number for a USB 3 drive (SuperSpeed bus) and a USB 2 drive (High Speed bus).
- Any other model, or a port not in the table: unknown (None).
Python 3.7 compatible.
"""
import logging

log = logging.getLogger("role")

MODEL_PATH = "/proc/device-tree/model"
CONDUCTOR = "CONDUCTOR"
ENSEMBLE = "ENSEMBLE"

# USB device name as found under /sys (see media.usb_device_of) -> role
PORTS_3B_PLUS = {
    "1-1.1.2": CONDUCTOR,   # LAN side, upper
    "1-1.1.3": ENSEMBLE,    # LAN side, lower
    # edge, upper (1-1.3) and lower (1-1.2): not used
}

PORTS_PI5 = {
    "4-1": CONDUCTOR,       # blue, upper (USB 3 drive)
    "3-1": CONDUCTOR,       # blue, upper (USB 2 drive)
    "2-1": ENSEMBLE,        # blue, lower (USB 3 drive)
    "1-1": ENSEMBLE,        # blue, lower (USB 2 drive)
    # black, upper (1-2) and lower (3-2): not used
}

PI3 = "pi3"
PI5 = "pi5"


def kind(model_name=None):
    """'pi3' (3B+ / 3A+), 'pi5', or None for a model paralloop does not support."""
    if model_name is None:
        model_name = model()
    if model_name.startswith(("Raspberry Pi 3 Model B Plus", "Raspberry Pi 3 Model A Plus")):
        return PI3
    if model_name.startswith("Raspberry Pi 5"):
        return PI5
    return None


def model(path=MODEL_PATH):
    try:
        with open(path, "rb") as f:
            return f.read().replace(b"\0", b"").decode("ascii", "replace").strip()
    except OSError:
        return ""


def role_for(usb_dev, model_name=None):
    """Role for a drive on USB device usb_dev (e.g. '1-1.1.2'), or None if unknown."""
    if model_name is None:
        model_name = model()
    if model_name.startswith("Raspberry Pi 3 Model A Plus"):
        r = CONDUCTOR
    elif model_name.startswith("Raspberry Pi 3 Model B Plus"):
        r = PORTS_3B_PLUS.get(usb_dev)
    elif model_name.startswith("Raspberry Pi 5"):
        r = PORTS_PI5.get(usb_dev)
    else:
        r = None
    log.info("model %r, USB %s -> role %s", model_name, usb_dev, r or "unknown")
    return r
