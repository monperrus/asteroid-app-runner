#!/usr/bin/env python3
"""Measure a run on the map: snap a Runner trace onto OpenStreetMap ways.

    mapmatch-run.py TRACE.jsonl [--osm FILE] [--every S] [--json]

The trace's fixes are matched onto the ways (streets, footpaths) around it with
a hidden Markov model (Newson & Krumm 2009): each fix is likely near a way, and
two consecutive fixes are likely joined by a path along the ways about as long
as the straight line between them. The length of the matched path is a
distance that does not depend on how noisy the fixes are, to compare with the
recorder's two GPS distances: the sum of steps between positions (what the
watch shows) and the GPS speed integrated over time.

The ways come from the OpenStreetMap API (`/api/0.6/map`, the trace's bounding
box plus 200 m), which means sending that box to openstreetmap.org; `--osm`
reads a file saved before (`--save-osm` writes one). Standard library only.

`--every S` keeps one fix every S seconds (default 10): denser points make the
matcher follow GPS noise across parallel ways, sparser ones cut corners.
"""

from __future__ import annotations

import argparse
import heapq
import itertools
import json
import math
import sys
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

R_EARTH = 6371000.0
SIGMA_M = 8.0  # GPS noise around the way
BETA_M = 5.0  # tolerated difference between route and straight-line distance
RADIUS_M = 35.0  # a fix farther than this from every way has no candidate
MARGIN_DEG = 0.002
API = "https://api.openstreetmap.org/api/0.6/map?bbox={w},{s},{e},{n}"

Point = tuple[float, float]
Graph = tuple[dict[int, Point], dict[int, list[tuple[int, float]]], list[tuple[int, int, float]]]


def to_xy(lat: float, lon: float, lat0: float) -> Point:
    """Local metres (equirectangular around lat0): exact enough over a few km."""
    k = math.pi / 180
    return (lon * k * math.cos(lat0 * k) * R_EARTH, lat * k * R_EARTH)


