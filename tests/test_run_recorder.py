"""Tests for the parts of run-recorder.py that do not need the watch.

The D-Bus and sensor paths are exercised on the device by check-runner.sh; what
is unit-testable here is the parsing of the coordinate file, the distance
maths, and the atomic status write the QML app depends on.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location("run_recorder", ROOT / "run-recorder.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["run_recorder"] = module
    spec.loader.exec_module(module)
    return module


run_recorder = _load()


def write_coords(tmp_path: Path, text: str, monkeypatch) -> Path:
    path = tmp_path / "coords"
    path.write_text(text)
    monkeypatch.setattr(run_recorder, "COORDS", str(path))
    return path


def test_read_coords_parses_a_fix(tmp_path, monkeypatch):
    write_coords(tmp_path, "1 51.47780 -0.00150\n12.2\n083015 9\n", monkeypatch)
    point = run_recorder.read_coords()
    assert point == {
        "fixed": True,
        "latitude": 51.4778,
        "longitude": -0.0015,
        "speed_kmh": 12.2,
        "utc": "083015",
        "sats": "9",
    }


def test_read_coords_without_a_fix(tmp_path, monkeypatch):
    write_coords(tmp_path, "0 0 0\n-\n- -\n", monkeypatch)
    point = run_recorder.read_coords()
    assert point is not None and point["fixed"] is False
    assert point["speed_kmh"] is None      # "-" is not a speed


@pytest.mark.parametrize(
    "text",
    ["", "1 51.4778\n", "garbage\nlines\nhere\n", "1 nan-ish -0.0015\n-\n- -\n"],
)
def test_read_coords_survives_a_broken_file(tmp_path, monkeypatch, text):
    """The publisher writes this file concurrently; a half-written one is normal."""
    write_coords(tmp_path, text, monkeypatch)
    assert run_recorder.read_coords() is None


def test_read_coords_when_the_publisher_is_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(run_recorder, "COORDS", str(tmp_path / "nope"))
    assert run_recorder.read_coords() is None


def test_distance_is_haversine_metres():
    assert run_recorder.distance_m((0.0, 0.0), (1.0, 0.0)) == pytest.approx(111195, rel=1e-3)
    assert run_recorder.distance_m((51.4778, -0.0015), (51.4778, -0.0015)) == 0.0


def test_status_write_is_atomic(tmp_path):
    """The app polls this file at 1 Hz; it must never read a half-written one."""
    status = tmp_path / "current"
    run_recorder.write_status(str(status), ["running 100 5", "42.0", "300", "150", "1 9"])
    assert status.read_text() == "running 100 5\n42.0\n300\n150\n1 9\n"
    run_recorder.write_status(str(status), ["stopped 100 9", "80.0", "-", "-", "0 -"])
    assert status.read_text().splitlines()[0] == "stopped 100 9"
    assert not list(tmp_path.glob("*.tmp"))


def test_noise_gates_are_the_documented_ones():
    # Changing these changes recorded distances; they are documented in the
    # README, so pin them.
    assert run_recorder.MIN_STEP_M == 3.0
    assert run_recorder.MAX_SPEED_MS == 12.0
    assert run_recorder.PACE_WINDOW_S == 60.0
