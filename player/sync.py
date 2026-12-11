# SPDX-License-Identifier: MIT
"""CONDUCTOR / ENSEMBLE synchronisation.

CONDUCTOR
  Broadcasts its state 10 times a second to 255.255.255.255:50123 as JSON
  {app, proto, id, seq, loop, pos, dur, seam, state[, go]}. On start it waits 15 s
  (state "waiting") before playing; 4 s before the end of the wait it starts
  its player paused at the head. Then it sends two "starting" packets with
  go = seconds until every unit should pass position 0 (START_LEAD); each unit,
  conductor included, presses Play early by its own player's time to reach 0
  (omxplayer waits at -0.2, mpv at 0.0).
  `seam` is how long after the end of the video the conductor's player passes 0
  again (omxplayer 0.20 s, mpv +0.03 s; an mpv conductor measures its own from the 2nd wrap on and
  sends that, it differs per video): the ensemble follows the conductor's seam.
  Plays at 1.0 and never changes its rate.
  `loop` goes up by one when the position jumps back (the --loop seam).
  `pos` is the position at the moment the packet is sent.
  If another conductor is heard during the start wait, it stops ("Multiple conductors
  found...") and keeps sending state "conflict" so that the other one stops too.

ENSEMBLE
  Never answers. Estimates the conductor position from the recent packets
  (receive time taken by a receiver thread the moment a packet arrives) and
  corrects its own player once a second:
    |error| <= 10 ms   -> alternate 0.999 / 1.001 (by the sign of the error)
    |error| >  10 ms   -> rate = 1 - error / CORR_TIME (4 s), limited to +-0.5 %
    |error| >  0.5 s   -> join: seek to conductor + 2 s, read the landing (paused),
                          Play when the conductor reaches it
  The period of the work is the conductor's video:
    ensemble video shorter (by more than 0.4 % of the conductor's duration): hold the
        last frame (paused, silent), start again from the head with the conductor
    ensemble video longer (by more than 0.4 %): shortly before the conductor wraps,
        seek to the head while playing, timed to pass 0 with the conductor (the rest
        is cut)
    about the same length (within 0.4 %, e.g. 0.24 s for 60 s) and the same seam (same
        kind of player): the ensemble loops by itself, the rate absorbs the rest
    same length, other seam (3B+ and Pi5 mixed): hold or cut as above, whichever fits
        the conductor's seam
  The player timings (HEAD_POS, PLAY_LATENCY, HEAD_SEEK_DELAY, SEAM, END_GUARD) are
  attributes of the player class (player_omx.OmxPlayer, player_mpv.MpvPlayer).
  No packets for 3 s -> stop the player, "Conductor not found. Waiting...".
  Writes one line per second to /run/paralloop/ensemble.csv.

All timing uses time.monotonic() (the wall clock jumps after boot).
Python 3.7 compatible.
"""
import json
import logging
import os
import socket
import threading
import time
from collections import deque

import messages

log = logging.getLogger("sync")

APP = "paralloop"
PROTO = 2                   # 2: v0.2 (seam and go in the packets; mixed 3B+ / Pi5)
PORT = 50123
BROADCAST = "255.255.255.255"
SEND_HZ = 10
CONDUCTOR_START_WAIT = 15.0
CONDUCTOR_PREPARE = 4.0        # s: the conductor starts omxplayer (paused at the head) this long before the wait ends
CONDUCTOR_TIMEOUT = 3.0
DEADBAND = 0.010            # s: within this, alternate 0.999 / 1.001
JOIN_THRESHOLD = 0.5        # s: beyond this, join (jump) instead of rate correction
JOIN_LEAD = 2.0             # s: jump this far ahead of the conductor
SEEK_SETTLE = 0.6           # s: after SetPosition, wait this long before pausing on the landing
CORR_TIME = 4.0             # s: rate = 1 - error / CORR_TIME (then limited to +-0.5 %); 10 s was too slow
CONTROL_PERIOD = 1.0        # s: how often the rate is updated
SEAM_QUIET = 1.5            # s: no rate update / join this long after a wrap, seek or resume
SAME_LENGTH = 0.004         # |ensemble dur - conductor dur| within this fraction of the conductor's duration
                            # -> the ensemble loops by itself (the rate, max 0.5 %, can absorb it each loop)
ARM_BEFORE_WRAP = 0.35      # s: while holding, seek to the head this long before the conductor wraps
START_LEAD = 0.30           # s: "starting": every unit passes 0 this long after the first starting packet
START_LATE = 0.08           # s: later than this for the common start -> join instead
SEAM_MATCH = 0.05           # s: seams this close -> the ensemble may loop by itself
HOLD_MARGIN = 0.05          # s: hold only if the pause comes at least this long before Play
DEFAULT_SEAM = 0.20         # s: seam if a packet has none
FAST_AFTER_WRAP = 1.0       # s: after its wrap the conductor sends at FAST_HZ (the ensemble sees it moving sooner)
FAST_HZ = 50
MOVING_MIN = 0.03           # s: conductor positions at or above this count as "moving" after its wrap
MOVING_SAMPLES = 3          # this many such packets -> the conductor's new loop is known
SEAM_VARIES = 0.1           # s: a conductor seam this long (omxplayer) is not regular: wait until it moves
JOIN_AFTER = 0.1            # s: join once an omxplayer conductor is this far into its new loop (moving for sure)
JOIN_AHEAD = 0.6            # s: joining a moving conductor (mpv), seek this far ahead of it while paused
JOIN_SETTLE = 0.45          # s: and let the paused seek settle this long before Play (HEVC 1080p on a Pi5:
                            # Play 0.1-0.2 s after the seek ran 50-180 ms late, after 0.4 s always +30 ms)
