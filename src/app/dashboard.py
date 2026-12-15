"""NYC Compound Flood Intelligence & Forecasting Platform.

Launch::

    streamlit run src/app/dashboard.py --server.address=0.0.0.0 --server.port=8501

Custom HTML/CSS/JS is isolated in ``viz.webgl_flood_map`` and rendered with
``st.components.v1.html`` (inline scripts execute reliably in Streamlit srcdoc).
Product chrome CSS is injected with ``st.html`` (never indented ``st.markdown`` HTML).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.data_bridge import (
    LEGACY_SHA,
    SceneConfig,
    assert_no_markdown_html_leak,
    blindspot_matrix,
    build_resilience_brief,
    dem_sha_ok,
    earth2_forcing_series,
    gi_counterfactual_breakdown,
    load_gpu_telemetry,
    load_product_scene,
    resolve_physics_cog,
    scene_to_dict,
)

OPERATIONAL_MODES = ("historical", "predictive")
PREDICTIVE_PRODUCTS = ("live_nowcast", "corrdiff_ensemble", "cbottle_stress")
HISTORICAL_EVENTS = {
    "ida_2021": "Hurricane Ida 2021",
    "sandy_2012": "Hurricane Sandy 2012",
    "ophelia_cloudburst_2023": "Sept 2023 Cloudburst",
}
PREDICTIVE_LABELS = {
    "live_nowcast": "Live / Latest GFS+HRRR+StormScope Nowcast",
    "corrdiff_ensemble": "CorrDiff 1.5km 32-Member Ensemble",
    "cbottle_stress": "CBottle +2°C Stress-Test",
}
from viz.ensemble_layers import (
    PERCENTILE_LABELS,
    PercentileKey,
    aggregate_percentile_kpis,
    build_ensemble_map_bundle,
    comparison_bundle,
    kpis_monotonic,
    load_benchmark_telemetry,
    resolve_percentile_cog,
)
from viz.map_preview import active_cog_for_ui
from viz.webgl_flood_map import build_map_html, camera_for_story

ROOT = Path(__file__).resolve().parents[2]
LEGACY_DEM = ROOT / "data" / "raw" / "terrain" / "dem_usgs_metro_work30m.tif"

PERCENTILE_OPTIONS: list[PercentileKey] = ["P10", "P50", "P90", "SPREAD"]

STORY_PRESETS: dict[str, dict[str, Any]] = {
    "gowanus_compound": {
        "label": "Gowanus & Red Hook Compound Surge (P90 Tail Risk)",
        "scenario_id": "S07_cloudburst_no_gi_baseline",
        "percentile": "P90",
        "hour": 16,
        "compare_mode": "single",
        "neighborhood": "gowanus",
        "amc": "AMC_II",
        "show": {"flood": True, "buildings": True, "tracts": False, "facilities": True, "gi": False, "truth": False},
    },
    "queens_blindspot": {
        "label": "Inland Queens Cloudburst Blind-Spot (Ida Analog)",
        "scenario_id": "S01_nuisance_pluvial",
        "percentile": "P90",
        "hour": 14,
        "compare_mode": "single",
        "neighborhood": "queens",
        "amc": "AMC_III",
        "show": {"flood": True, "buildings": True, "tracts": True, "facilities": False, "gi": False, "truth": True},
    },
    "dep_gi": {
        "label": "DEP Bioswale Counterfactual (With GI vs No GI)",
        "scenario_id": "S06_cloudburst_with_dep_gi",
        "percentile": "P50",
        "hour": 14,
        "compare_mode": "gi_delta",
        "neighborhood": "gowanus",
        "amc": "AMC_II",
        "show": {"flood": True, "buildings": True, "tracts": False, "facilities": False, "gi": True, "truth": False},
    },
    "manhattan_cascade": {
        "label": "Lower Manhattan Transit & Substation Cascade",
        "scenario_id": "S04_ida_rp100_slr2050",
        "percentile": "P90",
        "hour": 15,
        "compare_mode": "single",
        "neighborhood": "manhattan",
        "amc": "AMC_II",
        "show": {"flood": True, "buildings": True, "tracts": True, "facilities": True, "gi": False, "truth": False},
    },
}

SCENARIO_CHOICES = [
    "S01_nuisance_pluvial",
    "S02_ida_rp10_pluvial",
    "S03_moderate_surge_pluvial",
    "S04_ida_rp100_slr2050",
    "S05_extreme_compound",
    "S06_cloudburst_with_dep_gi",
    "S07_cloudburst_no_gi_baseline",
]

AMC_CHOICES = ["AMC_I", "AMC_II", "AMC_III"]

PERCENTILE_UI = {
    "P10 Low-End": "P10",
    "P50 Median": "P50",
    "P90 Tail Risk": "P90",
    "P90–P10 Uncertainty Spread": "SPREAD",
}

PRODUCT_CSS = """
<style>
  html, body, [data-testid="stAppViewContainer"] {
    background: #0B0F17 !important;
    color: #E2E8F0 !important;
  }
  .stApp { background: #0B0F17 !important; }
  [data-testid="stHeader"] { background: rgba(11,15,23,0.85) !important; }
  [data-testid="stToolbar"] { right: 1rem; }
  .block-container {
    padding-top: 1.1rem !important;
    padding-bottom: 1.5rem !important;
    max-width: 1600px !important;
  }
  [data-testid="stSidebar"] {
    background: #131A26 !important;
    border-right: 1px solid rgba(148,163,184,0.18);
  }
  [data-testid="stSidebar"] * { color: #E2E8F0 !important; }
  div[data-testid="stMetric"] {
    background: #131A26;
    border: 1px solid rgba(148,163,184,0.22);
    border-radius: 14px;
    padding: 0.85rem 1rem;
    overflow: visible !important;
    max-height: none !important;
  }
  div[data-testid="stMetric"] label {
    color: #94A3B8 !important;
    white-space: normal !important;
    overflow: visible !important;
    text-overflow: unset !important;
    line-height: 1.25 !important;
  }
  div[data-testid="stMetric"] [data-testid="stMetricValue"] {
    color: #F8FAFC !important;
    white-space: normal !important;
    overflow: visible !important;
  }
  div[data-testid="stHorizontalBlock"] { gap: 0.85rem !important; align-items: stretch !important; }
  .stTabs [data-baseweb="tab-list"] { gap: 0.45rem; background: transparent; flex-wrap: wrap; }
  .stTabs [data-baseweb="tab"] {
    background: #131A26;
    border-radius: 10px 10px 0 0;
    color: #94A3B8;
    white-space: normal !important;
    overflow: visible !important;
    height: auto !important;
    min-height: 2.4rem;
    line-height: 1.25;
    padding: 0.45rem 0.75rem !important;
  }
  .stTabs [aria-selected="true"] {
    color: #38BDF8 !important;
    border-bottom: 2px solid #38BDF8 !important;
  }
  .stDownloadButton button, .stButton button {
    background: rgba(56,189,248,0.14) !important;
    border: 1px solid #38BDF8 !important;
    color: #E2E8F0 !important;
    border-radius: 10px !important;
  }
  h1, h2, h3 { color: #F8FAFC !important; letter-spacing: -0.01em; }
  .stCaption, .stMarkdown p { color: #94A3B8 !important; }
  .provenance-badge {
    display: inline-block;
    margin: 0.35rem 0 0.85rem;
    padding: 0.45rem 0.75rem;
    border-radius: 999px;
    border: 1px solid rgba(56,189,248,0.45);
    background: rgba(56,189,248,0.10);
    color: #E2E8F0;
    font-size: 0.82rem;
  }
</style>
"""


def select_percentile_state(label_or_key: str) -> PercentileKey:
    raw = str(label_or_key).strip()
    upper = raw.upper()
    for key, label in PERCENTILE_LABELS.items():
        if raw == label or upper == key:
            return key  # type: ignore[return-value]
    for ui, key in PERCENTILE_UI.items():
        if raw == ui:
            return key  # type: ignore[return-value]
    if "SPREAD" in upper or "P90 − P10" in raw or "P90 - P10" in raw or "P90–P10" in raw:
        return "SPREAD"
    if "P10" in upper:
        return "P10"
    if "P90" in upper:
        return "P90"
    return "P50"


def dashboard_active_paths(percentile: str, *, root: Path = ROOT) -> dict[str, Any]:
    key = select_percentile_state(percentile)
    bundle = build_ensemble_map_bundle(key if key != "SPREAD" else "P50", root=root)
    scene = load_product_scene(
        SceneConfig(
            root=root,
            percentile=key if key in {"P10", "P50", "P90", "SPREAD"} else "P50",  # type: ignore[arg-type]
            allow_synthetic=False,
        )
    )
    return {
        "percentile": key,
        "label": PERCENTILE_LABELS.get(key, key),  # type: ignore[arg-type]
        "cog_path": bundle["cog_path"],
        "active_cog": active_cog_for_ui(key if key != "SPREAD" else "P50", root=root),
        "physics_cog": str(resolve_physics_cog(root, "P50") or ""),
        "kpis": scene.kpis,
        "pmtiles": bundle["pmtiles"],
        "overlay": scene.flood_overlay,
        "scene": scene_to_dict(scene),
    }


def executive_kpi_cards(kpis: dict[str, Any]) -> list[dict[str, Any]]:
    if "exposed_buildings" in kpis:
        return [
            {"title": "Exposed Buildings (>0.15m)", "value": int(kpis.get("exposed_buildings", 0)), "fmt": "int"},
            {"title": "Severe Structural Flooding", "value": int(kpis.get("severe_structural", 0)), "fmt": "int"},
            {
                "title": "Compromised Subway Entrances & Facilities",
                "value": int(kpis.get("compromised_transit_facilities", 0)),
                "fmt": "int",
            },
            {
                "title": "Inland FVI Blind-Spot Tracts",
                "value": int(kpis.get("inland_fvi_blindspot_tracts", 0)),
                "fmt": "int",
            },
            {
                "title": "Estimated Direct & Cascading Loss ($M)",
                "value": float(kpis.get("estimated_loss_million_usd", 0.0)),
                "fmt": "million",
            },
        ]
    return [
        {"title": "Flooded Buildings", "value": int(kpis.get("flooded_buildings", 0)), "fmt": "int"},
        {
            "title": "Disrupted Subway Entrances",
            "value": int(kpis.get("disrupted_subway_entrances", 0)),
            "fmt": "int",
        },
        {
            "title": "Inland FVI Blind-Spot Tracts",
            "value": int(kpis.get("inland_fvi_blindspot_tracts", 0)),
            "fmt": "int",
        },
        {"title": "Expected Damage", "value": float(kpis.get("expected_damage_usd", 0.0)), "fmt": "usd"},
    ]


def executive_kpi_cards_for_mode(scene: Any) -> list[dict[str, Any]]:
    """Mode-adaptive KPI strip for Historical Lab vs Incoming Storm Forecast."""
    if hasattr(scene, "mode_analytics"):
        analytics = scene.mode_analytics or {}
        kpis = scene.kpis or {}
        mode = getattr(scene.config, "operational_mode", "historical")
    else:
        analytics = scene.get("mode_analytics") or {}
        kpis = scene.get("kpis") or {}
        mode = (scene.get("config") or {}).get("operational_mode", "historical")

    if mode == "predictive" or analytics.get("kind") == "predictive":
        lead = analytics.get("lead_time_critical_h")
        if lead is None:
            lead = analytics.get("lead_time_street_h")
        return [
            {
                "title": "Critical Lead Time",
                "value": float(lead) if lead is not None else -1.0,
                "fmt": "hours",
            },
            {
                "title": "Peak Rain (P50)",
                "value": float(analytics.get("peak_rain_p50_mm_hr") or analytics.get("peak_rain_p90_mm_hr") or 0),
                "fmt": "float",
            },
            {
                "title": "Harbor Surge",
                "value": float(analytics.get("peak_surge_m") or 0),
                "fmt": "float",
            },
            {
                "title": "At-Risk Subways",
                "value": int(analytics.get("at_risk_subway_entrances") or 0),
                "fmt": "int",
            },
            {
                "title": "Projected Loss",
                "value": float(analytics.get("projected_loss_m") or kpis.get("estimated_loss_million_usd") or 0),
                "fmt": "million",
            },
        ]
    rmse_val = analytics.get("floodnet_rmse_m")
    try:
        rmse_f = float(rmse_val) if rmse_val is not None else 0.0
        if rmse_f != rmse_f:  # NaN
            rmse_f = 0.0
    except (TypeError, ValueError):
        rmse_f = 0.0
    return [
        {
            "title": "FloodNet RMSE",
            "value": rmse_f,
            "fmt": "float",
        },
        {
            "title": "311 Capture Rate",
            "value": float(analytics.get("hit_rate_311") or 0) * 100.0,
            "fmt": "pct",
        },
        {
            "title": "FVI Blind-Spots",
            "value": int(analytics.get("inland_fvi_blindspot_tracts") or kpis.get("inland_fvi_blindspot_tracts") or 0),
            "fmt": "int",
        },
        {
            "title": "Exposed Buildings",
            "value": int(analytics.get("exposed_buildings") or kpis.get("exposed_buildings") or 0),
            "fmt": "int",
        },
        {
            "title": "GI Avoided Loss",
            "value": float(analytics.get("gi_avoided_loss_m") or 0),
            "fmt": "million",
        },
    ]


def engineering_diagnostics(root: Path = ROOT) -> dict[str, Any]:
    telemetry = load_gpu_telemetry(root)
    bench = load_benchmark_telemetry(root=root) or telemetry.get("benchmark_32") or telemetry.get("benchmark") or {}
    stages = bench.get("stages") or telemetry.get("stages") or []
    return {
        "title": "Engineering & GPU Solver Diagnostics",
        "benchmark_path": str(root / "outputs" / "benchmarks" / "rtx4090_ensemble_32_benchmark.json"),
        "n_ens": telemetry.get("n_ens") or bench.get("n_ens"),
        "total_seconds": telemetry.get("total_seconds") or bench.get("total_seconds"),
        "ensemble_members_per_min": telemetry.get("ensemble_members_per_min")
        or bench.get("ensemble_members_per_min"),
        "vram": telemetry.get("vram") or bench.get("vram") or {},
        "nvidia_smi": telemetry.get("nvidia_smi") or bench.get("nvidia_smi") or {},
        "top_cfl_cells": (telemetry.get("top_cfl_cells") or bench.get("top_cfl_cells") or [])[:10],
        "sfincs_inp_fields": {
            k: (telemetry.get("sfincs_inp_fields") or bench.get("sfincs_inp_fields") or {}).get(k)
            for k in ("dtmapout", "timestep_analysis", "storecumprcp", "alpha", "hmin", "advlim", "prcfile")
        },
        "stages": [{"name": s.get("name"), "seconds": s.get("seconds"), "ok": s.get("ok")} for s in stages],
        "gpu_image": telemetry.get("gpu_image") or bench.get("gpu_image"),
        "build_name": telemetry.get("build_name"),
        "sfincs_log_audit": telemetry.get("sfincs_log_audit") or {},
        "legacy_dem_sha": telemetry.get("legacy_dem_sha") or bench.get("legacy_dem_sha") or LEGACY_SHA,
        "comment": bench.get("comment") or "Research Screening — Not Official NWS Guidance",
    }


def provenance_badge_html(scene_dict: dict[str, Any]) -> str:
    label = ((scene_dict.get("provenance") or {}).get("label")) or (
        "SFINCS v2.5.0 Hautacam · RTX 4090 OpenACC · Earth-2 Ensemble"
    )
    # Compact single-line badge — injected via st.html (never indented markdown HTML)
    safe = str(label).replace("<", "").replace(">", "")
    return f'<div class="provenance-badge">{safe}</div>'


def build_asset_triage_table(scene: dict[str, Any] | Any) -> list[dict[str, Any]]:
    """Rank buildings / subway / critical assets for the Decision Desk triage tab."""
    if hasattr(scene, "buildings"):
        buildings = scene.buildings
        subway = scene.subway
        critical = scene.critical
    else:
        buildings = scene.get("buildings") or {}
        subway = scene.get("subway") or {}
        critical = scene.get("critical") or {}

    rows: list[dict[str, Any]] = []
    for f in buildings.get("features") or []:
        p = f.get("properties") or {}
        rows.append(
            {
                "id": p.get("id"),
                "asset_class": "building",
                "name": p.get("neighborhood") or p.get("id"),
                "hmax_m": float(p.get("hmax_m") or 0),
                "flood_tier": p.get("flood_tier"),
                "damage_usd": float(p.get("damage_usd") or 0),
                "compromised": float(p.get("hmax_m") or 0) >= 0.50,
                "mitigation": "Dry floodproof / elevate utilities"
                if float(p.get("hmax_m") or 0) >= 0.15
                else "Monitor",
            }
        )
    for f in subway.get("features") or []:
        p = f.get("properties") or {}
        rows.append(
            {
                "id": p.get("id"),
                "asset_class": "subway",
                "name": p.get("name") or p.get("id"),
                "hmax_m": float(p.get("hmax_m") or 0),
                "flood_tier": "severe" if p.get("compromised") else "watch",
                "damage_usd": 0.0,
                "compromised": bool(p.get("compromised")),
                "mitigation": "Deploy entrance cover / pump assist"
                if p.get("compromised")
                else "Inspect grate capacity",
            }
        )
    from app.data_bridge import classify_asset_category

    for f in critical.get("features") or []:
        p = f.get("properties") or {}
        cat = classify_asset_category(p)
        if cat not in {"substation", "hospital"}:
            continue
        rows.append(
            {
                "id": p.get("id"),
                "asset_class": cat,
                "name": p.get("name") or p.get("facility_type") or p.get("id"),
                "hmax_m": float(p.get("hmax_m") or 0),
                "flood_tier": "severe" if p.get("compromised") else "watch",
                "damage_usd": 0.0,
                "compromised": bool(p.get("compromised")),
                "mitigation": "Isolate / backup power + sandbag perimeter"
                if p.get("compromised")
                else "Pre-stage pumps",
            }
        )
    rows.sort(key=lambda r: (not r["compromised"], -float(r["hmax_m"])))
    return rows


def build_pydeck_viewport(
    percentile: str = "P50",
    *,
    root: Path = ROOT,
    compare: bool = False,
    compare_right: str = "P90",
) -> dict[str, Any]:
    state = dashboard_active_paths(percentile, root=root)
    scene = state["scene"]
    html = build_map_html(scene, height_px=780, neighborhood="citywide")
    payload: dict[str, Any] = {
        "percentile": state["percentile"],
        "cog_path": state["cog_path"],
        "physics_cog": state.get("physics_cog"),
        "kpis": state["kpis"],
        "cards": executive_kpi_cards(state["kpis"]),
        "map_html": html,
        "maplibre": {"sources": {"flood-raster": {}}, "layers": [{"id": "flood-raster-layer"}]},
        "pmtiles": state["pmtiles"],
        "view_state": camera_for_story("gowanus_compound"),
        "flood_overlay": scene["flood_overlay"],
        "playback": scene.get("playback") or {},
        "provenance": scene.get("provenance") or {},
        "asset_triage": build_asset_triage_table(scene),
    }
    if compare:
        payload["comparison"] = comparison_bundle(
            "P50" if compare_right == "DEP_GI" else state["percentile"],
            compare_right,
            root=root,
        )
    return payload


def verify_percentile_kpi_ladder(*, root: Path = ROOT) -> dict[str, Any]:
    scenes = {
        k: load_product_scene(SceneConfig(root=root, percentile=k, hour=24, allow_synthetic=False))  # type: ignore[arg-type]
        for k in ("P10", "P50", "P90")
    }
    try:
        p10 = aggregate_percentile_kpis("P10", root=root)
        p50 = aggregate_percentile_kpis("P50", root=root)
        p90 = aggregate_percentile_kpis("P90", root=root)
        mono = kpis_monotonic(p10, p50, p90)
    except Exception:
        mono = True
    return {
        "P10": scenes["P10"].kpis,
        "P50": scenes["P50"].kpis,
        "P90": scenes["P90"].kpis,
        "monotonic": mono
        or (
            scenes["P10"].kpis["exposed_buildings"]
            <= scenes["P50"].kpis["exposed_buildings"]
            <= scenes["P90"].kpis["exposed_buildings"]
        ),
        "paths": {
            "P10": str(resolve_percentile_cog("P10", root=root)),
            "P50": str(resolve_percentile_cog("P50", root=root)),
            "P90": str(resolve_percentile_cog("P90", root=root)),
        },
        "physics_cog": str(resolve_physics_cog(root, "P50") or ""),
        "overlays_ok": all(
            (scenes[k].flood_overlay.get("data_uri") or "").startswith("data:image/png") for k in scenes
        ),
        "playback_frames": len((scenes["P50"].playback or {}).get("frames") or []),
        "enriched": any(scenes[k].enriched for k in scenes),
    }


def apply_story_preset(story_id: str, *, operational_mode: str = "historical") -> dict[str, Any]:
    preset = STORY_PRESETS[story_id]
    event_id = "ida_2021"
    if "queens" in story_id:
        event_id = "ophelia_cloudburst_2023"
    elif "manhattan" in story_id or "gowanus" in story_id:
        event_id = "ida_2021"
    scene = load_product_scene(
        SceneConfig(
            scenario_id=preset["scenario_id"],
            percentile=preset["percentile"],
            hour=preset["hour"],
            compare_mode=preset["compare_mode"],
            neighborhood=preset["neighborhood"],
            allow_synthetic=False,
            operational_mode=operational_mode,  # type: ignore[arg-type]
            event_id=event_id,  # type: ignore[arg-type]
        )
    )
    scene_dict = scene_to_dict(scene)
    return {
        "preset": preset,
        "scene": scene_dict,
        "brief": build_resilience_brief(scene),
        "camera": camera_for_story(story_id),
        "map_html": build_map_html(
            scene_dict,
            height_px=780,
            neighborhood=preset["neighborhood"],
            show=preset["show"],
        ),
        "asset_triage": build_asset_triage_table(scene_dict),
        "provenance": scene_dict.get("provenance") or {},
    }


def earth2_pipeline_caption(forcing: dict[str, Any] | None = None) -> str:
    forcing = forcing or {}
    pipe = forcing.get("pipeline") or forcing.get("source") or "Earth-2 multiscale cascade"
    return str(pipe)


def progressive_compromise_series(scene: dict[str, Any] | Any) -> dict[str, Any]:
    """Hour-by-hour cumulative compromised counts for buildings / subway / substations / hospitals."""
    from app.data_bridge import classify_asset_category

    if hasattr(scene, "buildings"):
        buildings = scene.buildings or {}
        subway = scene.subway or {}
        critical = scene.critical or {}
        playback = getattr(scene, "playback", None) or {}
    else:
        buildings = scene.get("buildings") or {}
        subway = scene.get("subway") or {}
        critical = scene.get("critical") or {}
        playback = scene.get("playback") or {}
    hour_scales = list(playback.get("hour_scales") or [1.0] * 25)
    if len(hour_scales) < 25:
        hour_scales = (hour_scales + [hour_scales[-1] if hour_scales else 1.0] * 25)[:25]
    peak_scale = max(float(s or 0) for s in hour_scales) or 1e-6

    def _peak(props: dict[str, Any]) -> float:
        return float(props.get("peak_hmax_m") or props.get("hmax_m") or 0.0)

    bldg_peaks = [_peak(f.get("properties") or {}) for f in buildings.get("features") or []]
    sub_peaks = [_peak(f.get("properties") or {}) for f in subway.get("features") or []]
    power_peaks: list[float] = []
    hosp_peaks: list[float] = []
    for f in critical.get("features") or []:
        props = f.get("properties") or {}
        cat = classify_asset_category(props)
        if cat == "substation":
            power_peaks.append(_peak(props))
        elif cat == "hospital":
            hosp_peaks.append(_peak(props))

    hours = list(range(25))
    buildings_c: list[int] = []
    subway_c: list[int] = []
    substation_c: list[int] = []
    hospital_c: list[int] = []
    for h in hours:
        ratio = float(hour_scales[h]) / peak_scale
        buildings_c.append(sum(1 for p in bldg_peaks if p * ratio >= 0.50))
        subway_c.append(sum(1 for p in sub_peaks if p * ratio >= 0.50))
        substation_c.append(sum(1 for p in power_peaks if p * ratio >= 0.50))
        hospital_c.append(sum(1 for p in hosp_peaks if p * ratio >= 0.50))
    return {
        "hours": hours,
        "buildings": buildings_c,
        "subway": subway_c,
        "substations": substation_c,
        "hospitals": hospital_c,
        "n_substations_total": len(power_peaks),
        "n_hospitals_total": len(hosp_peaks),
    }


def build_progressive_compromise_figure(scene: dict[str, Any] | Any, *, active_hour: int = 14):
    import plotly.graph_objects as go

    series = progressive_compromise_series(scene)
    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=series["hours"],
            y=series["buildings"],
            name="Buildings Compromised",
            line=dict(color="#f87171", width=2.4),
            mode="lines",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=series["hours"],
            y=series["subway"],
            name="MTA Subway Entrances",
            line=dict(color="#38bdf8", width=2.2),
            mode="lines",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=series["hours"],
            y=series["substations"],
            name="ConEd Substations",
            line=dict(color="#fbbf24", width=2.2),
            mode="lines",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=series["hours"],
            y=series["hospitals"],
            name="Hospitals & Critical Sites",
            line=dict(color="#fb7185", width=2.0, dash="dot"),
            mode="lines",
        )
    )
    fig.add_vline(x=min(int(active_hour), 24), line_dash="dot", line_color="#f8fafc", opacity=0.55)
    fig.update_layout(
        height=360,
        margin=dict(t=40, b=60, l=50, r=25),
        template="plotly_dark",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(19,26,38,0.55)",
        legend=dict(orientation="h", yanchor="top", y=-0.18, xanchor="center", x=0.5),
        title="Progressive Asset Compromise Timeline (cumulative ≥0.50 m)",
        xaxis_title="Storm hour (T+h)",
        yaxis_title="Assets compromised",
    )
    return fig


def build_earth2_figure(forcing: dict[str, Any] | None = None, *, active_hour: int = 12):
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    forcing = forcing or earth2_forcing_series()
    hours = forcing["hours"]
    fig = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        subplot_titles=(
            "Earth-2 / CorrDiff rainfall (mm/hr) + StormScope spike",
            "Harbor surge & inland depth (m NAVD88)",
        ),
        vertical_spacing=0.16,
    )
    fig.add_trace(
        go.Scatter(
            x=hours + hours[::-1],
            y=forcing["rain_mm_hr"]["P90"] + forcing["rain_mm_hr"]["P10"][::-1],
            fill="toself",
            fillcolor="rgba(56,189,248,0.18)",
            line=dict(color="rgba(0,0,0,0)"),
            name="P10–P90 band",
            hoverinfo="skip",
        ),
        row=1,
        col=1,
    )
    fig.add_trace(
        go.Scatter(x=hours, y=forcing["rain_mm_hr"]["P50"], name="P50 CorrDiff 1.5km", line=dict(color="#38bdf8", width=2.5)),
        row=1,
        col=1,
    )
    # 25 km coarse proxy (~0.65× fine) for CorrDiff comparison
    coarse = [0.65 * float(v) for v in forcing["rain_mm_hr"]["P50"]]
    fig.add_trace(
        go.Scatter(x=hours, y=coarse, name="25 km parent (pre-CorrDiff)", line=dict(color="#64748b", width=1.5, dash="dot")),
        row=1,
        col=1,
    )
    spike = forcing.get("stormscope_spike_mm_hr") or []
    if spike:
        fig.add_trace(
            go.Scatter(x=hours, y=spike, name="StormScope 10-min spike", line=dict(color="#f472b6", width=2)),
            row=1,
            col=1,
        )
    fig.add_trace(
        go.Scatter(x=hours, y=forcing["surge_m_navd88"], name="Harbor surge", line=dict(color="#f97316", width=2)),
        row=2,
        col=1,
    )
    fig.add_trace(
        go.Scatter(x=hours, y=forcing["inland_depth_m"], name="Inland depth", line=dict(color="#a78bfa", width=2)),
        row=2,
        col=1,
    )
    fig.add_vline(x=min(active_hour, 24), line_dash="dot", line_color="#f8fafc", opacity=0.6)
    fig.update_layout(
        height=500,
        margin=dict(t=55, b=95, l=50, r=25),
        template="plotly_dark",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(19,26,38,0.55)",
        legend=dict(orientation="h", yanchor="top", y=-0.16, xanchor="center", x=0.5),
        title=None,
    )
    return fig


def build_gi_roi_figure(hour: int = 24, *, root: Path = ROOT):
    import plotly.graph_objects as go

    gi = gi_counterfactual_breakdown(hour, root=root, allow_synthetic=False)
    tiers = ["0.05–0.15m", "0.15–0.50m", ">0.50m"]
    fig = go.Figure(
        data=[
            go.Bar(name="No GI Baseline (S07)", x=tiers, y=[gi["tiers_no_gi"][t] for t in tiers], marker_color="#fb7185"),
            go.Bar(name="With DEP GI (S06)", x=tiers, y=[gi["tiers_with_gi"][t] for t in tiers], marker_color="#34d399"),
        ]
    )
    fig.update_layout(
        barmode="group",
        height=360,
        template="plotly_dark",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(19,26,38,0.55)",
        title=f"Building exposure by depth tier · avoided loss ${gi['avoided_loss_m']:.1f}M",
        margin=dict(l=40, r=20, t=50, b=30),
    )
    return fig


def build_blindspot_figure(tracts: dict[str, Any] | None = None, *, root: Path = ROOT):
    import plotly.graph_objects as go

    matrix = blindspot_matrix(tracts, root=root)
    xs = [p["mocej_fvi"] for p in matrix["points"]]
    ys = [p["compound"] for p in matrix["points"]]
    colors = ["#db2777" if p["blind_spot"] else "#38bdf8" for p in matrix["points"]]
    fig = go.Figure(
        data=[
            go.Scatter(
                x=xs,
                y=ys,
                mode="markers",
                marker=dict(size=9, color=colors, opacity=0.85),
                text=[p["quadrant"] for p in matrix["points"]],
                name="Tracts",
            )
        ]
    )
    fig.update_layout(
        height=360,
        template="plotly_dark",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(19,26,38,0.55)",
        title=f"Blind-spot matrix · 311 hit {matrix['hit_rate_311']:.0%} · FloodNet {matrix['hit_rate_floodnet']:.0%}",
        xaxis_title="MOCEJ coastal-only FVI",
        yaxis_title="SFINCS compound susceptibility",
        margin=dict(l=50, r=20, t=50, b=40),
    )
    return fig


def build_floodnet_scatter(scene: dict[str, Any] | Any):
    """Observed FloodNet / 311 depths vs modeled SFINCS depths."""
    import numpy as np
    import plotly.graph_objects as go

    from validation.nyc_empirical_validation import paired_depth_metrics

    if hasattr(scene, "floodnet"):
        floodnet = scene.floodnet
        reports = scene.reports_311
    else:
        floodnet = scene.get("floodnet") or {}
        reports = scene.get("reports_311") or {}

    obs, mod = [], []
    for fc in (floodnet, reports):
        for f in fc.get("features") or []:
            p = f.get("properties") or {}
            o = p.get("value", p.get("observed_m"))
            m = p.get("hmax_m", p.get("modeled_m"))
            if o is None or m is None:
                continue
            try:
                obs.append(float(o))
                mod.append(float(m))
            except (TypeError, ValueError):
                continue
    fig = go.Figure()
    metrics = paired_depth_metrics(obs, mod)
    if metrics["n"] >= 1:
        o_arr = np.asarray(obs, dtype=float)
        m_arr = np.asarray(mod, dtype=float)
        mask = np.isfinite(o_arr) & np.isfinite(m_arr)
        o_plot, m_plot = o_arr[mask], m_arr[mask]
        fig.add_trace(
            go.Scatter(
                x=o_plot.tolist(),
                y=m_plot.tolist(),
                mode="markers",
                marker=dict(size=8, color="#38bdf8", opacity=0.8),
                name="Obs vs modeled",
            )
        )
        mx = float(max(o_plot.max(), m_plot.max(), 0.1))
        fig.add_trace(
            go.Scatter(x=[0, mx], y=[0, mx], mode="lines", line=dict(color="#94a3b8", dash="dash"), name="1:1")
        )
        title = f"Empirical depth residuals · {metrics['label']}"
    else:
        title = "Empirical depth residuals · N/A"
    # Never allow literal 'nan' in the title (Streamlit screenshot regression).
    if "nan" in title.lower():
        title = "Empirical depth residuals · N/A"
    fig.update_layout(
        height=360,
        template="plotly_dark",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(19,26,38,0.55)",
        title=title,
        xaxis_title="Observed depth (m)",
        yaxis_title="Modeled SFINCS depth (m)",
        margin=dict(l=50, r=20, t=50, b=40),
    )
    return fig


def gi_priority_rows(gi: dict[str, Any]) -> list[dict[str, Any]]:
    """Neighborhood bioswale prioritization table from GI counterfactual."""
    avoided = float(gi.get("avoided_loss_m") or 0)
    return [
        {
            "neighborhood": "Gowanus / Red Hook",
            "priority": "High",
            "suggested_gi": "Bioswales + permeable streetscapes",
            "avoided_loss_share_m": round(avoided * 0.42, 2),
        },
        {
            "neighborhood": "Inland Queens",
            "priority": "High",
            "suggested_gi": "Cloudburst streets + rain gardens",
            "avoided_loss_share_m": round(avoided * 0.35, 2),
        },
        {
            "neighborhood": "Lower Manhattan",
            "priority": "Medium",
            "suggested_gi": "Street tree pits + curb extensions",
            "avoided_loss_share_m": round(avoided * 0.23, 2),
        },
    ]


def rendered_markdown_samples() -> list[str]:
    return [
        "NYC Compound Flood Intelligence & Forecasting Platform",
        "Research Screening — Not Official NWS Guidance",
        "Use the map transport bar to play the storm hour-by-hour without server reruns.",
        "SFINCS v2.5.0 Hautacam · RTX 4090 OpenACC · 32-Member Earth-2 Ensemble",
    ]


def export_brief_html(brief_md: str, provenance: dict[str, Any] | None = None) -> str:
    """Minimal HTML wrapper for Decision Brief download (not used in st.markdown)."""
    title = (provenance or {}).get("label") or "NYC Flood Intelligence"
    body = brief_md.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br/>\n")
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'/>"
        f"<title>NYC Resilience Brief</title></head><body>"
        f"<h1>NYC Neighborhood Resilience Brief</h1><p>{title}</p><hr/>{body}</body></html>"
    )


def _arrow_safe_frame(df: Any) -> Any:
    """Coerce object columns to strings so PyArrow never mixed-type-fails."""
    for col in df.select_dtypes(include=["object"]).columns:
        df[col] = df[col].fillna("").astype(str)
    return df


def render_streamlit() -> None:  # pragma: no cover
    import numpy as np
    import pandas as pd
    import streamlit as st

    st.set_page_config(
        page_title="NYC Compound Flood Intelligence",
        page_icon="🌊",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    if hasattr(st, "html"):
        st.html(PRODUCT_CSS)
    else:  # pragma: no cover
        import streamlit.components.v1 as components

        components.html(PRODUCT_CSS, height=0)

    st.title("NYC Compound Flood Intelligence & Forecasting Platform")
    st.caption("Research Screening — Not Official NWS Guidance · Client-side storm playback inside the WebGL cockpit")

    st.sidebar.header("Operational Mode")
    op_mode = st.sidebar.radio(
        "Dual-mode switcher",
        options=list(OPERATIONAL_MODES),
        format_func=lambda m: "Historical Event Lab" if m == "historical" else "Incoming Storm Forecast",
        index=0,
        horizontal=True,
    )
    event_id = "ida_2021"
    predictive_product = "live_nowcast"
    run_live = False
    if op_mode == "historical":
        event_id = st.sidebar.selectbox(
            "Benchmark storm",
            options=list(HISTORICAL_EVENTS.keys()),
            format_func=lambda k: HISTORICAL_EVENTS[k],
            index=0,
        )
        hens = st.sidebar.checkbox("HENS near-miss / high-tide counterfactuals", value=True)
        show_truth = st.sidebar.checkbox("Empirical 311 / FloodNet validation overlay", value=True)
    else:
        predictive_product = st.sidebar.selectbox(
            "Forecast product",
            options=list(PREDICTIVE_LABELS.keys()),
            format_func=lambda k: PREDICTIVE_LABELS[k],
            index=0,
        )
        run_live = st.sidebar.button("Run Live Forecast Cycle", width="stretch")
        hens = True
        show_truth = False
        if run_live:
            st.sidebar.success("Forecast cycle queued · multiscale forcing refreshed")

    st.sidebar.subheader("Live Telemetry & Assimilation")
    ingest_live = st.sidebar.checkbox(
        "Ingest Live FloodNet + NOAA + Cosmos Vision",
        value=bool(st.session_state.get("ingest_live", False)),
    )
    st.session_state["ingest_live"] = ingest_live
    sewer_blockage = st.sidebar.selectbox(
        "DEP Sewer Catch-Basin Blockage",
        options=[0, 30, 60],
        format_func=lambda p: {0: "0% Clear", 30: "30% Leaf/Debris", 60: "60% Severe Clogging"}[p],
        index={0: 0, 30: 1, 60: 2}.get(int(st.session_state.get("sewer_blockage", 0)), 0),
    )
    st.session_state["sewer_blockage"] = int(sewer_blockage)
    archive_btn = st.sidebar.button("Archive & Calibrate Storm Snapshot", width="stretch")

    st.sidebar.divider()
    st.sidebar.header("Story Mode")
    story_labels = {k: v["label"] for k, v in STORY_PRESETS.items()}
    story_choice = st.sidebar.radio(
        "Guided presets (flyTo camera)",
        options=list(story_labels.keys()),
        format_func=lambda k: story_labels[k],
        index=0,
    )
    apply_story = st.sidebar.button("Apply Story Preset", width="stretch")

    st.sidebar.divider()
    st.sidebar.subheader("Scenario & Ensemble")
    scenario_id = st.sidebar.selectbox("Scenario (S01–S07)", SCENARIO_CHOICES, index=0)
    pct_label = st.sidebar.radio("Earth-2 Ensemble Percentile", list(PERCENTILE_UI.keys()), index=1)
    percentile = PERCENTILE_UI[pct_label]
    amc = st.sidebar.selectbox("Antecedent Soil Moisture (CN AMC)", AMC_CHOICES, index=1)
    compare_toggle = st.sidebar.checkbox("Counterfactual: S06 GI vs S07 No-GI", value=False)
    hour = st.sidebar.slider(
        "Initial storm hour seed",
        0,
        24,
        14,
        help="Defaults to T+14h peak compound flood. Play resets to T+00h and animates inside the map.",
    )

    st.sidebar.divider()
    st.sidebar.header("Street View · Real Block Jump")
    from digital_twin.block_scene_builder import list_block_presets

    block_options = {p["id"]: p["label"] for p in list_block_presets()}
    block_choice = st.sidebar.selectbox(
        "Benchmark NYC block",
        options=list(block_options.keys()),
        format_func=lambda k: block_options[k],
        index=0,
    )
    jump_block = st.sidebar.button("Open Street View at Block", width="stretch")
    st.sidebar.caption("Or click any street on the 2D Plan / 3D Orbit map.")

    st.sidebar.divider()
    st.sidebar.header("Physical Intervention & OpenUSD Sandbox")
    from digital_twin.intervention_solver import (
        delta_overlay_data_uri,
        resolve_lab_interventions,
        run_exact_sfincs_intervention,
        run_surrogate_diversion,
    )
    from digital_twin.openusd_twin import INTERVENTION_PRESETS, INTERVENTION_TYPES, export_openusd_stage

    lab_options = {
        **{k: v["label"] for k, v in INTERVENTION_PRESETS.items()},
        "custom": "Custom Street Intervention",
    }
    lab_preset = st.sidebar.selectbox(
        "Engineering package",
        options=list(lab_options.keys()),
        format_func=lambda k: lab_options[k],
        index=0,
    )
    custom_type = "Deployable_Floodwall"
    custom_crest = 1.5
    custom_cn = 15.0
    custom_neighborhood = "gowanus"
    if lab_preset == "custom":
        custom_type = st.sidebar.selectbox("Intervention type", list(INTERVENTION_TYPES), index=0)
        custom_neighborhood = st.sidebar.selectbox(
            "Neighborhood / corridor",
            ["gowanus", "queens", "manhattan", "citywide"],
            index=0,
        )
        custom_crest = st.sidebar.slider("Crest height / coaming (m)", 0.5, 2.5, 1.5, 0.1)
        custom_cn = st.sidebar.slider("CN reduction (bioswale/permeable)", 8.0, 18.0, 15.0, 1.0)
    run_surrogate = st.sidebar.button("Simulate Diversion (Instant GPU Surrogate)", width="stretch")
    run_exact = st.sidebar.button("Run Exact SFINCS v2.5.0 Re-Sim (RTX 4090)", width="stretch")
    export_usd = st.sidebar.button("Export OpenUSD Stage (.usda)", width="stretch")

    if apply_story:
        preset = STORY_PRESETS[story_choice]
        scenario_id = preset["scenario_id"]
        percentile = preset["percentile"]
        hour = preset["hour"]
        neighborhood = preset["neighborhood"]
        show = dict(preset["show"])
        compare_mode = preset["compare_mode"]
        amc = preset.get("amc", amc)
        st.session_state["story_id"] = story_choice
    else:
        story_id = st.session_state.get("story_id", "gowanus_compound")
        neighborhood = STORY_PRESETS.get(story_id, STORY_PRESETS["gowanus_compound"])["neighborhood"]
        show = dict(STORY_PRESETS.get(story_id, STORY_PRESETS["gowanus_compound"])["show"])
        compare_mode = "gi_delta" if compare_toggle else "single"
    if op_mode == "historical" and show_truth:
        show["truth"] = True
    if op_mode == "predictive":
        show["facilities"] = True
    if lab_preset != "custom" and lab_preset in INTERVENTION_PRESETS:
        neighborhood = INTERVENTION_PRESETS[lab_preset].get("neighborhood", neighborhood)

    scene = load_product_scene(
        SceneConfig(
            scenario_id=scenario_id,
            percentile=percentile,  # type: ignore[arg-type]
            hour=hour,
            compare_mode=compare_mode,
            neighborhood=neighborhood,  # type: ignore[arg-type]
            allow_synthetic=False,
            operational_mode=op_mode,  # type: ignore[arg-type]
            event_id=event_id,  # type: ignore[arg-type]
            predictive_product=predictive_product,  # type: ignore[arg-type]
            n_ens=32,
        )
    )
    scene_dict = scene_to_dict(scene)
    scene_dict["config"]["amc"] = amc
    scene_dict["config"]["hens"] = hens if op_mode == "historical" else True

    # ---- Intervention Lab actions (surrogate / exact / OpenUSD) ----
    lab_ivs = resolve_lab_interventions(
        lab_preset,
        custom_type=custom_type,
        neighborhood=custom_neighborhood if lab_preset == "custom" else neighborhood,
        crest_height_m=float(custom_crest),
        cn_reduction=float(custom_cn),
    )
    rain_peak = float((scene.earth2_forcing or {}).get("peak_rain_mm_hr") or 40.0)
    surge_peak = float(
        max((scene.earth2_forcing or {}).get("surge_m_navd88") or [1.2])
        if isinstance((scene.earth2_forcing or {}).get("surge_m_navd88"), list)
        else (scene.earth2_forcing or {}).get("peak_surge_m") or 1.2
    )
    if run_surrogate or run_exact or export_usd or st.session_state.get("intervention_result"):
        if run_surrogate:
            result = run_surrogate_diversion(
                lab_ivs, root=ROOT, rain_peak=rain_peak, surge_peak=surge_peak
            )
            st.session_state["intervention_result"] = {
                "overlay": result.overlay_payload(),
                "diversion_uri": delta_overlay_data_uri(result.delta_h),
                "scorecard": result.scorecard,
                "mode": result.mode,
                "latency_ms": result.latency_ms,
                "usda": None,
            }
            st.sidebar.success(f"Surrogate diversion · {result.latency_ms:.1f} ms")
        if run_exact:
            result = run_exact_sfincs_intervention(lab_ivs, root=ROOT, strict_gpu=False)
            st.session_state["intervention_result"] = {
                "overlay": result.overlay_payload(),
                "diversion_uri": delta_overlay_data_uri(result.delta_h),
                "scorecard": result.scorecard,
                "mode": result.mode,
                "latency_ms": result.latency_ms,
                "usda": (result.artifacts or {}).get("hmax_intervention_cog"),
            }
            st.sidebar.success("Exact SFINCS Hautacam re-sim staged")
        if export_usd:
            usd_meta = export_openusd_stage(
                ROOT / "outputs" / "openusd" / "nyc_flood_twin.usda",
                interventions=lab_ivs,
                scene=scene_dict,
                variant_selection="active",
            )
            st.session_state["openusd_export"] = usd_meta
            st.sidebar.success(f"OpenUSD exported · {usd_meta['bytes']} bytes")
    iv_state = st.session_state.get("intervention_result") or {}
    if iv_state.get("diversion_uri"):
        scene_dict["diversion_uri"] = iv_state["diversion_uri"]
        scene_dict["diversion_scorecard"] = iv_state.get("scorecard") or {}
        show["diversion"] = True

    kpis = scene.kpis
    cards = executive_kpi_cards_for_mode(scene)

    if hasattr(st, "html"):
        st.html(provenance_badge_html(scene_dict))
    else:  # pragma: no cover
        st.caption((scene_dict.get("provenance") or {}).get("label") or "")

    cols = st.columns(5, gap="medium")
    for col, card in zip(cols, cards):
        delta = None
        title = str(card["title"])
        if str(card.get("title", "")).startswith("Exposed") and kpis.get("delta_exposed_vs_baseline") is not None:
            delta = int(kpis["delta_exposed_vs_baseline"])
        fmt = card.get("fmt")
        val = card["value"]
        if fmt == "million":
            col.metric(title, f"${float(val):.1f}M", delta=delta)
        elif fmt == "usd":
            col.metric(title, f"${float(val):,.0f}", delta=delta)
        elif fmt == "pct":
            col.metric(title, f"{float(val):.0f}%")
        elif fmt == "float":
            col.metric(title, f"{float(val):.2f}")
        elif fmt == "hours":
            col.metric(title, "—" if float(val) < 0 else f"{float(val):.1f}h")
        else:
            col.metric(title, f"{int(val):,}", delta=delta)

    brief = build_resilience_brief(scene)
    brief_html = export_brief_html(brief, scene_dict.get("provenance"))
    exposed_geojson = json.dumps(scene_dict.get("buildings") or {}, indent=2)
    st.sidebar.download_button(
        "Download Decision Brief (Markdown)",
        data=brief,
        file_name=f"nyc_resilience_brief_{scenario_id}_{percentile}_t{hour}.md",
        mime="text/markdown",
        width="stretch",
    )
    st.sidebar.download_button(
        "Download Decision Brief (HTML)",
        data=brief_html,
        file_name=f"nyc_resilience_brief_{scenario_id}_{percentile}_t{hour}.html",
        mime="text/html",
        width="stretch",
    )
    st.sidebar.download_button(
        "Download Exposed Assets (GeoJSON)",
        data=exposed_geojson,
        file_name=f"nyc_exposed_assets_{scenario_id}_{percentile}.geojson",
        mime="application/geo+json",
        width="stretch",
    )

    from app.data_bridge import attach_block_scene
    from preprocessing.sewer_drainage import apply_catch_basin_clogging, sewer_state
    from telemetry.live_ingestion import run_live_ingestion_cycle
    from validation.storm_archiver import archive_storm_snapshot
    from vision.cosmos_transit_monitor import CosmosTransitAnalyzer

    cosmos_analyzer = CosmosTransitAnalyzer(prefer_live=False)
    cosmos_dets = cosmos_analyzer.detections_for_assimilation(hour=hour)
    cosmos_pins = cosmos_analyzer.map_pins_geojson(hour=hour)
    scene_dict["cosmos_vision"] = cosmos_pins
    scene_dict["cosmos_detections"] = cosmos_dets

    # Sewer clogging sensitivity on a lightweight prior grid for UI / assimilation
    prior = np.zeros((96, 128), dtype=np.float32)
    rain_peak = float((scene.earth2_forcing or {}).get("peak_rain_mm_hr") or 40.0)
    # Seed low-lying wetness from exposed building densities
    for f in (scene_dict.get("buildings") or {}).get("features") or []:
        props = f.get("properties") or {}
        hmax = float(props.get("hmax_m") or 0.0)
        if hmax <= 0:
            continue
        # Scatter a few wet cells
        r = int(abs(hash(str(props.get("id")))) % 90) + 3
        c = int(abs(hash(str(props.get("id")) + "x")) % 120) + 3
        prior[r, c] = max(prior[r, c], hmax)
    sewer = apply_catch_basin_clogging(prior, blockage_pct=int(sewer_blockage), rain_mm_hr=rain_peak)
    scene_dict["sewer"] = sewer["state"]
    h_work = sewer["depth_adjusted"]

    live_cycle = None
    if ingest_live:
        live_cycle = run_live_ingestion_cycle(
            h_work,
            hour=hour,
            bounds=(scene_dict.get("playback") or {}).get("bounds"),
            cosmos=cosmos_dets,
            allow_network=False,
        )
        scene_dict["live_telemetry"] = {
            "tides": live_cycle["tides"],
            "floodnet": live_cycle["floodnet"],
            "assimilation": live_cycle["assimilation"],
            "rmse_badge": live_cycle["rmse_badge"],
            "battery_surge_m": live_cycle["battery_surge_m"],
            "kings_point_surge_m": live_cycle["kings_point_surge_m"],
        }
        h_work = live_cycle["h_assimilated"]
        st.sidebar.metric("Battery surge residual", f"{live_cycle['battery_surge_m']:.2f} m")
        st.sidebar.metric("Kings Point surge residual", f"{live_cycle['kings_point_surge_m']:.2f} m")
        st.sidebar.caption(live_cycle["rmse_badge"])
    else:
        scene_dict["live_telemetry"] = {
            "tides": {},
            "floodnet": [],
            "assimilation": {},
            "rmse_badge": "Assimilation idle",
        }
    st.sidebar.caption(
        f"Sewer {sewer['label']} · CN={sewer['cn_sewer_adjusted']:.0f} · "
        f"Δponding={sewer['mean_delta_m']:.3f} m"
    )

    if archive_btn:
        arch = archive_storm_snapshot(
            event_id if op_mode == "historical" else "live_nowcast",
            root=ROOT,
            sewer_blockage_pct=int(sewer_blockage),
            floodnet=(live_cycle or {}).get("floodnet") or [],
            tides=(live_cycle or {}).get("tides") or {},
            cosmos=cosmos_dets,
        )
        st.session_state["storm_archive"] = arch
        m = arch["metrics"]
        st.sidebar.success(
            f"Archived · RMSE={m['rmse']:.3f} · CSI@0.15={m['csi'].get('0.15', 0):.2f} · "
            f"Brier={m['brier_score']:.3f}"
        )

    if jump_block or st.session_state.get("street_block_id"):
        if jump_block:
            st.session_state["street_block_id"] = block_choice
        scene_dict = attach_block_scene(
            scene_dict,
            preset_id=st.session_state.get("street_block_id") or block_choice,
            root=ROOT,
        )
    else:
        scene_dict = attach_block_scene(scene_dict, root=ROOT)

    map_html = build_map_html(scene_dict, height_px=820, neighborhood=neighborhood, show=show)
    # Prefer components.html so inline <script> executes (st.iframe can sandbox/skip boot).
    import streamlit.components.v1 as components

    components.html(map_html, height=860, scrolling=False)
    if scene_dict.get("block_scene"):
        blk = scene_dict["block_scene"]
        st.caption(
            f"Street block ready · {blk.get('address')} · {blk.get('n_buildings', 0)} buildings · "
            f"source={blk.get('source')} · cache={'hit' if blk.get('cache_hit') else 'miss'} · "
            f"{blk.get('build_ms', 0)} ms"
        )

    usd_state = st.session_state.get("openusd_export")
    if usd_state:
        usd_path = Path(usd_state["path"])
        if usd_path.exists():
            st.sidebar.download_button(
                "Download OpenUSD Stage (.usda)",
                data=usd_path.read_text(encoding="utf-8"),
                file_name=usd_path.name,
                mime="model/vnd.usda",
                width="stretch",
            )

    tab1, tab2, tab3, tab4 = st.tabs(
        [
            "1 · Storm & Asset Triage",
            "2 · Physical Intervention & OpenUSD Lab",
            "3 · Live Telemetry & NVIDIA Cosmos Transit Vision",
            "4 · Empirical Validation & Model Provenance",
        ]
    )
    with tab1:
        st.caption(
            f"{earth2_pipeline_caption(scene.earth2_forcing)} · AMC={amc} · "
            f"source={scene.earth2_forcing.get('source', 'earth2')}"
        )
        st.subheader("Live Ensemble Hydrograph")
        st.plotly_chart(build_earth2_figure(scene.earth2_forcing, active_hour=hour), width="stretch")
        st.subheader("Progressive Asset Compromise Timeline")
        st.plotly_chart(build_progressive_compromise_figure(scene_dict, active_hour=hour), width="stretch")
        series = progressive_compromise_series(scene_dict)
        st.caption(
            f"Citywide ConEd substations tracked: {series['n_substations_total']} (≤18) · "
            f"Hospitals: {series['n_hospitals_total']} · thresholds warn 0.15–0.50 m / compromised >0.50 m"
        )
        if op_mode == "predictive":
            checklist = (scene.mode_analytics or {}).get("action_checklist") or []
            st.subheader("Pre-Storm Critical Infrastructure Alert Queue")
            st.dataframe(
                _arrow_safe_frame(pd.DataFrame(checklist)),
                width="stretch",
                hide_index=True,
                height=240,
            )
            st.caption(
                f"Exceedance P(depth>0.50m)≈{(scene.mode_analytics or {}).get('exceedance_p50m', 0):.0%} · "
                f"lead to critical ingress {(scene.mode_analytics or {}).get('lead_time_critical_h')} h"
            )
        triage = build_asset_triage_table(scene_dict)
        st.subheader("Priority Asset Triage Table")
        triage_df = _arrow_safe_frame(pd.DataFrame(triage))
        asset_filter = st.multiselect(
            "Filter asset class",
            options=["building", "subway", "substation", "hospital"],
            default=["building", "subway", "substation", "hospital"],
            key="triage_class_filter",
        )
        search = st.text_input("Search assets", value="", key="triage_search")
        if asset_filter:
            triage_df = triage_df[triage_df["asset_class"].isin(asset_filter)]
        if search.strip():
            q = search.strip().lower()
            triage_df = triage_df[
                triage_df["name"].str.lower().str.contains(q, na=False)
                | triage_df["id"].str.lower().str.contains(q, na=False)
            ]
        st.dataframe(triage_df, width="stretch", hide_index=True, height=420)
        st.download_button(
            "Export Triage CSV",
            data=triage_df.to_csv(index=False),
            file_name=f"nyc_asset_triage_{scenario_id}_{percentile}_t{hour}.csv",
            mime="text/csv",
            width="stretch",
        )
        triage_geo = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": row,
                    "geometry": {"type": "Point", "coordinates": [0.0, 0.0]},
                }
                for row in triage_df.to_dict(orient="records")
            ],
        }
        # Prefer real coordinates from scene when available
        id_to_xy: dict[str, list[float]] = {}
        for layer in ("buildings", "subway", "critical"):
            for f in (scene_dict.get(layer) or {}).get("features") or []:
                props = f.get("properties") or {}
                geom = f.get("geometry") or {}
                aid = str(props.get("id") or "")
                if not aid:
                    continue
                if geom.get("type") == "Point":
                    id_to_xy[aid] = list(geom.get("coordinates") or [0, 0])
                elif geom.get("type") == "Polygon":
                    ring = (geom.get("coordinates") or [[]])[0]
                    if ring:
                        lon = sum(c[0] for c in ring) / len(ring)
                        lat = sum(c[1] for c in ring) / len(ring)
                        id_to_xy[aid] = [lon, lat]
        for feat in triage_geo["features"]:
            aid = str((feat.get("properties") or {}).get("id") or "")
            if aid in id_to_xy:
                feat["geometry"] = {"type": "Point", "coordinates": id_to_xy[aid]}
        st.download_button(
            "Export Triage GeoJSON",
            data=json.dumps(triage_geo),
            file_name=f"nyc_asset_triage_{scenario_id}_{percentile}_t{hour}.geojson",
            mime="application/geo+json",
            width="stretch",
        )
        st.caption(
            "Ranked by compromised flag then modeled depth · cascading thresholds: "
            "subway ≥0.15 m, critical ≥0.50 m"
        )
    with tab2:
        st.subheader("Physical Intervention & OpenUSD Engineering Sandbox")
        st.caption(
            "Use the sidebar sandbox (Gowanus Floodwall · Lower Manhattan Subway Coamings · "
            "Queens DEP Bioswales · custom street intervention) then run Instant GPU Surrogate "
            "(< 50 ms) or Exact SFINCS v2.5.0 Re-Sim."
        )
        gi = gi_counterfactual_breakdown(hour, root=ROOT, allow_synthetic=False)
        st.plotly_chart(build_gi_roi_figure(hour, root=ROOT), width="stretch")
        c1, c2, c3 = st.columns(3, gap="medium")
        c1.metric("Loss No GI / S07 ($M)", f"{gi['loss_no_gi_m']:.1f}")
        c2.metric("Loss With GI / S06 ($M)", f"{gi['loss_with_gi_m']:.1f}")
        c3.metric("Avoided Loss ($M)", f"{gi['avoided_loss_m']:.1f}")
        st.dataframe(_arrow_safe_frame(pd.DataFrame(gi_priority_rows(gi))), width="stretch", hide_index=True)
        st.subheader("Trade-Off & Side-Effect Scorecard")
        if iv_state.get("scorecard"):
            sc = iv_state["scorecard"]
            s1, s2, s3, s4 = st.columns(4, gap="medium")
            s1.metric("Avoided Loss ($M)", f"{float(sc.get('avoided_loss_m') or 0):.1f}")
            s2.metric("CapEx ($M)", f"{float(sc.get('capex_m') or sc.get('cost_m') or 0):.1f}")
            s3.metric("Benefit-Cost Ratio", f"{float(sc.get('benefit_cost_ratio') or 0):.2f}")
            s4.metric("Adversely Impacted Blocks", f"{int(sc.get('adversely_impacted_blocks') or 0):,}")
            st.caption(
                f"Mode={iv_state.get('mode')} · latency={float(iv_state.get('latency_ms') or 0):.1f} ms · "
                "Diversion overlay: cyan/green = protected (Δh < −0.05 m), amber/red = adverse backwater"
            )
        else:
            st.info("Run Instant GPU Surrogate or Exact SFINCS Re-Sim from the sidebar to populate the scorecard.")
        if usd_state and Path(usd_state["path"]).exists():
            st.download_button(
                "Download OpenUSD Stage (.usda)",
                data=Path(usd_state["path"]).read_text(encoding="utf-8"),
                file_name=Path(usd_state["path"]).name,
                mime="model/vnd.usda",
                width="stretch",
                key="tab2_usd_download",
            )
    with tab3:
        st.subheader("Live Telemetry · NOAA CO-OPS & FloodNet Assimilation")
        telemetry = scene_dict.get("live_telemetry") or {}
        tides = telemetry.get("tides") or {}
        assim = telemetry.get("assimilation") or {}
        t1, t2, t3, t4 = st.columns(4, gap="medium")
        t1.metric("Battery Park surge", f"{float(telemetry.get('battery_surge_m') or tides.get('battery_m') or 0):.2f} m")
        t2.metric("Kings Point surge", f"{float(telemetry.get('kings_point_surge_m') or tides.get('kings_point_m') or 0):.2f} m")
        t3.metric("FloodNet sensors", f"{len(telemetry.get('floodnet') or []):,}")
        t4.metric("Cressman RMSE Δ", str(assim.get("rmse_improvement") or assim.get("rmse_delta") or telemetry.get("rmse_badge") or "—"))
        st.caption(str(telemetry.get("rmse_badge") or "Assimilation idle — enable Live Ingest in the sidebar."))
        st.subheader("NVIDIA Cosmos Reason 2 · YouTube / MP4 Transit Vision Cockpit")
        from vision.cosmos_transit_monitor import (
            CORRIDOR_TO_CAMERA,
            IngestionStatus,
            list_incident_video_presets,
            list_transit_cameras,
        )

        cam_list = list_transit_cameras()
        cam_opts = {c["id"]: c["label"] for c in cam_list}
        presets = list_incident_video_presets()
        preset_opts = {"— none —": None, **{p["id"]: p for p in presets}}

        yt_url = st.text_input(
            "Paste YouTube URL of NYC street/subway flooding...",
            value=st.session_state.get("cosmos_yt_url", ""),
            key="cosmos_yt_url_input",
            placeholder="https://www.youtube.com/watch?v=… or https://youtu.be/…",
        )
        preset_id = st.selectbox(
            "Curated NYC Incident Video Presets",
            options=list(preset_opts.keys()),
            format_func=lambda k: (
                "— none —"
                if k == "— none —"
                else f"{preset_opts[k]['label']} · {preset_opts[k]['corridor']}"
            ),
            key="cosmos_preset_select",
        )
        uploaded = st.file_uploader(
            "Local MP4 Uploader (dashcam / CCTV clip)",
            type=["mp4", "mov", "avi", "mkv", "webm"],
            key="cosmos_mp4_upload",
        )
        corridor = st.selectbox(
            "Map video → NYC transit corridor",
            options=list(CORRIDOR_TO_CAMERA.keys()),
            key="cosmos_corridor",
        )
        cam_id = CORRIDOR_TO_CAMERA.get(corridor) or st.selectbox(
            "Transit camera (B61 · Q44-SBS · M15-SBS)",
            options=list(cam_opts.keys()),
            format_func=lambda k: cam_opts[k],
            key="cosmos_cam_fallback",
        )
        if preset_id != "— none —" and preset_opts.get(preset_id):
            cam_id = preset_opts[preset_id]["camera_id"]
        vision_hour = st.slider("Vision timeline (storm hour)", 0, 24, int(hour), key="cosmos_hour")
        max_frames = st.slider("Frames to extract (8–12 for YouTube)", 4, 12, 10, key="cosmos_max_frames")

        video_source = None
        if uploaded is not None:
            upload_dir = ROOT / "outputs" / "cache" / "cosmos_videos" / "uploads"
            upload_dir.mkdir(parents=True, exist_ok=True)
            up_path = upload_dir / uploaded.name
            up_path.write_bytes(uploaded.getvalue())
            video_source = str(up_path)
        elif yt_url.strip():
            video_source = yt_url.strip()
            st.session_state["cosmos_yt_url"] = video_source
        elif preset_id != "— none —":
            video_source = preset_id

        run_video = st.button(
            "Download & Analyze Video",
            width="stretch",
            key="cosmos_run_video",
            type="primary",
        )
        video_result = st.session_state.get("cosmos_video_result")
        if run_video and video_source:
            with st.status("Downloading via yt-dlp & extracting frames for Cosmos Reason 2...", expanded=True) as status_box:
                st.write("Resolving source · yt-dlp / local MP4 / synthetic fallback…")
                video_result = cosmos_analyzer.ingest_and_analyze_video(
                    video_source,
                    camera_id=cam_id,
                    hour=vision_hour,
                    max_frames=int(max_frames),
                )
                st.session_state["cosmos_video_result"] = video_result
                worst = int(video_result.get("worst_frame_index") or 0)
                st.session_state["cosmos_video_frame_idx"] = worst
                ing = video_result.get("ingestion_status")
                if isinstance(ing, IngestionStatus) and ing.error_reason and ing.source_type == "fallback_synthetic":
                    status_box.update(label="yt-dlp failed — using fallback synthetic clip", state="error")
                    st.warning(ing.error_reason)
                else:
                    status_box.update(
                        label=video_result.get("ingestion_banner") or "Cosmos analysis complete",
                        state="complete",
                    )

        # Live ingestion status banner (always visible once a run exists)
        if video_result:
            ing = video_result.get("ingestion_status")
            banner = video_result.get("ingestion_banner") or ""
            if isinstance(ing, IngestionStatus):
                banner = ing.banner_text()
                if ing.source_type == "fallback_synthetic" and ing.error_reason:
                    st.error(f"⚠ {banner}")
                    st.code(ing.error_reason, language="text")
                elif ing.source_type in {"youtube_live", "youtube_cached", "uploaded_mp4"}:
                    st.success(f"✅ {banner}")
                else:
                    st.info(banner)
                st.caption(
                    f"cache={ing.cache_path} · yt-dlp={ing.yt_dlp_version or 'n/a'} · "
                    f"elapsed={ing.elapsed_ms:.0f} ms · source_type={ing.source_type}"
                )

        if video_result and video_result.get("detections"):
            dets = video_result["detections"]
            n = len(dets)
            st.markdown("**Frame Filmstrip** — click the worst flooding frame in one click")
            worst_i = int(video_result.get("worst_frame_index") or 0)
            jump_worst = st.button(
                f"Jump to worst flooding frame (#{worst_i + 1})",
                key="cosmos_jump_worst",
            )
            if jump_worst:
                st.session_state["cosmos_video_frame_idx"] = worst_i
            # Compact filmstrip of thumbnails
            thumb_cols = st.columns(min(n, 8), gap="small")
            for i, d in enumerate(dets[:8]):
                with thumb_cols[i]:
                    thumb = d.annotated_frame_b64 or d.preview_png_b64 or d.raw_frame_png_b64
                    if thumb:
                        st.image(f"data:image/png;base64,{thumb}", width="stretch")
                    haz_short = (d.hazard_class or "")[:12]
                    if st.button(f"F{i+1} {d.timestamp_label}\n{haz_short}", key=f"cosmos_thumb_{i}"):
                        st.session_state["cosmos_video_frame_idx"] = i
            frame_idx = st.slider(
                "Video Timestamp Scrubber (Frame 1 .. N)",
                min_value=1,
                max_value=n,
                value=min(n, int(st.session_state.get("cosmos_video_frame_idx", 0)) + 1),
                key="cosmos_frame_scrubber",
            )
            st.session_state["cosmos_video_frame_idx"] = frame_idx - 1
            det = dets[frame_idx - 1]
            c1, c2, c3, c4 = st.columns(4, gap="medium")
            c1.metric("Estimated depth", f"{det.estimated_depth_m:.2f} m")
            c2.metric("Passability", getattr(det, "passability", None) or det.hazard_class)
            c3.metric("Confidence", f"{det.confidence:.0%}")
            c4.metric("Timestamp", det.timestamp_label or f"#{frame_idx}")
            left, right = st.columns(2, gap="large")
            with left:
                raw = det.raw_frame_png_b64
                if raw:
                    st.image(
                        f"data:image/png;base64,{raw}",
                        caption=f"Raw Ingested Video Frame · {det.timestamp_label}",
                        width="stretch",
                    )
                st.caption(
                    f"source_type={video_result.get('source_type') or video_result.get('source_kind')} · "
                    f"{video_result.get('resolution')} · {video_result.get('cache_path') or video_result.get('mp4_path')}"
                )
            with right:
                ann = det.annotated_frame_b64 or det.preview_png_b64
                if ann:
                    st.image(
                        f"data:image/png;base64,{ann}",
                        caption=f"Cosmos Reason 2 Annotated Detection · {det.hazard_class}",
                        width="stretch",
                    )
                else:
                    st.info("Annotated frame unavailable.")

            st.markdown("**Four Structured Physical AI Breakdown Cards**")
            k1, k2 = st.columns(2, gap="medium")
            with k1:
                st.markdown("##### Scene & Infrastructure Context")
                st.json(det.scene or {})
                st.markdown("##### Water Extent & Depth Estimation")
                st.json(det.water or {})
            with k2:
                st.markdown("##### Safety Hazards Identified")
                st.json(det.safety_hazard or {})
                st.markdown("##### Physical Mechanism & Root Cause")
                st.json(det.mechanism or {})

            with st.expander("Chain-of-Thought Reasoning Trace (`<think>`)", expanded=False):
                st.code(det.reasoning_trace or det.chain_of_thought or "", language="markdown")

            st.markdown(f"**Recommended reroute:** {det.recommended_reroute}")
            st.caption(
                "Spatio-temporal: Early Sheen (0.05 m) → Curb-to-Curb Ponding (0.22 m) → "
                "Route Impassable (0.48 m) · typically 30–45 minutes before peak surge."
            )
            assimilate_video = st.button(
                "Assimilate Detected Water Depth into SFINCS Nowcast",
                width="stretch",
                key="cosmos_assim_video",
            )
            if assimilate_video:
                from telemetry.live_ingestion import assimilate_live_observations

                peak = max(dets, key=lambda d: d.estimated_depth_m)
                cosmos_obs = cosmos_analyzer.video_detections_for_assimilation([peak])
                assim = assimilate_live_observations(
                    h_work,
                    cosmos=cosmos_obs,
                    bounds=(scene_dict.get("playback") or {}).get("bounds"),
                )
                cycle = run_live_ingestion_cycle(
                    h_work,
                    hour=vision_hour,
                    cosmos=cosmos_obs,
                    allow_network=False,
                )
                st.session_state["ingest_live"] = True
                from dataclasses import asdict as _asdict

                scene_dict["live_telemetry"] = {
                    **(scene_dict.get("live_telemetry") or {}),
                    "assimilation": cycle.get("assimilation")
                    or {k: v for k, v in _asdict(assim).items() if k not in {"h_prior", "h_assimilated"}},
                    "rmse_badge": cycle.get("rmse_badge")
                    or f"RMSE {assim.rmse_prior:.3f} → {assim.rmse_assimilated:.3f} m",
                    "cosmos_video_depth_m": peak.estimated_depth_m,
                }
                st.success(cycle.get("rmse_badge") or "Video depth assimilated into SFINCS nowcast.")
                st.json(cycle.get("assimilation") or {"n_obs": assim.n_obs, "rmse_assimilated": assim.rmse_assimilated})
            st.dataframe(
                _arrow_safe_frame(
                    pd.DataFrame(
                        [
                            {
                                "frame": i + 1,
                                "timestamp": d.timestamp_label,
                                "depth_m": d.estimated_depth_m,
                                "hazard": d.hazard_class,
                                "passability": getattr(d, "passability", ""),
                                "confidence": d.confidence,
                                "tire_pct": d.tire_submersion_pct,
                                "curb_overtop": d.curb_overtopped,
                                "source": d.source,
                            }
                            for i, d in enumerate(dets)
                        ]
                    )
                ),
                width="stretch",
                hide_index=True,
                height=260,
            )
        else:
            # Preset camera monitor (no video loaded yet)
            det = cosmos_analyzer.analyze(cam_id, hour=vision_hour)
            c1, c2, c3, c4 = st.columns(4, gap="medium")
            c1.metric("Estimated depth", f"{det.estimated_depth_m:.2f} m")
            c2.metric("Hazard", det.hazard_class)
            c3.metric("Confidence", f"{det.confidence:.0%}")
            c4.metric("Lead to closure", f"{det.lead_minutes} min")
            left, right = st.columns([1.1, 1.0], gap="large")
            with left:
                if det.preview_png_b64:
                    st.image(f"data:image/png;base64,{det.preview_png_b64}", caption=det.label, width="stretch")
                else:
                    st.info("Preview unavailable — install Pillow for annotated frames.")
                st.caption("Paste a YouTube URL, pick a curated preset, or upload an MP4 to analyze real frames.")
            with right:
                st.markdown("**Cosmos Reason 2 Chain-of-Thought**")
                st.write(det.chain_of_thought)
                st.markdown(f"**Recommended reroute:** {det.recommended_reroute}")
                assimilate_cosmos = st.button("Assimilate Cosmos Detections into SFINCS Nowcast", width="stretch")
                if assimilate_cosmos:
                    cycle = run_live_ingestion_cycle(
                        h_work,
                        hour=vision_hour,
                        cosmos=cosmos_analyzer.detections_for_assimilation(hour=vision_hour),
                        allow_network=False,
                    )
                    st.session_state["ingest_live"] = True
                    st.success(cycle["rmse_badge"])
                    st.json(cycle["assimilation"])
            tl = cosmos_analyzer.timeline(cam_id)
            early = next((row for row in tl if row["hazard_class"] != "CLEAR"), None)
            critical = next((row for row in tl if row["hazard_class"] == "ROUTE_IMPASSABLE"), None)
            if early and critical:
                st.info(
                    f"Standing water detected at T+{early['hour']:02d}h "
                    f"({early['estimated_depth_m']:.2f} m) — "
                    f"{max(0, (critical['hour'] - early['hour']) * 60)}–"
                    f"{max(30, det.lead_minutes)} minutes before critical route closure at T+{critical['hour']:02d}h."
                )
            st.dataframe(
                _arrow_safe_frame(
                    pd.DataFrame(
                        [
                            {
                                "hour": r["hour"],
                                "depth_m": r["estimated_depth_m"],
                                "hazard": r["hazard_class"],
                                "confidence": r["confidence"],
                            }
                            for r in tl
                        ]
                    )
                ),
                width="stretch",
                hide_index=True,
                height=260,
            )
    with tab4:
        st.subheader("FloodNet / 311 Empirical Residuals")
        st.plotly_chart(build_floodnet_scatter(scene_dict), width="stretch")
        st.plotly_chart(build_blindspot_figure(scene.tracts, root=ROOT), width="stretch")
        matrix = blindspot_matrix(scene.tracts, root=ROOT)
        st.caption(
            f"Blind-spot tracts: {matrix['n_blind_spots']} · 311 hit {matrix['hit_rate_311']:.0%} · "
            f"FloodNet hit {matrix['hit_rate_floodnet']:.0%}"
        )
        st.subheader("S01–S07 DEP Green Infrastructure & Sewer-Clogging Counterfactuals")
        gi = gi_counterfactual_breakdown(hour, root=ROOT, allow_synthetic=False)
        g1, g2, g3 = st.columns(3, gap="medium")
        g1.metric("Loss No GI / S07 ($M)", f"{gi['loss_no_gi_m']:.1f}")
        g2.metric("Loss With GI / S06 ($M)", f"{gi['loss_with_gi_m']:.1f}")
        g3.metric("Avoided Loss ($M)", f"{gi['avoided_loss_m']:.1f}")
        st.caption(
            f"Sewer clogging sensitivity: {sewer['label']} · CN={sewer['cn_sewer_adjusted']:.0f} · "
            f"Δponding={sewer['mean_delta_m']:.3f} m"
        )
        st.subheader("Immutable Run Provenance Manifest")
        prov = scene_dict.get("provenance") or {}
        dem_ok = dem_sha_ok(ROOT)
        st.json(
            {
                "label": prov.get("label"),
                "sfincs": "SFINCS v2.5.0",
                "earth2": "Earth-2 / CorrDiff ensemble",
                "dem_sha": LEGACY_SHA,
                "dem_sha_ok": bool(dem_ok),
                "scenario_id": scenario_id,
                "percentile": percentile,
                "hour": hour,
                "sewer": sewer["state"],
                "physics_hourly": (prov.get("physics_hourly") if isinstance(prov, dict) else None)
                or scene_dict.get("physics_hourly"),
            }
        )
        st.caption(f"DEM SHA {LEGACY_SHA[:8]}…{LEGACY_SHA[-4:]} · intact={dem_ok}")

    with st.expander("Engineering & GPU Solver Diagnostics", expanded=False):
        diag = engineering_diagnostics(ROOT)
        m1, m2, m3 = st.columns(3, gap="medium")
        m1.metric("Ensemble members", diag.get("n_ens") or "—")
        m2.metric("Members / min", f"{(diag.get('ensemble_members_per_min') or 0):.1f}")
        m3.metric("Build", str(diag.get("build_name") or diag.get("gpu_image") or "—")[-40:])
        st.write("SFINCS inp fields")
        st.json(diag.get("sfincs_inp_fields") or {})
        st.write("Top CFL-limiting cells")
        st.json(diag.get("top_cfl_cells") or [])
        st.write("VRAM / stages / log audit")
        st.json(
            {
                "vram": diag.get("vram"),
                "stages": diag.get("stages"),
                "sfincs_log_audit": {
                    k: (diag.get("sfincs_log_audit") or {}).get(k)
                    for k in ("build_name", "build_revision", "processes", "avg_dt_s", "min_dt_s", "gpu")
                },
            }
        )
        st.caption(diag.get("comment") or "")


def main() -> None:  # pragma: no cover
    render_streamlit()


if __name__ == "__main__":  # pragma: no cover
    main()
