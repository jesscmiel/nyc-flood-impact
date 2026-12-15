"""Real-block urban geometry reconstruction for Street View.

Given a clicked ``(lon, lat)`` in NYC, builds a local street-canyon scene:
real/nearby building footprints within 180 m (projected to local meters),
architectural typology, street-axis alignment, local infrastructure, and
hourly SFINCS depth samples. Results are cached under ``outputs/cache/blocks/``
for <5 ms repeat clicks and offline resilience.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
CACHE_DIR = REPO_ROOT / "outputs" / "cache" / "blocks"
SOCRATA_BUILDING_URL = "https://data.cityofnewyork.us/resource/5zhs-2jue.geojson"
OVERPASS_URLS = (
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/API/interpreter",
    "https://overpass-api.de/api/interpreter",
)
BLOCK_RADIUS_M = 180.0
METERS_PER_DEG_LAT = 111_000.0
SOCRATA_TIMEOUT_S = 20.0
OVERPASS_TIMEOUT_S = 22.0
BLOCK_SCHEMA_VERSION = 3

NEIGHBORHOOD_TYPOLOGY_LABEL: dict[str, str] = {
    "gowanus": "Gowanus Industrial & Brick Rowhouse",
    "red_hook": "Gowanus Industrial & Brick Rowhouse",
    "manhattan": "Lower Manhattan High-Rise",
    "lower_manhattan": "Lower Manhattan High-Rise",
    "soho": "SoHo/Tribeca Cast-Iron & Loft",
    "tribeca": "SoHo/Tribeca Cast-Iron & Loft",
    "queens": "Queens Detached/Two-Family",
}

FACADE_STYLES = ("red_brick", "brownstone", "limestone", "cast_iron", "glass_curtain")
ROOF_STYLES = ("flat_parapet", "pitched", "setback_tower")

# Benchmark street-block presets used by the dashboard quick-jump UI.
BLOCK_PRESETS: dict[str, dict[str, Any]] = {
    "gowanus_carroll_3rd": {
        "label": "Carroll St & 3rd Ave (Gowanus)",
        "lon": -73.9875,
        "lat": 40.6786,
        "neighborhood": "gowanus",
        "address": "Carroll St & 3rd Ave, Brooklyn",
    },
    "manhattan_fulton_water": {
        "label": "Fulton St & Water St (Lower Manhattan)",
        "lon": -74.0055,
        "lat": 40.7070,
        "neighborhood": "manhattan",
        "address": "Fulton St & Water St, Manhattan",
    },
    "queens_hollis_198": {
        "label": "Hollis Ave & 198th St (Queens)",
        "lon": -73.7620,
        "lat": 40.7105,
        "neighborhood": "queens",
        "address": "Hollis Ave & 198th St, Queens",
    },
    "redhook_vanbrunt_beard": {
        "label": "Van Brunt St & Beard St (Red Hook)",
        "lon": -74.0148,
        "lat": 40.6732,
        "neighborhood": "gowanus",
        "address": "Van Brunt St & Beard St, Brooklyn",
    },
}

TYPOLOGIES = (
    "modern_glass_tower",
    "prewar_brick",
    "brownstone_rowhouse",
    "industrial_loft",
    "midrise_masonry",
)


@dataclass
class BlockBuilding:
    bin: str
    name: str
    footprint_lonlat: list[list[float]]
    footprint_local_m: list[list[float]]  # [[dx, dz], ...]
    height_roof_m: float
    ground_elevation_m: float
    construction_year: int
    typology: str
    frontage_m: float
    area_m2: float
    hmax_m: float = 0.0
    depth_hourly_m: list[float] = field(default_factory=list)
    facade_style: str = "red_brick"
    roof_style: str = "flat_parapet"
    height_m: float = 0.0  # alias of height_roof_m for FE

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["height_m"] = float(self.height_roof_m)
        d["h_hourly"] = list(self.depth_hourly_m)
        return d


@dataclass
class BlockInfra:
    kind: str  # subway | substation | hospital | bioswale | report_311 | floodnet
    id: str
    name: str
    lon: float
    lat: float
    dx: float
    dz: float
    hmax_m: float = 0.0
    compromised: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def meters_per_deg_lon(lat: float) -> float:
    return METERS_PER_DEG_LAT * math.cos(math.radians(float(lat)))


def lonlat_to_local_m(
    lon: float,
    lat: float,
    *,
    origin_lon: float,
    origin_lat: float,
) -> tuple[float, float]:
    """Project WGS84 to local meters (dx east, dz south-negative north)."""
    dx = (float(lon) - float(origin_lon)) * meters_per_deg_lon(origin_lat)
    dz = -(float(lat) - float(origin_lat)) * METERS_PER_DEG_LAT
    return dx, dz


def local_m_to_lonlat(
    dx: float,
    dz: float,
    *,
    origin_lon: float,
    origin_lat: float,
) -> tuple[float, float]:
    lon = float(origin_lon) + float(dx) / meters_per_deg_lon(origin_lat)
    lat = float(origin_lat) - float(dz) / METERS_PER_DEG_LAT
    return lon, lat


def haversine_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def ring_centroid(ring: Sequence[Sequence[float]]) -> tuple[float, float]:
    xs = [float(p[0]) for p in ring if len(p) >= 2]
    ys = [float(p[1]) for p in ring if len(p) >= 2]
    if not xs:
        return 0.0, 0.0
    return sum(xs) / len(xs), sum(ys) / len(ys)


def ring_area_m2(ring_local: Sequence[Sequence[float]]) -> float:
    """Shoelace area in local meters."""
    if len(ring_local) < 3:
        return 0.0
    a = 0.0
    n = len(ring_local)
    for i in range(n):
        x1, z1 = float(ring_local[i][0]), float(ring_local[i][1])
        x2, z2 = float(ring_local[(i + 1) % n][0]), float(ring_local[(i + 1) % n][1])
        a += x1 * z2 - x2 * z1
    return abs(a) * 0.5


def ring_frontage_m(ring_local: Sequence[Sequence[float]]) -> float:
    """Shortest exterior edge ≈ street frontage for row buildings."""
    if len(ring_local) < 2:
        return 0.0
    edges: list[float] = []
    n = len(ring_local)
    for i in range(n - 1):
        dx = float(ring_local[i + 1][0]) - float(ring_local[i][0])
        dz = float(ring_local[i + 1][1]) - float(ring_local[i][1])
        edges.append(math.hypot(dx, dz))
    edges = [e for e in edges if e > 0.5]
    return min(edges) if edges else 0.0


def classify_typology(
    *,
    height_m: float,
    frontage_m: float,
    area_m2: float,
    construction_year: int | None = None,
    neighborhood: str | None = None,
) -> str:
    """Architectural facade style from real dimensions & construction era."""
    year = int(construction_year or 1930)
    h = float(height_m)
    front = float(frontage_m)
    area = float(area_m2)
    hood = (neighborhood or "").lower()
    if hood in {"soho", "tribeca"} and h < 40.0:
        return "industrial_loft"
    if h >= 45.0:
        return "modern_glass_tower"
    if area > 1200.0 and h < 28.0:
        return "industrial_loft"
    if front < 9.0 and h < 18.0:
        return "brownstone_rowhouse"
    if year < 1945 and h < 35.0:
        return "prewar_brick"
    return "midrise_masonry"


def classify_facade_style(typology: str, *, neighborhood: str | None = None) -> str:
    hood = (neighborhood or "").lower()
    if hood in {"soho", "tribeca"}:
        return "cast_iron"
    return {
        "modern_glass_tower": "glass_curtain",
        "prewar_brick": "red_brick",
        "brownstone_rowhouse": "brownstone",
        "industrial_loft": "cast_iron",
        "midrise_masonry": "limestone",
    }.get(typology, "red_brick")


def classify_roof_style(height_m: float, typology: str) -> str:
    if float(height_m) >= 55.0 or typology == "modern_glass_tower":
        return "setback_tower"
    if typology == "brownstone_rowhouse":
        return "pitched"
    return "flat_parapet"


def feet_to_meters(ft: float) -> float:
    return float(ft) * 0.3048


def _cache_key(lon: float, lat: float, radius_m: float = BLOCK_RADIUS_M) -> str:
    raw = f"{lon:.5f},{lat:.5f},{radius_m:.0f}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _cache_path(lon: float, lat: float, radius_m: float = BLOCK_RADIUS_M) -> Path:
    """Persistent disk cache keyed by rounded lat/lon (plus legacy hash fallback)."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR / f"{float(lat):.4f}_{float(lon):.4f}.json"