HOLD_PRESEEK = 0.08         # s: mpv hold -> head: seek(0) paused this long before Play (lets it settle;
                            # frame 0 shows that much early, instead of 4-5 frames ahead after the start)
JOIN_PLAY_LATE = 0.04       # s: Play this much later than planned: after a settled paused seek a Pi5 runs ~40 ms
                            # ahead (+30 ms alone, +40..50 ms against a 3B+ conductor, 2026-12-03)
SEAM_MEASURE = True         # mpv conductor: measure its own seam each loop and send that (it differs per video:
                            # +15..+45 ms for the same 30 s test at 24..60 fps, 2026-12-07; the same each time)
SEAM_LIMITS = (-0.05, 0.10) # s: measured seams outside this are not used
REF_BEFORE_END = 0.25       # s: around the conductor's seam, time it from its position taken at least this
                            #    long before its end (omxplayer reports 0.000 for a while after the wrap,
                            #    before it really moves; seen on 3B+, 2026-12-03)
STEP = 0.05                 # s: ensemble control loop period
RUN_DIR = "/run/paralloop"

MSG_CONDUCTOR_NOT_FOUND = messages.conductor_not_found()
OTHER_CONDUCTOR_WINDOW = 5.0   # s: a conductor counts as present if heard within this time
LISTEN_BEFORE_START = 1.5   # s: an ensemble listens this long before it gets ready to play (to hear other
                            #    conductors / other versions; a halted conductor announces only twice a second)


class Removed(Exception):
    """The USB drive was pulled out (raised by the usb_check callback)."""


class MultipleConductors(Exception):
    """More than one conductor heard before playback started (both stop)."""


class VersionMismatch(Exception):
    """A unit with the same app but another proto was heard before playback started.
    args[0]: the protos heard."""

    def protos(self):
        return list(self.args[0]) if self.args else []


class PlayerExited(Exception):
    def __init__(self, rc):
        Exception.__init__(self, "player exited unexpectedly (rc=%s)" % rc)


def display_lag(player):
    """While playing, how far the frame on the screen is behind the player's own position."""
    return getattr(player, "DISPLAY_LAG", 0.0)


def to_zero(player):
    """Seconds from Play (paused at the head) until frame 0 is on the screen, playing."""
    return -player.HEAD_POS + player.PLAY_LATENCY + display_lag(player)


def _mono():
    return time.monotonic()


def unit_id():
    """Id of this unit for the sync packets: the last 8 hex digits of the board serial number
    (/proc/device-tree/serial-number, else /proc/cpuinfo). Not the host name: every unit made
    from the distribution image is called "paralloop"."""
    serial = ""
    try:
        with open("/proc/device-tree/serial-number", "rb") as f:
            serial = f.read().replace(b"\0", b"").decode("ascii", "replace").strip()
    except OSError:
        pass
    if not serial:
        try:
            with open("/proc/cpuinfo") as f:
                for line in f:
                    if line.startswith("Serial"):
                        serial = line.split(":", 1)[1].strip()
        except OSError:
            pass
    serial = serial.lower()
    if serial.startswith("0x"):
        serial = serial[2:]
    return serial[-8:] if serial else socket.gethostname()


def _csv_open(name, header):
    try:
        os.makedirs(RUN_DIR, exist_ok=True)
        path = os.path.join(RUN_DIR, name)
        new = not os.path.exists(path) or os.path.getsize(path) == 0
        f = open(path, "a", buffering=1)
        if new:
            f.write(header + "\n")
        log.info("recording to %s", path)
        return f
    except OSError as e:
        log.warning("cannot write %s: %s", RUN_DIR, e)
        return None


def _fit(pts):
    """Least-squares line pos = k t + c through [(t, pos)] -> (k, c), or None."""
    n = len(pts)
    if n < 5:
        return None
    mt = sum(t for t, _ in pts) / n
    mp = sum(x for _, x in pts) / n
    den = sum((t - mt) ** 2 for t, _ in pts)
    if den <= 0:
        return None
    k = sum((t - mt) * (x - mp) for t, x in pts) / den
    return (k, mp - k * mt) if k > 0.5 else None


class SeamMeter(object):
    """The conductor's own seam (from the end of the video to passing 0 again), from its positions:
    a line fitted to the last 3 s before the end and one fitted to 0.15-1.0 s after the wrap
    (fitted lines: mpv time-pos moves in whole frames)."""

    def __init__(self, dur):
        self.dur = dur
        self.before = []
        self.last_before = None
        self.after = None

    def add(self, t, pos, wrapped):
        """pos: the player's own position. Returns a measured seam (s) once per wrap, else None."""
        if wrapped:
            self.last_before, self.before = self.before, []
            self.after = []
        if self.after is not None:
            if pos < 1.0:
                if pos > 0.15:
                    self.after.append((t, pos))
                return None
            before, after, self.after = self.last_before, self.after, None
            lb = _fit([q for q in before if q[1] < self.dur - 0.1])
            la = _fit(after)
            if lb is None or la is None:
                return None
            return (-la[1] / la[0]) - ((self.dur - lb[1]) / lb[0])
        if pos > self.dur - 3.0:
            self.before.append((t, pos))
        return None


