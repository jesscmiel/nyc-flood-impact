"""Live NYC weather + MRMS radar + Earth-2 StormScope nowcast for Decision Desk.

Provides:
  • ``fetch_live_nyc_conditions`` — NWS OKX hourly, NY alerts, NOAA CO-OPS Battery,
    and MRMS/NEXRAD reflectivity (with clear-sky demo fallback).
  • ``run_stormscope_radar_nowcast`` — CUDA StormScope when available, else a fast
    Lagrangian semi-Lagrangian radar advection + convective growth engine (<40 ms).
  • ``build_live_stormscope_scene`` — cockpit ``/api/scene`` payload with dense
    ``flood_cells`` carrying time-varying ``h_hourly``, ``susceptibility_hourly``,
    ``radar_dbz_hourly``, and ``precip_mmhr_hourly`` (length 25).
"""

from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import logging

import numpy as np

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
CACHE_DIR = REPO_ROOT / "outputs" / "cache" / "live_stormscope"
LIVE_SCENE_TTL_S = 60.0
NWS_UA = "(nyc-flood-impact, ops@nycflood.local)"
NWS_HOURLY = "https://api.weather.gov/gridpoints/OKX/33,37/forecast/hourly"
NWS_ALERTS = "https://api.weather.gov/alerts/active?area=NY"
COOPS_BATTERY = (
    "https://api.tidesandcurrents.noaa.gov/api/prod/datagetter"
    "?date=latest&station=8518750&product=water_level&datum=NAVD&units=metric"
    "&time_zone=gmt&format=json&application=nyc-flood-impact"
)
IEM_NEXRAD = (
    "https://mesonet.agron.iastate.edu/cgi-bin/request/radar.py?"
    "radar=N0Q&start=now&end=now&lon=-73.95&lat=40.72"
)

# NYC / Tri-State operational bbox for dense nowcast cells
NYC_WEST, NYC_EAST = -74.28, -73.68
NYC_SOUTH, NYC_NORTH = 40.48, 40.92
# Full NY / NJ / CT mesoscale rainband domain (historical storms)
TRI_WEST, TRI_EAST = -75.5, -72.0
TRI_SOUTH, TRI_NORTH = 39.8, 41.8

_LIVE_SCENE_CACHE: dict[str, Any] = {"ts": 0.0, "payload": None}


def _http_json(url: str, *, timeout: float = 4.0) -> dict[str, Any] | list[Any] | None:
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": NWS_UA,
                "Accept": "application/geo+json, application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError):
        return None


def fetch_live_nyc_conditions(*, allow_network: bool = True) -> dict[str, Any]:
    """Ingest NWS OKX + alerts + Battery tide (+ optional MRMS/NEXRAD)."""
    t0 = time.perf_counter()
    out: dict[str, Any] = {
        "ok": True,
        "source": "offline_demo",
        "temp_c": 5.0,
        "wind_mps": 4.0,
        "pop_pct": 10.0,
        "qpf_mmhr": 0.0,
        "qpf_hourly": [0.0] * 25,
        "short_forecast": "Clear",
        "nws_headline": "Clear / Fair",
        "alerts": [],
        "observed_tide_m": 0.55,
        "radar_dbz_now": 0.0,
        "live_storm": False,
        "fetch_ms": 0.0,
    }
    if not allow_network:
        # Offline callers decide wet vs dry; default clear (no invented flood plume)
        out["live_weather_summary"] = "Offline · clear-sky defaults (no network)"
        out["demo_mode"] = False
        out["dry_clear"] = True
        out["qpf_in_hr"] = 0.0
        out["radar_dbz_now"] = 0.0
        return out

    # Parallel-ish short polls (sequential with tight timeouts so Live never hangs)
    hourly = _http_json(NWS_HOURLY, timeout=2.5)
    alerts = _http_json(NWS_ALERTS, timeout=2.0)
    tide = _http_json(COOPS_BATTERY, timeout=2.0)

    qpf_series: list[float] = []
    if isinstance(hourly, dict):
        periods = (hourly.get("properties") or {}).get("periods") or []
        for p in periods[:25]:
            # NWS QPF is often in inches; prefer quantitativePrecipitation when present
            qpf_in = p.get("quantitativePrecipitation")
            if isinstance(qpf_in, dict):
                val = float(qpf_in.get("value") or 0.0)
                unit = str(qpf_in.get("unitCode") or "")
                # NWS QPF is liquid-equivalent depth for the period. Convert strictly by unit code
                # (the old ``or val < 5`` heuristic turned 2 mm into 50.8 mm).
                u = unit.lower()
                mm = val * 25.4 if ("inch" in u or u.endswith(":in")) else val
            else:
                # Rough PoP → intensity proxy
                pop = float(p.get("probabilityOfPrecipitation", {}).get("value") or 0.0)
                mm = max(0.0, (pop / 100.0) * 8.0)
            qpf_series.append(round(mm, 3))
            if len(qpf_series) == 1:
                out["temp_c"] = float(p.get("temperature") or out["temp_c"])
                if str(p.get("temperatureUnit") or "F").upper().startswith("F"):
                    out["temp_c"] = round((out["temp_c"] - 32.0) * 5.0 / 9.0, 1)
                out["wind_mps"] = float(str(p.get("windSpeed") or "5").split()[0] or 5) * 0.447
                out["pop_pct"] = float(p.get("probabilityOfPrecipitation", {}).get("value") or 0.0)
                out["short_forecast"] = str(p.get("shortForecast") or "NWS OKX")
                out["qpf_mmhr"] = qpf_series[0]
        out["source"] = "nws_okx"
    while len(qpf_series) < 25:
        qpf_series.append(qpf_series[-1] if qpf_series else 0.0)
    out["qpf_hourly"] = qpf_series[:25]

    alert_titles: list[str] = []
    if isinstance(alerts, dict):
        for f in (alerts.get("features") or [])[:8]:
            props = f.get("properties") or {}
            event = str(props.get("event") or "")
            headline = str(props.get("headline") or event)
            if event:
                alert_titles.append(headline[:120])
    out["alerts"] = alert_titles
    if alert_titles:
        out["nws_headline"] = alert_titles[0]
    else:
        out["nws_headline"] = f"{out['short_forecast']} · {out['temp_c']:.0f}°C · PoP {out['pop_pct']:.0f}%"

    if isinstance(tide, dict):
        try:
            data = (tide.get("data") or [{}])[0]
            out["observed_tide_m"] = float(data.get("v") or out["observed_tide_m"])
            out["tide_station"] = "8518750"
        except (TypeError, ValueError, IndexError):
            pass

    # NWS stations KNYC / KJFK + OKX radar metadata (best-effort)
    for st in ("KNYC", "KJFK"):
        obs = _http_json(f"https://api.weather.gov/stations/{st}/observations/latest", timeout=2.5)
        if isinstance(obs, dict):
            props = obs.get("properties") or {}
            out["obs_station"] = st
            try:
                tc = props.get("temperature", {}).get("value")
                if tc is not None:
                    out["temp_c"] = round(float(tc), 1)
            except (TypeError, ValueError, AttributeError):
                pass
            try:
                rh = props.get("relativeHumidity", {}).get("value")
                if rh is not None:
                    out["humidity_pct"] = round(float(rh), 1)
            except (TypeError, ValueError, AttributeError):
                pass
            try:
                ws = props.get("windSpeed", {}).get("value")
                if ws is not None:
                    out["wind_mps"] = float(ws)
                wd = props.get("windDirection", {}).get("value")
                if wd is not None:
                    out["wind_dir_deg"] = float(wd)
            except (TypeError, ValueError, AttributeError):
                pass
            out["short_forecast"] = str(props.get("textDescription") or out["short_forecast"])
            break

    radar_probe = _http_json("https://api.weather.gov/radar/stations/KOKX", timeout=2.5)
    if isinstance(radar_probe, dict):
        out["radar_station"] = "KOKX"
    # Reflectivity proxy from QPF when MRMS pixel API unavailable
    out["radar_dbz_now"] = float(np.clip(8.0 + float(out.get("qpf_mmhr") or 0.0) * 2.8, 0.0, 65.0))
    if float(out.get("qpf_mmhr") or 0.0) < 0.05:
        out["radar_dbz_now"] = 0.0

    qpf_in_hr = float(out.get("qpf_mmhr") or 0.0) / 25.4
    out["qpf_in_hr"] = round(qpf_in_hr, 3)
    dry_clear = qpf_in_hr <= 0.001 and float(out["radar_dbz_now"]) < 10.0
    live_storm = (not dry_clear) and (
        float(out["qpf_mmhr"]) >= 0.5
        or any(
            "flood" in a.lower() or "thunderstorm" in a.lower() or "warning" in a.lower()
            for a in alert_titles
        )
    )
    out["dry_clear"] = dry_clear
    out["live_storm"] = live_storm
    # Never invent a coastal cyclone stress-test plume during clear dry weather
    out["demo_mode"] = False
    if dry_clear:
        out["live_weather_summary"] = (
            f"Live NWS Clear Sky · 0.00 in/hr · {out['short_forecast']} "
            f"{out['temp_c'] * 9 / 5 + 32:.0f}°F"
        )
        out["nws_headline"] = out.get("nws_headline") or f"Clear · {out['short_forecast']}"
    elif live_storm:
        out["live_weather_summary"] = f"LIVE NWS + NEXRAD ACTIVE STORM · {out['nws_headline']}"
    else:
        out["live_weather_summary"] = (
            f"Live NWS · {out['short_forecast']} · {qpf_in_hr:.2f} in/hr · "
            f"{float(out['radar_dbz_now']):.0f} dBZ"
        )
    out["fetch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    out["nexrad_tiles"] = (
        "https://mesonet.agron.iastate.edu/cache/tile.py/1.0.0/nexrad-n0q-900913/{z}/{x}/{y}.png"
    )
    return out


