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
import socket
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
# Where the position publisher writes its 3-line coordinate file, and where the
# runs go. Both are overridable so this runs against another publisher, or in a
# test directory, without editing the file.
COORDS = os.environ.get("RUNNER_COORDS") or os.path.join(HOME, ".local/share/gps-face/coords")
RUNS_DIR = os.environ.get("RUNNER_RUNS_DIR") or os.path.join(HOME, ".local/share/runs")
# Preferred position input: the NMEA socket every Qt app can read as well.
# "" disables it and leaves only the coordinate file.
NMEA_ADDRESS = os.environ.get("RUNNER_NMEA", "127.0.0.1:10110")

SERVICE = "com.nokia.SensorService"
MANAGER_PATH = "/SensorManager"
HEART_RATE = "hrmsensor"

SAMPLE_SECONDS = 1.0
HEART_RATE_SECONDS = 5.0

# GPS noise gates: a step must be big enough to be real movement, and small
# enough to be physically possible, or it is dropped from the distance total.
MIN_STEP_M = 3.0
MAX_SPEED_MS = 12.0
# A fix's distance counts only at this HDOP or better: the first fixes after a
# start can come from 3-5 satellites at HDOP 4-17 (asteroid-sawfish-gps series,
# 2026-11-29) and jump tens of metres. Still recorded, just not summed.
MAX_HDOP = 5.0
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
    # Never fail a finished recording because cleanup raced with sensorfwd.
    # This guard used to cover only releaseSensor, with the stop call above it
    # inside a try/finally -- which runs the cleanup and then re-raises. On
    # 2026-09-06 a run ended with the battery going flat, sensorfw was already
    # gone, and HrmSensor.stop raised ServiceUnknown: the trace was complete
    # and closed, but the unit still exited 1/FAILURE. By this point the trace
    # and the status file are already written, so there is nothing left worth
    # failing over.
    for path, method in (
        (f"{MANAGER_PATH}/{HEART_RATE}", "local.HrmSensor.stop"),
        (MANAGER_PATH, "local.SensorManager.releaseSensor"),
    ):
        arguments = (
            (f"int32:{session}",) if method.endswith("stop") else
            (f"string:{HEART_RATE}", f"int32:{session}", f"int64:{pid}")
        )
        with contextlib.suppress(RuntimeError):
            dbus(path, method, *arguments)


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


def nmea_ok(sentence: str) -> bool:
    """True if the sentence carries no checksum, or a checksum that matches."""
    if "*" not in sentence:
        return True
    body, _, given = sentence[1:].partition("*")
    checksum = 0
    for character in body:
        checksum ^= ord(character)
    return given[:2].upper() == f"{checksum:02X}"


def nmea_degrees(raw: str, hemisphere: str) -> float | None:
    """ddmm.mmmm + N/S/E/W -> signed decimal degrees."""
    try:
        value = float(raw)
    except ValueError:
        return None
    degrees = int(value / 100)
    result = degrees + (value - 100 * degrees) / 60
    return -result if hemisphere in ("S", "W") else result


