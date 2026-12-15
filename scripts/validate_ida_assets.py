#!/usr/bin/env python3
"""Blind / zero-shot Ida audit: how well does the *uncalibrated* model flag critical assets and corridors?

Writes ``data/validation/ida_asset_validation.json`` and prints an executive summary.

What "zero-shot" means here (and what it does not):
  * RAW P50 / P90: the scene exactly as served - SFINCS peak-depth field x fixed ensemble scale (0.72 / 1.00 / 1.38) x the
    SFINCS hourly time course. No depth, 311 or FloodNet value is fitted to Ida.
  * OFFSET: the regional bias (+0.566 m) is the model-minus-FloodNet bias measured on Ida's OWN 5 sensors. It is therefore
    NOT a prior-storm offset and NOT zero-shot; it is reported as in-sample, next to a leave-one-sensor-out version.
  * ASSIMILATION: real FloodNet + NOAA tide nudging, scored leave-one-sensor-out so a sensor never corrects itself.
  * The physics is forced with OBSERVED Ida rainfall (MRMS QPE), so lead times are hindcast lead times with a perfect
    rain forecast - not forecast skill. The report says so.

Ground truth available in the repo (no per-station closure records exist):
  * NYC 311 sewer / street-flooding reports with timestamps (independent *reporting* proxy: population-biased, lagging).
  * FloodNet depth series at 5 sensors that flooded during Ida.
  * Highway closures BQE / Major Deegan / FDR / Belt Pkwy: SUPPLIED BY THE TEAM, not machine-verifiable here.
  * Hospital access: no ground truth - model-only, not scored.
"""

from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

OUT = ROOT / "data" / "validation" / "ida_asset_validation.json"
T0_UTC = datetime(2021, 9, 1, 12, 0, tzinfo=timezone.utc)
T0_LOCAL_NAIVE = datetime(2021, 9, 1, 8, 0)  # 311 timestamps are naive America/New_York (EDT, UTC-4)

THR_COMPROMISED_M = 0.15
THR_IMPASSABLE_M = 0.30
BIAS_IN_SAMPLE_M = 0.566  # model - FloodNet peak bias on Ida's own sensors (see module docstring)
DECISION_HOURS = (3, 6, 9, 12, 14)
FORECAST_HORIZON_H = 12
STEPS_PER_H = 6
RADIUS_M = {"subway": 250.0, "hospital": 400.0, "substation": 400.0}
DOCUMENTED_HIGHWAYS = ["BQE", "Major Deegan Expy", "FDR Drive", "Belt Pkwy"]  # team-supplied, unverified here
QUANTILES = ("P50", "P90")
FLOOD_311_TYPES = {"Sewer"}  # Sewer Backup / Street Flooding / Catch Basin Clogged-Flooding


# ── helpers ──────────────────────────────────────────────────────────────────
def _hav_m(lon1, lat1, lon2, lat2):
    p = math.pi / 180.0
    a = np.sin((lat2 - lat1) * p / 2) ** 2 + np.cos(lat1 * p) * np.cos(lat2 * p) * np.sin((lon2 - lon1) * p / 2) ** 2
    return 2 * 6371000.0 * np.arcsin(np.sqrt(a))


def load_311_flood() -> list[dict[str, float]]:
    rows = json.loads((ROOT / "data" / "raw" / "impacts" / "nyc_311_ida.json").read_text())
    out = []
    for r in rows:
        if r.get("complaint_type") not in FLOOD_311_TYPES or not r.get("latitude") or not r.get("longitude"):
            continue
        try:
            t = datetime.fromisoformat(r["created_date"])
        except ValueError:
            continue
        h = (t - T0_LOCAL_NAIVE).total_seconds() / 3600.0
        if 0.0 <= h <= 40.0:
            out.append({"lon": float(r["longitude"]), "lat": float(r["latitude"]), "h": h})
    return out


