#!/usr/bin/env python3
"""Plot Runner traces on an interactive OpenStreetMap map.

Usage:
    plot-runs.py [options] TRACE.jsonl [TRACE.jsonl ...]

Writes a single self-contained HTML file: pan/zoom over OSM tiles, the track
coloured by speed, speed shown as vectors along the route, a hover readout and
a time scrubber. Open it in a browser -- it needs no server.

Options:
    -o, --out PATH          output file (default: runs-map.html)
    --arrow-seconds N       one speed vector every N seconds (default 20)
    --arrow-scale M         vector length in metres per km/h (default 8)
    --title TEXT            page title
    --tiles NAME            basemap: osm-de (default), topo, osm.
                            tile.openstreetmap.org ("osm") is reserved by the
                            OSM Foundation for their own site and serves
                            blocked tiles to anything else.
    -h, --help              this text

The traces contain the wearer's location. The output embeds them, so treat the
HTML as personal data: it is deliberately written to a plain file rather than
uploaded anywhere.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime
from pathlib import Path

# Speed ramp: blue at the slow end, red at the fast end, anchored on the
# palette's diverging poles (blue #2a78d6 <-> red #e34948) and rotated through
# violet. Two deliberate choices:
#   - it does not pass through green, which would make it a rainbow and give
#     the scale no readable order;
#   - the middle is a real mid-tone rather than the palette's near-white
#     diverging midpoint, which would disappear against the white casing under
#     the line and read as "no data".
# Blue vs red is the one pole pair that survives red-green colour blindness,
# which is why the palette picks it for diverging; the legend still carries the
# mapping, since two hues have no intrinsic order the way one hue light->dark
# does.
RAMP = ["#1c5cab", "#2a78d6", "#5f86d3", "#8a83c6", "#ad7fb2", "#c77c9c",
        "#d97887", "#e37272", "#e35f5c", "#e34948", "#c62f2e"]

EARTH_M = 6371000.0

# Tile providers. Every free basemap has a usage policy; these are the ones a
# small personal tool can use, keyless, with attribution.
#
# Not here: tile.openstreetmap.org is reserved by the OSM Foundation for
# openstreetmap.org itself and serves a blocked tile ("x-blocked: Access
# denied") to anything else -- kept below only so the choice is explicit.
# CARTO's basemaps are also omitted: they now stamp keyless tiles with
# "API KEY REQUIRED", which returns HTTP 200, so nothing but looking at the
# rendered map catches it.
OSM_ATTR = ('&copy; <a href="https://www.openstreetmap.org/copyright">'
            'OpenStreetMap</a> contributors')
TILES = {
    # Community-run standard OSM style: the familiar look, and no key.
    "osm-de": ("https://tile.openstreetmap.de/{z}/{x}/{y}.png", OSM_ATTR, 18),
    "topo": ("https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png",
             OSM_ATTR + ' &copy; <a href="https://opentopomap.org">OpenTopoMap</a> (CC-BY-SA)', 17),
    # Only for a deployment that has arranged it with the OSMF. Expect blocked
    # tiles otherwise -- that is the policy working, not a bug.
    "osm": ("https://tile.openstreetmap.org/{z}/{x}/{y}.png", OSM_ATTR, 19),
}


def haversine(a, b) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_M * math.asin(math.sqrt(h))


def bearing(a, b) -> float:
    """Initial bearing a -> b, in radians clockwise from north."""
    lat1, lat2 = math.radians(a[0]), math.radians(b[0])
    dlon = math.radians(b[1] - a[1])
    y = math.sin(dlon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return math.atan2(y, x)


def offset(lat: float, lon: float, brg: float, metres: float):
    """Equirectangular offset -- exact enough at these distances."""
    dlat = metres * math.cos(brg) / 111320.0
    dlon = metres * math.sin(brg) / (111320.0 * max(math.cos(math.radians(lat)), 1e-6))
    return [round(lat + dlat, 6), round(lon + dlon, 6)]


def load(path: Path) -> dict:
    points, started = [], None
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("type") == "start":
            started = rec.get("time")
        elif rec.get("type") == "fix" and rec.get("lat") is not None:
            points.append({
                "t": rec["time"],
                "lat": round(rec["lat"], 6),
                "lon": round(rec["lon"], 6),
                "v": rec.get("speed_kmh") or 0.0,
                "d": rec.get("distance_m") or 0.0,
                "bpm": rec.get("bpm"),
            })
    if not points:
        raise SystemExit(f"{path}: no fixes")
    t0 = started or points[0]["t"]
    for p in points:
        p["e"] = int(p["t"] - t0)          # elapsed seconds, for the scrubber
    return {
        "name": path.stem,
        "start": points[0]["t"],
        "end": points[-1]["t"],
        "km": round(points[-1]["d"] / 1000.0, 2),
        "points": points,
    }


def vectors(points, every_s: float, scale_m: float):
    """One arrow every `every_s` seconds: shaft along the direction of travel,
    length proportional to speed. Direction is taken over a short window rather
    than between adjacent 1 Hz fixes, which are too noisy to give a bearing."""
    out, next_t = [], None
    for i, p in enumerate(points):
        if next_t is not None and p["t"] < next_t:
            continue
        j = i
        while j + 1 < len(points) and points[j]["t"] - p["t"] < 5:
            j += 1
        if j == i or p["v"] < 0.5:
            next_t = p["t"] + every_s
            continue
        a, b = (p["lat"], p["lon"]), (points[j]["lat"], points[j]["lon"])
        if haversine(a, b) < 2.0:          # standing still: no meaningful heading
            next_t = p["t"] + every_s
            continue
        brg = bearing(a, b)
        length = p["v"] * scale_m
        tip = offset(p["lat"], p["lon"], brg, length)
        head = length * 0.35
        out.append({
            "s": [round(p["lat"], 6), round(p["lon"], 6)],
            "t": tip,
            "l": offset(tip[0], tip[1], brg + math.radians(150), head),
            "r": offset(tip[0], tip[1], brg - math.radians(150), head),
            "v": round(p["v"], 1),
        })
        next_t = p["t"] + every_s
    return out


def quantile(values, q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return s[min(len(s) - 1, max(0, int(q * (len(s) - 1))))]


TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
  :root {
    --surface-1: #fcfcfb; --text-primary: #0b0b0b; --text-secondary: #52514e;
    --muted: #8a8983; --line: #e2e1dc;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; height: 100%; }
  body { font: 14px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
         color: var(--text-primary); background: var(--surface-1); }
  #map { position: absolute; inset: 0; }
  .panel {
    position: absolute; top: 12px; left: 12px; z-index: 1000; width: 290px;
    max-height: calc(100% - 24px); overflow-y: auto;
    background: var(--surface-1); border: 1px solid var(--line); border-radius: 10px;
    box-shadow: 0 2px 12px rgba(0,0,0,.12); padding: 14px 16px;
  }
  .head { display: flex; align-items: center; gap: 10px; }
  h1 { font-size: 15px; margin: 0; flex: 1;
       overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .toggle { flex: none; width: 36px; height: 36px; border-radius: 8px;
            border: 1px solid var(--line); background: #fff;
            color: var(--text-secondary); font-size: 15px; line-height: 1;
            cursor: pointer; }
  .toggle:hover { background: #f4f3f0; }
  .panel.collapsed { width: auto; max-width: calc(100vw - 24px); }
  .panel.collapsed .body { display: none; }
  .sub { color: var(--text-secondary); font-size: 12px; margin-bottom: 12px; }
  .run { display: flex; align-items: baseline; gap: 8px; padding: 5px 0;
         border-top: 1px solid var(--line); }
  .run label { flex: 1; cursor: pointer; }
  .run .num { font-variant-numeric: tabular-nums; color: var(--text-secondary); }
  fieldset { border: 0; padding: 0; margin: 12px 0 0; }
  .row { display: flex; align-items: center; gap: 8px; margin-top: 8px; }
  .row label { color: var(--text-secondary); font-size: 12px; min-width: 74px; }
  input[type=range] { flex: 1; }
  .legend { margin-top: 14px; }
  .bar { height: 10px; border-radius: 5px; margin: 4px 0 3px; }
  .ticks { display: flex; justify-content: space-between;
           color: var(--muted); font-size: 11px; font-variant-numeric: tabular-nums; }
  .readout { margin-top: 12px; border-top: 1px solid var(--line); padding-top: 10px;
             font-variant-numeric: tabular-nums; min-height: 62px; }
  .readout .big { font-size: 22px; font-weight: 600; }
  .readout .k { color: var(--muted); font-size: 11px; text-transform: uppercase;
                letter-spacing: .04em; }
  .grid { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 6px 10px; margin-top: 4px; }
  .hint { color: var(--muted); font-size: 11px; margin-top: 10px; }
  /* On a phone the panel covers most of the screen, so it starts collapsed
     and the map gets the room. */
  @media (max-width: 640px) {
    .panel { width: calc(100vw - 24px); max-width: 360px; }
    .row label { min-width: 66px; }
  }
  .warn { background: #fdecea; border: 1px solid #f3b8b2; color: #8a1c13;
          border-radius: 6px; padding: 6px 8px; font-size: 12px; margin-bottom: 10px; }
</style>
</head>
<body>
<div id="map"></div>
<div class="panel" id="panel">
  <div class="head">
    <h1>__TITLE__</h1>
    <button type="button" id="toggle" class="toggle" aria-expanded="true"
            aria-controls="panelBody" title="Hide controls">&#9662;</button>
  </div>
  <div class="body" id="panelBody">
  <div class="sub">__SUBTITLE__</div>

  <div id="runs"></div>

  <fieldset>
    <div class="row">
      <label><input type="checkbox" id="arrows" checked> speed vectors</label>
    </div>
    <div class="row">
      <label for="scale">vector size</label>
      <input type="range" id="scale" min="0.2" max="4" step="0.1" value="4">
    </div>
  </fieldset>

  <div class="legend">
    <div class="k">speed</div>
    <div class="bar" id="bar"></div>
    <div class="ticks"><span>__VMIN__ km/h</span><span>__VMAX__ km/h</span></div>
  </div>

  <div class="readout" id="readout">
    <div class="k">hover the track, or scrub</div>
  </div>

  <fieldset>
    <div class="row">
      <label for="time">time</label>
      <input type="range" id="time" min="0" max="1000" value="0">
    </div>
  </fieldset>

  <div class="hint">Track colour is speed; arrows point along travel and their
    length is proportional to speed.</div>
  </div>
</div>

<script>
const RUNS = __RUNS__;
const RAMP = __RAMP__;
const VMIN = __VMIN_RAW__, VMAX = __VMAX_RAW__;
const BBOX = __BBOX__;

// zoomSnap 0 lets fitBounds use a fractional zoom: with the default snap of 1
// the view rounds down to the next whole level and can sit ~2x too far out.
const panel = document.getElementById('panel');
const toggle = document.getElementById('toggle');
function setCollapsed(on) {
  panel.classList.toggle('collapsed', on);
  toggle.innerHTML = on ? '&#9656;' : '&#9662;';
  toggle.setAttribute('aria-expanded', String(!on));
  toggle.title = on ? 'Show controls' : 'Hide controls';
}
toggle.addEventListener('click',
  () => setCollapsed(!panel.classList.contains('collapsed')));
const narrow = window.matchMedia('(max-width: 640px)').matches;
setCollapsed(narrow);

const map = L.map('map', { preferCanvas: true, zoomSnap: 0 });
const tiles = L.tileLayer(__TILE_URL__, {
  maxZoom: __TILE_MAXZOOM__, attribution: __TILE_ATTR__
}).addTo(map);

// A basemap that fails is worth saying out loud: the track still draws over
// blank space and otherwise looks merely odd.
let tileErrors = 0;
tiles.on('tileerror', () => {
  if (++tileErrors === 8) {
    const w = document.createElement('div');
    w.className = 'warn';
    w.textContent = 'Basemap tiles are not loading — check the network, or ' +
                    'pass a different --tiles provider.';
    document.querySelector('.panel').prepend(w);
  }
});

// The view must exist before any vector layer is added. With preferCanvas the
// renderer computes pixel bounds as soon as a layer joins the map, and on a map
// with no centre or zoom that throws "Cannot read properties of undefined
// (reading 'min')" from inside Leaflet -- asynchronously, so tiles still appear
// and only the track silently goes missing.
// The panel floats over the left of the map, so pad for it rather than
// centring the track underneath it.
// Pad for whatever the panel actually occupies now, rather than a hardcoded
// desktop width: collapsed on a phone it is a small chip, not a sidebar.
const pr = panel.getBoundingClientRect();
map.fitBounds(BBOX, {
  paddingTopLeft: narrow ? [20, Math.round(pr.height) + 20]
                         : [Math.round(pr.width) + 30, 40],
  paddingBottomRight: [30, 30]
});

function colourFor(v) {
  const f = (v - VMIN) / Math.max(VMAX - VMIN, 0.001);
  return RAMP[Math.max(0, Math.min(RAMP.length - 1, Math.round(f * (RAMP.length - 1))))];
}

document.getElementById('bar').style.background =
  'linear-gradient(90deg,' + RAMP.join(',') + ')';

const state = [];

RUNS.forEach((run, idx) => {
  const layer = L.layerGroup();
  const casing = [], buckets = RAMP.map(() => []);

  for (let i = 0; i + 1 < run.points.length; i++) {
    const a = run.points[i], b = run.points[i + 1];
    const seg = [[a.lat, a.lon], [b.lat, b.lon]];
    casing.push(seg);
    buckets[RAMP.indexOf(colourFor(a.v))].push(seg);
  }
  // White casing under the track: standard cartographic practice, and the only
  // thing that keeps a mid-blue line legible over roads and parkland.
  L.polyline(casing, { color: '#ffffff', weight: 9, opacity: 0.95,
                       lineJoin: 'round', lineCap: 'round' }).addTo(layer);
  buckets.forEach((segs, i) => {
    if (segs.length) L.polyline(segs, { color: RAMP[i], weight: 5, opacity: 1,
                                        lineJoin: 'round', lineCap: 'round' }).addTo(layer);
  });

  const arrows = L.layerGroup();
  run.arrows.forEach(a => {
    // Kept light: hundreds of dark arrows sitting on the line read as one
    // black stroke and hide the speed colour underneath.
    L.polyline([a.s, a.t], { color: '#0b0b0b', weight: 1.2, opacity: 0.4 }).addTo(arrows);
    L.polyline([a.l, a.t, a.r], { color: '#0b0b0b', weight: 1.2, opacity: 0.4 }).addTo(arrows);
  });

  const start = L.circleMarker([run.points[0].lat, run.points[0].lon],
    { radius: 6, color: '#fff', weight: 2, fillColor: '#0ca30c', fillOpacity: 1 })
    .bindTooltip('start &middot; ' + run.label, { direction: 'top' });
  const end = L.circleMarker([run.points[run.points.length - 1].lat,
                              run.points[run.points.length - 1].lon],
    { radius: 6, color: '#fff', weight: 2, fillColor: '#d4351c', fillOpacity: 1 })
    .bindTooltip('end &middot; ' + run.label, { direction: 'top' });
  start.addTo(layer); end.addTo(layer);

  const cursor = L.circleMarker([run.points[0].lat, run.points[0].lon],
    { radius: 7, color: '#0b0b0b', weight: 2, fillColor: '#fff', fillOpacity: 1 });

  state.push({ run, layer, arrows, cursor, on: true });

  const div = document.createElement('div');
  div.className = 'run';
  div.innerHTML = '<label><input type="checkbox" checked data-run="' + idx + '"> ' +
                  run.label + '</label><span class="num">' + run.km + ' km</span>';
  document.getElementById('runs').appendChild(div);

  layer.addTo(map); arrows.addTo(map); cursor.addTo(map);
});

function fmtClock(s) {
  s = Math.max(0, Math.round(s));
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60);
  return (h ? h + ':' + String(m).padStart(2, '0') : m) + ':' + String(s % 60).padStart(2, '0');
}

function show(p, run) {
  document.getElementById('readout').innerHTML =
    '<div class="k">' + run.label + '</div>' +
    '<div class="big">' + p.v.toFixed(1) + ' <span style="font-size:13px">km/h</span></div>' +
    '<div class="grid">' +
      '<div><div class="k">elapsed</div>' + fmtClock(p.e) + '</div>' +
      '<div><div class="k">distance</div>' + (p.d / 1000).toFixed(2) + ' km</div>' +
      '<div><div class="k">heart</div>' + (p.bpm ? p.bpm + ' bpm' : '&ndash;') + '</div>' +
    '</div>';
}

// Nearest-point hover. A hit layer per run is cheaper and steadier than binding
// events to thousands of individual segments.
state.forEach(s => {
  const hit = L.polyline(s.run.points.map(p => [p.lat, p.lon]),
                         { color: '#000', weight: 16, opacity: 0 }).addTo(s.layer);
  hit.on('mousemove', ev => {
    let best = null, bd = Infinity;
    for (const p of s.run.points) {
      const d = Math.abs(p.lat - ev.latlng.lat) + Math.abs(p.lon - ev.latlng.lng);
      if (d < bd) { bd = d; best = p; }
    }
    if (best) { show(best, s.run); s.cursor.setLatLng([best.lat, best.lon]); }
  });
});

document.getElementById('runs').addEventListener('change', ev => {
  const s = state[+ev.target.dataset.run];
  s.on = ev.target.checked;
  [s.layer, s.cursor].forEach(l => s.on ? l.addTo(map) : map.removeLayer(l));
  if (s.on && document.getElementById('arrows').checked) s.arrows.addTo(map);
  else map.removeLayer(s.arrows);
});

document.getElementById('arrows').addEventListener('change', ev => {
  state.forEach(s => (ev.target.checked && s.on) ? s.arrows.addTo(map)
                                                 : map.removeLayer(s.arrows));
});

// Vector length is in map units, so it stays a true vector field under zoom;
// the slider is there because one scale cannot suit both a sprint and a walk.
function applyScale(k) {
  state.forEach(s => {
    let i = 0;
    s.arrows.eachLayer(l => {
      const a = s.run.arrows[Math.floor(i / 2)];
      const from = a.s;
      const grow = ll => [from[0] + (ll[0] - from[0]) * k, from[1] + (ll[1] - from[1]) * k];
      l.setLatLngs(i % 2 === 0 ? [from, grow(a.t)]
                               : [grow(a.l), grow(a.t), grow(a.r)]);
      i++;
    });
  });
}

const scaleSlider = document.getElementById('scale');
scaleSlider.addEventListener('input', ev => applyScale(+ev.target.value));
// Vectors start at the slider's maximum: at the zoom a whole run fits into,
// arrows drawn at 1x are a couple of pixels long and tell you nothing.
applyScale(+scaleSlider.value);

const timeSlider = document.getElementById('time');
timeSlider.addEventListener('input', ev => {
  const f = +ev.target.value / 1000;
  state.filter(s => s.on).forEach(s => {
    const pts = s.run.points;
    const p = pts[Math.min(pts.length - 1, Math.round(f * (pts.length - 1)))];
    s.cursor.setLatLng([p.lat, p.lon]);
    show(p, s.run);
  });
});
</script>
</body>
</html>
"""


