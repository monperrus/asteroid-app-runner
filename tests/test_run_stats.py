"""Tests for run-stats.py, against a synthetic trace with no personal data."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "sample-run.jsonl"


def _load():
    """Import run-stats.py, whose name is not a valid module name."""
    spec = importlib.util.spec_from_file_location("run_stats", ROOT / "run-stats.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["run_stats"] = module
    spec.loader.exec_module(module)
    return module


run_stats = _load()


def test_haversine_matches_a_known_distance():
    # One degree of latitude is ~111.2 km anywhere on the globe.
    assert run_stats.haversine_m(0.0, 0.0, 1.0, 0.0) == pytest.approx(111195, rel=1e-3)
    assert run_stats.haversine_m(51.4778, -0.0015, 51.4778, -0.0015) == 0.0


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(0, "0:00"), (59, "0:59"), (60, "1:00"), (601, "10:01"), (3661, "1:01:01")],
)
def test_clock(seconds, expected):
    assert run_stats.clock(seconds) == expected


def test_pace_needs_distance():
    assert run_stats.pace(600, 10) == "--:--"      # too short to mean anything
    assert run_stats.pace(600, 2000) == "5:00"


def test_summary_of_a_real_run():
    s = run_stats.summarise(FIXTURE)
    assert s["completed"] is True
    assert s["elapsed_s"] == 601
    assert s["recorded_distance_m"] == pytest.approx(2040.0)
    # A straight run: what the recorder summed and the start-to-end distance
    # agree to within the haversine's own rounding.
    assert s["displacement_m"] == pytest.approx(2040.0, rel=0.01)
    assert s["pace_min_per_km"] == "4:54"
    assert s["hr_min"] == 147 and s["hr_max"] == 153
    assert s["verdict"] == "movement"


def test_drift_is_not_reported_as_a_run(tmp_path):
    """A watch lying still accumulates distance; the summary must say so."""
    trace = tmp_path / "drift.jsonl"
    lines = ['{"type": "start", "time": 1000.0, "iso": "2026-01-01T00:00:00Z"}']
    for i in range(1, 300):
        lat = 51.47780 + (0.00002 if i % 2 else -0.00002)
        lines.append(
            json.dumps({
                "type": "fix", "time": 1000.0 + i, "lat": lat, "lon": -0.0015,
                "speed_kmh": 0.3, "sats": "1", "distance_m": round(i * 3.2, 1), "bpm": 70,
            })
        )
    lines.append('{"type": "stop", "time": 1300.0, "elapsed_s": 300, "distance_m": 956.8}')
    trace.write_text("\n".join(lines) + "\n")

    s = run_stats.summarise(trace)
    assert s["recorded_distance_m"] > 900       # the recorder summed a kilometre
    assert s["displacement_m"] < 10             # but it never went anywhere
    assert s["moving_s"] == 0.0
    assert s["verdict"].startswith("stationary")


def test_trace_without_a_stop_line(tmp_path):
    """A run killed mid-flight still summarises, and says it is unfinished."""
    trace = tmp_path / "partial.jsonl"
    trace.write_text(
        '{"type": "start", "time": 1000.0, "iso": "2026-01-01T00:00:00Z"}\n'
        '{"type": "hr", "time": 1010.0, "bpm": 120}\n'
    )
    s = run_stats.summarise(trace)
    assert s["completed"] is False
    assert s["elapsed_s"] == 10.0
    assert s["hr_mean"] == 120.0
    assert s["recorded_distance_m"] == 0.0
