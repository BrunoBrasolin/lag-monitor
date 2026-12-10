#!/usr/bin/env bash
# Installs Lag Monitor for the current user: a `lag-monitor` command and a menu entry.
#   ./install.sh               install (run it again if you move this folder)
#   ./install.sh --uninstall   remove the command, the menu entry and the login entry (the log is kept)
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bin="$HOME/.local/bin/lag-monitor"
desktop="${XDG_DATA_HOME:-$HOME/.local/share}/applications/lag-monitor.desktop"
autostart="${XDG_CONFIG_HOME:-$HOME/.config}/autostart/lag-monitor.desktop"

if [[ "${1:-}" == "--uninstall" ]]; then
  rm -f "$bin" "$desktop" "$autostart"
  echo "Removed $bin, $desktop and the login entry. Your log in ~/.local/state/lag-monitor was kept."
  exit 0
fi

if ! python3 -c 'import gi; gi.require_version("Gtk", "3.0"); gi.require_foreign("cairo"); from gi.repository import Gtk' 2>/dev/null; then
  echo "Python GTK 3 bindings are missing. On Debian/Ubuntu/Mint:" >&2
  echo "  sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0" >&2
  echo "(lag_monitor.py --report still works without them.)" >&2
  exit 1
fi

chmod +x "$here/lag_monitor.py"
mkdir -p "$(dirname "$bin")" "$(dirname "$desktop")"
ln -sfn "$here/lag_monitor.py" "$bin"
cat > "$desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Lag Monitor
GenericName=Why is my PC lagging?
Comment=Watches monitors, USB, RAM/swap, CPU, disk and GPU and explains each freeze
Exec="$here/lag_monitor.py"
Icon=utilities-system-monitor
Terminal=false
Categories=System;Monitor;
Keywords=lag;freeze;stutter;monitor;usb;swap;
StartupNotify=true
EOF
command -v update-desktop-database >/dev/null && update-desktop-database "$(dirname "$desktop")" 2>/dev/null || true
if [[ -f "$autostart" ]]; then  # the folder moved: point the login entry at the new place
  "$here/lag_monitor.py" --autostart on >/dev/null
fi

echo "Installed. Open \"Lag Monitor\" from the menu, or run: lag-monitor  (lag-monitor --report for text)"
echo "To start it in the tray at login: tick \"Start at login, in the tray\" in its tray menu, or run: lag-monitor --autostart on"
case ":$PATH:" in
  *":$HOME/.local/bin:"*) ;;
  *) echo "Note: ~/.local/bin is not in your PATH, so the lag-monitor command needs a new login first." ;;
esac
if ! journalctl -k -n 1 -q >/dev/null 2>&1 || [[ -z "$(journalctl -k -n 1 -q 2>/dev/null)" ]]; then
  echo "Note: your user can't read the kernel log; USB/GPU/kernel errors won't show. Fix: sudo usermod -aG systemd-journal $USER (then log in again)."
fi
