# Lag Monitor

A small Linux desktop app that watches your PC and tells you **why** it is lagging: a monitor that keeps
reconnecting, a USB device dropping off, RAM full and swapping, an overloaded CPU, a stuck disk, a hot or
throttling GPU, or kernel errors. Each freeze gets a **likely cause** taken from what happened around it, for example:

> Screen (X server) froze for 0.45 s — likely cause: monitor re-detection (LG FHD)

One Python file, no packages to install beyond the GTK bindings most desktops already have.

## Install

```bash
git clone https://github.com/BrunoBrasolin/lag-monitor.git
cd lag-monitor
./install.sh
```

Then open **Lag Monitor** from the menu, or run `lag-monitor`. For a text report in the terminal (works without
GTK too): `lag-monitor --report`. Remove it with `./install.sh --uninstall`.

## Requirements

- Linux with systemd and a kernel with pressure stall information (PSI, `/proc/pressure`; on by default in Ubuntu, Mint, Fedora, Arch).
- `pkexec` (polkit, installed on most desktops) for the Clear swap button.
- Python 3.10+ with GTK 3 bindings: `sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0` if they're missing.
- Permission to read the kernel log (`journalctl -k`): the first user on Ubuntu/Mint already has it (`adm` group); otherwise join `systemd-journal`.
- An **X11 session** for the monitor-reconnect check (it reads `/var/log/Xorg.0.log`) and the screen-freeze timer. On Wayland everything else still works.
- The monitor-reconnect check reads the lines the **NVIDIA** driver writes to the Xorg log, and GPU numbers come from `nvidia-smi`. On AMD/Intel graphics those two checks stay quiet; everything else works.

## What it checks

| Check | Source | Flags a problem when |
|---|---|---|
| Monitor reconnecting (hotplug storm) | `/var/log/Xorg.0.log` | one monitor is re-detected 8+ times a minute (20+ = serious) |
| USB devices dropping | kernel log | a port disconnects 2+ times in 10 min, or any error -71/-110/"Cannot enable" |
| RAM full / swapping | `/proc/pressure/memory`, vmstat | programs wait for memory 3%+ of the time, or 5+ MB/s comes back from swap |
| Swap / RAM almost full | `/proc/meminfo` | swap 75%+ used, or less than 15% of RAM available |
| CPU overloaded | `/proc/pressure/cpu` | programs wait for a free core 15%+ of the time |
| Disk stalls | `/proc/pressure/io` | every busy program is stuck on disk 5%+ of the time |
| Heat / throttling | hwmon, `nvidia-smi` | CPU 80 °C+, GPU 80 °C+, or GPU throttling |
| VRAM full | `nvidia-smi` | 92%+ of video memory in use |
| Kernel errors | kernel log | GPU Xid errors, out-of-memory kills, disk errors, hung tasks, PCIe errors, split-lock throttling |
| Freezes | two watchdogs | the system (a 20 ms timer) or the screen (a round-trip to the X server) stalls for 0.25 s+ |

## The window

A dark red-and-black HUD with heavy poster type, Japanese labels and scanlines, laid out like the
hardware monitors gamers already know:

- **Ring gauges** for CPU, GPU, RAM and swap: a segmented 270° ring that turns amber/red past its limits (the
  ticks on the rim), a white **peak-hold** tick for the last minute, and a 60-second graph inside the ring.
- **LED bar tiles** for the numbers that explain lag — time spent waiting for CPU, memory and disk, swap reads,
  CPU/GPU temperature and the worst freeze. The green/amber/red zones are always printed faintly, so you can see
  how close a value is to trouble; each tile has a 60-second graph with its warning line.
- **Event tiles** for monitor re-detections and USB drops, with a 10-minute strip of when each one happened.
- **Problems** with what to do about them, **top apps** by CPU, RAM and disk as bars, a 3-minute **timeline**
  with freeze / monitor / USB markers (hover it for exact values), and the **log** of past events.

**Clear swap** (bottom of the window) empties swap back into RAM: it runs `swapoff` and `swapon` through `pkexec`,
so the desktop asks for your password. Used swap isn't lag by itself — it only hurts when programs need those pages
back — but a full swap leaves no room for the next memory peak. The button only turns on when the free RAM can take
everything back and still keep 10% (at least 1.5 GB) free, counting what zswap already holds compressed in RAM. It
asks first, shows what's left while it runs, and logs the result. Expect a minute or two of stutter while it reads
swap back from disk, so don't do it mid-game; if RAM runs short meanwhile, the kernel stops it and swap stays on.

Cyan means fine, amber is a warning, red is a problem, and every warning also has a ⚠/✖ mark, so the colours are
never the only signal. Monitor and USB history is read back from the system logs, so it also covers time when the
app was closed. Serious problems also raise a desktop notification (can be turned off in the window).

## Files and privacy

- Log: `~/.local/state/lag-monitor/events.log` (freezes and problems, kept between runs).
- **Copy report** puts a full text report on the clipboard. It lists your running apps and USB device names,
  so check it before posting it anywhere public.
- Nothing leaves your computer: the app only reads local files and logs.

Thresholds are the `T = {...}` table at the top of `lag_monitor.py`.

## License

MIT
