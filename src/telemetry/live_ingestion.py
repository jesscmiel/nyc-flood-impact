"""Live FloodNet NYC + NOAA CO-OPS tide ingestion and SFINCS data assimilation.

Fetches Battery / Kings Point water levels and FloodNet ultrasonic street depths,
then fuses them (plus optional Cosmos camera detections) into the active SFINCS
``h(t)`` grid via Cressman / Ensemble Kalman nudging.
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
from typing import Any, Sequence

from functools import lru_cache

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
CACHE_DIR = REPO_ROOT / "outputs" / "cache" / "telemetry"

NOAA_COOPS_URL = "https://api.tidesandcurrents.noaa.gov/api/prod/datagetter"
FLOODNET_SOCRATA = "https://data.cityofnewyork.us/resource/5zhs-2jue.json"  # fallback catalog
# FloodNet deployments often appear under multiple Socrata tables; we try known endpoints.
FLOODNET_ENDPOINTS = (
    "https://data.cityofnewyork.us/resource/5zhs-2jue.json",
    "https://floodnet-nyc.herokuapp.com/api/v1/sensors",  # legacy public probe
)

NOAA_STATIONS = {
    "battery": {"id": "8518750", "name": "The Battery, NY", "lon": -74.0142, "lat": 40.7006},
    "kings_point": {"id": "8516945", "name": "Kings Point, NY", "lon": -73.7649, "lat": 40.8103},
}

NOISE_FLOOR_M = 0.025
GROSS_RANGE_M = (0.0, 3.5)


@dataclass
class TideObservation:
    station_id: str
    name: str
    lon: float
    lat: float
    observed_m_navd88: float
    predicted_m_navd88: float
    residual_m: float
    datum: str = "NAVD88"
    source: str = "noaa_coops"
    timestamp: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FloodNetReading:
    sensor_id: str
    neighborhood: str
    lon: float
    lat: float
    observed_depth_m: float
    rate_of_rise_cm_hr: float
    status: str  # dry | ponding | rising | critical | offline
    filtered: bool = True
    source: str = "floodnet"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AssimilationResult:
    h_prior: np.ndarray
    h_assimilated: np.ndarray
    rmse_prior: float
    rmse_assimilated: float
    n_obs: int
    gain_mean: float
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rmse_prior": self.rmse_prior,
            "rmse_assimilated": self.rmse_assimilated,
            "n_obs": self.n_obs,
            "gain_mean": self.gain_mean,
            "diagnostics": self.diagnostics,
            "shape": list(self.h_assimilated.shape),
            "improved": self.rmse_assimilated < self.rmse_prior,
        }


def _cache_path(key: str) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    return CACHE_DIR / f"{digest}.json"


def _read_cache(key: str, max_age_s: float = 300.0) -> dict[str, Any] | None:
    path = _cache_path(key)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - float(payload.get("cached_at") or 0) > max_age_s:
            return None
        return payload.get("data")
    except Exception:
        return None


def _write_cache(key: str, data: Any) -> None:
    path = _cache_path(key)
    path.write_text(
        json.dumps({"cached_at": time.time(), "data": data}, allow_nan=False),
        encoding="utf-8",
    )


def _http_json(url: str, timeout: float = 4.0) -> Any | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "nyc-flood-impact/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError):
        return None


def _synthetic_tide(station_key: str, hour: int = 14) -> TideObservation:
    meta = NOAA_STATIONS[station_key]
    # Deterministic Ida-like surge hydrograph peaking ~T+14h
    t = float(hour)
    predicted = 0.35 + 0.15 * math.sin(t / 12.0 * math.pi)
    surge = 0.05 + 1.55 * math.exp(-((t - 14.0) ** 2) / (2 * 4.5**2))
    if station_key == "kings_point":
        surge *= 0.82
    observed = predicted + surge
    return TideObservation(
        station_id=meta["id"],
        name=meta["name"],
        lon=meta["lon"],
        lat=meta["lat"],
        observed_m_navd88=round(observed, 3),
        predicted_m_navd88=round(predicted, 3),
        residual_m=round(observed - predicted, 3),
        source="synthetic_storm_surge",
        timestamp=time.time(),
    )


def fetch_noaa_tide(
    station_key: str = "battery",
    *,
    hour: int = 14,
    allow_network: bool = True,
    use_cache: bool = True,
    allow_synthetic: bool = True,
) -> TideObservation:
    """Fetch NOAA CO-OPS observed + predicted water level (m NAVD88).

    ``allow_synthetic=False`` raises ``LookupError`` instead of inventing a surge curve.
    """
    if station_key not in NOAA_STATIONS:
        raise KeyError(station_key)
    meta = NOAA_STATIONS[station_key]
    cache_key = f"noaa:{meta['id']}:{hour}"
    if use_cache:
        cached = _read_cache(cache_key)
        if cached:
            return TideObservation(**cached)

    if allow_network:
        params = urllib.parse.urlencode(
            {
                "station": meta["id"],
                "product": "water_level",
                "datum": "NAVD",
                "units": "metric",
                "time_zone": "gmt",
                "format": "json",
                "date": "latest",
            }
        )
        data = _http_json(f"{NOAA_COOPS_URL}?{params}")
        pred_params = urllib.parse.urlencode(
            {
                "station": meta["id"],
                "product": "predictions",
                "datum": "NAVD",
                "units": "metric",
                "time_zone": "gmt",
                "format": "json",
                "date": "latest",
            }
        )
        pred = _http_json(f"{NOAA_COOPS_URL}?{pred_params}")
        try:
            obs_v = float((((data or {}).get("data") or [{}])[0]).get("v") or "nan")
            pred_v = float((((pred or {}).get("predictions") or [{}])[0]).get("v") or "nan")
            if math.isfinite(obs_v):
                if not math.isfinite(pred_v):
                    pred_v = obs_v - 0.4
                tide = TideObservation(
                    station_id=meta["id"],
                    name=meta["name"],
                    lon=meta["lon"],
                    lat=meta["lat"],
                    observed_m_navd88=round(obs_v, 3),
                    predicted_m_navd88=round(pred_v, 3),
                    residual_m=round(obs_v - pred_v, 3),
                    source="noaa_coops",
                    timestamp=time.time(),
                )
                _write_cache(cache_key, tide.to_dict())
                return tide
        except (TypeError, ValueError, IndexError, KeyError):
            pass

    if not allow_synthetic:
        raise LookupError(f"NOAA CO-OPS water level unavailable for {meta['id']} (synthetic fallback disabled)")
    tide = _synthetic_tide(station_key, hour=hour)
    _write_cache(cache_key, tide.to_dict())
    return tide


def fetch_noaa_pair(
    *, hour: int = 14, allow_network: bool = True, allow_synthetic: bool = True
) -> dict[str, TideObservation]:
    return {
        "battery": fetch_noaa_tide("battery", hour=hour, allow_network=allow_network, allow_synthetic=allow_synthetic),
        "kings_point": fetch_noaa_tide("kings_point", hour=hour, allow_network=allow_network, allow_synthetic=allow_synthetic),
    }


@lru_cache(maxsize=64)
def _coops(station: str, product: str, begin: str, end: str) -> tuple[dict[str, Any], ...]:
    params = urllib.parse.urlencode(
        {"station": station, "product": product, "datum": "NAVD", "units": "metric", "time_zone": "gmt",
         "format": "json", "begin_date": begin, "end_date": end}
    )
    data = _http_json(f"{NOAA_COOPS_URL}?{params}", timeout=15.0) or {}
    return tuple(data.get("data") or data.get("predictions") or [])


def fetch_noaa_tide_at(when_utc: Any, station_key: str = "battery") -> TideObservation:
    """Real archived CO-OPS observed + predicted level nearest ``when_utc`` (datetime, UTC)."""
    from datetime import timedelta

    meta = NOAA_STATIONS[station_key]
    cache_key = f"noaa_at:{meta['id']}:{when_utc:%Y%m%d%H%M}"
    cached = _read_cache(cache_key, max_age_s=10**9)
    if cached:
        return TideObservation(**cached)
    # Whole-day span so scrubbing steps reuses one memoized archive request per station.
    b, e = (when_utc - timedelta(days=1)), (when_utc + timedelta(days=1))
    span = (f"{b:%Y%m%d}", f"{e:%Y%m%d}")
    obs = _coops(meta["id"], "water_level", *span)
    pred = _coops(meta["id"], "predictions", *span)

    def _nearest(rows: Sequence[dict[str, Any]]) -> float | None:
        from datetime import datetime, timezone

        best, bd = None, 1e18
        for r in rows:
            try:
                t = datetime.strptime(r["t"], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
                v = float(r["v"])
            except (KeyError, ValueError, TypeError):
                continue
            d = abs((t - when_utc).total_seconds())
            if d < bd and math.isfinite(v):
                best, bd = v, d
        return best if bd <= 1800 else None

    o, pr = _nearest(obs), _nearest(pred)
    if o is None or pr is None:
        raise LookupError(f"no NOAA CO-OPS observation/prediction for {meta['id']} at {when_utc:%Y-%m-%d %H:%MZ}")
    tide = TideObservation(
        station_id=meta["id"], name=meta["name"], lon=meta["lon"], lat=meta["lat"],
        observed_m_navd88=round(o, 3), predicted_m_navd88=round(pr, 3), residual_m=round(o - pr, 3),
        source="noaa_coops_archive", timestamp=when_utc.timestamp(),
    )
    _write_cache(cache_key, tide.to_dict())
    return tide


def _floodnet_sensor_xy() -> dict[str, tuple[float, float, str]]:
    import csv

    path = REPO_ROOT / "data" / "raw" / "floodnet" / "floodnet_sensor_metadata.csv"
    out: dict[str, tuple[float, float, str]] = {}
    if not path.exists():
        return out
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            try:
                out[row["Sensor ID"]] = (float(row["Longitude"]), float(row["Latitude"]), row.get("Borough") or "nyc")
            except (KeyError, ValueError):
                continue
    return out


def _profile_depth_m(profile_in: list[float], secs: list[float], t_s: float) -> float:
    if not profile_in or not secs:
        return 0.0
    return float(np.interp(t_s, secs, profile_in)) * 0.0254


def fetch_floodnet_real(when_utc: Any, *, live: bool, allow_network: bool = True) -> list[FloodNetReading]:
    """Real FloodNet depths at ``when_utc`` from flood-event time series (no synthetic sensors).

    Live → NYC Open Data ``aq7i-eu5q`` events overlapping the last 2 h. Historical → archived
    events CSV overlapping ``when_utc``. Coordinates come from the sensor-metadata table.
    """
    import ast
    import csv
    from datetime import datetime, timedelta, timezone

    xy = _floodnet_sensor_xy()
    events: list[tuple[str, str, datetime, datetime, list[float], list[float]]] = []
    if live:
        if not allow_network:
            return []
        since = (when_utc - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S")
        url = (
            "https://data.cityofnewyork.us/resource/aq7i-eu5q.json?"
            + urllib.parse.urlencode({"$where": f"flood_end_time >= '{since}'", "$limit": "500"})
        )
        rows = _http_json(url, timeout=10.0) or []
        for r in rows:
            try:
                st = datetime.fromisoformat(r["flood_start_time"]).replace(tzinfo=timezone.utc)
                en = datetime.fromisoformat(r["flood_end_time"]).replace(tzinfo=timezone.utc)
                events.append((r["sensor_id"], r.get("sensor_name", ""), st, en,
                               ast.literal_eval(r["flood_profile_depth_inches"]),
                               ast.literal_eval(r["flood_profile_time_secs"])))
            except (KeyError, ValueError, SyntaxError):
                continue
    else:
        path = REPO_ROOT / "data" / "raw" / "floodnet" / "floodnet_flooding_events.csv"
        if not path.exists():
            return []
        with path.open(newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                try:
                    st = datetime.strptime(r["Flood Start Datetime (GMT)"], "%m/%d/%Y %I:%M:%S %p").replace(tzinfo=timezone.utc)
                    en = datetime.strptime(r["Flood End Datetime (GMT)"], "%m/%d/%Y %I:%M:%S %p").replace(tzinfo=timezone.utc)
                except (KeyError, ValueError):
                    continue
                if not (st - timedelta(minutes=30) <= when_utc <= en + timedelta(minutes=30)):
                    continue
                try:
                    events.append((r["Sensor ID"], r["Sensor Name"], st, en,
                                   ast.literal_eval(r["Time Series Depth Values (inches)"]),
                                   ast.literal_eval(r["Time Series Depth Timestamps (seconds)"])))
                except (KeyError, ValueError, SyntaxError):
                    continue

    out: list[FloodNetReading] = []
    for sid, name, st, en, prof, secs in events:
        if sid not in xy or not (st <= when_utc <= en):
            continue
        lon, lat, boro = xy[sid]
        if not (-74.3 <= lon <= -73.6 and 40.48 <= lat <= 40.92):
            continue
        t_s = (when_utc - st).total_seconds()
        depth, ok = _filter_floodnet_depth(_profile_depth_m(prof, secs, t_s))
        out.append(
            FloodNetReading(
                sensor_id=sid, neighborhood=boro.lower(), lon=lon, lat=lat,
                observed_depth_m=round(depth, 3), rate_of_rise_cm_hr=0.0,
                status="ponding" if depth >= 0.05 else "dry", filtered=ok,
                source="floodnet_event_live" if live else "floodnet_event_archive",
            )
        )
    return out


def _filter_floodnet_depth(raw_m: float, prev_m: float | None = None) -> tuple[float, bool]:
    """Gross-range, median-spike, and temperature-noise floor filtering."""
    if not math.isfinite(raw_m):
        return 0.0, False
    if raw_m < GROSS_RANGE_M[0] or raw_m > GROSS_RANGE_M[1]:
        return 0.0, False
    # Noise floor
    if abs(raw_m) < NOISE_FLOOR_M:
        return 0.0, True
    # Median-spike vs previous
    if prev_m is not None and abs(raw_m - prev_m) > 0.75:
        return float(prev_m), True
    return float(raw_m), True


def _synthetic_floodnet(hour: int = 14) -> list[FloodNetReading]:
    """Deterministic FloodNet-like street sensors across NYC flood corridors."""
    seeds = [
        ("FN-GOW-01", "gowanus", -73.9875, 40.6786, 0.55),
        ("FN-RH-01", "red_hook", -74.0148, 40.6732, 0.72),
        ("FN-LM-01", "manhattan", -74.0055, 40.7070, 0.48),
        ("FN-Q-01", "queens", -73.7620, 40.7105, 0.38),
        ("FN-Q-02", "queens", -73.8300, 40.7600, 0.22),
        ("FN-BK-01", "brooklyn", -73.9900, 40.6700, 0.41),
        ("FN-SI-01", "staten_island", -74.0750, 40.6400, 0.18),
        ("FN-BX-01", "bronx", -73.9100, 40.8200, 0.12),
    ]
    scale = math.exp(-((hour - 14.0) ** 2) / (2 * 5.0**2))
    out: list[FloodNetReading] = []
    for sid, neigh, lon, lat, peak in seeds:
        depth = peak * (0.15 + 0.85 * scale)
        depth, ok = _filter_floodnet_depth(depth)
        rise = max(0.0, (peak * 0.85 - depth) * 8.0) if hour < 14 else max(0.0, (depth - peak * 0.4) * -4.0)
        if depth < 0.05:
            status = "dry"
        elif depth < 0.15:
            status = "ponding"
        elif depth < 0.50:
            status = "rising"
        else:
            status = "critical"
        out.append(
            FloodNetReading(
                sensor_id=sid,
                neighborhood=neigh,
                lon=lon,
                lat=lat,
                observed_depth_m=round(depth, 3),
                rate_of_rise_cm_hr=round(rise, 2),
                status=status if ok else "offline",
                filtered=ok,
                source="synthetic_floodnet",
            )
        )
    return out


def fetch_floodnet_sensors(
    *,
    hour: int = 14,
    allow_network: bool = True,
    use_cache: bool = True,
    allow_synthetic: bool = True,
) -> list[FloodNetReading]:
    """Fetch/parse FloodNet NYC ultrasonic depth readings (mm → m) with QC filters."""
    cache_key = f"floodnet:{hour}"
    if use_cache:
        cached = _read_cache(cache_key)
        if cached and isinstance(cached, list):
            return [FloodNetReading(**row) for row in cached]

    readings: list[FloodNetReading] = []
    if allow_network:
        for url in FLOODNET_ENDPOINTS:
            data = _http_json(url)
            if not data:
                continue
            rows = data if isinstance(data, list) else data.get("sensors") or data.get("data") or []
            for i, row in enumerate(rows[:80]):
                try:
                    lon = float(row.get("lon") or row.get("longitude") or row.get("x") or 0)
                    lat = float(row.get("lat") or row.get("latitude") or row.get("y") or 0)
                    if not (-74.3 <= lon <= -73.6 and 40.48 <= lat <= 40.92):
                        continue
                    raw = row.get("depth_m") or row.get("water_depth_m") or row.get("depth_mm")
                    if raw is None:
                        continue
                    raw_f = float(raw)
                    if raw_f > 20:  # likely mm
                        raw_f = raw_f / 1000.0
                    depth, ok = _filter_floodnet_depth(raw_f)
                    readings.append(
                        FloodNetReading(
                            sensor_id=str(row.get("sensor_id") or row.get("id") or f"FN-{i}"),
                            neighborhood=str(row.get("neighborhood") or row.get("boro") or "nyc"),
                            lon=lon,
                            lat=lat,
                            observed_depth_m=round(depth, 3),
                            rate_of_rise_cm_hr=float(row.get("rate_of_rise_cm_hr") or 0.0),
                            status=str(row.get("status") or ("ponding" if depth >= 0.05 else "dry")),
                            filtered=ok,
                            source="floodnet_live",
                        )
                    )
                except (TypeError, ValueError):
                    continue
            if readings:
                break

    if len(readings) < 4:
        if not allow_synthetic:
            return readings
        readings = _synthetic_floodnet(hour=hour)

    _write_cache(cache_key, [r.to_dict() for r in readings])
    return readings


def _lonlat_to_rc(
    lon: float,
    lat: float,
    *,
    bounds: dict[str, float],
    shape: tuple[int, int],
) -> tuple[int, int]:
    h, w = shape
    c = int(np.clip(round((lon - bounds["west"]) / (bounds["east"] - bounds["west"]) * (w - 1)), 0, w - 1))
    r = int(np.clip(round((bounds["north"] - lat) / (bounds["north"] - bounds["south"]) * (h - 1)), 0, h - 1))
    return r, c


def _cressman_weights(
    shape: tuple[int, int],
    obs_rc: Sequence[tuple[int, int]],
    *,
    influence_px: float = 12.0,
) -> np.ndarray:
    """Return (n_obs, H, W) Cressman weight cubes."""
    h, w = shape
    yy, xx = np.mgrid[0:h, 0:w]
    weights = np.zeros((len(obs_rc), h, w), dtype=np.float32)
    r2 = float(influence_px) ** 2
    for i, (orow, ocol) in enumerate(obs_rc):
        d2 = (yy - orow) ** 2 + (xx - ocol) ** 2
        wgt = np.maximum(0.0, (r2 - d2) / (r2 + d2))
        wgt[d2 > r2] = 0.0
        weights[i] = wgt.astype(np.float32)
    return weights


def assimilate_live_observations(
    h_prior: np.ndarray,
    *,
    floodnet: Sequence[FloodNetReading] | None = None,
    tides: Sequence[TideObservation] | None = None,
    cosmos: Sequence[dict[str, Any]] | None = None,
    bounds: dict[str, float] | None = None,
    influence_px: float = 12.0,
    enkf_alpha: float = 0.65,
) -> AssimilationResult:
    """Cressman / EnKF-style nudging of live obs into SFINCS h grid.

    Returns assimilated nowcast with RMSE_prior → RMSE_assimilated diagnostics.
    """
    prior = np.asarray(h_prior, dtype=np.float32).copy()
    if prior.ndim != 2:
        raise ValueError("h_prior must be 2D")
    bounds = bounds or {"west": -74.26, "south": 40.49, "east": -73.70, "north": 40.92}

    obs_vals: list[float] = []
    obs_rc: list[tuple[int, int]] = []
    obs_meta: list[dict[str, Any]] = []

    for fn in floodnet or []:
        if fn.observed_depth_m < NOISE_FLOOR_M:
            continue
        rc = _lonlat_to_rc(fn.lon, fn.lat, bounds=bounds, shape=prior.shape)
        obs_vals.append(float(fn.observed_depth_m))
        obs_rc.append(rc)
        obs_meta.append({"kind": "floodnet", "id": fn.sensor_id, "obs": fn.observed_depth_m})

    for td in tides or []:
        # Tide residual nudges coastal cells as water-level proxy (clipped)
        coastal = max(0.0, float(td.residual_m) * 0.35)
        if coastal < NOISE_FLOOR_M:
            continue
        rc = _lonlat_to_rc(td.lon, td.lat, bounds=bounds, shape=prior.shape)
        obs_vals.append(coastal)
        obs_rc.append(rc)
        obs_meta.append({"kind": "tide", "id": td.station_id, "obs": coastal})

    for cam in cosmos or []:
        depth = float(cam.get("estimated_depth_m") or 0.0)
        lon = cam.get("lon")
        lat = cam.get("lat")
        # A VLM-confirmed dry street (0 m) is a real observation too; only ungeolocated frames are skipped.
        if lon is None or lat is None:
            continue
        rc = _lonlat_to_rc(float(lon), float(lat), bounds=bounds, shape=prior.shape)
        obs_vals.append(depth)
        obs_rc.append(rc)
        obs_meta.append({"kind": "cosmos", "id": cam.get("camera_id"), "obs": depth})

    if not obs_vals:
        return AssimilationResult(
            h_prior=prior,
            h_assimilated=prior.copy(),
            rmse_prior=0.0,
            rmse_assimilated=0.0,
            n_obs=0,
            gain_mean=0.0,
            diagnostics={"note": "no_observations"},
        )

    obs_arr = np.asarray(obs_vals, dtype=np.float32)
    # Prior sampled at obs locations
    prior_at_obs = np.asarray([float(prior[r, c]) for r, c in obs_rc], dtype=np.float32)
    innov = obs_arr - prior_at_obs
    rmse_prior = float(np.sqrt(np.mean(innov**2)))

    weights = _cressman_weights(prior.shape, obs_rc, influence_px=influence_px)
    w_sum = weights.sum(axis=0) + 1e-6
    # Ensemble Kalman-like scalar gain: trust obs more when prior error is large
    R = 0.04**2  # obs noise variance (m^2)
    P = max(rmse_prior**2, 1e-6)
    K = float(P / (P + R)) * float(enkf_alpha)
    analysis = prior.copy()
    for i, inn in enumerate(innov):
        analysis += (K * float(inn)) * (weights[i] / w_sum)
    analysis = np.clip(analysis, 0.0, None).astype(np.float32)

    post_at_obs = np.asarray([float(analysis[r, c]) for r, c in obs_rc], dtype=np.float32)
    rmse_post = float(np.sqrt(np.mean((obs_arr - post_at_obs) ** 2)))

    return AssimilationResult(
        h_prior=prior,
        h_assimilated=analysis,
        rmse_prior=round(rmse_prior, 4),
        rmse_assimilated=round(rmse_post, 4),
        n_obs=len(obs_vals),
        gain_mean=round(K, 4),
        diagnostics={
            "observations": obs_meta,
            "influence_px": influence_px,
            "enkf_alpha": enkf_alpha,
            "delta_rmse": round(rmse_prior - rmse_post, 4),
        },
    )


def run_live_ingestion_cycle(
    h_prior: np.ndarray,
    *,
    hour: int = 14,
    bounds: dict[str, float] | None = None,
    cosmos: Sequence[dict[str, Any]] | None = None,
    allow_network: bool = False,
) -> dict[str, Any]:
    """End-to-end live ingest + assimilate for the cockpit."""
    tides = fetch_noaa_pair(hour=hour, allow_network=allow_network)
    floodnet = fetch_floodnet_sensors(hour=hour, allow_network=allow_network)
    result = assimilate_live_observations(
        h_prior,
        floodnet=floodnet,
        tides=list(tides.values()),
        cosmos=cosmos,
        bounds=bounds,
    )
    return {
        "tides": {k: v.to_dict() for k, v in tides.items()},
        "floodnet": [f.to_dict() for f in floodnet],
        "assimilation": result.to_dict(),
        "h_assimilated": result.h_assimilated,
        "battery_surge_m": tides["battery"].residual_m,
        "kings_point_surge_m": tides["kings_point"].residual_m,
        "rmse_badge": f"RMSE {result.rmse_prior:.3f} → {result.rmse_assimilated:.3f} m",
    }