def auc(score: np.ndarray, label: np.ndarray) -> float | None:
    """ROC AUC (rank-sum): P(score of an impacted asset > score of a non-impacted one)."""
    from scipy.stats import rankdata

    pos, neg = int(label.sum()), int((~label).sum())
    if pos == 0 or neg == 0:
        return None
    r = rankdata(score)
    return round(float((r[label].sum() - pos * (pos + 1) / 2) / (pos * neg)), 4)


def first_crossing(series: np.ndarray, thr: float) -> int | None:
    idx = np.flatnonzero(series >= thr)
    return int(idx[0]) if idx.size else None


def pct(x: float) -> float:
    return round(100.0 * x, 1)


def quantiles_of(vals: list[float]) -> dict[str, float] | None:
    if not vals:
        return None
    a = np.asarray(vals, dtype=float)
    return {"n": int(a.size), "median_h": round(float(np.median(a)), 2), "p25_h": round(float(np.percentile(a, 25)), 2),
            "p75_h": round(float(np.percentile(a, 75)), 2)}


# ── scenes ───────────────────────────────────────────────────────────────────
def load_scene(quantile: str) -> dict[str, Any]:
    from api.server import _load_scene_dict

    return _load_scene_dict(event_id="ida_2021", scenario="S01", quantile=quantile, hour=14, sewer_clogging=0,
                            assimilate_live=False, mode="historical")


