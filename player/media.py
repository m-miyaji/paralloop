# SPDX-License-Identifier: MIT
"""USB media discovery for paralloop.

Finds a USB partition (/dev/sd*), mounts it read-only at MOUNT_POINT and picks
the first playable video file (by name) in the top-level directory.
No automounter (usbmount etc.) is used. Must run as root.
Python 3.7 compatible.
"""
import logging
import os
import re
import subprocess

log = logging.getLogger("media")

MOUNT_POINT = "/media/paralloop"
VIDEO_EXTENSIONS = (".mp4", ".mov", ".mkv", ".m4v")
BLKID = "/sbin/blkid"


class MediaError(Exception):
    pass


_USB_DEV_RE = re.compile(r"^\d+-\d+(\.\d+)*$")  # e.g. "1-1.2" (USB device, not interface "1-1.2:1.0")


def usb_device_of(disk):
    """USB device name (e.g. '1-1.2') a /sys/block/<disk> belongs to, or the disk name if not USB."""
    real = os.path.realpath(os.path.join("/sys/block", disk))
    dev = None
    for part in real.split("/"):
        if _USB_DEV_RE.match(part):
            dev = part          # keep the deepest USB device on the path
    return dev or disk


def find_usb_drives():
    """Return {usb_device: [partition devices]} for USB drives with media, e.g. {'1-1.2': ['/dev/sda1']}.

    Drives are counted per USB device: several sd* disks / partitions behind
    one USB device count as one drive. For each sd* disk its partitions are
    listed; a disk without a partition table is used as itself. Empty disks
    (size 0, e.g. a card reader with no card) are skipped.
    """
    drives = {}
    try:
        disks = sorted(d for d in os.listdir("/sys/block") if d.startswith("sd"))
    except OSError:
        return drives
    for disk in disks:
        base = os.path.join("/sys/block", disk)
        if _sectors(base) == 0:
            continue
        parts = sorted(
            p for p in os.listdir(base)
            if p.startswith(disk) and os.path.exists(os.path.join(base, p, "partition"))
        )
        parts = [p for p in parts if _sectors(os.path.join(base, p)) > 0]
        drives.setdefault(usb_device_of(disk), []).extend("/dev/" + n for n in (parts or [disk]))
    return drives


def _sectors(sysdir):
    try:
        with open(os.path.join(sysdir, "size")) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 0


def fs_type(device):
    try:
        out = subprocess.run([BLKID, "-o", "value", "-s", "TYPE", device],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             universal_newlines=True, timeout=10)
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def is_mounted(path=MOUNT_POINT):
    real = os.path.realpath(path)
    try:
        with open("/proc/mounts") as f:
            for line in f:
                fields = line.split()
                if len(fields) > 1 and fields[1].replace("\\040", " ") == real:
                    return True
    except OSError:
        pass
    return False


def unmount(path=MOUNT_POINT, lazy=False):
    """Unmount path if mounted. lazy=True (umount -l) for a drive that has been pulled out."""
    if is_mounted(path):
        cmd = ["umount", "-l", path] if lazy else ["umount", path]
        r = subprocess.run(cmd, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True)
        if r.returncode != 0:
            log.warning("%s failed: %s", " ".join(cmd), r.stdout.strip())
            return False
        log.info("unmounted %s%s", path, " (lazy)" if lazy else "")
    return True


def mount_readonly(device, path=MOUNT_POINT):
    """Mount device read-only at path. Returns the filesystem type."""
    os.makedirs(path, exist_ok=True)
    if not unmount(path):
        raise MediaError("cannot unmount previous mount at %s" % path)
    fstype = fs_type(device)
    attempts = []
    if fstype in ("vfat", "exfat"):
        attempts.append(["-t", fstype, "-o", "ro,iocharset=utf8"])
    if fstype:
        attempts.append(["-t", fstype, "-o", "ro"])
    attempts.append(["-o", "ro"])
    last = ""
    for opts in attempts:
        r = subprocess.run(["mount"] + opts + [device, path], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True)
        if r.returncode == 0:
            log.info("mounted %s (%s) read-only at %s [%s]", device, fstype or "?", path, " ".join(opts))
            return fstype
        last = r.stdout.strip()
        log.warning("mount %s %s failed: %s", " ".join(opts), device, last)
    raise MediaError("cannot mount %s: %s" % (device, last))


