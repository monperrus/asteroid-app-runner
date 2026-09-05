#!/usr/bin/env python3
"""Record a run on the watch: GPS trace + heart rate, and publish live stats.

Two outputs, both under ~/.local/share/runs/:

  <YYYYmmdd-HHMMSS>.jsonl   the trace (one JSON object per sample)
  current                   5-line status file the QML app polls (see below)

Position comes from a coordinate file published by a root service (see
"Position input" in README.md): a uid-1000 process cannot drive the GPS HAL
itself on this watch, so the recorder reads a file instead of talking to the
HAL. Heart rate comes from sensorfw on the system bus via `dbus-send`, so the
recorder needs nothing but the Python standard library.

Status file format (rewritten atomically every second):

    <state running|stopped> <start unix s> <elapsed s>
    <distance m>
    <pace s/km or ->
    <bpm or ->
    <fixed 0|1> <sats or ->
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
# Where the position publisher writes its 3-line coordinate file, and where the
# runs go. Both are overridable so this runs against another publisher, or in a
# test directory, without editing the file.
COORDS = os.environ.get("RUNNER_COORDS") or os.path.join(HOME, ".local/share/gps-face/coords")
RUNS_DIR = os.environ.get("RUNNER_RUNS_DIR") or os.path.join(HOME, ".local/share/runs")

SERVICE = "com.nokia.SensorService"
MANAGER_PATH = "/SensorManager"
HEART_RATE = "hrmsensor"

SAMPLE_SECONDS = 1.0
HEART_RATE_SECONDS = 5.0

# GPS noise gates: a step must be big enough to be real movement, and small
# enough to be physically possible, or it is dropped from the distance total.
MIN_STEP_M = 3.0
MAX_SPEED_MS = 12.0
# Pace is averaged over a trailing window; a whole-run average reacts far too
# slowly to be useful on the wrist.
PACE_WINDOW_S = 60.0
PACE_MIN_DIST_M = 20.0


def dbus(path: str, method: str, *arguments: str) -> str:
    command = [
        "dbus-send", "--system", "--print-reply", f"--dest={SERVICE}",
        path, method, *arguments,
    ]
    result = subprocess.run(command, text=True, capture_output=True, check=False)
    if result.returncode:
        message = result.stderr.strip() or result.stdout.strip() or "unknown D-Bus error"
        raise RuntimeError(f"{' '.join(command)}: {message}")
    return result.stdout


def hrm_start(pid: int) -> int:
    dbus(MANAGER_PATH, "local.SensorManager.loadPlugin", f"string:{HEART_RATE}")
    reply = dbus(
        MANAGER_PATH, "local.SensorManager.requestSensor",
        f"string:{HEART_RATE}", f"int64:{pid}",
    )
    match = re.search(r"\bint32\s+(-?\d+)", reply)
    if not match:
        raise RuntimeError(f"could not obtain a {HEART_RATE} session: {reply.strip()}")
    session = int(match.group(1))
    dbus(f"{MANAGER_PATH}/{HEART_RATE}", "local.HrmSensor.start", f"int32:{session}")
    return session


def hrm_stop(session: int | None, pid: int) -> None:
    if session is None:
        return
    try:
        dbus(f"{MANAGER_PATH}/{HEART_RATE}", "local.HrmSensor.stop", f"int32:{session}")
    finally:
        # Never lose a recording because cleanup raced with sensorfwd.
        with contextlib.suppress(RuntimeError):
            dbus(
                MANAGER_PATH, "local.SensorManager.releaseSensor",
                f"string:{HEART_RATE}", f"int32:{session}", f"int64:{pid}",
            )


def hrm_read() -> int | None:
    reply = dbus(f"{MANAGER_PATH}/{HEART_RATE}", "local.HrmSensor.heartRate")
    bpm = re.search(r"\bint32\s+(-?\d+)", reply)
    if not bpm:
        return None
    value = int(bpm.group(1))
    # sensorfwd reports 0 for the ~10 s of PPG warm-up and whenever the sensor
    # loses skin contact; that is not a heart rate.
    return value if value > 0 else None


def read_coords() -> dict | None:
    """Parse the root publisher's 3-line coordinate file."""
    try:
        with open(COORDS) as handle:
            lines = handle.read().splitlines()
    except OSError:
        return None
    if len(lines) < 3:
        return None
    first = lines[0].split()
    if len(first) < 3:
        return None
    try:
        fixed = first[0] == "1"
        latitude = float(first[1])
        longitude = float(first[2])
    except ValueError:
        return None
    speed = None
    # The publisher writes "-" when it has no speed to report.
    with contextlib.suppress(ValueError, IndexError):
        speed = float(lines[1].split()[0])
    third = lines[2].split()
    sats = third[1] if len(third) > 1 else "-"
    return {
        "fixed": fixed,
        "latitude": latitude,
        "longitude": longitude,
        "speed_kmh": speed,
        "utc": third[0] if third else "-",
        "sats": sats,
    }


def distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Haversine, metres."""
    radius = 6371008.8
    lat1, lon1 = math.radians(a[0]), math.radians(a[1])
    lat2, lon2 = math.radians(b[0]), math.radians(b[1])
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * radius * math.asin(min(1.0, math.sqrt(h)))


def write_status(path: str, lines: list[str]) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as handle:
        handle.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


def main() -> int:
    os.makedirs(RUNS_DIR, exist_ok=True)
    started = time.time()
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(started))
    trace_path = os.path.join(RUNS_DIR, f"{stamp}.jsonl")
    status_path = os.path.join(RUNS_DIR, "current")
    latest = os.path.join(RUNS_DIR, "latest.jsonl")

    stopping = False

    def on_signal(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    pid = os.getpid()
    session = None
    try:
        session = hrm_start(pid)
    except RuntimeError as error:
        print(f"heart rate unavailable: {error}", file=sys.stderr)

    total_m = 0.0
    previous: tuple[float, float] | None = None
    previous_at = started
    bpm: int | None = None
    next_bpm_at = started
    window: list[tuple[float, float]] = [(started, 0.0)]  # (t, cumulative m)
    state = "running"

    with open(trace_path, "w", buffering=1) as trace:
        trace.write(json.dumps({
            "type": "start",
            "time": started,
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(started)) + "Z",
        }) + "\n")
        try:
            if os.path.islink(latest) or os.path.exists(latest):
                os.remove(latest)
            os.symlink(trace_path, latest)
        except OSError:
            pass

        while not stopping:
            now = time.time()

            if now >= next_bpm_at:
                try:
                    bpm = hrm_read()
                except RuntimeError as error:
                    print(f"heart rate read failed: {error}", file=sys.stderr)
                    bpm = None
                next_bpm_at = now + HEART_RATE_SECONDS
                if bpm is not None:
                    trace.write(json.dumps({"type": "hr", "time": now, "bpm": bpm}) + "\n")

            point = read_coords()
            if point and point["fixed"]:
                here = (point["latitude"], point["longitude"])
                step = 0.0
                if previous is not None:
                    step = distance_m(previous, here)
                    elapsed = max(0.001, now - previous_at)
                    if step < MIN_STEP_M or step / elapsed > MAX_SPEED_MS:
                        step = 0.0  # noise, or an implausible jump
                    else:
                        total_m += step
                if previous is None or step > 0.0:
                    previous, previous_at = here, now
                trace.write(json.dumps({
                    "type": "fix",
                    "time": now,
                    "lat": here[0],
                    "lon": here[1],
                    "speed_kmh": point["speed_kmh"],
                    "sats": point["sats"],
                    "distance_m": round(total_m, 1),
                    "bpm": bpm,
                }) + "\n")

            window.append((now, total_m))
            while len(window) > 2 and now - window[0][0] > PACE_WINDOW_S:
                window.pop(0)
            span_s = now - window[0][0]
            span_m = total_m - window[0][1]
            pace = "-"
            if span_m >= PACE_MIN_DIST_M and span_s > 0:
                pace = str(int(span_s / (span_m / 1000.0)))

            write_status(status_path, [
                f"{state} {int(started)} {int(now - started)}",
                f"{total_m:.1f}",
                pace,
                str(bpm) if bpm else "-",
                f"{1 if point and point['fixed'] else 0} {point['sats'] if point else '-'}",
            ])
            time.sleep(SAMPLE_SECONDS)

        ended = time.time()
        trace.write(json.dumps({
            "type": "stop",
            "time": ended,
            "elapsed_s": int(ended - started),
            "distance_m": round(total_m, 1),
        }) + "\n")

    write_status(status_path, [
        f"stopped {int(started)} {int(time.time() - started)}",
        f"{total_m:.1f}",
        "-",
        str(bpm) if bpm else "-",
        "0 -",
    ])
    hrm_stop(session, pid)
    return 0


if __name__ == "__main__":
    sys.exit(main())
