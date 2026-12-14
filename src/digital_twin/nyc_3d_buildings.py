"""Citywide 3D building footprints for MapLibre/deck.gl 3D City mode.

Caches real NYC Open Data polygons for key neighborhoods under
``outputs/cache/nyc_3d_buildings.json``, with deterministic procedural
fallback so 3D City always has extrudable geometry offline.
"""

from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
CACHE_PATH = REPO_ROOT / "outputs" / "cache" / "nyc_3d_buildings.json"
SOCRATA_URL = "https://data.cityofnewyork.us/resource/5zhs-2jue.geojson"

# Focus corridors for Decision Desk 3D City
NEIGHBORHOOD_PINS: list[tuple[str, float, float]] = [
    ("gowanus", -73.9875, 40.6786),
    ("red_hook", -74.0148, 40.6732),
    ("lower_manhattan", -74.0055, 40.7070),
    ("financial_district", -74.0100, 40.7075),
    ("dumbo", -73.9880, 40.7030),
    ("long_island_city", -73.9440, 40.7470),
]

METERS_PER_DEG_LAT = 111_000.0


def _meters_per_deg_lon(lat: float) -> float:
    return METERS_PER_DEG_LAT * math.cos(math.radians(float(lat)))


def _oriented_rect(lon: float, lat: float, *, w_m: float, d_m: float, bearing: float) -> list[list[float]]:
    ang = math.radians(bearing)
    hx, hz = w_m / 2.0, d_m / 2.0
    mpl = _meters_per_deg_lon(lat)
    ring: list[list[float]] = []
    for x, z in ((-hx, -hz), (hx, -hz), (hx, hz), (-hx, hz), (-hx, -hz)):
        rx = x * math.cos(ang) - z * math.sin(ang)
        rz = x * math.sin(ang) + z * math.cos(ang)
        ring.append([round(lon + rx / mpl, 6), round(lat - rz / METERS_PER_DEG_LAT, 6)])
    return ring


def _hour_scales() -> list[float]:
    return [min(1.0, max(0.02, math.exp(-((h - 14.0) ** 2) / (2 * 5.5**2)))) for h in range(25)]


def _depth_hourly_for_point(lon: float, lat: float, *, peak: float) -> list[float]:
    scales = _hour_scales()
    # Coastal / low-lying boost near harbor
    coastal = 1.0 + max(0.0, (-74.00 - lon) * 2.0) + max(0.0, (40.72 - lat) * 1.5)
    p = float(peak) * float(np.clip(coastal, 0.7, 1.6))
    return [round(p * s, 4) for s in scales]


def _procedural_neighborhood(name: str, lon: float, lat: float, *, n: int = 28) -> list[dict[str, Any]]:
    seed = abs(hash((name, round(lon, 4), round(lat, 4)))) % (2**32)
    rng = np.random.default_rng(seed)
    bearing = 8.0 if "manhattan" in name or name == "dumbo" else 92.0 if "queens" in name or "island" in name else 12.0
    out: list[dict[str, Any]] = []
    for side in (-1, 1):
        for i in range(n // 2):
            along = (i - n // 4) * float(rng.uniform(7.0, 11.0))
            across = side * float(rng.uniform(14.0, 22.0))
            ang = math.radians(bearing)
            dx = along * math.cos(ang) - across * math.sin(ang)
            dz = along * math.sin(ang) + across * math.cos(ang)
            clon = lon + dx / _meters_per_deg_lon(lat)
            clat = lat - dz / METERS_PER_DEG_LAT
            if name in {"lower_manhattan", "financial_district"}:
                height = float(rng.choice([24, 40, 70, 110, 160, 220]))
                front = float(rng.uniform(10, 28))
            elif name == "long_island_city":
                height = float(rng.choice([18, 28, 45, 80, 120]))
                front = float(rng.uniform(8, 22))
            elif name == "dumbo":
                height = float(rng.choice([14, 18, 24, 32, 48]))
                front = float(rng.uniform(7, 16))
            else:
                height = float(rng.choice([10, 14, 18, 24, 36, 48]))
                front = float(rng.uniform(6, 20))
            depth = float(rng.uniform(12, 30))
            peak = float(rng.uniform(0.05, 0.95))
            poly = _oriented_rect(clon, clat, w_m=front, d_m=depth, bearing=bearing)
            out.append(
                {
                    "id": f"{name}-{side}-{i}",
                    "neighborhood": name,
                    "polygon": poly,
                    "height_m": round(height, 1),
                    "depth_hourly": _depth_hourly_for_point(clon, clat, peak=peak),
                }
            )
    return out


def _fetch_socrata_near(lon: float, lat: float, *, radius_m: float = 220.0, limit: int = 80) -> list[dict[str, Any]]:
    where = f"within_circle(the_geom,{lat},{lon},{int(radius_m)})"
    params = urllib.parse.urlencode({"$where": where, "$limit": str(limit)})
    url = f"{SOCRATA_URL}?{params}"
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "nyc-flood-impact/1.0 (+3d-city-buildings)",
                "Accept": "application/json, application/geo+json",
            },
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return list(data.get("features") or [])
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError):
        return []


