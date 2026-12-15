"""Deterministic FloodOps API fixtures for UI development.

Every payload is tagged ``data_class=development_fixture``. Values are schematic
UI scaffolding only — they are not Ida observations, StormScope forecasts,
HAZUS losses, or FloodNet measurements.
"""

from __future__ import annotations

import io
import math
from typing import Any

from api.dev_mode import FIXTURE_DATA_CLASS, FIXTURE_LABEL

HIST_N_STEPS = 145
LIVE_N_STEPS = 37
SNAPSHOT_ID = "dev-fixture-live"

# Schematic NYC anchors used only so the existing map/inspector/drawers have
# selectable geometry. These are not surveyed asset inventories.
_ASSETS: list[dict[str, Any]] = [
    {
        "id": "dev-hospital-bellevue",
        "name": "Bellevue Hospital (fixture)",
        "type": "hospital",
        "lon": -73.9754,
        "lat": 40.7394,
        "peak": 0.42,
        "borough": "MANHATTAN",
        "locator": "462 1st Ave (fixture locator)",
    },
    {
        "id": "dev-subway-hoyt",
        "name": "Hoyt–Schermerhorn (fixture)",
        "type": "subway",
        "lon": -73.9851,
        "lat": 40.6884,
        "peak": 0.28,
        "borough": "BROOKLYN",
        "locator": "Hoyt St (fixture locator)",
    },
    {
        "id": "dev-substation-gowanus",
        "name": "Gowanus Substation (fixture)",
        "type": "substation",
        "lon": -73.9896,
        "lat": 40.6752,
        "peak": 0.55,
        "borough": "BROOKLYN",
        "locator": "3rd Ave / Carroll St (fixture locator)",
    },
    {
        "id": "dev-road-fdr",
        "name": "FDR Drive segment (fixture)",
        "type": "road",
        "lon": -73.9738,
        "lat": 40.7102,
        "peak": 0.18,
        "borough": "MANHATTAN",
        "locator": "FDR Dr (fixture locator)",
        "path": [[-73.976, 40.706], [-73.974, 40.710], [-73.972, 40.715], [-73.971, 40.720]],
    },
]


def _tag(payload: dict[str, Any]) -> dict[str, Any]:
    out = dict(payload)
    out["data_class"] = FIXTURE_DATA_CLASS
    out["development_fixture"] = True
    out["fixture_label"] = FIXTURE_LABEL
    out["scientific_result"] = False
    return out


def _series(n: int, peak: float, peak_i: int) -> list[float]:
    vals: list[float] = []
    width = max(8.0, n / 8.0)
    for i in range(n):
        x = (i - peak_i) / width
        vals.append(round(max(0.0, peak * math.exp(-0.5 * x * x)), 4))
    return vals


def fixture_png(*, layer: str, step: int, live: bool) -> bytes:
    """Tiny labeled PNG so MapCanvas preload/decode can complete in UI-dev mode."""
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (96, 64), (8, 18, 32, 0))
    draw = ImageDraw.Draw(img)
    tone = (40, 140, 180, 90) if layer in {"goes_ir", "cloud"} else (30, 90, 170, 110)
    draw.ellipse((18 + (step % 12), 12, 78, 52), fill=tone)
    draw.rectangle((0, 0, 95, 63), outline=(180, 200, 220, 160))
    draw.text((4, 2), "DEV FIXTURE", fill=(230, 236, 244, 220))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def health_payload(*, frontend_built: bool) -> dict[str, Any]:
    return _tag(
        {
            "status": "ok",
            "mode": "ui-dev",
            "gpu": "CPU · UI development (GPU not required)",
            "dem_sha": "development-fixture",
            "dem_sha_ok": False,
            "frontend_built": frontend_built,
            "routing_backend": "unavailable_in_ui_dev",
            "cuopt_available": False,
            "message": FIXTURE_LABEL,
        }
    )


def config_payload() -> dict[str, Any]:
    return _tag(
        {
            "has_nvidia_api": False,
            "cosmos_transfer_model": None,
            "street_engine": "ui_dev_fixture",
            "ui_dev": True,
        }
    )


