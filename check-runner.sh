#!/bin/sh
# check-runner.sh — run ON THE WATCH (ssh, adb or the BLE shell) to find out
# which link of the Runner chain is broken. Prints one PASS/FAIL line per link,
# no arguments, safe to run at any time.
#
#   scp check-runner.sh watch:  &&  ssh watch './check-runner.sh'
#   ...or paste it into the BLE shell and run it.
set -u

ok=0
fail=0
say() { echo "$1 $2"; [ "$1" = "PASS" ] && ok=$((ok+1)) || fail=$((fail+1)); }

echo "== files =="
for f in ~/.local/bin/run-recorder ~/.local/bin/qml-run-runner \
         ~/.local/bin/run-control \
         ~/.local/share/qml-apps/runner.qml \
         ~/.config/systemd/user/run-recorder.service \
         ~/.config/systemd/user/run-control.path \
         ~/.config/systemd/user/run-control.service \
         ~/.local/share/applications/runner.desktop; do
    [ -e "$f" ] && say PASS "exists $f" || say FAIL "MISSING $f"
done
for f in ~/.local/bin/run-recorder ~/.local/bin/qml-run-runner ~/.local/bin/run-control; do
    [ -x "$f" ] && say PASS "executable $f" || say FAIL "NOT EXECUTABLE $f"
done

echo "== unit =="
if systemctl --user cat run-recorder.service >/dev/null 2>&1; then
    say PASS "unit is loadable"
else
    say FAIL "systemd --user cannot load run-recorder.service"
fi
echo "  state: $(systemctl --user is-active run-recorder.service 2>&1)"

echo "== session bus (this is what the app's play button uses) =="
# LoadUnit, not GetUnit: GetUnit fails for a unit that is merely not loaded
# right now, which reported a working session bus as broken.
if busctl --user call org.freedesktop.systemd1 /org/freedesktop/systemd1 \
        org.freedesktop.systemd1.Manager LoadUnit s run-recorder.service \
        >/dev/null 2>&1; then
    say PASS "systemd1 reachable on the session bus"
else
    say FAIL "systemd1 NOT reachable on the session bus (StartUnit will fail)"
    echo "  DBUS_SESSION_BUS_ADDRESS=${DBUS_SESSION_BUS_ADDRESS:-unset}"
fi

echo "== command-file fallback (the app's second start path) =="
if [ "$(systemctl --user is-active run-control.path 2>&1)" = "active" ]; then
    say PASS "run-control.path is watching the command file"
    if [ "$(systemctl --user is-active run-recorder.service 2>&1)" != "active" ]; then
        echo "start $(date +%s)" > ~/.local/share/runs/command
        sleep 4
        if [ "$(systemctl --user is-active run-recorder.service)" = "active" ]; then
            say PASS "a command file starts a run"
            echo "stop $(date +%s)" > ~/.local/share/runs/command
            sleep 3
            [ "$(systemctl --user is-active run-recorder.service)" = "inactive" ] \
                && say PASS "a command file stops a run" \
                || say FAIL "command file did not stop the run"
        else
            say FAIL "command file did not start a run"
            journalctl --user -u run-control.service -n 10 --no-pager 2>/dev/null | sed 's/^/    /'
        fi
    else
        echo "  a run is in progress, not testing the fallback"
    fi
else
    say FAIL "run-control.path not active (systemctl --user enable --now run-control.path)"
fi

echo "== position publisher (distance depends on it) =="
nmea="${RUNNER_NMEA:-127.0.0.1:10110}"
nmea_ok=0
if [ -n "$nmea" ] && sentences=$(timeout 5 python3 -c '
import socket, sys
host, _, port = sys.argv[1].rpartition(":")
try:
    s = socket.create_connection((host or "127.0.0.1", int(port)), timeout=3)
    s.settimeout(3)
    print(s.recv(200).decode("ascii", "replace").splitlines()[0])
except Exception as error:
    sys.exit(str(error))
' "$nmea" 2>/dev/null); then
    say PASS "NMEA socket $nmea"
    echo "  first sentence: $sentences"
    nmea_ok=1
else
    echo "  no NMEA socket on $nmea (gps-nmea-daemon.service)"
fi

coords="${RUNNER_COORDS:-$HOME/.local/share/gps-face/coords}"
if [ -s "$coords" ]; then
    say PASS "coordinate file $coords"
    echo "  coords: $(tr '\n' ' ' < "$coords" 2>/dev/null)"
elif [ "$nmea_ok" -eq 1 ]; then
    echo "  no coordinate file at $coords, but the NMEA socket covers it"
else
    say FAIL "no position source at all — runs record HR but 0 distance"
fi

echo "== heart rate sensor =="
if dbus-send --system --print-reply --dest=com.nokia.SensorService \
        /SensorManager local.SensorManager.loadPlugin string:hrmsensor \
        >/dev/null 2>&1; then
    say PASS "sensorfw reachable"
else
    say FAIL "sensorfw (com.nokia.SensorService) not reachable"
fi

echo "== live start/stop =="
before=$(systemctl --user is-active run-recorder.service 2>&1)
if [ "$before" = "active" ]; then
    echo "  a run is already in progress, not touching it"
else
    systemctl --user start run-recorder.service 2>&1
    sleep 4
    if [ "$(systemctl --user is-active run-recorder.service)" = "active" ]; then
        say PASS "recorder starts"
        echo "  status file:"; sed 's/^/    /' ~/.local/share/runs/current
        systemctl --user stop run-recorder.service
        sleep 2
        [ "$(systemctl --user is-active run-recorder.service)" = "inactive" ] \
            && say PASS "recorder stops" || say FAIL "recorder did not stop"
    else
        say FAIL "recorder did not start"
        journalctl --user -u run-recorder.service -n 15 --no-pager 2>/dev/null | sed 's/^/    /'
    fi
fi

echo "== app launch (5 s, prints QML errors) =="
QML_XHR_ALLOW_FILE_READ=1 QT_QPA_PLATFORM=wayland \
    timeout 5 /usr/bin/qml ~/.local/share/qml-apps/runner.qml 2>&1 |
    grep -viE 'locale|utf-8|reconfigure|for more information|virtualkeyboard' |
    sed 's/^/    /'

echo
echo "$ok passed, $fail failed"
[ "$fail" -eq 0 ] || exit 1