# =========================================================================
class Conductor(object):
    def __init__(self, player_factory, video, usb_check, sleep, host_id):
        self.player_factory = player_factory
        self.video = video
        self.usb_check = usb_check
        self.sleep = sleep
        self.id = host_id
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.seq = 0
        self.loop = 0
        self.dur = None
        self.seam = None
        self.send_fail = 0
        self.send_fail_logged = 0.0
        self.csv = _csv_open("conductor.csv", "mono,wall,seq,loop,pos,state")
        self.last_csv = 0.0
        self.view = ConductorView(ignore_id=host_id)   # to hear other conductors
        self.warned_others = set()

    def start_conflict_announce(self, state):
        """Keep telling the network that this conductor exists (state "conflict"), twice a second,
        for as long as we are halted: the other conductor may not have heard us yet (e.g. we had
        no address when we heard it), and must stop too if it is still in its start wait."""
        def announce():
            while True:
                self.send(state, None)
                time.sleep(0.5)
        th = threading.Thread(target=announce, name="conflict-announce")
        th.daemon = True
        th.start()

    def check_other_conductors(self, playing):
        """Before playback: another conductor -> MultipleConductors, a unit with another proto ->
        VersionMismatch. While playing: log once per id."""
        self.view.poll()
        mism = self.view.mismatch_recent(_mono())
        if mism and not playing:
            log.warning("unit(s) with another proto heard during the start wait: %s; stopping", mism)
            self.start_conflict_announce("mismatch")
            raise VersionMismatch([p for _, p in mism])
        others = self.view.ids_recent(_mono(), exclude=self.id)
        if not others:
            return
        if not playing:
            log.warning("other conductor(s) %s heard during the start wait: stopping",
                        ", ".join("%s (%s)" % (i, self.view.seen[i][1]) for i in others))
            self.start_conflict_announce("conflict")
            raise MultipleConductors()
        for i in others:
            if i not in self.warned_others:
                self.warned_others.add(i)
                log.warning("another conductor %s (%s) appeared while playing; carrying on",
                            i, self.view.seen[i][1])

    def send(self, state, pos, go=None):
        self.seq += 1
        msg = {"app": APP, "proto": PROTO, "id": self.id, "seq": self.seq, "loop": self.loop,
               "pos": None if pos is None else round(pos, 4),
               "dur": None if self.dur is None else round(self.dur, 4),
               "seam": None if self.seam is None else round(self.seam, 4), "state": state}
        if go is not None:
            msg["go"] = round(go, 4)
        try:
            self.sock.sendto(json.dumps(msg, separators=(",", ":")).encode(), (BROADCAST, PORT))
            if self.send_fail:
                log.info("sending works now (after %d failed sends)", self.send_fail)
                self.send_fail = 0
        except OSError as e:
            # e.g. "Network is unreachable" until the interface has an address (DHCP or 169.254.x.x)
            self.send_fail += 1
            now = _mono()
            if self.send_fail == 1 or now - self.send_fail_logged >= 10.0:
                self.send_fail_logged = now
                log.warning("send failed (%d so far): %s", self.send_fail, e)
        now = _mono()
        if self.csv and now - self.last_csv >= 1.0:
            self.last_csv = now
            self.csv.write("%.3f,%.3f,%d,%d,%s,%s\n" % (now, time.time(), self.seq, self.loop,
                                                        "" if pos is None else "%.4f" % pos, state))

    def measured_seam(self, m, seams):
        """A seam measured at wrap len(seams)+1. The first is not used (after the start it can differ by
        +-35 ms); from the second on, the median of those is sent."""
        ok = SEAM_LIMITS[0] <= m <= SEAM_LIMITS[1]
        if ok and self.loop >= 2:
            seams.append(m)
            v = sorted(seams)[len(seams) // 2]
            self.seam = v
        log.info("conductor seam at loop %d: %+.3f s%s -> sending %+.3f", self.loop, m,
                 "" if ok else " (out of range: not used)", self.seam)

    def run(self, started_at):
        """started_at: monotonic time when the video was found (the 15 s wait counts from there)."""
        period = 1.0 / SEND_HZ
        go = started_at + CONDUCTOR_START_WAIT
        log.info("conductor %s: waiting %.0f s before playing", self.id, CONDUCTOR_START_WAIT)
        player = None
        nxt = _mono()
        try:
            while _mono() < go:
                self.send("waiting", None)
                self.usb_check()
                self.check_other_conductors(playing=False)
                if player is None and _mono() >= go - CONDUCTOR_PREPARE:
                    player = self.player_factory()
                    player.start(self.video)            # blocks ~0.5-2.2 s (no packets meanwhile)
                    player.pause()
                    self.dur = player.duration()
                    self.seam = player.SEAM
                    self.sleep(0.3)
                    player.seek(0.0)                    # paused: waits at the head (HEAD_POS)
                    log.info("conductor ready at the head (paused at %s)", player.position())
                    nxt = _mono()
                    continue
                nxt += period
                self.sleep(max(0.0, min(nxt, go) - _mono()))
            if player is None:                          # (only if the wait was shorter than the preparation)
                player = self.player_factory()
                player.start(self.video)
                self.dur = player.duration()
                self.seam = player.SEAM
            else:
                # tell the ensemble units (waiting paused at the head) when to pass 0 together with us
                zero_at = _mono() + START_LEAD
                self.send("starting", None, go=zero_at - _mono())
                self.send("starting", None, go=zero_at - _mono())
                self.sleep(max(0.0, zero_at - to_zero(player) - _mono()))
                player.play()
            log.info("conductor playing (duration %s s)", self.dur)
            meter = SeamMeter(self.dur) if SEAM_MEASURE and self.dur and player.SEAM < SEAM_VARIES else None
            seams = []
            prev = None
            wrapped_at = -1e9
            nxt = _mono()
            while True:
                if not player.is_running():
                    raise PlayerExited(player.proc.returncode)
                pos, t = player.position_at()
                if pos is not None:
                    wrapped = prev is not None and pos < prev - 1.0
                    if wrapped:
                        self.loop += 1
                        wrapped_at = _mono()
                        log.info("conductor loop %d (%.3f -> %.3f)", self.loop, prev, pos)
                    prev = pos
                    if meter is not None:
                        m = meter.add(t, pos + getattr(player, "DISPLAY_LAG", 0.0), wrapped)
                        if m is not None:
                            self.measured_seam(m, seams)
                    pos += _mono() - t            # position at the moment of sending (conductor plays at 1.0)
                self.send("playing", pos)
                self.usb_check()
                if self.seq % SEND_HZ == 0:               # about once a second
                    self.check_other_conductors(playing=True)
                nxt += (1.0 / FAST_HZ) if _mono() - wrapped_at < FAST_AFTER_WRAP else period
                if nxt < _mono() - 1.0:
                    nxt = _mono()
                self.sleep(max(0.0, nxt - _mono()))
        finally:
            if player is not None:
                player.stop()


# =========================================================================
class ConductorView(object):
    """Receives conductor packets (receiver thread) and estimates the conductor position."""

    def __init__(self, ignore_id=None):
        self.ignore_id = ignore_id              # a conductor listens too, and ignores its own packets
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):     # lets the offline simulation run conductor + ensemble in one process
            try:
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        self.sock.bind(("", PORT))
        self.inbox = deque(maxlen=200)          # (t_arrival, bytes, addr) from the thread
        self.recent = deque(maxlen=10)          # (t_arrival, pos) of the current loop while playing
        self.last = None
        self.last_t = None
        self.conductor_id = None
        self.loop = None
        self.loop_changed_at = -1e9
        self.first_t = None                     # arrival time of the first packet from any unit
        self.starting_at = None                 # arrival time of the last "starting" packet
        self.zero_at = None                     # monotonic time at which the conductor passes 0 (from "go")
        self.ref = None                         # (t, estimate, loop): last estimate taken clear of the end
        self.other_conductors = set()              # ids of further conductors seen (warned once each)
        self.seen = {}                          # id -> (last arrival time, address) of every conductor heard
        self.mismatch = {}                      # (id, proto) -> (last arrival time, address): other proto
        self.packets = 0
        th = threading.Thread(target=self._rx, name="sync-rx")
        th.daemon = True
        th.start()

    def _rx(self):
        while True:
            try:
                data, addr = self.sock.recvfrom(2048)
            except OSError as e:
                log.warning("recv failed: %s", e)
                time.sleep(0.5)
                continue
            self.inbox.append((_mono(), data, addr))

    def poll(self):
        """Process the packets received since the last call."""
        while self.inbox:
            t, data, addr = self.inbox.popleft()
            try:
                m = json.loads(data.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(m, dict) or m.get("app") != APP:
                continue
            if self.first_t is None:
                self.first_t = t
            if m.get("proto") != PROTO:
                key = (m.get("id"), m.get("proto"))
                if key not in self.mismatch:
                    log.warning("unit %s (%s) speaks proto %s, we speak %s", key[0], addr[0], key[1], PROTO)
                self.mismatch[key] = (t, addr[0])
                continue
            if self.first_t is None:
                self.first_t = t
            if m.get("id") is not None:
                self.seen[m.get("id")] = (t, addr[0])
            if self.ignore_id is not None and m.get("id") == self.ignore_id:
                continue                                    # our own broadcast (on a conductor)
            if self.conductor_id is None:
                self.conductor_id = m.get("id")
                log.info("conductor is %s (%s)", self.conductor_id, addr[0])
            elif m.get("id") != self.conductor_id:
                other = m.get("id")
                if other not in self.other_conductors:         # warn once per extra conductor
                    self.other_conductors.add(other)
                    log.warning("another conductor %s (%s) is sending; following %s only. "
                                "Use one CONDUCTOR per network.", other, addr[0], self.conductor_id)
                continue                                    # follow only the first conductor seen
            seq = m.get("seq")
            if not isinstance(seq, int):
                continue
            if self.last is not None:
                if seq == self.last["seq"]:
                    continue                                # duplicate
                if seq < self.last["seq"]:
                    log.info("conductor restarted (seq %d -> %d)", self.last["seq"], seq)
                    self.recent.clear()
                    self.loop = None
            self.packets += 1
            if m.get("loop") != self.loop:
                if self.loop is not None:
                    self.loop_changed_at = t
                self.loop = m.get("loop")
                self.recent.clear()
            self.last, self.last_t = m, t
            if m.get("state") == "starting":
                self.starting_at = t
                go = m.get("go")
                self.zero_at = t + float(go) if isinstance(go, (int, float)) else None
            if m.get("state") == "playing" and isinstance(m.get("pos"), (int, float)):
                self.recent.append((t, float(m["pos"])))
                d = self.dur()
                if d and len(self.recent) >= 5 and float(m["pos"]) <= d - REF_BEFORE_END:
                    self.ref = (t, self.estimate(t), self.loop)
            else:
                self.recent.clear()

    def alive(self, now):
        return self.last_t is not None and now - self.last_t < CONDUCTOR_TIMEOUT

    def mismatch_recent(self, now):
        """(id, proto) of units with another proto heard within OTHER_CONDUCTOR_WINDOW."""
        return sorted(k for k, (t, _) in self.mismatch.items() if now - t < OTHER_CONDUCTOR_WINDOW)

    def ids_recent(self, now, exclude=None):
        """Ids of the conductors heard within OTHER_CONDUCTOR_WINDOW (optionally without one id)."""
        return sorted(i for i, (t, _) in self.seen.items()
                      if now - t < OTHER_CONDUCTOR_WINDOW and i != exclude)

    def state(self):
        return self.last.get("state") if self.last else None

    def dur(self):
        d = self.last.get("dur") if self.last else None
        return float(d) if isinstance(d, (int, float)) else None

    def moving_estimate(self, now, min_pos=MOVING_MIN):
        """After the conductor's wrap: its position at `now` from the packets showing it moving
        (pos >= min_pos), or None until there are MOVING_SAMPLES of them."""
        mv = sorted(p + (now - t) for t, p in self.recent if p >= min_pos)
        if len(mv) < MOVING_SAMPLES:
            return None
        return mv[len(mv) // 2]

    def seam(self):
        s = self.last.get("seam") if self.last else None
        return float(s) if isinstance(s, (int, float)) else DEFAULT_SEAM

    def estimate(self, now):
        """Conductor position at monotonic time `now` (the conductor plays at 1.0), or None."""
        if not self.recent:
            return None
        vals = sorted(p + (now - t) for t, p in self.recent)
        n = len(vals)
        mid = vals[n // 4: n - n // 4] or vals              # trimmed mean (drop the outer quarters)
        return sum(mid) / len(mid)


# =========================================================================
class Ensemble(object):
    def __init__(self, player_factory, video, usb_check, sleep, screen, info_lines):
        self.player_factory = player_factory
        self.video = video
        self.usb_check = usb_check
        self.sleep = sleep
        self.screen = screen
        self.info_lines = info_lines
        self.view = ConductorView()
        self.player = None
        self.prepared = False                # paused at the head, waiting for the conductor's start
        self.has_played = False              # True once playback has started (then other conductors are only logged)
        self.sdur = None
        self.mode = None                     # "same" | "short" | "long"
        self.state = "init"
        self.errs = []
        self.last_control = 0.0
        self.quiet_until = 0.0
        self.prev_pos = None
        self.joins = 0
        self.csv = _csv_open("ensemble.csv", "mono,wall,state,mode,conductor_seq,conductor_loop,conductor_pos_est,"
                                          "ensemble_pos,err_ms,rate_k,joins,packets")
        self.last_csv = 0.0

    # ---- helpers -----------------------------------------------------------
    def precheck(self, now=None):
        """Before playback has started: another proto -> VersionMismatch, two or more conductors ->
        MultipleConductors. After that: nothing (only logged by ConductorView)."""
        if self.has_played:
            return
        now = _mono() if now is None else now
        mism = self.view.mismatch_recent(now)
        if mism:
            log.warning("unit(s) with another proto heard before playback: %s; stopping", mism)
            self.stop_player()
            raise VersionMismatch([p for _, p in mism])
        ids = self.view.ids_recent(now)
        if len(ids) >= 2:
            log.warning("conductors %s heard before playback: stopping",
                        ", ".join("%s (%s)" % (i, self.view.seen[i][1]) for i in ids))
            self.stop_player()
            raise MultipleConductors()

    def listened_enough(self, now):
        return self.view.first_t is not None and now - self.view.first_t >= LISTEN_BEFORE_START

    def mdur(self):
        return self.view.dur()

    def ahead(self, spos, mpos):
        """Error: ensemble - conductor (s), wrapped by the conductor's duration into (-dur/2, dur/2]
        (around the conductor's seam one of the two is already in the next loop)."""
        d = spos - mpos
        D = self.mdur()
        if D:
            d = (d + D / 2.0) % D - D / 2.0
        return d

    def wait(self, seconds):
        end = _mono() + seconds
        while True:
            self.view.poll()
            self.usb_check()
            self.precheck()
            left = end - _mono()
            if left <= 0:
                return
            self.sleep(min(0.02, left))

    def stop_player(self):
        if self.player is not None:
            self.player.stop()
            self.player = None
        self.prepared = False

    def record(self, now, spos=None, mpos=None, err=None, force=False):
        if not self.csv or (now - self.last_csv < 1.0 and not force):
            return
        self.last_csv = now
        last = self.view.last or {}
        fmt = lambda v, f: "" if v is None else f % v
        self.csv.write(",".join([
            "%.3f" % now, "%.3f" % time.time(), self.state, self.mode or "",
            str(last.get("seq", "")), str(last.get("loop", "")),
            fmt(mpos, "%.4f"), fmt(spos, "%.4f"), fmt(None if err is None else err * 1e3, "%.1f"),
            str(self.player.rate_k if self.player else ""), str(self.joins), str(self.view.packets)]) + "\n")

    # ---- main loop -----------------------------------------------------------
    def run(self):
        try:
            self._run()
        finally:
            self.stop_player()

    def _run(self):
        start = _mono()
        while True:
            self.view.poll()
            self.usb_check()
            now = _mono()
            self.precheck(now)
            if not self.view.alive(now):
                if now - start >= CONDUCTOR_TIMEOUT and self.state != "lost":
                    if self.player is not None:
                        log.info("conductor lost: stopping playback")
                    self.stop_player()
                    self.state = "lost"
                    self.screen.show(MSG_CONDUCTOR_NOT_FOUND)
                self.record(now)
                self.sleep(STEP)
                continue
            mstate = self.view.state()
            st = self.view.starting_at
            if self.prepared and st is not None and now - st < 0.5:
                self.view.starting_at = None
                self.start_with_conductor(zero_at=self.view.zero_at)
                continue
            if mstate == "starting":
                self.sleep(0.005)
                continue
            if not self.has_played and not self.listened_enough(now):
                self.sleep(0.05)                   # listen a moment first (other conductors / versions)
                continue
            if mstate == "waiting":
                # the conductor is in its start wait: get ready at the head, paused, to start with it
                if self.player is None or not self.prepared:
                    self.stop_player()
                    self.prepare_at_head()
                self.record(now)
                self.sleep(0.005)                  # react quickly to the conductor's first "playing"
                continue
            if mstate != "playing":
                if self.player is not None:
                    log.info("conductor is %s: stopping playback", mstate)
                    self.stop_player()
                if self.state != "conductor_waiting":
                    self.state = "conductor_waiting"
                    self.screen.show(self.info_lines)
                self.record(now)
                self.sleep(STEP)
                continue
            if self.view.estimate(now) is None:            # playing, but no position yet
                self.sleep(0.01)
                continue
            if self.player is None:
                self.start_player()
                continue
            if self.prepared:
                self.start_with_conductor()
                continue
            self.step()

    def prepare_at_head(self):
        """While the conductor waits: start the player, pause at once and wait at the head (HEAD_POS)."""
        self.player = self.player_factory()
        self.player.start(self.video)
        self.player.pause()
        self.sdur = self.player.duration()
        self.wait(0.3)
        self.player.seek(0.0)                      # paused: waits at HEAD_POS
        self.wait(0.3)
        self.prepared = True
        self.state = "ready"
        log.info("ready at the head (paused at %s) for the conductor's start", self.player.position())

    def set_mode(self):
        """same: loop by itself; short: hold at the end, Play from the head with the conductor;
        long: seek to the head while playing, timed to pass 0 with the conductor."""
        md, p = self.mdur(), self.player
        seam_c = self.view.seam()
        if self.sdur is None or md is None:
            self.mode = "same"
        elif abs(self.sdur - md) <= SAME_LENGTH * md and abs(p.SEAM - seam_c) < SEAM_MATCH:
            self.mode = "same"
        elif self.sdur - p.END_GUARD + HOLD_MARGIN <= md + seam_c - to_zero(p):
            self.mode = "short"                  # our pause comes before the Play for the conductor's seam
        else:
            self.mode = "long"
        log.info("own duration %s s (%s, seam %.3f), conductor %s s (seam %.3f) -> mode %s",
                 self.sdur, p.KIND, p.SEAM, md, seam_c, self.mode)

    def start_with_conductor(self, zero_at=None):
        """We wait paused at the head. zero_at: when the conductor passes 0 (from its "starting"
        packets); None if they were lost and the conductor's first "playing" packet came instead.
        Play so as to pass 0 together with the conductor, or join if that is too late."""
        self.prepared = False
        self.set_mode()
        p = self.player
        z = to_zero(p)
        if zero_at is not None:
            late = _mono() - (zero_at - z)
            mpos = None if late > START_LATE else zero_at
        else:
            mpos = self.view.estimate(_mono())
            late = None if mpos is None else mpos + z
            if late is not None and late <= START_LATE:
                zero_at = _mono() - mpos
        if mpos is None or late > START_LATE:   # conductor already moving (we were late): join instead
            log.info("too late for the common start (%s s): join instead",
                     "?" if late is None else "%.3f" % late)
            p.play()
            self.wait(0.05)
            self.join()
            return
        left = zero_at - z - _mono()
        if left > 0.03:
            self.wait(left - 0.03)                     # (polls the network / USB: not precise)
        self.sleep(max(0.0, zero_at - z - _mono()))   # the last moment: a plain sleep
        p.play()
        t_play = _mono()
        self.wait(0.05)
        p.set_rate(1.001)
        self.prev_pos = None
        self.quiet(_mono(), 0.5)
        self.state = "playing"
        self.has_played = True
        log.info("started with the conductor (Play %.3f s before 0; %+.3f s against the plan)",
                 z, t_play - (zero_at - z))

    def start_player(self):
        """The conductor is already playing: start and join."""
        self.player = self.player_factory()
        self.player.start(self.video)
        self.sdur = self.player.duration()
        self.prepared = False
        log.info("ensemble player started (conductor already playing)")
        self.set_mode()
        self.prev_pos = None
        self.join()

    # ---- one control step (every STEP s) -------------------------------------
    def step(self):
        p = self.player
        if not p.is_running():
            raise PlayerExited(p.proc.returncode)
        spos, t = p.position_at()
        self.view.poll()
        mpos = self.view.estimate(t)
        if spos is None or mpos is None:
            self.sleep(STEP)
            return
        md = self.mdur()

        # the ensemble's own --loop seam ('same' mode) resets the rate inside omxplayer
        if self.prev_pos is not None and spos < self.prev_pos - 1.0:
            log.info("ensemble wrapped (%.3f -> %.3f)", self.prev_pos, spos)
            p.note_wrap()
            self.quiet(t)
            if self.mode != "same":                 # should not happen (we pause before the end)
                self.prev_pos = None
                self.hold_and_arm(already_at_head=True)
                return
        self.prev_pos = spos
        if t - self.view.loop_changed_at < SEAM_QUIET:
            self.quiet_until = max(self.quiet_until, self.view.loop_changed_at + SEAM_QUIET)

        # different lengths: hold at the end, start again from the head with the conductor
        raw = spos + getattr(p, "DISPLAY_LAG", 0.0)            # the player's own position (where it loops)
        if self.mode == "short" and raw >= self.sdur - p.END_GUARD - 2 * STEP:
            # time the pause exactly (the control loop alone would stop up to STEP early)
            left = (self.sdur - p.END_GUARD - raw) / (p.rate_k / 1000.0) - (_mono() - t)
            if left > 0:
                self.sleep(left)
            self.hold_and_arm()
            return
        if self.mode == "long" and md and mpos >= md - 0.6 and spos >= md - 1.5:
            self.head_jump_with_conductor()
            return

        err = self.ahead(spos, mpos)
        self.state = "playing"
        quiet = t < self.quiet_until
        if p.rate_k == 1000 and spos >= 0.05:
            p.set_rate(0.999 if err > 0 else 1.001)          # never stay at 1.0 (after start / seam);
                                                             # wait until the clock runs again after a seam
        if abs(err) > JOIN_THRESHOLD and not quiet:
            log.info("error %+.3f s beyond %.1f s: join", err, JOIN_THRESHOLD)
            self.join()
            return
        if not quiet:
            self.errs.append(err)
        if t - self.last_control >= CONTROL_PERIOD and len(self.errs) >= 5:
            self.last_control = t
            e = sorted(self.errs)[len(self.errs) // 2]       # median of the last second
            self.errs = []
            p.set_rate(self.rate_for(e))
        self.record(t, spos, mpos, err)
        self.sleep(STEP)

    def quiet(self, t, seconds=SEAM_QUIET):
        self.quiet_until = max(self.quiet_until, t + seconds)
        self.errs = []

    @staticmethod
    def rate_for(e):
        """Rate for error e (ensemble - conductor, s); positive e (ensemble ahead) -> slower.
        The player quantizes to 0.001, never 1.000, limited to +-0.5 %."""
        if abs(e) <= DEADBAND:
            return 0.999 if e > 0 else 1.001
        return 1.0 - e / CORR_TIME

    # ---- jumps ---------------------------------------------------------------
    def join(self):
        """Seek ahead of the conductor, pause on the landing, Play when the conductor gets there."""
        self.joins += 1
        self.state = "joining"
        p = self.player
        md = self.mdur()
        for lead in (JOIN_LEAD, JOIN_LEAD + 1.0, JOIN_LEAD + 2.0):
            mpos = self.view.estimate(_mono())
            if mpos is None:
                return
            target = mpos + lead
            if self.mode == "same" and md and target >= md - 0.5:
                target = max(0.5, target - md)                  # land in the next loop
            if self.mode in ("short", "long"):
                end = self.sdur if self.mode == "short" else md
                if target >= end - 0.5:
                    log.info("join: conductor at %.2f s is too close to the end; waiting for the head", mpos)
                    self.hold_and_arm()
                    return
            p.seek(target)
            self.wait(SEEK_SETTLE)
            p.pause()
            self.wait(0.1)
            landed = p.position()
            mpos = self.view.estimate(_mono())
            if landed is None or mpos is None:
                p.play()
                continue
            ahead = self.ahead(landed, mpos)
            log.info("join #%d: target %.3f, landed %.3f, conductor %.3f -> ensemble %.3f s ahead",
                     self.joins, target, landed, mpos, ahead)
            self.record(_mono(), landed, mpos, ahead, force=True)
            if ahead > 0.1:
                self.resume_at(landed)
                return
            p.play()                                            # landed behind: try further ahead
        log.warning("join failed three times; will try again")
        self.quiet(_mono(), 0.5)

    def resume_at(self, paused_pos):
        """Paused at paused_pos: Play when the conductor estimate reaches it."""
        p = self.player
        deadline = _mono() + 8.0
        while _mono() < deadline:
            self.view.poll()
            self.usb_check()
            self.precheck()
            now = _mono()
            if not self.view.alive(now):
                break
            mpos = self.view.estimate(now)
            if mpos is not None:
                ahead = self.ahead(paused_pos, mpos)
                if ahead <= p.PLAY_LATENCY + display_lag(p):     # mpv: the screen is DISPLAY_LAG behind
                    break                                         # (Pi5 joined 51-53 ms late without it)
                if ahead > 0.2:
                    self.sleep(min(0.1, ahead - 0.15))
                    continue
            self.sleep(0.002)
        p.play()
        self.wait(0.05)
        p.set_rate(1.001)                    # leave 1.0 at once; the controller takes over
        self.prev_pos = None
        self.quiet(_mono(), 0.5)
        self.state = "playing"
        self.has_played = True
        log.info("resumed at %.3f s", paused_pos)

    def head_jump_with_conductor(self):
        """Ensemble video longer than the conductor's: shortly before the conductor wraps, seek to the
        head while playing, timed so that we pass 0 together with the conductor (the rest of our
        video is cut). Seek while playing passes 0 HEAD_SEEK_DELAY after the call; the conductor
        passes 0 `seam` after its end."""
        p = self.player
        md = self.mdur()
        loop0 = self.view.loop
        fire_at = md + self.view.seam() - p.HEAD_SEEK_DELAY - display_lag(p)   # conductor position at which to seek(0)
        self.state = "head_jump"
        ref = None
        while True:
            self.view.poll()
            self.usb_check()
            now = _mono()
            if not self.view.alive(now):
                return
            mpos = self.view.estimate(now)
            ref, m_old = self._seam_ref(ref, now, mpos, loop0, md)
            if m_old is not None:                             # timed from the old loop (see REF_BEFORE_END)
                if m_old >= fire_at:
                    mpos = m_old
                    break
                self.sleep(min(0.02, max(0.001, fire_at - m_old - 0.01)))
                continue
            if self.view.loop != loop0:
                # the conductor already wrapped; its position may still be below 0 (omxplayer: -0.12)
                if mpos is None:
                    self.sleep(0.002)
                    continue
                if mpos >= -p.HEAD_SEEK_DELAY:
                    if mpos > 0.05:
                        log.info("head jump late: conductor already at %.3f", mpos)
                    break
                self.sleep(0.002)
                continue
            if mpos is not None and mpos >= fire_at:
                break
            if mpos is not None and fire_at - mpos > 0.02:
                self.sleep(min(0.02, fire_at - mpos - 0.01))
            else:
                self.sleep(0.001)
        p.seek(0.0)
        log.info("head jump (playing) at conductor %s, aiming to pass 0 with the conductor",
                 "%.3f" % mpos if mpos is not None else "?")
        self.prev_pos = None
        self.quiet(_mono())
        self.state = "playing"

    def _seam_ref(self, ref, now, mpos, loop0, md):
        """The conductor position in loop0's terms, extrapolated from its last estimate taken clear
        of the end (ConductorView.ref), or None. (ref is unused; kept for the callers' loop.)"""
        r = self.view.ref
        if r is None or r[2] != loop0 or not md or r[1] < md - 5.0:   # only near the end (fresh enough)
            return ref, None
        return ref, r[1] + (now - r[0])

    def hold_and_arm(self, already_at_head=False):
        """Pause (the last frame stays, no sound), seek to the head shortly before the conductor
        wraps, then Play from the head together with the conductor."""
        p = self.player
        md = self.mdur()
        p.pause()
        self.state = "hold"
        log.info("hold at %.3f s (mode %s)", p.position() or -1, self.mode)
        loop0 = self.view.loop
        armed = False
        preseeked = False
        ref = None
        while True:
            self.view.poll()
            self.usb_check()
            now = _mono()
            if not self.view.alive(now):
                return
            mpos = self.view.estimate(now)
            ref, m_old = self._seam_ref(ref, now, mpos, loop0, md)
            conductor_wrapped = self.view.loop != loop0
            late_arm = getattr(p, "ARM_AT_PLAY", False) and not already_at_head
            if late_arm and self.view.seam() >= SEAM_VARIES and md:
                # the conductor's seam (omxplayer) varies by +-0.1 s or more: keep the last frame until
                # the conductor really moves in its new loop, then seek to where it will be and play
                if conductor_wrapped:
                    v = self.view.moving_estimate(now, JOIN_AFTER)
                    if v is not None:
                        # paused seek ahead of the conductor, let it settle, then Play exactly like at the
                        # start (seek + play at once landed 0.1-0.6 s late on a Pi5, 2026-12-03)
                        target = v + JOIN_AHEAD
                        p.seek(target)
                        settled = _mono() + JOIN_SETTLE
                        play_at = target - (p.PLAY_LATENCY + display_lag(p)) + JOIN_PLAY_LATE
                        while True:
                            self.view.poll()
                            t = _mono()
                            c = self.view.moving_estimate(t, JOIN_AFTER)
                            if c is None:
                                c = self.view.estimate(t)
                            if t >= settled and (c is None or c >= play_at):
                                break
                            if t - now > 1.0:
                                break
                            self.sleep(0.002)
                        p.play()
                        log.info("joined the conductor's new loop at %.3f (conductor %.3f at the seek, %s at Play,"
                                 " plan %.3f)", target, v, "%.3f" % c if c is not None else "?", play_at)
                        mpos = c if c is not None else v
                        self.wait(0.05)
                        self.prev_pos = None
                        self.quiet(_mono(), 0.5)
                        self.state = "playing"
                        return
                if m_old is not None and m_old > md + 2.0:     # no wrap seen: fall back to the head
                    late_arm = False
                else:
                    if now - self.last_csv >= 1.0:
                        self.record(now, p.position(), mpos)
                    self.sleep(0.003)
                    continue
            if not armed and (already_at_head or conductor_wrapped or
                              (mpos is not None and md and mpos >= md - ARM_BEFORE_WRAP)):
                if not late_arm:
                    p.seek(0.0)                                 # paused: waits at HEAD_POS
                armed = True
                self.state = "armed"
                log.info("armed at the head (conductor %s)", "%.3f" % mpos if mpos is not None else "?")
            # Paused at the head we pass 0 to_zero() after Play; the conductor passes 0 `seam` after its end.
            # After its wrap the conductor's position may still be below 0 (omxplayer jumps to -0.12).
            # late_arm (mpv): keep the last frame, seek(0) paused HOLD_PRESEEK before Play, then Play exactly
            # like at the start (to_zero). seek(0)+play at once passed 0 -16 ms (1080p) .. +40 ms (4K) after
            # the call (2026-12-05), so the head is reached paused first.
            z = to_zero(p)
            to_go = None                                      # s until the conductor passes 0
            if m_old is not None:                             # timed from the old loop (see REF_BEFORE_END)
                to_go = md + self.view.seam() - m_old
            elif mpos is not None and conductor_wrapped:
                to_go = -mpos
            elif mpos is not None and md:
                to_go = md + self.view.seam() - mpos
            if armed and late_arm and not preseeked and to_go is not None and to_go <= z + HOLD_PRESEEK:
                p.seek(0.0)                                   # paused: frame 0 shows from now on
                preseeked = True
            if armed and to_go is not None and to_go <= z:
                mpos = -to_go
                break
            if now - self.last_csv >= 1.0:
                self.record(now, p.position(), mpos)
            self.sleep(0.002 if armed and to_go is not None and to_go < 0.3 else 0.01)
        if late_arm and not preseeked:
            p.seek(0.0)
        p.play()
        self.wait(0.05)
        p.set_rate(1.001)
        self.prev_pos = None
        self.quiet(_mono(), 0.5)
        self.state = "playing"
        log.info("resumed from the head (conductor %s)", "%.3f" % mpos)