def nowcast_status() -> dict[str, Any]:
    return _tag(
        {
            "ok": True,
            "state": "ready",
            "progress_pct": 100,
            "snapshot_id": SNAPSHOT_ID,
            "running": False,
            "n_steps": LIVE_N_STEPS,
            "steps_ready": LIVE_N_STEPS,
            "engine": FIXTURE_LABEL,
            "error": None,
            "t0_utc": "2026-01-01T00:00:00Z",
            "t_minus_10m_utc": "2025-12-31T23:50:00Z",
            "observation_window": {
                "t0_utc": "2026-01-01T00:00:00Z",
                "t_minus_10m_utc": "2025-12-31T23:50:00Z",
                "upstream_latency_min": None,
            },
            "inference": {
                "real_model": False,
                "synthetic_fallback": True,
                "model_name": "ui-dev-fixture",
                "device": "cpu",
                "device_name": "UI development fixture",
                "n_steps": LIVE_N_STEPS,
                "coverage": "development fixture frames",
            },
            "stormscope": {"available": False, "reason": "UI development mode does not run StormScope"},
        }
    )


def weather_payload(*, mode: str, event_id: str, hour: int, step_minutes: int | None) -> dict[str, Any]:
    live = mode == "live" or event_id == "live"
    n = LIVE_N_STEPS if live else HIST_N_STEPS
    rain = _series(n, 18.0 if not live else 6.0, 84 if not live else 12)
    surge = _series(n, 0.9 if not live else 0.3, 90 if not live else 10)
    if step_minutes is not None:
        idx = max(0, min(n - 1, int(round(step_minutes / 10))))
    else:
        idx = max(0, min(n - 1, int(hour)))
    return _tag(
        {
            "ok": True,
            "mode": "live" if live else "historical",
            "event_id": "live" if live else event_id,
            "hour": hour,
            "header": FIXTURE_LABEL,
            "storm_date_label": "UI DEV FIXTURE",
            "temp_c": 22.0,
            "temp_f": 71.6,
            "short_forecast": FIXTURE_LABEL,
            "humidity_pct": 60,
            "wind_mps": 4.0,
            "wind_dir_deg": 180,
            "qpf_mmhr": rain[idx],
            "qpf_in_hr": round(rain[idx] / 25.4, 3),
            "qpf_hourly": rain,
            "qpf_mmhr_hourly": rain,
            "surge_hourly_m": surge,
            "observed_tide_m": surge[idx],
            "nws_headline": FIXTURE_LABEL,
            "dry_clear": False,
            "source": FIXTURE_DATA_CLASS,
            "obs_station": "development_fixture",
        }
    )


def reports_311() -> dict[str, Any]:
    features = [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [-73.989, 40.678]},
            "properties": {
                "id": "dev-311-1",
                "created_date": "2021-09-01T22:10:00-04:00",
                "address": "Fixture St (development data)",
                "descriptor": "Street Flooding (SJ)",
                "status": "Closed",
                "borough": "BROOKLYN",
                "is_catch_basin": False,
            },
        }
    ]
    return _tag(
        {
            "ok": True,
            "type": "FeatureCollection",
            "features": features,
            "n_reports": len(features),
            "n_catch_basin": 0,
            "source": FIXTURE_DATA_CLASS,
        }
    )


def _asset_rows(n_steps: int, live: bool) -> list[dict[str, Any]]:
    peak_i = 12 if live else 84
    rows = []
    for spec in _ASSETS:
        hourly = _series(n_steps, float(spec["peak"]), peak_i)
        peak = max(hourly)
        rows.append(
            {
                "id": spec["id"],
                "name": spec["name"],
                "type": spec["type"],
                "tier": "watch" if peak >= 0.15 else "clear",
                "depth_m": hourly[0],
                "peak_depth_m": peak,
                "lon": spec["lon"],
                "lat": spec["lat"],
                "depth_hourly": hourly,
                "hourly_depth_m": hourly,
                "status_at_peak": "fixture",
                "path": spec.get("path"),
                "borough_name": spec["borough"],
                "borough": spec["borough"],
                "locator": spec["locator"],
                "damage_usd": 0,
                "replacement_usd": 0,
                "damage_ratio": 0,
                "asset_threshold_m": 0.15,
            }
        )
    return rows