def mount_partitions(devices, path=MOUNT_POINT):
    """Mount the first of the given partitions that mounts. Returns (device, fstype) or None."""
    for dev in devices:
        try:
            return dev, mount_readonly(dev, path)
        except MediaError as e:
            log.warning("%s", e)
    return None


OMX_BIN = "/usr/bin/omxplayer.bin"
FFPROBE = "/usr/bin/ffprobe"

# What each kind of player can play (v0.2 specification, 2026-11-30). Allow-list:
# anything else (ProRes, VP9, AV1, H.264 on a Pi5, ...) is refused. Landscape only (width >= height
# after the rotation in the file's metadata).
CAPS = {
    "pi3": {"codecs": ("h264",), "max_w": 1920, "max_h": 1080, "max_fps": 60.0,
            "pix_fmts": ("yuv420p", "yuvj420p")},
    "pi5": {"codecs": ("hevc",), "max_w": 3840, "max_h": 2160, "max_fps": 60.0,
            "pix_fmts": ("yuv420p", "yuvj420p", "yuv420p10le")},
}
CODEC_NAMES = {"h264": "H.264", "hevc": "H.265", "prores": "ProRes", "vp9": "VP9", "vp8": "VP8",
               "av1": "AV1", "mpeg4": "MPEG-4", "mpeg2video": "MPEG-2", "mjpeg": "Motion JPEG",
               "dnxhd": "DNxHD", "theora": "Theora", "wmv3": "WMV", "vc1": "VC-1"}
FPS_SLACK = 0.5          # 60 means up to 60.5 (59.94 and 60 are fine)

_STREAM_RE = re.compile(r"^\s*Stream #\S+?.*?: Video: (\w+)(.*)$", re.M)
_SIZE_RE = re.compile(r", (\d{2,5})x(\d{2,5})")
_FPS_RE = re.compile(r", ([\d.]+) fps")
_TBR_RE = re.compile(r", ([\d.]+k?) tbr")
_PIX_RE = re.compile(r"\b(yuvj?\d{3}p\w*|nv\d\d|p0\d\d\w*|gbrp\w*|gray\w*|rgb\w*|bgr\w*|argb|rgba|bgra|abgr|yuva\w*)\b")
_ROT_TAG_RE = re.compile(r"^\s*rotate\s*:\s*(-?\d+)", re.M)
_ROT_MATRIX_RE = re.compile(r"rotation of (-?[\d.]+) degrees")


def parse_probe(text):
    """ffmpeg-style stream listing (`ffprobe -hide_banner FILE` on a Pi5, `omxplayer.bin -i FILE`
    on a 3B+) -> dict for the first video stream that is not a cover picture, or None.
    Keys: codec (ffmpeg name), w, h (coded size), fps (float or None), pix_fmt (or None),
    rotation (degrees, 0 if none) and dw, dh (size as shown, after the rotation)."""
    streams = list(_STREAM_RE.finditer(text))
    for k, m in enumerate(streams):
        rest = m.group(2)
        if "attached pic" in rest:
            continue
        size = _SIZE_RE.search(rest)
        if not size:
            continue
        w, h = int(size.group(1)), int(size.group(2))
        fps = None
        f = _FPS_RE.search(rest)
        if f:
            fps = float(f.group(1))
        else:
            t = _TBR_RE.search(rest)
            if t and not t.group(1).endswith("k"):
                fps = float(t.group(1))
        pix = _PIX_RE.search(rest[:size.start()])
        # metadata lines of this stream: up to the next "Stream #" line
        end = streams[k + 1].start() if k + 1 < len(streams) else len(text)
        block = text[m.end():end]
        rot = 0
        r = _ROT_MATRIX_RE.search(block)
        if r:
            rot = int(round(float(r.group(1))))
        else:
            r = _ROT_TAG_RE.search(block)
            if r:
                rot = int(r.group(1))
        swapped = abs(rot) % 180 == 90
        return {"codec": m.group(1), "w": w, "h": h, "fps": fps,
                "pix_fmt": pix.group(1) if pix else None, "rotation": rot,
                "dw": h if swapped else w, "dh": w if swapped else h}
    return None


