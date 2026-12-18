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

Then open **Lag Monitor** from the menu, or run `lag-monitor` (`lag-monitor --tray` starts it hidden in the tray). For a text report in the terminal (works without
GTK too): `lag-monitor --report`. Remove it (and its login entry) with `./install.sh --uninstall`.

## Requirements

- Linux with systemd and a kernel with pressure stall information (PSI, `/proc/pressure`; on by default in Ubuntu, Mint, Fedora, Arch).
- `pkexec` (polkit, installed on most desktops) for the Clear swap button.
- `gir1.2-xapp-1.0` for the tray icon (already on Linux Mint; optional elsewhere).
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

Five looks to pick from with the **THEME** button at the bottom of the window (or *Theme* in the tray menu). The
switch is instant and is remembered in `~/.config/lag-monitor/settings.json` (`"theme"`):

- **Neo-Tokyo 2019 (Akira)** (default): a dark red-and-black cyberpunk HUD inspired by the film, with heavy poster
  type, Japanese labels, scanlines and tail-light trails under the gauges. Its wording follows suit: the header
  reads *NEO-TOKYO 2019* and *PROJECT No.28*, calm is "Neo-Tokyo is calm", a serious problem is a *Psychic surge*,
  and the cores are the *capsule squad* (カプセル隊).
- **Mutant Academy (X-Men)**: bold yellow on deep blue like the comics and the 90s cartoon, with comic-book panels
  in black ink outlines, hard drop shadows, halftone dots and slanted lettering. Every gauge gets a caption: CPU is
  the *power level*, monitor and USB checks are *Cerebro scans*, the cores are the *team roster*, problems are under
  *Sentinel watch* (a serious one is a *Sentinel alert*), the timeline is the *Danger Room replay*, and the latest
  freeze on it gets a *KRAKOOM!* burst.
- **Fantastic Four (retro-futurist)**: the 1960s Space Age look of *The Fantastic Four: First Steps* — mid-century
  modern / Googie retro-futurism: rounded picture-tube cards with a soft vignette, warm teal, cream and burnt orange
  with the team's light blue, a cream title pill, Space Age stripes, a Googie starburst and URW Gothic lettering.
  Captions like *stretch load*, *force field*, *Negative Zone*, *flame on* and *Galactus watch* (a serious problem is
  a *Galactus alert*), *EARTH-828* in the header, *H.E.R.B.I.E. online* in the footer and a *CLOBBER!* burst on the
  latest freeze.

- **Doctor Doom (Latveria)**: riveted gunmetal plates with brushed-metal streaks, an emerald cloak banner for the
  title, regal serif lettering (URW Bookman) and gold peak marks. *LATVERIA // CASTLE DOOM*, *Doombots* for the
  cores, *Time platform* for swap, *Threats to Doom* and *Royal decrees*; a serious problem is *Doom's wrath*.
- **Arrakis (Dune)**: the deep desert at dusk — sandstone cards with low dune ridges, a dusk sky behind the title
  with a sun sinking behind the dunes, wide lettering, spice orange for headings and Fremen blue for "all fine" and
  the peak marks. *ARRAKIS // THE DEEP DESERT*, *spice flow* for CPU, *water reserve* for RAM, *sietch cache* for swap,
  the cores are the *Fedaykin*, problems are under *Wormsign watch* (a serious one is a *Wormsign*), and the latest
  freeze on the timeline gets a *WORMSIGN!* burst.

While nothing is wrong, the header shows a line from the theme's characters, a new one every 30 seconds
("It's clobberin' time!", "To me, my X-Men!", "Kneel before Doom!", "Fear is the mind-killer.", "KANEDAAA!"…).

**Background picture:** under the THEME button (or *Theme* in the tray menu), *Background picture…* puts any picture
from your computer behind the current theme. Each theme keeps its own; the cards turn slightly see-through so it shows,
and *Remove background picture* takes it away. The path is saved in `settings.json` (`"backgrounds"`); the picture
itself never leaves your computer.

The app draws no characters and ships no pictures: the themes borrow names, wording, colours and style. To see the
characters themselves, use *Background picture…* with pictures you saved yourself.