def _legacy_cache_path(lon: float, lat: float, radius_m: float = BLOCK_RADIUS_M) -> Path:
    return CACHE_DIR / f"block_{_cache_key(lon, lat, radius_m)}.json"


def load_cached_block(lon: float, lat: float, radius_m: float = BLOCK_RADIUS_M) -> dict[str, Any] | None:
    for path in (_cache_path(lon, lat, radius_m), _legacy_cache_path(lon, lat, radius_m)):
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            # Bust pre-Overpass dark canyon caches (no schema / old schema).
            if int(data.get("schema_version") or 0) < BLOCK_SCHEMA_VERSION:
                continue
            data["cache_hit"] = True
            data["cache_path"] = str(path)
            return data
        except Exception:
            continue
    return None


def save_block_cache(scene: dict[str, Any]) -> Path:
    lon = float(scene["origin"]["lon"])
    lat = float(scene["origin"]["lat"])
    path = _cache_path(lon, lat, float(scene.get("radius_m") or BLOCK_RADIUS_M))
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(scene)
    payload["cached_at"] = time.time()
    path.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
    return path


def _point_in_depth_grid(
    lon: float,
    lat: float,
    depth: np.ndarray | None,
    bounds: dict[str, float] | None,
) -> float:
    if depth is None or depth.size == 0 or not bounds:
        return 0.0
    rows, cols = depth.shape[:2]
    west, east = float(bounds["west"]), float(bounds["east"])
    south, north = float(bounds["south"]), float(bounds["north"])
    if east == west or north == south:
        return 0.0
    c = int(np.clip(round((lon - west) / (east - west) * (cols - 1)), 0, cols - 1))
    r = int(np.clip(round((north - lat) / (north - south) * (rows - 1)), 0, rows - 1))
    val = float(depth[r, c])
    return val if math.isfinite(val) else 0.0


def _sample_dem_elevation(lon: float, lat: float, root: Path = REPO_ROOT) -> float:
    """Best-effort 1m/30m DEM sample; synthetic gradient fallback."""
    dem_candidates = [
        root / "data" / "raw" / "terrain" / "dem_usgs_metro_work30m.tif",
        root / "data" / "raw" / "terrain" / "dem_usgs_citywide.tif",
        root / "data" / "raw" / "terrain" / "dem.tif",
    ]
    for path in dem_candidates:
        if not path.exists():
            continue
        try:
            import rasterio

            with rasterio.open(path) as ds:
                row, col = ds.index(lon, lat)
                if 0 <= row < ds.height and 0 <= col < ds.width:
                    val = float(ds.read(1)[row, col])
                    if math.isfinite(val):
                        return val
        except Exception:
            continue
    # Coastal-ish synthetic grade: lower near harbor
    return 2.2 + max(0.0, (lat - 40.65) * 40.0) + max(0.0, (lon + 74.02) * 8.0)