class NmeaSource:
    """The position feed the rest of AsteroidOS can use too.

    `gps-nmea-socket.service` (see ../app-gps-test/) serves the GPS HAL's raw
    NMEA on 127.0.0.1:10110, which is what a stock Qt `PositionSource` consumes
    on this watch. Reading the same socket means the recorder and any QML app
    share one interface instead of this app's private coordinate file, and it
    updates at the receiver's 1 Hz rather than the file's 2 s.

    Everything is best-effort: if the socket is not there, `poll()` returns
    None for ever and the caller falls back to the coordinate file.
    """

    def __init__(self, address: str) -> None:
        host, _, port = address.rpartition(":")
        self.address = (host or "127.0.0.1", int(port or 10110))
        self.socket: socket.socket | None = None
        self.next_attempt = 0.0
        self._buffer = ""
        self._point: dict | None = None

    def _connect(self, now: float) -> None:
        if now < self.next_attempt:
            return
        self.next_attempt = now + 10.0
        try:
            connection = socket.create_connection(self.address, timeout=2)
        except OSError:
            return
        connection.setblocking(False)
        self.socket = connection
        self._buffer = ""

    def _drop(self) -> None:
        if self.socket is not None:
            self.socket.close()
        self.socket = None
        self._point = None

    def poll(self) -> dict | None:
        """Latest position, or None if the feed is unavailable."""
        now = time.time()
        if self.socket is None:
            self._connect(now)
            if self.socket is None:
                return None
        try:
            chunk = self.socket.recv(8192)
            if not chunk:      # the publisher went away
                self._drop()
                return None
            self._buffer += chunk.decode("ascii", "replace")
        except BlockingIOError:
            pass
        except OSError:
            self._drop()
            return None

        # Keep the buffer bounded: a stalled reader must not grow it for ever.
        lines = self._buffer.split("\n")
        self._buffer = lines.pop()[-1024:]
        for line in lines:
            self._consume(line.strip())
        return self._point

    def _consume(self, sentence: str) -> None:
        if not sentence.startswith("$") or not nmea_ok(sentence):
            return
        fields = sentence.split("*")[0].split(",")
        kind = fields[0][3:]           # $GNRMC / $GPRMC -> RMC
        if kind == "RMC" and len(fields) >= 8:
            latitude = nmea_degrees(fields[3], fields[4])
            longitude = nmea_degrees(fields[5], fields[6])
            fixed = fields[2] == "A" and latitude is not None and longitude is not None
            speed = None
            with contextlib.suppress(ValueError):
                # knots -> km/h, and a phantom crawl while standing still is
                # reported as a standstill, like the coordinate publisher does.
                speed = max(0.0, float(fields[7]) * 1.852)
                speed = 0.0 if speed < 0.1 else round(speed, 1)
            previous = self._point or {}
            self._point = {
                "fixed": fixed,
                "latitude": latitude if fixed else 0.0,
                "longitude": longitude if fixed else 0.0,
                "speed_kmh": speed,
                "utc": fields[1][:6] or "-",
                "sats": previous.get("sats", "-"),
                "hdop": previous.get("hdop"),
            }
        elif kind == "GGA" and len(fields) >= 8 and self._point is not None:
            # Satellites used and HDOP, published by the same receiver a moment later.
            self._point["sats"] = fields[7] or "-"
            hdop = None
            with contextlib.suppress(ValueError, IndexError):
                hdop = float(fields[8])
            self._point["hdop"] = hdop


def step_counts(step_m: float, elapsed_s: float, hdop: float | None) -> bool:
    """Whether a step between two fixes adds to the distance.

    Too short is noise, too fast is a jump, and a fix worse than MAX_HDOP is
    not trusted; no HDOP (the coordinate-file source) is not held against it.
    """
    if hdop is not None and hdop > MAX_HDOP:
        return False
    return step_m >= MIN_STEP_M and step_m / max(0.001, elapsed_s) <= MAX_SPEED_MS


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


def gps_record(now: float, point: dict | None, source: str) -> dict:
    """Describe the current GPS acquisition state for the trace.

    Valid fixes already get their own ``fix`` records.  This smaller record
    makes a zero-fix run diagnosable: it tells a missing publisher apart from
    a receiver that was alive but had no satellite solution.
    """
    return {
        "type": "gps",
        "time": now,
        "fixed": bool(point and point["fixed"]),
        "source": source,
        "sats": point["sats"] if point else "-",
    }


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
    nmea = NmeaSource(NMEA_ADDRESS) if NMEA_ADDRESS else None
    last_gps_state: tuple[bool, str, str] | None = None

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

            # The NMEA socket is the shared interface and the fresher one; the
            # coordinate file is the fallback for a watch that has only the
            # older publisher installed.
            point = nmea.poll() if nmea else None
            source = "nmea" if point is not None else "unavailable"
            if point is None:
                point = read_coords()
                source = "coords" if point is not None else "unavailable"
            gps_state = (bool(point and point["fixed"]), source, point["sats"] if point else "-")
            if gps_state != last_gps_state:
                trace.write(json.dumps(gps_record(now, point, source)) + "\n")
                last_gps_state = gps_state
            if point and point["fixed"]:
                here = (point["latitude"], point["longitude"])
                step = 0.0
                if previous is not None:
                    step = distance_m(previous, here)
                    if step_counts(step, now - previous_at, point.get("hdop")):
                        total_m += step
                    else:
                        step = 0.0  # noise, a jump, or a poor fix
                if previous is None or step > 0.0:
                    previous, previous_at = here, now
                trace.write(json.dumps({
                    "type": "fix",
                    "time": now,
                    "lat": here[0],
                    "lon": here[1],
                    "speed_kmh": point["speed_kmh"],
                    "sats": point["sats"],
                    "hdop": point.get("hdop"),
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