Both are laid out like the hardware monitors gamers already know:

- **Ring gauges** for CPU, GPU, RAM and swap: a segmented 270° ring that turns amber/red past its limits (the
  ticks on the rim), a white **peak-hold** tick for the last minute, and a 60-second graph inside the ring.
- **LED bar tiles** for the numbers that explain lag — time spent waiting for CPU, memory and disk, swap reads,
  CPU/GPU temperature and the worst freeze. The green/amber/red zones are always printed faintly, so you can see
  how close a value is to trouble; each tile has a 60-second graph with its warning line.
- **Cores**: one LED column per CPU thread, paired by physical core (C0, C1…), with its % on top and a white
  10-second peak mark; hover a column for now / peak / 1-minute average. If one thread stays maxed while the rest
  idle, the panel warns that an app (often a game) is limited by a single thread — a stutter the total CPU % hides.
- **Event tiles** for monitor re-detections and USB drops, with a 10-minute strip of when each one happened.
- **Problems** with what to do about them, **top apps** by CPU, RAM and disk as bars, a 3-minute **timeline**
  with freeze / monitor / USB markers (hover it for exact values), and the **log** of past events.

## Tray icon

While it runs, Lag Monitor sits in the panel tray next to the clock. The icon is a small ring filled to the CPU load,
coloured by the overall status (in the Neo-Tokyo theme: cyan fine, amber warning, red problem), and its tooltip has the headline numbers.

- **Left-click** shows or hides the window.
- **Right-click** opens a live card — status, CPU / GPU / RAM / swap bars, a mini per-core strip and recent
  freezes — plus *Open*, *Copy report*, *When the window is closed*, *Theme* and *Quit*.
- **Closing the window** asks whether to quit or keep running in the tray (with "Don't ask again"); change the
  answer later under *When the window is closed* in the tray menu. Kept in the tray, it still sends the desktop
  notifications. The choice is saved in `~/.config/lag-monitor/settings.json`.

**Start at login:** tick *Start at login, in the tray* in the tray menu, or run `lag-monitor --autostart on`
(`off` to stop). It adds `~/.config/autostart/lag-monitor.desktop`, which starts `lag-monitor --tray`: just the icon,
no window, watching from the moment you log in. It also shows up in Startup Applications, where you can switch it off.

The icon uses XApp's status icon (`gir1.2-xapp-1.0`, part of Linux Mint): native on Cinnamon, MATE and Xfce, and it
falls back to the classic tray elsewhere. Without it, closing the window simply quits.

**Clear swap** (bottom of the window) empties swap back into RAM: it runs `swapoff` and `swapon` through `pkexec`,
so the desktop asks for your password. Used swap isn't lag by itself — it only hurts when programs need those pages
back — but a full swap leaves no room for the next memory peak. The button only turns on when the free RAM can take
everything back and still keep 10% (at least 1.5 GB) free, counting what zswap already holds compressed in RAM. It
asks first, shows what's left while it runs, and logs the result. Expect a minute or two of stutter while it reads
swap back from disk, so don't do it mid-game; if RAM runs short meanwhile, the kernel stops it and swap stays on.

Cyan (yellow in the Mutant Academy theme) means fine, amber/orange is a warning, red is a problem, and every warning also has a ⚠/✖ mark, so the colours are
never the only signal. Monitor and USB history is read back from the system logs, so it also covers time when the
app was closed. Serious problems also raise a desktop notification (can be turned off in the window).

## Files and privacy

- Log: `~/.local/state/lag-monitor/events.log` (freezes and problems, kept between runs).
- Settings: `~/.config/lag-monitor/settings.json` (what closing the window does, the theme, background pictures).
- **Copy report** puts a full text report on the clipboard. It lists your running apps and USB device names,
  so check it before posting it anywhere public.
- Nothing leaves your computer: the app only reads local files and logs.

Thresholds are the `T = {...}` table at the top of `lag_monitor.py`; the themes (colours, fonts, card style) are
the `THEMES = {...}` table, so a new one is a copy of an entry with other values.

## License

MIT
