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
import json
import math
import os
import re
import shutil
import signal
import string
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
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango, PangoCairo
except (ImportError, ValueError):
    Gtk = None

XApp = None  # tray icon library (Cinnamon's own; falls back to the classic tray on other desktops)
if Gtk:
    try:
        gi.require_version("XApp", "1.0")
        from gi.repository import XApp
    except (ImportError, ValueError):
        XApp = None

APP_NAME = "Lag Monitor"
APP_ID = "io.github.brunobrasolin.LagMonitor"
CHART_SECONDS = 180
FREEZE_MIN = 0.25  # seconds; a stall this long is felt as a hitch
ISSUE_GRACE = 15  # seconds a problem stays listed after it stops
NOTIFY_EVERY = 600  # seconds between two notifications for the same problem
XORG_LOG = Path("/var/log/Xorg.0.log")
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "lag-monitor"
LOG_PATH = STATE_DIR / "events.log"
SETTINGS_PATH = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "lag-monitor" / "settings.json"
ICON_DIR = Path(os.environ.get("XDG_RUNTIME_DIR") or STATE_DIR) / "lag-monitor-icons"
AUTOSTART_PATH = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "autostart" / "lag-monitor.desktop"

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
STATUS_COLOR = {"ok": "#19d3f0", "info": "#5a8cff", "warn": "#ffb020", "bad": "#ff2d4b"}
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
    "swap": "Swap",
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


def load_settings():
    try:
        data = json.loads(SETTINGS_PATH.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(settings):
    try:
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_PATH.write_text(json.dumps(settings, indent=2) + "\n")
    except OSError:
        pass


def autostart_enabled():
    """True if the desktop will start Lag Monitor at login (Startup Applications can switch the entry off)."""
    text = read_text(AUTOSTART_PATH) or ""
    return "[Desktop Entry]" in text and not re.search(r"^(X-GNOME-Autostart-enabled=false|Hidden=true)\s*$", text, re.M)


def set_autostart(on):
    """Add or remove the login entry that starts Lag Monitor hidden in the tray."""
    if not on:
        AUTOSTART_PATH.unlink(missing_ok=True)
        return
    script = str(Path(__file__).resolve())
    for ch in '\\"`$':  # escaping inside a quoted desktop-entry Exec argument
        script = script.replace(ch, "\\" + ch)
    AUTOSTART_PATH.parent.mkdir(parents=True, exist_ok=True)
    AUTOSTART_PATH.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={APP_NAME}\n"
        "Comment=Starts Lag Monitor in the tray to watch why the PC lags\n"
        f'Exec="{script}" --tray\n'
        "Icon=utilities-system-monitor\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
        "X-GNOME-Autostart-Delay=5\n"
    )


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
        self.usb_events = deque()  # (ts, port, type, text, device name known then)
        self.usb_names = {}
        self.kernel_history = threading.Event()  # set once the kernel log of the history window has been read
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
        self.swap_clear = None  # (start, end or None) of a swap clear started from the window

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
            s.kernel_history.set()
            return
        self.read_history()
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
                    continue  # already read from the history, or before a restart
                self.take(ts, m[2])
            proc.wait()
            if not got:
                s.sources["Kernel log"] = "not readable: add your user to the 'adm' or 'systemd-journal' group"
                return
            time.sleep(5)

    def read_history(self):
        """Kernel lines from the whole history window, earlier boots included. `journalctl -f` only replays the
        last 10 lines, so without this a --report run saw no USB drops or kernel errors from before it started."""
        s = self.store
        try:
            proc = spawn(["journalctl", "_TRANSPORT=kernel", "--since", f"@{int(s.since)}",
                          "-q", "--no-pager", "-o", "short-unix"])
            for line in proc.stdout:
                m = RE_JOURNAL.match(line.rstrip("\n"))
                if m:
                    s.sources["Kernel log"] = "ok"
                    self.take(float(m[1]), m[2])
            proc.wait()
        except OSError:
            pass
        finally:
            s.kernel_history.set()

    def take(self, ts, msg):
        self.last_ts = max(self.last_ts, ts)
        try:
            self.handle(ts, msg)
        except Exception:
            traceback.print_exc()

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
                s.usb_events.append((ts, port, kind, text, s.usb_names.get(port)))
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


def cpu_topology():
    """Logical CPUs grouped by physical core, in core order: [[0, 8], [1, 9], ...]."""
    groups = {}
    for d in Path("/sys/devices/system/cpu").glob("cpu[0-9]*"):
        n = int(d.name[3:])
        pkg = (read_text(d / "topology/physical_package_id") or "0").strip()
        core = (read_text(d / "topology/core_id") or "").strip()
        groups.setdefault((pkg, core) if core else ("cpu", str(n)), []).append(n)
    return sorted((sorted(g) for g in groups.values()), key=lambda g: g[0])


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
        stat = (read_text("/proc/stat") or "cpu 0").splitlines()
        cpu = [int(x) for x in stat[0].split()[1:]]
        cores = {}
        for line in stat[1:]:
            if not line.startswith("cpu"):
                break
            name, *vals = line.split()
            cores[int(name[3:])] = [int(x) for x in vals]
        mem = read_kv("/proc/meminfo", 1024)
        vm = read_kv("/proc/vmstat")
        cur = {"mono": mono, "psi": psi, "cpu": cpu, "cores": cores, "vm": vm}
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
        smp["cores"] = {}
        for n, vals in cores.items():
            old = prev["cores"].get(n)
            if old:
                dd = [a - b for a, b in zip(vals, old)]
                tot = sum(dd[:8])
                smp["cores"][n] = 100 * (tot - dd[3] - dd[4]) / tot if tot > 0 else 0.0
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
            gpu = dict(s.gpu)
            if gpu and now - gpu.get("ts", 0) < 10:
                smp["gpu_util"], smp["gpu_temp"] = gpu.get("util"), gpu.get("temp")
            if smp["mem_total"] and smp["mem_avail"] is not None:
                smp["ram_used"] = 100 - 100 * smp["mem_avail"] / smp["mem_total"]
            if smp["swap_total"]:
                smp["swap_pct"] = 100 * smp["swap_used"] / smp["swap_total"]
            smp["stall_ms"] = 1000 * max(smp["sys_lag"], smp["scr_lag"] or 0.0)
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
        clear = store.swap_clear
    if clear and clear[0] - 2 <= t1 and (clear[1] is None or t0 <= clear[1] + 5):
        causes.append((97, "clearing swap (started from Lag Monitor)"))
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
    for ts, port, kind, text, _ in usb:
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
                f"Biggest apps: {top_ram}. If plenty of RAM is free, CLEAR SWAP in the window moves it back.",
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


def notification_cmd(title, body):
    """notify-send command for a pop-up that goes away by itself. Desktops keep "critical" notifications on screen
    until they're clicked (Cinnamon never expires them), so everything goes out as normal urgency; the pop-up then
    hides after the desktop's own duration and the notification stays in its notification list."""
    return ["notify-send", "-a", APP_NAME, "-i", "utilities-system-monitor", "-u", "normal", title, body]


def notify(store, iss):
    if not store.notify or not shutil.which("notify-send"):
        return
    clear = store.swap_clear
    if clear and (clear[1] is None or time.time() - clear[1] < 30) and iss.id in ("memory", "disk", "swap", "ram", "cpu"):
        return
    now = time.time()
    if now - store.notified.get(iss.id, 0) < NOTIFY_EVERY:
        return
    store.notified[iss.id] = now
    title = f"{APP_NAME}: {iss.title}" if iss.level != "bad" else f"✖ {APP_NAME}: {iss.title}"
    cmd = notification_cmd(title, iss.summary)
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


@dataclass
class Metric:
    """One gauge: what to print, where the bar is, its limits, 1-minute peak and history."""

    key: str
    label: str
    jp: str
    text: str
    sub: str
    level: str
    value: float | None = None
    scale: float = 100.0
    warn: float | None = None
    bad: float | None = None
    peak: float | None = None
    history: list | None = None  # one value per second, oldest first (last 60 s)
    events: list | None = None  # (ts, level) for event tiles (last 10 min)
    style: str = "bar"  # ring | bar | events | cores
    values: dict | None = None  # per CPU: now
    peaks: dict | None = None  # per CPU: highest in the last 10 s
    avgs: dict | None = None  # per CPU: average over the last minute


def series(samples, key):
    return [x.get(key) for x in samples]


def metrics(store):
    now = time.time()
    with store.lock:
        samples = list(store.samples)
        gpu = dict(store.gpu)
        hot = [t for dq in store.hotplugs.values() for t in dq if t >= now - 600]
        hot_min = max([sum(1 for t in dq if t >= now - 60) for dq in store.hotplugs.values()] or [0])
        usb = [(e[0], e[2]) for e in store.usb_events if e[0] >= now - 600]
    if not samples:
        return []
    recent, minute, last = samples[-10:], samples[-60:], samples[-1]
    out = []

    def add(**kw):
        out.append(Metric(**kw))

    # ring gauges
    cpu_wait = avg(recent, "cpu_wait") or 0
    temp = last.get("cpu_temp")
    add(key="cpu", label="CPU", jp="プロセッサ", text=f"{last['cpu']:.0f}%",
        sub=(f"{temp:.0f} °C · waited {cpu_wait:.1f}%" if temp is not None else f"waited {cpu_wait:.1f}%"),
        level=level_for(cpu_wait, *T["cpu_wait"]), value=last["cpu"], peak=peak(minute, "cpu"),
        history=series(minute, "cpu"), style="ring")
    now_cores = last.get("cores") or {}
    if now_cores:
        def per_cpu(window, fn):
            return {n: fn([(x.get("cores") or {}).get(n, 0.0) for x in window]) for n in now_cores}

        peaks = per_cpu(recent, max)
        avg10, avg60 = per_cpu(recent, lambda v: sum(v) / len(v)), per_cpu(minute, lambda v: sum(v) / len(v))
        busy, pegged = max(now_cores, key=now_cores.get), max(avg10, key=avg10.get)
        above = sum(1 for v in now_cores.values() if v >= 80)
        # one core pegged while the rest idle: something is limited by a single thread (typical game stutter)
        single = avg10[pegged] >= 90 and (avg(recent, "cpu") or 0) < 60
        add(key="cores", label="CORES", jp="コア", text=f"{now_cores[busy]:.0f}%",
            sub=(f"CPU {pegged} maxed for 10 s: an app is limited by one thread" if single
                 else f"busiest CPU {busy} · {above} of {len(now_cores)} above 80%"),
            level="warn" if single else "ok", value=now_cores[busy], values=now_cores, peaks=peaks, avgs=avg60,
            style="cores")
    gpu_ok = bool(gpu) and now - gpu.get("ts", 0) < 10
    throttling, vram_pct, gtemp = False, None, None
    if gpu_ok:
        util, gtemp = gpu.get("util") or 0, gpu.get("temp")
        used, tot = gpu.get("mem_used") or 0, gpu.get("mem_total") or 0
        vram_pct = 100 * used / tot if tot else None
        throttling = any(gpu.get(k) for k in ("hw_thermal", "sw_thermal", "hw_slowdown", "power_brake"))
        lvl = worst(level_for(gtemp, *T["gpu_temp"]), level_for(vram_pct, *T["vram"]), "bad" if throttling else "ok")
        add(key="gpu", label="GPU", jp="グラフィックス", text=f"{util:.0f}%",
            sub=f"VRAM {used / 1024:.1f} of {tot / 1024:.0f} GB" + (" · THROTTLING" if throttling else ""),
            level=lvl, value=util, peak=peak(minute, "gpu_util"), history=series(minute, "gpu_util"), style="ring")
    else:
        add(key="gpu", label="GPU", jp="グラフィックス", text="—", sub="no data (needs nvidia-smi)", level="ok", style="ring")
    total, avail = last.get("mem_total") or 1, last.get("mem_avail") or 0
    used_pct = 100 - 100 * avail / total
    add(key="ram", label="RAM", jp="メモリ", text=f"{used_pct:.0f}%", sub=f"{fmt_bytes(avail)} free of {fmt_bytes(total)}",
        level=level_for(used_pct, 100 - T["ram_free"][0], 100 - T["ram_free"][1]), value=used_pct,
        warn=100 - T["ram_free"][0], bad=100 - T["ram_free"][1], peak=peak(minute, "ram_used"),
        history=series(minute, "ram_used"), style="ring")
    if last.get("swap_total"):
        pct = 100 * last["swap_used"] / last["swap_total"]
        add(key="swap", label="SWAP", jp="スワップ", text=f"{pct:.0f}%",
            sub=f"{fmt_bytes(last['swap_used'])} of {fmt_bytes(last['swap_total'])}",
            level=level_for(pct, *T["swap_used"]), value=pct, warn=T["swap_used"][0], bad=T["swap_used"][1],
            peak=peak(minute, "swap_pct"), history=series(minute, "swap_pct"), style="ring")
    else:
        add(key="swap", label="SWAP", jp="スワップ", text="—", sub="no swap", level="ok", style="ring")

    # LED bar tiles
    add(key="cpu_wait", label="WAIT · CPU", jp="CPU待ち", text=f"{cpu_wait:.1f}%", sub="time spent waiting for a core",
        level=level_for(cpu_wait, *T["cpu_wait"]), value=cpu_wait, scale=60, warn=T["cpu_wait"][0], bad=T["cpu_wait"][1],
        peak=peak(minute, "cpu_wait"), history=series(minute, "cpu_wait"))
    mem_wait = avg(recent, "mem_wait") or 0
    add(key="mem_wait", label="WAIT · MEMORY", jp="メモリ待ち", text=f"{mem_wait:.1f}%", sub="waiting for RAM / swap",
        level=level_for(mem_wait, *T["mem_wait"]), value=mem_wait, scale=20, warn=T["mem_wait"][0], bad=T["mem_wait"][1],
        peak=peak(minute, "mem_wait"), history=series(minute, "mem_wait"))
    io_wait, io_full = avg(recent, "io_wait") or 0, avg(recent, "io_full") or 0
    add(key="io_full", label="WAIT · DISK", jp="ディスク待ち", text=f"{io_full:.1f}%",
        sub=f"all stuck · some {io_wait:.1f}%", level=level_for(io_full, *T["io_full"]), value=io_full, scale=30,
        warn=T["io_full"][0], bad=T["io_full"][1], peak=peak(minute, "io_full"), history=series(minute, "io_full"))
    swin, swout = avg(recent, "swpin") or 0, avg(recent, "swpout") or 0
    add(key="swpin", label="SWAP READS", jp="スワップ読込", text=f"{swin:.1f} MB/s", sub=f"writes {swout:.1f} MB/s",
        level=level_for(swin, *T["swap_in"]), value=swin, scale=40, warn=T["swap_in"][0], bad=T["swap_in"][1],
        peak=peak(minute, "swpin"), history=series(minute, "swpin"))
    add(key="cpu_temp", label="CPU TEMP", jp="CPU温度", text=f"{temp:.0f} °C" if temp is not None else "—",
        sub="slows down near 95 °C", level=level_for(temp, *T["cpu_temp"]), value=temp, scale=100,
        warn=T["cpu_temp"][0], bad=T["cpu_temp"][1], peak=peak(minute, "cpu_temp"), history=series(minute, "cpu_temp"))
    add(key="gpu_temp", label="GPU TEMP", jp="GPU温度", text=f"{gtemp:.0f} °C" if gtemp is not None else "—",
        sub="THROTTLING" if throttling else (f"VRAM {vram_pct:.0f}% full" if vram_pct is not None else "no data"),
        level=worst(level_for(gtemp, *T["gpu_temp"]), "bad" if throttling else "ok"), value=gtemp, scale=100,
        warn=T["gpu_temp"][0], bad=T["gpu_temp"][1], peak=peak(minute, "gpu_temp"), history=series(minute, "gpu_temp"))
    sys_lag = (peak(minute, "sys_lag") or 0) * 1000
    scr = peak(minute, "scr_lag")
    worst_ms = max(sys_lag, (scr or 0) * 1000)
    screen = "screen n/a" if scr is None else f"screen {scr * 1000:.0f} ms"
    add(key="freeze", label="WORST FREEZE", jp="フリーズ", text=f"{worst_ms:.0f} ms",
        sub=f"sys {sys_lag:.0f} · {screen}", level=level_for(worst_ms / 1000, *T["freeze"]),
        value=last.get("stall_ms") or 0, scale=1500, warn=T["freeze"][0] * 1000, bad=T["freeze"][1] * 1000,
        peak=worst_ms, history=series(minute, "stall_ms"))
    add(key="monitor", label="MONITOR", jp="モニター", text=f"{hot_min}/min", sub=f"{len(hot)} in the last 10 min",
        level=level_for(hot_min, *T["hotplug"]), value=hot_min, scale=30, warn=T["hotplug"][0], bad=T["hotplug"][1],
        events=[(t, "warn") for t in hot], style="events")
    disc, err = sum(1 for _, k in usb if k == "disconnect"), sum(1 for _, k in usb if k == "error")
    add(key="usb", label="USB", jp="USB", text=f"{disc} / {err}", sub="drops / errors in 10 min",
        level="bad" if err else level_for(disc, *T["usb_drop"]), value=disc + err, scale=6,
        warn=T["usb_drop"][0], bad=T["usb_drop"][1],
        events=[(t, {"error": "bad", "disconnect": "warn"}.get(k, "info")) for t, k in usb], style="events")
    return out


# ----------------------------------------------------------------------------- clearing swap

