"""Snap emergency arterial edges to real multi-vertex OSM / NYC street centerlines.

Eliminates synthetic 2-point chords that cut across rivers and city blocks.
"""

from __future__ import annotations

import json
import math
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
CACHE_PATH = REPO_ROOT / "outputs" / "cache" / "roads" / "snapped_centerlines.json"
ARTERIALS_GEOJSON = REPO_ROOT / "outputs" / "cache" / "nyc_arterials.geojson"
LION_URL = "https://data.cityofnewyork.us/resource/inkn-q76z.geojson"

_OSM_SOURCES = (
    ARTERIALS_GEOJSON,
    REPO_ROOT / "product_v4" / "app" / "dist" / "v3-demo" / "basemap" / "osm_roads_brooklyn.geojson",
    REPO_ROOT / "product_v3" / "demo" / "basemap" / "osm_roads_brooklyn.geojson",
    REPO_ROOT / "data" / "raw" / "infrastructure" / "osm_highways_south_queens.json",
)

_MAJOR = {"motorway", "trunk", "primary", "secondary", "motorway_link", "trunk_link", "primary_link"}


def _norm_name(s: str | None) -> str:
    t = re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()
    t = t.replace(" street", " st").replace(" avenue", " ave").replace(" boulevard", " blvd")
    t = t.replace(" parkway", " pkwy").replace(" expressway", " expy").replace(" drive", " dr")
    return t


def _haversine_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _dist2(a: tuple[float, float], b: tuple[float, float]) -> float:
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2