def codec_name(codec):
    return CODEC_NAMES.get(codec, codec.upper())


def fps_text(fps):
    if fps is None:
        return "?fps"
    return ("%dfps" % round(fps)) if abs(fps - round(fps)) < 0.005 else ("%.2ffps" % fps)


def found_text(info):
    """'H.265, 3840x2160, 60fps' (size as shown, after rotation). Unusual pixel formats are named."""
    name = codec_name(info["codec"])
    if info.get("pix_fmt") and info["pix_fmt"] not in ("yuv420p", "yuvj420p"):
        name += " (%s)" % info["pix_fmt"]
    return "%s, %dx%d, %s" % (name, info["dw"], info["dh"], fps_text(info["fps"]))


def can_play_text(kind):
    """'H.264, up to 1920x1080, 60fps' for the kind of player."""
    c = CAPS[kind]
    return "%s, up to %dx%d, %dfps" % (" / ".join(codec_name(x) for x in c["codecs"]),
                                      c["max_w"], c["max_h"], c["max_fps"])


def check_video(info, kind):
    """(ok, problem) for a parse_probe() result. problem: None, 'portrait', 'codec', 'pix_fmt',
    'size' or 'fps' (the first one that applies, portrait first)."""
    c = CAPS[kind]
    if info["dw"] < info["dh"]:
        return False, "portrait"
    if info["codec"] not in c["codecs"]:
        return False, "codec"
    if info["pix_fmt"] is not None and info["pix_fmt"] not in c["pix_fmts"]:
        return False, "pix_fmt"
    if info["w"] > c["max_w"] or info["h"] > c["max_h"]:
        return False, "size"
    if info["fps"] is not None and info["fps"] > c["max_fps"] + FPS_SLACK:
        return False, "fps"
    return True, None


def probe_text(path, kind):
    """Stream listing for path: `omxplayer.bin -i` on a 3B+ (no extra package; calling the binary
    directly avoids the launcher's D-Bus setup), `ffprobe -hide_banner` on a Pi5."""
    if kind == "pi3":
        cmd, env = [OMX_BIN, "-i", path], dict(os.environ, LD_LIBRARY_PATH="/opt/vc/lib")
    else:
        cmd, env = [FFPROBE, "-hide_banner", path], None
    try:
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, timeout=20, env=env).stdout
    except (OSError, subprocess.SubprocessError) as e:
        return "probe failed: %s" % e


def probe_video(path, kind):
    """(ok, problem, info) for the file on this kind of player. info is None if no video stream
    could be read (broken file, not a video): problem is then 'unreadable'."""
    out = probe_text(path, kind)
    info = parse_probe(out)
    if info is None:
        log.info("probe: no video stream (%s)", (out.strip().splitlines()[-1:] or ["no output"])[0])
        return False, "unreadable", None
    ok, problem = check_video(info, kind)
    log.info("probe: %s, rotation %d, pix_fmt %s -> %s", found_text(info), info["rotation"],
             info["pix_fmt"], "ok" if ok else problem)
    return ok, problem, info


def pick_video(directory=MOUNT_POINT):
    """First playable file (by name) in the top-level directory, or None.

    Hidden entries (starting with '.') are ignored; extension match is
    case-insensitive. Name order: case-insensitive, ties broken by exact name.
    """
    try:
        names = os.listdir(directory)
    except OSError as e:
        log.warning("cannot list %s: %s", directory, e)
        return None
    files = []
    for name in names:
        if name.startswith("."):
            continue
        if not name.lower().endswith(VIDEO_EXTENSIONS):
            continue
        full = os.path.join(directory, name)
        if os.path.isfile(full):
            files.append(name)
    files.sort(key=lambda n: (n.casefold(), n))
    log.info("playable files: %s", files or "none")
    return os.path.join(directory, files[0]) if files else None