def scene_payload(
    *,
    event_id: str,
    scenario: str,
    quantile: str,
    sewer_clogging: int,
    hour: int,
    mode: str,
) -> dict[str, Any]:
    live = mode == "live" or event_id == "live"
    n = LIVE_N_STEPS if live else HIST_N_STEPS
    peak_i = 12 if live else 84
    rain = _series(n, 22.0 if quantile == "P90" else 16.0 if quantile == "P50" else 10.0, peak_i)
    surge = _series(n, 1.1, peak_i + 4)
    assets = _asset_rows(n, live)
    cells = [
        {
            "id": "dev-cell-gowanus",
            "lon": -73.990,
            "lat": 40.675,
            "basin": "gowanus",
            "h_hourly": _series(n, 0.35 + 0.04 * (sewer_clogging / 30.0), peak_i),
            "radar_dbz_hourly": _series(n, 35.0, peak_i),
            "precip_mmhr_hourly": rain,
        },
        {
            "id": "dev-cell-fidi",
            "lon": -74.011,
            "lat": 40.707,
            "basin": "lower_manhattan",
            "h_hourly": _series(n, 0.22, peak_i),
            "radar_dbz_hourly": _series(n, 28.0, peak_i),
            "precip_mmhr_hourly": rain,
        },
    ]
    overlay_uri = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    return _tag(
        {
            "config": {
                "hour": hour,
                "percentile": quantile,
                "scenario_id": scenario,
                "operational_mode": "predictive" if live else "historical",
                "event_id": "live" if live else event_id,
            },
            "loss": {
                "method": FIXTURE_LABEL,
                "evaluated_at": "development_fixture",
                "total_musd": 0.0,
                "total_by_step": [0.0] * n,
                "n_damaged_by_step": [0] * n,
                "sectors": {
                    "buildings": {"label": "Buildings", "musd": 0.0, "n_assets": 0, "n_damaged": 0},
                    "lifelines_transit": {"label": "Lifelines", "musd": 0.0, "n_assets": 3, "n_damaged": 0},
                    "arterial_roads": {"label": "Roads", "musd": 0.0, "n_assets": 1, "n_damaged": 0},
                },
                "basis": [FIXTURE_LABEL, "Loss totals are zeroed so fixture scenes cannot be read as HAZUS results."],
            },
            "flood_overlay": {
                "data_uri": overlay_uri,
                "bounds": {"west": -74.26, "south": 40.49, "east": -73.70, "north": 40.92},
                "maplibre_coordinates": [[-74.26, 40.92], [-73.70, 40.92], [-73.70, 40.49], [-74.26, 40.49]],
                "percentile": quantile,
                "hour": hour,
            },
            "flood_cells": cells,
            "assets": assets,
            "classified_assets": assets,
            "kpis": {
                "estimated_loss_million_usd": 0.0,
                "compromised_assets": 0,
                "note": FIXTURE_LABEL,
            },
            "timeline": {"hours": list(range(0, 25)), "active_hour": hour, "label": FIXTURE_LABEL},
            "hydrograph": {"rain_mmhr": rain, "surge_m": surge},
            "earth2_forcing": {
                "rain_mm_hr": {"P10": rain, "P50": rain, "P90": rain},
                "surge_m_navd88": surge,
                "source": FIXTURE_DATA_CLASS,
            },
            "live_status": {
                "mode": "live" if live else "historical",
                "model_engine": FIXTURE_LABEL,
                "nowcast_engine": FIXTURE_LABEL,
                "nws_headline": FIXTURE_LABEL,
                "live_weather_summary": FIXTURE_LABEL,
                "storm_date_label": "UI DEV FIXTURE",
                "demo_mode": True,
                "dry_clear": False,
                "qpf_mmhr": rain[min(len(rain) - 1, hour)],
                "qpf_hourly": rain,
                "nowcast_n_steps": LIVE_N_STEPS,
                "timeline_mode": "live" if live else "historical",
            },
            "reports_311": reports_311(),
            "sewer_clogging": {"blockage_pct": int(sewer_clogging), "mean_delta_m": 0.0},
            "dem_sha": "development-fixture",
            "building_footprints_3d": [
                {
                    "id": "dev-bldg-1",
                    "polygon": [
                        [-73.9902, 40.6750],
                        [-73.9898, 40.6750],
                        [-73.9898, 40.6754],
                        [-73.9902, 40.6754],
                        [-73.9902, 40.6750],
                    ],
                    "height_m": 18.0,
                    "depth_hourly": _series(n, 0.2, peak_i),
                    "neighborhood": "gowanus",
                }
            ],
            "meta": {
                "serve_ms": 1.0,
                "cached": False,
                "n_flood_cells": len(cells),
                "n_assets": len(assets),
                "mode": "live" if live else "historical",
                "ui_dev": True,
            },
        }
    )


