#!/usr/bin/env python3
"""run-stats — summarise a Runner trace (the JSONL written by run-recorder.py).

One trace is one run: a `start` line, a stream of `hr` and `fix` lines, and a
`stop` line. Everything here is derived from those lines only, so a trace
pulled off the watch can be read without the watch.

The `fix` lines are raw GPS, not a filtered track: on this watch a stationary
receiver with 1-2 satellites still reports a metre or two of movement every
second, and the recorder's `distance_m` sums all of it. The summary therefore
reports both the recorded distance and how much of it looks like drift, so a
run that never happened cannot be read as a kilometre run.

  scp watch:.local/share/runs/latest.jsonl .
  ./run-stats.py latest.jsonl
  ./run-stats.py --json runs/*.jsonl
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from pathlib import Path

# A fix slower than this is not running; the watch reports ~0.3 km/h of noise
# while sitting on a table.
MOVING_KMH = 3.0


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def clock(seconds: float) -> str:
    s = int(seconds)
    h, m = s // 3600, (s % 3600) // 60
    return f"{h}:{m:02d}:{s % 60:02d}" if h else f"{m}:{s % 60:02d}"


def pace(seconds: float, metres: float) -> str:
    if metres < 50:
        return "--:--"
    p = seconds / (metres / 1000.0)
    return f"{int(p // 60)}:{int(p % 60):02d}"


def summarise(path: Path) -> dict:
    rows = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))

    start = next((r for r in rows if r["type"] == "start"), None)
    stop = next((r for r in rows if r["type"] == "stop"), None)
    fixes = [r for r in rows if r["type"] == "fix"]
    hrs = [r["bpm"] for r in rows if r["type"] == "hr" and r.get("bpm")]

    t0 = start["time"] if start else (rows[0]["time"] if rows else 0.0)
    t1 = stop["time"] if stop else (rows[-1]["time"] if rows else t0)
    elapsed = stop["elapsed_s"] if stop else t1 - t0

    recorded_m = fixes[-1]["distance_m"] if fixes else 0.0

    # Straight-line displacement between the first and last fix, and the extent
    # of the bounding box. For a real run both are large; for drift both are a
    # few tens of metres while `recorded_m` climbs into the hundreds.
    displacement_m = box_m = 0.0
    if len(fixes) >= 2:
        displacement_m = haversine_m(
            fixes[0]["lat"], fixes[0]["lon"], fixes[-1]["lat"], fixes[-1]["lon"]
        )
        lats = [f["lat"] for f in fixes]
        lons = [f["lon"] for f in fixes]
        box_m = max(
            haversine_m(min(lats), min(lons), max(lats), min(lons)),
            haversine_m(min(lats), min(lons), min(lats), max(lons)),
        )

    speeds = [f.get("speed_kmh", 0.0) for f in fixes]
    moving = [f for f in fixes if f.get("speed_kmh", 0.0) >= MOVING_KMH]
    # Fixes land about once a second; count them rather than integrating, so a
    # gap in the trace does not become imaginary moving time.
    moving_s = 0.0
    for prev, cur in zip(fixes, fixes[1:], strict=False):
        dt = cur["time"] - prev["time"]
        if dt <= 5 and cur.get("speed_kmh", 0.0) >= MOVING_KMH:
            moving_s += dt

    bpm = hrs + [f["bpm"] for f in fixes if f.get("bpm")]

    return {
        "file": str(path),
        "started": start.get("iso") if start else None,
        "elapsed_s": round(elapsed, 1),
        "completed": stop is not None,
        "recorded_distance_m": round(recorded_m, 1),
        "displacement_m": round(displacement_m, 1),
        "bbox_m": round(box_m, 1),
        "pace_min_per_km": pace(elapsed, recorded_m),
        "fixes": len(fixes),
        "fix_hz": round(len(fixes) / elapsed, 2) if elapsed else 0.0,
        "sats_seen": sorted({str(f.get("sats", "-")) for f in fixes}),
        "speed_kmh_median": round(statistics.median(speeds), 2) if speeds else 0.0,
        "speed_kmh_max": round(max(speeds), 2) if speeds else 0.0,
        "moving_fixes": len(moving),
        "moving_s": round(moving_s, 1),
        "hr_samples": len(bpm),
        "hr_min": min(bpm) if bpm else None,
        "hr_mean": round(statistics.mean(bpm), 1) if bpm else None,
        "hr_max": max(bpm) if bpm else None,
        # The only honest reading of a trace whose distance is all drift.
        "verdict": (
            "movement"
            if moving_s > 60 and displacement_m > 100
            else "stationary (recorded distance is GPS drift)"
        ),
    }


def render(s: dict) -> str:
    rows = [
        ("file", Path(s["file"]).name),
        ("started", s["started"] or "?"),
        ("elapsed", clock(s["elapsed_s"]) + ("" if s["completed"] else "  (no stop line)")),
        ("recorded distance", f"{s['recorded_distance_m'] / 1000:.2f} km"),
        ("displacement", f"{s['displacement_m']:.0f} m start→end"),
        ("area covered", f"{s['bbox_m']:.0f} m across"),
        ("pace", f"{s['pace_min_per_km']} min/km"),
        (
            "moving time",
            f"{clock(s['moving_s'])} ({s['moving_fixes']} fixes ≥ {MOVING_KMH:g} km/h)",
        ),
        ("speed", f"median {s['speed_kmh_median']:g} km/h, max {s['speed_kmh_max']:g} km/h"),
        (
            "gps",
            f"{s['fixes']} fixes at {s['fix_hz']:g} Hz, satellites {'/'.join(s['sats_seen'])}",
        ),
        (
            "heart rate",
            f"{s['hr_min']}–{s['hr_max']} bpm, mean {s['hr_mean']} ({s['hr_samples']} samples)"
            if s["hr_samples"]
            else "no samples",
        ),
        ("verdict", s["verdict"]),
    ]
    width = max(len(k) for k, _ in rows)
    return "\n".join(f"{k.rjust(width)}  {v}" for k, v in rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="summarise a Runner trace")
    parser.add_argument("traces", nargs="+", type=Path, help="run-recorder .jsonl files")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args()

    summaries = [summarise(p) for p in args.traces]
    if args.json:
        json.dump(summaries, sys.stdout, indent=2)
        print()
    else:
        print("\n\n".join(render(s) for s in summaries))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