def _feature_to_footprint(feat: dict[str, Any], *, neighborhood: str) -> dict[str, Any] | None:
    props = dict(feat.get("properties") or {})
    geom = feat.get("geometry") or {}
    gtype = geom.get("type")
    coords = geom.get("coordinates")
    if gtype == "Polygon" and coords:
        ring = [[float(p[0]), float(p[1])] for p in coords[0] if len(p) >= 2]
    elif gtype == "MultiPolygon" and coords:
        ring = [[float(p[0]), float(p[1])] for p in coords[0][0] if len(p) >= 2]
    else:
        return None
    if len(ring) < 3:
        return None
    clon = sum(p[0] for p in ring) / len(ring)
    clat = sum(p[1] for p in ring) / len(ring)
    height = props.get("heightroof") or props.get("height_roof") or props.get("height_roof_m")
    if height is None and props.get("height_roof_ft") is not None:
        height = float(props["height_roof_ft"]) * 0.3048
    height_m = float(height or 16.0)
    if height_m > 200:  # likely feet
        height_m *= 0.3048
    peak = float(props.get("hmax_m") or props.get("max_depth_m") or 0.25)
    return {
        "id": str(props.get("bin") or props.get("id") or f"{neighborhood}-{abs(hash((clon, clat))) % 10**7}"),
        "neighborhood": neighborhood,
        "polygon": ring,
        "height_m": round(height_m, 1),
        "depth_hourly": _depth_hourly_for_point(clon, clat, peak=max(0.05, peak)),
    }


def build_building_footprints_3d(
    *,
    allow_network: bool = True,
    use_cache: bool = True,
    max_buildings: int = 900,
) -> list[dict[str, Any]]:
    """Load / build extruded building footprints for 3D City mode."""
    if use_cache and CACHE_PATH.exists():
        try:
            cached = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            feats = list(cached.get("buildings") or cached if isinstance(cached, list) else [])
            if len(feats) >= 40:
                return feats[:max_buildings]
        except Exception:
            pass

    t0 = time.perf_counter()
    buildings: list[dict[str, Any]] = []
    seen: set[str] = set()

    if allow_network:
        for name, lon, lat in NEIGHBORHOOD_PINS:
            for feat in _fetch_socrata_near(lon, lat, radius_m=200.0, limit=60):
                b = _feature_to_footprint(feat, neighborhood=name)
                if b is None or b["id"] in seen:
                    continue
                seen.add(b["id"])
                buildings.append(b)
                if len(buildings) >= max_buildings:
                    break
            if len(buildings) >= max_buildings:
                break

    if len(buildings) < 60:
        for name, lon, lat in NEIGHBORHOOD_PINS:
            for b in _procedural_neighborhood(name, lon, lat, n=24):
                if b["id"] in seen:
                    continue
                seen.add(b["id"])
                buildings.append(b)
            if len(buildings) >= max_buildings:
                break

    buildings = buildings[:max_buildings]
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(
            json.dumps(
                {
                    "buildings": buildings,
                    "n": len(buildings),
                    "built_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "source": "socrata+procedural" if allow_network else "procedural",
                },
                allow_nan=False,
            ),
            encoding="utf-8",
        )
    except Exception:
        pass
    return buildings
