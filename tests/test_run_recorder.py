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


def test_nmea_checksum():
    good = "$GNRMC,175950.00,V,,,,,,,050926,,,N*64"
    assert run_recorder.nmea_ok(good)
    assert not run_recorder.nmea_ok(good[:-2] + "00")
    # Some receivers omit it; that is not a reason to drop the sentence.
    assert run_recorder.nmea_ok("$GNRMC,175950.00,V,,,,,,,050926,,,N")


@pytest.mark.parametrize(
    ("raw", "hemisphere", "expected"),
    [
        ("5128.6680", "N", 51.477800),
        ("5128.6680", "S", -51.477800),
        ("00000.0900", "W", -0.0015),
        ("", "N", None),
    ],
)
def test_nmea_degrees(raw, hemisphere, expected):
    result = run_recorder.nmea_degrees(raw, hemisphere)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected, abs=1e-6)


def feed(source, *sentences):
    for sentence in sentences:
        source._consume(sentence)
    return source._point


def test_nmea_source_parses_a_fix():
    source = run_recorder.NmeaSource("127.0.0.1:10110")
    point = feed(
        source,
        "$GNRMC,120000.00,A,5128.6680,N,00000.0900,W,3.5,054.7,050926,,,A*56",
        "$GNGGA,120000.00,5128.6680,N,00000.0900,W,1,09,0.9,45.0,M,47.0,M,,*5E",
    )
    assert point["fixed"] is True
    assert point["latitude"] == pytest.approx(51.4778, abs=1e-4)
    assert point["longitude"] == pytest.approx(-0.0015, abs=1e-4)
    assert point["speed_kmh"] == pytest.approx(6.5, abs=0.05)   # 3.5 kn
    assert point["sats"] == "09"
    assert point["utc"] == "120000"
    assert point["hdop"] == pytest.approx(0.9)


def test_nmea_source_reports_no_fix_indoors():
    """What the receiver actually sends with no satellites (captured live)."""
    source = run_recorder.NmeaSource("127.0.0.1:10110")
    point = feed(
        source,
        "$GNRMC,175950.00,V,,,,,,,050926,,,N*64",
        "$GNGGA,175950.00,,,,,0,00,99.99,,,,,,*77",
    )
    assert point["fixed"] is False
    assert point["latitude"] == 0.0 and point["longitude"] == 0.0
    assert point["sats"] == "00"


def test_gps_record_keeps_a_no_fix_visible_in_the_trace():
    """A route with zero fixes must say whether GPS was unavailable or searching.

    On 2026-11-19 the trace had only start/stop records, so it was impossible
    to distinguish a dead publisher from a receiver that saw no satellites.
    """
    searching = run_recorder.gps_record(123.5, {
        "fixed": False, "latitude": 0.0, "longitude": 0.0,
        "speed_kmh": None, "utc": "-", "sats": "00",
    }, "nmea")
    assert searching == {
        "type": "gps", "time": 123.5, "fixed": False,
        "source": "nmea", "sats": "00",
    }
    unavailable = run_recorder.gps_record(124.0, None, "unavailable")
    assert unavailable == {
        "type": "gps", "time": 124.0, "fixed": False,
        "source": "unavailable", "sats": "-",
    }


def test_nmea_source_ignores_junk():
    source = run_recorder.NmeaSource("127.0.0.1:10110")
    assert feed(source, "not a sentence", "$GNRMC,bad,checksum*00", "") is None


def test_nmea_source_without_a_publisher_is_silent():
    """Nothing listening: poll() must stay quiet, not raise or block."""
    source = run_recorder.NmeaSource("127.0.0.1:1")   # nothing binds port 1
    assert source.poll() is None
    assert source.poll() is None


def test_noise_gates_are_the_documented_ones():
    # Changing these changes recorded distances; they are documented in the
    # README, so pin them.
    assert run_recorder.MIN_STEP_M == 3.0
    assert run_recorder.MAX_SPEED_MS == 12.0
    assert run_recorder.PACE_WINDOW_S == 60.0
    assert run_recorder.MAX_HDOP == 5.0


@pytest.mark.parametrize("step,elapsed,hdop,counts", [
    (10.0, 3.0, 0.9, True),     # a running step, good fix
    (10.0, 3.0, None, True),    # coordinate-file source: no HDOP known
    (10.0, 3.0, 5.0, True),     # the boundary counts
    (10.0, 3.0, 5.1, False),    # a poor first fix
    (2.9, 1.0, 0.9, False),     # standing-still noise
    (50.0, 1.0, 0.9, False),    # 50 m/s: a jump
])
def test_step_counts(step, elapsed, hdop, counts):
    assert run_recorder.step_counts(step, elapsed, hdop) is counts


def test_hrm_stop_survives_sensorfw_being_gone(monkeypatch):
    """A finished run must not be reported as a failure.

    On 2026-09-06 a run ended as the battery went flat, sensorfw was already
    down, and HrmSensor.stop raised ServiceUnknown. The trace was complete and
    closed, but the guard covered only releaseSensor -- the stop call sat in a
    try/finally, so the exception was re-raised and the unit exited 1/FAILURE.
    """
    attempted = []

    def boom(path, method, *arguments):
        attempted.append(method)
        raise RuntimeError("ServiceUnknown: com.nokia.SensorService")

    monkeypatch.setattr(run_recorder, "dbus", boom)
    run_recorder.hrm_stop(8, 1234)      # must not raise
    assert attempted == ["local.HrmSensor.stop", "local.SensorManager.releaseSensor"]


def test_hrm_stop_does_nothing_without_a_session(monkeypatch):
    monkeypatch.setattr(run_recorder, "dbus", lambda *a, **k: pytest.fail("called"))
    run_recorder.hrm_stop(None, 1234)
