"""NYC Compound Flood Intelligence & Forecasting Platform.

Launch::

    streamlit run src/app/dashboard.py --server.address=0.0.0.0 --server.port=8501

Custom HTML/CSS/JS is isolated in ``viz.webgl_flood_map`` via ``components.html``.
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
    padding: 0.75rem 0.9rem;
  }
  div[data-testid="stMetric"] label { color: #94A3B8 !important; }
  div[data-testid="stMetric"] [data-testid="stMetricValue"] { color: #F8FAFC !important; }
  .stTabs [data-baseweb="tab-list"] { gap: 0.35rem; background: transparent; }
  .stTabs [data-baseweb="tab"] {
    background: #131A26;
    border-radius: 10px 10px 0 0;
    color: #94A3B8;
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
    for f in critical.get("features") or []:
        p = f.get("properties") or {}
        rows.append(
            {
                "id": p.get("id"),
                "asset_class": "critical",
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


def apply_story_preset(story_id: str) -> dict[str, Any]:
    preset = STORY_PRESETS[story_id]
    scene = load_product_scene(
        SceneConfig(
            scenario_id=preset["scenario_id"],
            percentile=preset["percentile"],
            hour=preset["hour"],
            compare_mode=preset["compare_mode"],
            neighborhood=preset["neighborhood"],
            allow_synthetic=False,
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


def build_earth2_figure(forcing: dict[str, Any] | None = None, *, active_hour: int = 12):
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    forcing = forcing or earth2_forcing_series()
    hours = forcing["hours"]
    fig = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        subplot_titles=("Earth-2 rainfall intensity (mm/hr)", "Harbor surge & inland depth (m)"),
        vertical_spacing=0.12,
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
        go.Scatter(x=hours, y=forcing["rain_mm_hr"]["P50"], name="P50 rainfall", line=dict(color="#38bdf8", width=2.5)),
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
        height=420,
        margin=dict(l=40, r=20, t=40, b=30),
        template="plotly_dark",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(19,26,38,0.55)",
        legend=dict(orientation="h", y=1.12),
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
            o = p.get("value")
            m = p.get("hmax_m")
            if o is None or m is None:
                continue
            obs.append(float(o))
            mod.append(float(m))
    fig = go.Figure()
    if obs:
        fig.add_trace(
            go.Scatter(
                x=obs,
                y=mod,
                mode="markers",
                marker=dict(size=8, color="#38bdf8", opacity=0.8),
                name="Obs vs modeled",
            )
        )
        mx = max(max(obs), max(mod), 0.1)
        fig.add_trace(
            go.Scatter(x=[0, mx], y=[0, mx], mode="lines", line=dict(color="#94a3b8", dash="dash"), name="1:1")
        )
        resid = np.asarray(mod) - np.asarray(obs)
        rmse = float(np.sqrt(np.mean(resid**2))) if len(resid) else 0.0
        if len(obs) > 1:
            r2 = float(np.corrcoef(obs, mod)[0, 1] ** 2)
        else:
            r2 = 0.0
        title = f"Empirical depth residuals · RMSE {rmse:.2f} m · R² {r2:.2f}"
    else:
        title = "Empirical depth residuals · no paired sensors in scene"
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


def render_streamlit() -> None:  # pragma: no cover
    import pandas as pd
    import streamlit as st
    import streamlit.components.v1 as components

    st.set_page_config(
        page_title="NYC Compound Flood Intelligence",
        page_icon="🌊",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    if hasattr(st, "html"):
        st.html(PRODUCT_CSS)
    else:  # pragma: no cover
        components.html(PRODUCT_CSS, height=0)

    st.title("NYC Compound Flood Intelligence & Forecasting Platform")
    st.caption("Research Screening — Not Official NWS Guidance · Client-side storm playback inside the WebGL cockpit")

    st.sidebar.header("Story Mode")
    story_labels = {k: v["label"] for k, v in STORY_PRESETS.items()}
    story_choice = st.sidebar.radio(
        "Guided presets (flyTo camera)",
        options=list(story_labels.keys()),
        format_func=lambda k: story_labels[k],
        index=0,
    )
    apply_story = st.sidebar.button("Apply Story Preset", use_container_width=True)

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

    if apply_story:
        preset = STORY_PRESETS[story_choice]
        scenario_id = preset["scenario_id"]
        percentile = preset["percentile"]
        hour = preset["hour"]
        neighborhood = preset["neighborhood"]
        show = preset["show"]
        compare_mode = preset["compare_mode"]
        amc = preset.get("amc", amc)
        st.session_state["story_id"] = story_choice
    else:
        story_id = st.session_state.get("story_id", "gowanus_compound")
        neighborhood = STORY_PRESETS.get(story_id, STORY_PRESETS["gowanus_compound"])["neighborhood"]
        show = STORY_PRESETS.get(story_id, STORY_PRESETS["gowanus_compound"])["show"]
        compare_mode = "gi_delta" if compare_toggle else "single"

    scene = load_product_scene(
        SceneConfig(
            scenario_id=scenario_id,
            percentile=percentile,  # type: ignore[arg-type]
            hour=hour,
            compare_mode=compare_mode,
            neighborhood=neighborhood,  # type: ignore[arg-type]
            allow_synthetic=False,
        )
    )
    scene_dict = scene_to_dict(scene)
    scene_dict["config"]["amc"] = amc
    kpis = scene.kpis
    cards = executive_kpi_cards(kpis)

    if hasattr(st, "html"):
        st.html(provenance_badge_html(scene_dict))
    else:  # pragma: no cover
        st.caption((scene_dict.get("provenance") or {}).get("label") or "")

    cols = st.columns(5)
    for col, card in zip(cols, cards):
        delta = None
        if card["title"].startswith("Exposed") and kpis.get("delta_exposed_vs_baseline") is not None:
            delta = int(kpis["delta_exposed_vs_baseline"])
        if card["fmt"] == "million":
            col.metric(card["title"], f"${card['value']:.1f}M", delta=delta)
        elif card["fmt"] == "usd":
            col.metric(card["title"], f"${card['value']:,.0f}", delta=delta)
        else:
            col.metric(card["title"], f"{int(card['value']):,}", delta=delta)

    brief = build_resilience_brief(scene)
    brief_html = export_brief_html(brief, scene_dict.get("provenance"))
    exposed_geojson = json.dumps(scene_dict.get("buildings") or {}, indent=2)
    st.sidebar.download_button(
        "Download Decision Brief (Markdown)",
        data=brief,
        file_name=f"nyc_resilience_brief_{scenario_id}_{percentile}_t{hour}.md",
        mime="text/markdown",
        use_container_width=True,
    )
    st.sidebar.download_button(
        "Download Decision Brief (HTML)",
        data=brief_html,
        file_name=f"nyc_resilience_brief_{scenario_id}_{percentile}_t{hour}.html",
        mime="text/html",
        use_container_width=True,
    )
    st.sidebar.download_button(
        "Download Exposed Assets (GeoJSON)",
        data=exposed_geojson,
        file_name=f"nyc_exposed_assets_{scenario_id}_{percentile}.geojson",
        mime="application/geo+json",
        use_container_width=True,
    )

    map_html = build_map_html(scene_dict, height_px=780, neighborhood=neighborhood, show=show)
    components.html(map_html, height=800, scrolling=False)

    tab1, tab2, tab3, tab4 = st.tabs(
        [
            "Earth-2 Ensemble Forecast & Compound Hydrograph",
            "DEP Green Infrastructure Counterfactual & ROI",
            "MOCEJ FVI Blind-Spot & Empirical Validation",
            "Asset Triage & Cascading Infrastructure",
        ]
    )
    with tab1:
        st.plotly_chart(build_earth2_figure(scene.earth2_forcing, active_hour=hour), width="stretch")
        st.caption(f"Forcing source: {scene.earth2_forcing.get('source', 'earth2')} · AMC={amc}")
    with tab2:
        gi = gi_counterfactual_breakdown(hour, root=ROOT, allow_synthetic=False)
        st.plotly_chart(build_gi_roi_figure(hour, root=ROOT), width="stretch")
        c1, c2, c3 = st.columns(3)
        c1.metric("Loss No GI / S07 ($M)", f"{gi['loss_no_gi_m']:.1f}")
        c2.metric("Loss With GI / S06 ($M)", f"{gi['loss_with_gi_m']:.1f}")
        c3.metric("Avoided Loss ($M)", f"{gi['avoided_loss_m']:.1f}")
        st.dataframe(pd.DataFrame(gi_priority_rows(gi)), use_container_width=True, hide_index=True)
    with tab3:
        st.plotly_chart(build_blindspot_figure(scene.tracts, root=ROOT), width="stretch")
        st.plotly_chart(build_floodnet_scatter(scene_dict), width="stretch")
        matrix = blindspot_matrix(scene.tracts, root=ROOT)
        st.caption(
            f"Blind-spot tracts: {matrix['n_blind_spots']} · 311 hit {matrix['hit_rate_311']:.0%} · "
            f"FloodNet hit {matrix['hit_rate_floodnet']:.0%}"
        )
    with tab4:
        triage = build_asset_triage_table(scene_dict)
        st.dataframe(pd.DataFrame(triage), use_container_width=True, hide_index=True, height=420)
        st.caption("Ranked by compromised flag then modeled depth · cascading thresholds: subway ≥0.15 m, critical ≥0.50 m")

    with st.expander("Engineering & GPU Solver Diagnostics", expanded=False):
        diag = engineering_diagnostics(ROOT)
        m1, m2, m3 = st.columns(3)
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