def asset_table(scene: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for a in scene["assets"]:
        t = str(a.get("type") or "").lower()
        if t in RADIUS_M and a.get("lon") is not None and a.get("depth_hourly"):
            rows.append({"id": a["id"], "type": t, "name": a.get("name"), "lon": float(a["lon"]), "lat": float(a["lat"]),
                         "depth": np.asarray(a["depth_hourly"], dtype=float)})
    return rows


def attach_311(assets: list[dict[str, Any]], reports: list[dict[str, float]]) -> None:
    rl = np.asarray([r["lon"] for r in reports]); rt = np.asarray([r["lat"] for r in reports])
    rh = np.asarray([r["h"] for r in reports])
    for a in assets:
        near = _hav_m(a["lon"], a["lat"], rl, rt) <= RADIUS_M[a["type"]]
        a["n311"] = int(near.sum())
        a["first311_h"] = float(rh[near].min()) if near.any() else None


def variant_depth(a: dict[str, Any], offset_m: float) -> np.ndarray:
    """Depth series after removing a regional bias: same time course, peak lowered by the offset."""
    d = a["depth"]
    pk = float(d.max())
    if pk <= 0:
        return d
    return d * (max(0.0, pk - offset_m) / pk) if offset_m else d


# ── skill ────────────────────────────────────────────────────────────────────
def score_assets(assets: list[dict[str, Any]], offset_m: float, min_reports: int) -> dict[str, Any]:
    n = len(assets)
    truth = np.asarray([a["n311"] >= min_reports for a in assets])
    dep = [variant_depth(a, offset_m) for a in assets]
    peak = np.asarray([d.max() for d in dep])
    out: dict[str, Any] = {"n_assets": n, "n_impacted_311": int(truth.sum()), "prevalence": round(float(truth.mean()), 4),
                           "rank_auc_peak_depth": auc(peak, truth), "by_type": {}, "by_decision_time": {}}
    for t in sorted({a["type"] for a in assets}):
        sel = np.asarray([a["type"] == t for a in assets])
        out["by_type"][t] = {"n": int(sel.sum()), "n_impacted_311": int(truth[sel].sum()),
                             "rank_auc_peak_depth": auc(peak[sel], truth[sel])}
    for thr_name, thr in (("0.15m", THR_COMPROMISED_M), ("0.30m", THR_IMPASSABLE_M)):
        for h in DECISION_HOURS:
            s0 = h * STEPS_PER_H
            hi = min(144, s0 + FORECAST_HORIZON_H * STEPS_PER_H)
            # forecast issued at T+h: flag assets whose depth reaches thr within the next 12 h (or already has)
            flag = np.asarray([d[: hi + 1].max() >= thr for d in dep])
            hit = int((flag & truth).sum()); fa = int((flag & ~truth).sum()); miss = int((~flag & truth).sum())
            prec = hit / max(hit + fa, 1)
            leads = []
            for a, d, f, tr in zip(assets, dep, flag, truth):
                if f and tr:
                    c = first_crossing(d, thr)
                    if c is not None and a["first311_h"] is not None:
                        leads.append(a["first311_h"] - c / STEPS_PER_H)  # +ve: model crossed before the first report
            ahead = [first_crossing(d, thr) / STEPS_PER_H - h for d, f in zip(dep, flag)
                     if f and first_crossing(d, thr) is not None and first_crossing(d, thr) > s0]
            out["by_decision_time"][f"{thr_name}@T+{h}h"] = {
                "flagged": int(flag.sum()), "recall_311": round(hit / max(hit + miss, 1), 4), "precision_311": round(prec, 4),
                "lift_vs_base_rate": round(prec / max(float(truth.mean()), 1e-9), 2),
                "false_alarm_ratio": round(fa / max(hit + fa, 1), 4),
                "warning_before_threshold_h": quantiles_of(ahead),
                "model_crossing_before_first_311_h": quantiles_of(leads),
                "share_with_ge_3h_lead_over_311": round(float(np.mean([x >= 3 for x in leads])), 3) if leads else None,
            }
    return out


# ── corridors ────────────────────────────────────────────────────────────────
def corridor_report(scene: dict[str, Any], reports: list[dict[str, float]]) -> dict[str, Any]:
    from optimization.cuopt_routing import load_emergency_road_graph, sample_edge_depths

    g = load_emergency_road_graph()
    nodes = g["nodes"]
    nxy = {n["id"]: (n["lon"], n["lat"]) for n in nodes}
    cells = list(scene["flood_cells"])
    depths = np.stack([sample_edge_depths(g, cells, hour=s // STEPS_PER_H, step=s) for s in range(0, 145, STEPS_PER_H)])  # (25, E)
    rl = np.asarray([r["lon"] for r in reports]); rt = np.asarray([r["lat"] for r in reports])
    out = {}
    for name in DOCUMENTED_HIGHWAYS:
        idx = [i for i, e in enumerate(g["edges"]) if e["name"] == name]
        if not idx:
            out[name] = {"scorable": False, "reason": "corridor is not in the 72-node emergency routing graph"}
            continue
        series = depths[:, idx].max(1)  # hourly max over the corridor's edges
        pts = []
        for i in idx:
            e = g["edges"][i]
            (x1, y1), (x2, y2) = nxy[e["u"]], nxy[e["v"]]
            pts += [(x1 + (x2 - x1) * f, y1 + (y2 - y1) * f) for f in (0, 0.25, 0.5, 0.75, 1)]
        d311 = [_hav_m(x, y, rl, rt) <= 400 for x, y in pts]
        near = np.any(d311, axis=0)
        c30, c15 = first_crossing(series, THR_IMPASSABLE_M), first_crossing(series, THR_COMPROMISED_M)
        out[name] = {
            "scorable": True, "n_edges": len(idx), "peak_depth_m": round(float(series.max()), 3),
            "first_h_ge_0.15m": c15, "first_h_ge_0.30m": c30,
            "flagged_impassable_by": {f"T+{h}h": bool(c30 is not None and c30 <= h) for h in DECISION_HOURS},
            "flagged_impassable_by_peak_or_earlier": c30 is not None,
            "n_311_flood_reports_within_400m": int(near.sum()),
            "first_311_h": round(float(np.min([r["h"] for r, n in zip(reports, near) if n])), 2) if near.any() else None,
        }
    return out


def hospital_access(scene: dict[str, Any]) -> dict[str, Any]:
    from optimization.cuopt_routing import solve_flood_aware_dispatch

    first: dict[str, dict[str, Any]] = {}
    per_step = {}
    for h in (3, 6, 9, 12, 14):
        r = solve_flood_aware_dispatch(hour=min(24, h), step=h * STEPS_PER_H, flood_cells=list(scene["flood_cells"]),
                                       vehicle_type="ambulance", intervention_diff=None, root=ROOT)
        bad = [o["name"] for o in r.get("infeasible_orders") or []]
        per_step[f"T+{h}h"] = {"unreachable": bad, "hospitals_reachable_pct": r.get("hospitals_reachable_pct"),
                               "backend": r.get("solver_backend")}
        for o in r.get("infeasible_orders") or []:
            first.setdefault(o["name"], {"first_flagged": f"T+{h}h", "blocking": [b["name"] for b in o.get("blocking_segments", [])][:3]})
    return {"scored": False, "reason": "no documented per-hospital access outcomes exist in the repo; model-only", "per_decision_time": per_step,
            "first_flagged": first}


# ── FloodNet sensors + assimilation ──────────────────────────────────────────
def sensor_block(scene: dict[str, Any], quantile: str) -> dict[str, Any]:
    from api.real_obs import _hourly_scale, _ida_floodnet_peaks, _ida_peak_raster, _sample_raster
    from app.data_bridge import PERCENTILE_SCALE
    from api.server import _load_raw_product_scene
    from telemetry.live_ingestion import fetch_floodnet_real

    data = _load_raw_product_scene(event_id="ida_2021", scenario="S01", quantile="P50", hour=14)
    hs = np.interp(np.arange(145) / STEPS_PER_H, np.arange(25), _hourly_scale(data))
    peaks = _ida_floodnet_peaks()
    arr, _land, b = _ida_peak_raster()
    raster = _sample_raster(arr, b, np.array([p["lon"] for p in peaks]), np.array([p["lat"] for p in peaks]))
    sc = float(PERCENTILE_SCALE[quantile])
    obs = {p["sensor_id"]: np.zeros(145) for p in peaks}
    for s in range(145):
        for r in fetch_floodnet_real(T0_UTC + timedelta(minutes=10 * s), live=False):
            if r.sensor_id in obs:
                obs[r.sensor_id][s] = max(obs[r.sensor_id][s], r.observed_depth_m)
    rows = []
    for p, rv in zip(peaks, raster):
        o = obs[p["sensor_id"]]
        m = rv * sc * hs
        oc, mc = first_crossing(o, THR_IMPASSABLE_M), first_crossing(m, THR_IMPASSABLE_M)
        rows.append({"sensor_id": p["sensor_id"], "obs_peak_m": round(float(o.max()), 3), "model_peak_m": round(float(m.max()), 3),
                     "bias_m": round(float(m.max() - o.max()), 3), "obs_first_h_ge_0.30m": None if oc is None else round(oc / 6, 2),
                     "model_first_h_ge_0.30m": None if mc is None else round(mc / 6, 2)})
    pk_bias = np.asarray([r["bias_m"] for r in rows])
    loo = [round(float(np.delete(pk_bias, i).mean()), 3) for i in range(len(rows))]
    both = [r for r in rows if r["obs_first_h_ge_0.30m"] is not None and r["model_first_h_ge_0.30m"] is not None]
    return {"quantile": quantile, "n_sensors": len(rows), "sensors": rows,
            "peak_rmse_m": round(float(np.sqrt(np.mean(pk_bias**2))), 3), "peak_bias_m": round(float(pk_bias.mean()), 3),
            "loo_bias_m": loo, "loo_bias_range_m": [min(loo), max(loo)],
            "onset_lead_h_model_minus_obs": [round(r["obs_first_h_ge_0.30m"] - r["model_first_h_ge_0.30m"], 2) for r in both],
            "first_floodnet_reading_h": next((round(s / 6, 2) for s in range(145) if any(o[s] > 0 for o in obs.values())), None)}


def assimilation_block(scene: dict[str, Any]) -> dict[str, Any]:
    """Real FloodNet + NOAA tide nudging, scored leave-one-sensor-out at held-out sensors."""
    from api.real_obs import _ida_floodnet_peaks, rasterize_prior
    from telemetry.live_ingestion import (NOISE_FLOOR_M, _lonlat_to_rc, assimilate_live_observations, fetch_floodnet_real,
                                          fetch_noaa_tide_at)

    cells = list(scene["flood_cells"])
    bounds = {"west": -74.26, "south": 40.49, "east": -73.70, "north": 40.92}
    xy = {p["sensor_id"]: (p["lon"], p["lat"]) for p in _ida_floodnet_peaks()}
    out: dict[str, Any] = {"method": "Cressman/EnKF nudging (telemetry.live_ingestion), leave-one-sensor-out", "by_time": {}}
    pairs = []
    for s in range(30, 100, 3):  # T+5h .. T+16.5h, every 30 min
        when = T0_UTC + timedelta(minutes=10 * s)
        fn = [r for r in fetch_floodnet_real(when, live=False) if r.observed_depth_m >= NOISE_FLOOR_M]
        tides = []
        for k in ("battery", "kings_point"):
            try:
                tides.append(fetch_noaa_tide_at(when, k))
            except Exception:  # noqa: BLE001
                pass
        prior = rasterize_prior(cells, s)
        if s in (36, 72, 84):
            out["by_time"][f"T+{s // 6}h"] = {"n_floodnet_reporting": len(fn), "n_tide_stations": len(tides)}
        if len(fn) < 2:
            continue
        for j, held in enumerate(fn):
            others = fn[:j] + fn[j + 1:]
            res = assimilate_live_observations(prior, floodnet=others, tides=tides, bounds=bounds)
            r, c = _lonlat_to_rc(held.lon, held.lat, bounds=bounds, shape=prior.shape)
            pairs.append({"step": s, "obs": held.observed_depth_m, "prior": float(prior[r, c]), "analysis": float(res.h_assimilated[r, c])})
    if not pairs:
        out["status"] = "no_held_out_pairs"
        return out
    o, p, a = (np.asarray([x[k] for x in pairs]) for k in ("obs", "prior", "analysis"))
    out.update(status="ok", n_pairs=len(pairs), steps_with_pairs=sorted({x["step"] for x in pairs}),
               rmse_prior_m=round(float(np.sqrt(np.mean((p - o) ** 2))), 4), rmse_assimilated_m=round(float(np.sqrt(np.mean((a - o) ** 2))), 4),
               bias_prior_m=round(float((p - o).mean()), 4), bias_assimilated_m=round(float((a - o).mean()), 4))
    out["rmse_reduction_pct"] = round(100 * (1 - out["rmse_assimilated_m"] / max(out["rmse_prior_m"], 1e-9)), 1)
    out["note"] = ("FloodNet's first Ida reading is at about T+13h, so there is nothing to assimilate at T+6h; the lift is "
                   "measurable only once sensors start reporting (pairs above). Scored on sensors never used in their own correction.")
    return out


def headline(r: dict[str, Any]) -> dict[str, Any]:
    """The few numbers the Validate drawer shows - every one derived from the audit above, nothing typed in."""
    out: dict[str, Any] = {"corridors": {}, "lifeline_ranking": {}, "hospital_first_flagged": {}}
    for q in QUANTILES:
        sc = {n: c for n, c in r["corridors"][q].items() if c["scorable"]}
        out["corridors"][q] = {
            "documented": list(r["corridors"][q]),
            "n_scorable": len(sc),
            "not_scorable": [n for n, c in r["corridors"][q].items() if not c["scorable"]],
            "flagged_by_T+6h": sum(1 for c in sc.values() if c["flagged_impassable_by"]["T+6h"]),
            "flagged_by_T+14h": sum(1 for c in sc.values() if c["flagged_impassable_by"]["T+14h"]),
            "missed": [n for n, c in sc.items() if not c["flagged_impassable_by_peak_or_earlier"]],
            "detail": [{"name": n, "first_h_ge_0.30m": c["first_h_ge_0.30m"], "peak_m": c["peak_depth_m"],
                        "n_311_within_400m": c["n_311_flood_reports_within_400m"]} for n, c in sc.items()],
        }
        v = r["variants"][f"{q}_raw"]["min1_report"]
        d = v["by_decision_time"]["0.30m@T+14h"]
        d6 = v["by_decision_time"]["0.30m@T+6h"]
        off = r["variants"][f"{q}_offset_in_sample"]["min1_report"]["by_decision_time"]["0.30m@T+14h"]
        out["lifeline_ranking"][q] = {
            "n_assets": v["n_assets"], "base_rate_311": v["prevalence"], "auc": v["rank_auc_peak_depth"],
            "auc_by_type": {t: x["rank_auc_peak_depth"] for t, x in v["by_type"].items()},
            "recall_T+6h": d6["recall_311"], "recall_T+14h": d["recall_311"], "precision_T+14h": d["precision_311"],
            "lift_T+14h": d["lift_vs_base_rate"], "median_lead_vs_first_311_h": (d["model_crossing_before_first_311_h"] or {}).get("median_h"),
            "recall_T+14h_with_in_sample_offset": off["recall_311"],
        }
        out["hospital_first_flagged"][q] = {h: x["first_flagged"] for h, x in r["hospital_access"][q]["first_flagged"].items()}
    fp = r["floodnet_sensors"]["P50"]
    leads = fp["onset_lead_h_model_minus_obs"]
    out["onset_vs_floodnet"] = {"n_sensors_crossing_0.30m": len(leads), "model_early_by_h": leads,
                                "median_model_early_h": round(float(np.median(leads)), 2) if leads else None,
                                "first_floodnet_reading_h": fp["first_floodnet_reading_h"]}
    out["sensors"] = {"peak_rmse_m": fp["peak_rmse_m"], "peak_bias_m": fp["peak_bias_m"], "loo_bias_range_m": fp["loo_bias_range_m"],
                      "n": fp["n_sensors"]}
    a = r["assimilation"]
    out["assimilation"] = {k: a.get(k) for k in ("status", "n_pairs", "rmse_prior_m", "rmse_assimilated_m", "rmse_reduction_pct")}
    out["assimilation"]["first_floodnet_reading_h"] = fp["first_floodnet_reading_h"]
    return out


# ── main ─────────────────────────────────────────────────────────────────────
def run() -> dict[str, Any]:
    reports = load_311_flood()
    scenes = {q: load_scene(q) for q in QUANTILES}
    result: dict[str, Any] = {
        "event": "ida_2021", "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "thresholds_m": {"compromised": THR_COMPROMISED_M, "impassable": THR_IMPASSABLE_M},
        "decision_hours": list(DECISION_HOURS), "forecast_horizon_h": FORECAST_HORIZON_H,
        "provenance": {
            "forcing": "Ida hindcast driven by OBSERVED MRMS QPE: lead times assume a perfect rain forecast, not forecast skill.",
            "ensemble": "P10/P50/P90 = fixed multipliers (0.72/1.0/1.38) on one SFINCS peak field - not independent model runs.",
            "bias_offset": f"+{BIAS_IN_SAMPLE_M} m is the model-minus-FloodNet bias on Ida's own 5 sensors: in-sample, NOT zero-shot, "
                           "NOT a prior-storm offset. A leave-one-sensor-out value is reported beside it.",
            "truth_311": f"{len(reports)} NYC 311 sewer/street-flooding reports (Sept 1-2 2021): reporting proxy, population-biased and lagging.",
            "truth_highways": "BQE, Major Deegan, FDR, Belt Pkwy closures were supplied by the team; no machine-readable source in repo.",
            "truth_hospitals": "none: hospital access is model-only and unscored.",
            "truth_subway": "no per-station breach record in repo; 311 within 250 m is the proxy.",
        },
        "variants": {},
    }
    for q in QUANTILES:
        assets = asset_table(scenes[q])
        attach_311(assets, reports)
        for label, off in (("raw", 0.0), ("offset_in_sample", BIAS_IN_SAMPLE_M)):
            result["variants"][f"{q}_{label}"] = {
                "quantile": q, "offset_m": off, "zero_shot": label == "raw",
                "min1_report": score_assets(assets, off, 1), "min3_reports": score_assets(assets, off, 3),
            }
    result["corridors"] = {q: corridor_report(scenes[q], reports) for q in QUANTILES}
    result["hospital_access"] = {q: hospital_access(scenes[q]) for q in QUANTILES}
    result["floodnet_sensors"] = {q: sensor_block(scenes[q], q) for q in QUANTILES}
    result["assimilation"] = assimilation_block(scenes["P50"])
    obs_peak = [s["obs_peak_m"] for s in result["floodnet_sensors"]["P50"]["sensors"]]
    result["loo_bias_note"] = {"in_sample_bias_m": BIAS_IN_SAMPLE_M, "loo_range_m": result["floodnet_sensors"]["P50"]["loo_bias_range_m"],
                               "n_sensors": len(obs_peak)}
    result["headline"] = headline(result)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, indent=1, default=float))
    return result


def summarize(r: dict[str, Any]) -> None:
    print("\nNYC FloodOps - Ida zero-shot audit (uncalibrated; observed-rain hindcast)\n" + "=" * 78)
    print(f"{'variant':<22}{'AUC':>6}{'recall@T+6h':>13}{'recall@T+14h':>14}{'precision@T+14h':>17}{'lift':>7}{'median lead vs 311':>20}")
    for k, v in r["variants"].items():
        s = v["min1_report"]; a, b = s["by_decision_time"]["0.30m@T+6h"], s["by_decision_time"]["0.30m@T+14h"]
        ld = b["model_crossing_before_first_311_h"]
        tag = "" if v["zero_shot"] else "  (in-sample)"
        print(f"{k + tag:<22}{s['rank_auc_peak_depth'] or 0:>6.2f}{pct(a['recall_311']):>12.1f}%{pct(b['recall_311']):>13.1f}%"
              f"{pct(b['precision_311']):>16.1f}%{b['lift_vs_base_rate']:>7.2f}{(str(ld['median_h']) + ' h') if ld else 'n/a':>20}")
    s = r["variants"]["P50_raw"]["min1_report"]
    print(f"\n311 proxy truth: {s['n_impacted_311']}/{s['n_assets']} lifelines with >=1 flood report (base rate {pct(s['prevalence'])}%)")
    print("\nHighway corridors (impassable >= 0.30 m)   [closure list is team-supplied, unverified]")
    for q in QUANTILES:
        for n, c in r["corridors"][q].items():
            if not c["scorable"]:
                print(f"  {q} {n:<18} not scorable: {c['reason']}")
            else:
                print(f"  {q} {n:<18} peak {c['peak_depth_m']:.2f} m  first>=0.30 m: {c['first_h_ge_0.30m']}h  311 within 400 m: {c['n_311_flood_reports_within_400m']}")
    print("\nHospital access (cuOpt, ambulance) - model-only, unscored")
    for q in QUANTILES:
        print(f"  {q}: " + "; ".join(f"{h}: {v['first_flagged']}" for h, v in r["hospital_access"][q]["first_flagged"].items()))
    fp = r["floodnet_sensors"]["P50"]
    print(f"\nFloodNet (5 sensors): P50 peak RMSE {fp['peak_rmse_m']} m, bias {fp['peak_bias_m']} m; leave-one-out bias {fp['loo_bias_range_m']} m; "
          f"first reading T+{fp['first_floodnet_reading_h']}h")
    a = r["assimilation"]
    if a.get("status") == "ok":
        print(f"Assimilation (leave-one-sensor-out, n={a['n_pairs']}): RMSE {a['rmse_prior_m']} -> {a['rmse_assimilated_m']} m ({a['rmse_reduction_pct']}%)")
    else:
        print("Assimilation:", a.get("status"))
    for k, v in r["provenance"].items():
        print(f"  * {k}: {v}")
    print(f"\nwrote {OUT}")


if __name__ == "__main__":
    summarize(run())
