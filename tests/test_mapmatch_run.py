"""Tests for mapmatch-run.py, on a fictional street grid: no real place, no personal data."""

from __future__ import annotations

import importlib.util
import itertools
import json
import math
import random
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("mapmatch_run", ROOT / "mapmatch-run.py")
assert _spec and _spec.loader
mm = importlib.util.module_from_spec(_spec)
sys.modules["mapmatch_run"] = mm
_spec.loader.exec_module(mm)

LAT0, LON0 = 45.0, 5.0
M_PER_DEG_LAT = math.pi / 180 * mm.R_EARTH
M_PER_DEG_LON = M_PER_DEG_LAT * math.cos(math.radians(LAT0))


def latlon(x: float, y: float) -> tuple[float, float]:
    return LAT0 + y / M_PER_DEG_LAT, LON0 + x / M_PER_DEG_LON


def osm_xml(ways: list[list[tuple[float, float]]], extra: str = "") -> bytes:
    """OSM XML with one highway way per polyline (metres from the origin)."""
    ids: dict[tuple[float, float], int] = {}
    nodes, out_ways = [], []
    for k, line in enumerate(ways):
        refs = []
        for p in line:
            if p not in ids:
                ids[p] = len(ids) + 1
                la, lo = latlon(*p)
                nodes.append(f'<node id="{ids[p]}" lat="{la:.8f}" lon="{lo:.8f}"/>')
            refs.append(f'<nd ref="{ids[p]}"/>')
        out_ways.append(f'<way id="{k + 1}">{"".join(refs)}<tag k="highway" v="footway"/></way>')
    return f'<osm>{"".join(nodes)}{"".join(out_ways)}{extra}</osm>'.encode()


def grid_ways(n: int = 6, step: float = 100.0) -> list[list[tuple[float, float]]]:
    ways = []
    for i in range(n):
        ways.append([(i * step, j * step) for j in range(n)])
        ways.append([(j * step, i * step) for j in range(n)])
    return ways


def run_along(path: list[tuple[float, float]], noise: float, seed: int = 1) -> list[dict]:
    """A 1 Hz trace at 2.7 m/s along the polyline, with Gaussian position noise."""
    rnd = random.Random(seed)
    fixes, t = [], 0.0
    for a, b in itertools.pairwise(path):
        length = math.dist(a, b)
        s = 0.0
        while s < length:
            f = s / length
            x = a[0] + f * (b[0] - a[0]) + rnd.gauss(0, noise)
            y = a[1] + f * (b[1] - a[1]) + rnd.gauss(0, noise)
            la, lo = latlon(x, y)
            fixes.append({"type": "fix", "time": t, "lat": la, "lon": lo, "speed_kmh": 9.72})
            s += 2.7
            t += 1.0
    return fixes


def length(path: list[tuple[float, float]]) -> float:
    return sum(math.dist(a, b) for a, b in itertools.pairwise(path))


def matched_length(xml: bytes, fixes: list[dict], every: float = 10.0) -> float:
    nodes, ways = mm.parse_osm(xml)
    graph = mm.build_graph({i: mm.to_xy(la, lo, LAT0) for i, (la, lo) in nodes.items()}, ways)
    used = mm.sample(fixes, every)
    total, _ = mm.match([mm.to_xy(f["lat"], f["lon"], LAT0) for f in used], graph)
    return total


# A loop with five turns on the grid: 1400 m.
ROUTE = [(0, 0), (300, 0), (300, 200), (500, 200), (500, 500), (0, 500), (0, 0)]


def test_parse_keeps_highways_only():
    xml = osm_xml([[(0, 0), (100, 0)]], extra='<way id="9"><nd ref="1"/><nd ref="2"/>'
                                               '<tag k="building" v="yes"/></way>')
    nodes, ways = mm.parse_osm(xml)
    assert len(nodes) == 2
    assert ways == [[1, 2]]


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_matched_length_of_a_noisy_run_on_a_grid(seed):
    truth = length(ROUTE)
    got = matched_length(osm_xml(grid_ways()), run_along(ROUTE, noise=5.0, seed=seed))
    assert abs(got / truth - 1) < 0.03, (got, truth)


def test_parallel_sidewalks_do_not_inflate_the_length():
    # A road and a sidewalk 8 m apart, linked every 100 m: noise must not zig-zag across.
    road = [(x * 100.0, 0.0) for x in range(11)]
    walk = [(x * 100.0, 8.0) for x in range(11)]
    links = [[(x * 100.0, 0.0), (x * 100.0, 8.0)] for x in range(11)]
    path = [(0.0, 4.0), (1000.0, 4.0)]
    got = matched_length(osm_xml([road, walk, *links]), run_along(path, noise=5.0))
    assert abs(got / 1000 - 1) < 0.03, got


def test_fixes_far_from_every_way_are_dropped():
    fixes = run_along([(0, 0), (500, 0)], noise=0.0)
    lost = [dict(f, lat=f["lat"] + 1.0) for f in fixes]  # 111 km away
    nodes, ways = mm.parse_osm(osm_xml(grid_ways()))
    graph = mm.build_graph({i: mm.to_xy(la, lo, LAT0) for i, (la, lo) in nodes.items()}, ways)
    assert mm.match([mm.to_xy(f["lat"], f["lon"], LAT0) for f in lost], graph) == (0.0, 0)


def test_sample_keeps_the_last_fix():
    fixes = [{"time": float(t)} for t in range(25)]
    assert [f["time"] for f in mm.sample(fixes, 10)] == [0.0, 10.0, 20.0, 24.0]


def test_doppler_skips_gaps():
    fixes = [{"time": 0.0, "speed_kmh": 36.0}, {"time": 1.0, "speed_kmh": 36.0},
             {"time": 100.0, "speed_kmh": 36.0}]
    assert mm.doppler_m(fixes) == pytest.approx(10.0)


def test_cli_json_with_a_saved_osm_file(tmp_path, capsys):
    osm = tmp_path / "map.osm"
    osm.write_bytes(osm_xml(grid_ways()))
    trace = tmp_path / "run.jsonl"
    fixes = run_along(ROUTE, noise=3.0)
    fixes[-1]["distance_m"] = 1450.0
    trace.write_text("\n".join(json.dumps(f) for f in [{"type": "start"}, *fixes]) + "\n")
    assert mm.main([str(trace), "--osm", str(osm), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["recorded_m"] == 1450
    assert abs(out["matched_m"] / length(ROUTE) - 1) < 0.03
    assert out["fixes_on_a_way"] == out["fixes_used"]