def main() -> int:
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("traces", nargs="*", type=Path)
    ap.add_argument("-o", "--out", type=Path, default=Path("runs-map.html"))
    ap.add_argument("--arrow-seconds", type=float, default=20.0)
    ap.add_argument("--arrow-scale", type=float, default=8.0)
    ap.add_argument("--title", default=None)
    ap.add_argument("--tiles", default="osm-de", choices=sorted(TILES))
    ap.add_argument("-h", "--help", action="store_true")
    args = ap.parse_args()
    if args.help or not args.traces:
        print(__doc__)
        return 0 if args.help else 2

    runs = [load(p) for p in args.traces]
    speeds = [p["v"] for r in runs for p in r["points"] if p["v"] > 0.3]
    vmin, vmax = quantile(speeds, 0.05), quantile(speeds, 0.95)
    if vmax - vmin < 0.5:
        vmax = vmin + 1.0

    for r in runs:
        r["arrows"] = vectors(r["points"], args.arrow_seconds, args.arrow_scale)
        r["label"] = datetime.fromtimestamp(r["start"]).strftime("%H:%M") + \
            "–" + datetime.fromtimestamp(r["end"]).strftime("%H:%M")

    tile_url, tile_attr, tile_max = TILES[args.tiles]

    lats = [p["lat"] for r in runs for p in r["points"]]
    lons = [p["lon"] for r in runs for p in r["points"]]
    bbox = [[min(lats), min(lons)], [max(lats), max(lons)]]

    day = datetime.fromtimestamp(runs[0]["start"]).strftime("%A %-d %B %Y")
    total_km = round(sum(r["km"] for r in runs), 2)
    total_h = sum(r["end"] - r["start"] for r in runs) / 3600.0
    subtitle = (f"{day} &middot; {total_km} km over "
                f"{total_h:.1f} h &middot; {len(runs)} recording"
                f"{'s' if len(runs) != 1 else ''}")

    html = (TEMPLATE
            .replace("__TITLE__", args.title or "Runner traces")
            .replace("__SUBTITLE__", subtitle)
            .replace("__RUNS__", json.dumps(runs, separators=(",", ":")))
            .replace("__RAMP__", json.dumps(RAMP))
            .replace("__BBOX__", json.dumps(bbox))
            .replace("__TILE_URL__", json.dumps(tile_url))
            .replace("__TILE_ATTR__", json.dumps(tile_attr))
            .replace("__TILE_MAXZOOM__", str(tile_max))
            .replace("__VMIN_RAW__", f"{vmin:.3f}").replace("__VMAX_RAW__", f"{vmax:.3f}")
            .replace("__VMIN__", f"{vmin:.1f}").replace("__VMAX__", f"{vmax:.1f}"))

    args.out.write_text(html)
    arrows = sum(len(r["arrows"]) for r in runs)
    points = sum(len(r["points"]) for r in runs)
    print(f"{args.out}  ({args.out.stat().st_size / 1024:.0f} kB) "
          f"-- {points} fixes, {arrows} vectors, speed scale "
          f"{vmin:.1f}-{vmax:.1f} km/h")
    print(f"basemap: {args.tiles}")
    print("contains location data: keep it local")
    return 0


if __name__ == "__main__":
    sys.exit(main())
