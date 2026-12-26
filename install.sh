#!/bin/sh
# Installs for the current user only. To uninstall, delete the two files it prints.
set -eu
cd "$(dirname "$0")"
bin="$HOME/.local/bin/flashdisk"
launcher="$HOME/.local/share/applications/local.flashdisk.desktop"
mkdir -p "$(dirname "$bin")" "$(dirname "$launcher")"
install -m755 flashdisk.py "$bin"
# a full path, because ~/.local/bin is often missing from the PATH of launchers
sed "s|^Exec=.*|Exec=\"$bin\"|" local.flashdisk.desktop > "$launcher"
printf 'Installed:\n  %s\n  %s\n' "$bin" "$launcher"