def _overpass_to_lines(payload: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = {
        el["id"]: (float(el["lon"]), float(el["lat"]))
        for el in payload.get("elements") or []
        if el.get("type") == "node" and "lon" in el and "lat" in el
    }
    out: list[dict[str, Any]] = []
    for el in payload.get("elements") or []:
        if el.get("type") != "way":
            continue
        tags = el.get("tags") or {}
        hwy = str(tags.get("highway") or "")
        if hwy not in _MAJOR and hwy not in {"tertiary", "residential", "unclassified"}:
            continue
        coords: list[list[float]] = []
        for nid in el.get("nodes") or []:
            if nid in nodes:
                lon, lat = nodes[nid]
                coords.append([lon, lat])
        if len(coords) < 2:
            continue
        out.append(
            {
                "name": str(tags.get("name") or tags.get("ref") or hwy),
                "highway": hwy,
                "coordinates": coords,
            }
        )
    return out


def _geojson_to_lines(fc: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for feat in fc.get("features") or []:
        geom = feat.get("geometry") or {}
        props = feat.get("properties") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates")
        hwy = str(props.get("highway") or props.get("class") or "")
        name = str(props.get("name") or props.get("ref") or hwy or "road")
        if gtype == "LineString" and isinstance(coords, list) and len(coords) >= 2:
            out.append({"name": name, "highway": hwy, "coordinates": [[float(c[0]), float(c[1])] for c in coords]})
        elif gtype == "MultiLineString" and isinstance(coords, list):
            for part in coords:
                if isinstance(part, list) and len(part) >= 2:
                    out.append(
                        {
                            "name": name,
                            "highway": hwy,
                            "coordinates": [[float(c[0]), float(c[1])] for c in part],
                        }
                    )
    return out


def ensure_nyc_arterials_cache(*, allow_network: bool = True, limit: int = 8000) -> Path | None:
    """Cache multi-vertex NYC arterial centerlines (LION SODA or OSM merge) to GeoJSON."""
    if ARTERIALS_GEOJSON.exists() and ARTERIALS_GEOJSON.stat().st_size > 50_000:
        return ARTERIALS_GEOJSON
    features: list[dict[str, Any]] = []
    if allow_network:
        try:
            import urllib.parse
            import urllib.request

            # Prefer motorway/trunk/primary/secondary analogs via RW_TYPE / street width heuristics
            params = {
                "$limit": str(limit),
                "$where": "rw_type in ('1','2','3')",
                "$select": "the_geom,street,rw_type,borocode",
            }
            url = f"{LION_URL}?{urllib.parse.urlencode(params)}"
            req = urllib.request.Request(url, headers={"User-Agent": "(nyc-flood-impact, ops@nycflood.local)"})
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                fc = json.loads(resp.read().decode("utf-8"))
            for feat in fc.get("features") or []:
                geom = feat.get("geometry") or {}
                props = feat.get("properties") or {}
                if geom.get("type") not in {"LineString", "MultiLineString"}:
                    continue
                features.append(
                    {
                        "type": "Feature",
                        "geometry": geom,
                        "properties": {
                            "name": props.get("street") or props.get("Street") or "Arterial",
                            "highway": "primary",
                            "class": "primary",
                            "rw_type": props.get("rw_type"),
                        },
                    }
                )
        except Exception:
            features = []
    if not features:
        # Offline merge of local OSM arterials into the cache path
        for path in _OSM_SOURCES[1:]:
            if not path.exists():
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(raw, dict) and raw.get("type") == "FeatureCollection":
                for feat in raw.get("features") or []:
                    props = feat.get("properties") or {}
                    hwy = str(props.get("highway") or props.get("class") or "")
                    if hwy and hwy not in _MAJOR and hwy not in {"tertiary"}:
                        continue
                    features.append(feat)
            elif isinstance(raw, dict) and "elements" in raw:
                for ln in _overpass_to_lines(raw):
                    if ln.get("highway") not in _MAJOR and ln.get("highway") not in {"tertiary"}:
                        continue
                    features.append(
                        {
                            "type": "Feature",
                            "geometry": {"type": "LineString", "coordinates": ln["coordinates"]},
                            "properties": {"name": ln["name"], "highway": ln["highway"], "class": ln["highway"]},
                        }
                    )
    if not features:
        return None
    ARTERIALS_GEOJSON.parent.mkdir(parents=True, exist_ok=True)
    ARTERIALS_GEOJSON.write_text(
        json.dumps({"type": "FeatureCollection", "features": features}),
        encoding="utf-8",
    )
    return ARTERIALS_GEOJSON


@lru_cache(maxsize=1)
def load_osm_centerlines() -> list[dict[str, Any]]:
    try:
        ensure_nyc_arterials_cache(allow_network=False)
    except Exception:
        pass
    lines: list[dict[str, Any]] = []
    for path in _OSM_SOURCES:
        if not path.exists():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(raw, dict) and raw.get("type") == "FeatureCollection":
            lines.extend(_geojson_to_lines(raw))
        elif isinstance(raw, dict) and "elements" in raw:
            lines.extend(_overpass_to_lines(raw))
    # Dedup by first/last + len
    seen: set[tuple[Any, ...]] = set()
    uniq: list[dict[str, Any]] = []
    for ln in lines:
        coords = ln["coordinates"]
        key = (round(coords[0][0], 5), round(coords[0][1], 5), round(coords[-1][0], 5), round(coords[-1][1], 5), len(coords))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(ln)
    return uniq


def _subpath_between(coords: list[list[float]], a: tuple[float, float], b: tuple[float, float]) -> list[list[float]]:
    """Return coordinate subsequence from nearest vertex to ``a`` through nearest to ``b``."""
    if len(coords) < 2:
        return [list(a), list(b)]
    ia = min(range(len(coords)), key=lambda i: _dist2((coords[i][0], coords[i][1]), a))
    ib = min(range(len(coords)), key=lambda i: _dist2((coords[i][0], coords[i][1]), b))
    if ia == ib:
        # Force a short multi-vertex path using neighbors
        ib = min(len(coords) - 1, ia + 1) if ia == 0 else ia - 1
    lo, hi = (ia, ib) if ia < ib else (ib, ia)
    sub = coords[lo : hi + 1]
    if len(sub) < 2:
        return [list(a), list(b)]
    # Ensure orientation a→b
    if _dist2((sub[0][0], sub[0][1]), a) > _dist2((sub[-1][0], sub[-1][1]), a):
        sub = list(reversed(sub))
    # Pin exact endpoints
    out = [[round(a[0], 6), round(a[1], 6)]]
    for c in sub[1:-1]:
        out.append([round(float(c[0]), 6), round(float(c[1]), 6)])
    out.append([round(b[0], 6), round(b[1], 6)])
    # Drop duplicate consecutive
    cleaned: list[list[float]] = [out[0]]
    for p in out[1:]:
        if abs(p[0] - cleaned[-1][0]) > 1e-7 or abs(p[1] - cleaned[-1][1]) > 1e-7:
            cleaned.append(p)
    return cleaned if len(cleaned) >= 2 else [list(a), list(b)]


def _crosses_open_water(path: list[list[float]]) -> bool:
    """Heuristic: long 2-point chord whose midpoint sits in open water (not shoreline arterials)."""
    if len(path) >= 4:
        return False
    if len(path) < 2:
        return True
    a, b = path[0], path[-1]
    length = _haversine_m(a[0], a[1], b[0], b[1])
    if length < 600:
        return False
    mid = ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)
    # Hudson channel only (west of West Side Hwy ~-74.017) — do NOT flag WSH/FDR shoreline
    if -74.055 <= mid[0] <= -74.022 and 40.68 <= mid[1] <= 40.88:
        return True
    # East River mid-channel (exclude FDR/East River Drive ~-73.97 shoreline)
    if -74.005 <= mid[0] <= -73.965 and 40.70 <= mid[1] <= 40.78:
        # require both endpoints on opposite boroughs-ish (wide lon span)
        if abs(a[0] - b[0]) > 0.015:
            return True
    # Upper New York Bay
    if -74.06 <= mid[0] <= -74.01 and 40.62 <= mid[1] <= 40.69:
        if abs(a[1] - b[1]) > 0.02 or abs(a[0] - b[0]) > 0.02:
            return True
    # Extremely long 2-point chords are never acceptable street centerlines
    return length > 3500 and len(path) == 2


def snap_segment_to_osm(
    lon1: float,
    lat1: float,
    lon2: float,
    lat2: float,
    *,
    name: str | None = None,
    lines: list[dict[str, Any]] | None = None,
) -> list[list[float]]:
    """Snap a graph edge to the best OSM centerline multi-vertex path."""
    lines = lines if lines is not None else load_osm_centerlines()
    a = (float(lon1), float(lat1))
    b = (float(lon2), float(lat2))
    mid = ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)
    want = _norm_name(name)
    best: tuple[float, list[list[float]]] | None = None

    for ln in lines:
        coords = ln["coordinates"]
        if len(coords) < 2:
            continue
        # Quick reject far from mid
        cmid = coords[len(coords) // 2]
        if abs(cmid[0] - mid[0]) > 0.08 or abs(cmid[1] - mid[1]) > 0.06:
            continue
        d_a = min(_dist2((c[0], c[1]), a) for c in coords)
        d_b = min(_dist2((c[0], c[1]), b) for c in coords)
        # ~120 m in deg² roughly 0.001^2
        # ~450 m endpoint tolerance (sparse emergency graph nodes vs dense OSM verts)
        if d_a > 0.004**2 or d_b > 0.004**2:
            continue
        nscore = 0.0
        nname = _norm_name(ln.get("name"))
        if want and nname:
            if want == nname or want in nname or nname in want:
                nscore = -0.5
            elif any(tok in nname for tok in want.split() if len(tok) > 3):
                nscore = -0.2
        hwy = str(ln.get("highway") or "")
        class_bonus = -0.05 if hwy in _MAJOR else 0.0
        score = d_a + d_b + nscore + class_bonus
        path = _subpath_between(coords, a, b)
        # If endpoints pin to nearby verts leaving <4 samples, expand along the OSM polyline
        if len(path) < 4 and len(coords) >= 4:
            path = [[round(float(c[0]), 6), round(float(c[1]), 6)] for c in coords]
        if len(path) < 3 and _crosses_open_water(path):
            continue
        if best is None or score < best[0]:
            best = (score, path)

    if best is not None and _is_valid_street_centerline(best[1]):
        return best[1]
    # Never invent geodesic densified chords — omit the edge entirely.
    return []


def _split_line_at_gaps(
    coords: list[list[float]], *, max_gap_m: float = 35.0
) -> list[list[list[float]]]:
    """Split a LineString into contiguous runs — never bridge gaps > max_gap_m."""
    if len(coords) < 2:
        return []
    runs: list[list[list[float]]] = [[coords[0]]]
    for c in coords[1:]:
        prev = runs[-1][-1]
        try:
            gap = _haversine_m(float(prev[0]), float(prev[1]), float(c[0]), float(c[1]))
        except (TypeError, ValueError, IndexError):
            runs.append([c])
            continue
        if gap > max_gap_m:
            runs.append([c])
        else:
            runs[-1].append(c)
    return runs


def _is_valid_street_centerline(path: list[list[float]], *, max_jump_m: float = 60.0) -> bool:
    """Require real multi-vertex street geometry (≥4 verts, no >60 m jumps)."""
    if not path or len(path) < 4:
        return False
    if _crosses_open_water(path):
        return False
    for i in range(1, len(path)):
        a, b = path[i - 1], path[i]
        try:
            if _haversine_m(float(a[0]), float(a[1]), float(b[0]), float(b[1])) > max_jump_m:
                return False
        except (TypeError, ValueError, IndexError):
            return False
    return True


def is_valid_street_centerline(path: list[list[float]], *, max_jump_m: float = 60.0) -> bool:
    return _is_valid_street_centerline(path, max_jump_m=max_jump_m)


def snap_emergency_roads_to_osm(graph: dict[str, Any]) -> dict[str, list[list[float]]]:
    """Return ``{edge_id: [[lon,lat], ...]}`` for emergency graph edges."""
    lines = load_osm_centerlines()
    nodes = {str(n["id"]): n for n in (graph.get("nodes") or []) if n.get("id") is not None}
    out: dict[str, list[list[float]]] = {}
    for e in graph.get("edges") or []:
        u, v = str(e.get("u")), str(e.get("v"))
        if u not in nodes or v not in nodes:
            continue
        try:
            lon1, lat1 = float(nodes[u]["lon"]), float(nodes[u]["lat"])
            lon2, lat2 = float(nodes[v]["lon"]), float(nodes[v]["lat"])
        except (KeyError, TypeError, ValueError):
            continue
        eid = str(e.get("id") or f"{u}-{v}")
        path = snap_segment_to_osm(lon1, lat1, lon2, lat2, name=str(e.get("name") or ""), lines=lines)
        if _is_valid_street_centerline(path):
            out[eid] = path
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(json.dumps({"n": len(out), "paths": out}), encoding="utf-8")
    except OSError:
        pass
    return out


def _borough_of(lon: float, lat: float) -> str:
    if lon < -74.05 and lat < 40.65:
        return "SI"
    if -74.03 <= lon <= -73.93 and 40.70 <= lat <= 40.88:
        return "MN"
    if lat > 40.79 and lon > -73.95:
        return "BX"
    if lon > -73.96 and 40.55 <= lat <= 40.80:
        return "BK" if lon <= -73.85 or lat < 40.72 else "QN"
    if lon <= -73.96 and 40.55 <= lat < 40.70:
        return "BK"
    return "OT"


def arterial_paths_for_flood_map(
    *,
    max_segments: int = 1600,
    bbox: tuple[float, float, float, float] = (-74.28, 40.48, -73.68, 40.92),
) -> list[dict[str, Any]]:
    """Real OSM/LION multi-vertex arterials for map overlay (never 2-point chords).

    Each OSM/LION way fragment stays its own LineString. Gaps >35 m split into
    separate features — never concatenate disconnected same-name segments.
    Returns paths with ≥4 vertices and ≤60 m consecutive jumps.
    """
    west, south, east, north = bbox
    try:
        load_osm_centerlines.cache_clear()  # type: ignore[attr-defined]
    except Exception:
        pass
    lines = load_osm_centerlines()
    out: list[dict[str, Any]] = []
    seg_i = 0
    for ln in lines:
        raw_coords = ln.get("coordinates") or []
        # Keep each contiguous run separate (no same-name merge across gaps)
        for part in _split_line_at_gaps(raw_coords, max_gap_m=35.0):
            if not _is_valid_street_centerline(part, max_jump_m=60.0):
                continue
            hwy = str(ln.get("highway") or "")
            mid_i = len(part) // 2
            lon, lat = float(part[mid_i][0]), float(part[mid_i][1])
            if not (west <= lon <= east and south <= lat <= north):
                continue
            length = 0.0
            for j in range(1, len(part)):
                length += _haversine_m(part[j - 1][0], part[j - 1][1], part[j][0], part[j][1])
            if length < 80.0:
                continue
            name = str(ln.get("name") or hwy or "Arterial")
            name_boost = 0
            low = name.lower()
            for tok in (
                "fdr",
                "west side",
                "9a",
                "harlem river",
                "canal",
                "125",
                "bqe",
                "brooklyn queens",
                "cross bronx",
                "deegan",
                "long island",
                "van wyck",
                "grand central",
                "belt",
                "bruckner",
                "staten island",
            ):
                if tok in low:
                    name_boost = -2
                    break
            out.append(
                {
                    "id": f"osm-arterial-{seg_i}",
                    "name": name,
                    "path": [[round(float(c[0]), 6), round(float(c[1]), 6)] for c in part],
                    "lon": round(lon, 5),
                    "lat": round(lat, 5),
                    "highway": hwy,
                    "length_m": round(length, 1),
                    "borough": _borough_of(lon, lat),
                    "_rank": (name_boost, 0 if hwy in _MAJOR else 1, -length),
                }
            )
            seg_i += 1
    out.sort(key=lambda r: r.get("_rank") or (0, 1, 0))
    by_boro: dict[str, list[dict[str, Any]]] = {}
    for r in out:
        by_boro.setdefault(str(r.get("borough") or "OT"), []).append(r)
    caps = {"MN": 280, "BK": 280, "QN": 280, "BX": 180, "SI": 140, "OT": 160}
    balanced: list[dict[str, Any]] = []
    for b, cap in caps.items():
        balanced.extend((by_boro.get(b) or [])[:cap])
    used = {r["id"] for r in balanced}
    for r in out:
        if r["id"] not in used:
            balanced.append(r)
        if len(balanced) >= max_segments:
            break
    for r in balanced:
        r.pop("_rank", None)
    return balanced[:max_segments]