def _load_local_building_features(root: Path = REPO_ROOT) -> list[dict[str, Any]]:
    """Prefer scene/exposure footprints; fall back to decision-desk points."""
    feats: list[dict[str, Any]] = []
    # Ensemble exposed assets (points / lines)
    exposed = root / "outputs" / "sfincs_gpu_ensemble" / "vector" / "exposed_assets.geojson"
    if exposed.exists():
        try:
            data = json.loads(exposed.read_text(encoding="utf-8"))
            for f in data.get("features") or []:
                props = dict(f.get("properties") or {})
                if props.get("asset_type") == "road":
                    continue
                geom = f.get("geometry") or {}
                if geom.get("type") == "Polygon":
                    feats.append(f)
                elif geom.get("type") == "Point":
                    feats.append(f)
        except Exception:
            pass
    # Decision desk assets
    desk = root / "outputs" / "decision_desk_assets.json"
    if desk.exists():
        try:
            payload = json.loads(desk.read_text(encoding="utf-8"))
            for asset in payload.get("assets") or []:
                if asset.get("asset_type") == "road":
                    continue
                lon, lat = asset.get("lon"), asset.get("lat")
                if lon is None or lat is None:
                    continue
                feats.append(
                    {
                        "type": "Feature",
                        "properties": {
                            "id": asset.get("id"),
                            "name": asset.get("name") or asset.get("id"),
                            "heightroof": asset.get("heightroof") or 16.0,
                            "asset_type": asset.get("asset_type") or "facility",
                            "construction_year": asset.get("construction_year") or 1935,
                            "bin": asset.get("bin") or asset.get("id"),
                            "hmax_m": asset.get("max_depth_m") or asset.get("hmax_m") or 0.0,
                            "provenance": "decision_desk",
                        },
                        "geometry": {"type": "Point", "coordinates": [float(lon), float(lat)]},
                    }
                )
        except Exception:
            pass
    return feats


def _fetch_socrata_buildings(lon: float, lat: float, radius_m: float = BLOCK_RADIUS_M) -> list[dict[str, Any]]:
    """Query NYC Open Data building footprints within radius; returns [] if offline."""
    where = f"within_circle(the_geom,{lat},{lon},{int(radius_m)})"
    params = urllib.parse.urlencode({"$where": where, "$limit": "200"})
    url = f"{SOCRATA_BUILDING_URL}?{params}"
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "nyc-flood-impact/1.0 (+https://github.com/nyc-flood-impact; Decision Desk block twin)",
                "Accept": "application/json, application/geo+json",
            },
        )
        with urllib.request.urlopen(req, timeout=SOCRATA_TIMEOUT_S) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        feats = list(data.get("features") or [])
        for f in feats:
            props = dict(f.get("properties") or {})
            props["provenance"] = "nyc_opendata_5zhs-2jue"
            f["properties"] = props
        return feats
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError, OSError):
        return []


def _material_to_facade(material: str | None, building: str | None = None) -> str:
    m = (material or "").lower()
    b = (building or "").lower()
    if "glass" in m or "curtain" in m:
        return "glass_curtain"
    if "stone" in m or "limestone" in m or "marble" in m:
        return "limestone"
    if "concrete" in m or "cement" in m:
        return "cast_iron"
    if "brick" in m or b in {"terrace", "house", "semidetached_house", "residential"}:
        return "red_brick"
    if "brownstone" in m or "sandstone" in m:
        return "brownstone"
    return "red_brick"


def _overpass_ql(lon: float, lat: float, radius_m: float) -> str:
    r = max(60, int(radius_m))
    return f"""
[out:json][timeout:20];
(
  way["building"](around:{r},{lat},{lon});
  relation["building"](around:{r},{lat},{lon});
  way["highway"~"^(primary|secondary|tertiary|residential|unclassified|trunk|service)$"](around:{r},{lat},{lon});
  node["natural"="tree"](around:{r},{lat},{lon});
  node["railway"="subway_entrance"](around:{r},{lat},{lon});
  way["natural"="water"](around:{r},{lat},{lon});
  way["man_made"~"^(pier|quay)$"](around:{r},{lat},{lon});
);
out body;
>;
out skel qt;
""".strip()


def _fetch_overpass_site(lon: float, lat: float, radius_m: float = BLOCK_RADIUS_M) -> dict[str, Any]:
    """OpenStreetMap Overpass extract: buildings, roads, trees, subway entrances."""
    payload = urllib.parse.urlencode({"data": _overpass_ql(lon, lat, radius_m)}).encode("utf-8")
    data: dict[str, Any] | None = None
    last_err: Exception | None = None
    for endpoint in OVERPASS_URLS:
        try:
            req = urllib.request.Request(
                endpoint,
                data=payload,
                headers={
                    "User-Agent": "nyc-flood-impact/1.0 (+Decision Desk OSM block twin)",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=OVERPASS_TIMEOUT_S) as resp:
                raw = resp.read().decode("utf-8")
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("elements") is not None:
                data = parsed
                break
            if isinstance(parsed, dict) and parsed.get("error"):
                last_err = RuntimeError(str(parsed.get("error")))
                continue
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError, OSError) as exc:
            last_err = exc
            continue
    if data is None:
        _ = last_err
        return {"buildings": [], "roads": [], "trees": [], "subway_entrances": [], "street_names": []}

    nodes: dict[int, tuple[float, float]] = {}
    for el in data.get("elements") or []:
        if el.get("type") == "node" and "lat" in el and "lon" in el:
            nodes[int(el["id"])] = (float(el["lon"]), float(el["lat"]))

    buildings: list[dict[str, Any]] = []
    roads: list[dict[str, Any]] = []
    trees: list[dict[str, Any]] = []
    subway: list[dict[str, Any]] = []
    street_names: list[str] = []

    for el in data.get("elements") or []:
        tags = el.get("tags") or {}
        etype = el.get("type")
        if etype == "node" and tags.get("natural") == "tree":
            trees.append(
                {
                    "lon": float(el["lon"]),
                    "lat": float(el["lat"]),
                    "id": f"osm-tree-{el['id']}",
                }
            )
            continue
        if etype == "node" and tags.get("railway") == "subway_entrance":
            subway.append(
                {
                    "lon": float(el["lon"]),
                    "lat": float(el["lat"]),
                    "id": f"osm-subway-{el['id']}",
                    "name": tags.get("name") or "Subway Entrance",
                }
            )
            continue
        if etype != "way":
            continue
        nds = [nodes[i] for i in (el.get("nodes") or []) if i in nodes]
        if len(nds) < 2:
            continue
        if tags.get("building"):
            ring = [[p[0], p[1]] for p in nds]
            if ring[0] != ring[-1]:
                ring.append(ring[0])
            levels = tags.get("building:levels")
            height = tags.get("height")
            try:
                height_m = float(str(height).replace("m", "").strip()) if height else None
            except ValueError:
                height_m = None
            if height_m is None and levels is not None:
                try:
                    height_m = float(levels) * 3.2
                except ValueError:
                    height_m = None
            buildings.append(
                {
                    "type": "Feature",
                    "properties": {
                        "id": f"osm-{el['id']}",
                        "bin": f"OSM{int(el['id']) % 10_000_000:07d}",
                        "name": tags.get("name") or tags.get("addr:housename") or f"OSM Bldg {el['id']}",
                        "addr:street": tags.get("addr:street"),
                        "heightroof": height_m or 14.0,
                        "building:material": tags.get("building:material") or tags.get("material"),
                        "building": tags.get("building"),
                        "facade_style": _material_to_facade(
                            tags.get("building:material") or tags.get("material"),
                            tags.get("building"),
                        ),
                        "provenance": "osm_overpass",
                    },
                    "geometry": {"type": "Polygon", "coordinates": [ring]},
                }
            )
            if tags.get("addr:street") and tags["addr:street"] not in street_names:
                street_names.append(tags["addr:street"])
        elif tags.get("highway"):
            name = tags.get("name")
            if name and name not in street_names:
                street_names.append(name)
            roads.append(
                {
                    "id": f"osm-road-{el['id']}",
                    "name": name or tags.get("highway"),
                    "highway": tags.get("highway"),
                    "lanes": tags.get("lanes"),
                    "coordinates": [[p[0], p[1]] for p in nds],
                }
            )

    return {
        "buildings": buildings,
        "roads": roads,
        "trees": trees,
        "subway_entrances": subway,
        "street_names": street_names,
    }