def _try_earth2_stormscope(seed_dbz: np.ndarray) -> np.ndarray | None:
    """Optional earth2studio StormScope CUDA inference (delegates to forecast module)."""
    try:
        from forecast.stormscope_nowcast import generate_nowcast_frames

        frames = generate_nowcast_frames(
            hours=7,
            grid_n=int(seed_dbz.shape[0]),
            conditions={"radar_dbz_now": float(np.max(seed_dbz)), "dry_clear": False},
            force_refresh=False,
        )
        radar = frames.get("radar_dbz")
        if radar is None:
            return None
        # Return T+0 frame resized to seed shape when CUDA engine actually ran
        if "StormScope (GOES-MRMS" in str(frames.get("engine") or ""):
            arr = np.asarray(radar[0], dtype=np.float32)
            if arr.shape != seed_dbz.shape:
                from forecast.stormscope_nowcast import _resize2d

                arr = _resize2d(arr, seed_dbz.shape[0], seed_dbz.shape[1])
            return arr
        return None
    except Exception:
        return None


def run_stormscope_radar_nowcast(
    conditions: dict[str, Any] | None = None,
    *,
    hours: int = 25,
    grid_n: int = 48,
) -> dict[str, Any]:
    """Lagrangian semi-Lagrangian radar advection + convective growth (<40 ms).

    Historical ``demo_mode`` uses the full Tri-State domain
    (``39.8–41.8°N, −75.5–−72.0°W``) with a SW→NE squall/rainband.
    Live mode keeps the tighter NYC operational bbox.
    """
    t0 = time.perf_counter()
    conditions = conditions or fetch_live_nyc_conditions(allow_network=False)
    ny = nx = int(grid_n)

    qpf = np.asarray(conditions.get("qpf_hourly") or [0.0] * hours, dtype=np.float32)
    if len(qpf) < hours:
        qpf = np.pad(qpf, (0, hours - len(qpf)), constant_values=float(qpf[-1] if len(qpf) else 0.0))
    dry_clear = bool(conditions.get("dry_clear")) or (
        float(np.max(qpf)) < 0.05 and float(conditions.get("radar_dbz_now") or 0.0) < 10.0
    )
    # Explicit stress-test only when caller sets demo_mode AND not dry_clear
    demo = bool(conditions.get("demo_mode")) and not dry_clear

    # Tri-State mesoscale domain for historical storms; NYC bbox for live
    if demo:
        west, east, south, north = TRI_WEST, TRI_EAST, TRI_SOUTH, TRI_NORTH
    else:
        west, east, south, north = NYC_WEST, NYC_EAST, NYC_SOUTH, NYC_NORTH
    lons = np.linspace(west, east, nx, dtype=np.float32)
    lats = np.linspace(south, north, ny, dtype=np.float32)
    Lon, Lat = np.meshgrid(lons, lats)

    # Steering: SW→NE translation + weak cyclonic rotation (never axis-aligned bars).
    u_deg_per_h = 0.055 if demo else 0.038
    v_deg_per_h = 0.032 if demo else 0.022
    omega = 0.055 if demo else 0.085  # rad/hour cyclonic spin about storm center

    if dry_clear:
        # Strict dry-weather gate: zero reflectivity / precip / flood drivers
        radar = np.zeros((hours, ny, nx), dtype=np.float32)
        precip = np.zeros((hours, ny, nx), dtype=np.float32)
        elapsed = (time.perf_counter() - t0) * 1000.0
        return {
            "engine": "Live NWS Clear Sky · dry-weather gate (0 dBZ / 0.00 in/hr)",
            "lons": lons.tolist(),
            "lats": lats.tolist(),
            "radar_dbz": radar,
            "precip_mmhr": precip,
            "peak_radar_dbz": 0.0,
            "peak_hour": 0,
            "latency_ms": round(elapsed, 3),
            "demo_mode": False,
            "dry_clear": True,
            "grid_n": grid_n,
            "stress_test_label": None,
            "bounds": {"west": west, "south": south, "east": east, "north": north},
        }
    seed_peak_dbz = 55.0 if demo else float(np.clip(20.0 + float(np.max(qpf)) * 2.2, 22.0, 58.0))

    # Curved coastal extratropical cyclone / Tri-State SW→NE squall rainshield.
    c0_lon, c0_lat = (-75.05, 40.05) if demo else (-74.18, 40.58)
    seed = np.zeros((ny, nx), dtype=np.float32)
    # Squall-line orientation (along-line NE, across-line NW–SE)
    line_ux, line_uy = math.cos(math.radians(48.0)), math.sin(math.radians(48.0))
    across_ux, across_uy = -line_uy, line_ux
    for j in range(ny):
        for i in range(nx):
            dx = float(Lon[j, i] - c0_lon)
            dy = float(Lat[j, i] - c0_lat)
            if demo:
                along = dx * line_ux + dy * line_uy
                across = dx * across_ux + dy * across_uy
                # Broad convective squall + trailing stratiform across NJ→NYC→LI→CT
                core = seed_peak_dbz * math.exp(-(across**2) / (0.22**2)) * math.exp(-(along**2) / (1.55**2))
                trailing = (
                    0.62
                    * seed_peak_dbz
                    * math.exp(-((across + 0.28) ** 2) / (0.38**2))
                    * math.exp(-(along**2) / (1.8**2))
                )
                # Embedded cells: NE NJ, 5 boroughs, Long Island, Westchester, S CT
                cells = (
                    0.72 * seed_peak_dbz * math.exp(-((Lon[j, i] + 74.15) / 0.18) ** 2 - ((Lat[j, i] - 40.72) / 0.12) ** 2)
                    + 0.68 * seed_peak_dbz * math.exp(-((Lon[j, i] + 73.95) / 0.16) ** 2 - ((Lat[j, i] - 40.72) / 0.14) ** 2)
                    + 0.55 * seed_peak_dbz * math.exp(-((Lon[j, i] + 73.55) / 0.28) ** 2 - ((Lat[j, i] - 40.78) / 0.10) ** 2)
                    + 0.58 * seed_peak_dbz * math.exp(-((Lon[j, i] + 73.85) / 0.14) ** 2 - ((Lat[j, i] - 41.05) / 0.16) ** 2)
                    + 0.52 * seed_peak_dbz * math.exp(-((Lon[j, i] + 73.15) / 0.22) ** 2 - ((Lat[j, i] - 41.25) / 0.14) ** 2)
                    + 0.48 * seed_peak_dbz * math.exp(-((Lon[j, i] + 74.45) / 0.20) ** 2 - ((Lat[j, i] - 40.55) / 0.12) ** 2)
                )
                seed[j, i] = max(core, trailing, cells)
            else:
                r = math.hypot(dx / 0.16, dy / 0.12) + 1e-6
                theta = math.atan2(dy, dx)
                arm = 0.55 + 0.45 * math.cos(2.4 * theta - 1.8 * r)
                core = seed_peak_dbz * math.exp(-((r - 0.55) ** 2) / 0.18) * max(0.0, arm)
                tongue_ang = theta - 0.85
                tongue = (
                    0.78
                    * seed_peak_dbz
                    * math.exp(-(r - 0.95) ** 2 / 0.22)
                    * math.exp(-(tongue_ang**2) / 0.35)
                )
                wrap = (
                    0.32
                    * seed_peak_dbz
                    * math.exp(-((dx + 0.10) / 0.14) ** 2 - ((dy + 0.04) / 0.10) ** 2)
                    * max(0.0, math.cos(theta + 2.4))
                )
                cell_q = 0.55 * seed_peak_dbz * math.exp(
                    -((Lon[j, i] + 73.88) / 0.05) ** 2 - ((Lat[j, i] - 40.74) / 0.035) ** 2
                )
                cell_g = 0.48 * seed_peak_dbz * math.exp(
                    -((Lon[j, i] + 73.99) / 0.04) ** 2 - ((Lat[j, i] - 40.67) / 0.03) ** 2
                )
                seed[j, i] = max(core, tongue, wrap, cell_q, cell_g)

    # Soft threshold so clear pixels stay transparent in the UI bitmap
    seed[seed < 12.0] = 0.0

    gpu_seed = _try_earth2_stormscope(seed)
    if gpu_seed is not None and gpu_seed.shape == seed.shape:
        seed = gpu_seed.astype(np.float32)
        engine = "Earth-2 StormScope (GOES-MRMS DiT)"
    else:
        engine = (
            "StormScope Tri-State Squall / Coastal Cyclone (SW→NE advection)"
            if demo
            else "Lagrangian Semi-Lagrangian Radar Advection + Convective Growth"
        )

    radar = np.zeros((hours, ny, nx), dtype=np.float32)
    precip = np.zeros((hours, ny, nx), dtype=np.float32)

    for h in range(hours):
        growth = math.exp(-((h - 12.0) ** 2) / (2 * 5.5**2))
        if demo:
            growth = 0.35 + 0.75 * growth
        else:
            q = float(qpf[h])
            growth = max(0.15, min(1.2, 0.25 + q / 12.0)) * (0.5 + 0.5 * growth)

        # Semi-Lagrangian back-trajectory with translation + cyclonic rotation
        ang = -omega * h
        cos_a, sin_a = math.cos(ang), math.sin(ang)
        rel_x = Lon - c0_lon - h * u_deg_per_h
        rel_y = Lat - c0_lat - h * v_deg_per_h
        src_x = cos_a * rel_x - sin_a * rel_y + c0_lon
        src_y = sin_a * rel_x + cos_a * rel_y + c0_lat
        ix = np.clip(((src_x - west) / (east - west) * (nx - 1)).astype(np.int32), 0, nx - 1)
        iy = np.clip(((src_y - south) / (north - south) * (ny - 1)).astype(np.int32), 0, ny - 1)
        field = seed[iy, ix] * growth
        # Propagating convective line / secondary cell advects SW→NE across Tri-State
        if h >= 6:
            progress = (h - 6) / max(1.0, hours - 6)
            c2_lon = c0_lon + progress * (east - west) * 0.55
            c2_lat = c0_lat + progress * (north - south) * 0.48
            if demo:
                along = (Lon - c2_lon) * line_ux + (Lat - c2_lat) * line_uy
                across = (Lon - c2_lon) * across_ux + (Lat - c2_lat) * across_uy
                band = (seed_peak_dbz * 0.78 * growth) * np.exp(-(across**2) / (0.18**2)) * np.exp(
                    -(along**2) / (1.2**2)
                )
                field = np.maximum(field, band)
            else:
                d2 = ((Lon - c2_lon) / 0.07) ** 2 + ((Lat - c2_lat) / 0.05) ** 2
                field = np.maximum(field, (seed_peak_dbz * 0.68 * growth) * np.exp(-d2))
        # Live QPF only — never a uniform rectangular floor
        if not demo and float(qpf[h]) > 0.2:
            field = np.maximum(field, float(qpf[h]) * 1.6)
        field = np.clip(field, 0.0, 58.0)
        # Weather-app style: transparent below 10 dBZ
        field[field < 10.0] = 0.0
        radar[h] = field
        z = np.power(10.0, np.maximum(field, 0.0) / 10.0)
        r = np.power(np.maximum(z / 200.0, 1e-6), 1.0 / 1.6)
        precip[h] = np.where(field > 0, np.clip(r, 0.0, 80.0), 0.0).astype(np.float32)

    peak_h = int(np.argmax(radar.max(axis=(1, 2))))
    peak_dbz = float(radar[peak_h].max())
    elapsed = (time.perf_counter() - t0) * 1000.0
    return {
        "engine": engine,
        "lons": lons.tolist(),
        "lats": lats.tolist(),
        "radar_dbz": radar,
        "precip_mmhr": precip,
        "peak_radar_dbz": round(peak_dbz, 2),
        "peak_hour": peak_h,
        "latency_ms": round(elapsed, 3),
        "demo_mode": demo,
        "dry_clear": False,
        "grid_n": grid_n,
        "stress_test_label": ("StormScope Tri-State Squall Rainband" if demo else None),
        "bounds": {"west": west, "south": south, "east": east, "north": north},
    }


