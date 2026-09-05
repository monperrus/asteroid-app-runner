#!/bin/sh
# run-control — apply a start/stop command written by the Runner app.
#
# Triggered by run-control.path when ~/.local/share/runs/command changes. This
# is the fallback for starting a run when the app's D-Bus call to systemd does
# not work: a QML app cannot spawn a process, but it can write a file.
set -u

file="$HOME/.local/share/runs/command"
[ -f "$file" ] || exit 0

read -r command stamp _rest < "$file" || exit 0

now=$(date +%s)
case "${stamp:-}" in ''|*[!0-9]*) stamp=$now ;; esac
# A command file left over from an earlier session must not start a run when
# the path unit first arms itself at login.
[ $((now - stamp)) -le 60 ] || exit 0

case "$command" in
    start) exec systemctl --user --no-block start run-recorder.service ;;
    stop)  exec systemctl --user --no-block stop run-recorder.service ;;
    *)     exit 0 ;;
esac
