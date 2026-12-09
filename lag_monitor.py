#!/usr/bin/env python3
"""Lag Monitor - watches this Linux desktop and explains why it is lagging.

What it watches
  * /var/log/Xorg.0.log    monitors being re-detected over and over (hotplug storms)
  * journalctl -k          USB devices dropping off, GPU (Xid) errors, out-of-memory kills,
                           disk errors, hung tasks, PCIe errors
  * /proc/pressure/*       how long programs wait for CPU, memory and disk (PSI)
  * /proc/meminfo, vmstat  RAM left, swap use and swap traffic
  * /proc/<pid>/*          which apps use the CPU, RAM and disk
  * hwmon, nvidia-smi      CPU/GPU temperature, GPU load, VRAM and throttling
  * two watchdogs          system stalls (a thread that should wake every 20 ms) and
                           screen stalls (a round-trip to the X server every 0.5 s)

Every freeze gets a "likely cause" taken from what happened around it.

Usage
  lag_monitor.py               open the window
  lag_monitor.py --report      print a report in the terminal (no window)
"""

from __future__ import annotations

import argparse
import atexit
import bisect
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

try:
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("PangoCairo", "1.0")
    from gi.repository import Gdk, Gio, GLib, Gtk, Pango, PangoCairo
except (ImportError, ValueError):
    Gtk = None

APP_NAME = "Lag Monitor"
APP_ID = "io.github.brunobrasolin.LagMonitor"
CHART_SECONDS = 180
FREEZE_MIN = 0.25  # seconds; a stall this long is felt as a hitch
ISSUE_GRACE = 15  # seconds a problem stays listed after it stops
NOTIFY_EVERY = 600  # seconds between two notifications for the same problem
XORG_LOG = Path("/var/log/Xorg.0.log")
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "lag-monitor"
LOG_PATH = STATE_DIR / "events.log"

# (warn, bad) thresholds. Higher is worse, except ram_free.
T = {
    "cpu_wait": (15.0, 40.0),  # % of time some program waited for a CPU core (10 s average)
    "mem_wait": (3.0, 10.0),  # % of time some program waited for memory
    "io_full": (5.0, 15.0),  # % of time every busy program waited for the disk
    "swap_in": (5.0, 20.0),  # MB/s read back from swap on disk
    "swap_used": (75.0, 90.0),  # % of swap in use
    "ram_free": (15.0, 8.0),  # % of RAM still available
    "cpu_temp": (80.0, 90.0),  # °C
    "gpu_temp": (80.0, 86.0),  # °C
    "vram": (92.0, 98.0),  # % of video memory in use
    "hotplug": (8, 20),  # re-detections of one monitor per minute
    "usb_drop": (2, 3),  # disconnects of one USB port in 10 minutes
    "freeze": (FREEZE_MIN, 1.0),  # seconds
}

LEVEL_RANK = {"ok": 0, "info": 1, "warn": 2, "bad": 3}
GLYPH = {"ok": "✔", "info": "ℹ", "warn": "⚠", "bad": "✖"}
STATUS_COLOR = {"ok": "#0aac23", "info": "#338ced", "warn": "#f0a000", "bad": "#dc3c3d"}
KIND_LABEL = {
    "screen": "Monitor",
    "usb": "USB",
    "gpu": "GPU",
    "memory": "Memory",
    "disk": "Disk",
    "kernel": "Kernel",
    "thermal": "Heat",
    "audio": "Audio",
    "freeze": "Freeze",
    "problem": "Problem",
    "app": "Lag Monitor",
}
PAGE = os.sysconf("SC_PAGE_SIZE")
CLK_TCK = os.sysconf("SC_CLK_TCK")
MB = 1024 * 1024
GB = 1024**3


# ----------------------------------------------------------------------------- helpers


def read_text(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return None


def fmt_clock(ts):
    d = datetime.fromtimestamp(ts)
    return d.strftime("%H:%M:%S") if d.date() == datetime.now().date() else d.strftime("%d/%m %H:%M:%S")


def fmt_duration(seconds):
    s = int(seconds)
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min {s % 60:02d} s"
    return f"{s // 3600} h {s % 3600 // 60:02d} min"


def fmt_bytes(n):
    return f"{n / GB:.1f} GB" if n >= GB else f"{n / MB:.0f} MB"


def level_for(value, warn, bad):
    if value is None:
        return "ok"
    return "bad" if value >= bad else "warn" if value >= warn else "ok"


def worst(*levels):
    return max(levels, key=LEVEL_RANK.__getitem__, default="ok")


def short_monitor_name(name):
    """'LG Electronics LG FHD' -> 'LG FHD'."""
    words = name.split()
    if len(words) > 2 and words[0] in words[1:]:
        return " ".join(words[words.index(words[0], 1) :])
    return name


def avg(samples, key):
    vals = [s[key] for s in samples if s.get(key) is not None]
    return sum(vals) / len(vals) if vals else None


def peak(samples, key):
    vals = [s[key] for s in samples if s.get(key) is not None]
    return max(vals) if vals else None


def fmt_top(items, unit):
    if unit == "cpu":
        parts = [f"{n} {v:.0f}%" for n, v in items if v >= 1]
    elif unit == "ram":
        parts = [f"{n} {fmt_bytes(v)}" for n, v in items if v >= 50 * MB]
    else:
        parts = [f"{n} {v / MB:.1f} MB/s" for n, v in items if v >= 0.1 * MB]
    return ", ".join(parts[:4]) or "nothing notable"


_children = []


def _die_with_parent():
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except Exception:
        pass


def spawn(cmd):
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        errors="replace",
        bufsize=1,
        preexec_fn=_die_with_parent,
    )
    _children.append(proc)
    return proc


@atexit.register
def _kill_children():
    for proc in _children:
        if proc.poll() is None:
            proc.terminate()


# ----------------------------------------------------------------------------- data model


@dataclass
class Event:
    ts: float
    kind: str
    level: str
    text: str
    key: str = ""
    backlog: bool = False
    count: int = 1
    last_ts: float = 0.0

    def __post_init__(self):
        self.last_ts = self.last_ts or self.ts

    def label(self):
        if self.count > 1:
            return f"{self.text}  (×{self.count}, until {fmt_clock(self.last_ts)})"
        return self.text


@dataclass
class Issue:
    id: str
    level: str
    title: str  # stable wording, used in the history ("Started: ...")
    summary: str  # one line with the numbers
    detail: str  # what it means and what to do


_log_lock = threading.Lock()


def write_log(ev):
    line = f"{datetime.fromtimestamp(ev.ts):%Y-%m-%d %H:%M:%S}\t{ev.level.upper()}\t{ev.kind}\t{ev.text}\n"
    with _log_lock:
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            if LOG_PATH.exists() and LOG_PATH.stat().st_size > 5 * MB:
                LOG_PATH.replace(LOG_PATH.with_name("events.log.1"))
            with LOG_PATH.open("a") as f:
                f.write(line)
        except OSError:
            pass


class Store:
    """Everything the watchers collect. All access goes through `lock`."""

    def __init__(self, hours, log_to_file):
        self.lock = threading.RLock()
        self.started = time.time()
        self.hours = hours
        self.since = self.started - hours * 3600
        self.log_to_file = log_to_file
        self.events = []
        self.version = 0
        self.samples = deque(maxlen=900)
        self.hotplugs = defaultdict(deque)  # Xorg output -> timestamps
        self.monitor_names = {}
        self.usb_events = deque()  # (ts, port, type, text)
        self.usb_names = {}
        self.kernel_errors = deque()  # (ts, kind, level, text)
        self.freezes = deque()  # (ts, kind, seconds, cause)
        self.pending_freezes = []  # (kind, ts, seconds) waiting to be explained
        self.lag = {"system": 0.0, "screen": None}  # None = not measured
        self.gpu = {}
        self.top = {"cpu": [], "ram": [], "io": []}
        self.self_cpu = 0.0
        self.active = {}  # issue id -> {"issue", "since", "seen", "peak"}
        self.notified = {}
        self.notify = False
        self.sources = {}

    def add_event(self, ev, merge=0.0):
        with self.lock:
            if merge and ev.key:
                for old in reversed(self.events[-100:]):
                    if old.key == ev.key and -1 <= ev.ts - old.last_ts <= merge:
                        old.count += 1
                        old.last_ts = max(old.last_ts, ev.ts)
                        old.level = worst(old.level, ev.level)
                        self.version += 1
                        return old
            bisect.insort(self.events, ev, key=lambda e: e.ts)
            if len(self.events) > 5000:
                del self.events[:1000]
            self.version += 1
        if self.log_to_file and not ev.backlog:
            write_log(ev)
        return ev

    def report_lag(self, kind, seconds):
        with self.lock:
            self.lag[kind] = max(self.lag[kind] or 0.0, seconds)
            if seconds >= FREEZE_MIN:
                self.pending_freezes.append((kind, time.time(), seconds))

    def prune(self):
        cutoff = time.time() - self.hours * 3600
        with self.lock:
            for dq in self.hotplugs.values():
                while dq and dq[0] < cutoff:
                    dq.popleft()
            for dq in (self.usb_events, self.kernel_errors, self.freezes):
                while dq and dq[0][0] < cutoff:
                    dq.popleft()
            while self.events and self.events[0].last_ts < cutoff:
                self.events.pop(0)
                self.version += 1