def _oriented_rect(
    lon: float,
    lat: float,
    *,
    width_m: float,
    depth_m: float,
    bearing_deg: float,
) -> list[list[float]]:
    """Axis-aligned footprint in lon/lat from local meters."""
    ang = math.radians(bearing_deg)
    hx, hz = width_m / 2.0, depth_m / 2.0
    corners = [(-hx, -hz), (hx, -hz), (hx, hz), (-hx, hz), (-hx, -hz)]
    ring: list[list[float]] = []
    cos_a, sin_a = math.cos(ang), math.sin(ang)
    mpl = meters_per_deg_lon(lat)
    for x, z in corners:
        rx = x * cos_a - z * sin_a
        rz = x * sin_a + z * cos_a
        ring.append([lon + rx / mpl, lat - rz / METERS_PER_DEG_LAT])
    return ring


def _synthetic_block_buildings(
    lon: float,
    lat: float,
    *,
    neighborhood: str = "gowanus",
    n: int = 28,
) -> list[dict[str, Any]]:
    """Offline-resilient procedural real-looking block fabric around click."""
    rng = np.random.default_rng(abs(hash((round(lon, 4), round(lat, 4)))) % (2**32))
    feats: list[dict[str, Any]] = []
    # Two parallel rows of buildings facing a street along ~N/S or E/W
    street_bearing = 8.0 if neighborhood in ("gowanus", "manhattan") else 92.0
    for side in (-1, 1):
        for i in range(n // 2):
            along = (i - n // 4) * (7.5 + float(rng.uniform(0, 3)))
            across = side * (14.0 + float(rng.uniform(0, 4)))
            ang = math.radians(street_bearing)
            dx = along * math.cos(ang) - across * math.sin(ang)
            dz = along * math.sin(ang) + across * math.cos(ang)
            clon, clat = local_m_to_lonlat(dx, dz, origin_lon=lon, origin_lat=lat)
            if neighborhood == "manhattan":
                height = float(rng.choice([12, 18, 28, 55, 90, 140, 180]))
                year = int(rng.choice([1910, 1925, 1955, 1980, 2005, 2018]))
                front = float(rng.uniform(6, 22))
            elif neighborhood == "queens":
                height = float(rng.choice([8, 10, 12, 14, 18, 22]))
                year = int(rng.choice([1920, 1935, 1948, 1960]))
                front = float(rng.uniform(5.5, 9.5))
            else:  # gowanus / red hook
                height = float(rng.choice([9, 12, 15, 18, 24, 32, 48]))
                year = int(rng.choice([1890, 1912, 1928, 1940, 1975, 2008]))
                front = float(rng.uniform(6, 28))
            depth = float(rng.uniform(12, 28))
            ring = _oriented_rect(
                clon,
                clat,
                width_m=front,
                depth_m=depth,
                bearing_deg=street_bearing + (90 if side > 0 else 0),
            )
            feats.append(
                {
                    "type": "Feature",
                    "properties": {
                        "id": f"synth-{side}-{i}",
                        "bin": f"SYN{abs(hash((clon, clat))) % 10_000_000:07d}",
                        "name": f"Block Bldg {i + 1}",
                        "heightroof": height,
                        "height_roof_ft": height / 0.3048,
                        "construction_year": year,
                        "ground_elevation": 2.5,
                        "provenance": "synthetic_block_fabric",
                    },
                    "geometry": {"type": "Polygon", "coordinates": [ring]},
                }
            )
    return feats


def _feature_to_building(
    feat: dict[str, Any],
    *,
    origin_lon: float,
    origin_lat: float,
    depth: np.ndarray | None = None,
    bounds: dict[str, float] | None = None,
    hour_scales: Sequence[float] | None = None,
    neighborhood: str | None = None,
) -> BlockBuilding | None:
    props = dict(feat.get("properties") or {})
    geom = feat.get("geometry") or {}
    gtype = geom.get("type")
    coords = geom.get("coordinates")
    ring_ll: list[list[float]]
    if gtype == "Polygon" and coords:
        ring_ll = [[float(p[0]), float(p[1])] for p in coords[0] if len(p) >= 2]
    elif gtype == "MultiPolygon" and coords:
        ring_ll = [[float(p[0]), float(p[1])] for p in coords[0][0] if len(p) >= 2]
    elif gtype == "Point" and coords:
        lon, lat = float(coords[0]), float(coords[1])
        h = float(props.get("heightroof") or props.get("height_roof") or 16.0)
        front = 8.0 if h < 20 else 14.0
        ring_ll = _oriented_rect(lon, lat, width_m=front, depth_m=front * 1.4, bearing_deg=float(hash(str(props.get("id"))) % 60))
    else:
        return None
    if len(ring_ll) < 3:
        return None
    clon, clat = ring_centroid(ring_ll)
    if haversine_m(origin_lon, origin_lat, clon, clat) > BLOCK_RADIUS_M * 1.15:
        return None
    ring_local = [
        list(lonlat_to_local_m(p[0], p[1], origin_lon=origin_lon, origin_lat=origin_lat)) for p in ring_ll
    ]
    # height: prefer meters; convert feet fields when present
    height = props.get("heightroof") or props.get("height_roof") or props.get("height_roof_m")
    if height is None and props.get("height_roof_ft") is not None:
        height = feet_to_meters(float(props["height_roof_ft"]))
    elif height is None and props.get("heightroof_ft") is not None:
        height = feet_to_meters(float(props["heightroof_ft"]))
    height_m = float(height or 12.0)
    if props.get("facade_style"):
        props["_forced_facade"] = props["facade_style"]
    if height_m > 120 and props.get("height_roof_ft") is None and "ft" in str(props.get("units", "")).lower():
        height_m = feet_to_meters(height_m)
    # Socrata often stores height in feet under heightroof
    if height_m > 200:  # almost certainly feet
        height_m = feet_to_meters(height_m)
    year = int(props.get("construction_year") or props.get("year_built") or props.get("cnstrct_yr") or 1930)
    ground = float(props.get("ground_elevation") or props.get("groundelev") or _sample_dem_elevation(clon, clat))
    front = ring_frontage_m(ring_local)
    area = ring_area_m2(ring_local)
    typ = classify_typology(
        height_m=height_m,
        frontage_m=front,
        area_m2=area,
        construction_year=year,
        neighborhood=neighborhood,
    )
    facade = str(props.get("_forced_facade") or props.get("facade_style") or "") or classify_facade_style(
        typ, neighborhood=neighborhood
    )
    roof = classify_roof_style(height_m, typ)
    hmax = float(props.get("hmax_m") or props.get("max_depth_m") or 0.0)
    sampled = _point_in_depth_grid(clon, clat, depth, bounds)
    if sampled > 0:
        hmax = sampled
    scales = list(hour_scales or [1.0] * 25)
    peak = max(scales) if scales else 1.0
    depth_hourly = [float(hmax) * (float(s) / peak if peak else 1.0) for s in scales[:25]]
    while len(depth_hourly) < 25:
        depth_hourly.append(depth_hourly[-1] if depth_hourly else 0.0)
    return BlockBuilding(
        bin=str(props.get("bin") or props.get("id") or f"bldg-{abs(hash((clon, clat))) % 10**7}"),
        name=str(props.get("name") or props.get("address") or props.get("bin") or "Building"),
        footprint_lonlat=ring_ll,
        footprint_local_m=ring_local,
        height_roof_m=round(height_m, 2),
        ground_elevation_m=round(ground, 2),
        construction_year=year,
        typology=typ,
        frontage_m=round(front, 2),
        area_m2=round(area, 1),
        hmax_m=round(float(hmax), 3),
        depth_hourly_m=[round(v, 3) for v in depth_hourly],
        facade_style=facade,
        roof_style=roof,
        height_m=round(height_m, 2),
    )


def infer_street_axis(buildings: Sequence[BlockBuilding]) -> dict[str, Any]:
    """Infer street centerline angle from dominant building frontage edges."""
    angles: list[float] = []
    for b in buildings:
        ring = b.footprint_local_m
        if len(ring) < 2:
            continue
        best_len = 0.0
        best_ang = 0.0
        for i in range(len(ring) - 1):
            dx = float(ring[i + 1][0]) - float(ring[i][0])
            dz = float(ring[i + 1][1]) - float(ring[i][1])
            length = math.hypot(dx, dz)
            if length > best_len:
                best_len = length
                best_ang = math.degrees(math.atan2(dz, dx))
        angles.append(best_ang % 180.0)
    if not angles:
        return {
            "bearing_deg": 0.0,
            "street_bearing_deg": 0.0,
            "road_width_m": 12.0,
            "sidewalk_width_m": 3.5,
            "curb_height_m": 0.15,
        }
    # Circular mean of undirected angles
    rad = [math.radians(a * 2) for a in angles]
    mean = 0.5 * math.degrees(math.atan2(sum(math.sin(r) for r in rad), sum(math.cos(r) for r in rad)))
    bearing = mean % 180.0
    # Estimate curb-to-curb from opposing facade gaps along perpendicular
    xs = [b.footprint_local_m[0][0] for b in buildings if b.footprint_local_m]
    if len(xs) >= 4:
        xs_sorted = sorted(xs)
        mid = len(xs_sorted) // 2
        gap = abs(xs_sorted[mid] - xs_sorted[mid - 1])
        road_width = float(np.clip(gap * 0.55, 8.0, 22.0))
    else:
        road_width = 12.0
    sidewalk = float(np.clip((max(xs) - min(xs) - road_width) * 0.15 if xs else 3.5, 2.5, 5.5)) if xs else 3.5
    return {
        "bearing_deg": round(bearing, 2),
        "street_bearing_deg": round(bearing, 2),
        "road_width_m": round(road_width, 2),
        "sidewalk_width_m": round(sidewalk, 2),
        "curb_height_m": 0.15,
    }


def _collect_infra(
    lon: float,
    lat: float,
    scene: dict[str, Any] | None,
    *,
    depth: np.ndarray | None = None,
    bounds: dict[str, float] | None = None,
) -> list[BlockInfra]:
    scene = scene or {}
    out: list[BlockInfra] = []
    mapping = (
        ("subway", "subway"),
        ("critical", "substation"),
        ("dep_gi", "bioswale"),
        ("reports_311", "report_311"),
        ("floodnet", "floodnet"),
    )
    for key, kind in mapping:
        for i, f in enumerate((scene.get(key) or {}).get("features") or []):
            props = f.get("properties") or {}
            coords = (f.get("geometry") or {}).get("coordinates") or [None, None]
            if coords[0] is None:
                continue
            clon, clat = float(coords[0]), float(coords[1])
            if haversine_m(lon, lat, clon, clat) > BLOCK_RADIUS_M:
                continue
            dx, dz = lonlat_to_local_m(clon, clat, origin_lon=lon, origin_lat=lat)
            hmax = float(props.get("hmax_m") or 0.0)
            sampled = _point_in_depth_grid(clon, clat, depth, bounds)
            if sampled > 0:
                hmax = sampled
            asset_kind = kind
            name = str(props.get("name") or props.get("id") or kind)
            if kind == "substation":
                low = name.lower()
                if "hospital" in low or "medical" in low:
                    asset_kind = "hospital"
            out.append(
                BlockInfra(
                    kind=asset_kind,
                    id=str(props.get("id") or f"{kind}-{i}"),
                    name=name,
                    lon=clon,
                    lat=clat,
                    dx=round(dx, 2),
                    dz=round(dz, 2),
                    hmax_m=round(hmax, 3),
                    compromised=bool(props.get("compromised") or hmax >= 0.5),
                )
            )
    return out


def _synthetic_nearby_infra(
    lon: float,
    lat: float,
    *,
    neighborhood: str,
    depth: np.ndarray | None = None,
    bounds: dict[str, float] | None = None,
) -> list[BlockInfra]:
    """Deterministic nearby subway / FloodNet / bioswale anchors when scene has none."""
    seed = abs(hash((round(lon, 4), round(lat, 4), neighborhood))) % (2**32)
    rng = np.random.default_rng(seed)
    specs = (
        ("subway", "MTA Stairwell", 28.0, 12.0),
        ("floodnet", "FloodNet Sensor", -18.0, 22.0),
        ("bioswale", "DEP Bioswale", 35.0, -16.0),
    )
    out: list[BlockInfra] = []
    for i, (kind, name, base_dx, base_dz) in enumerate(specs):
        dx = float(base_dx + rng.uniform(-4, 4))
        dz = float(base_dz + rng.uniform(-4, 4))
        clon, clat = local_m_to_lonlat(dx, dz, origin_lon=lon, origin_lat=lat)
        hmax = _point_in_depth_grid(clon, clat, depth, bounds)
        out.append(
            BlockInfra(
                kind=kind,
                id=f"synth-{kind}-{i}",
                name=f"{name} @ {neighborhood}",
                lon=round(clon, 6),
                lat=round(clat, 6),
                dx=round(dx, 2),
                dz=round(dz, 2),
                hmax_m=round(float(hmax), 3),
                compromised=bool(hmax >= 0.5),
            )
        )
    return out


def build_block_scene(
    lon: float,
    lat: float,
    *,
    root: Path | None = None,
    scene: dict[str, Any] | None = None,
    radius_m: float = BLOCK_RADIUS_M,
    use_cache: bool = True,
    allow_socrata: bool = True,
    allow_synthetic: bool = True,
    neighborhood: str | None = None,
    depth: np.ndarray | None = None,
    depth_bounds: dict[str, float] | None = None,
    hour_scales: Sequence[float] | None = None,
) -> dict[str, Any]:
    """Build a Street View block scene around ``(lon, lat)``.

    Offline-resilient: local datasets → cached Socrata → synthetic fabric.
    """
    t0 = time.perf_counter()
    root = Path(root or REPO_ROOT)
    lon, lat = float(lon), float(lat)

    if use_cache:
        cached = load_cached_block(lon, lat, radius_m)
        # a cached block that contains location-seeded synthetic buildings is not reusable when synthetic is off
        if cached is not None and not allow_synthetic and (
            "synthetic" in str(cached.get("source") or "") or str(cached.get("source") or "").endswith("+fill")
            or any(str(b.get("bin") or "").startswith("SYN") for b in cached.get("buildings") or [])
        ):
            cached = None
        if cached is not None:
            cached["build_ms"] = round((time.perf_counter() - t0) * 1000, 3)
            return cached

    scene = scene or {}
    neighborhood = neighborhood or (scene.get("neighborhood") if scene else None) or _guess_neighborhood(lon, lat)
    scales = list(hour_scales or (scene.get("playback") or {}).get("hour_scales") or [1.0] * 25)
    bounds = depth_bounds or (scene.get("playback") or {}).get("bounds") or (scene.get("flood_overlay") or {}).get("bounds")

    # Depth grid from scene overlay if not provided
    if depth is None:
        depth = _try_load_depth(root)

    raw_feats: list[dict[str, Any]] = []
    source_bits: list[str] = []
    osm_pack = _fetch_overpass_site(lon, lat, radius_m)
    if osm_pack.get("buildings"):
        raw_feats.extend(list(osm_pack["buildings"]))
        source_bits.append("osm-overpass")

    # Local footprints / assets near click
    for feat in _load_local_building_features(root):
        geom = feat.get("geometry") or {}
        if geom.get("type") == "Polygon":
            c = ring_centroid(geom["coordinates"][0])
        elif geom.get("type") == "Point":
            c = (float(geom["coordinates"][0]), float(geom["coordinates"][1]))
        else:
            continue
        if haversine_m(lon, lat, c[0], c[1]) <= radius_m:
            raw_feats.append(feat)
            if "local" not in source_bits:
                source_bits.append("local")
    for feat in (scene.get("buildings") or {}).get("features") or []:
        geom = feat.get("geometry") or {}
        if geom.get("type") != "Polygon":
            continue
        c = ring_centroid(geom["coordinates"][0])
        if haversine_m(lon, lat, c[0], c[1]) <= radius_m:
            raw_feats.append(feat)

    # NYC Open Data Building Footprints when still sparse
    if allow_socrata and len(raw_feats) < 8:
        remote = _fetch_socrata_buildings(lon, lat, radius_m)
        if remote:
            raw_feats.extend(remote)
            source_bits.append("nyc-opendata")

    # Synthetic fabric only as last resort — never preferred over OSM/Open Data
    used_synthetic = False
    if allow_synthetic and len(raw_feats) < 4:
        raw_feats.extend(_synthetic_block_buildings(lon, lat, neighborhood=neighborhood))
        used_synthetic = True
        source_bits.append("synthetic")

    source = "+".join(source_bits) if source_bits else ("synthetic" if used_synthetic else "empty")
    # Never advertise a dark "local-synthetic" canyon when OSM/Open Data polygons exist
    if ("osm-overpass" in source_bits or "nyc-opendata" in source_bits) and "synthetic" in source_bits:
        source = "+".join(b for b in source_bits if b != "synthetic") + "+fill"

    buildings: list[BlockBuilding] = []
    seen: set[str] = set()
    for feat in raw_feats:
        b = _feature_to_building(
            feat,
            origin_lon=lon,
            origin_lat=lat,
            depth=depth,
            bounds=bounds,
            hour_scales=scales,
            neighborhood=neighborhood,
        )
        if b is None or b.bin in seen:
            continue
        seen.add(b.bin)
        buildings.append(b)

    street = infer_street_axis(buildings)
    # Prefer OSM road geometry for bearing / width when available
    osm_roads = list(osm_pack.get("roads") or [])
    if osm_roads:
        longest = max(osm_roads, key=lambda r: len(r.get("coordinates") or []))
        coords = longest.get("coordinates") or []
        if len(coords) >= 2:
            a, bpt = coords[0], coords[-1]
            dx = (float(bpt[0]) - float(a[0])) * meters_per_deg_lon(lat)
            dz = -(float(bpt[1]) - float(a[1])) * METERS_PER_DEG_LAT
            bearing = (math.degrees(math.atan2(dx, -dz)) + 360.0) % 180.0
            lanes = longest.get("lanes")
            try:
                road_w = max(8.0, min(24.0, float(lanes) * 3.2)) if lanes else 12.0
            except (TypeError, ValueError):
                road_w = 12.0
            street = {
                **street,
                "bearing_deg": round(bearing, 1),
                "street_bearing_deg": round(bearing, 1),
                "road_width_m": road_w,
                "name": longest.get("name"),
                "source": "osm_overpass",
            }
    infra = _collect_infra(lon, lat, scene, depth=depth, bounds=bounds)
    for ent in osm_pack.get("subway_entrances") or []:
        dx, dz = lonlat_to_local_m(ent["lon"], ent["lat"], origin_lon=lon, origin_lat=lat)
        infra.append(
            BlockInfra(
                kind="subway",
                id=str(ent["id"]),
                name=str(ent.get("name") or "Subway Entrance"),
                lon=float(ent["lon"]),
                lat=float(ent["lat"]),
                dx=round(dx, 2),
                dz=round(dz, 2),
                hmax_m=round(float(_point_in_depth_grid(ent["lon"], ent["lat"], depth, bounds)), 3),
                compromised=False,
            )
        )
    if len(infra) < 2 and used_synthetic:
        infra.extend(_synthetic_nearby_infra(lon, lat, neighborhood=neighborhood, depth=depth, bounds=bounds))
    center_elev = _sample_dem_elevation(lon, lat, root)
    center_depth = _point_in_depth_grid(lon, lat, depth, bounds)
    # Location-seeded fallback depth so offline clicks still show progressive flooding
    if center_depth <= 0.0:
        seed = abs(hash((round(lon, 4), round(lat, 4)))) % 1000
        center_depth = 0.12 + (seed % 80) / 100.0  # 0.12–0.91 m peak
    peak = max(scales) if scales else 1.0
    if peak <= 0:
        # Classic Ida-like hydrograph shape when scales missing
        scales = [max(0.05, math.exp(-((h - 14.0) ** 2) / (2 * 4.5**2))) for h in range(25)]
        peak = max(scales)
    depth_hourly = [float(center_depth) * (float(s) / peak if peak else 1.0) for s in scales[:25]]
    while len(depth_hourly) < 25:
        depth_hourly.append(depth_hourly[-1] if depth_hourly else 0.0)
    depth_hourly = [round(v, 3) for v in depth_hourly]

    street_names = list(osm_pack.get("street_names") or [])
    if street.get("name") and street["name"] not in street_names:
        street_names.insert(0, str(street["name"]))
    # Harvest street names from building address tags / Socrata fields
    for feat in raw_feats:
        props = feat.get("properties") or {}
        for key in ("addr:street", "street", "st_name", "street_name"):
            val = props.get(key)
            if val and str(val) not in street_names:
                street_names.append(str(val))
        addr = props.get("address") or props.get("address_1")
        if isinstance(addr, str) and addr.strip():
            piece = addr.split(",")[0].strip()
            toks = piece.split()
            if len(toks) >= 2 and toks[0][:1].isdigit():
                street_guess = " ".join(toks[1:])
                if street_guess and street_guess not in street_names:
                    street_names.append(street_guess)
    address = next(
        (p["address"] for p in BLOCK_PRESETS.values() if abs(p["lon"] - lon) < 1e-3 and abs(p["lat"] - lat) < 1e-3),
        None,
    )
    if not address and len(street_names) >= 2:
        address = f"{street_names[0]} & {street_names[1]}"
        if neighborhood:
            address = f"{address}, {neighborhood.replace('_', ' ').title()}"
    elif not address and street_names:
        address = street_names[0]
        if neighborhood:
            address = f"{address}, {neighborhood.replace('_', ' ').title()}"
    elif not address:
        address = f"{lat:.5f}°N, {abs(lon):.5f}°W"
    typology_label = NEIGHBORHOOD_TYPOLOGY_LABEL.get(
        neighborhood, NEIGHBORHOOD_TYPOLOGY_LABEL.get("gowanus", "NYC Urban Block")
    )
    hour_now = 14
    try:
        hour_now = int((scene.get("config") or {}).get("hour") or 14)
    except Exception:
        hour_now = 14
    water_now = depth_hourly[min(max(hour_now, 0), 24)]

    trees_local = []
    for t in osm_pack.get("trees") or []:
        dx, dz = lonlat_to_local_m(t["lon"], t["lat"], origin_lon=lon, origin_lat=lat)
        trees_local.append({"id": t["id"], "dx": round(dx, 2), "dz": round(dz, 2), "lon": t["lon"], "lat": t["lat"]})

    result: dict[str, Any] = {
        "origin": {"lon": lon, "lat": lat},
        "lon": lon,
        "lat": lat,
        "address": address,
        "location_name": address,
        "neighborhood": neighborhood,
        "neighborhood_typology": typology_label,
        "radius_m": radius_m,
        "source": source,
        "schema_version": BLOCK_SCHEMA_VERSION,
        "cache_hit": False,
        "street": street,
        "street_names": street_names,
        "street_bearing_deg": street.get("street_bearing_deg", street.get("bearing_deg", 0.0)),
        "road_width_m": street.get("road_width_m", 12.0),
        "roads": osm_roads[:40],
        "trees": trees_local[:80],
        "ground_elevation_m": round(center_elev, 2),
        "curb_height_m": 0.15,
        "center_hmax_m": round(float(center_depth), 3),
        "depth_hourly_m": depth_hourly,
        "h_hourly": depth_hourly,
        "water_level_m": water_now,
        "buildings": [b.to_dict() for b in buildings],
        "infrastructure": [n.to_dict() for n in infra],
        "n_buildings": len(buildings),
        "typology_counts": _count_typologies(buildings),
        "interventions_available": [
            "Deploy_1_5m_Floodwall",
            "Raise_Subway_Coaming",
            "Add_Curb_Bioswales",
            "Reset_Street",
        ],
        "interventions": [],
        "telemetry": {
            "curb_height_m": 0.15,
            "water_depth_m": water_now,
            "status": _water_status(float(water_now)),
        },
        "build_ms": 0.0,
    }
    result["build_ms"] = round((time.perf_counter() - t0) * 1000, 3)
    try:
        save_block_cache(result)
    except Exception:
        pass
    return result


def build_block_scene_from_preset(preset_id: str, **kwargs: Any) -> dict[str, Any]:
    preset = BLOCK_PRESETS[preset_id]
    return build_block_scene(
        float(preset["lon"]),
        float(preset["lat"]),
        neighborhood=str(preset["neighborhood"]),
        **kwargs,
    )


def list_block_presets() -> list[dict[str, Any]]:
    return [{"id": k, **v} for k, v in BLOCK_PRESETS.items()]


def _guess_neighborhood(lon: float, lat: float) -> str:
    if lon > -73.90:
        return "queens"
    # SoHo / Tribeca cast-iron corridor
    if -74.02 <= lon <= -73.99 and 40.715 <= lat <= 40.728:
        return "soho"
    if lon < -74.00 and lat > 40.70:
        return "manhattan"
    if lon < -74.005 and lat < 40.68:
        return "red_hook"
    return "gowanus"


def _count_typologies(buildings: Iterable[BlockBuilding]) -> dict[str, int]:
    counts = {t: 0 for t in TYPOLOGIES}
    for b in buildings:
        counts[b.typology] = counts.get(b.typology, 0) + 1
    return counts


def _water_status(h: float) -> str:
    if h < 0.05:
        return "Dry curb"
    if h < 0.15:
        return "Gutter ponding"
    if h < 0.50:
        return "Sidewalk & Subway Ingress"
    return "Severe street inundation"


def _try_load_depth(root: Path) -> np.ndarray | None:
    candidates = [
        root / "outputs" / "alienware_gpu" / "hmax_cog.tif",
        root / "outputs" / "sfincs_gpu_ensemble" / "hmax_p50_cog.tif",
        root / "outputs" / "cpu_baseline" / "hmax_cog.tif",
    ]
    for path in candidates:
        if not path.exists():
            continue
        try:
            import rasterio
            from rasterio.warp import transform_bounds

            with rasterio.open(path) as ds:
                # Downsample for speed
                data = ds.read(
                    1,
                    out_shape=(min(ds.height, 256), min(ds.width, 256)),
                    resampling=1,  # bilinear
                )
                return np.asarray(data, dtype=np.float32)
        except Exception:
            continue
    return None


def progressive_asset_compromise(
    assets: Sequence[dict[str, Any]],
    *,
    hour: int,
    hour_scales: Sequence[float] | None = None,
) -> dict[str, Any]:
    """Evaluate Operational → Warning → Compromised for HUD counters."""
    scales = list(hour_scales or [1.0] * 25)
    peak = max(scales) if scales else 1.0
    ratio = float(scales[min(max(int(hour), 0), len(scales) - 1)]) / peak if peak else 1.0
    counts = {"buildings": 0, "subways": 0, "substations": 0, "hospitals": 0, "warning": 0, "operational": 0}
    states: list[dict[str, Any]] = []
    for a in assets:
        peak_h = float(a.get("peak_hmax_m") or a.get("hmax_m") or 0.0)
        h = peak_h * ratio
        if h >= 0.50:
            state = "compromised"
        elif h >= 0.15:
            state = "warning"
        else:
            state = "operational"
        kind = str(a.get("kind") or a.get("asset_type") or "building")
        if state == "compromised":
            if "subway" in kind:
                counts["subways"] += 1
            elif "substation" in kind or "power" in kind:
                counts["substations"] += 1
            elif "hospital" in kind:
                counts["hospitals"] += 1
            else:
                counts["buildings"] += 1
        elif state == "warning":
            counts["warning"] += 1
        else:
            counts["operational"] += 1
        states.append({"id": a.get("id"), "kind": kind, "hmax_m": round(h, 3), "state": state})
    return {"hour": int(hour), "counts": counts, "assets": states}