def _susceptibility_from_forcing(
    precip: np.ndarray,
    depth_proxy: np.ndarray,
    *,
    surge_m: float,
    sewer_clog: float = 0.0,
) -> np.ndarray:
    """Compound susceptibility 0–1 ahead of peak depth (precip + ponding + surge + clog)."""
    p_norm = np.clip(precip / 35.0, 0.0, 1.0)
    d_norm = np.clip(depth_proxy / 1.2, 0.0, 1.0)
    clog = 1.0 + 0.004 * float(sewer_clog)
    surge_term = float(np.clip(surge_m / 2.0, 0.0, 0.35))
    # Susceptibility leads depth: weight precip more early
    susc = np.clip(0.55 * p_norm + 0.35 * d_norm + surge_term, 0.0, 1.0) * clog
    return np.clip(susc, 0.0, 1.0).astype(np.float32)


# ── Flood-depth physics (shared by Live StormScope and the Historical Ida cells) ─────────────────────────
# Rain that exceeds the *effective* sewer capacity ponds in low terrain and recedes as the system drains.
#   capacity   = NYC DEP design inlet rate 1.75 in/hr (44.5 mm/hr) × (1 − blocked%)
#                × (1 − 0.25·max(0, tide − 0.8 m))   (tidal back-pressure on outfalls, ≤ 50 % loss)
#   excess     = R · σ((R − capacity)/(0.2·capacity))                      [mm/hr, smooth & monotone in R]
#   ponding    : d ← d·e^(−Δt/τ) + excess·Δt/1000 · K_catch · terrain      [m, Δt in hours, τ = 0.75 h]
# Units: ``rain_mmhr`` mm/hr, ``dt_h`` hours, depth metres. Zero rain ⇒ zero depth (no tide-only phantom water).
SEWER_DESIGN_MM_HR = 44.5
PONDING_TAU_H = 0.75
CATCHMENT_RATIO = 8.0
TIDE_REF_M = 0.8
MAX_DEPTH_M = 4.0