def load_saved_history(store):
    """Freezes and problems from earlier runs (hardware events come back from the logs)."""
    for line in (read_text(LOG_PATH) or "").splitlines():
        parts = line.split("\t", 3)
        if len(parts) != 4 or parts[2] not in ("freeze", "problem"):
            continue
        try:
            ts = datetime.strptime(parts[0], "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            continue
        level = parts[1].lower() if parts[1].lower() in LEVEL_RANK else "info"
        if store.since <= ts < store.started:
            store.add_event(Event(ts, parts[2], level, parts[3], backlog=True))


# ----------------------------------------------------------------------------- Xorg log

XORG_LINE = re.compile(
    r"^\[\s*(?P<t>\d+\.\d+)\]\s+\(--\)\s+\S+:\s+(?:(?P<name>[^:]+?)\s+\()?"
    r"(?P<out>[A-Za-z]+-\d+)\)?:\s+(?P<state>connected|disconnected)\s*$"
)


class XorgWatcher(threading.Thread):
    """Each time Xorg re-detects a monitor it logs '<monitor> (DFP-n): connected'.

    A few of those after unlocking the screen are normal; dozens per minute is a hotplug
    storm, and every one of them stalls the X server while it re-probes all displays.
    """

    def __init__(self, store):
        super().__init__(daemon=True, name="xorg")
        self.store = store
        self.state = {}
        self.storms = {}  # output -> [event, start, peak per minute]

    def track_storm(self, out, label, ts, per_minute, first, backlog):
        """One history line per storm, updated while it lasts (works for old log lines too)."""
        s = self.store
        storm = self.storms.get(out)
        if storm and ts - storm[0].last_ts <= 120:
            ev = storm[0]
            storm[2] = max(storm[2], per_minute)
            with s.lock:
                ev.last_ts = ts
                ev.level = level_for(storm[2], *T["hotplug"])
                ev.text = (f"Hotplug storm: {label} ({out}) re-detected up to {storm[2]}× per minute, "
                           f"{fmt_clock(storm[1])}–{fmt_clock(ts)}")
                s.version += 1
        elif per_minute >= T["hotplug"][0]:
            ev = Event(ts, "screen", level_for(per_minute, *T["hotplug"]),
                       f"Hotplug storm: {label} ({out}) re-detected {per_minute}× within a minute", f"storm:{out}", backlog)
            self.storms[out] = [s.add_event(ev), first, per_minute]

    def run(self):
        s = self.store
        f = inode = None
        buf = b""
        while True:
            try:
                st = XORG_LOG.stat()
                if f is None or st.st_ino != inode or st.st_size < f.tell():
                    if f:
                        f.close()
                    f = XORG_LOG.open("rb")
                    inode, buf = st.st_ino, b""
                chunk = f.read()
            except OSError as e:
                s.sources["Xorg log"] = f"unreadable ({e.strerror}); monitor re-detections not watched"
                time.sleep(10)
                continue
            s.sources["Xorg log"] = "ok"
            if chunk:
                offset = time.time() - time.monotonic()  # Xorg stamps lines with the monotonic clock
                lines = (buf + chunk).split(b"\n")
                buf = lines.pop()
                for line in lines:
                    self.handle(line.decode("utf-8", "replace"), offset)
            time.sleep(0.5)

    def handle(self, line, offset):
        m = XORG_LINE.match(line)
        if not m:
            return
        s = self.store
        ts = offset + float(m["t"])
        out, state, name = m["out"], m["state"], m["name"]
        prev = self.state.get(out)
        self.state[out] = state
        if name:
            s.monitor_names[out] = short_monitor_name(name.strip())
        if ts < s.since:
            return
        backlog = ts < s.started
        label = s.monitor_names.get(out, out)
        if state == "connected" and name:
            with s.lock:
                s.hotplugs[out].append(ts)
                window = [t for t in s.hotplugs[out] if ts - 60 < t <= ts]
            self.track_storm(out, label, ts, len(window), window[0], backlog)
            if prev == "disconnected":
                s.add_event(Event(ts, "screen", "warn", f"{label} ({out}) came back", f"back:{out}", backlog), merge=30)
            else:
                s.add_event(
                    Event(ts, "screen", "info", f"{label} ({out}) re-detected by Xorg", f"probe:{out}", backlog), merge=5
                )
        elif state == "disconnected" and prev == "connected" and out in s.monitor_names:
            s.add_event(Event(ts, "screen", "warn", f"{label} ({out}) disconnected", f"gone:{out}", backlog), merge=30)


# ----------------------------------------------------------------------------- kernel log

RE_JOURNAL = re.compile(r"^(\d+\.\d+)\s+\S+\s+kernel:\s?(.*)$")
RE_USB_PRODUCT = re.compile(r"^usb (\d+-[\d.]+): Product: (.+)$")
RE_USB_DISC = re.compile(r"^usb (\d+-[\d.]+): USB disconnect")
RE_USB_NEW = re.compile(r"^usb (\d+-[\d.]+): new \S+ USB device number")
RE_USB_RESET = re.compile(r"^usb (\d+-[\d.]+): reset \S+ USB device number")
RE_USB_DEVERR = re.compile(
    r"^usb (\d+-[\d.]+): (.*(?:error -\d+|Cannot enable|device descriptor read|unable to enumerate"
    r"|not accepting address|can't set config|can't read configurations|unable to read config).*)$"
)
RE_USB_PORTERR = re.compile(
    r"^usb usb(\d+)-port([\d.]+): (.*(?:Cannot enable|over-current|disabled by hub|connect-debounce failed"
    r"|unable to enumerate).*)$"
)
RE_UVC_ERR = re.compile(r"^uvcvideo (\d+-[\d.]+)(?::\S+)?: (.*(?:Failed|error|-71|-110|timeout).*)$", re.I)
RE_XHCI = re.compile(r"^xhci_hcd (\S+): (.*(?:HC died|not responding|Abort failed|Host halt|Host System Error).*)$", re.I)
RE_XID = re.compile(r"NVRM: Xid \([^)]*\): (\d+)")
RE_GPU_GONE = re.compile(r"fallen off the bus|RmInitAdapter failed")
RE_OOM = re.compile(r"Out of memory: Killed process (\d+) \(([^)]+)\)")
RE_HUNG = re.compile(r"INFO: task (.+?):(\d+) blocked for more than (\d+) seconds")
RE_DISK = re.compile(
    r"I/O error|critical medium error|nvme\S*: .*(?:timeout|resetting|I/O \d+ QID)"
    r"|ata\d+(?:\.\d+)?: (?:failed command|exception Emask|hard resetting link)"
)
RE_DISK_IGNORE = re.compile(r"dev (?:loop|sr|fd)\d")
RE_MCE = re.compile(r"mce: \[Hardware Error\]")
RE_AER = re.compile(r"AER: (?:Multiple )?(Corrected|Uncorrected|Uncorrectable)", re.I)
RE_THERMAL = re.compile(r"temperature above threshold|cpu clock throttled", re.I)
RE_SPLITLOCK = re.compile(r"split lock detection: #AC: (.+?)\[\d+\] took a split_lock trap")
RE_DRM = re.compile(r"\[drm\].*?(flip_done timed out|link training failed|commit wait timed out)", re.I)
RE_HDA = re.compile(r"snd_hda_intel \S+: (azx_get_response timeout|spurious response)")

XID_HINT = {
    "13": "graphics engine exception (usually a game bug or an unstable GPU overclock)",
    "31": "GPU memory page fault (usually a game/app bug)",
    "43": "GPU stopped work for an app (the app usually crashed)",
    "45": "GPU work of a closed or killed app was cleaned up",
    "48": "double-bit ECC error (failing video memory)",
    "61": "internal GPU micro-controller error",
    "62": "internal GPU micro-controller halt",
    "63": "video memory page retirement",
    "64": "video memory page retirement failed",
    "79": "GPU fell off the bus (power, riser or PCIe slot problem)",
    "109": "context switch timeout",
    "119": "GSP firmware timeout",
    "120": "GSP firmware error",
}
XID_APP_LEVEL = {"13", "31", "43", "45"}


def usb_label(store, port):
    name = store.usb_names.get(port)
    return f"{name} (port {port})" if name else f"USB device on port {port}"


def prefill_usb_names(store):
    for d in Path("/sys/bus/usb/devices").glob("*"):
        if ":" in d.name or d.name.startswith("usb"):
            continue
        product = read_text(d / "product")
        if product:
            store.usb_names[d.name] = product.strip()


class KernelWatcher(threading.Thread):
    def __init__(self, store):
        super().__init__(daemon=True, name="kernel")
        self.store = store
        self.last_connect = {}
        self.last_ts = 0.0

    def run(self):
        s = self.store
        if not shutil.which("journalctl"):
            s.sources["Kernel log"] = "journalctl not found; USB/GPU/kernel errors not watched"
            return
        while True:
            proc = spawn(["journalctl", "-k", "-b", "-f", "-q", "--no-pager", "-o", "short-unix"])
            got = False
            for line in proc.stdout:
                m = RE_JOURNAL.match(line.rstrip("\n"))
                if not m:
                    continue
                if not got:
                    s.sources["Kernel log"] = "ok"
                    got = True
                ts = float(m[1])
                if ts <= self.last_ts:
                    continue  # already seen before a restart
                self.last_ts = ts
                try:
                    self.handle(ts, m[2])
                except Exception:
                    traceback.print_exc()
            proc.wait()
            if not got:
                s.sources["Kernel log"] = "not readable: add your user to the 'adm' or 'systemd-journal' group"
                return
            time.sleep(5)

    def handle(self, ts, msg):
        s = self.store
        m = RE_USB_PRODUCT.match(msg)
        if m:
            port, name = m[1], m[2].strip()
            s.usb_names[port] = name
            ev = self.last_connect.get(port)
            if ev and ev.count == 1 and 0 <= ts - ev.ts < 5:
                ev.text = f"{name} connected on port {port}"
                with s.lock:
                    s.version += 1
            return
        if ts < s.since:
            return
        backlog = ts < s.started

        def usb(port, kind, level, text, merge):
            with s.lock:
                s.usb_events.append((ts, port, kind, text))
            return s.add_event(Event(ts, "usb", level, text, f"usb:{kind}:{port}", backlog), merge=merge)

        def kerr(kind, level, text, key, merge=30):
            with s.lock:
                s.kernel_errors.append((ts, kind, level, text))
            s.add_event(Event(ts, kind, level, text, key, backlog), merge=merge)

        if m := RE_USB_DISC.match(msg):
            usb(m[1], "disconnect", "warn", f"{usb_label(s, m[1])} disconnected", 10)
        elif m := RE_USB_NEW.match(msg):
            self.last_connect[m[1]] = usb(m[1], "connect", "info", f"USB device connected on port {m[1]}", 10)
        elif m := RE_USB_RESET.match(msg):
            usb(m[1], "reset", "info", f"{usb_label(s, m[1])} was reset", 10)
        elif m := RE_USB_DEVERR.match(msg):
            usb(m[1], "error", "bad", f"USB error on {usb_label(s, m[1])}: {m[2][:120]}", 20)
        elif m := RE_USB_PORTERR.match(msg):
            port = f"{m[1]}-{m[2]}"
            usb(port, "error", "bad", f"USB error on {usb_label(s, port)}: {m[3][:120]}", 20)
        elif m := RE_UVC_ERR.match(msg):
            usb(m[1], "error", "bad", f"Webcam error on {usb_label(s, m[1])}: {m[2][:120]}", 20)
        elif m := RE_XHCI.match(msg):
            usb(m[1], "error", "bad", f"USB controller {m[1]}: {m[2][:120]}", 20)
        elif m := RE_XID.search(msg):
            code = m[1]
            app = re.search(r"name=([^,]+)", msg)
            text = f"NVIDIA Xid {code}: {XID_HINT.get(code, 'GPU driver error')}"
            if app:
                text += f" (app: {app[1]})"
            kerr("gpu", "warn" if code in XID_APP_LEVEL else "bad", text, f"xid:{code}")
        elif RE_GPU_GONE.search(msg):
            kerr("gpu", "bad", "GPU fell off the PCIe bus (power, riser or slot problem)", "gpu-gone")
        elif m := RE_OOM.search(msg):
            kerr("memory", "bad", f"Out of memory: the kernel killed {m[2]} (pid {m[1]})", f"oom:{m[2]}", 60)
        elif m := RE_HUNG.search(msg):
            kerr("kernel", "bad", f"{m[1]} was stuck for more than {m[3]} s (hung task)", f"hung:{m[1]}", 120)
        elif RE_DISK.search(msg) and not RE_DISK_IGNORE.search(msg):
            kerr("disk", "bad", f"Disk error: {msg[:140]}", "disk")
        elif RE_MCE.search(msg):
            kerr("kernel", "bad", "The CPU reported a hardware error (MCE)", "mce", 60)
        elif m := RE_AER.search(msg):
            level = "warn" if m[1].lower() == "corrected" else "bad"
            kerr("kernel", level, f"PCIe bus error: {msg[:120]}", f"aer:{m[1].lower()}")
        elif RE_THERMAL.search(msg):
            kerr("thermal", "warn", f"Thermal throttling: {msg[:120]}", "thermal")
        elif m := RE_SPLITLOCK.search(msg):
            kerr(
                "kernel",
                "warn",
                f"{m[1]} hit split-lock throttling: the kernel slows it down on purpose, games stutter "
                "(fix: sudo sysctl kernel.split_lock_mitigate=0)",
                f"splitlock:{m[1]}",
                300,
            )
        elif m := RE_DRM.search(msg):
            kerr("screen", "warn", f"Display driver: {m[1]}", f"drm:{m[1]}")
        elif m := RE_HDA.search(msg):
            kerr("audio", "warn", f"Audio controller: {m[1]}", "hda")


# ----------------------------------------------------------------------------- GPU

GPU_FIELDS = [
    "temperature.gpu",
    "utilization.gpu",
    "memory.used",
    "memory.total",
    "power.draw",
    "{r}.hw_slowdown",
    "{r}.hw_thermal_slowdown",
    "{r}.sw_thermal_slowdown",
    "{r}.hw_power_brake_slowdown",
]
GPU_KEYS = ["temp", "util", "mem_used", "mem_total", "power", "hw_slowdown", "hw_thermal", "sw_thermal", "power_brake"]


class NvidiaWatcher(threading.Thread):
    def __init__(self, store):
        super().__init__(daemon=True, name="gpu")
        self.store = store

    def run(self):
        s = self.store
        if not shutil.which("nvidia-smi"):
            s.sources["GPU"] = "nvidia-smi not found; GPU not watched"
            return
        reason_names = ["clocks_event_reasons", "clocks_throttle_reasons"]  # new and old drivers
        while True:
            got = False
            for reasons in reason_names:
                fields = ",".join(f.format(r=reasons) for f in GPU_FIELDS)
                proc = spawn(["nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader,nounits", "-l", "2"])
                for line in proc.stdout:
                    vals = [v.strip() for v in line.split(",")]
                    if len(vals) != len(GPU_KEYS):
                        continue
                    got = True
                    data = {"ts": time.time()}
                    for key, val in zip(GPU_KEYS, vals):
                        if val in ("Active", "Not Active"):
                            data[key] = val == "Active"
                        else:
                            try:
                                data[key] = float(val)
                            except ValueError:
                                data[key] = None
                    with s.lock:
                        s.gpu = data
                    s.sources["GPU"] = "ok"
                proc.wait()
                if got:
                    reason_names = [reasons]
                    break
            if not got:
                s.sources["GPU"] = "nvidia-smi gave no data; GPU not watched"
                return
            time.sleep(10)  # nvidia-smi died (driver reload?); start it again


# ----------------------------------------------------------------------------- processes

INTERPRETER = re.compile(r"^(python[\d.]*|node|nodejs|bun|deno|java|php[\d.]*|ruby[\d.]*|perl[\d.]*|bash|sh|dash|zsh|dotnet|mono|electron\d*)$")
GENERIC_SCRIPT = {"index", "main", "cli", "app", "run", "bin", "server", "start", "dist", "lib"}


def interpreter_app(pid, base):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            args = [a.decode(errors="replace") for a in f.read().split(b"\0")[1:] if a]
    except OSError:
        return base
    if base == "java":
        joined = " ".join(args).lower()
        for needle, label in (("plexus", "maven"), ("maven", "maven"), ("gradle", "gradle"), ("jetbrains", "jetbrains")):
            if needle in joined:
                return f"java ({label})"
        if "-jar" in args and args.index("-jar") + 1 < len(args):
            return f"java ({Path(args[args.index('-jar') + 1]).stem})"
    it = iter(args)
    for a in it:
        if a == "-m":
            nxt = next(it, None)
            return f"{base} ({nxt})" if nxt else base
        if a in ("-cp", "-classpath", "--class-path", "-r", "--require"):
            next(it, None)
            continue
        if a in ("-c", "-e"):
            return base
        if a.startswith("-"):
            continue
        p = Path(a)
        stem = p.name.rsplit(".", 1)[-1] if base == "java" else p.name.split(".")[0]
        if stem in GENERIC_SCRIPT and p.parent.name:
            stem = p.parent.name
        return f"{base} ({stem})" if stem else base
    return base


class ProcScanner:
    """CPU, RAM and disk use per app (processes grouped by executable name)."""

    def __init__(self):
        self.prev = {}
        self.names = {}
        self.prev_t = None
        self.self_pid = str(os.getpid())

    def app_name(self, pid, start, comm):
        cached = self.names.get(pid)
        if cached and cached[0] == start:
            return cached[1], cached[2]
        own = True
        try:
            base = os.path.basename(os.readlink(f"/proc/{pid}/exe")).replace(" (deleted)", "")
        except OSError:
            base, own = None, False
        if not base or base.startswith("wine"):
            name = comm  # kernel threads, other users' processes, Windows games under Wine/Proton
        elif INTERPRETER.match(base):
            name = interpreter_app(pid, base)
        else:
            name = base
        if name.startswith("kworker"):
            name = "kworker"
        self.names[pid] = (start, name, own)
        return name, own

    def scan(self):
        t = time.monotonic()
        dt = t - self.prev_t if self.prev_t else None
        cpu, ram, io = Counter(), Counter(), Counter()
        cur = {}
        self_cpu = 0.0
        for entry in os.scandir("/proc"):
            pid = entry.name
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/stat", "rb") as f:
                    raw = f.read()
                r = raw.rfind(b")")
                comm = raw[raw.find(b"(") + 1 : r].decode(errors="replace")
                fields = raw[r + 2 :].split()
                ticks = int(fields[11]) + int(fields[12])
                start = int(fields[19])
                rss = int(fields[21]) * PAGE
            except (OSError, IndexError, ValueError):
                continue
            name, own = self.app_name(pid, start, comm)
            iob = None
            if own:
                try:
                    with open(f"/proc/{pid}/io", "rb") as f:
                        vals = dict(line.split(b": ") for line in f.read().splitlines())
                    iob = int(vals[b"read_bytes"]) + int(vals[b"write_bytes"])
                except (OSError, KeyError, ValueError):
                    pass
            cur[pid] = (start, ticks, iob)
            ram[name] += rss
            p = self.prev.get(pid)
            if dt and p and p[0] == start:
                pct = (ticks - p[1]) / CLK_TCK / dt * 100
                cpu[name] += pct
                if pid == self.self_pid:
                    self_cpu = pct
                if iob is not None and p[2] is not None:
                    io[name] += max(0, iob - p[2]) / dt
        self.prev = cur
        self.names = {pid: v for pid, v in self.names.items() if pid in cur}
        self.prev_t = t
        return {"cpu": cpu.most_common(6), "ram": ram.most_common(6), "io": io.most_common(6)}, self_cpu


# ----------------------------------------------------------------------------- sampler


def read_psi():
    out = {}
    for res in ("cpu", "memory", "io"):
        for line in (read_text(f"/proc/pressure/{res}") or "").splitlines():
            parts = line.split()
            if parts:
                out[(res, parts[0])] = int(parts[-1].split("=")[1])
    return out


def read_kv(path, scale=1):
    out = {}
    for line in (read_text(path) or "").splitlines():
        parts = line.replace(":", " ").split()
        if len(parts) >= 2 and parts[1].isdigit():
            out[parts[0]] = int(parts[1]) * scale
    return out


def find_cpu_temp():
    for h in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
        if (read_text(h / "name") or "").strip() not in ("k10temp", "zenpower", "coretemp", "cpu_thermal"):
            continue
        for lbl in sorted(h.glob("temp*_label")):
            if (read_text(lbl) or "").strip() in ("Tctl", "Tdie", "Package id 0"):
                return lbl.with_name(lbl.name.replace("_label", "_input"))
        if (h / "temp1_input").exists():
            return h / "temp1_input"
    return None


class Sampler(threading.Thread):
    def __init__(self, store):
        super().__init__(daemon=True, name="sampler")
        self.store = store
        self.procs = ProcScanner()
        self.procs.scan()  # prime it, so the first real scan already has per-app CPU numbers
        self.temp_path = find_cpu_temp()
        self.drm = {}
        self.prev = None
        self.n = 0

    def run(self):
        next_t = time.monotonic()
        while True:
            try:
                self.tick()
            except Exception:
                traceback.print_exc()
            next_t += 1.0
            delay = next_t - time.monotonic()
            if delay < -5:
                next_t = time.monotonic()
            time.sleep(max(0.05, delay))

    def tick(self):
        s = self.store
        self.n += 1
        now, mono = time.time(), time.monotonic()
        psi = read_psi()
        cpu = [int(x) for x in (read_text("/proc/stat") or "cpu 0").splitlines()[0].split()[1:]]
        mem = read_kv("/proc/meminfo", 1024)
        vm = read_kv("/proc/vmstat")
        cur = {"mono": mono, "psi": psi, "cpu": cpu, "vm": vm}
        prev, self.prev = self.prev, cur
        if prev is None:
            return
        dt = mono - prev["mono"]
        smp = {"ts": now}

        def stall(res, kind):
            a, b = psi.get((res, kind)), prev["psi"].get((res, kind))
            return None if a is None or b is None else min(100.0, max(0.0, (a - b) / 1e6 / dt * 100))

        smp["cpu_wait"] = stall("cpu", "some")
        smp["mem_wait"] = stall("memory", "some")
        smp["mem_full"] = stall("memory", "full")
        smp["io_wait"] = stall("io", "some")
        smp["io_full"] = stall("io", "full")
        d = [a - b for a, b in zip(cpu, prev["cpu"])]
        total = sum(d[:8]) or 1
        smp["cpu"] = 100 * (total - d[3] - d[4]) / total
        smp["iowait"] = 100 * d[4] / total
        smp["mem_total"], smp["mem_avail"] = mem.get("MemTotal"), mem.get("MemAvailable")
        smp["swap_total"] = mem.get("SwapTotal", 0)
        smp["swap_used"] = smp["swap_total"] - mem.get("SwapFree", 0)
        smp["swpin"] = (vm.get("pswpin", 0) - prev["vm"].get("pswpin", 0)) * PAGE / MB / dt
        smp["swpout"] = (vm.get("pswpout", 0) - prev["vm"].get("pswpout", 0)) * PAGE / MB / dt
        raw_temp = read_text(self.temp_path) if self.temp_path else None
        smp["cpu_temp"] = int(raw_temp) / 1000 if raw_temp and raw_temp.strip().isdigit() else None
        with s.lock:
            smp["sys_lag"] = s.lag["system"]
            smp["scr_lag"] = s.lag["screen"]
            s.lag["system"] = 0.0
            if s.lag["screen"] is not None:
                s.lag["screen"] = 0.0
            s.samples.append(smp)
        if self.n % 2 == 0:
            self.poll_drm()
        if self.n % 3 == 0:
            top, self_cpu = self.procs.scan()
            with s.lock:
                s.top, s.self_cpu = top, self_cpu
        if self.n % 60 == 0:
            s.prune()
        analyze(s)

    def poll_drm(self):
        for p in Path("/sys/class/drm").glob("card*-*/status"):
            conn = p.parent.name.split("-", 1)[1]
            status = (read_text(p) or "").strip()
            old = self.drm.get(conn)
            self.drm[conn] = status
            if old is not None and old != status:
                self.store.add_event(
                    Event(time.time(), "screen", "warn", f"Display output {conn}: {old} → {status}", f"drm:{conn}"), merge=10
                )


class SystemWatchdog(threading.Thread):
    """A thread that should wake every 20 ms. When it wakes much later, the whole system stalled."""

    def __init__(self, store):
        super().__init__(daemon=True, name="watchdog")
        self.store = store

    def run(self):
        while True:
            t = time.monotonic()
            time.sleep(0.02)
            self.store.report_lag("system", max(0.0, time.monotonic() - t - 0.02))


# ----------------------------------------------------------------------------- diagnosis


def explain(store, t0, t1):
    """Most likely causes of a stall between t0 and t1, best first."""
    causes = []
    with store.lock:
        probes = {o for o, dq in store.hotplugs.items() for t in dq if t0 - 2 <= t <= t1 + 3}
        usb = [e for e in store.usb_events if t0 - 5 <= e[0] <= t1 + 5 and e[2] != "connect"]
        kerr = [e for e in store.kernel_errors if t0 - 10 <= e[0] <= t1 + 5]
        win = [x for x in store.samples if t0 - 2 <= x["ts"] <= t1 + 2]
        top_cpu = list(store.top["cpu"])
        gpu = dict(store.gpu)
        names = dict(store.monitor_names)
    if probes:
        causes.append((100, f"monitor re-detection ({', '.join(sorted(names.get(o, o) for o in probes))})"))
    for _, kind, _, text in kerr:
        causes.append((95, text))
    if usb:
        ports = sorted({usb_label(store, e[1]) for e in usb})
        causes.append((90, f"USB device dropping/resetting ({', '.join(ports)})"))
    mem, swin = peak(win, "mem_wait") or 0, peak(win, "swpin") or 0
    if mem >= 10 or swin >= 10:
        causes.append((80, f"RAM full, swapping ({mem:.0f}% memory wait, {swin:.0f} MB/s read from swap)"))
    iof = peak(win, "io_full") or 0
    if iof >= 10:
        causes.append((70, f"waiting for the disk ({iof:.0f}% of the time)"))
    cpuw = peak(win, "cpu_wait") or 0
    if cpuw >= 30:
        causes.append((60, f"CPU overloaded ({cpuw:.0f}% wait; top: {fmt_top(top_cpu, 'cpu')})"))
    temp = peak(win, "cpu_temp") or 0
    if temp >= T["cpu_temp"][1]:
        causes.append((50, f"CPU too hot ({temp:.0f} °C)"))
    if gpu and time.time() - gpu.get("ts", 0) < 10:
        if gpu.get("hw_thermal") or gpu.get("sw_thermal") or gpu.get("hw_slowdown"):
            causes.append((55, "GPU throttling"))
        elif (gpu.get("util") or 0) >= 97:
            causes.append((30, "GPU at 100% load"))
    if not causes:
        return ["nothing obvious (CPU, RAM, disk, monitors and USB were fine) — likely the app/game itself or the graphics driver"]
    return [text for _, text in sorted(causes, key=lambda c: -c[0])]


def detect_issues(store, now):
    with store.lock:
        samples = list(store.samples)
        hot = {o: sum(1 for t in dq if t >= now - 60) for o, dq in store.hotplugs.items()}
        usb = [e for e in store.usb_events if e[0] >= now - 600]
        kerr = [e for e in store.kernel_errors if e[0] >= now - 600]
        freezes = [f for f in store.freezes if f[0] >= now - 60]
        top = {k: list(v) for k, v in store.top.items()}
        gpu = dict(store.gpu)
        names = dict(store.monitor_names)
    issues = []
    if not samples:
        return issues
    recent, last = samples[-10:], samples[-1]
    top_ram, top_cpu, top_io = fmt_top(top["ram"], "ram"), fmt_top(top["cpu"], "cpu"), fmt_top(top["io"], "io")

    for out, n in hot.items():
        lvl = level_for(n, *T["hotplug"])
        if lvl != "ok":
            label = names.get(out, out)
            issues.append(Issue(
                f"hotplug:{out}", lvl, f"Monitor {label} keeps reconnecting",
                f"{label} ({out}) re-detected {n}× in the last minute",
                "Every re-detection makes Xorg re-probe all screens, which freezes the picture for a moment. "
                "Usual causes: a loose or long cable, a DP→HDMI adapter, or the monitor's power saving. "
                "Reseat or replace the cable/adapter, or try another GPU port.",
            ))

    by_port = defaultdict(Counter)
    last_err = {}
    for ts, port, kind, text in usb:
        by_port[port][kind] += 1
        if kind == "error":
            last_err[port] = text
    for port, c in by_port.items():
        lvl = worst(level_for(c["disconnect"], *T["usb_drop"]), "bad" if c["error"] else "ok", "warn" if c["reset"] >= 3 else "ok")
        if lvl == "ok":
            continue
        label = usb_label(store, port)
        title = f"{label} keeps dropping off USB" if c["disconnect"] >= 2 else f"USB problems on {label}"
        detail = (
            "Errors like -71 (protocol error), -110 (timeout) or 'Cannot enable' mean the signal or power to the "
            "device is unreliable: bad cable, weak port or failing device. Apps using it hang, and the system can "
            "stall while it re-connects. Try a port on the other USB controller, another cable or a powered hub."
        )
        if port in last_err:
            detail += f" Last error: {last_err[port]}"
        issues.append(Issue(
            f"usb:{port}", lvl, title,
            f"{c['disconnect']} disconnects, {c['error']} errors, {c['reset']} resets in 10 min", detail,
        ))

    mem_wait, swin = avg(recent, "mem_wait"), avg(recent, "swpin")
    avail, total = last.get("mem_avail") or 0, last.get("mem_total") or 1
    sw_used, sw_total = last.get("swap_used") or 0, last.get("swap_total") or 0
    mem_line = f"RAM left {fmt_bytes(avail)} of {fmt_bytes(total)}; swap {fmt_bytes(sw_used)} of {fmt_bytes(sw_total)}"
    lvl = worst(level_for(mem_wait, *T["mem_wait"]), level_for(swin, *T["swap_in"]))
    if lvl != "ok":
        issues.append(Issue(
            "memory", lvl, "RAM is full and the system is swapping",
            f"{mem_wait:.0f}% memory wait, {swin:.1f} MB/s read back from swap",
            f"Programs keep stopping while their memory is read back from disk. {mem_line}. "
            f"Biggest apps: {top_ram}. Close a browser, game or build you don't need.",
        ))
    free_pct = 100 * avail / total
    lvl = "bad" if free_pct <= T["ram_free"][1] else "warn" if free_pct <= T["ram_free"][0] else "ok"
    if lvl != "ok":
        issues.append(Issue(
            "ram", lvl, "Almost out of RAM", f"only {fmt_bytes(avail)} ({free_pct:.0f}%) available",
            f"Soon the kernel has to push memory to swap, and things start to stutter. Biggest apps: {top_ram}.",
        ))
    if sw_total:
        pct = 100 * sw_used / sw_total
        lvl = level_for(pct, *T["swap_used"])
        if lvl != "ok":
            issues.append(Issue(
                "swap", lvl, "Swap is almost full", f"{pct:.0f}% used ({fmt_bytes(sw_used)} of {fmt_bytes(sw_total)})",
                "When swap runs out the kernel has to stall programs, or kill one, to free memory. "
                f"Biggest apps: {top_ram}.",
            ))

    cpu_wait, usage = avg(recent, "cpu_wait"), avg(recent, "cpu")
    lvl = worst(level_for(cpu_wait, *T["cpu_wait"]), "warn" if (usage or 0) >= 95 else "ok")
    if lvl != "ok":
        hint = " kswapd is the kernel freeing memory, so RAM is the real problem." if "kswapd" in top_cpu else ""
        issues.append(Issue(
            "cpu", lvl, "The CPU is overloaded", f"programs waited for a free core {cpu_wait:.0f}% of the time (load {usage:.0f}%)",
            f"Top CPU users (100% = one core): {top_cpu}.{hint} Pause builds or other heavy jobs while gaming.",
        ))

    io_full = avg(recent, "io_full")
    lvl = level_for(io_full, *T["io_full"])
    if lvl != "ok":
        issues.append(Issue(
            "disk", lvl, "Programs are stuck waiting for the disk", f"all busy programs blocked on disk {io_full:.0f}% of the time",
            f"Biggest disk users (your apps only): {top_io}. Swapping and game/shader installs cause this too.",
        ))

    temp = last.get("cpu_temp")
    lvl = level_for(temp, *T["cpu_temp"])
    if lvl != "ok":
        issues.append(Issue(
            "cpu-temp", lvl, "The CPU is hot", f"{temp:.0f} °C",
            "Near 90-95 °C the CPU lowers its clock speed (thermal throttling). Check the cooler, fans and dust.",
        ))

    if gpu and now - gpu.get("ts", 0) < 10:
        flags = [n for k, n in (("hw_thermal", "hardware thermal"), ("sw_thermal", "thermal"),
                                ("hw_slowdown", "hardware slowdown"), ("power_brake", "power brake")) if gpu.get(k)]
        if flags:
            issues.append(Issue(
                "gpu-throttle", "bad", "The GPU is throttling", f"active: {', '.join(flags)} ({gpu.get('temp') or 0:.0f} °C)",
                "The graphics card is slowing itself down. Thermal: clean the fans / improve airflow. "
                "Hardware slowdown or power brake: check the PCIe power cables and the power supply.",
            ))
        lvl = level_for(gpu.get("temp"), *T["gpu_temp"])
        if lvl != "ok":
            issues.append(Issue("gpu-temp", lvl, "The GPU is hot", f"{gpu['temp']:.0f} °C",
                                "Above ~83 °C NVIDIA cards start lowering clocks. Check the GPU fans and case airflow."))
        if gpu.get("mem_used") and gpu.get("mem_total"):
            pct = 100 * gpu["mem_used"] / gpu["mem_total"]
            lvl = level_for(pct, *T["vram"])
            if lvl != "ok":
                issues.append(Issue(
                    "vram", lvl, "Video memory is almost full", f"{pct:.0f}% of {gpu['mem_total'] / 1024:.0f} GB VRAM in use",
                    "When VRAM fills up, textures spill into system RAM and games stutter. Lower texture quality or "
                    "close other apps that use the GPU (browsers do).",
                ))
        if (gpu.get("util") or 0) >= 97:
            issues.append(Issue(
                "gpu-load", "info", "The GPU is at full load", f"{gpu['util']:.0f}% busy",
                "Not a fault: the frame rate is limited by the graphics card. Lower graphics settings or resolution for more FPS.",
            ))

    if freezes:
        w = max(f[2] for f in freezes)
        cause = Counter(f[3] for f in freezes).most_common(1)[0][0]
        issues.append(Issue(
            "freeze", level_for(w, *T["freeze"]), "The system or screen is freezing",
            f"{len(freezes)} freeze(s) in the last minute, worst {w:.2f} s", f"Most likely cause: {cause}.",
        ))

    titles = {
        "gpu": ("The graphics driver reported errors", "Check the GPU, its power cables and the driver version."),
        "memory": ("Out of memory: a program was killed", "RAM and swap both ran out. Close something or add swap."),
        "disk": ("Disk errors", "A disk or its cable may be failing. Back up and check it with the Disks app (SMART)."),
        "kernel": ("The kernel reported a problem", ""),
        "thermal": ("The CPU is throttling because of heat", "Check the CPU cooler and fans."),
        "screen": ("The display driver timed out", "Often goes with monitor or cable problems."),
        "audio": ("Audio hardware errors", ""),
    }
    by_kind = defaultdict(list)
    for e in kerr:
        by_kind[e[1]].append(e)
    for kind, items in by_kind.items():
        title, hint = titles.get(kind, ("Kernel error", ""))
        issues.append(Issue(
            f"kernel:{kind}", worst(*(e[2] for e in items)), title,
            f"{len(items)}× in the last 10 min", f"Latest: {items[-1][3]}. {hint}".strip(),
        ))
    return issues


def notify(store, iss):
    if not store.notify or not shutil.which("notify-send"):
        return
    now = time.time()
    if now - store.notified.get(iss.id, 0) < NOTIFY_EVERY:
        return
    store.notified[iss.id] = now
    cmd = ["notify-send", "-a", APP_NAME, "-i", "utilities-system-monitor", "-u", "critical" if iss.level == "bad" else "normal",
           f"{APP_NAME}: {iss.title}", iss.summary]
    threading.Thread(target=subprocess.run, args=(cmd,), kwargs={"stderr": subprocess.DEVNULL}, daemon=True).start()


def analyze(store):
    now = time.time()
    with store.lock:
        pending = [p for p in store.pending_freezes if now - p[1] >= 3]
        store.pending_freezes = [p for p in store.pending_freezes if now - p[1] < 3]
    for kind, ts, secs in pending:
        causes = explain(store, ts - secs, ts)
        what = "Screen (X server)" if kind == "screen" else "System"
        text = f"{what} froze for {secs:.2f} s — likely cause: {causes[0]}"
        if len(causes) > 1:
            text += f"; also: {'; '.join(causes[1:3])}"
        with store.lock:
            store.freezes.append((ts, kind, secs, causes[0]))
        store.add_event(Event(ts, "freeze", level_for(secs, *T["freeze"]), text, f"freeze:{kind}:{causes[0]}"), merge=20)

    issues = detect_issues(store, now)
    with store.lock:
        seen = set()
        for iss in issues:
            seen.add(iss.id)
            a = store.active.get(iss.id)
            if a is None:
                store.active[iss.id] = {"issue": iss, "since": now, "seen": now, "peak": iss.level}
                if iss.level in ("warn", "bad"):
                    store.add_event(Event(now, "problem", iss.level, f"Started: {iss.title} — {iss.summary}"))
                if iss.level == "bad":
                    notify(store, iss)
            else:
                if LEVEL_RANK[iss.level] > LEVEL_RANK[a["peak"]]:
                    a["peak"] = iss.level
                    if iss.level == "bad":
                        store.add_event(Event(now, "problem", "bad", f"Got worse: {iss.title} — {iss.summary}"))
                        notify(store, iss)
                a["issue"], a["seen"] = iss, now
        for iid, a in list(store.active.items()):
            if iid not in seen and now - a["seen"] > ISSUE_GRACE:
                del store.active[iid]
                if a["peak"] in ("warn", "bad"):
                    store.add_event(Event(now, "problem", "info",
                                          f"Ended: {a['issue'].title} (lasted {fmt_duration(a['seen'] - a['since'])})"))


# ----------------------------------------------------------------------------- shared views


def metric_rows(store):
    """(label, value, fraction for a bar, level) for the 'Right now' panel and the report."""
    now = time.time()
    with store.lock:
        samples = list(store.samples)
        gpu = dict(store.gpu)
        hot_min = max([sum(1 for t in dq if t >= now - 60) for dq in store.hotplugs.values()] or [0])
        hot10 = sum(1 for dq in store.hotplugs.values() for t in dq if t >= now - 600)
        usb = Counter(e[2] for e in store.usb_events if e[0] >= now - 600)
    if not samples:
        return []
    recent, minute, last = samples[-10:], samples[-60:], samples[-1]
    rows = []
    cpu_wait = avg(recent, "cpu_wait") or 0
    rows.append(("CPU", f"{last['cpu']:.0f}% busy · programs waited {cpu_wait:.1f}%", last["cpu"] / 100,
                 level_for(cpu_wait, *T["cpu_wait"])))
    total, avail = last.get("mem_total") or 1, last.get("mem_avail") or 0
    free_pct = 100 * avail / total
    lvl = "bad" if free_pct <= T["ram_free"][1] else "warn" if free_pct <= T["ram_free"][0] else "ok"
    rows.append(("RAM available", f"{fmt_bytes(avail)} of {fmt_bytes(total)}", 1 - avail / total, lvl))
    swin, swout = avg(recent, "swpin") or 0, avg(recent, "swpout") or 0
    if last.get("swap_total"):
        pct = 100 * last["swap_used"] / last["swap_total"]
        rows.append(("Swap used · disk in/out",
                     f"{fmt_bytes(last['swap_used'])} of {fmt_bytes(last['swap_total'])} · {swin:.1f}/{swout:.1f} MB/s",
                     pct / 100, worst(level_for(pct, *T["swap_used"]), level_for(swin, *T["swap_in"]))))
    else:
        rows.append(("Swap used · disk in/out", "no swap", 0, "ok"))
    mem_wait = avg(recent, "mem_wait") or 0
    rows.append(("Waiting for memory", f"{mem_wait:.1f}% of the time", min(1, mem_wait / 20), level_for(mem_wait, *T["mem_wait"])))
    io_wait, io_full = avg(recent, "io_wait") or 0, avg(recent, "io_full") or 0
    rows.append(("Waiting for disk", f"{io_wait:.1f}% (all stuck {io_full:.1f}%)", io_wait / 100, level_for(io_full, *T["io_full"])))
    temp = last.get("cpu_temp")
    rows.append(("CPU temperature", f"{temp:.0f} °C" if temp is not None else "unknown", (temp or 0) / 100,
                 level_for(temp, *T["cpu_temp"])))
    if gpu and now - gpu.get("ts", 0) < 10:
        util, gtemp = gpu.get("util") or 0, gpu.get("temp") or 0
        used, tot = gpu.get("mem_used") or 0, gpu.get("mem_total") or 0
        vram_pct = 100 * used / tot if tot else 0
        throttling = any(gpu.get(k) for k in ("hw_thermal", "sw_thermal", "hw_slowdown", "power_brake"))
        lvl = worst(level_for(gtemp, *T["gpu_temp"]), level_for(vram_pct, *T["vram"]), "bad" if throttling else "ok")
        text = f"{util:.0f}% · {gtemp:.0f} °C · VRAM {used / 1024:.1f}/{tot / 1024:.0f} GB" + (" · THROTTLING" if throttling else "")
        rows.append(("GPU", text, util / 100, lvl))
    else:
        rows.append(("GPU", "no data", 0, "ok"))
    sys_lag = peak(minute, "sys_lag") or 0
    scr = peak(minute, "scr_lag")
    screen = "only measured in the window" if scr is None else f"{scr * 1000:.0f} ms"
    stall = max(sys_lag, scr or 0)
    rows.append(("Worst stall in 1 min", f"system {sys_lag * 1000:.0f} ms · screen {screen}", min(1, stall),
                 level_for(stall, *T["freeze"])))
    rows.append(("Monitor re-detections (10 min)", f"{hot10}", min(1, hot_min / T["hotplug"][1]), level_for(hot_min, *T["hotplug"])))
    lvl = "bad" if usb["error"] else level_for(usb["disconnect"], *T["usb_drop"])
    rows.append(("USB disconnects / errors (10 min)", f"{usb['disconnect']} / {usb['error']}",
                 min(1, (usb["disconnect"] + usb["error"]) / 5), lvl))
    return rows


def active_issues(store):
    with store.lock:
        items = [a["issue"] for a in store.active.values()]
    return sorted(items, key=lambda i: -LEVEL_RANK[i.level])


def build_report(store):
    now = time.time()
    out = [f"{APP_NAME} report — {datetime.now():%Y-%m-%d %H:%M:%S}", ""]
    issues = active_issues(store)
    if any(i.level in ("warn", "bad") for i in issues):
        out.append("STATUS: problems found")
    else:
        out.append("STATUS: no problems right now")
    for i in issues:
        out.append(f"  {GLYPH[i.level]} {i.title} — {i.summary}")
        out.append(f"      {i.detail}")
    out += ["", "Right now:"]
    for label, value, _, level in metric_rows(store):
        mark = "" if level == "ok" else f"  {GLYPH[level]}"
        out.append(f"  {label:<34} {value}{mark}")
    with store.lock:
        top = {k: list(v) for k, v in store.top.items()}
        hot = {o: list(dq) for o, dq in store.hotplugs.items()}
        names = dict(store.monitor_names)
        usb = list(store.usb_events)
        events = [e for e in store.events if e.level in ("warn", "bad")]
        sources = dict(store.sources)
    out += ["", "Top apps:", f"  CPU:  {fmt_top(top['cpu'], 'cpu')}", f"  RAM:  {fmt_top(top['ram'], 'ram')}",
            f"  Disk: {fmt_top(top['io'], 'io')}"]
    out += ["", f"Monitor re-detections by Xorg (last {store.hours} h):"]
    if not any(hot.values()):
        out.append("  none")
    for o, stamps in hot.items():
        if not stamps:
            continue
        per_hour = Counter(datetime.fromtimestamp(t).strftime("%H:00") for t in stamps)
        per_min = Counter(datetime.fromtimestamp(t).strftime("%H:%M") for t in stamps)
        busiest = ", ".join(f"{m} ({n})" for m, n in per_min.most_common(3))
        out.append(f"  {names.get(o, o)} ({o}): {len(stamps)} total — per hour: "
                   + " · ".join(f"{h} {n}" for h, n in sorted(per_hour.items())))
        out.append(f"      busiest minutes: {busiest}  (storm = {T['hotplug'][1]}+ per minute)")
    kinds = Counter((e[1], e[2]) for e in usb)
    out += ["", f"USB (last {store.hours} h):"]
    if not usb:
        out.append("  no events")
    for (port, kind), n in sorted(kinds.items()):
        out.append(f"  {usb_label(store, port)}: {n} {kind}{'s' if n > 1 else ''}")
    out += ["", f"Warnings and errors (last {store.hours} h, newest first):"]
    if not events:
        out.append("  none")
    for e in sorted(events, key=lambda e: -e.ts)[:40]:
        out.append(f"  {fmt_clock(e.ts)}  {GLYPH[e.level]} {KIND_LABEL.get(e.kind, e.kind):<8} {e.label()}")
    out += ["", "Sources: " + " · ".join(f"{k}: {v}" for k, v in sorted(sources.items()))]
    with store.lock:
        out.append(f"Lag Monitor itself uses {store.self_cpu:.1f}% of one CPU core. Log file: {LOG_PATH}")
    return "\n".join(out)


def start_watchers(store):
    prefill_usb_names(store)
    load_saved_history(store)
    for cls in (XorgWatcher, KernelWatcher, NvidiaWatcher, Sampler, SystemWatchdog):
        cls(store).start()


# ----------------------------------------------------------------------------- window


def hex_rgb(h):
    return tuple(int(h[i : i + 2], 16) / 255 for i in (1, 3, 5))


CSS = b"""
.lm-headline { font-size: 150%; font-weight: bold; }
.lm-section { font-weight: bold; }
.lm-dim { opacity: 0.72; }
.lm-banner { border-radius: 8px; }
.lm-banner-ok { background-color: alpha(#0aac23, 0.14); }
.lm-banner-info { background-color: alpha(#338ced, 0.14); }
.lm-banner-warn { background-color: alpha(#f0a000, 0.20); }
.lm-banner-bad { background-color: alpha(#dc3c3d, 0.22); }
.lm-card { border-radius: 6px; }
.lm-card-info { background-color: alpha(#338ced, 0.12); }
.lm-card-warn { background-color: alpha(#f0a000, 0.16); }
.lm-card-bad { background-color: alpha(#dc3c3d, 0.18); }
levelbar trough { min-height: 8px; }
levelbar block { min-height: 8px; }
levelbar.lm-ok block.filled { background-color: #0aac23; background-image: none; border-color: transparent; }
levelbar.lm-info block.filled { background-color: #338ced; background-image: none; border-color: transparent; }
levelbar.lm-warn block.filled { background-color: #f0a000; background-image: none; border-color: transparent; }
levelbar.lm-bad block.filled { background-color: #dc3c3d; background-image: none; border-color: transparent; }
"""


def esc(text):
    return GLib.markup_escape_text(text)


def glyph_markup(level):
    return f'<span foreground="{STATUS_COLOR[level]}">{GLYPH[level]}</span>'


def section(title):
    label = Gtk.Label(xalign=0)
    label.set_markup(f"<b>{esc(title)}</b>")
    label.get_style_context().add_class("lm-section")
    return label


class MainWindow(Gtk.ApplicationWindow if Gtk else object):
    def __init__(self, app, store):
        super().__init__(application=app, title=APP_NAME)
        self.store = store
        self.metric_widgets = {}
        self.problem_sig = None
        self.history_sig = None
        self.hover_x = None
        self.last_ping = None
        self.set_default_size(1100, 930)
        self.set_icon_name("utilities-system-monitor")
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        outer.set_border_width(12)
        self.add(outer)

        # status banner
        self.banner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.banner.set_border_width(10)
        self.banner.get_style_context().add_class("lm-banner")
        # single-line labels (ellipsized): wrapped labels make GTK 3 ask for a very tall window
        self.headline = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.headline.get_style_context().add_class("lm-headline")
        self.subline = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.freeze_line = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        for label in (self.subline, self.freeze_line):
            label.get_style_context().add_class("lm-dim")
        self.banner.pack_start(self.headline, False, False, 0)
        self.banner.pack_start(self.subline, False, False, 0)
        self.banner.pack_start(self.freeze_line, False, False, 0)
        outer.pack_start(self.banner, False, False, 0)

        paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        outer.pack_start(paned, True, True, 0)
        top = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        paned.pack1(top, resize=False, shrink=False)

        cols = Gtk.Box(spacing=18)
        top.pack_start(cols, False, False, 0)

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        left.pack_start(section("Right now"), False, False, 0)
        self.grid = Gtk.Grid(column_spacing=12, row_spacing=3)
        left.pack_start(self.grid, False, False, 0)
        cols.pack_start(left, False, False, 0)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        right.pack_start(section("Problems"), False, False, 0)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_min_content_height(170)
        self.problems = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        scroller.add(self.problems)
        right.pack_start(scroller, True, True, 0)
        right.pack_start(section("Top apps"), False, False, 4)
        self.top_labels = {}
        for key, title in (("cpu", "CPU"), ("ram", "RAM"), ("io", "Disk")):
            label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
            self.top_labels[key] = (title, label)
            right.pack_start(label, False, False, 0)
        cols.pack_start(right, True, True, 0)

        top.pack_start(section(f"Last {CHART_SECONDS // 60} minutes — how much of the time programs had to wait"), False, False, 0)
        self.chart = Gtk.DrawingArea()
        self.chart.set_size_request(-1, 160)
        self.chart.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.chart.connect("draw", self.draw_chart)
        self.chart.connect("motion-notify-event", self.on_hover)
        self.chart.connect("leave-notify-event", self.on_leave)
        top.pack_start(self.chart, False, False, 0)

        bottom = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        bottom.set_margin_top(8)
        head = Gtk.Box(spacing=12)
        head.pack_start(section(f"History (last {store.hours} h, newest first)"), False, False, 0)
        self.show_info = Gtk.CheckButton(label="Show routine events")
        self.show_info.connect("toggled", lambda *_: self.refresh_history(force=True))
        head.pack_end(self.show_info, False, False, 0)
        bottom.pack_start(head, False, False, 0)
        self.model = Gtk.ListStore(str, str, str, str, str, str)
        tree = Gtk.TreeView(model=self.model)
        tree.set_tooltip_column(5)
        for title, idx, expand in (("", 0, False), ("Time", 2, False), ("Type", 3, False), ("What happened", 4, True)):
            cell = Gtk.CellRendererText()
            if idx == 0:
                column = Gtk.TreeViewColumn(title, cell, text=0, foreground=1)
            else:
                column = Gtk.TreeViewColumn(title, cell, text=idx)
            if expand:
                cell.set_property("ellipsize", Pango.EllipsizeMode.END)
                column.set_expand(True)
            tree.append_column(column)
        hist_scroll = Gtk.ScrolledWindow()
        hist_scroll.set_min_content_height(110)
        hist_scroll.add(tree)
        bottom.pack_start(hist_scroll, True, True, 0)
        paned.pack2(bottom, resize=True, shrink=False)

        footer = Gtk.Box(spacing=8)
        copy = Gtk.Button(label="Copy report")
        copy.set_tooltip_text("Copies a text report (status, numbers, top apps, history) to the clipboard")
        copy.connect("clicked", self.on_copy)
        footer.pack_start(copy, False, False, 0)
        open_log = Gtk.Button(label="Open log file")
        open_log.connect("clicked", self.on_open_log)
        footer.pack_start(open_log, False, False, 0)
        self.notify_check = Gtk.CheckButton(label="Desktop notification on serious problems")
        self.notify_check.set_active(True)
        self.notify_check.connect("toggled", lambda b: setattr(self.store, "notify", b.get_active()))
        footer.pack_start(self.notify_check, False, False, 8)
        self.footer_label = Gtk.Label(xalign=1)
        self.footer_label.get_style_context().add_class("lm-dim")
        footer.pack_end(self.footer_label, False, False, 0)
        outer.pack_start(footer, False, False, 0)

        self.display = Gdk.Display.get_default()
        with store.lock:
            store.lag["screen"] = 0.0
        GLib.timeout_add(500, self.ping_x)
        GLib.timeout_add(1000, self.refresh)
        self.refresh()

    # screen watchdog: a round-trip to the X server; it blocks while Xorg is busy (e.g. re-probing monitors)
    def ping_x(self):
        t = time.monotonic()
        self.display.sync()
        self.store.report_lag("screen", time.monotonic() - t)
        return True

    def refresh(self):
        s = self.store
        for label, value, frac, level in metric_rows(s):
            if label not in self.metric_widgets:
                row = len(self.metric_widgets)
                name = Gtk.Label(label=label, xalign=0)
                val = Gtk.Label(xalign=0)
                val.set_width_chars(34)
                bar = Gtk.LevelBar()
                bar.set_size_request(110, -1)
                bar.set_valign(Gtk.Align.CENTER)
                for off in ("low", "high", "full"):
                    bar.remove_offset_value(off)
                self.grid.attach(name, 0, row, 1, 1)
                self.grid.attach(val, 1, row, 1, 1)
                self.grid.attach(bar, 2, row, 1, 1)
                self.metric_widgets[label] = (val, bar)
                self.grid.show_all()
            val, bar = self.metric_widgets[label]
            mark = "" if level == "ok" else f"  {glyph_markup(level)}"
            val.set_markup(esc(value) + mark)
            bar.set_value(max(0.0, min(1.0, frac)))
            ctx = bar.get_style_context()
            for lv in LEVEL_RANK:
                ctx.remove_class(f"lm-{lv}")
            ctx.add_class(f"lm-{level}")

        issues = active_issues(s)
        problems = [i for i in issues if i.level in ("warn", "bad")]
        level = problems[0].level if problems else "ok"
        ctx = self.banner.get_style_context()
        for lv in LEVEL_RANK:
            ctx.remove_class(f"lm-banner-{lv}")
        ctx.add_class(f"lm-banner-{level}")
        now = time.time()
        with s.lock:
            freezes = [f for f in s.freezes if f[0] >= now - 3600]
        if problems:
            self.headline.set_markup(f"{glyph_markup(level)} {esc('Lagging because: ' + problems[0].title)}")
            more = f" — and {len(problems) - 1} more problem(s) on the right" if len(problems) > 1 else ""
            self.subline.set_text(problems[0].summary + more)
        else:
            self.headline.set_markup(f"{glyph_markup('ok')} No problems right now")
            self.subline.set_text(f"Watching since {fmt_clock(s.started)}. Leave this open while you play or work; "
                                  "when something lags, the cause shows up here and in the history.")
        if freezes:
            ts, kind, secs, cause = freezes[-1]
            self.freeze_line.set_text(f"Freezes in the last hour: {len(freezes)} — latest at {fmt_clock(ts)}, "
                                      f"{secs:.2f} s, likely {cause}")
        else:
            self.freeze_line.set_text("No freezes in the last hour.")
        for label in (self.headline, self.subline, self.freeze_line):
            label.set_tooltip_text(label.get_text())

        sig = tuple((i.id, i.level, i.summary, i.detail) for i in issues)
        if sig != self.problem_sig:
            self.problem_sig = sig
            for child in self.problems.get_children():
                self.problems.remove(child)
            if not issues:
                empty = Gtk.Label(label="Nothing wrong right now.", xalign=0)
                empty.get_style_context().add_class("lm-dim")
                self.problems.pack_start(empty, False, False, 0)
            for i in issues:
                card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                card.set_border_width(8)
                card.get_style_context().add_class("lm-card")
                card.get_style_context().add_class(f"lm-card-{i.level}")
                title = Gtk.Label(xalign=0)
                title.set_line_wrap(True)
                title.set_markup(f"{glyph_markup(i.level)} <b>{esc(i.title)}</b> — {esc(i.summary)}")
                detail = Gtk.Label(label=i.detail, xalign=0)
                detail.set_line_wrap(True)
                detail.set_max_width_chars(70)
                card.pack_start(title, False, False, 0)
                card.pack_start(detail, False, False, 0)
                self.problems.pack_start(card, False, False, 0)
            self.problems.show_all()

        with s.lock:
            top = {k: list(v) for k, v in s.top.items()}
            self_cpu = s.self_cpu
        for key, (title, label) in self.top_labels.items():
            label.set_markup(f"<b>{title}</b>  {esc(fmt_top(top[key], key))}")
            label.set_tooltip_text(fmt_top(top[key], key))
        self.footer_label.set_text(f"Lag Monitor itself: {self_cpu:.1f}% CPU")
        self.refresh_history()
        self.chart.queue_draw()
        return True

    def refresh_history(self, force=False):
        s = self.store
        show_info = self.show_info.get_active()
        with s.lock:
            sig = (s.version, show_info)
            if sig == self.history_sig and not force:
                return
            self.history_sig = sig
            events = [e for e in s.events if show_info or e.level in ("warn", "bad")]
            rows = [(e.level, e.ts, e.kind, e.label()) for e in events[-2000:]]
        self.model.clear()
        for level, ts, kind, text in reversed(rows):
            self.model.append([GLYPH[level], STATUS_COLOR[level], fmt_clock(ts), KIND_LABEL.get(kind, kind), text, esc(text)])

    def on_copy(self, _button):
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(build_report(self.store), -1)
        self.footer_label.set_text("Report copied to the clipboard")

    def on_open_log(self, _button):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        LOG_PATH.touch()
        Gio.AppInfo.launch_default_for_uri(LOG_PATH.as_uri(), None)

    def on_hover(self, _area, event):
        self.hover_x = event.x
        self.chart.queue_draw()

    def on_leave(self, *_):
        self.hover_x = None
        self.chart.queue_draw()

    def draw_chart(self, area, cr):
        s = self.store
        width, height = area.get_allocated_width(), area.get_allocated_height()
        ctx = area.get_style_context()
        fg = ctx.get_color(Gtk.StateFlags.NORMAL)
        fgc = (fg.red, fg.green, fg.blue)
        dark = 0.2126 * fg.red + 0.7152 * fg.green + 0.0722 * fg.blue > 0.5
        found, bg = ctx.lookup_color("theme_bg_color")
        bgc = (bg.red, bg.green, bg.blue) if found else ((0.12, 0.12, 0.12) if dark else (1, 1, 1))
        red = hex_rgb("#dc3c3d")
        series = [
            ("cpu_wait", "CPU", hex_rgb("#338ced" if dark else "#257de0")),
            ("mem_wait", "Memory", hex_rgb("#e76624" if dark else "#f47230")),
            ("io_wait", "Disk", hex_rgb("#00a888" if dark else "#00b894")),
        ]
        marker_names = {"F": "freeze", "M": "monitor re-detected", "U": "USB event"}
        now = time.time()
        t0 = now - CHART_SECONDS
        with s.lock:
            samples = [x for x in s.samples if x["ts"] >= t0]
            marks = [(t, "M") for dq in s.hotplugs.values() for t in dq if t >= t0]
            marks += [(e[0], "U") for e in s.usb_events if e[0] >= t0]
            marks += [(f[0], "F") for f in s.freezes if f[0] >= t0]
            marks += [(p[1], "F") for p in s.pending_freezes]
        marks.sort()
        font = area.get_pango_context().get_font_description().copy()
        font.set_size(int(font.get_size() * 0.85))

        def text(x, y, msg, rgba, align="left"):
            layout = area.create_pango_layout(msg)
            layout.set_font_description(font)
            w, h = layout.get_pixel_size()
            x = x - w if align == "right" else x - w / 2 if align == "center" else x
            cr.set_source_rgba(*rgba)
            cr.move_to(x, y)
            PangoCairo.show_layout(cr, layout)
            return w, h

        # legend
        x = 4
        for _, label, color in series:
            cr.set_source_rgb(*color)
            cr.set_line_width(2)
            cr.move_to(x, 11)
            cr.line_to(x + 16, 11)
            cr.stroke()
            w, _ = text(x + 21, 3, label, (*fgc, 0.85))
            x += 21 + w + 16
        x += 8
        for letter, name in marker_names.items():
            color = (*red, 1) if letter == "F" else (*fgc, 0.7)
            w, _ = text(x, 3, letter, color)
            w2, _ = text(x + w + 4, 3, name, (*fgc, 0.7))
            x += w + w2 + 18

        pad_l, pad_r, pad_t, pad_b = 40, 10, 42, 20
        pw, ph = max(10, width - pad_l - pad_r), max(10, height - pad_t - pad_b)
        vmax = max([x.get(k) or 0 for x in samples for k, _, _ in series] or [0])
        ymax = next(v for v in (5, 10, 25, 50, 100) if v >= vmax * 1.1 or v == 100)

        def X(ts):
            return pad_l + (ts - t0) / CHART_SECONDS * pw

        def Y(v):
            return pad_t + ph - min(v, ymax) / ymax * ph

        cr.set_line_width(1)
        for frac in (0, 0.5, 1):
            yy = round(Y(ymax * frac)) + 0.5
            cr.set_source_rgba(*fgc, 0.28 if frac == 0 else 0.10)
            cr.move_to(pad_l, yy)
            cr.line_to(pad_l + pw, yy)
            cr.stroke()
            text(pad_l - 6, yy - 8, f"{ymax * frac:g}%", (*fgc, 0.6), "right")
        for sec in range(CHART_SECONDS, -1, -60):
            label = "now" if sec == 0 else f"−{sec // 60} min"
            text(X(now - sec), pad_t + ph + 3, label, (*fgc, 0.6), "right" if sec == 0 else "center" if sec < CHART_SECONDS else "left")

        last_letter = {}
        cr.set_dash([3, 3])
        for ts, letter in marks:
            xx = round(X(ts)) + 0.5
            color = red if letter == "F" else fgc
            cr.set_source_rgba(*color, 0.7 if letter == "F" else 0.35)
            cr.move_to(xx, pad_t)
            cr.line_to(xx, pad_t + ph)
            cr.stroke()
            if xx - last_letter.get(letter, -99) > 12:
                text(xx, pad_t - 17, letter, (*color, 1 if letter == "F" else 0.75), "center")
                last_letter[letter] = xx
        cr.set_dash([])

        cr.set_line_join(1)  # round
        cr.set_line_width(2)
        for key, _, color in series:
            pts = [(X(x["ts"]), Y(x[key])) for x in samples if x.get(key) is not None]
            if len(pts) < 2:
                continue
            cr.set_source_rgb(*color)
            cr.move_to(*pts[0])
            for p in pts[1:]:
                cr.line_to(*p)
            cr.stroke()

        if self.hover_x is None or not samples or not pad_l <= self.hover_x <= pad_l + pw:
            return
        ts = t0 + (self.hover_x - pad_l) / pw * CHART_SECONDS
        smp = min(samples, key=lambda x: abs(x["ts"] - ts))
        xx = round(X(smp["ts"])) + 0.5
        cr.set_source_rgba(*fgc, 0.5)
        cr.set_line_width(1)
        cr.move_to(xx, pad_t)
        cr.line_to(xx, pad_t + ph)
        cr.stroke()
        lines = [fmt_clock(smp["ts"])]
        for key, label, color in series:
            if smp.get(key) is None:
                continue
            cr.set_source_rgb(*bgc)
            cr.arc(xx, Y(smp[key]), 6, 0, 6.2832)
            cr.fill()
            cr.set_source_rgb(*color)
            cr.arc(xx, Y(smp[key]), 4, 0, 6.2832)
            cr.fill()
            lines.append(f"{label} wait: {smp[key]:.1f}%")
        lines.append(f"System stall: {smp.get('sys_lag', 0) * 1000:.0f} ms")
        if smp.get("scr_lag") is not None:
            lines.append(f"Screen stall: {smp['scr_lag'] * 1000:.0f} ms")
        near = sorted({marker_names[letter] for t, letter in marks if abs(t - smp["ts"]) <= 1.5})
        lines += [f"• {n}" for n in near]
        layout = area.create_pango_layout("\n".join(lines))
        layout.set_font_description(font)
        w, h = layout.get_pixel_size()
        bx = xx + 10 if xx + 10 + w + 12 < width else xx - 10 - w - 12
        by = pad_t + 2
        cr.set_source_rgba(*bgc, 0.95)
        cr.rectangle(bx, by, w + 12, h + 10)
        cr.fill()
        cr.set_source_rgba(*fgc, 0.25)
        cr.rectangle(bx + 0.5, by + 0.5, w + 11, h + 9)
        cr.stroke()
        cr.set_source_rgba(*fgc, 0.95)
        cr.move_to(bx + 6, by + 5)
        PangoCairo.show_layout(cr, layout)


def run_gui(store):
    GLib.set_prgname("lag-monitor")
    GLib.set_application_name(APP_NAME)
    app = Gtk.Application(application_id=APP_ID)
    app.register(None)
    if app.get_is_remote():  # already open: bring that window to the front
        app.activate()
        return 0
    store.notify = True
    store.add_event(Event(time.time(), "app", "info", "Lag Monitor started"))
    start_watchers(store)

    def on_activate(a):
        if a.get_windows():
            a.get_windows()[0].present()
            return
        MainWindow(a, store).show_all()

    app.connect("activate", on_activate)
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    return app.run([sys.argv[0]])


def main():
    parser = argparse.ArgumentParser(description="Find out why this PC is lagging.")
    parser.add_argument("--report", action="store_true", help="print a text report instead of opening the window")
    parser.add_argument("--seconds", type=float, default=6, help="how long --report measures before printing (default 6)")
    parser.add_argument("--hours", type=int, default=6, help="how far back the history goes (default 6)")
    args = parser.parse_args()
    if args.report or Gtk is None or not os.environ.get("DISPLAY"):
        if not args.report:
            print("No display or no GTK available; printing a report instead.\n", file=sys.stderr)
        store = Store(args.hours, log_to_file=False)
        start_watchers(store)
        time.sleep(max(3.0, args.seconds))
        print(build_report(store))
        return 0
    return run_gui(Store(args.hours, log_to_file=True))


if __name__ == "__main__":
    sys.exit(main())