def fetch_osm(lats: list[float], lons: list[float]) -> bytes:
    url = API.format(w=min(lons) - 2 * MARGIN_DEG, s=min(lats) - MARGIN_DEG,
                     e=max(lons) + 2 * MARGIN_DEG, n=max(lats) + MARGIN_DEG)
    req = urllib.request.Request(url, headers={"User-Agent": "asteroid-app-runner mapmatch"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def parse_osm(xml: bytes) -> tuple[dict[int, tuple[float, float]], list[list[int]]]:
    """Nodes (lat, lon) and the node lists of every highway way."""
    root = ET.fromstring(xml)
    nodes = {int(n.get("id")): (float(n.get("lat")), float(n.get("lon")))  # type: ignore[arg-type]
             for n in root.iter("node")}
    ways = []
    for w in root.iter("way"):
        if any(t.get("k") == "highway" for t in w.iter("tag")):
            ways.append([int(nd.get("ref")) for nd in w.iter("nd")])  # type: ignore[arg-type]
    return nodes, ways


def build_graph(points: dict[int, Point], ways: list[list[int]]) -> Graph:
    adj: dict[int, list[tuple[int, float]]] = {}
    edges = []
    for way in ways:
        ids = [n for n in way if n in points]
        for a, b in itertools.pairwise(ids):
            length = math.dist(points[a], points[b])
            if length == 0:
                continue
            adj.setdefault(a, []).append((b, length))
            adj.setdefault(b, []).append((a, length))
            edges.append((a, b, length))
    return points, adj, edges


def project(p: Point, a: Point, b: Point) -> tuple[float, float]:
    """Fraction along a→b of p's projection, and p's distance to the segment."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    return t, math.dist(p, (a[0] + t * dx, a[1] + t * dy))


class Grid:
    """Edges by 50 m cell, so candidates are found without scanning every edge."""

    def __init__(self, graph: Graph, cell: float = 50.0) -> None:
        points, _, edges = graph
        self.cell = cell
        self.cells: dict[tuple[int, int], set[int]] = {}
        for i, (a, b, _) in enumerate(edges):
            (x1, y1), (x2, y2) = points[a], points[b]
            for cx in range(int(min(x1, x2) // cell), int(max(x1, x2) // cell) + 1):
                for cy in range(int(min(y1, y2) // cell), int(max(y1, y2) // cell) + 1):
                    self.cells.setdefault((cx, cy), set()).add(i)

    def near(self, p: Point) -> set[int]:
        cx, cy = int(p[0] // self.cell), int(p[1] // self.cell)
        found: set[int] = set()
        for i in (-1, 0, 1):
            for j in (-1, 0, 1):
                found |= self.cells.get((cx + i, cy + j), set())
        return found


def shortest(adj: dict[int, list[tuple[int, float]]], start: dict[int, float],
             limit: float) -> dict[int, float]:
    dist = dict(start)
    queue = [(d, n) for n, d in start.items()]
    heapq.heapify(queue)
    while queue:
        d, n = heapq.heappop(queue)
        if d > dist.get(n, math.inf) or d > limit:
            continue
        for m, length in adj.get(n, ()):
            if d + length < dist.get(m, math.inf):
                dist[m] = d + length
                heapq.heappush(queue, (d + length, m))
    return dist


Candidate = tuple[int, float, float]  # edge index, fraction along it, distance to the fix


def route_m(c1: Candidate, c2: Candidate, graph: Graph, limit: float) -> float:
    _, adj, edges = graph
    a1, b1, l1 = edges[c1[0]]
    a2, b2, l2 = edges[c2[0]]
    if c1[0] == c2[0]:
        return abs(c2[1] - c1[1]) * l1
    dist = shortest(adj, {a1: c1[1] * l1, b1: (1 - c1[1]) * l1}, limit)
    return min(dist.get(a2, math.inf) + c2[1] * l2, dist.get(b2, math.inf) + (1 - c2[1]) * l2)


def match(fixes: list[Point], graph: Graph) -> tuple[float, int]:
    """Length of the most likely path along the ways, and how many fixes it used."""
    points, _, edges = graph
    grid = Grid(graph)
    layers: list[list[Candidate]] = []
    kept: list[Point] = []
    for p in fixes:
        cands = []
        for i in grid.near(p):
            a, b, _ = edges[i]
            t, d = project(p, points[a], points[b])
            if d <= RADIUS_M:
                cands.append((i, t, d))
        if cands:
            layers.append(sorted(cands, key=lambda c: c[2])[:8])
            kept.append(p)
    if len(layers) < 2:
        return 0.0, len(layers)

    def emission(c: Candidate) -> float:
        return -(c[2] ** 2) / (2 * SIGMA_M**2)

    score = [emission(c) for c in layers[0]]
    back: list[list[int]] = []
    legs: list[list[float]] = []
    for k in range(1, len(layers)):
        straight = math.dist(kept[k - 1], kept[k])
        routes = [[route_m(c1, c2, graph, 3 * straight + 200) for c2 in layers[k]]
                  for c1 in layers[k - 1]]
        new, best_of, leg_of = [], [], []
        for j, c2 in enumerate(layers[k]):
            via = [s - abs(row[j] - straight) / BETA_M
                   for s, row in zip(score, routes, strict=True)]
            best = max(range(len(via)), key=via.__getitem__)
            new.append(via[best] + emission(c2))
            best_of.append(best)
            leg_of.append(routes[best][j])
        score = new
        back.append(best_of)
        legs.append(leg_of)
    j = max(range(len(score)), key=score.__getitem__)
    total = 0.0
    for k in range(len(back) - 1, -1, -1):
        total += legs[k][j]
        j = back[k][j]
    return total, len(layers)


def load_fixes(path: Path) -> list[dict]:
    records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return [r for r in records if r.get("type") == "fix"]


def sample(fixes: list[dict], every_s: float) -> list[dict]:
    kept, last = [], -math.inf
    for f in fixes:
        if f["time"] - last >= every_s:
            kept.append(f)
            last = f["time"]
    if fixes and kept[-1] is not fixes[-1]:
        kept.append(fixes[-1])
    return kept


def doppler_m(fixes: list[dict]) -> float:
    """GPS speed integrated over time, steps over 5 s skipped."""
    return sum(a["speed_kmh"] / 3.6 * (b["time"] - a["time"])
               for a, b in itertools.pairwise(fixes) if 0 < b["time"] - a["time"] <= 5)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("trace", type=Path)
    ap.add_argument("--osm", type=Path, help="OSM XML saved before, instead of the API")
    ap.add_argument("--save-osm", type=Path, help="write the downloaded OSM XML here")
    ap.add_argument("--every", type=float, default=10.0, help="seconds between matched fixes")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    fixes = load_fixes(a.trace)
    if len(fixes) < 2:
        print("mapmatch-run: fewer than 2 fixes in the trace", file=sys.stderr)
        return 1
    if a.osm:
        xml = a.osm.read_bytes()
    else:
        xml = fetch_osm([f["lat"] for f in fixes], [f["lon"] for f in fixes])
        if a.save_osm:
            a.save_osm.write_bytes(xml)
    lat0 = fixes[0]["lat"]
    nodes, ways = parse_osm(xml)
    graph = build_graph({i: to_xy(la, lo, lat0) for i, (la, lo) in nodes.items()}, ways)
    used = sample(fixes, a.every)
    matched, on_way = match([to_xy(f["lat"], f["lon"], lat0) for f in used], graph)
    result = {
        "matched_m": round(matched),
        "recorded_m": round(fixes[-1].get("distance_m", 0.0)),
        "doppler_m": round(doppler_m(fixes)),
        "fixes_used": len(used),
        "fixes_on_a_way": on_way,
        "every_s": a.every,
    }
    if a.json:
        print(json.dumps(result))
        return 0
    def rel(x: float) -> str:
        return f"{100 * (x / matched - 1):+.1f} %" if matched else "-"
    print(f"   on the map  {matched / 1000:.2f} km  ({on_way}/{len(used)} fixes on a way, "
          f"one per {a.every:g} s)")
    print(f"     recorded  {result['recorded_m'] / 1000:.2f} km  {rel(result['recorded_m'])}")
    print(f"  GPS speed×t  {result['doppler_m'] / 1000:.2f} km  {rel(result['doppler_m'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
