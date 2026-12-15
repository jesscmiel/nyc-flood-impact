"""NYC Open Data 311 flood / catch-basin reports (last 24h) with local cache fallback."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
CACHE_DIR = REPO_ROOT / "outputs" / "cache" / "nyc_311"
CACHE_PATH = CACHE_DIR / "flood_reports_24h.json"
IDA_CACHE_PATH = REPO_ROOT / "outputs" / "cache" / "ida_2021_311.geojson"
IDA_ARCHIVE_GEOJSON = (
    REPO_ROOT / "product_v3" / "demo" / "observations" / "nyc311" / "nyc311_ida_flood_related.geojson"
)
# Tracked NYC Open Data Ida extract (observed 311 rows). Used when the optional
# product_v3 GeoJSON archive is absent from a clean clone.
IDA_ARCHIVE_JSON = REPO_ROOT / "data" / "raw" / "impacts" / "nyc_311_ida.json"
CACHE_TTL_S = 300.0
IDA_WINDOW_START = "2021-09-01T18:00:00"
IDA_WINDOW_END = "2021-09-02T12:00:00"
_IDA_NEEDLES = (
    "street flooding",
    "catch basin",
    "sewer backup",
    "highway flooding",
)
_BOROUGHS = ("MANHATTAN", "BROOKLYN", "QUEENS", "BRONX", "STATEN ISLAND")

SODA_URL = "https://data.cityofnewyork.us/resource/erm2-nwe9.json"
FLOOD_DESCRIPTORS = (
    "Street Flooding (SJ)",
    "Street Flooding",
    "Catch Basin Clogged/Flooding (SC)",
    "Catch Basin Clogged/Flooding",
    "Highway Flooding (SH)",
    "Highway Flooding",
    "Manhole Overflow (Sewer) (SA)",
    "Manhole Overflow (Sewer)",
)

_UA = "(nyc-flood-impact, ops@nycflood.local)"


def _parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def fetch_flood_311_reports(
    *,
    allow_network: bool = True,
    hours: int = 24,
    limit: int = 500,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Poll SODA 311 for flood/drainage complaints; graceful cache fallback."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    if not force_refresh and CACHE_PATH.exists():
        try:
            cached = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            if now - float(cached.get("fetched_at") or 0) < CACHE_TTL_S:
                return cached
        except Exception:
            pass

    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    since_s = since.strftime("%Y-%m-%dT%H:%M:%S")
    # SODA $where with OR descriptors
    desc_clause = " OR ".join(f"descriptor='{d}'" for d in FLOOD_DESCRIPTORS)
    where = f"({desc_clause}) AND created_date >= '{since_s}'"
    params = {
        "$where": where,
        "$limit": str(limit),
        "$order": "created_date DESC",
        "$select": "unique_key,created_date,closed_date,agency,complaint_type,descriptor,"
        "incident_address,street_name,borough,latitude,longitude,status,city",
    }
    url = f"{SODA_URL}?{urllib.parse.urlencode(params)}"
    rows: list[dict[str, Any]] = []
    source = "cache_fallback"
    error: str | None = None

    if allow_network:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if isinstance(payload, list):
                rows = [r for r in payload if isinstance(r, dict)]
                source = "nyc_open_data_soda"
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as exc:
            error = str(exc)[:240]

    if not rows and CACHE_PATH.exists():
        try:
            cached = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            cached["stale"] = True
            cached["error"] = error
            return cached
        except Exception:
            pass

    features: list[dict[str, Any]] = []
    catch_basin_clusters: dict[str, int] = {}
    for r in rows:
        try:
            lon = float(r.get("longitude"))
            lat = float(r.get("latitude"))
        except (TypeError, ValueError):
            continue
        if not (-74.3 < lon < -73.6 and 40.4 < lat < 41.0):
            continue
        descriptor = str(r.get("descriptor") or r.get("complaint_type") or "")
        created = str(r.get("created_date") or "")
        borough = str(r.get("borough") or "UNKNOWN")
        is_catch = "catch basin" in descriptor.lower()
        if is_catch:
            # ~0.01° neighborhood bucket (~1 km)
            key = f"{borough}:{round(lat, 2)}:{round(lon, 2)}"
            catch_basin_clusters[key] = catch_basin_clusters.get(key, 0) + 1
        features.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]},
                "properties": {
                    "id": str(r.get("unique_key") or f"311-{len(features)}"),
                    "created_date": created,
                    "address": str(r.get("incident_address") or r.get("street_name") or ""),
                    "descriptor": descriptor,
                    "status": str(r.get("status") or ""),
                    "borough": borough,
                    "agency": str(r.get("agency") or ""),
                    "is_catch_basin": is_catch,
                    "complaint_type": str(r.get("complaint_type") or ""),
                },
            }
        )

    out = {
        "ok": True,
        "source": source,
        "fetched_at": now,
        "hours": hours,
        "n_reports": len(features),
        "n_catch_basin": sum(1 for f in features if f["properties"].get("is_catch_basin")),
        "catch_basin_clusters": catch_basin_clusters,
        "error": error,
        "type": "FeatureCollection",
        "features": features,
    }
    try:
        CACHE_PATH.write_text(json.dumps(out), encoding="utf-8")
    except OSError:
        pass
    return out


def is_ida_flood_complaint(complaint_type: str | None, descriptor: str | None = None) -> bool:
    blob = f"{complaint_type or ''} {descriptor or ''}".lower()
    return any(needle in blob for needle in _IDA_NEEDLES)


def _as_et(ts: str | None) -> datetime | None:
    parsed = _parse_ts(ts)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        # NYC 311 created_date is local wall time; Ida fell in EDT.
        parsed = parsed.replace(tzinfo=timezone(timedelta(hours=-4)))
    return parsed.astimezone(timezone(timedelta(hours=-4)))


def _feature_from_row(row: dict[str, Any], *, source: str) -> dict[str, Any] | None:
    props_in = row.get("properties") if isinstance(row.get("properties"), dict) else row
    geom = row.get("geometry") if isinstance(row.get("geometry"), dict) else None
    try:
        if geom and geom.get("type") == "Point":
            lon = float(geom["coordinates"][0])
            lat = float(geom["coordinates"][1])
        else:
            lon = float(props_in.get("longitude"))
            lat = float(props_in.get("latitude"))
    except (TypeError, ValueError, KeyError, IndexError):
        return None
    if not (-74.3 < lon < -73.6 and 40.4 < lat < 41.0):
        return None
    complaint = str(props_in.get("complaint_type") or "")
    descriptor = str(props_in.get("descriptor") or "")
    if not is_ida_flood_complaint(complaint, descriptor):
        return None
    created = _as_et(str(props_in.get("created_date") or ""))
    if created is None:
        return None
    start = _as_et(IDA_WINDOW_START)
    end = _as_et(IDA_WINDOW_END)
    if start and created < start:
        return None
    if end and created > end:
        return None
    borough = str(props_in.get("borough") or "UNKNOWN").upper()
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]},
        "properties": {
            "id": str(props_in.get("unique_key") or props_in.get("id") or ""),
            "created_date": created.isoformat(),
            "descriptor": descriptor,
            "complaint_type": complaint,
            "borough": borough,
            "address": str(props_in.get("incident_address") or props_in.get("location_generalized") or ""),
            "status": str(props_in.get("status") or ""),
            "source": source,
        },
    }


def _rows_from_soda(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    return []


def _fetch_ida_soda() -> list[dict[str, Any]]:
    """NYC Open Data 311 archive (erm2-nwe9) for the Ida cloudburst window."""
    desc_clause = " OR ".join(
        f"upper(descriptor) like '%{needle.upper()}%'" for needle in (
            "STREET FLOODING",
            "CATCH BASIN",
            "SEWER BACKUP",
            "HIGHWAY FLOODING",
        )
    )
    type_clause = " OR ".join(
        f"upper(complaint_type) like '%{needle.upper()}%'" for needle in (
            "STREET FLOODING",
            "CATCH BASIN",
            "SEWER BACKUP",
            "HIGHWAY FLOODING",
        )
    )
    where = (
        f"created_date between '{IDA_WINDOW_START}' and '{IDA_WINDOW_END}' "
        f"AND ({desc_clause} OR {type_clause})"
    )
    features: list[dict[str, Any]] = []
    offset = 0
    page = 5000
    while offset < 20000:
        params = {
            "$where": where,
            "$limit": str(page),
            "$offset": str(offset),
            "$order": "created_date ASC",
            "$select": "unique_key,created_date,complaint_type,descriptor,borough,latitude,longitude,incident_address,status",
        }
        url = f"{SODA_URL}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            rows = _rows_from_soda(json.loads(resp.read().decode("utf-8")))
        if not rows:
            break
        for row in rows:
            feat = _feature_from_row(row, source="nyc_open_data_erm2-nwe9")
            if feat:
                features.append(feat)
        if len(rows) < page:
            break
        offset += page
    return features


def _features_from_payload(payload: Any, *, source: str) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        rows = payload.get("features") or payload.get("rows") or []
    elif isinstance(payload, list):
        rows = payload
    else:
        rows = []
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        feat = _feature_from_row(row, source=source)
        if feat:
            out.append(feat)
    return out


def _features_from_archive() -> list[dict[str, Any]]:
    """Observed Ida 311 flood complaints from a local archive. Never synthesizes rows."""
    candidates = (
        (IDA_ARCHIVE_GEOJSON, "nyc_open_data_erm2-nwe9_archive"),
        (IDA_ARCHIVE_JSON, "nyc_open_data_erm2-nwe9_nyc_311_ida_json"),
    )
    for path, source in candidates:
        if not path.exists():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        features = _features_from_payload(payload, source=source)
        if features:
            return features
    return []


def _collection(features: list[dict[str, Any]], *, source: str) -> dict[str, Any]:
    dedup: dict[str, dict[str, Any]] = {}
    for feat in features:
        key = str((feat.get("properties") or {}).get("id") or "") or json.dumps(feat["geometry"])
        dedup[key] = feat
    items = sorted(dedup.values(), key=lambda f: str((f.get("properties") or {}).get("created_date") or ""))
    boroughs = sorted({str((f.get("properties") or {}).get("borough") or "") for f in items})
    return {
        "ok": True,
        "type": "FeatureCollection",
        "event_id": "ida_2021",
        "source": source,
        "window_start": _as_et(IDA_WINDOW_START).isoformat() if _as_et(IDA_WINDOW_START) else IDA_WINDOW_START,
        "window_end": _as_et(IDA_WINDOW_END).isoformat() if _as_et(IDA_WINDOW_END) else IDA_WINDOW_END,
        "n_reports": len(items),
        "boroughs": boroughs,
        "features": items,
    }


def filter_311_as_of(collection: dict[str, Any], as_of: str | datetime) -> dict[str, Any]:
    """Keep reports with created_date <= the active storm clock (Ida replay)."""
    cutoff = as_of if isinstance(as_of, datetime) else _as_et(str(as_of))
    if cutoff is None:
        return collection
    kept = []
    for feat in collection.get("features") or []:
        created = _as_et(str((feat.get("properties") or {}).get("created_date") or ""))
        if created is not None and created <= cutoff:
            kept.append(feat)
    out = dict(collection)
    out["features"] = kept
    out["n_reports"] = len(kept)
    out["as_of"] = cutoff.isoformat()
    return out


def load_ida_2021_311(*, allow_network: bool = True, force_refresh: bool = False) -> dict[str, Any]:
    """Ida (1–2 Sep 2021) flood/sewer 311 points across all five boroughs."""
    IDA_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not force_refresh and IDA_CACHE_PATH.exists():
        try:
            cached = json.loads(IDA_CACHE_PATH.read_text(encoding="utf-8"))
            boroughs = {str(b).upper() for b in (cached.get("boroughs") or [])}
            if cached.get("features") and _BOROUGHS_SET().issubset(boroughs):
                return cached
        except (OSError, json.JSONDecodeError):
            pass

    features: list[dict[str, Any]] = []
    source = "nyc_open_data_erm2-nwe9_archive"
    if allow_network:
        try:
            features = _fetch_ida_soda()
            if features:
                source = "nyc_open_data_erm2-nwe9"
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError):
            features = []
    if len({str((f.get("properties") or {}).get("borough") or "").upper() for f in features}) < 5:
        archived = _features_from_archive()
        if len(archived) > len(features):
            features = archived
            source = "nyc_open_data_erm2-nwe9_archive"
    out = _collection(features, source=source)
    try:
        IDA_CACHE_PATH.write_text(json.dumps(out), encoding="utf-8")
    except OSError:
        pass
    return out


def _BOROUGHS_SET() -> set[str]:
    return set(_BOROUGHS)


def sewer_blockage_boost_from_311(
    reports: dict[str, Any],
    *,
    rain_in_hr: float,
) -> float:
    """Extra sewer clogging sensitivity from clustered catch-basin complaints.

    Only applies when rainfall > 0.10 in/hr — never invents flood during dry weather.
    Returns additive blockage percentage points (0–30).
    """
    if float(rain_in_hr) <= 0.10:
        return 0.0
    clusters = reports.get("catch_basin_clusters") or {}
    if not clusters:
        return 0.0
    top = max(int(v) for v in clusters.values())
    if top < 2:
        return 0.0
    return float(min(30.0, 5.0 * (top - 1)))