def ensemble_payload(sewer_clogging: int) -> dict[str, Any]:
    hours = list(range(25))
    zeros = [0.0] * 25
    return _tag(
        {
            "event_id": "ida_2021",
            "hours": hours,
            "observed": {
                "rain_in_hr": zeros,
                "floodnet_max_depth_m": zeros,
                "floodnet_sensors": [],
                "reports_311_per_hour": [0] * 25,
                "reports_311_total": 0,
            },
            "envelope": {
                "rain_in_hr": {"lo": zeros, "p50": zeros, "hi": zeros},
                "depth_max_sensor_m": {"lo": zeros, "p50": zeros, "hi": zeros},
            },
            "members": [],
            "notes": [
                FIXTURE_LABEL,
                f"UI development mode does not compute Ida ensemble verification (sewer={sewer_clogging}).",
                "Switch to full integration to load observed FloodNet / 311 / MRMS verification.",
            ],
        }
    )


def zero_shot_unavailable() -> dict[str, Any]:
    return _tag(
        {
            "error": "Zero-shot Ida audit is a scientific artifact. UI development mode does not invent validation scores.",
            "generated_utc": None,
            "provenance": {"mode": "ui-dev"},
            "headline": {},
        }
    )


def block_payload(lon: float, lat: float, hour: int) -> dict[str, Any]:
    return _tag(
        {
            "lon": lon,
            "lat": lat,
            "hour": hour,
            "location_name": "UI development fixture block",
            "neighborhood": "gowanus",
            "buildings": [],
            "n_buildings": 0,
            "source": FIXTURE_DATA_CLASS,
            "water_level_m": 0.0,
            "street_names": ["Fixture Street"],
            "telemetry": {"water_depth_m": 0.0, "status": FIXTURE_LABEL},
        }
    )


def routing_unavailable() -> dict[str, Any]:
    return _tag(
        {
            "ok": False,
            "error": "cuOpt / flood-aware routing is not available in UI development mode.",
            "solver_backend": "unavailable_in_ui_dev",
            "routes": [],
            "unreachable": [],
        }
    )


def cosmos_unavailable() -> dict[str, Any]:
    return _tag(
        {
            "ok": False,
            "error": "Cosmos VLM inference is not available in UI development mode.",
            "model_badge": FIXTURE_LABEL,
            "inference": {"real_model": False, "device": "cpu"},
            "detections": [],
        }
    )


def interventions_unavailable() -> dict[str, Any]:
    return _tag(
        {
            "ok": False,
            "error": "Intervention simulation requires the digital-twin scientific stack.",
            "run_id": "ui-dev",
            "mode": "unavailable",
        }
    )


def agent_payload(message: str, mode: str, event_id: str, quantile: str, sewer: int, step_idx: int) -> dict[str, Any]:
    return _tag(
        {
            "answer": (
                f"{FIXTURE_LABEL}. Copilot UI is interactive, but this answer is not grounded in a live "
                f"FloodOps scene. Question received: {message[:240]}"
            ),
            "takeaways": [
                "UI development fixtures keep drawers, inspector, and Copilot clickable.",
                "Switch FLOODOPS_UI_DEV off to ground Copilot answers in the scientific scene.",
            ],
            "citations": [
                {
                    "id": "fixture-mode",
                    "label": "Runtime mode",
                    "value": "ui-dev",
                    "source": FIXTURE_DATA_CLASS,
                }
            ],
            "recommended_actions": [
                {"id": "open-triage", "type": "open_validation", "label": "Open Validate (fixture status)"},
            ],
            "intent": "ui_dev_fixture",
            "engine": "ui-dev-fixture",
            "engine_note": FIXTURE_LABEL,
            "context": {
                "scenario_label": f"{mode} · {event_id} · {quantile}",
                "mode": mode,
                "step_idx": step_idx,
                "quantile": quantile,
                "sewer_blockage": sewer,
            },
            "latency_ms": 1.0,
        }
    )


def street_unavailable(kind: str) -> dict[str, Any]:
    png = fixture_png(layer="cloud", step=0, live=False)
    import base64

    return _tag(
        {
            "ok": False,
            "error": f"{kind} is not available in UI development mode.",
            "source": FIXTURE_DATA_CLASS,
            "image_png_b64": base64.b64encode(png).decode("ascii"),
            "model_badge": FIXTURE_LABEL,
        }
    )