PKEXEC = "pkexec"
# runs as root: turn each swap area off (the kernel reads everything back into RAM) and on again, empty
SWAP_SCRIPT = """
rc=0
while [ $# -ge 2 ]; do
  if swapoff "$1"; then
    if [ "$2" -ge -1 ]; then swapon -p "$2" "$1" || rc=2; else swapon "$1" || rc=2; fi
  else
    rc=1
  fi
  shift 2
done
exit $rc
"""


def swap_devices():
    """Active swap areas as (path, priority), from /proc/swaps."""
    out = []
    for line in (read_text("/proc/swaps") or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 5 and parts[4].lstrip("-").isdigit():
            out.append((parts[0].replace("\\040", " "), int(parts[4])))
    return out


def swap_plan():
    """Whether swap can be emptied back into RAM now without running short of memory, with the numbers."""
    mem = read_kv("/proc/meminfo", 1024)
    total, avail = mem.get("MemTotal", 0), mem.get("MemAvailable", 0)
    used = mem.get("SwapTotal", 0) - mem.get("SwapFree", 0)
    cached, zpool, zstored = mem.get("SwapCached", 0), mem.get("Zswap", 0), mem.get("Zswapped", 0)
    # swap-cache pages are already in RAM, and zswap's compressed pool is freed as its pages are unpacked
    need = max(0, used - cached - zpool)
    margin = max(3 * GB // 2, total // 10)
    plan = {"used": used, "need": need, "avail": avail, "after": avail - need, "disk": max(0, used - cached - zstored),
            "devices": swap_devices(), "ok": False}
    if not plan["devices"]:
        plan["reason"] = "There is no swap turned on."
    elif used < 64 * MB:
        plan["reason"] = f"Swap is almost empty ({fmt_bytes(used)} used), nothing to clear."
    elif avail - need < margin:
        plan["reason"] = (f"Not enough free RAM: taking back {fmt_bytes(need)} would leave only "
                          f"{fmt_bytes(max(0, avail - need))} free. Close a big app first.")
    else:
        plan["ok"] = True
        plan["reason"] = f"Moves {fmt_bytes(need)} from swap back into RAM; {fmt_bytes(avail - need)} stays free."
    return plan


class SwapClearer:
    """Runs swapoff + swapon through pkexec (the desktop asks for the password) in a background thread."""

    def __init__(self, store):
        self.store = store
        self.running = False
        self.result = None  # (level, text) when the last run finished
        self.start_used = 0

    def start(self, plan):
        if self.running or not plan["ok"]:
            return False
        args = [PKEXEC, "/bin/sh", "-c", SWAP_SCRIPT, "sh"]
        for path, prio in plan["devices"]:
            args += [path, str(prio)]
        now = time.time()
        self.running, self.result, self.start_used = True, None, plan["used"]
        with self.store.lock:
            self.store.swap_clear = (now, None)
        self.store.add_event(Event(now, "swap", "info", f"Clearing swap: moving {fmt_bytes(plan['need'])} back into "
                                   f"RAM (reads about {fmt_bytes(plan['disk'])} from disk)"))
        threading.Thread(target=self.run, args=(args, now), daemon=True).start()
        return True

    def run(self, args, started):
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=1800)
            rc, err = proc.returncode, " ".join((proc.stderr or "").split())[:200]
        except FileNotFoundError:
            rc, err = 127, f"{PKEXEC} is not installed"
        except subprocess.TimeoutExpired:
            rc, err = 124, "it took longer than 30 minutes"
        now = time.time()
        mem = read_kv("/proc/meminfo", 1024)
        left = mem.get("SwapTotal", 0) - mem.get("SwapFree", 0)
        took = fmt_duration(now - started)
        if rc == 0:
            level, text = "info", f"Swap cleared in {took}: {fmt_bytes(self.start_used)} → {fmt_bytes(left)} in swap"
        elif rc == 126:
            level, text = "info", "Clearing swap cancelled (password dialog closed)"
        elif rc == 1:
            level, text = "warn", (f"Couldn't clear swap after {took}: swapoff stopped, probably because RAM ran "
                                   f"short. Swap is still on, nothing was lost. {err}")
        elif rc == 2:
            level, text = "bad", (f"Swap was emptied but could not be turned back on — run `sudo swapon -a` "
                                  f"or reboot. {err}")
        else:
            level, text = "warn", f"Couldn't clear swap (not authorized or failed, code {rc}). {err}"
        self.store.add_event(Event(now, "swap", level, text.strip()))
        with self.store.lock:
            self.store.swap_clear = (started, now) if rc != 126 else None
        self.result = (level, text.strip())
        self.running = False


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
    for m in metrics(store):
        mark = "" if m.level in ("ok", "info") else f"  {GLYPH[m.level]}"
        out.append(f"  {m.label:<14} {m.text:<10} {m.sub}{mark}")
        if m.values:
            out.append("  " + " " * 15 + "  ".join(f"{n}:{v:.0f}%" for n, v in sorted(m.values.items())))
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
    by_port = defaultdict(Counter)
    seen = defaultdict(dict)  # port -> device names it had, in order (ports get reused by other devices)
    for _, port, kind, _, name in usb:
        by_port[port][kind] += 1
        if name:
            seen[port][name] = None
    out += ["", f"USB (last {store.hours} h):"]
    if not usb:
        out.append("  no events")
    for port, c in sorted(by_port.items()):
        label = f"{' / '.join(seen[port])} (port {port})" if seen[port] else usb_label(store, port)
        counts = [f"{c[k]} {k}{'s' if c[k] > 1 else ''}" for k in ("disconnect", "error", "reset", "connect") if c[k]]
        out.append(f"  {label}: {', '.join(counts)}")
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


# ----------------------------------------------------------------------------- window themes

try:
    import cairo
except ImportError:
    cairo = None

# Each theme is a full look: colours (window, cards, headings, status, chart lines), fonts, the drawing style of the
# cards and the title block, and the GTK CSS colours. Original art only: no logos or names from films or comics.
THEMES = {
    "neo-red": {
        "label": "Neo-Tokyo 2019 (Akira)",
        "short": "NEO-TOKYO",
        "style": "hud",  # cut-corner cards with scanlines and a bright corner bracket
        "jp": True,  # small Japanese sub-labels next to the headings
        "tagline": "ラグ監視 // NEO-TOKYO 2019",
        "subs": {"cores": "カプセル隊", "tray": "ネオ東京"},
        "eggs": {"trail"},  # extra decoration drawn by this theme
        "quotes": [  # lines from its characters, shown in the header while all is well
            ('KANEDAAA!', 'Tetsuo'),
            ('TETSUOOO!', 'Kaneda'),
            ('Neo-Tokyo is about to E.X.P.L.O.D.E.', 'poster tagline'),
            ('Akira is waking up.', 'Neo-Tokyo rumour'),
        ],
        "words": {
            "ok_headline": "Neo-Tokyo is calm — system nominal",
            "warn_prefix": "Lagging",
            "bad_prefix": "Psychic surge",
            "clear_sub": "Nothing is slowing the PC down right now. Neo-Tokyo sleeps.",
            "since": "PROJECT No.28 · SINCE {}",
            "footer": "CAPSULE LINK OK · MONITOR LOAD {:.1f}% CPU",
        },
        "colors": {
            "bg": "#0b0608",  # window
            "panel": "#140a0e",  # cards
            "panel2": "#1d0c13",  # tooltips, hovered things
            "accent": "#e8132b",  # frames, headings, the title block
            "text": "#f2e9e4",
            "muted": "#a89a96",
            "dim": "#6b5d5a",
            "ink": "#000000",  # outlines and hard shadows (comic style)
            "trail": "#e8132b",  # light trail under the header
        },
        "rgba": {
            "peak": (1, 1, 1, 0.85),  # peak-hold marks
            "scan": (1, 1, 1, 0.018),  # scanlines on the cards
            "title": (1, 1, 1, 1),  # "LAG MONITOR" on the title block
            "title_shadow": None,
            "tagline": (0.1, 0.0, 0.02, 0.85),
            "block_scan": (0, 0, 0, 0.12),  # scanlines over the title block
        },
        "status": {"ok": "#19d3f0", "info": "#5a8cff", "warn": "#ffb020", "bad": "#ff2d4b"},
        "series": ("#5a8cff", "#f0449a", "#7fb020"),  # CPU, memory, disk lines and top-app bars
        "fonts": {
            "title": "Noto Sans CJK JP, DejaVu Sans Condensed, Sans",
            "mono": "Cascadia Mono, Fira Code, Ubuntu Sans Mono, DejaVu Sans Mono, Monospace",
            "body": "Ubuntu Sans, Noto Sans, DejaVu Sans, Sans",
            "title_italic": False,
            "title_weight": None,  # None: as each heading asks; "normal" for fonts that are already black
        },
        "css": {
            "bg_image": "background-image: repeating-linear-gradient(to bottom, rgba(255,255,255,0.016) 0px, "
                        "rgba(255,255,255,0.016) 1px,\n                                              transparent 1px, "
                        "transparent 3px);",
            "card": "#170a0f",
            "tree_bg": "#0f080b",
            "tree_fg": "#e9dfdb",
            "sel_fg": "#ffffff",
            "extra": "",
        },
    },
    "comic": {
        "label": "Mutant Academy (X-Men)",
        "short": "MUTANT",
        "style": "comic",  # square panels with black ink outlines, hard drop shadows and halftone dots
        "jp": False,
        "tagline": "CEREBRO WATCH // MUTANT ACADEMY",
        "subs": {
            "cpu": "POWER LEVEL", "gpu": "OPTIC BEAM", "ram": "MEMORY BANK", "swap": "BACKUP VAULT",
            "cpu_wait": "HOLDING CELL", "mem_wait": "RECALL", "io_full": "DISK DRAG", "swpin": "VAULT RAID",
            "cpu_temp": "HEAT INDEX", "gpu_temp": "HEAT INDEX", "freeze": "KRAKOOM!", "monitor": "CEREBRO SCAN",
            "usb": "MAGNETIC FIELD", "cores": "TEAM ROSTER", "tray": "CEREBRO", "timeline": "DANGER ROOM REPLAY · ",
            "problems": "SENTINEL WATCH", "top": "MOST WANTED", "log": "MISSION LOG",
        },
        "eggs": set(),
        "quotes": [  # lines from its characters, shown in the header while all is well
            ("I'm the best there is at what I do.", 'Wolverine'),
            ('To me, my X-Men!', 'Professor X'),
            ('Oh my stars and garters!', 'Beast'),
            ('Peace was never an option.', 'Magneto'),
            ('Magneto was right.', 'every X-Men fan'),
            ('Gambit never bets on a losing hand, mon ami.', 'Gambit'),
            ('X-Men, move out!', 'Cyclops'),
        ],
        "words": {
            "ok_headline": "All quiet at the academy — system nominal",
            "warn_prefix": "Lagging",
            "bad_prefix": "Sentinel alert",
            "clear_sub": "Nothing is slowing the PC down right now. Cerebro finds no threats.",
            "since": "ON PATROL SINCE {}",
            "footer": "CEREBRO ONLINE · MONITOR LOAD {:.1f}% CPU",
            "sfx": "KRAKOOM!",  # comic sound effect over the latest freeze on the timeline
        },
        "colors": {
            "bg": "#070d26",
            "panel": "#142a70",
            "panel2": "#1d3790",
            "accent": "#ffd21f",
            "text": "#fbf6e9",
            "muted": "#b7c3ea",
            "dim": "#7f8fc4",
            "ink": "#03050d",
            "trail": "#ffd21f",
        },
        "rgba": {
            "peak": (1, 1, 1, 0.95),
            "scan": (1, 1, 1, 0.07),  # halftone dots
            "title": (0.02, 0.04, 0.16, 1),
            "title_shadow": (0.2, 0.42, 0.95, 1),
            "tagline": (0.02, 0.04, 0.16, 0.9),
            "block_scan": (1, 1, 1, 0.22),  # halftone over the title block
        },
        "status": {"ok": "#ffd21f", "info": "#8fb8ff", "warn": "#ff7a1a", "bad": "#ff2a3d"},
        "series": ("#53d3ff", "#ff5ca8", "#8fe04a"),
        "fonts": {
            "title": "Impact, Anton, Arial Black, DejaVu Sans Condensed, Sans",
            "mono": "Cascadia Mono, Fira Code, Ubuntu Sans Mono, DejaVu Sans Mono, Monospace",
            "body": "Ubuntu Sans, Noto Sans, DejaVu Sans, Sans",
            "title_italic": True,
            "title_weight": "normal",
        },
        "css": {
            "bg_image": "background-image: radial-gradient(circle, rgba(255,255,255,0.05) 1px, transparent 1.6px);\n"
                        "  background-size: 7px 7px;",
            "card": "#11235e",
            "tree_bg": "#0a1438",
            "tree_fg": "#eef0fa",
            "sel_fg": "#fbf6e9",
            "extra": """
window.lm-window .lm-card { border: 2px solid #03050d; border-left-width: 6px; }
window.lm-window scrolledwindow { border: 1px solid #03050d; box-shadow: 0 0 0 1px #03050d; }
window.lm-window treeview.view header button { border-color: #03050d; }
window.lm-window button.lm-btn {
  background-color: #142a70; border: 2px solid #03050d; box-shadow: 3px 3px 0 #03050d; padding: 2px 14px;
}
window.lm-window button.lm-btn:hover { background-color: #1d3790; }
window.lm-window button.lm-btn-hot { background-color: #ffd21f; border-color: #03050d; }
window.lm-window button.lm-btn-hot label { color: #03050d; }
window.lm-window button.lm-btn:disabled { border-color: rgba(3, 5, 13, 0.6); box-shadow: none; }
window.lm-window button.lm-btn:active, window.lm-window button.lm-btn:checked { background-color: #ffd21f; }
window.lm-window button.lm-btn:active label, window.lm-window button.lm-btn:checked label { color: #03050d; }
messagedialog.lm-window .dialog-action-box button { border: 2px solid #03050d; }
messagedialog.lm-window .dialog-action-box button.lm-accent { background-color: #ffd21f; }
messagedialog.lm-window .dialog-action-box button.lm-accent label { color: #03050d; }
menu.lm-menu { border: 2px solid #03050d; }
menu.lm-menu menuitem:hover { background-color: #ffd21f; }
menu.lm-menu menuitem:hover label { color: #03050d; }
tooltip.background { border: 2px solid #03050d; }
""",
        },
    },
}
THEMES["fantastic"] = {
    "label": "Fantastic Four (retro-futurist)",
    "short": "FANTASTIC",
    "style": "retro",  # 1960s Space Age / Googie: rounded picture-tube cards, warm teal, cream and burnt orange
    "jp": False,
    "tagline": "BAXTER HQ // EARTH-828",
    "subs": {
        "cpu": "STRETCH LOAD", "gpu": "TORCH OUTPUT", "ram": "FORCE FIELD", "swap": "NEGATIVE ZONE",
        "cpu_wait": "WAITING ROOM", "mem_wait": "RECALL", "io_full": "DISK DRAG", "swpin": "ZONE RETURNS",
        "cpu_temp": "FLAME ON", "gpu_temp": "HOT STREAK", "freeze": "CLOBBER!", "monitor": "BAXTER SCAN",
        "usb": "PORTAL LINK", "cores": "THE FOUR", "tray": "BAXTER HQ", "timeline": "LAB REPLAY · ",
        "problems": "GALACTUS WATCH", "top": "MOST WANTED", "log": "MISSION LOG",
    },
    "words": {
        "ok_headline": "All quiet at Baxter HQ — system nominal",
        "warn_prefix": "Lagging",
        "bad_prefix": "Galactus alert",
        "clear_sub": "Nothing is slowing the PC down right now. No sign of Galactus.",
        "since": "ON DUTY SINCE {}",
        "footer": "H.E.R.B.I.E. ONLINE · MONITOR LOAD {:.1f}% CPU",
        "sfx": "CLOBBER!",
    },
    "eggs": set(),
    "quotes": [  # lines from its characters, shown in the header while all is well
        ("It's clobberin' time!", 'The Thing'),
        ("Whatta revoltin' development!", 'The Thing'),
        ('Flame on!', 'Human Torch'),
        ('Now you see me…', 'Invisible Woman'),
        ('Stretch your mind before your arms.', 'Mister Fantastic'),
    ],
    "colors": {
        "bg": "#0f2026",
        "panel": "#173540",
        "panel2": "#21454f",
        "accent": "#8cc8ec",  # the team's light blue: headings and frames
        "block": "#f3e7cf",  # cream title block
        "text": "#f6ecd9",
        "muted": "#b9cbc6",
        "dim": "#7f9893",
        "ink": "#091318",
        "trail": "#e8692c",  # burnt orange stripe
        "trail2": "#f2b441",  # mustard stripe
    },
    "rgba": {
        "peak": (1, 1, 1, 0.9),
        "scan": (0, 0, 0, 0.3),  # picture-tube vignette at the card edges
        "title": (0.11, 0.33, 0.5, 1),
        "title_shadow": None,
        "tagline": (0.78, 0.33, 0.1, 1),
        "block_scan": (0, 0, 0, 0),
    },
    "status": {"ok": "#7fe0c9", "info": "#a9c8ff", "warn": "#ffb347", "bad": "#ff4b3e"},
    "series": ("#8cc8ec", "#f78fb3", "#c9dc72"),
    "fonts": {
        "title": "URW Gothic, Century Gothic, Futura, Montserrat, DejaVu Sans, Sans",
        "mono": "Cascadia Mono, Fira Code, Ubuntu Sans Mono, DejaVu Sans Mono, Monospace",
        "body": "Ubuntu Sans, Noto Sans, DejaVu Sans, Sans",
        "title_italic": False,
        "title_weight": None,
    },
    "css": {
        "bg_image": "background-image: radial-gradient(ellipse at top, rgba(140,200,236,0.10), transparent 70%);",
        "card": "#173540",
        "tree_bg": "#122a32",
        "tree_fg": "#f1e8d6",
        "sel_fg": "#f6ecd9",
        "extra": """
window.lm-window .lm-card { border-radius: 12px; border: 1px solid rgba(140, 200, 236, 0.3); border-left-width: 4px; }
window.lm-window scrolledwindow { border-radius: 10px; border-color: rgba(140, 200, 236, 0.4); }
window.lm-window treeview.view header button { border-color: rgba(140, 200, 236, 0.3); }
window.lm-window button.lm-btn { border-radius: 16px; border: 1px solid #8cc8ec; background-color: #173540; padding: 3px 16px; }
window.lm-window button.lm-btn:hover { background-color: #21454f; }
window.lm-window button.lm-btn-hot { background-color: #e8692c; border-color: #e8692c; }
window.lm-window button.lm-btn:disabled { border-color: rgba(140, 200, 236, 0.3); }
window.lm-window button.lm-btn:active, window.lm-window button.lm-btn:checked { background-color: #8cc8ec; }
window.lm-window button.lm-btn:active label, window.lm-window button.lm-btn:checked label { color: #091318; }
messagedialog.lm-window .dialog-action-box button { border-radius: 14px; border-color: #8cc8ec; }
messagedialog.lm-window .dialog-action-box button.lm-accent { background-color: #e8692c; }
menu.lm-menu { border-radius: 10px; border-color: #8cc8ec; }
menu.lm-menu menuitem:hover { background-color: rgba(140, 200, 236, 0.35); }
tooltip.background { border-radius: 8px; border-color: #8cc8ec; }
""",
    },
}

THEMES["doom"] = {
    "label": "Doctor Doom (Latveria)",
    "short": "DOOM",
    "style": "iron",  # riveted gunmetal plates, an emerald cloak block, regal serif lettering
    "jp": False,
    "tagline": "LATVERIA // CASTLE DOOM",
    "subs": {
        "cpu": "DOOM'S WILL", "gpu": "MYSTIC ARTS", "ram": "ROYAL ARCHIVES", "swap": "TIME PLATFORM",
        "cpu_wait": "AUDIENCE QUEUE", "mem_wait": "RECALL", "io_full": "DUNGEON DRAG", "swpin": "TIME RETURNS",
        "cpu_temp": "FORGE HEAT", "gpu_temp": "FORGE HEAT", "freeze": "KNEEL!", "monitor": "SURVEILLANCE",
        "usb": "EMBASSY LINK", "cores": "DOOMBOTS", "tray": "LATVERIA", "timeline": "CHRONICLE · ",
        "problems": "THREATS TO DOOM", "top": "LOYAL SUBJECTS", "log": "ROYAL DECREES",
    },
    "words": {
        "ok_headline": "Latveria is at peace — system nominal",
        "warn_prefix": "Lagging",
        "bad_prefix": "Doom's wrath",
        "clear_sub": "Nothing is slowing the PC down right now. Doom permits it.",
        "since": "REIGNING SINCE {}",
        "footer": "DOOMBOT ONLINE · MONITOR LOAD {:.1f}% CPU",
        "sfx": "KNEEL!",
    },
    "quotes": [  # lines from its characters, shown in the header while all is well
        ("Doom bows to no one!", "Doctor Doom"),
        ("Kneel before Doom!", "Doctor Doom"),
        ("Doom has spoken.", "Doctor Doom"),
        ("RICHARDS!", "Doctor Doom"),
    ],
    "eggs": set(),
    "colors": {
        "bg": "#0b0f0d",
        "panel": "#1d2321",  # gunmetal
        "panel2": "#27302d",
        "accent": "#3ccf7a",  # emerald, the cloak
        "block": "#145a32",  # deep cloak green for the title block
        "text": "#e8ece6",
        "muted": "#a3aea7",
        "dim": "#6f7a73",
        "ink": "#050706",
        "trail": "#3ccf7a",
        "metal": "#8e9a94",  # rivets and plate edges
    },
    "rgba": {
        "peak": (1, 0.85, 0.35, 0.95),  # gold peak marks
        "scan": (1, 1, 1, 0.035),  # brushed-metal streaks
        "title": (0.85, 0.89, 0.86, 1),
        "title_shadow": (0.01, 0.02, 0.01, 1),
        "tagline": (0.78, 0.85, 0.8, 0.9),
        "block_scan": (0, 0, 0, 0.18),
    },
    "status": {"ok": "#b8d8e8", "info": "#9fb8d8", "warn": "#ffb020", "bad": "#ff3b3b"},  # ok is steel, not green
    "series": ("#7fb2ff", "#f07ab0", "#c9dc72"),
    "fonts": {
        "title": "URW Bookman, DejaVu Serif Condensed, Serif",
        "mono": "Cascadia Mono, Fira Code, Ubuntu Sans Mono, DejaVu Sans Mono, Monospace",
        "body": "Ubuntu Sans, Noto Sans, DejaVu Sans, Sans",
        "title_italic": False,
        "title_weight": None,
    },
    "css": {
        "bg_image": "background-image: linear-gradient(to bottom, rgba(60, 207, 122, 0.06), transparent 40%);",
        "card": "#1d2321",
        "tree_bg": "#151a18",
        "tree_fg": "#e3e8e2",
        "sel_fg": "#e8ece6",
        "extra": """
window.lm-window .lm-card { border: 1px solid #3a4440; border-left-width: 4px; }
window.lm-window scrolledwindow { border-color: #3a4440; }
window.lm-window button.lm-btn { background-color: #1d2321; border: 1px solid #8e9a94; }
window.lm-window button.lm-btn:hover { background-color: #27302d; }
window.lm-window button.lm-btn-hot { background-color: #145a32; border-color: #3ccf7a; }
window.lm-window button.lm-btn:active, window.lm-window button.lm-btn:checked { background-color: #3ccf7a; }
window.lm-window button.lm-btn:active label, window.lm-window button.lm-btn:checked label { color: #050706; }
messagedialog.lm-window .dialog-action-box button.lm-accent { background-color: #145a32; }
menu.lm-menu { border-color: #8e9a94; }
menu.lm-menu menuitem:hover { background-color: rgba(60, 207, 122, 0.35); }
tooltip.background { border-color: #8e9a94; }
""",
    },
}
THEMES["dune"] = {
    "label": "Arrakis (Dune)",
    "short": "ARRAKIS",
    "style": "dune",  # sandstone cards with dune ridges, a dusk sky with a low sun behind the title, wide lettering
    "jp": False,
    "tagline": "ARRAKIS // THE DEEP DESERT",
    "subs": {
        "cpu": "SPICE FLOW", "gpu": "HOLTZMAN FIELD", "ram": "WATER RESERVE", "swap": "SIETCH CACHE",
        "cpu_wait": "CARAVAN QUEUE", "mem_wait": "RECALL", "io_full": "SAND DRAG", "swpin": "CACHE RAIDS",
        "cpu_temp": "DESERT HEAT", "gpu_temp": "DESERT HEAT", "freeze": "WORMSIGN!", "monitor": "THOPTER SCAN",
        "usb": "STILLSUIT SEALS", "cores": "FEDAYKIN", "tray": "ARRAKIS", "timeline": "SAND MEMORY · ",
        "problems": "WORMSIGN WATCH", "top": "GREAT HOUSES", "log": "SIETCH RECORDS",
    },
    "words": {
        "ok_headline": "The desert is still — system nominal",
        "warn_prefix": "Lagging",
        "bad_prefix": "Wormsign",
        "clear_sub": "Nothing is slowing the PC down right now. Walk without rhythm.",
        "since": "ON ARRAKIS SINCE {}",
        "footer": "STILLSUIT SEALED · MONITOR LOAD {:.1f}% CPU",
        "sfx": "WORMSIGN!",
    },
    "quotes": [  # lines from its characters, shown in the header while all is well
        ("Fear is the mind-killer.", "Paul Atreides"),
        ("The spice must flow.", "Arrakis saying"),
        ("Desert power.", "Duke Leto"),
        ("May thy knife chip and shatter.", "Fremen saying"),
        ("Long live the fighters!", "the Fremen"),
    ],
    "eggs": set(),
    "colors": {
        "bg": "#140c07",  # night over the desert
        "panel": "#22160d",  # sandstone in shadow
        "panel2": "#2f1f12",
        "accent": "#e8862a",  # spice orange: headings and frames
        "block": "#3a1d0e",  # dusk sky behind the title
        "text": "#f1e3c6",  # sand
        "muted": "#bfa98a",
        "dim": "#7f6a52",
        "ink": "#0a0604",
        "trail": "#e8862a",  # horizon line
        "trail2": "#4fa3e0",  # Fremen blue
        "sun": "#f6b24a",
        "dune": "#c98a4b",  # lit dune ridges
    },
    "rgba": {
        "peak": (0.31, 0.64, 0.88, 0.95),  # Fremen-blue peak marks
        "scan": (0.79, 0.54, 0.29, 0.07),  # dune ridges at the bottom of the cards
        "title": (0.95, 0.89, 0.78, 1),
        "title_shadow": None,
        "tagline": (0.97, 0.7, 0.29, 0.95),
        "block_scan": (0, 0, 0, 0),
    },
    "status": {"ok": "#5cc2f2", "info": "#a9c3e0", "warn": "#f2c14a", "bad": "#ff4a36"},  # ok is Fremen blue
    "series": ("#5cc2f2", "#f07a9a", "#c9b86a"),
    "fonts": {
        "title": "Inter Display SemiBold, Noto Sans Display, DejaVu Sans, Sans",
        "mono": "Cascadia Mono, Fira Code, Ubuntu Sans Mono, DejaVu Sans Mono, Monospace",
        "body": "Ubuntu Sans, Noto Sans, DejaVu Sans, Sans",
        "title_italic": False,
        "title_weight": None,
    },
    "css": {
        "bg_image": "background-image: radial-gradient(ellipse at bottom right, rgba(232, 134, 42, 0.12), transparent 60%);",
        "card": "#22160d",
        "tree_bg": "#1a110a",
        "tree_fg": "#eee0c4",
        "sel_fg": "#f1e3c6",
        "extra": """
window.lm-window .lm-card { border-radius: 4px; border: 1px solid rgba(201, 138, 75, 0.28); border-left-width: 3px; }
window.lm-window scrolledwindow { border-radius: 4px; border-color: rgba(201, 138, 75, 0.35); }
window.lm-window treeview.view header button { border-color: rgba(201, 138, 75, 0.3); }
window.lm-window button.lm-btn { border-radius: 3px; background-color: #22160d; border: 1px solid rgba(232, 134, 42, 0.6); }
window.lm-window button.lm-btn:hover { background-color: #2f1f12; }
window.lm-window button.lm-btn-hot { background-color: #e8862a; border-color: #e8862a; }
window.lm-window button.lm-btn-hot label { color: #140c07; }
window.lm-window button.lm-btn:disabled { border-color: rgba(232, 134, 42, 0.25); }
window.lm-window button.lm-btn:active, window.lm-window button.lm-btn:checked { background-color: #4fa3e0; }
window.lm-window button.lm-btn:active label, window.lm-window button.lm-btn:checked label { color: #140c07; }
messagedialog.lm-window .dialog-action-box button.lm-accent { background-color: #e8862a; }
messagedialog.lm-window .dialog-action-box button.lm-accent label { color: #140c07; }
menu.lm-menu { border-color: rgba(232, 134, 42, 0.6); }
menu.lm-menu menuitem:hover { background-color: rgba(232, 134, 42, 0.35); }
tooltip.background { border-color: rgba(232, 134, 42, 0.6); }
""",
    },
}
DEFAULT_THEME = "neo-red"

# The live theme. These are filled (in place) by apply_theme() and read at draw time.
THEME = {}
C = {}
RGBA = {}
SERIES = [("cpu_wait", "CPU", ""), ("mem_wait", "MEMORY", ""), ("io_wait", "DISK", "")]
TITLE_FONT = MONO_FONT = BODY_FONT = ""
PANEL_OPACITY = [1.0]  # lowered while a background picture is shown, so it shows through the cards


def apply_theme(key):
    """Switch the whole look; every widget picks it up on its next draw. Returns the key actually used."""
    global TITLE_FONT, MONO_FONT, BODY_FONT
    key = key if key in THEMES else DEFAULT_THEME
    t = THEMES[key]
    THEME.clear()
    THEME.update(t, key=key)
    C.clear()
    C.update(t["colors"])
    RGBA.clear()
    RGBA.update(t["rgba"])
    STATUS_COLOR.update(t["status"])
    SERIES[:] = [(k, label, color) for (k, label, _), color in zip(SERIES, t["series"])]
    TITLE_FONT, MONO_FONT, BODY_FONT = t["fonts"]["title"], t["fonts"]["mono"], t["fonts"]["body"]
    return key


def jp(text, key=None):
    """The small sub-label next to a heading: the theme's own for this key, else the Japanese one if the theme has them."""
    subs = THEME.get("subs", {})
    if key in subs:
        return subs[key]
    return text if THEME.get("jp") else ""


apply_theme(DEFAULT_THEME)


def hex_rgb(h):
    return tuple(int(h[i : i + 2], 16) / 255 for i in (1, 3, 5))


def rgba(h, a=1.0):
    return (*hex_rgb(h), a)


def esc(text):
    return GLib.markup_escape_text(text)


def glyph_markup(level):
    return f'<span foreground="{STATUS_COLOR[level]}">{GLYPH[level]}</span>'


def font(family, px, weight=None):
    desc = Pango.FontDescription()
    desc.set_family(family)
    desc.set_absolute_size(px * Pango.SCALE)
    if weight is not None:
        desc.set_weight(weight)
    if family == TITLE_FONT and THEME["fonts"]["title_italic"]:
        desc.set_style(Pango.Style.ITALIC)
    if family == TITLE_FONT and THEME["fonts"]["title_weight"] and weight is not None:
        desc.set_weight(Pango.Weight.NORMAL)
    return desc


def spaced(text, color, spacing=1.5):
    """Letter-spaced uppercase markup, the HUD label style."""
    # no-break spaces: with letter spacing, some fonts (Impact) otherwise wrap a label at its space
    return f'<span letter_spacing="{int(spacing * 1024)}" foreground="{color}">{esc(text).replace(" ", "\u00a0")}</span>'


def zone(m, pos):
    """Colour zone of a position on a gauge: its own thresholds, else the metric's level."""
    if m.bad is not None and pos >= m.bad:
        return "bad"
    if m.warn is not None and pos >= m.warn:
        return "warn"
    if m.warn is None and m.level in ("warn", "bad"):
        return m.level
    return "ok"


def level_color(level):
    return STATUS_COLOR[level] if level in ("warn", "bad") else C["text"]


def draw_text(cr, widget, x, y, text, desc, color, align="left", width=None, markup=False):
    layout = widget.create_pango_layout(None)
    layout.set_font_description(desc)
    if markup:
        layout.set_markup(text, -1)
    else:
        layout.set_text(text, -1)
    if width is not None:
        layout.set_width(int(max(1, width) * Pango.SCALE))
        layout.set_ellipsize(Pango.EllipsizeMode.END)
        if align == "right":
            layout.set_alignment(Pango.Alignment.RIGHT)
            x -= width
        elif align == "center":
            layout.set_alignment(Pango.Alignment.CENTER)
            x -= width / 2
    w, h = layout.get_pixel_size()
    if width is None:
        x = x - w if align == "right" else x - w / 2 if align == "center" else x
    cr.set_source_rgba(*color)
    cr.move_to(x, y)
    PangoCairo.show_layout(cr, layout)
    return w, h


def panel(cr, w, h, cut=10, accent=True):
    """A card in the theme's style."""
    if THEME["style"] == "comic":
        comic_panel(cr, w, h, accent)
    elif THEME["style"] == "retro":
        retro_panel(cr, w, h, accent)
    elif THEME["style"] == "iron":
        iron_panel(cr, w, h, accent)
    elif THEME["style"] == "dune":
        dune_panel(cr, w, h, accent)
    else:
        hud_panel(cr, w, h, cut, accent)


def rivet(cr, x, y, r=2.2):
    cr.arc(x + 0.6, y + 0.8, r, 0, 2 * math.pi)  # shadow
    cr.set_source_rgba(0, 0, 0, 0.6)
    cr.fill()
    cr.arc(x, y, r, 0, 2 * math.pi)
    cr.set_source_rgba(*rgba(C["metal"]))
    cr.fill()
    cr.arc(x - r * 0.35, y - r * 0.35, r * 0.4, 0, 2 * math.pi)
    cr.set_source_rgba(1, 1, 1, 0.6)
    cr.fill()


def iron_plate(cr, w, h, c=6):
    cr.new_path()
    cr.move_to(c, 0.5)
    cr.line_to(w - c, 0.5)
    cr.line_to(w - 0.5, c)
    cr.line_to(w - 0.5, h - c)
    cr.line_to(w - c, h - 0.5)
    cr.line_to(c, h - 0.5)
    cr.line_to(0.5, h - c)
    cr.line_to(0.5, c)
    cr.close_path()


def iron_panel(cr, w, h, accent=True):
    """A gunmetal plate: chamfered corners, brushed streaks, a bevelled edge, rivets at the bottom corners."""
    iron_plate(cr, w, h)
    if cairo:
        grad = cairo.LinearGradient(0, 0, 0, h)
        grad.add_color_stop_rgba(0, *rgba(C["panel2"], PANEL_OPACITY[0]))
        grad.add_color_stop_rgba(1, *rgba(C["panel"], PANEL_OPACITY[0]))
        cr.set_source(grad)
    else:
        cr.set_source_rgba(*rgba(C["panel"], PANEL_OPACITY[0]))
    cr.fill_preserve()
    cr.save()
    cr.clip()
    cr.set_source_rgba(*RGBA["scan"])
    for i, y in enumerate(range(2, int(h), 4)):  # brushed metal: uneven hairlines
        x0 = (i * 37) % 23
        cr.rectangle(x0, y, w - x0 - (i * 13) % 31, 0.6)
    cr.fill()
    cr.restore()
    iron_plate(cr, w, h)
    cr.set_line_width(1.2)
    cr.set_source_rgba(*rgba(C["metal"], 0.45))
    cr.stroke()
    cr.set_source_rgba(1, 1, 1, 0.08)  # top bevel highlight
    cr.rectangle(6, 1.5, w - 12, 1)
    cr.fill()
    if accent:
        cr.set_source_rgba(*rgba(C["accent"], 0.9))  # emerald seal on the top edge
        cr.rectangle(14, 0, 26, 2.5)
        cr.fill()
    for x in (6, w - 6):
        rivet(cr, x, h - 6)


def rounded(cr, x, y, w, h, r):
    cr.new_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
    cr.close_path()


def retro_panel(cr, w, h, accent=True):
    """A 1960s picture-tube card: rounded corners, a soft dark vignette at the edges, a thin light-blue rim."""
    rounded(cr, 1, 1, w - 2, h - 2, 14)
    cr.set_source_rgba(*rgba(C["panel"], PANEL_OPACITY[0]))
    cr.fill_preserve()
    if cairo:
        cr.save()
        cr.clip_preserve()
        grad = cairo.RadialGradient(w / 2, h / 2, min(w, h) * 0.35, w / 2, h / 2, max(w, h) * 0.75)
        grad.add_color_stop_rgba(0, *RGBA["scan"][:3], 0)
        grad.add_color_stop_rgba(1, *RGBA["scan"])
        cr.set_source(grad)
        cr.fill_preserve()
        cr.restore()
    cr.set_line_width(1.5)
    cr.set_source_rgba(*rgba(C["accent"], 0.45))
    cr.stroke()
    if accent:  # a short burnt-orange stripe over a mustard one on the top edge
        for i, key in enumerate(("trail", "trail2")):
            rounded(cr, 18 + i * 4, 0.5 + i * 3, 30 - i * 4, 2.6, 1.3)
            cr.set_source_rgba(*rgba(C[key]))
            cr.fill()


def dune_ridge(cr, x0, x1, base, amp, phase, waves=1.6):
    """A dune skyline from x0 to x1: a long soft swell with a sharper crest, closed down to y=base."""
    width = max(1.0, x1 - x0)
    cr.move_to(x0, base)
    steps = max(8, int(width / 6))
    for i in range(steps + 1):
        t = i / steps
        a = (t * waves + phase) * 2 * math.pi
        y = base - amp * (0.55 + 0.45 * math.sin(a)) * (0.75 + 0.25 * math.sin(a * 0.37 + 1.3)) ** 2
        cr.line_to(x0 + t * width, y)
    cr.line_to(x1, base)
    cr.close_path()


def dune_panel(cr, w, h, accent=True):
    """A sandstone card: a soft vertical fade, low dune ridges along the bottom, a thin sand rim, a spice tab."""
    rounded(cr, 0.5, 0.5, w - 1, h - 1, 4)
    if cairo:
        grad = cairo.LinearGradient(0, 0, 0, h)
        grad.add_color_stop_rgba(0, *rgba(C["panel2"], PANEL_OPACITY[0]))
        grad.add_color_stop_rgba(1, *rgba(C["panel"], PANEL_OPACITY[0]))
        cr.set_source(grad)
    else:
        cr.set_source_rgba(*rgba(C["panel"], PANEL_OPACITY[0]))
    cr.fill_preserve()
    cr.save()
    cr.clip()
    ridge = min(28.0, h * 0.22)
    for i, (amp, phase) in enumerate(((ridge, 0.15), (ridge * 0.6, 0.6))):  # far and near ridges
        dune_ridge(cr, 0, w, h + 1, amp, phase + (w % 97) / 97, waves=1.1 + i * 0.5)
        cr.set_source_rgba(*RGBA["scan"])
        cr.fill()
    cr.restore()
    rounded(cr, 0.5, 0.5, w - 1, h - 1, 4)
    cr.set_line_width(1)
    cr.set_source_rgba(*rgba(C["dune"], 0.28))
    cr.stroke()
    if accent:  # a spice-orange tab on the top edge with a small blue sun beside it
        cr.set_source_rgba(*rgba(C["accent"], 0.95))
        cr.rectangle(14, 0, 28, 2)
        cr.fill()
        cr.arc(48, 1.5, 1.6, 0, 2 * math.pi)
        cr.set_source_rgba(*rgba(C["trail2"], 0.9))
        cr.fill()


def starburst(cr, cx, cy, r, color):
    """Googie starburst: thin spikes of two lengths around a small dot."""
    cr.set_source_rgba(*color)
    cr.set_line_cap(1)
    for i in range(12):
        a = math.pi * 2 * i / 12
        k = 1.0 if i % 2 == 0 else 0.55
        cr.move_to(cx + r * 0.18 * math.cos(a), cy + r * 0.18 * math.sin(a))
        cr.line_to(cx + r * k * math.cos(a), cy + r * k * math.sin(a))
        cr.set_line_width(1.6 if i % 2 == 0 else 1.1)
        cr.stroke()
    cr.arc(cx, cy, r * 0.16, 0, 2 * math.pi)
    cr.fill()
    cr.set_line_cap(0)


def halftone(cr, x, y, w, h, color, step=6, corner="right"):
    """Comic halftone: a dot grid whose dots shrink away from one corner."""
    cr.set_source_rgba(*color)
    span = math.hypot(w, h) or 1
    for j in range(int(h // step) + 1):
        for i in range(int(w // step) + 1):
            px, py = x + i * step + (step / 2 if j % 2 else 0), y + j * step
            d = math.hypot((x + w - px) if corner == "right" else (px - x), py - y) / span
            r = step * 0.42 * (1 - d * 1.6)
            if r > 0.35:
                cr.arc(px, py, r, 0, 2 * math.pi)
                cr.new_sub_path()
    cr.fill()


def comic_panel(cr, w, h, accent=True):
    """A comic-book panel: black ink outline, hard drop shadow, halftone in the top-right corner, a yellow tab."""
    sh = 4
    w, h = w - sh, h - sh
    cr.set_source_rgba(*rgba(C["ink"], 0.95 * PANEL_OPACITY[0]))
    cr.rectangle(sh, sh, w, h)
    cr.fill()
    cr.set_source_rgba(*rgba(C["panel"], PANEL_OPACITY[0]))
    cr.rectangle(0, 0, w, h)
    cr.fill()
    cr.save()
    cr.rectangle(0, 0, w, h)
    cr.clip()
    halftone(cr, w * 0.45, 0, w * 0.55, min(h, 70), RGBA["scan"])
    cr.restore()
    cr.set_line_width(2.5)
    cr.set_source_rgba(*rgba(C["ink"]))
    cr.rectangle(1.25, 1.25, w - 2.5, h - 2.5)
    cr.stroke()
    if accent:
        cr.set_source_rgba(*rgba(C["accent"]))
        cr.rectangle(2.5, 2.5, 34, 3)
        cr.fill()


def hud_panel(cr, w, h, cut=10, accent=True):
    """A card with two cut corners, faint scanlines and a bright corner bracket."""

    def path():
        cr.new_path()
        cr.move_to(cut + 0.5, 0.5)
        cr.line_to(w - 0.5, 0.5)
        cr.line_to(w - 0.5, h - cut - 0.5)
        cr.line_to(w - cut - 0.5, h - 0.5)
        cr.line_to(0.5, h - 0.5)
        cr.line_to(0.5, cut + 0.5)
        cr.close_path()

    path()
    cr.set_source_rgba(*rgba(C["panel"], 0.96 * PANEL_OPACITY[0]))
    cr.fill_preserve()
    cr.save()
    cr.clip()
    cr.set_source_rgba(*RGBA["scan"])
    for y in range(1, int(h), 3):
        cr.rectangle(0, y, w, 1)
    cr.fill()
    cr.restore()
    path()
    cr.set_line_width(1)
    cr.set_source_rgba(*rgba(C["accent"], 0.32))
    cr.stroke()
    if accent:
        cr.set_line_width(2)
        cr.set_source_rgba(*rgba(C["accent"], 0.95))
        cr.move_to(1, cut + 10)
        cr.line_to(1, cut)
        cr.line_to(cut, 1)
        cr.line_to(cut + 14, 1)
        cr.stroke()


def sparkline(cr, x, y, w, h, values, scale, color, warn=None):
    """Last 60 seconds, newest on the right, on the gauge's own fixed scale."""
    if warn is not None and 0 < warn < scale:
        yy = round(y + h - warn / scale * h) + 0.5
        cr.set_dash([2, 3])
        cr.set_line_width(1)
        cr.set_source_rgba(*rgba(STATUS_COLOR["warn"], 0.45))
        cr.move_to(x, yy)
        cr.line_to(x + w, yy)
        cr.stroke()
        cr.set_dash([])
    values = values or []
    pts = [(i, v) for i, v in enumerate(values) if v is not None]
    if len(pts) < 2 or not scale:
        return

    def X(i):
        return x + w * (i + 60 - len(values)) / 59

    def Y(v):
        return y + h - max(0.0, min(v, scale)) / scale * h

    cr.move_to(X(pts[0][0]), y + h)
    for i, v in pts:
        cr.line_to(X(i), Y(v))
    cr.line_to(X(pts[-1][0]), y + h)
    cr.close_path()
    cr.set_source_rgba(*rgba(color, 0.16))
    cr.fill()
    cr.move_to(X(pts[0][0]), Y(pts[0][1]))
    for i, v in pts[1:]:
        cr.line_to(X(i), Y(v))
    cr.set_line_width(1.5)
    cr.set_line_join(1)
    cr.set_source_rgba(*rgba(color, 0.95))
    cr.stroke()


class RingGauge(Gtk.DrawingArea if Gtk else object):
    """Segmented 270° ring with peak hold, threshold ticks and a 60 s graph in the opening."""

    SEGMENTS = 40

    def __init__(self):
        super().__init__()
        self.metric = None
        self.set_size_request(166, 156)
        self.connect("draw", self.on_draw)

    def update(self, m):
        self.metric = m
        self.set_tooltip_text(f"{m.label}: {m.text} — {m.sub}")
        self.queue_draw()

    def on_draw(self, widget, cr):
        W, H = self.get_allocated_width(), self.get_allocated_height()
        panel(cr, W, H)
        m = self.metric
        if not m:
            return
        draw_text(cr, self, 12, 7, spaced(m.label, C["accent"]), font(TITLE_FONT, 12, Pango.Weight.HEAVY), (1, 1, 1, 1), markup=True)
        draw_text(cr, self, W - 10, 9, jp(m.jp, m.key), font(TITLE_FONT, 9), rgba(C["dim"]), align="right")
        r = min(W - 34, H - 56) / 2
        cx, cy = W / 2, 24 + r + 6
        n, start, sweep, gap = self.SEGMENTS, 135.0, 270.0, 1.6
        seg = sweep / n
        lit = round((m.value or 0) / m.scale * n) if m.value is not None else 0
        for i in range(n):
            a0, a1 = math.radians(start + i * seg), math.radians(start + (i + 1) * seg - gap)
            color = STATUS_COLOR[zone(m, (i + 0.5) / n * m.scale)]
            cr.new_path()
            cr.arc(cx, cy, r, a0, a1)
            if i < lit:
                cr.set_line_width(16)
                cr.set_source_rgba(*rgba(color, 0.12))
                cr.stroke_preserve()
                cr.set_line_width(9)
                cr.set_source_rgba(*rgba(color, 1))
                cr.stroke()
            else:
                cr.set_line_width(9)
                cr.set_source_rgba(*rgba(color, 0.11))
                cr.stroke()

        def tick(value, inner, outer, color, width):
            a = math.radians(start + min(max(value / m.scale, 0), 1) * sweep)
            cr.move_to(cx + inner * math.cos(a), cy + inner * math.sin(a))
            cr.line_to(cx + outer * math.cos(a), cy + outer * math.sin(a))
            cr.set_line_width(width)
            cr.set_source_rgba(*color)
            cr.stroke()

        for limit, lvl in ((m.warn, "warn"), (m.bad, "bad")):
            if limit is not None:
                tick(limit, r + 7, r + 12, rgba(STATUS_COLOR[lvl], 0.9), 2)
        if m.peak is not None:
            tick(m.peak, r - 7, r + 7, RGBA["peak"], 2)
        draw_text(cr, self, cx, cy - 22, m.text, font(MONO_FONT, 27, Pango.Weight.BOLD), rgba(level_color(m.level)), align="center")
        color = STATUS_COLOR[zone(m, m.value or 0)]
        sparkline(cr, cx - r * 0.62, cy + r * 0.32, r * 1.24, r * 0.42, m.history, m.scale, color)
        if "trail" in THEME["eggs"] and cairo:  # tail-light trail of a speeding bike along the bottom
            grad = cairo.LinearGradient(14, 0, W - 16, 0)
            grad.add_color_stop_rgba(0, *rgba(C["trail"], 0))
            grad.add_color_stop_rgba(1, *rgba(C["trail"], 0.75))
            cr.set_source(grad)
            cr.rectangle(14, H - 5, W - 30, 1.5)
            cr.fill()
        draw_text(cr, self, cx, H - 21, m.sub, font(BODY_FONT, 11), rgba(C["muted"]), align="center", width=W - 16)


def led_bar(cr, x, y, w, h, m):
    """LED segment bar: zones printed faintly, lit up to the value, peak segment held."""
    gap = 2
    n = max(8, int((w + gap) / 7))
    seg_w = (w - gap * (n - 1)) / n
    lit = round(min(m.value or 0, m.scale) / m.scale * n) if m.value else 0
    peak_i = min(n - 1, int((m.peak or 0) / m.scale * n)) if m.peak else None
    for i in range(n):
        color = STATUS_COLOR[zone(m, (i + 0.5) / n * m.scale)]
        sx = x + i * (seg_w + gap)
        if i < lit:
            cr.set_source_rgba(*rgba(color, 0.2))
            cr.rectangle(sx - 1, y - 2, seg_w + 2, h + 4)
            cr.fill()
            cr.set_source_rgba(*rgba(color, 1))
        elif i == peak_i:
            cr.set_source_rgba(*rgba(color, 0.75))
        else:
            cr.set_source_rgba(*rgba(color, 0.12))
        cr.rectangle(sx, y, seg_w, h)
        cr.fill()


class MetricTile(Gtk.DrawingArea if Gtk else object):
    """LED segment bar (zones printed faintly, lit up to the value, peak hold) plus a 60 s graph or event strip."""

    def __init__(self):
        super().__init__()
        self.metric = None
        self.set_size_request(222, 78)
        self.connect("draw", self.on_draw)

    def update(self, m):
        self.metric = m
        self.set_tooltip_text(f"{m.label}: {m.text} — {m.sub}")
        self.queue_draw()

    def on_draw(self, widget, cr):
        W, H = self.get_allocated_width(), self.get_allocated_height()
        panel(cr, W, H)
        m = self.metric
        if not m:
            return
        pad = 11
        lw, _ = draw_text(cr, self, pad, 5, spaced(m.label, C["accent"], 1.2), font(TITLE_FONT, 11, Pango.Weight.HEAVY),
                          (1, 1, 1, 1), markup=True)
        draw_text(cr, self, pad + lw + 8, 6, jp(m.jp, m.key), font(TITLE_FONT, 9), rgba(C["dim"]))
        if m.level in ("warn", "bad"):
            draw_text(cr, self, W - pad, 3, GLYPH[m.level], font(BODY_FONT, 13, Pango.Weight.BOLD),
                      rgba(STATUS_COLOR[m.level]), align="right")
        vw, _ = draw_text(cr, self, pad, 17, m.text, font(MONO_FONT, 20, Pango.Weight.BOLD), rgba(level_color(m.level)))
        draw_text(cr, self, W - pad, 24, m.sub, font(BODY_FONT, 10.5), rgba(C["muted"]), align="right",
                  width=W - 2 * pad - vw - 10)
        led_bar(cr, pad, 46, W - 2 * pad, 8, m)
        if m.style == "events":
            self.event_strip(cr, pad, 58, W - 2 * pad, H - 58 - 6, m.events or [])
        else:
            sparkline(cr, pad, 58, W - 2 * pad, H - 58 - 6, m.history, m.scale,
                      STATUS_COLOR[zone(m, m.value or 0)], warn=m.warn)

    def event_strip(self, cr, x, y, w, h, events):
        now = time.time()
        small = font(MONO_FONT, 8)
        lw, lh = draw_text(cr, self, x, y + h - 10, "−10m", small, rgba(C["dim"]))
        rw, _ = draw_text(cr, self, x + w, y + h - 10, "now", small, rgba(C["dim"]), align="right")
        x, w = x + lw + 6, w - lw - rw - 12
        cr.set_source_rgba(*rgba(C["dim"], 0.7))
        cr.rectangle(x, y + h - 1, w, 1)
        cr.fill()
        for ts, lvl in events:
            xx = x + (ts - (now - 600)) / 600 * w
            cr.set_source_rgba(*rgba(STATUS_COLOR[lvl], 0.9))
            cr.rectangle(xx - 1, y + 3, 2, h - 4)
            cr.fill()


class TopApps(Gtk.DrawingArea if Gtk else object):
    """htop-style per-app bars, coloured like the matching chart line (CPU / memory / disk)."""

    GROUPS = (("cpu", "CPU", "プロセッサ"), ("ram", "RAM", "メモリ"), ("io", "DISK", "ディスク"))  # coloured like SERIES

    def __init__(self):
        super().__init__()
        self.top, self.mem_total = {"cpu": [], "ram": [], "io": []}, 0
        self.set_size_request(-1, 238)
        self.connect("draw", self.on_draw)

    def update(self, top, mem_total):
        self.top, self.mem_total = top, mem_total
        self.queue_draw()

    def on_draw(self, widget, cr):
        W, H = self.get_allocated_width(), self.get_allocated_height()
        panel(cr, W, H)
        y, pad = 8, 12
        name_w, val_w = W * 0.36, 74
        for (key, title, sub), (_, _, color) in zip(self.GROUPS, SERIES):
            tw, _ = draw_text(cr, self, pad, y, spaced(title, C["accent"], 1.2), font(TITLE_FONT, 11, Pango.Weight.HEAVY),
                              (1, 1, 1, 1), markup=True)
            draw_text(cr, self, pad + tw + 8, y + 1, jp(sub), font(TITLE_FONT, 9), rgba(C["dim"]))
            y += 18
            items = self.top.get(key) or []
            if key == "cpu":
                items, scale, fmt = [i for i in items if i[1] >= 1], max([100] + [v for _, v in items]), lambda v: f"{v:.0f}%"
            elif key == "ram":
                items, scale, fmt = [i for i in items if i[1] >= 50 * MB], self.mem_total or 1, fmt_bytes
            else:
                items, scale, fmt = [i for i in items if i[1] >= 0.1 * MB], max([20 * MB] + [v for _, v in items]), \
                    lambda v: f"{v / MB:.1f} MB/s"
            if not items:
                draw_text(cr, self, pad, y, "— nothing notable", font(BODY_FONT, 11), rgba(C["dim"]))
                y += 17
            for name, v in items[:3]:
                draw_text(cr, self, pad, y, name, font(MONO_FONT, 11), rgba(C["text"]), width=name_w)
                bx, bw = pad + name_w + 8, W - 2 * pad - name_w - val_w - 16
                cr.set_source_rgba(*rgba(color, 0.14))
                cr.rectangle(bx, y + 5, bw, 6)
                cr.fill()
                cr.set_source_rgba(*rgba(color, 1))
                cr.rectangle(bx, y + 5, max(2, bw * min(v / scale, 1)), 6)
                cr.fill()
                draw_text(cr, self, W - pad, y, fmt(v), font(MONO_FONT, 11), rgba(C["muted"]), align="right")
                y += 17
            y += 7


class CoreBars(Gtk.DrawingArea if Gtk else object):
    """One LED column per logical CPU, paired by physical core, with its % on top and a 10 s peak hold."""

    WARN_AT = 90  # % where a column turns amber

    def __init__(self):
        super().__init__()
        self.metric = None
        self.groups = cpu_topology()
        self.hits = []  # (x0, x1, cpu, core, thread) from the last draw, for the tooltip
        self.set_size_request(-1, 112)
        self.set_has_tooltip(True)
        self.connect("draw", self.on_draw)
        self.connect("query-tooltip", self.on_tooltip)

    def update(self, m):
        self.metric = m
        self.queue_draw()

    def on_tooltip(self, _widget, x, _y, _keyboard, tooltip):
        m = self.metric
        if not m:
            return False
        for x0, x1, n, core, thread in self.hits:
            if x0 - 2 <= x <= x1 + 2:
                where = f"core {core}" + (f", thread {thread + 1}" if thread is not None else "")
                tooltip.set_text(f"CPU {n} ({where})\nnow {m.values.get(n, 0):.0f}%  ·  peak 10 s "
                                 f"{(m.peaks or {}).get(n, 0):.0f}%  ·  average 1 min {(m.avgs or {}).get(n, 0):.0f}%")
                return True
        tooltip.set_text("Usage of each CPU thread, paired by physical core. The white mark is the highest value "
                         "in the last 10 s. One column stuck at the top while the rest idle means an app (often a "
                         "game) is limited by a single thread.")
        return True

    def on_draw(self, widget, cr):
        W, H = self.get_allocated_width(), self.get_allocated_height()
        panel(cr, W, H)
        m = self.metric
        if not m or not m.values:
            return
        pad = 12
        lw, _ = draw_text(cr, self, pad, 6, spaced("CORES", C["accent"], 1.2), font(TITLE_FONT, 11, Pango.Weight.HEAVY),
                          (1, 1, 1, 1), markup=True)
        jw, _ = draw_text(cr, self, pad + lw + 8, 7, jp("コア", "cores"), font(TITLE_FONT, 9), rgba(C["dim"]))
        draw_text(cr, self, W - pad, 7, (GLYPH["warn"] + " " if m.level == "warn" else "") + m.sub,
                  font(BODY_FONT, 10.5), rgba(STATUS_COLOR["warn"] if m.level == "warn" else C["muted"]),
                  align="right", width=W - 2 * pad - lw - jw - 20)

        groups = [[n for n in g if n in m.values] for g in self.groups]
        groups = [g for g in groups if g]
        known = {n for g in groups for n in g}
        groups += [[n] for n in sorted(m.values) if n not in known]  # CPUs that came online later
        n_bars = sum(len(g) for g in groups)
        inner, outer = 2, 7
        bw = max(2.0, (W - 2 * pad - outer * (len(groups) - 1) - inner * (n_bars - len(groups))) / n_bars)
        top, bottom = 40, H - 17
        seg_gap = 2
        n_seg = max(5, int((bottom - top + seg_gap) / 5))
        seg_h = (bottom - top - seg_gap * (n_seg - 1)) / n_seg
        num_font, label_font = font(MONO_FONT, 9 if bw >= 20 else 8), font(MONO_FONT, 9)
        self.hits = []
        x = pad
        for core, group in enumerate(groups):
            gx0 = x
            for thread, n in enumerate(group):
                v = max(0.0, min(m.values.get(n, 0.0), 100.0))
                lit = round(v / 100 * n_seg)
                for i in range(n_seg):
                    color = STATUS_COLOR["warn" if (i + 0.5) / n_seg * 100 >= self.WARN_AT else "ok"]
                    y = bottom - (i + 1) * seg_h - i * seg_gap
                    if i < lit:
                        cr.set_source_rgba(*rgba(color, 0.18))
                        cr.rectangle(x - 1, y - 1, bw + 2, seg_h + 2)
                        cr.fill()
                        cr.set_source_rgba(*rgba(color, 1))
                    else:
                        cr.set_source_rgba(*rgba(color, 0.11))
                    cr.rectangle(x, y, bw, seg_h)
                    cr.fill()
                pk = (m.peaks or {}).get(n)
                if pk and pk > v + 1:
                    y = round(bottom - min(pk, 100) / 100 * (bottom - top)) + 0.5
                    cr.set_source_rgba(*RGBA["peak"])
                    cr.set_line_width(2)
                    cr.move_to(x, y)
                    cr.line_to(x + bw, y)
                    cr.stroke()
                if bw >= 11:
                    draw_text(cr, self, x + bw / 2, 24, f"{v:.0f}", num_font,
                              rgba(STATUS_COLOR["warn"] if v >= self.WARN_AT else C["muted"]), align="center")
                self.hits.append((x, x + bw, n, core, thread if len(group) > 1 else None))
                x += bw + inner
            x -= inner
            if x - gx0 >= 12 or core % 2 == 0:
                draw_text(cr, self, (gx0 + x) / 2, bottom + 2, f"C{core}" if x - gx0 >= 22 else str(core), label_font,
                          rgba(C["dim"]), align="center")
            x += outer


def tray_icon(level, lit, segments=8):
    """Panel icon: a small ring filled to the CPU load, coloured by the overall status. Cached as PNG files."""
    if cairo is None:
        return "utilities-system-monitor"
    path = ICON_DIR / f"{THEME['key']}-{level}-{lit}.png"
    if not path.exists():
        ICON_DIR.mkdir(parents=True, exist_ok=True)
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 64, 64)
        cr = cairo.Context(surf)
        color = STATUS_COLOR[level if level in ("warn", "bad") else "ok"]
        step = 270 / segments
        comic = THEME["style"] == "comic"
        if comic:  # black ink under the ring
            cr.arc(32, 33, 23, math.radians(133), math.radians(407))
            cr.set_line_width(17)
            cr.set_source_rgba(*rgba(C["ink"]))
            cr.stroke()
        for i in range(segments):
            cr.new_path()
            cr.arc(32, 33, 23, math.radians(135 + i * step), math.radians(135 + (i + 1) * step - 7))
            cr.set_line_width(12)
            cr.set_source_rgba(*(rgba(color) if i < lit else rgba(C["muted"], 0.45)))
            cr.stroke()
        cr.move_to(32, 22)  # diamond in the middle, in the accent colour: the app's mark
        cr.line_to(42, 32)
        cr.line_to(32, 42)
        cr.line_to(22, 32)
        cr.close_path()
        cr.set_source_rgba(*rgba(C["accent"]))
        if comic:
            cr.fill_preserve()
            cr.set_line_width(3)
            cr.set_source_rgba(*rgba(C["ink"]))
            cr.stroke()
        else:
            cr.fill()
        tmp = path.with_suffix(".tmp")
        surf.write_to_png(str(tmp))
        tmp.replace(path)
    return str(path)


class TrayPeek(Gtk.DrawingArea if Gtk else object):
    """The small live usage card shown when the tray icon is right-clicked."""

    ROWS = ("cpu", "gpu", "ram", "swap")

    def __init__(self):
        super().__init__()
        self.ms, self.level, self.headline, self.freeze = {}, "ok", "", ""
        self.set_size_request(320, 186)
        self.connect("draw", self.on_draw)

    def update(self, ms, level, headline, freeze):
        self.ms, self.level, self.headline, self.freeze = ms, level, headline, freeze
        if self.get_mapped():
            self.queue_draw()

    def on_draw(self, widget, cr):
        W, H = self.get_allocated_width(), self.get_allocated_height()
        panel(cr, W, H, cut=8)
        pad = 12
        tw, _ = draw_text(cr, self, pad, 6, spaced("LAG MONITOR", C["accent"], 1.5), font(TITLE_FONT, 11, Pango.Weight.HEAVY),
                          (1, 1, 1, 1), markup=True)
        draw_text(cr, self, pad + tw + 8, 7, jp("ラグ監視", "tray"), font(TITLE_FONT, 9), rgba(C["dim"]))
        draw_text(cr, self, W - pad, 7, datetime.now().strftime("%H:%M:%S"), font(MONO_FONT, 10), rgba(C["dim"]),
                  align="right")
        bad = self.level in ("warn", "bad")
        draw_text(cr, self, pad, 24, f"{GLYPH[self.level if bad else 'ok']}  {self.headline.upper()}",
                  font(TITLE_FONT, 13, Pango.Weight.HEAVY), rgba(STATUS_COLOR[self.level if bad else "ok"]),
                  width=W - 2 * pad)
        y = 52
        for key in self.ROWS:
            m = self.ms.get(key)
            if not m:
                continue
            draw_text(cr, self, pad, y - 5, spaced(m.label, C["accent"], 1.0), font(TITLE_FONT, 10, Pango.Weight.HEAVY),
                      (1, 1, 1, 1), markup=True)
            draw_text(cr, self, W - pad, y - 6, m.text, font(MONO_FONT, 12, Pango.Weight.BOLD),
                      rgba(level_color(m.level)), align="right")
            if m.value is not None:
                led_bar(cr, pad + 52, y, W - 2 * pad - 52 - 52, 7, m)
            y += 21
        cores = self.ms.get("cores")
        if cores and cores.values:
            draw_text(cr, self, pad, y - 3, spaced("CORES", C["accent"], 1.0), font(TITLE_FONT, 10, Pango.Weight.HEAVY),
                      (1, 1, 1, 1), markup=True)
            draw_text(cr, self, W - pad, y - 4, cores.text, font(MONO_FONT, 12, Pango.Weight.BOLD),
                      rgba(level_color(cores.level)), align="right")
            vals = [v for _, v in sorted(cores.values.items())]
            x0, w = pad + 52, W - 2 * pad - 52 - 52
            bw = (w - 2 * (len(vals) - 1)) / len(vals)
            for i, v in enumerate(vals):
                color = STATUS_COLOR["warn" if v >= CoreBars.WARN_AT else "ok"]
                cr.set_source_rgba(*rgba(color, 0.12))
                cr.rectangle(x0 + i * (bw + 2), y - 6, bw, 16)
                cr.fill()
                h = max(1.0, 16 * min(v, 100) / 100)
                cr.set_source_rgba(*rgba(color))
                cr.rectangle(x0 + i * (bw + 2), y + 10 - h, bw, h)
                cr.fill()
            y += 24
        draw_text(cr, self, pad, H - 21, self.freeze, font(BODY_FONT, 10.5), rgba(C["muted"]), width=W - 2 * pad)


class ThemeMenu:
    """Radio list of the themes, used under the window's THEME button and in the tray menu."""

    def __init__(self, window, menu=None):
        self.window = window
        self.syncing = False
        self.menu = menu or Gtk.Menu()
        self.menu.get_style_context().add_class("lm-menu")
        self.items, group = {}, None
        for key, theme in THEMES.items():
            item = Gtk.RadioMenuItem.new_with_label_from_widget(group, theme["label"])
            group = item
            item.connect("toggled", self.on_toggled, key)
            self.menu.append(item)
            self.items[key] = item
        self.menu.append(Gtk.SeparatorMenuItem())
        pick = Gtk.MenuItem(label="Background picture…")
        pick.set_tooltip_text("Show a picture from your computer behind this theme")
        pick.connect("activate", self.on_pick)
        self.menu.append(pick)
        self.remove_item = Gtk.MenuItem(label="Remove background picture")
        self.remove_item.connect("activate", lambda *_: self.window.set_background(None))
        self.menu.append(self.remove_item)
        self.menu.connect("show", lambda *_: self.sync())
        self.menu.show_all()
        self.sync()

    def on_pick(self, _item):
        dialog = Gtk.FileChooserDialog(title=f"Background picture for {THEME['label']}", transient_for=self.window,
                                       action=Gtk.FileChooserAction.OPEN)
        dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Use picture", Gtk.ResponseType.ACCEPT)
        images = Gtk.FileFilter()
        images.set_name("Pictures")
        images.add_pixbuf_formats()
        dialog.add_filter(images)
        pictures = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_PICTURES)
        if pictures:
            dialog.set_current_folder(pictures)
        response = dialog.run()
        path = dialog.get_filename()
        dialog.destroy()
        if response == Gtk.ResponseType.ACCEPT and path:
            self.window.set_background(path)

    def sync(self):
        self.syncing = True
        self.items.get(THEME["key"], self.items[DEFAULT_THEME]).set_active(True)
        self.syncing = False
        self.remove_item.set_sensitive(bool(self.window.background_path()))

    def on_toggled(self, item, key):
        if item.get_active() and not self.syncing and key != THEME["key"]:
            self.window.set_theme(key)


class Tray:
    """Icon next to the clock. Left click shows/hides the window; right click: live usage card and a small menu."""

    CLOSE_CHOICES = (("ask", "Ask me"), ("tray", "Keep running in the tray"), ("quit", "Quit Lag Monitor"))

    def __init__(self, window):
        self.window = window
        self.icon_key = None
        self.syncing = False
        self.icon = XApp.StatusIcon()
        self.icon.set_name("lag-monitor")
        self.icon.set_icon_name(tray_icon("ok", 0))
        self.icon.set_tooltip_text(APP_NAME)
        self.icon.connect("activate", self.on_activate)
        self.peek = TrayPeek()
        self.menu = self.build_menu()
        self.icon.set_secondary_menu(self.menu)
        self.icon.set_visible(True)

    def build_menu(self):
        menu = Gtk.Menu()
        menu.get_style_context().add_class("lm-menu")
        card = Gtk.MenuItem()
        card.add(self.peek)
        card.set_sensitive(False)  # just a display
        card.get_style_context().add_class("lm-card-item")
        menu.append(card)
        menu.append(Gtk.SeparatorMenuItem())
        self.show_item = Gtk.MenuItem(label="Open Lag Monitor")
        self.show_item.connect("activate", lambda *_: self.window.hide_to_tray() if self.window.get_visible()
                               else self.window.toggle_from_tray(force_show=True))
        menu.append(self.show_item)
        copy = Gtk.MenuItem(label="Copy report")
        copy.connect("activate", self.window.on_copy)
        menu.append(copy)
        close = Gtk.MenuItem(label="When the window is closed")
        sub = Gtk.Menu()
        sub.get_style_context().add_class("lm-menu")
        self.close_items, group = {}, None
        for value, label in self.CLOSE_CHOICES:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(group, label)
            group = item
            item.connect("toggled", self.on_close_choice, value)
            sub.append(item)
            self.close_items[value] = item
        close.set_submenu(sub)
        menu.append(close)
        theme = Gtk.MenuItem(label="Theme")
        self.theme_menu = ThemeMenu(self.window)
        theme.set_submenu(self.theme_menu.menu)
        menu.append(theme)
        self.login_item = Gtk.CheckMenuItem(label="Start at login, in the tray")
        self.login_item.connect("toggled", self.on_login_toggled)
        menu.append(self.login_item)
        menu.append(Gtk.SeparatorMenuItem())
        quit_item = Gtk.MenuItem(label="Quit Lag Monitor")
        quit_item.connect("activate", lambda *_: self.window.get_application().quit())
        menu.append(quit_item)
        menu.connect("show", self.on_menu_show)
        menu.show_all()
        self.sync_close_choice()
        return menu

    def on_menu_show(self, _menu):
        self.show_item.set_label("Hide window" if self.window.get_visible() else "Open Lag Monitor")
        self.syncing = True
        self.login_item.set_active(autostart_enabled())
        self.syncing = False
        self.peek.queue_draw()

    def on_login_toggled(self, item):
        if self.syncing:
            return
        try:
            set_autostart(item.get_active())
            self.window.say("Lag Monitor will start in the tray when you log in" if item.get_active()
                            else "Lag Monitor won't start at login anymore")
        except OSError as err:
            self.window.say(f"Couldn't change the login entry: {err}")

    def sync_close_choice(self):
        self.syncing = True
        self.close_items.get(self.window.settings.get("on_close", "ask"), self.close_items["ask"]).set_active(True)
        self.syncing = False

    def on_close_choice(self, item, value):
        if item.get_active() and not self.syncing:
            self.window.set_close_action(value)

    def theme_changed(self):
        self.theme_menu.sync()
        self.icon_key = None  # redraw the icon in the new colours on the next update
        self.peek.queue_draw()

    def on_activate(self, _icon, button, _time):
        if button == 1:
            self.window.toggle_from_tray()

    def update(self, ms, level, headline, freeze):
        cpu = ms.get("cpu")
        recent = [v for v in (cpu.history or [])[-5:] if v is not None] if cpu else []
        load = sum(recent) / len(recent) if recent else (cpu.value or 0 if cpu else 0)
        key = (level if level in ("warn", "bad") else "ok", min(8, round(load / 100 * 8)))
        if key != self.icon_key:
            self.icon_key = key
            self.icon.set_icon_name(tray_icon(*key))
        parts = [f"{ms[k].label} {ms[k].text}" for k in ("cpu", "gpu", "ram", "swap") if k in ms and ms[k].value is not None]
        self.icon.set_tooltip_text(f"{APP_NAME} — {headline}\n" + "  ·  ".join(parts))
        self.peek.update(ms, level, headline, freeze)


class HeaderBanner(Gtk.DrawingArea if Gtk else object):
    """Red title block, a light-trail line, the verdict, and a clock."""

    def __init__(self, started):
        super().__init__()
        self.started = started
        self.level, self.headline, self.sub, self.freeze = "ok", "", "", ""
        self.set_size_request(-1, 66)
        self.connect("draw", self.on_draw)

    def update(self, level, headline, sub, freeze):
        self.level, self.headline, self.sub, self.freeze = level, headline, sub, freeze
        self.set_tooltip_text("\n".join(x for x in (headline, sub, freeze) if x))
        self.queue_draw()

    def on_draw(self, widget, cr):
        W, H = self.get_allocated_width(), self.get_allocated_height()
        bw = 262
        if THEME["style"] == "comic":
            self.draw_comic_block(cr, W, H, bw)
        elif THEME["style"] == "retro":
            self.draw_retro_block(cr, W, H, bw)
        elif THEME["style"] == "iron":
            self.draw_iron_block(cr, W, H, bw)
        elif THEME["style"] == "dune":
            self.draw_dune_block(cr, W, H, bw)
        else:
            self.draw_hud_block(cr, W, H, bw)
        color = STATUS_COLOR[self.level] if self.level in ("warn", "bad") else STATUS_COLOR["ok"]
        alpha = 0.6 + 0.4 * abs(math.sin(time.time() * 3)) if self.level == "bad" else 1.0
        x0, right = bw + 6, 236 if THEME["style"] == "retro" else 190
        draw_text(cr, self, x0, 5, f"{GLYPH[self.level if self.level != 'info' else 'ok']}  {self.headline.upper()}",
                  font(TITLE_FONT, 19, Pango.Weight.HEAVY), rgba(color, alpha), width=W - x0 - right)
        draw_text(cr, self, x0, 32, self.sub, font(BODY_FONT, 12), rgba(C["text"], 0.85), width=W - x0 - right)
        draw_text(cr, self, x0, 48, self.freeze, font(BODY_FONT, 11), rgba(C["muted"]), width=W - x0 - right)
        draw_text(cr, self, W - 14, 6, datetime.now().strftime("%H:%M:%S"), font(MONO_FONT, 24, Pango.Weight.BOLD),
                  rgba(C["text"]), align="right")
        draw_text(cr, self, W - 14, 40, THEME["words"]["since"].format(fmt_clock(self.started)), font(MONO_FONT, 10), rgba(C["dim"]),
                  align="right")

    def title(self, cr, x, y, spacing):
        """"LAG MONITOR" in the title block, with the theme's offset shadow if it has one."""
        desc = font(TITLE_FONT, 25, Pango.Weight.HEAVY)
        plain = f'<span letter_spacing="{int(spacing * 1024)}">LAG\u00a0MONITOR</span>'
        if RGBA["title_shadow"]:
            draw_text(cr, self, x + 3, y + 3, plain, desc, RGBA["title_shadow"], markup=True)
            draw_text(cr, self, x, y, plain, desc, RGBA["title"], markup=True)
        elif THEME["style"] != "hud":
            draw_text(cr, self, x, y, plain, desc, RGBA["title"], markup=True)
        else:
            draw_text(cr, self, x, y, spaced("LAG MONITOR", "#ffffff", spacing), desc, RGBA["title"], markup=True)

    def draw_iron_block(self, cr, W, H, bw):
        """A riveted iron strip, with the title on a hanging emerald cloak banner and a green seam."""
        cr.save()
        iron_panel(cr, W, H, accent=False)
        cr.restore()
        for x in (6, W - 6):
            rivet(cr, x, 6)
        cr.new_path()  # the banner: straight top, pointed bottom edge
        cr.move_to(0, 0)
        cr.line_to(bw, 0)
        cr.line_to(bw - 16, H)
        cr.line_to(0, H)
        cr.close_path()
        if cairo:
            grad = cairo.LinearGradient(0, 0, bw, 0)
            grad.add_color_stop_rgba(0, *rgba(C["block"]))
            grad.add_color_stop_rgba(0.7, *rgba(C["block"]))
            grad.add_color_stop_rgba(1, *rgba(C["accent"], 0.85))
            cr.set_source(grad)
        else:
            cr.set_source_rgba(*rgba(C["block"]))
        cr.fill_preserve()
        cr.set_line_width(2)
        cr.set_source_rgba(*rgba(C["metal"], 0.8))
        cr.stroke()
        cr.set_source_rgba(*RGBA["block_scan"])  # cloth folds
        for x in range(18, bw - 20, 22):
            cr.rectangle(x, 0, 6, H)
        cr.fill()
        for x in (10, bw - 26):
            rivet(cr, x, 8)
        self.title(cr, 16, 6, 1.2)
        draw_text(cr, self, 18, 41, THEME["tagline"], font(TITLE_FONT, 11, Pango.Weight.BOLD), RGBA["tagline"])
        cr.set_source_rgba(*rgba(C["trail"], 0.9))  # emerald seam
        cr.rectangle(bw - 14, H - 4, W - bw + 14 - 8, 1.5)
        cr.fill()

    def draw_dune_block(self, cr, W, H, bw):
        """A dusk sky behind the title with a low sun sinking behind two dune ridges, then the desert at night."""
        rounded(cr, 0, 0, W, H, 4)
        cr.set_source_rgba(*rgba(C["panel"], PANEL_OPACITY[0]))
        cr.fill()
        cr.save()
        rounded(cr, 0, 0, W, H, 4)
        cr.clip()
        if cairo:  # the sky: dusk over the title fading into the night to the right
            sky = cairo.LinearGradient(0, 0, 0, H)
            sky.add_color_stop_rgba(0, *rgba(C["block"]))
            sky.add_color_stop_rgba(1, *rgba(C["accent"], 0.55))
            cr.set_source(sky)
            cr.rectangle(0, 0, bw + 60, H)
            cr.fill()
            fade = cairo.LinearGradient(bw - 40, 0, bw + 60, 0)
            fade.add_color_stop_rgba(0, *rgba(C["panel"], 0))
            fade.add_color_stop_rgba(1, *rgba(C["panel"], PANEL_OPACITY[0]))
            cr.set_source(fade)
            cr.rectangle(bw - 40, 0, 100, H)
            cr.fill()
            sx, sy, sr = bw - 56, H - 18, 14  # the sun, sinking behind the far ridge, with a glow
            glow = cairo.RadialGradient(sx, sy, sr * 0.6, sx, sy, sr * 3)
            glow.add_color_stop_rgba(0, *rgba(C["sun"], 0.45))
            glow.add_color_stop_rgba(1, *rgba(C["sun"], 0))
            cr.set_source(glow)
            cr.rectangle(0, 0, bw + 60, H)
            cr.fill()
            cr.arc(sx, sy, sr, 0, 2 * math.pi)
            cr.set_source_rgba(*rgba(C["sun"], 0.95))
            cr.fill()
        def far_crest():
            cr.move_to(0, H - 5)
            cr.curve_to(bw * 0.35, H - 3, bw * 0.6, H - 17, bw - 48, H - 17)
            cr.curve_to(bw - 24, H - 17, bw - 6, H - 6, bw + 22, H - 1)

        far_crest()  # far ridge in front of the sun
        cr.line_to(bw + 22, H + 1)
        cr.line_to(0, H + 1)
        cr.close_path()
        cr.set_source_rgba(*rgba(C["block"]))
        cr.fill()
        far_crest()  # its crest, lit by the sun
        cr.set_line_width(1.3)
        cr.set_source_rgba(*rgba(C["sun"], 0.75))
        cr.stroke()
        cr.move_to(0, H - 9)  # near ridge, in shadow
        cr.curve_to(bw * 0.14, H - 11, bw * 0.3, H - 4, bw * 0.52, H - 1)
        cr.line_to(bw * 0.52, H + 1)
        cr.line_to(0, H + 1)
        cr.close_path()
        cr.set_source_rgba(*rgba(C["ink"], 0.9))
        cr.fill()
        dune_ridge(cr, bw + 40, W, H + 1, 7, 0.2, waves=3.2)  # faint dunes under the status text
        cr.set_source_rgba(*RGBA["scan"])
        cr.fill()
        cr.restore()
        self.title(cr, 16, 4, 4)
        draw_text(cr, self, 18, 38, THEME["tagline"], font(TITLE_FONT, 10, Pango.Weight.BOLD), RGBA["tagline"])
        if cairo:  # the horizon: spice orange fading out to the right
            grad = cairo.LinearGradient(bw, 0, W, 0)
            grad.add_color_stop_rgba(0, *rgba(C["trail"], 0.9))
            grad.add_color_stop_rgba(1, *rgba(C["trail"], 0))
            cr.set_source(grad)
            cr.rectangle(bw, H - 2, W - bw - 4, 1.2)
            cr.fill()

    def draw_retro_block(self, cr, W, H, bw):
        """Rounded teal strip, a cream pill with the title, Space Age stripes and a Googie starburst."""
        rounded(cr, 0, 0, W, H, 16)
        cr.set_source_rgba(*rgba(C["panel"], PANEL_OPACITY[0]))
        cr.fill_preserve()
        cr.set_line_width(1.5)
        cr.set_source_rgba(*rgba(C["accent"], 0.45))
        cr.stroke()
        for i, key in enumerate(("trail", "trail2")):  # two stripes running out of the title pill
            cr.set_source_rgba(*rgba(C[key]))
            rounded(cr, bw - 30, 1.5 + i * 3.4, W - bw + 30 - 18, 2.2, 1.1)
            cr.fill()
        cr.new_path()  # the cream pill: square left, round right end
        cr.move_to(0, 16)
        cr.arc(16, 16, 16, math.pi, 1.5 * math.pi)
        cr.line_to(bw - H / 2, 0)
        cr.arc(bw - H / 2, H / 2, H / 2, -math.pi / 2, math.pi / 2)
        cr.line_to(16, H)
        cr.arc(16, H - 16, 16, math.pi / 2, math.pi)
        cr.close_path()
        cr.set_source_rgba(*rgba(C["block"]))
        cr.fill()
        self.title(cr, 18, 6, 1.5)
        draw_text(cr, self, 20, 40, THEME["tagline"], font(TITLE_FONT, 11, Pango.Weight.BOLD), RGBA["tagline"])
        starburst(cr, W - 212, 24, 16, rgba(C["trail2"], 0.9))

    def draw_hud_block(self, cr, W, H, bw):
        cr.set_source_rgba(*rgba(C["panel"], 0.96 * PANEL_OPACITY[0]))
        cr.rectangle(0, 0, W, H)
        cr.fill()
        cr.move_to(0, 0)
        cr.line_to(bw, 0)
        cr.line_to(bw - 24, H)
        cr.line_to(0, H)
        cr.close_path()
        cr.set_source_rgba(*rgba(C["accent"]))
        cr.fill()
        cr.set_source_rgba(*RGBA["block_scan"])  # scanlines over the title block
        for y in range(1, H, 3):
            cr.rectangle(0, y, bw, 1)
        cr.fill()
        self.title(cr, 16, 4, 2.5)
        draw_text(cr, self, 18, 40, THEME["tagline"], font(TITLE_FONT, 11, Pango.Weight.BOLD), RGBA["tagline"])
        if cairo:  # light trail along the bottom edge
            grad = cairo.LinearGradient(bw - 24, 0, W, 0)
            grad.add_color_stop_rgba(0, *rgba(C["trail"], 1))
            grad.add_color_stop_rgba(1, *rgba(C["trail"], 0))
            cr.set_source(grad)
            cr.rectangle(bw - 24, H - 3, W - bw + 24, 2)
            cr.fill()

    def draw_comic_block(self, cr, W, H, bw):
        """Blue strip with speed lines, a slanted caption block in black ink, an underline, and the theme's hidden details."""
        cr.set_source_rgba(*rgba(C["panel"], PANEL_OPACITY[0]))
        cr.rectangle(0, 0, W, H)
        cr.fill()
        cr.save()
        cr.rectangle(0, 0, W, H)
        cr.clip()
        cr.set_source_rgba(1, 1, 1, 0.045)  # speed lines fanning out to the right
        for i in range(14):
            y0 = H / 2 + (i - 6.5) * 2
            cr.move_to(bw, y0)
            cr.line_to(W, y0 + (i - 6.5) * 9)
            cr.line_to(W, y0 + (i - 6.5) * 9 + 4)
            cr.close_path()
        cr.fill()
        halftone(cr, W - 360, 0, 360, H, RGBA["scan"], step=6)
        cr.restore()
        cr.set_source_rgba(*rgba(C["ink"]))  # ink outline of the strip
        cr.set_line_width(3)
        cr.rectangle(1.5, 1.5, W - 3, H - 3)
        cr.stroke()

        def block():
            cr.new_path()
            cr.move_to(0, 0)
            cr.line_to(bw, 0)
            cr.line_to(bw - 24, H)
            cr.line_to(0, H)
            cr.close_path()

        cr.save()
        cr.translate(5, 0)  # hard shadow
        block()
        cr.set_source_rgba(*rgba(C["ink"]))
        cr.fill()
        cr.restore()
        block()
        cr.set_source_rgba(*rgba(C["accent"]))
        cr.fill_preserve()
        cr.save()
        cr.clip()
        halftone(cr, 0, 0, bw, H, RGBA["block_scan"], step=5, corner="left")
        cr.restore()
        block()
        cr.set_source_rgba(*rgba(C["ink"]))
        cr.set_line_width(3)
        cr.stroke()
        self.title(cr, 14, 2, 1.5)
        draw_text(cr, self, 16, 40, THEME["tagline"], font(TITLE_FONT, 12), RGBA["tagline"])
        cr.set_source_rgba(*rgba(C["trail"]))  # underline
        cr.rectangle(bw - 20, H - 5.5, W - bw + 20 - 3, 2.5)
        cr.fill()


class Timeline(Gtk.DrawingArea if Gtk else object):
    """Last 3 minutes: how much of the time programs waited, plus freeze / monitor / USB markers. Hover for values."""

    def __init__(self, store):
        super().__init__()
        self.store = store
        self.hover_x = None
        self.set_size_request(-1, 136)
        self.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.connect("draw", self.on_draw)
        self.connect("motion-notify-event", self.on_hover)
        self.connect("leave-notify-event", self.on_leave)

    def on_hover(self, _w, event):
        self.hover_x = event.x
        self.queue_draw()

    def on_leave(self, *_):
        self.hover_x = None
        self.queue_draw()

    def on_draw(self, widget, cr):
        s = self.store
        W, H = self.get_allocated_width(), self.get_allocated_height()
        panel(cr, W, H)
        small = font(MONO_FONT, 10)
        red = rgba(STATUS_COLOR["bad"])
        marker_names = {"F": "freeze", "M": "monitor", "U": "USB"}
        now = time.time()
        t0 = now - CHART_SECONDS
        with s.lock:
            samples = [x for x in s.samples if x["ts"] >= t0]
            marks = [(t, "M") for dq in s.hotplugs.values() for t in dq if t >= t0]
            marks += [(e[0], "U") for e in s.usb_events if e[0] >= t0]
            marks += [(f[0], "F") for f in s.freezes if f[0] >= t0]
            marks += [(p[1], "F") for p in s.pending_freezes]
        marks.sort()
        tw, _ = draw_text(cr, self, 12, 7, spaced("TIMELINE", C["accent"], 1.2), font(TITLE_FONT, 11, Pango.Weight.HEAVY),
                          (1, 1, 1, 1), markup=True)
        draw_text(cr, self, 12 + tw + 8, 8, jp("タイムライン · ", "timeline") + "% of the time programs had to wait", font(BODY_FONT, 10),
                  rgba(C["dim"]))
        x = W - 12
        for letter, name in reversed(list(marker_names.items())):
            w, _ = draw_text(cr, self, x, 8, name, small, rgba(C["muted"]), align="right")
            x -= w + 4
            w, _ = draw_text(cr, self, x, 8, letter, font(MONO_FONT, 10, Pango.Weight.BOLD),
                             red if letter == "F" else rgba(C["text"]), align="right")
            x -= w + 12
        for key, label, color in reversed(SERIES):
            w, _ = draw_text(cr, self, x, 8, label, small, rgba(C["muted"]), align="right")
            x -= w + 5
            cr.set_source_rgba(*rgba(color))
            cr.rectangle(x - 14, 14, 14, 2)
            cr.fill()
            x -= 14 + 12

        pad_l, pad_r, pad_t, pad_b = 44, 12, 40, 20
        pw, ph = max(10, W - pad_l - pad_r), max(10, H - pad_t - pad_b)
        vmax = max([x.get(k) or 0 for x in samples for k, _, _ in SERIES] or [0])
        ymax = next(v for v in (5, 10, 25, 50, 100) if v >= vmax * 1.1 or v == 100)

        def X(ts):
            return pad_l + (ts - t0) / CHART_SECONDS * pw

        def Y(v):
            return pad_t + ph - min(v, ymax) / ymax * ph

        cr.set_line_width(1)
        for frac in (0, 0.5, 1):
            yy = round(Y(ymax * frac)) + 0.5
            cr.set_source_rgba(*rgba(C["accent"], 0.45 if frac == 0 else 0.14))
            cr.move_to(pad_l, yy)
            cr.line_to(pad_l + pw, yy)
            cr.stroke()
            draw_text(cr, self, pad_l - 6, yy - 7, f"{ymax * frac:g}%", small, rgba(C["dim"]), "right")
        for sec in range(CHART_SECONDS, -1, -60):
            label = "NOW" if sec == 0 else f"−{sec // 60} MIN"
            align = "right" if sec == 0 else "center" if sec < CHART_SECONDS else "left"
            draw_text(cr, self, X(now - sec), pad_t + ph + 3, label, small, rgba(C["dim"]), align)

        last_letter = {}
        cr.set_dash([3, 3])
        for ts, letter in marks:
            xx = round(X(ts)) + 0.5
            color = red if letter == "F" else rgba(C["text"], 0.3)
            cr.set_source_rgba(*color[:3], 0.75 if letter == "F" else 0.3)
            cr.move_to(xx, pad_t)
            cr.line_to(xx, pad_t + ph)
            cr.stroke()
            if xx - last_letter.get(letter, -99) > 12:
                draw_text(cr, self, xx, pad_t - 15, letter, font(MONO_FONT, 9, Pango.Weight.BOLD),
                          red if letter == "F" else rgba(C["text"], 0.75), "center")
                last_letter[letter] = xx
        cr.set_dash([])
        freezes = [ts for ts, letter in marks if letter == "F"]
        if freezes and THEME["words"].get("sfx"):
            self.sfx_burst(cr, min(max(X(freezes[-1]), pad_l + 60), pad_l + pw - 60), pad_t + 24, THEME["words"]["sfx"])

        cr.set_line_join(1)
        for key, _, color in SERIES:
            pts = [(X(x["ts"]), Y(x[key])) for x in samples if x.get(key) is not None]
            if len(pts) < 2:
                continue
            cr.move_to(*pts[0])
            for p in pts[1:]:
                cr.line_to(*p)
            cr.set_line_width(5)
            cr.set_source_rgba(*rgba(color, 0.15))
            cr.stroke_preserve()
            cr.set_line_width(2)
            cr.set_source_rgba(*rgba(color))
            cr.stroke()

        if self.hover_x is None or not samples or not pad_l <= self.hover_x <= pad_l + pw:
            return
        ts = t0 + (self.hover_x - pad_l) / pw * CHART_SECONDS
        smp = min(samples, key=lambda x: abs(x["ts"] - ts))
        xx = round(X(smp["ts"])) + 0.5
        cr.set_source_rgba(*rgba(C["text"], 0.5))
        cr.set_line_width(1)
        cr.move_to(xx, pad_t)
        cr.line_to(xx, pad_t + ph)
        cr.stroke()
        lines = [fmt_clock(smp["ts"])]
        for key, label, color in SERIES:
            if smp.get(key) is None:
                continue
            cr.set_source_rgba(*rgba(C["panel"]))
            cr.arc(xx, Y(smp[key]), 6, 0, 2 * math.pi)
            cr.fill()
            cr.set_source_rgba(*rgba(color))
            cr.arc(xx, Y(smp[key]), 4, 0, 2 * math.pi)
            cr.fill()
            lines.append(f"{label.lower()} wait  {smp[key]:5.1f}%")
        lines.append(f"system stall {smp.get('sys_lag', 0) * 1000:4.0f} ms")
        if smp.get("scr_lag") is not None:
            lines.append(f"screen stall {smp['scr_lag'] * 1000:4.0f} ms")
        near = sorted({marker_names[letter] for t, letter in marks if abs(t - smp["ts"]) <= 1.5})
        lines += [f"▸ {n}" for n in near]
        layout = self.create_pango_layout("\n".join(lines))
        layout.set_font_description(small)
        w, h = layout.get_pixel_size()
        bx = xx + 10 if xx + 10 + w + 14 < W else xx - 10 - w - 14
        by = pad_t
        cr.set_source_rgba(*rgba(C["panel2"], 0.97))
        cr.rectangle(bx, by, w + 14, h + 10)
        cr.fill()
        cr.set_source_rgba(*rgba(C["accent"], 0.8))
        cr.rectangle(bx + 0.5, by + 0.5, w + 13, h + 9)
        cr.stroke()
        cr.set_source_rgba(*rgba(C["text"]))
        cr.move_to(bx + 7, by + 5)
        PangoCairo.show_layout(cr, layout)

    def sfx_burst(self, cr, cx, cy, text):
        """A comic sound-effect starburst with lettering in it."""
        cr.new_path()
        n = 14
        for i in range(2 * n):
            a = math.pi * i / n
            k = 1.0 if i % 2 == 0 else 0.62
            cr.line_to(cx + 58 * k * math.cos(a), cy + 21 * k * math.sin(a))
        cr.close_path()
        cr.set_source_rgba(*rgba(C["accent"], 0.92))
        cr.fill_preserve()
        cr.set_line_width(2)
        cr.set_source_rgba(*rgba(C["ink"]))
        cr.stroke()
        desc = font(TITLE_FONT, 14)
        draw_text(cr, self, cx + 1.5, cy - 8, text, desc, rgba(C["ink"]), align="center")
        draw_text(cr, self, cx, cy - 9.5, text, desc, rgba(STATUS_COLOR["bad"]), align="center")


CSS_TEMPLATE = """
window.lm-window {
  background-color: $bg;
  $bg_image
  color: $text;
}
window.lm-window label { color: $text; }
.lm-card { background-color: $card; border-left: 3px solid $bad; }
.lm-card-warn { border-left-color: $warn; }
.lm-card-info { border-left-color: $info; }
.lm-card-bad { background-color: rgba($bad_rgb, 0.09); }
window.lm-window .lm-detail { color: $muted; }
window.lm-window treeview.view {
  background-color: $tree_bg; color: $tree_fg;
  font-family: "Cascadia Mono", "Fira Code", "DejaVu Sans Mono", monospace; font-size: 9pt;
}
window.lm-window treeview.view:selected { background-color: rgba($accent_rgb, 0.45); color: $sel_fg; }
window.lm-window treeview.view header button {
  background-color: $card; background-image: none; color: $accent; font-weight: bold;
  border-color: rgba($accent_rgb, 0.35); box-shadow: none; text-shadow: none;
}
window.lm-window treeview.view header button label { color: $accent; }
window.lm-window scrolledwindow { background-color: $tree_bg; border: 1px solid rgba($accent_rgb, 0.3); }
window.lm-window .lm-problems { background-color: transparent; }
window.lm-window scrollbar { background-color: $bg; border: none; }
window.lm-window scrollbar slider { background-color: rgba($accent_rgb, 0.55); border: none; min-width: 6px; min-height: 6px; }
window.lm-window button.lm-btn {
  background-color: transparent; background-image: none; color: $text; border: 1px solid rgba($accent_rgb, 0.75);
  border-radius: 0; box-shadow: none; text-shadow: none; font-weight: bold; padding: 3px 14px;
}
window.lm-window button.lm-btn label { color: $text; }
window.lm-window button.lm-btn:hover { background-color: rgba($accent_rgb, 0.35); }
window.lm-window button.lm-btn-hot { background-color: rgba($accent_rgb, 0.6); border-color: $bad; }
window.lm-window button.lm-btn:disabled { border-color: rgba($accent_rgb, 0.25); background-color: transparent; }
window.lm-window button.lm-btn:disabled label { color: $dim; }
window.lm-window checkbutton label { color: $muted; }
messagedialog.lm-window, messagedialog.lm-window .titlebar, messagedialog.lm-window .dialog-action-box {
  background-color: $panel; background-image: none; color: $text; border-color: rgba($accent_rgb, 0.5);
}
messagedialog.lm-window label { color: $text; }
messagedialog.lm-window image { color: $accent; }
messagedialog.lm-window .dialog-action-box button {
  background-color: transparent; background-image: none; color: $text; border-radius: 0; box-shadow: none;
  border: 1px solid rgba($accent_rgb, 0.45); text-shadow: none;
}
messagedialog.lm-window .dialog-action-box button label { color: $text; font-weight: bold; }
messagedialog.lm-window .dialog-action-box button:hover { background-color: rgba($accent_rgb, 0.35); }
messagedialog.lm-window .dialog-action-box button.lm-accent { background-color: rgba($accent_rgb, 0.6); }
messagedialog.lm-window checkbutton label { color: $muted; }
menu.lm-menu { background-color: $panel; border: 1px solid rgba($accent_rgb, 0.6); padding: 3px 0; }
menu.lm-menu menuitem { padding: 5px 14px; }
menu.lm-menu menuitem label { color: $text; }
menu.lm-menu menuitem:hover { background-color: rgba($accent_rgb, 0.45); }
menu.lm-menu menuitem.lm-card-item { padding: 0 3px; background-color: transparent; }
menu.lm-menu separator { background-color: rgba($accent_rgb, 0.3); min-height: 1px; margin: 3px 0; }
menu.lm-menu radio, menu.lm-menu arrow { color: $accent; }
tooltip.background { background-color: $panel2; border: 1px solid $accent; }
tooltip label { color: $text; }
$extra"""


def theme_css():
    """The GTK CSS of the current theme."""
    v = dict(THEME["css"], **C, **{k: STATUS_COLOR[k] for k in ("bad", "warn", "info")})
    v["accent_rgb"] = ", ".join(str(round(x * 255)) for x in hex_rgb(C["accent"]))
    v["bad_rgb"] = ", ".join(str(round(x * 255)) for x in hex_rgb(STATUS_COLOR["bad"]))
    return string.Template(CSS_TEMPLATE).substitute(v)


def section(title, sub, key=None):
    """A heading label above a group of widgets; call again with the label to restyle it after a theme change."""
    label = title if isinstance(title, Gtk.Label) else Gtk.Label(xalign=0)
    if label is not title:
        label.lm_text = (title, sub, key)
    title, sub, key = label.lm_text
    sub = jp(sub, key)
    style = ' style="italic"' if THEME["fonts"]["title_italic"] else ""
    # English sub-labels in the heading font, so the line is no taller than the heading itself
    sub_font = "" if THEME.get("jp") else f' font_family="{TITLE_FONT}"{style}'
    weight = THEME["fonts"]["title_weight"] or "heavy"
    label.set_markup(f'<span font_family="{TITLE_FONT}" weight="{weight}" size="10500"{style}>'
                     f'{spaced(title, C["accent"], 1.5)}</span>'
                     + (f'  <span foreground="{C["dim"]}" size="9000"{sub_font}>{esc(sub)}</span>' if sub else ""))
    return label


class MainWindow(Gtk.ApplicationWindow if Gtk else object):
    RINGS = ("cpu", "gpu", "ram", "swap")
    TILES = ("cpu_wait", "mem_wait", "io_full", "swpin", "cpu_temp", "gpu_temp", "freeze", "monitor", "usb")

    def __init__(self, app, store):
        super().__init__(application=app, title=APP_NAME)
        self.store = store
        self.problem_sig = None
        self.history_sig = None
        self.flash = ("", 0.0)  # (footer message, shown until)
        self.swap = SwapClearer(store)
        self.swap_result = None
        self.settings = load_settings()
        apply_theme(self.settings.get("theme", DEFAULT_THEME))
        self.saved_position = None
        self.last_focus_out = 0.0
        self.set_default_size(1250, 900)
        self.set_icon_name("utilities-system-monitor")
        self.get_style_context().add_class("lm-window")
        settings = Gtk.Settings.get_default()
        if settings:
            settings.set_property("gtk-application-prefer-dark-theme", True)
        self.provider = None
        self.load_css()

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        outer.set_border_width(10)
        self.add(outer)
        self.bg_cache = None  # (path, width, height, scaled pixbuf) of the background picture
        outer.connect("draw", self.draw_background)
        self.header = HeaderBanner(store.started)
        outer.pack_start(self.header, False, False, 0)

        body = Gtk.Box(spacing=10)
        outer.pack_start(body, False, False, 0)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        body.pack_start(left, False, False, 0)
        rings = Gtk.Box(spacing=8, homogeneous=True)
        self.rings = {key: RingGauge() for key in self.RINGS}
        for widget in self.rings.values():
            rings.pack_start(widget, True, True, 0)
        left.pack_start(rings, False, False, 0)
        grid = Gtk.Grid(column_spacing=8, row_spacing=8, column_homogeneous=True)
        self.tiles = {key: MetricTile() for key in self.TILES}
        for i, key in enumerate(self.TILES):
            self.tiles[key].set_hexpand(True)
            grid.attach(self.tiles[key], i % 3, i // 3, 1, 1)
        left.pack_start(grid, False, False, 0)
        self.timeline = Timeline(store)
        left.pack_start(self.timeline, False, False, 0)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        right.set_size_request(400, -1)
        body.pack_start(right, True, True, 0)
        self.sections = [section("PROBLEMS", "問題", "problems"), section("TOP APPS", "上位アプリ", "top"),
                         section(f"LOG · LAST {store.hours} H", "記録", "log")]
        right.pack_start(self.sections[0], False, False, 0)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_min_content_height(150)
        self.problems = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.problems.set_border_width(6)
        self.problems.get_style_context().add_class("lm-problems")
        scroller.add(self.problems)
        right.pack_start(scroller, True, True, 0)
        self.cores = CoreBars()
        right.pack_start(self.cores, False, False, 4)
        right.pack_start(self.sections[1], False, False, 2)
        self.top_apps = TopApps()
        right.pack_start(self.top_apps, False, False, 0)

        head = Gtk.Box(spacing=12)
        head.pack_start(self.sections[2], False, False, 0)
        self.show_info = Gtk.CheckButton(label="Show routine events")
        self.show_info.connect("toggled", lambda *_: self.refresh_history(force=True))
        head.pack_end(self.show_info, False, False, 0)
        outer.pack_start(head, False, False, 0)
        self.model = Gtk.ListStore(str, str, str, str, str, str)
        tree = Gtk.TreeView(model=self.model)
        tree.set_tooltip_column(5)
        for title, idx, expand in (("", 0, False), ("TIME", 2, False), ("TYPE", 3, False), ("WHAT HAPPENED", 4, True)):
            cell = Gtk.CellRendererText()
            if idx == 0:
                column = Gtk.TreeViewColumn(title, cell, text=0, foreground=1)
            else:
                column = Gtk.TreeViewColumn(title, cell, text=idx)
            if expand:
                cell.set_property("ellipsize", Pango.EllipsizeMode.END)
                column.set_expand(True)
            tree.append_column(column)
        hist = Gtk.ScrolledWindow()
        hist.set_min_content_height(96)
        hist.add(tree)
        outer.pack_start(hist, True, True, 0)

        footer = Gtk.Box(spacing=8)
        for label, tip, handler in (("COPY REPORT", "Copy a text report (status, numbers, top apps, history)", self.on_copy),
                                    ("OPEN LOG", "Open the log file", self.on_open_log)):
            button = Gtk.Button(label=label)
            button.set_tooltip_text(tip)
            button.get_style_context().add_class("lm-btn")
            button.connect("clicked", handler)
            footer.pack_start(button, False, False, 0)
        self.swap_button = Gtk.Button(label="CLEAR SWAP")
        self.swap_button.get_style_context().add_class("lm-btn")
        self.swap_button.connect("clicked", self.on_clear_swap)
        footer.pack_start(self.swap_button, False, False, 0)
        self.theme_button = Gtk.MenuButton()
        self.theme_button.get_style_context().add_class("lm-btn")
        self.theme_button.set_tooltip_text("Change the look of Lag Monitor")
        self.theme_button.add(Gtk.Label())
        self.theme_menu = ThemeMenu(self)
        self.theme_button.set_popup(self.theme_menu.menu)
        footer.pack_start(self.theme_button, False, False, 0)
        self.sync_theme_button()
        self.notify_check = Gtk.CheckButton(label="Desktop notification on serious problems")
        self.notify_check.set_active(True)
        self.notify_check.connect("toggled", lambda b: setattr(self.store, "notify", b.get_active()))
        footer.pack_start(self.notify_check, False, False, 10)
        self.footer_label = Gtk.Label(xalign=1)
        footer.pack_end(self.footer_label, False, False, 0)
        outer.pack_start(footer, False, False, 0)

        self.tray = None
        if XApp:
            try:
                self.tray = Tray(self)
            except (GLib.Error, TypeError, AttributeError) as err:
                print(f"{APP_NAME}: no tray icon ({err})", file=sys.stderr)
        self.connect("delete-event", self.on_delete)
        self.connect("focus-out-event", self.on_focus_out)

        self.display = Gdk.Display.get_default()
        with store.lock:
            store.lag["screen"] = 0.0
        GLib.timeout_add(500, self.ping_x)
        GLib.timeout_add(1000, self.refresh)
        GLib.timeout_add(120, self.pulse)
        self.refresh()

    def background_path(self):
        path = (self.settings.get("backgrounds") or {}).get(THEME["key"])
        return path if path and os.path.isfile(path) else None

    def set_background(self, path):
        """Show a picture of the user's own behind this theme (None removes it). Kept only in settings.json."""
        backgrounds = dict(self.settings.get("backgrounds") or {})
        if path:
            backgrounds[THEME["key"]] = path
        else:
            backgrounds.pop(THEME["key"], None)
        self.settings["backgrounds"] = backgrounds
        save_settings(self.settings)
        self.set_theme(THEME["key"])

    def draw_background(self, widget, cr):
        """The theme's background picture, cover-fitted and darkened, under every card."""
        path = self.background_path()
        if not path:
            return False
        a = widget.get_allocation()
        key = (path, a.width, a.height)
        if not self.bg_cache or self.bg_cache[:3] != key:
            try:
                src = GdkPixbuf.Pixbuf.new_from_file(path)
                k = max(a.width / src.get_width(), a.height / src.get_height())
                w, h = max(1, round(src.get_width() * k)), max(1, round(src.get_height() * k))
                self.bg_cache = (*key, src.scale_simple(w, h, GdkPixbuf.InterpType.BILINEAR))
            except GLib.Error as err:
                self.say(f"Couldn't open the background picture: {err.message}")
                self.bg_cache = (*key, None)
        pix = self.bg_cache[3]
        if pix is None:
            return False
        cr.save()
        Gdk.cairo_set_source_pixbuf(cr, pix, (a.width - pix.get_width()) / 2, (a.height - pix.get_height()) / 2)
        cr.paint_with_alpha(0.75)
        cr.set_source_rgba(*rgba(C["bg"], 0.35))  # keep the text readable
        cr.paint()
        cr.restore()
        return False

    def load_css(self):
        screen = Gdk.Screen.get_default()
        if self.provider:
            Gtk.StyleContext.remove_provider_for_screen(screen, self.provider)
        self.provider = Gtk.CssProvider()
        css = theme_css()
        PANEL_OPACITY[0] = 0.72 if self.background_path() else 1.0
        if self.background_path():  # let the picture show through the lists too
            tree = ", ".join(str(round(x * 255)) for x in hex_rgb(THEME["css"]["tree_bg"]))
            css += (f"window.lm-window treeview.view {{ background-color: rgba({tree}, 0.75); }}\n"
                    "window.lm-window scrolledwindow { background-color: transparent; }\n"
                    f".lm-card {{ background-color: rgba({tree}, 0.85); }}\n")
        try:
            self.provider.load_from_data(css.encode())
        except GLib.Error:  # very old GTK without gradients: drop the scanlines / dots
            self.provider.load_from_data(re.sub(r"background-(image|size): [^;]*;", "", css).encode())
        Gtk.StyleContext.add_provider_for_screen(screen, self.provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def sync_theme_button(self):
        self.theme_button.get_child().set_text(f"THEME: {THEME['short']} ▾")

    def set_theme(self, key):
        """Switch the theme live and remember it."""
        key = apply_theme(key)
        self.settings["theme"] = key
        save_settings(self.settings)
        self.load_css()
        for label in self.sections:
            section(label, None)
        self.sync_theme_button()
        self.theme_menu.sync()
        self.problem_sig = None  # rebuild the problem cards with the new colours
        if self.tray:
            self.tray.theme_changed()
        self.refresh()
        self.refresh_history(force=True)
        self.queue_draw()

    def ping_x(self):
        """Screen watchdog: a round-trip to the X server; it blocks while Xorg is busy (e.g. re-probing monitors)."""
        t = time.monotonic()
        self.display.sync()
        self.store.report_lag("screen", time.monotonic() - t)
        return True

    def pulse(self):
        if self.header.level == "bad":
            self.header.queue_draw()
        return True

    def refresh(self):
        s = self.store
        ms = {m.key: m for m in metrics(s)}
        for key, widget in list(self.rings.items()) + list(self.tiles.items()) + [("cores", self.cores)]:
            if key in ms:
                widget.update(ms[key])

        issues = active_issues(s)
        problems = [i for i in issues if i.level in ("warn", "bad")]
        now = time.time()
        with s.lock:
            freezes = [f for f in s.freezes if f[0] >= now - 3600]
            top = {k: list(v) for k, v in s.top.items()}
            self_cpu = s.self_cpu
            mem_total = s.samples[-1].get("mem_total") if s.samples else 0
        if problems:
            more = f"  ·  +{len(problems) - 1} more problem(s) on the right" if len(problems) > 1 else ""
            level, sub = problems[0].level, problems[0].summary + more
            headline = f"{THEME['words'][level + '_prefix']} — {problems[0].title}"
        else:
            level, headline = "ok", THEME["words"]["ok_headline"]
            quotes = THEME.get("quotes")
            if quotes:  # a line from the theme's characters, a new one every 30 s
                line, who = quotes[int(time.time() // 30) % len(quotes)]
                sub = f"“{line}” — {who}"
            else:
                sub = "Nothing is slowing the PC down right now. Leave this open while you play or work."
        if freezes:
            ts, kind, secs, cause = freezes[-1]
            freeze = f"Freezes in the last hour: {len(freezes)} · latest {fmt_clock(ts)}, {secs:.2f} s, likely {cause}"
        else:
            freeze = "No freezes in the last hour."
        self.header.update(level, headline, sub, freeze)
        if self.tray:
            self.tray.update(ms, level, headline, freeze)

        sig = tuple((i.id, i.level, i.summary, i.detail) for i in issues)
        if sig != self.problem_sig:
            self.problem_sig = sig
            for child in self.problems.get_children():
                self.problems.remove(child)
            if not issues:
                empty = Gtk.Label(xalign=0)
                empty.set_markup(f'<span font_family="{TITLE_FONT}" weight="{THEME["fonts"]["title_weight"] or "heavy"}"'
                                 f' size="16000"{' style="italic"' if THEME["fonts"]["title_italic"] else ""}>'
                                 f'{spaced("ALL CLEAR", STATUS_COLOR["ok"], 3)}</span>\n'
                                 f'<span foreground="{C["muted"]}">{esc(THEME["words"]["clear_sub"])}</span>')
                self.problems.pack_start(empty, False, False, 4)
            for i in issues:
                card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                card.set_border_width(8)
                ctx = card.get_style_context()
                ctx.add_class("lm-card")
                ctx.add_class(f"lm-card-{i.level}")
                title = Gtk.Label(xalign=0)
                title.set_line_wrap(True)
                title.set_markup(f"{glyph_markup(i.level)} <b>{esc(i.title)}</b> "
                                 f'<span foreground="{C["muted"]}">— {esc(i.summary)}</span>')
                detail = Gtk.Label(label=i.detail, xalign=0)
                detail.set_line_wrap(True)
                detail.set_max_width_chars(60)
                detail.get_style_context().add_class("lm-detail")
                card.pack_start(title, False, False, 0)
                card.pack_start(detail, False, False, 0)
                self.problems.pack_start(card, False, False, 0)
            self.problems.show_all()

        self.top_apps.update(top, mem_total)
        self.refresh_swap_button(any(i.id == "swap" for i in problems))
        text, until = self.flash
        if time.time() < until:
            self.footer_label.set_text(text)
        else:
            self.footer_label.set_markup(f'<span font_family="{MONO_FONT}" foreground="{C["dim"]}" size="9000">'
                                         f"{esc(THEME['words']['footer'].format(self_cpu))}</span>")
        self.refresh_history()
        self.timeline.queue_draw()
        return True

    def refresh_history(self, force=False):
        s = self.store
        show_info = self.show_info.get_active()
        with s.lock:
            sig = (s.version, show_info)
            if sig == self.history_sig and not force:
                return
            self.history_sig = sig
            events = [e for e in s.events if show_info or e.level in ("warn", "bad") or e.kind == "swap"]
            rows = [(e.level, e.ts, e.kind, e.label()) for e in events[-2000:]]
        self.model.clear()
        for level, ts, kind, text in reversed(rows):
            self.model.append([GLYPH[level], STATUS_COLOR[level], fmt_clock(ts), KIND_LABEL.get(kind, kind).upper(), text,
                               esc(text)])

    def on_focus_out(self, *_):
        self.last_focus_out = time.monotonic()
        return False

    def toggle_from_tray(self, force_show=False):
        # a click on the tray can take the focus away first, so "just lost focus" still counts as in front
        in_front = self.is_active() or time.monotonic() - self.last_focus_out < 0.5
        if self.get_visible() and in_front and not force_show:
            self.hide_to_tray()
        else:
            self.show()
            if self.saved_position:
                self.move(*self.saved_position)
            self.present_with_time(Gtk.get_current_event_time())

    def hide_to_tray(self):
        self.saved_position = self.get_position()
        self.hide()
        if not self.settings.get("tray_hint_shown") and shutil.which("notify-send"):
            self.settings["tray_hint_shown"] = True
            save_settings(self.settings)
            subprocess.Popen(notification_cmd(f"{APP_NAME} is still running",
                                              "It keeps watching from the tray next to the clock. Click the icon to open "
                                              "it again, right-click it for a quick look."), stderr=subprocess.DEVNULL)

    def set_close_action(self, value):
        self.settings["on_close"] = value
        save_settings(self.settings)
        if self.tray:
            self.tray.sync_close_choice()

    def on_delete(self, *_):
        """Closing the window: ask (or use the saved choice) whether to quit or keep running in the tray."""
        if not self.tray:
            return False
        action = self.settings.get("on_close", "ask")
        if action not in ("tray", "quit"):
            action = self.ask_on_close()
        if action == "tray":
            self.hide_to_tray()
            return True
        if action == "quit":
            self.get_application().quit()
            return False
        return True  # dialog dismissed: leave the window open

    def ask_on_close(self):
        dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
                                   buttons=Gtk.ButtonsType.NONE, text="Keep Lag Monitor running?")
        dialog.get_style_context().add_class("lm-window")
        dialog.set_default_size(540, -1)
        dialog.format_secondary_text(
            "It can keep watching from the tray next to the clock and still warn you when the PC starts lagging. "
            "Click the icon to open this window again, right-click it for a quick look at the usage.")
        remember = Gtk.CheckButton(label="Don't ask again (you can change it in the tray icon's menu)")
        dialog.get_message_area().pack_start(remember, False, False, 6)
        remember.show()
        dialog.add_buttons("Quit", 1, "Keep running in the tray", 2)
        dialog.get_widget_for_response(2).get_style_context().add_class("lm-accent")
        dialog.set_default_response(2)
        self.dialog = dialog  # lets the test harness answer it
        response = dialog.run()
        keep = remember.get_active()
        dialog.destroy()
        action = {1: "quit", 2: "tray"}.get(response)
        if action and keep:
            self.set_close_action(action)
        return action

    def say(self, text, seconds=12):
        self.flash = (text, time.time() + seconds)
        self.footer_label.set_text(text)

    def refresh_swap_button(self, swap_problem):
        button, ctx = self.swap_button, self.swap_button.get_style_context()
        if self.swap.running:
            mem = read_kv("/proc/meminfo", 1024)
            left = mem.get("SwapTotal", 0) - mem.get("SwapFree", 0)
            button.set_label(f"CLEARING SWAP… {fmt_bytes(left)} LEFT")
            button.set_sensitive(False)
            button.set_tooltip_text("Moving swap back into RAM. The PC can stutter until it finishes.")
            ctx.remove_class("lm-btn-hot")
            return
        if self.swap.result and self.swap.result is not self.swap_result:
            self.swap_result = self.swap.result
            self.say(self.swap.result[1], 20)
        plan = swap_plan()
        button.set_label("CLEAR SWAP")
        button.set_sensitive(plan["ok"])
        button.set_tooltip_text(
            f"{plan['reason']}\n\nUsed swap is not lag by itself: it only hurts when programs need those pages "
            "back. Clearing brings everything back to RAM now (with some stutter while it runs), so swap has room "
            "again and later app switches don't have to wait for the disk. Needs your password.")
        if plan["ok"] and swap_problem:
            ctx.add_class("lm-btn-hot")
        else:
            ctx.remove_class("lm-btn-hot")

    def on_clear_swap(self, _button):
        plan = swap_plan()
        if not plan["ok"] or self.swap.running:
            self.say(plan["reason"])
            return
        dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
                                   buttons=Gtk.ButtonsType.NONE, text="Clear swap now?")
        dialog.get_style_context().add_class("lm-window")
        dialog.set_default_size(560, -1)
        dialog.format_secondary_text(
            f"{fmt_bytes(plan['used'])} of swap is in use. This moves {fmt_bytes(plan['need'])} back into RAM "
            f"({fmt_bytes(plan['after'])} stays free) and reads about {fmt_bytes(plan['disk'])} from the disk, so the PC "
            "can stutter for a minute or two. Better not in the middle of a game.\n\n"
            "It runs swapoff and swapon as root, so the desktop asks for your password. If RAM runs short while it "
            "works, the kernel stops it and swap simply stays on.")
        dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Clear swap", Gtk.ResponseType.OK)
        dialog.get_widget_for_response(Gtk.ResponseType.OK).get_style_context().add_class("lm-accent")
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        self.dialog = dialog  # lets the test harness answer it
        response = dialog.run()
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            return
        plan = swap_plan()  # RAM may have changed while the dialog was open
        if self.swap.start(plan):
            self.say("Clearing swap: waiting for the password, then moving it back into RAM…", 6)
        else:
            self.say(plan["reason"])
        self.refresh_swap_button(False)

    def on_copy(self, _button):
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(build_report(self.store), -1)
        self.say("Report copied to the clipboard", 5)

    def on_open_log(self, _button):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        LOG_PATH.touch()
        Gio.AppInfo.launch_default_for_uri(LOG_PATH.as_uri(), None)


def run_gui(store, start_hidden=False):
    GLib.set_prgname("lag-monitor")
    GLib.set_application_name(APP_NAME)
    app = Gtk.Application(application_id=APP_ID)
    first = [True]

    def on_startup(_app):  # only in the first copy; a second launch just activates this one
        store.notify = True
        store.add_event(Event(time.time(), "app", "info", "Lag Monitor started"))
        start_watchers(store)

    def on_activate(a):
        if a.get_windows():  # opened again (menu, command): show the running one
            win = a.get_windows()[0]
            win.toggle_from_tray(force_show=True) if isinstance(win, MainWindow) else win.present()
            return
        win = MainWindow(a, store)
        if first[0] and start_hidden and win.tray:
            first[0] = False
            win.get_child().show_all()  # ready to show, but only the tray icon for now
            return
        first[0] = False
        win.show_all()

    app.connect("startup", on_startup)
    app.connect("activate", on_activate)
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    return app.run([sys.argv[0]])


def main():
    parser = argparse.ArgumentParser(description="Find out why this PC is lagging.")
    parser.add_argument("--report", action="store_true", help="print a text report instead of opening the window")
    parser.add_argument("--seconds", type=float, default=6, help="how long --report measures before printing (default 6)")
    parser.add_argument("--hours", type=int, default=6, help="how far back the history goes (default 6)")
    parser.add_argument("--tray", action="store_true", help="start hidden, with only the tray icon (used at login)")
    parser.add_argument("--autostart", choices=("on", "off"), help="start Lag Monitor in the tray at login, or stop that")
    args = parser.parse_args()
    if args.autostart:
        set_autostart(args.autostart == "on")
        print(f"Starts in the tray at login ({AUTOSTART_PATH})" if args.autostart == "on" else "Won't start at login")
        return 0
    if args.report or Gtk is None or not os.environ.get("DISPLAY"):
        if not args.report:
            print("No display or no GTK available; printing a report instead.\n", file=sys.stderr)
        store = Store(args.hours, log_to_file=False)
        start_watchers(store)
        time.sleep(max(3.0, args.seconds))
        store.kernel_history.wait(30)  # a long --hours window can take a moment to read from the journal
        print(build_report(store))
        return 0
    return run_gui(Store(args.hours, log_to_file=True), start_hidden=args.tray)


if __name__ == "__main__":
    sys.exit(main())
