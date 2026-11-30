#!/bin/sh
# install-runner.sh — install the Runner app on the watch: recorder script,
# systemd *user* unit, XHR-enabled qml wrapper, app + launcher tile.
#
# Usage: ./install-runner.sh [--host ceres@192.168.0.101] [--remove]
set -eu

host="ceres@192.168.0.101"
remove=0
while [ $# -gt 0 ]; do
    case "$1" in
        --host) host="$2"; shift 2 ;;
        --remove) remove=1; shift ;;
        *) echo "usage: $0 [--host H] [--remove]" >&2; exit 2 ;;
    esac
done

cd "$(dirname "$0")"

if [ "$remove" -eq 1 ]; then
    ssh "$host" '
        systemctl --user stop run-recorder.service 2>/dev/null || true
        systemctl --user disable --now run-control.path 2>/dev/null || true
        rm -f ~/.config/systemd/user/run-recorder.service \
              ~/.config/systemd/user/run-control.path \
              ~/.config/systemd/user/run-control.service \
              ~/.local/bin/run-recorder ~/.local/bin/qml-run-runner \
              ~/.local/bin/run-control \
              ~/.local/share/qml-apps/runner.qml \
              ~/.local/share/applications/runner.desktop
        systemctl --user daemon-reload
        systemctl --user restart asteroid-launcher.service'
    echo "removed runner (recorded traces in ~/.local/share/runs kept)"
    exit 0
fi

ssh "$host" 'mkdir -p ~/.local/bin ~/.config/systemd/user \
    ~/.local/share/qml-apps ~/.local/share/applications ~/.local/share/runs'

# The .desktop Exec= needs absolute paths, and the watch user is not always
# `ceres` — ask the watch where its home is.
home=$(ssh "$host" 'echo $HOME')

scp -q run-recorder.py "$host:.local/bin/run-recorder"
scp -q qml-run-runner "$host:.local/bin/qml-run-runner"
scp -q run-recorder.service "$host:.config/systemd/user/run-recorder.service"
scp -q run-control.sh "$host:.local/bin/run-control"
scp -q run-control.path "$host:.config/systemd/user/run-control.path"
scp -q run-control.service "$host:.config/systemd/user/run-control.service"
scp -q runner.qml "$host:.local/share/qml-apps/runner.qml"

# shellcheck disable=SC2029  # $home is meant to expand here, on the client
ssh "$host" "
    set -e
    chmod 755 ~/.local/bin/run-recorder ~/.local/bin/qml-run-runner ~/.local/bin/run-control
    : > ~/.local/share/runs/command
    printf '%s\n' \
        '[Desktop Entry]' \
        'Type=Application' \
        'Categories=Applications;' \
        'Exec=$home/.local/bin/qml-run-runner $home/.local/share/qml-apps/runner.qml' \
        'Icon=ios-run' \
        'X-Asteroid-Center-Color=#314764' \
        'X-Asteroid-Outer-Color=#07111E' \
        'Name=Runner' \
        > ~/.local/share/applications/runner.desktop
    systemctl --user daemon-reload
    systemctl --user enable --now run-control.path
    systemctl --user restart asteroid-launcher.service"

echo "installed Runner (tile: Runner)"
echo
echo "distance needs a position publisher (see \"Position input\" in README.md):"
ssh "$host" '
    if timeout 3 python3 -c "
import socket
socket.create_connection((\"127.0.0.1\", 10110), timeout=2).close()" 2>/dev/null; then
        echo "  NMEA socket 127.0.0.1:10110: present"
    elif [ -s ~/.local/share/gps-face/coords ]; then
        echo "  NMEA socket: absent, coordinate file: present (fallback)"
    else
        echo "  no position source — runs record heart rate but 0 distance"
    fi'
