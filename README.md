# Runner — a running app for AsteroidOS

A GPS + heart-rate running app for [AsteroidOS](https://asteroidos.org),
developed on a **Huawei Watch 2** (`sawfish`, 390×390 round screen, Qt 6).
It shows pace, distance, time and live heart rate while you run, and records
every run to the watch as JSON Lines.

<img src="doc/screenshot-idle.png" width="260" alt="Runner, idle, showing pace, distance, time and the START button">

The app is ~400 lines of QML plus a ~250-line Python recorder — no
cross-compiler, no SDK, no build step. Everything is a plain file copied onto
the watch by `install-runner.sh`.

```
      5:12          <- pace, min/km: the number you steer a run by
     min/km
  2.04     10:01
   km       time
  142 bpm
   ( START )        <- green; STOP in red while recording
```

Nothing is recorded until START is pressed. The button is inert for the first
700 ms so the tap that opens the tile cannot start a run by itself.

**Starting is a tap; stopping is a one-second hold.** The button reads `HOLD`
while you press it, and a plain tap during a run answers "hold to stop" rather
than doing anything. This is not decoration: on 2026-09-06 a single stray touch
ended a 94-minute run, and because the only feedback was the word "stopped" it
went unnoticed for eight minutes. The 700 ms arming timer does not help there —
it fires once at launch and then stays armed for the rest of the session.

## Requirements

- AsteroidOS (developed against nightlies on `sawfish`), with
  `qtdeclarative-tools` for the on-watch `/usr/bin/qml`.
- Python 3 on the watch — stdlib only, the recorder installs no packages.
- `sensorfw` with the `hrmsensor` plugin, for heart rate.
- A **position publisher** writing the coordinate file described below. See
  [Position input](#position-input) — without it a run still records heart
  rate, but zero distance.
- On the host: `ssh`/`scp` access to the watch (any AsteroidOS transport —
  USB networking, WiFi, or `adb`-forwarded ssh).

## Install

```sh
./install-runner.sh                     # default host ceres@192.168.0.101
./install-runner.sh --host me@watch     # any user, any address
./install-runner.sh --remove            # uninstall (recorded runs are kept)
```

It copies six files onto the watch, enables the units, writes a `.desktop`
tile and restarts the launcher. Then: drawer → **Runner** → **START**.

To check an install, run [`check-runner.sh`](check-runner.sh) **on the watch**
(over ssh, `adb shell` or a serial/BLE shell). It prints one PASS/FAIL line per
link of the chain — files, unit, session bus, both start paths, the coordinate
file, sensorfw, a real start/stop — and finally launches the app for 5 s and
prints any QML errors.

## How it works

Two device constraints shape the whole design:

- **GPS needs uid 0.** A uid-1000 process on this watch gets the HAL loaded
  and a `SESSION_BEGIN`, then zero NMEA. Position therefore comes from a root
  service that publishes a small coordinate file, which the recorder reads.
- **GPS is off by default.** That root service (`gps-nmea-daemon.service`) is
  disabled and stopped; a run is the only thing that powers the receiver up.
  The user unit starts it in `ExecStartPre` and stops it in `ExecStopPost`
  (via `sudo`, the watch's `ceres` account has an empty password), so even a
  crashed run can't leave the GPS burning battery.
- **A QML app cannot spawn a process.** So recording is a systemd **user**
  unit, and the app reaches it two independent ways (both issued on every
  tap): `StartUnit`/`StopUnit` on systemd's session bus via `Nemo.DBus`, and
  one word written to a command file, which a `.path` unit turns into the same
  `systemctl` call. Starting an already-active unit is a no-op, so doing both
  is harmless — and a run started by either path is reported by the status
  file, which clears any error the other path raised.

```
position publisher (root)       ──►  ~/.local/share/gps-face/coords
sensorfw hrmsensor (system bus) ──►  run-recorder (systemd user unit)
                                        │
                          ┌─────────────┴──────────────┐
                          ▼                            ▼
        ~/.local/share/runs/<stamp>.jsonl      ~/.local/share/runs/current
                    (the trace)                  (5-line live status)
                                                        │ polled at 1 Hz
                                                        ▼
                                                   runner.qml
```

Because the run belongs to the unit and not to the app, **recording continues
when you leave the app**: back to the watchface, screen blanked, app killed —
the trace keeps growing. Reopen the Runner tile to see the run in progress and
to stop it (the app reads the status file on launch, so it comes back green
with the run's real elapsed time). From a shell,
`systemctl --user stop run-recorder.service` stops it just as cleanly.

The app never holds the screen on: during a run it blanks as it does when
idle. The display is the largest part of what a run costs. The launcher,
however, closes the foreground app 5 s after the screen goes off
(asteroid-launcher `compositor.qml`, `delayTimer`), so a press on the button
wakes the watch on the watchface, not on the run: reopen the Runner tile to
see the run, which kept recording (2026-12-13).

With the screen blanked the watch suspends within seconds unless something
holds it awake, and a suspended watch gets no NMEA and runs no recorder: a
run on 2026-09-08 lost 10.5 of its 31 minutes in five gaps (the longest
7 min). `gps-nmea-daemon` therefore holds a kernel wakelock for as long as it
runs, i.e. for the run. The price, by the coulomb counter on a 25-min outdoor
run (2026-12-13, GPS and heart rate, battery at 14 °C at the end): about
51 mA with the screen off and 80 mA in the first minutes with it on, 55 mA
over the run, some 7.5 h on a full battery. (asteroid-sawfish-gps, "Power",
measured about 75 mA on 2026-11-29, before the receiver was switched off
between sessions.) When the run stops, the daemon
switches the receiver off in the sensor hub: before 2026-11-30 it stayed on
and kept the watch from sleeping, about 80 mA, after every run.

A forgotten run is capped at **6 h** (`RuntimeMaxSec=`): GPS plus the PPG
sensor, on an awake watch, is the watch's heaviest drain. The cap sends the
same SIGTERM as STOP, so the trace is still closed properly.

## Files

| File | Purpose |
|---|---|
| `runner.qml` | the app: pace / distance / time / bpm and the START-STOP button |
| `run-recorder.py` | the recorder, deployed as `~/.local/bin/run-recorder` |
| `plot-runs.py` | renders traces onto an interactive OpenStreetMap page: speed as colour and as vectors |
| `run-recorder.service` | systemd **user** unit the app starts and stops |
| `run-control.sh` + `.path` + `.service` | the fallback start path: a `.path` unit turns `runs/command` into a `systemctl` call, with no polling daemon |
| `qml-run-runner` | `/usr/bin/qml` plus the XHR file permissions and XDG/D-Bus fallbacks |
| `install-runner.sh` | host installer (`--remove` to uninstall) |
| `check-runner.sh` | on-watch diagnostic, PASS/FAIL per link |
| `run-stats.py` | host-side summary of a recorded trace |
| `mapmatch-run.py` | host-side: the run's length on the map, its trace matched onto OpenStreetMap ways, next to the recorded and speed-integrated distances |

## Position input

Two sources, tried in that order.

**NMEA over TCP (preferred).** The recorder connects to `127.0.0.1:10110` —
the IANA port for NMEA-0183 — and parses `$..RMC` / `$..GGA`. This is the same
interface Qt's positioning plugin reads, so one publisher serves this app and
any stock QML app on the device:

```qml
PositionSource {
    name: "nmea"
    PluginParameter { name: "nmea.source"; value: "socket://127.0.0.1:10110" }
}
```

Set `RUNNER_NMEA` to another `host:port`, or to the empty string to disable it.
Nothing listening is not an error: the recorder retries every 10 s and uses the
fallback meanwhile.

**A coordinate file (fallback).** One file, rewritten by a publisher of your
choice:

```
<fixed 0|1> <latitude> <longitude>
<speed km/h or ->
<UTC hhmmss or -> <satellites or ->
```

Default path `~/.local/share/gps-face/coords`, overridable with
`RUNNER_COORDS`. Anything that writes those three lines works. The recorder
tolerates a missing, empty or half-written file: it simply records no position
for that second.

Either way a **root** publisher is needed on `sawfish`: the GPS HAL only
streams for uid 0, so a uid-1000 process cannot drive the receiver itself.

`RUNNER_RUNS_DIR` likewise moves the output directory, which is what makes the
recorder runnable on a desktop for testing.

## Data on disk

Under `~/.local/share/runs/`:

- **`<YYYYmmdd-HHMMSS>.jsonl`** — one run, one JSON object per line:
  `start`, GPS-acquisition changes (`gps`: source, fixed/no-fix, satellites),
  then `fix` (lat, lon, GPS speed, satellites, cumulative distance, current
  bpm) and `hr` records, then `stop` with the totals. A trace with zero fixes
  therefore distinguishes an unavailable publisher from a receiver that had
  no satellite solution.
  `latest.jsonl` symlinks the most recent run.
- **`current`** — live status, rewritten atomically every second; the app's
  only input:

```
<running|stopped> <start unix s> <elapsed s>
<distance m>
<pace s/km or ->
<bpm or ->
<fixed 0|1> <sats or ->
```

Pull a run to the host and summarise it:

```sh
scp watch:.local/share/runs/latest.jsonl .
./run-stats.py latest.jsonl          # --json for machine-readable output
```

```
          started  2026-09-01T00:00:00Z
          elapsed  10:01
recorded distance  2.04 km
     displacement  2034 m start→end
     area covered  2034 m across
             pace  4:54 min/km
      moving time  9:59 (600 fixes ≥ 3 km/h)
            speed  median 12.2 km/h, max 12.2 km/h
              gps  600 fixes at 1 Hz, satellites 9
       heart rate  147–153 bpm, mean 150.0 (720 samples)
          verdict  movement
```

`run-stats.py` prints displacement and bounding box next to the recorded
distance on purpose: with 1–2 satellites indoors, a watch lying still still
accumulates several hundred metres an hour of GPS drift, and the recorder sums
it. A summary that showed distance alone would report that as a run.

To check the distance against the map, match the trace onto OpenStreetMap
ways (this sends the run's bounding box to openstreetmap.org; `--save-osm`
then `--osm FILE` work offline):

```sh
./mapmatch-run.py latest.jsonl       # --json, --every S (default 10 s between fixes)
```

```
   on the map  4.40 km  (141/141 fixes on a way, one per 10 s)
     recorded  4.25 km  -3.3 %
  GPS speed×t  3.83 km  -12.8 %
```

The matcher is a hidden Markov model (Newson & Krumm 2009): fixes lie near a
way, and consecutive fixes are joined by a route about as long as the straight
line between them. On fictional street grids with 5 m of noise, including a
sidewalk 8 m from its road, it is within 3 % of the true length (tests).

## Measurement details

- **Distance** — haversine between consecutive fixes, counting a step only if
  it is ≥ 3 m (below that is receiver noise), implies ≤ 12 m/s, and the fix's
  HDOP is ≤ 5: the first fixes after a start can come from 3–5 satellites at
  HDOP 4–17 and jump tens of metres. Every fix is still recorded, with its
  `hdop`; only the sum skips poor ones.
- **First fix** — `gps-nmea-daemon` injects public GPS broadcast ephemeris
  at start (fetched over the watch's network), so a start without recent
  orbit data fixes in about 5 s instead of 30 s to minutes; a hot start takes
  about 1 s ([asteroid-sawfish-gps](https://github.com/monperrus/asteroid-sawfish-gps)).
  Without network it falls back to the plain start.
- **Pace** — over a trailing 60 s window, not the whole run, so it reacts on
  the wrist; `--:--` until the window holds ≥ 20 m.
- **Heart rate** — sensorfw `local.HrmSensor` on the system bus, polled every
  5 s through `dbus-send` so the recorder needs no Python D-Bus binding.
  sensorfwd returns 0 during the ~10 s PPG warm-up and whenever skin contact
  is lost; those are recorded as no reading, never as a 0 bpm sample.
- **The clock** ticks locally from the run's start timestamp so it advances
  smoothly at 1 Hz. If the recorder's own published elapsed time falls more
  than 10 s behind, the app says `recorder stalled` rather than letting the
  local clock pretend the run is healthy.

With no run in progress the app shows `--:-- / 0.00 / 0:00 / -- bpm / ready`.
It deliberately does *not* show the numbers left in the status file by an
earlier run: a stale frozen clock reads as a broken app.

## Development

The app is a plain `.qml` file interpreted on the watch, so the edit loop is
`scp` (or `adb push`) and relaunch — there is nothing to build. The Python
parts are stdlib-only and tested on the host:

```sh
pip install pytest ruff mypy
pytest            # unit tests, no watch needed
ruff check .
mypy run-recorder.py run-stats.py mapmatch-run.py
```

CI runs those plus `shellcheck` and `systemd-analyze verify` on the units.

Two hard-won QML notes for anyone writing an AsteroidOS app:

1. **Use a fullscreen `Window` as the root**, not a bare `Application`.
   `/usr/bin/qml` gives a bare root item its default 500×500 window; on a
   390×390 watch that puts a bottom-anchored control ~75 px below the visible
   area, where it is invisible *and* untappable. This looked exactly like a
   broken D-Bus call for a long time — the taps simply never reached a handler.
2. **Give the app one explicit, labelled button**, not a full-screen tap area:
   the tap that launches the tile would otherwise start a run by itself, and an
   icon-only button is easy to miss on a round screen.

## Status

Verified on the watch: recorder start/stop through both paths, trace and final
`stop` record on SIGTERM, live heart-rate streaming, recording surviving the
app being closed and resuming on reopen, and the app's own error states
(`no fix`, `recorder stalled`). Distance, against the map: a 25-min run on
2026-12-13 recorded 4.25 km for 4.40 km of matched route (−3.3 %), while the
receiver's speed integrated over time gave 3.83 km (−12.8 %), so the recorder
sums positions rather than speeds.

## License

MIT — see [LICENSE](LICENSE).
