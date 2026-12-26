#!/bin/sh
# Installs for the current user only. To uninstall, delete the two files it prints.
set -eu
cd "$(dirname "$0")"
bin="$HOME/.local/bin/flaesh"
launcher="$HOME/.local/share/applications/io.github.kryspe.Flaesh.desktop"
mkdir -p "$(dirname "$bin")" "$(dirname "$launcher")"
install -m755 flaesh.py "$bin"
# a full path, because ~/.local/bin is often missing from the PATH of launchers
sed "s|^Exec=.*|Exec=\"$bin\"|" io.github.kryspe.Flaesh.desktop > "$launcher"
printf 'Installed:\n  %s\n  %s\n' "$bin" "$launcher"