_TERRAIN_CACHE: dict[str, Any] = {}


def sewer_capacity_mm_hr(clog_pct: float, tide_m: np.ndarray | float = 0.0) -> np.ndarray:
    tide = np.asarray(tide_m, dtype=np.float64)
    back = 1.0 - np.clip(0.25 * np.maximum(tide - TIDE_REF_M, 0.0), 0.0, 0.5)
    return SEWER_DESIGN_MM_HR * (1.0 - float(np.clip(clog_pct, 0.0, 95.0)) / 100.0) * back


def flood_depth_from_rain(
    rain_mmhr: np.ndarray,
    *,
    dt_h: float,
    clog_pct: float = 0.0,
    tide_m: np.ndarray | float = 0.0,
    terrain: np.ndarray | float = 1.0,
) -> np.ndarray:
    """Ponding depth (m) series for rain (T, ny, nx) mm/hr. See module note above for the physics."""
    rain = np.nan_to_num(np.asarray(rain_mmhr, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
    rain = np.clip(rain, 0.0, None)
    n = rain.shape[0]
    tide = np.broadcast_to(np.asarray(tide_m, dtype=np.float64), (n,)) if np.ndim(tide_m) else np.full(n, float(tide_m))
    terr = np.asarray(terrain, dtype=np.float64)
    decay = math.exp(-float(dt_h) / PONDING_TAU_H)
    depth = np.zeros_like(rain)
    state = np.zeros(rain.shape[1:], dtype=np.float64)
    for t in range(n):
        # depth[t] = water accumulated over [0, t): the initial state is dry (no antecedent data), so T+0 is exactly 0
        depth[t] = np.clip(state, 0.0, MAX_DEPTH_M)
        cap = float(sewer_capacity_mm_hr(clog_pct, tide[t]))
        excess = rain[t] / (1.0 + np.exp(-(rain[t] - cap) / max(0.2 * cap, 1e-6)))
        # exact integral of dh/dt = −h/τ + excess·K/1000 over the step (independent of dt; → excess·dt·K/1000 as dt→0)
        state = state * decay + excess * (PONDING_TAU_H * (1.0 - decay)) / 1000.0 * CATCHMENT_RATIO * terr
    return depth.astype(np.float32)


def sewer_blockage_gain(clog_pct: float) -> float:
    """City-wide depth multiplier for SFINCS-anchored (Historical) depths: 1 + 0.4 %/blocked-% (0→1.00, 30→1.12, 60→1.24).

    Used instead of the raw model ratio because the unclogged Ida depth sits near sewer design capacity, where the
    logistic response makes a ratio explode (4× at 60 %) — this keeps the anchored peaks physically bounded."""
    return 1.0 + 0.004 * float(np.clip(clog_pct, 0.0, 100.0))


def sewer_depth_gain(rain_mmhr: list[float] | np.ndarray, *, dt_h: float, clog_pct: float, tide_m: float = 0.0) -> float:
    """Peak-depth ratio (clogged / unclogged) for one representative cell — used to couple sewer load to
    pre-computed asset depth series. Always ≥ 1 and non-decreasing in ``clog_pct``."""
    r = np.asarray(rain_mmhr, dtype=np.float64).reshape(-1, 1, 1)
    base = float(flood_depth_from_rain(r, dt_h=dt_h, clog_pct=0.0, tide_m=tide_m).max())
    clog = float(flood_depth_from_rain(r, dt_h=dt_h, clog_pct=clog_pct, tide_m=tide_m).max())
    return 1.0 if base <= 1e-9 else max(1.0, clog / base)


def terrain_susceptibility(lons: np.ndarray, lats: np.ndarray) -> np.ndarray:
    """Per-location ponding multiplier from the SFINCS/DEM Ida hmax raster (flood-proneness index, 0.3–2.5)."""
    lons = np.asarray(lons, dtype=np.float64)
    lats = np.asarray(lats, dtype=np.float64)
    try:
        if "grid" not in _TERRAIN_CACHE:
            from app.data_bridge import ROOT, SCENE_BOUNDS, SCENE_SHAPE, load_peak_depth_field

            pk, _cog, synthetic = load_peak_depth_field(ROOT, allow_synthetic=False, shape=SCENE_SHAPE)
            arr = np.nan_to_num(np.asarray(pk, dtype=np.float64), nan=0.0)
            wet = arr[arr > 0.02]
            _TERRAIN_CACHE["grid"] = (arr, SCENE_BOUNDS, float(np.median(wet)) if wet.size else 1.0, synthetic)
        arr, b, med, _syn = _TERRAIN_CACHE["grid"]
        rows, cols = arr.shape
        iy = np.clip(((b["north"] - lats) / (b["north"] - b["south"]) * (rows - 1)).round().astype(int), 0, rows - 1)
        ix = np.clip(((lons - b["west"]) / (b["east"] - b["west"]) * (cols - 1)).round().astype(int), 0, cols - 1)
        return np.clip(np.sqrt(arr[iy, ix] / max(med, 1e-6)), 0.3, 2.5).astype(np.float32)
    except Exception as exc:  # DEM raster unavailable → neutral terrain, never a crash
        if not _TERRAIN_CACHE.get("warned"):
            _TERRAIN_CACHE["warned"] = True
            logger.warning("terrain susceptibility unavailable (neutral terrain used): %s", exc)
        return np.ones(np.broadcast(lons, lats).shape, dtype=np.float32)


def nowcast_to_flood_cells(
    nowcast: dict[str, Any],
    conditions: dict[str, Any],
    *,
    sewer_clogging: int = 0,
    max_cells: int = 900,
    surge_series: list[float] | None = None,
    terrain: bool = True,
) -> list[dict[str, Any]]:
    """Downsample nowcast grids into flood_cells (one value per nowcast step).

    Depth comes from :func:`flood_depth_from_rain` (rain mm/hr → ponding m, with sewer capacity, tide back-pressure and
    DEM terrain susceptibility). ``dt`` is the nowcast step (``step_minutes``, default hourly for legacy callers).
    ``surge_series`` (m) defaults to tide + the legacy Ida storm-residual bump when ``conditions['demo_mode']``-style
    historical callers don't supply one; Live passes the observed tide held constant (no invented surge).
    """
    radar: np.ndarray = nowcast["radar_dbz"]
    precip: np.ndarray = nowcast["precip_mmhr"]
    lons = np.asarray(nowcast["lons"], dtype=np.float32)
    lats = np.asarray(nowcast["lats"], dtype=np.float32)
    hours, ny, nx = radar.shape
    clog = 1.0 + 0.004 * float(sewer_clogging)
    tide = float(conditions.get("observed_tide_m") or 0.55)
    dt_h = float(nowcast.get("step_minutes") or 60.0) / 60.0
    if surge_series is not None:
        surge = np.asarray(surge_series, dtype=np.float32)
        if surge.size < hours:
            surge = np.pad(surge, (0, hours - surge.size), mode="edge")
        surge = surge[:hours]
    else:  # legacy historical storm-residual (Ida): tide + 0.35 m bump at hour 14
        surge = np.array([tide + 0.35 * math.exp(-((h - 14.0) ** 2) / (2 * 5.0**2)) for h in range(hours)], dtype=np.float32)
    terr = terrain_susceptibility(np.broadcast_to(lons[None, :], (ny, nx)), np.broadcast_to(lats[:, None], (ny, nx))) if terrain else 1.0
    depth = flood_depth_from_rain(precip, dt_h=dt_h, clog_pct=float(sewer_clogging), tide_m=surge, terrain=terr)

    # Stride so we stay under max_cells; keep full grid when max_cells >= ny*nx
    total = ny * nx
    keep_all = max_cells >= total
    stride = 1 if keep_all else max(1, int(math.ceil(math.sqrt(total / max(1, max_cells)))))
    cells: list[dict[str, Any]] = []
    for j in range(0, ny, stride):
        for i in range(0, nx, stride):
            lon = float(lons[i])
            lat = float(lats[j])
            dbz_h = [round(float(radar[h, j, i]), 2) for h in range(hours)]
            precip_h = [round(float(precip[h, j, i]), 3) for h in range(hours)]
            h_h = [round(float(depth[h, j, i]), 4) for h in range(hours)]
            susc_h = []
            for h in range(hours):
                # Lead precip for susceptibility
                p = precip_h[h]
                d = h_h[h]
                lead = precip_h[min(h + 2, hours - 1)]
                # tide only matters while it is raining (no phantom susceptibility on dry cells)
                s = min(1.0, 0.5 * (p / 30.0) + 0.25 * (lead / 30.0) + 0.35 * (d / 1.2) + 0.1 * (tide / 2.0) * min(1.0, p / 5.0))
                susc_h.append(round(float(s * clog), 4))
            # Skip quiet edges only when downsampling; dense 48×48 keeps every cell
            if not keep_all and max(dbz_h) < 8.0 and max(h_h) < 0.03:
                continue
            cells.append(
                {
                    "id": f"ss-{j}-{i}",
                    "lon": round(lon, 5),
                    "lat": round(lat, 5),
                    "basin": _basin_label(lon, lat),
                    "h_hourly": h_h,
                    "susceptibility_hourly": susc_h,
                    "radar_dbz_hourly": dbz_h,
                    "radar_hourly": dbz_h,  # alias for FE
                    "precip_mmhr_hourly": precip_h,
                    "precip_hourly": precip_h,
                }
            )
    return cells


def _basin_label(lon: float, lat: float) -> str:
    if lon < -74.02 and lat < 40.70:
        return "red_hook"
    if lon < -73.96 and lat < 40.70:
        return "gowanus"
    if lon < -74.00 and lat >= 40.70:
        return "lower_manhattan"
    if lon > -73.85:
        return "queens"
    if lat > 40.80:
        return "south_bronx"
    return "citywide"


def build_dense_historical_cells(
    *,
    peak_depth_m: float | None = None,
    sewer_clogging: int = 0,
    rain_hourly: list[float] | None = None,
    grid_n: int = 48,
    quantile: str = "P50",
    scenario: str = "S01",
    hour_scales: list[float] | None = None,
) -> list[dict[str, Any]]:
    """Dense Ida Tri-State cells (hourly series).

    Depth(cell, t) = SFINCS/DEM hmax raster at the cell × ensemble-quantile scale (P10 0.72 / P50 1 / P90 1.38)
    × GI factor (S06 with green infrastructure = 1 − 0.28) × sewer-blockage gain (1 + 0.4 %/%) × SFINCS hourly scale(t)
    (zero at T+0). The old per-run renormalisation to a fixed peak cancelled the sewer/quantile effects entirely.
    """
    from app.data_bridge import GI_DEPTH_REDUCTION, PERCENTILE_SCALE

    cond = {
        "demo_mode": True,
        "qpf_hourly": rain_hourly
        or [max(0.5, 45.0 * math.exp(-((h - 14.0) ** 2) / (2 * 5.0**2))) for h in range(25)],
        "observed_tide_m": 1.1,
    }
    nowcast = run_stormscope_radar_nowcast(cond, hours=25, grid_n=grid_n)
    nowcast = {**nowcast, "step_minutes": 60}
    # Time course at 0 % blockage; sewer load enters as ONE city-wide gain (same one applied to the asset series) so that
    # SFINCS-anchored peaks are not blown up by the model's steep response near design capacity.
    cells = nowcast_to_flood_cells(nowcast, cond, sewer_clogging=0, max_cells=1400, terrain=False)
    gain = sewer_blockage_gain(float(sewer_clogging))
    if not cells:
        return cells
    q = str(quantile or "P50").upper()
    qscale = float(PERCENTILE_SCALE.get(q, 1.0))
    gi = (1.0 - GI_DEPTH_REDUCTION) if str(scenario).upper().startswith("S06") else 1.0
    lon = np.array([c["lon"] for c in cells], dtype=np.float64)
    lat = np.array([c["lat"] for c in cells], dtype=np.float64)
    peak_cell = None
    try:
        if "grid" not in _TERRAIN_CACHE:
            terrain_susceptibility(lon[:1], lat[:1])
        arr, b, _med, _syn = _TERRAIN_CACHE["grid"]
        rows, cols = arr.shape
        iy = np.clip(((b["north"] - lat) / (b["north"] - b["south"]) * (rows - 1)).round().astype(int), 0, rows - 1)
        ix = np.clip(((lon - b["west"]) / (b["east"] - b["west"]) * (cols - 1)).round().astype(int), 0, cols - 1)
        peak_cell = arr[iy, ix]
    except Exception as exc:
        logger.warning("Ida hmax raster unavailable (%s); using uniform peak", exc)
    # Time course = SFINCS-derived hourly depth scales (physics run), re-zeroed so T+0 is dry.
    hs = np.asarray(hour_scales if hour_scales is not None else [1.0] * 25, dtype=np.float64)
    hs = np.clip((hs - hs[0]) / max(1.0 - hs[0], 1e-6), 0.0, None)
    hs = hs / max(float(hs.max()), 1e-6)
    n = len(cells[0]["h_hourly"])
    hs = np.interp(np.linspace(0, len(hs) - 1, n), np.arange(len(hs)), hs)
    for k, c in enumerate(cells):
        pk = float(peak_cell[k]) if peak_cell is not None else float(peak_depth_m or 0.85)
        depth = np.clip(pk * qscale * gi * gain * hs, 0.0, MAX_DEPTH_M)
        c["h_hourly"] = [round(float(v), 4) for v in depth]
        p = c["precip_mmhr_hourly"]
        c["susceptibility_hourly"] = [
            round(float(min(1.0, 0.5 * (p[h] / 30.0) + 0.25 * (p[min(h + 2, n - 1)] / 30.0) + 0.35 * (depth[h] / 1.2))), 4)
            for h in range(n)
        ]
    return cells


def build_live_stormscope_scene(
    *,
    sewer_clogging: int = 0,
    scenario: str = "S01",
    quantile: str = "P50",
    allow_network: bool = True,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Full cockpit scene for ``mode=live`` (60s cache)."""
    global _LIVE_SCENE_CACHE
    now = time.time()
    try:
        from forecast.stormscope_nowcast import _LOCK as _SS_LOCK, _PIPELINE as _SS_PIPELINE

        with _SS_LOCK:
            serving = str(_SS_PIPELINE.get("snapshot_id") or "")
    except Exception:
        serving = ""
    # keyed by the serving snapshot: a freshly committed Update Live Forecast never reuses the old t=0
    cache_key = f"{sewer_clogging}:{scenario}:{quantile}:{serving}"
    cached = _LIVE_SCENE_CACHE.get("payload")
    if (
        not force_refresh
        and cached is not None
        and _LIVE_SCENE_CACHE.get("key") == cache_key
        and (now - float(_LIVE_SCENE_CACHE.get("ts") or 0.0)) < LIVE_SCENE_TTL_S
    ):
        hit = dict(cached)
        meta = dict(hit.get("meta") or {})
        meta["cached"] = True
        meta["cache_age_s"] = round(now - float(_LIVE_SCENE_CACHE["ts"]), 2)
        hit["meta"] = meta
        return hit

    t0 = time.perf_counter()
    conditions = fetch_live_nyc_conditions(allow_network=allow_network)
    # 311 catch-basin clusters may raise sewer sensitivity only when raining
    sewer_eff = int(sewer_clogging)
    reports_311: dict[str, Any] = {"type": "FeatureCollection", "features": [], "n_reports": 0}
    try:
        from ingestion.nyc_311 import fetch_flood_311_reports, sewer_blockage_boost_from_311

        reports_311 = fetch_flood_311_reports(allow_network=allow_network)
        qpf_in = float(conditions.get("qpf_in_hr") or (float(conditions.get("qpf_mmhr") or 0.0) / 25.4))
        boost = sewer_blockage_boost_from_311(reports_311, rain_in_hr=qpf_in)
        sewer_eff = int(min(60, sewer_eff + boost))
    except Exception:
        pass

    # Cap Live at T+6h / 37 × 10-minute StormScope frames (physics-model crossover)
    from forecast.stormscope_nowcast import N_STEPS, STEP_MINUTES, generate_nowcast_frames, _resize2d

    ss = generate_nowcast_frames(conditions=conditions, grid_n=96)
    n_steps = int(ss.get("n_steps") or N_STEPS)
    # Build NYC 48×48 cascade from CONUS nowcast (crop + resize each lead)
    grid_n = 48
    lons = np.linspace(NYC_WEST, NYC_EAST, grid_n, dtype=np.float32)
    lats = np.linspace(NYC_SOUTH, NYC_NORTH, grid_n, dtype=np.float32)
    radar = np.zeros((n_steps, grid_n, grid_n), dtype=np.float32)
    precip = np.zeros((n_steps, grid_n, grid_n), dtype=np.float32)
    ss_lons = np.asarray(ss["lons"], dtype=np.float32)
    ss_lats = np.asarray(ss["lats"], dtype=np.float32)
    lon_m = (ss_lons >= NYC_WEST - 0.3) & (ss_lons <= NYC_EAST + 0.3)
    lat_m = (ss_lats >= NYC_SOUTH - 0.3) & (ss_lats <= NYC_NORTH + 0.3)
    for h in range(n_steps):
        r_full = np.asarray(ss["radar_dbz"][h], dtype=np.float32)
        p_full = np.asarray(ss["precip_mmhr"][h], dtype=np.float32)
        if lon_m.any() and lat_m.any():
            r_sub = r_full[np.ix_(lat_m, lon_m)]
            p_sub = p_full[np.ix_(lat_m, lon_m)]
        else:
            r_sub, p_sub = r_full, p_full
        radar[h] = _resize2d(r_sub, grid_n, grid_n)
        precip[h] = _resize2d(p_sub, grid_n, grid_n)
        # NYC dry gate: <15 dBZ → zero local precip/flood drivers (CONUS tiles still animate)
        if float(radar[h].max()) < 15.0:
            radar[h] = 0.0
            precip[h] = 0.0

    # Dry gate = what the StormScope anchor tile predicts over NYC (≥15 dBZ at any lead). The NWS "right now" QPF/PoP proxy
    # must NOT veto a StormScope forecast of rain arriving later in the window.
    dry_clear = bool(float(radar.max()) < 15.0)

    nowcast = {
        "engine": ss.get("engine"),
        "lons": lons.tolist(),
        "lats": lats.tolist(),
        "radar_dbz": radar,
        "precip_mmhr": precip,
        "peak_radar_dbz": float(radar.max()),
        "peak_hour": int(np.argmax(radar.max(axis=(1, 2))) * STEP_MINUTES / 60.0) if radar.size else 0,
        "peak_step": int(np.argmax(radar.max(axis=(1, 2)))) if radar.size else 0,
        "latency_ms": ss.get("latency_ms"),
        "demo_mode": False,
        "dry_clear": dry_clear,
        "grid_n": grid_n,
        "stress_test_label": None,
        "n_steps": n_steps,
        "step_minutes": STEP_MINUTES,
    }
    tide0 = float(conditions.get("observed_tide_m") or 0.55)
    # Observed CO-OPS tide held constant over the horizon: no invented storm-surge bump (no surge forecast source here).
    surge_series = [tide0] * n_steps
    cells = nowcast_to_flood_cells(
        nowcast, conditions, sewer_clogging=sewer_eff, max_cells=2400, surge_series=surge_series
    )
    if dry_clear:
        for c in cells:
            c["h_hourly"] = [0.0] * n_steps
            c["susceptibility_hourly"] = [0.0] * n_steps
            c["radar_dbz_hourly"] = [0.0] * n_steps
            c["radar_hourly"] = [0.0] * n_steps
            c["precip_mmhr_hourly"] = [0.0] * n_steps
            c["precip_hourly"] = [0.0] * n_steps

    rain = [round(float(np.mean(precip[h])), 3) for h in range(n_steps)]
    if dry_clear:
        rain = [0.0] * n_steps
    surge = [round(tide0, 3) for _ in range(n_steps)]
    peak_dbz = 0.0 if dry_clear else float(nowcast["peak_radar_dbz"])
    peak_h = 0 if dry_clear else int(nowcast.get("peak_step") or 0)

    # Asset compromise from cell depths near known critical pins
    assets = _live_assets_from_cells(cells)

    lead_minutes = list(ss.get("lead_minutes") or [i * STEP_MINUTES for i in range(n_steps)])
    live_status = {
        "mode": "live",
        "model_engine": "Earth-2 StormScope 3km_10min (GOES-MRMS) + NWS OKX/KNYC + NOAA CO-OPS",
        "nowcast_engine": nowcast.get("engine"),
        "nws_headline": conditions.get("nws_headline"),
        "live_weather_summary": conditions.get("live_weather_summary"),
        "observed_tide_m": round(tide0, 3),
        "peak_radar_dbz": peak_dbz,
        "peak_radar_hour": peak_h,
        "peak_step": peak_h,
        "demo_mode": False,
        "dry_clear": dry_clear,
        "stress_test_label": nowcast.get("stress_test_label"),
        "alerts": conditions.get("alerts") or [],
        "temp_c": conditions.get("temp_c"),
        "temp_f": round(float(conditions.get("temp_c") or 0) * 9 / 5 + 32, 1),
        "humidity_pct": conditions.get("humidity_pct"),
        "wind_mps": conditions.get("wind_mps"),
        "wind_dir_deg": conditions.get("wind_dir_deg"),
        # NYC rain rate = StormScope anchor-tile NYC mean at each 10-min lead (mm/hr); NWS now-cast kept separately.
        "qpf_mmhr": rain[0] if rain else 0.0,
        "qpf_in_hr": round(rain[0] / 25.4, 3) if rain else 0.0,
        "qpf_mmhr_hourly": rain,
        "qpf_in_hr_hourly": [round(v / 25.4, 3) for v in rain],
        "qpf_hourly": rain,
        "nws_qpf_mmhr": conditions.get("qpf_mmhr"),
        "nws_qpf_in_hr": conditions.get("qpf_in_hr"),
        "precip_source": "StormScope anchor tile (NYC 48×48 mean of Z–R precip, mm/hr)",
        "surge_hourly_m": surge,
        "short_forecast": conditions.get("short_forecast"),
        "fetch_ms": conditions.get("fetch_ms"),
        "nowcast_ms": nowcast.get("latency_ms"),
        "sewer_blockage_pct_effective": sewer_eff,
        "nowcast_tile_url": "/api/nowcast/tiles/{layer}/{step_minutes}/{z}/{x}/{y}.png",
        "nowcast_step_minutes": STEP_MINUTES,
        "nowcast_max_lead_minutes": 360,
        "nowcast_n_steps": n_steps,
        "lead_minutes": lead_minutes,
        "skill_window_hours": [0, 2],
        "valid_time_utc": ss.get("valid_time_utc"),
        "timeline_mode": "minutes_10",
    }

    payload: dict[str, Any] = {
        "config": {
            "hour": 0,
            "percentile": quantile,
            "scenario_id": scenario,
            "operational_mode": "live",
            "event_id": "live",
            "mode": "live",
            "step_minutes": STEP_MINUTES,
            "max_lead_minutes": 360,
        },
        "flood_overlay": {
            "bounds": {"west": NYC_WEST, "south": NYC_SOUTH, "east": NYC_EAST, "north": NYC_NORTH},
            "vmax_m": max((max(c["h_hourly"]) for c in cells), default=0.5),
            "percentile": quantile,
        },
        "flood_cells": cells,
        "assets": assets,
        "classified_assets": assets,
        "reports_311": reports_311,
        "hydrograph": {
            "hours": lead_minutes,
            "lead_minutes": lead_minutes,
            "rain_mmhr": rain,
            "surge_m": surge,
            "p50_depth": [
                round(float(np.mean([c["h_hourly"][h] for c in cells])) if cells else 0.0, 4)
                for h in range(n_steps)
            ],
            "source": "live_stormscope_10m",
        },
        "ensemble_hydrograph": {
            "hours": lead_minutes,
            "P50": [
                round(float(np.mean([c["h_hourly"][h] for c in cells])) if cells else 0.0, 4)
                for h in range(n_steps)
            ],
            "source": "live_stormscope_10m",
        },
        "earth2_forcing": {
            "hours": lead_minutes,
            "lead_minutes": lead_minutes,
            "rain_mm_hr": rain,
            "surge_m_navd88": surge,
            "source": live_status["model_engine"],
            "peak_rain_mm_hr": max(rain) if rain else 0.0,
            "peak_surge_m": max(surge) if surge else 0.0,
            "stormscope": True,
            "step_minutes": STEP_MINUTES,
        },
        "playback": {
            "hour_scales": [
                max(0.05, math.exp(-((h * STEP_MINUTES / 60.0 - 1.5) ** 2) / (2 * 2.0**2)))
                for h in range(n_steps)
            ],
            "bounds": {"west": NYC_WEST, "south": NYC_SOUTH, "east": NYC_EAST, "north": NYC_NORTH},
            "n_frames": n_steps,
            "step_minutes": STEP_MINUTES,
            "max_lead_minutes": 360,
        },
        "kpis": {
            "peak_depth_m": float(payload_vmax(cells)),
            "mode": "live",
        },
        "timeline": {"hours": lead_minutes, "lead_minutes": lead_minutes, "step_minutes": STEP_MINUTES},
        "live_status": live_status,
        "live_telemetry": {
            "assimilated": True,
            "mode": "live_stormscope",
            "rmse_badge": conditions.get("live_weather_summary"),
        },
        "meta": {
            "build_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "n_flood_cells": len(cells),
            "n_assets": len(assets),
            "cached": False,
            "mode": "live",
        },
    }
    payload["flood_overlay"]["vmax_m"] = payload["kpis"]["peak_depth_m"]

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _LIVE_SCENE_CACHE["ts"] = now
    _LIVE_SCENE_CACHE["key"] = cache_key
    _LIVE_SCENE_CACHE["payload"] = payload
    return payload


def payload_vmax(cells: list[dict[str, Any]]) -> float:
    if not cells:
        return 0.4
    return max(max(c.get("h_hourly") or [0.0]) for c in cells)


def _live_assets_from_cells(cells: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Synthesize critical asset markers with hourly depths sampled from nearest cells."""
    pins = [
        ("subway", "Carroll St Station", -73.989, 40.678),
        ("subway", "South Ferry", -74.014, 40.702),
        ("substation", "Gowanus Substation", -73.987, 40.674),
        ("hospital", "NYU Langone Brooklyn", -74.00, 40.655),
        ("floodnet", "FloodNet Red Hook", -74.015, 40.675),
        ("building", "Brookfield Place", -74.016, 40.713),
    ]
    assets: list[dict[str, Any]] = []
    for i, (typ, name, lon, lat) in enumerate(pins):
        nearest = min(cells, key=lambda c: (c["lon"] - lon) ** 2 + (c["lat"] - lat) ** 2) if cells else None
        hourly = list(nearest["h_hourly"]) if nearest else [0.0] * 37
        peak = max(hourly) if hourly else 0.0
        assets.append(
            {
                "id": f"live-{typ}-{i}",
                "type": typ,
                "name": name,
                "lon": lon,
                "lat": lat,
                "peak_depth_m": round(peak, 3),
                "depth_hourly": hourly,
                "status_at_peak": "compromised" if peak >= 0.5 else "warning" if peak >= 0.15 else "operational",
            }
        )
    return assets
