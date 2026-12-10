"""NVIDIA Agentic Decision Support — the NYC FloodOps Ops Copilot.

``answer_query`` turns one operator question into a grounded answer plus executable UI actions.

* The **grounded engine** (always runs, no network, no key) reads the exact numbers of the active scene —
  KPIs, HAZUS sector losses, per-asset depth at the selected timeline step, cuOpt unreachable facilities,
  Cosmos observations and Validate bias/RMSE — and composes the answer from them.
* When ``NVIDIA_API_KEY`` (or a local NIM at ``NIM_BASE_URL``) is configured, the same evidence is sent to NVIDIA
  NIM for a natural-language answer. The model can only *choose* among the engine's evidence ids and candidate
  actions, so every citation and every executable action is one the engine produced. Any NIM failure falls back
  to the grounded answer — the copilot never errors because the network or a key is missing.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Callable

import httpx

NIM_URL_DEFAULT = "https://integrate.api.nvidia.com/v1/chat/completions"
NIM_MODEL_DEFAULT = "nvidia/llama-3.3-nemotron-super-49b-v1"
NIM_TIMEOUT_S = 12.0

ASSET_THRESHOLD_M = 0.15
LIFELINES = ("hospital", "substation", "subway")
LIFELINE_LABEL = {"hospital": "hospital", "substation": "substation", "subway": "subway entrance"}


# ── scene helpers ────────────────────────────────────────────────────────────
def _depth_at(a: dict[str, Any], step: int) -> float:
    arr = a.get("depth_hourly") or a.get("hourly_depth_m")
    if not arr:
        return float(a.get("depth_m") or a.get("peak_depth_m") or 0.0)
    return float(arr[max(0, min(len(arr) - 1, step))] or 0.0)


def step_label(step: int, mode: str) -> str:
    mins = step * 10
    if mode == "live":
        return f"+{mins}m"
    h, m = divmod(mins, 60)
    return f"T+{h}h{m:02d}m" if m else f"T+{h}h"


def _title(name: str) -> str:
    return name if name != name.upper() else name.title()


def _usd(v: float | None) -> str:
    v = float(v or 0.0)
    if v >= 1e9:
        return f"${v / 1e9:.2f}B"
    if v >= 1e6:
        return f"${v / 1e6:.1f}M"
    if v >= 1e3:
        return f"${v / 1e3:.0f}K"
    return f"${v:.0f}"


def _musd(v: float | None) -> str:
    return _usd(float(v or 0.0) * 1e6)


def _lifeline_rows(scene: dict[str, Any], step: int) -> list[dict[str, Any]]:
    rows = []
    for a in scene.get("assets") or []:
        t = str(a.get("type") or "").lower()
        if t not in LIFELINES or a.get("lon") is None or a.get("lat") is None:
            continue
        rows.append(
            {
                "id": a["id"],
                "name": _title(str(a.get("name") or a["id"])),
                "type": t,
                "depth_m": round(_depth_at(a, step), 2),
                "peak_m": round(float(a.get("peak_depth_m") or 0.0), 2),
                "damage_usd": float(a.get("damage_usd") or 0.0),
                "borough": a.get("borough_name") or "",
            }
        )
    return rows


def build_context(
    scene: dict[str, Any],
    *,
    mode: str,
    event_id: str,
    quantile: str,
    sewer: int,
    step: int,
    selected_asset_id: str | None,
    dispatch: dict[str, Any] | None = None,
    dispatch_error: str | None = None,
    cosmos_obs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compact, numeric operational snapshot. This — and only this — is what answers are grounded in."""
    kpis = scene.get("kpis") or {}
    loss = scene.get("loss") or {}
    vm = scene.get("validation_metrics") or {}
    lifelines = _lifeline_rows(scene, step)
    breaches = sorted(
        (r for r in lifelines if r["depth_m"] >= ASSET_THRESHOLD_M), key=lambda r: -r["depth_m"]
    )[:8]
    hospitals_wet = [r for r in lifelines if r["type"] == "hospital" and r["depth_m"] >= ASSET_THRESHOLD_M]
    by_type = {
        t: sum(1 for r in lifelines if r["type"] == t and r["depth_m"] >= ASSET_THRESHOLD_M) for t in LIFELINES
    }
    flooded_by_step = kpis.get("flooded_arterials_by_step") or []
    arterials = (
        int(flooded_by_step[max(0, min(len(flooded_by_step) - 1, step))])
        if flooded_by_step
        else int(kpis.get("flooded_arterials_total") or 0)
    )
    sectors = {
        k: {"label": v.get("label", k), "musd": v.get("musd"), "n_damaged": v.get("n_damaged")}
        for k, v in (loss.get("sectors") or {}).items()
    }
    selected = None
    if selected_asset_id:
        for a in scene.get("assets") or []:
            if a.get("id") == selected_asset_id:
                selected = {
                    "id": a["id"],
                    "name": _title(str(a.get("name") or a["id"])),
                    "type": a.get("type"),
                    "depth_m": round(_depth_at(a, step), 2),
                    "peak_m": round(float(a.get("peak_depth_m") or 0.0), 2),
                    "damage_usd": float(a.get("damage_usd") or 0.0),
                    "damage_ratio": a.get("damage_ratio"),
                }
                break
    unreachable = [
        {
            "id": o.get("id"),
            "name": o.get("name"),
            "reason": o.get("reason"),
            "blocking": [b.get("name") for b in (o.get("blocking_segments") or [])][:3],
        }
        for o in ((dispatch or {}).get("infeasible_orders") or [])
    ]
    cosmos = [
        {
            "camera": o.get("camera_id") or o.get("route_id"),
            "frame_type": o.get("frame_type"),
            "depth_m": o.get("estimated_depth_m") or o.get("depth_m"),
            "status": o.get("status"),
        }
        for o in (cosmos_obs or [])[:5]
    ]
    return {
        "mode": mode,
        "event_id": event_id,
        "quantile": quantile,
        "sewer_blockage": sewer,
        "step_idx": step,
        "time_label": step_label(step, mode),
        "scenario_label": f"{'Live' if mode == 'live' else 'Ida'} · {step_label(step, mode)} · {quantile} · Sewer {sewer}%",
        "kpis": {
            "estimated_loss_musd": kpis.get("estimated_loss_million_usd"),
            "exposed_buildings": kpis.get("exposed_buildings"),
            "severe_structural": kpis.get("severe_structural"),
            "peak_depth_m": kpis.get("peak_depth_m"),
            "mean_wet_depth_m": kpis.get("mean_wet_depth_m"),
            "wet_fraction": kpis.get("wet_fraction"),
            "flooded_arterials_now": arterials,
            "flooded_arterials_peak": kpis.get("flooded_arterials_total"),
        },
        "loss": {
            "total_musd": loss.get("total_musd"),
            "sectors": sectors,
            "bias_adjusted_total_musd": (loss.get("bias_adjusted") or {}).get("total_musd"),
            "depth_bias_m": (loss.get("bias_adjusted") or {}).get("depth_bias_m"),
        },
        "breaches": breaches,
        "compromised": {"by_type": by_type, "hospitals": hospitals_wet[:6]},
        "dispatch": None
        if dispatch is None
        else {
            "backend": dispatch.get("solver_backend"),
            "vehicle": dispatch.get("vehicle_type"),
            "h_max_m": dispatch.get("h_max_m"),
            "hospitals_reachable_pct": dispatch.get("hospitals_reachable_pct"),
            "detour_delay_min": dispatch.get("detour_delay_min"),
            "blocked_segments": dispatch.get("blocked_segments_count"),
            "unreachable": unreachable,
            "blocked_corridors": [
                {"name": c.get("name"), "depth_m": c.get("depth_m")} for c in (dispatch.get("blocked_corridors") or [])[:4]
            ],
        },
        "dispatch_error": dispatch_error,
        "cosmos": {"n_observations": len(cosmos), "observations": cosmos},
        "validate": {
            "rmse_m": vm.get("rmse_m"),
            "bias_m": vm.get("bias_m"),
            "mae_m": vm.get("mae_m"),
            "n_floodnet": vm.get("n_floodnet"),
            "n_311": vm.get("n_311"),
            "csi_0_15": vm.get("csi_0_15"),
            "pod_0_15": vm.get("pod_0_15"),
        },
        "selected_asset": selected,
    }


# ── intents ──────────────────────────────────────────────────────────────────
INTENTS: list[tuple[str, re.Pattern[str]]] = [
    ("compare", re.compile(r"\b(compare|versus|vs\.?|p10|p50|p90|worst[- ]case|stress|sewer\w*|clog\w*|blockage|scenarios?)\b", re.I)),
    ("access", re.compile(r"\b(ambulance|access|reach|unreachable|hospital|dispatch|route|detour|cuopt|swift)\b", re.I)),
    ("verify", re.compile(r"\b(cosmos|camera|cam|cams|vision|vlm|verify|street|streets|really|actually|confirm|photo|footage)\b", re.I)),
    ("trust", re.compile(r"\b(trust|valid|accura|rmse|bias|error|sensor|floodnet|reliab|confiden)\b", re.I)),
    ("intervene", re.compile(r"\b(intervene|interventions?|reduce|mitigat|recommend|should|action|priorit|do now|right now|deploy)\b", re.I)),
    ("loss", re.compile(r"\b(loss|damage|cost|dollar|\$|hazus|breach|summar|overview|peak|brief)\b", re.I)),
]


def classify_intent(message: str, has_selection: bool) -> str:
    if has_selection and re.search(r"\b(this|selected|asset|it)\b", message, re.I):
        return "asset"
    for name, rx in INTENTS:
        if rx.search(message):
            return name
    return "loss"


# ── grounded engine ──────────────────────────────────────────────────────────
class _Draft:
    def __init__(self) -> None:
        self.bullets: list[str] = []
        self.evidence: dict[str, dict[str, str]] = {}
        self.actions: list[dict[str, Any]] = []
        self.headline = ""

    def cite(self, key: str, label: str, value: str, source: str) -> str:
        self.evidence[key] = {"id": key, "label": label, "value": value, "source": source}
        return key

    def act(self, payload: dict[str, Any]) -> None:
        payload = dict(payload)
        payload["id"] = f"act{len(self.actions) + 1}"
        self.actions.append(payload)


def _breach_line(r: dict[str, Any]) -> str:
    return f"{r['name']} ({LIFELINE_LABEL.get(r['type'], r['type'])}) {r['depth_m']:.2f} m"


def _loss_block(ctx: dict[str, Any], d: _Draft) -> None:
    loss, k = ctx["loss"], ctx["kpis"]
    sec = loss["sectors"]
    parts = ", ".join(f"{v['label']} {_musd(v['musd'])}" for v in sec.values())
    d.cite("loss", "HAZUS-style loss at forecast peak", f"{_musd(loss['total_musd'])} ({parts})", "scene.loss")
    d.bullets.append(f"Estimated loss {_musd(loss['total_musd'])} — {parts}.")
    if loss.get("bias_adjusted_total_musd") is not None:
        d.cite(
            "loss_adj",
            "Bias-adjusted loss",
            f"{_musd(loss['bias_adjusted_total_musd'])} (FloodNet depth bias {loss.get('depth_bias_m')} m removed)",
            "scene.loss.bias_adjusted",
        )
        d.bullets.append(
            f"Bias-adjusted to FloodNet sensors: {_musd(loss['bias_adjusted_total_musd'])} (model depth bias {loss.get('depth_bias_m')} m)."
        )
    d.cite(
        "kpi",
        f"Flood state at {ctx['time_label']}",
        f"{k['flooded_arterials_now']} flooded arterials, peak depth {k['peak_depth_m']} m, {k['exposed_buildings']} exposed buildings",
        "scene.kpis",
    )


def _breach_block(ctx: dict[str, Any], d: _Draft, n: int = 3) -> None:
    top = ctx["breaches"][:n]
    if not top:
        d.bullets.append(f"No lifeline is above the {ASSET_THRESHOLD_M} m compromise threshold at {ctx['time_label']}.")
        return
    d.cite("breaches", f"Top lifeline breaches at {ctx['time_label']}", "; ".join(_breach_line(r) for r in top), "scene.assets")
    d.bullets.append("Top breaches: " + "; ".join(_breach_line(r) for r in top) + ".")
    for r in top[:2]:
        d.act({"type": "select_asset", "asset_id": r["id"], "label": f"Inspect {r['name']} ({r['depth_m']:.2f} m)"})


def _dispatch_block(ctx: dict[str, Any], d: _Draft) -> None:
    dp = ctx["dispatch"]
    if dp is None:
        why = ctx.get("dispatch_error") or "cuOpt dispatch result not available for this scene"
        d.bullets.append(f"cuOpt dispatch could not be computed here ({why}); open cuOpt Dispatch to retry.")
        d.act({"type": "open_dispatch", "vehicle_profile": "ambulance", "label": "Open cuOpt Dispatch"})
        return
    unreach = dp["unreachable"]
    d.cite(
        "dispatch",
        f"cuOpt ({dp['backend']}) · {dp['vehicle']} · safe depth {dp['h_max_m']} m · no intervention",
        f"{dp['hospitals_reachable_pct']}% hospitals reachable, {float(dp['detour_delay_min'] or 0):+.1f} min detour, {dp['blocked_segments']} blocked segments",
        "POST /api/routing/optimize",
    )
    if unreach:
        names = ", ".join(u["name"] for u in unreach)
        d.bullets.append(f"{len(unreach)} hospital(s) lose {dp['vehicle'].replace('_', ' ')} access: {names}.")
        for u in unreach[:2]:
            if u["blocking"]:
                d.bullets.append(f"{u['name']}: blocked at {', '.join(b for b in u['blocking'] if b)}.")
    else:
        d.bullets.append(f"All dispatch hospitals remain reachable for the {dp['vehicle'].replace('_', ' ')} profile.")
    if (dp["blocked_segments"] or 0) == 0:
        d.bullets.append(f"{dp['hospitals_reachable_pct']}% of dispatch hospitals reachable; no arterial segment is above the {dp['h_max_m']} m limit.")
    else:
        d.bullets.append(
            f"{dp['hospitals_reachable_pct']}% of dispatch hospitals reachable; flood detour {float(dp['detour_delay_min'] or 0):+.1f} min across {dp['blocked_segments']} blocked segments."
        )
    if unreach:
        d.act({"type": "open_dispatch", "vehicle_profile": "swift_water", "label": "Dispatch swift-water truck (higher wading limit)"})
    d.act({"type": "open_dispatch", "vehicle_profile": "ambulance", "label": "Open cuOpt · Ambulance routes"})


def _compare_block(ctx: dict[str, Any], d: _Draft, cmp: dict[str, Any] | None) -> None:
    if not cmp:
        d.bullets.append("Scenario comparison data is not available for this scene.")
        return
    a, b = cmp["base"], cmp["alt"]
    label_a, label_b = cmp["base_label"], cmp["alt_label"]
    d.cite(
        "compare",
        f"{label_a} vs {label_b} at {ctx['time_label']}",
        f"loss {_musd(a['loss_musd'])} → {_musd(b['loss_musd'])}; wet lifelines {a['wet_lifelines']} → {b['wet_lifelines']}; "
        f"peak depth {a['peak_depth_m']} m → {b['peak_depth_m']} m",
        "GET /api/scene (cached)",
    )
    dl = (b["loss_musd"] or 0) - (a["loss_musd"] or 0)
    d.bullets.append(
        f"{label_a} → {label_b}: loss {_musd(a['loss_musd'])} → {_musd(b['loss_musd'])} ({'+' if dl >= 0 else '−'}{_musd(abs(dl))})."
    )
    d.bullets.append(f"Compromised lifelines {a['wet_lifelines']} → {b['wet_lifelines']}; flooded arterials {a['arterials']} → {b['arterials']}.")
    d.bullets.append(f"Peak depth {a['peak_depth_m']} m → {b['peak_depth_m']} m; exposed buildings {a['exposed']} → {b['exposed']}.")
    d.act(
        {
            "type": "set_scenario",
            "quantile": cmp["alt_quantile"],
            "sewer_blockage": cmp["alt_sewer"],
            "step_idx": ctx["step_idx"],
            "label": f"Switch map to {label_b}",
        }
    )


def grounded_answer(message: str, ctx: dict[str, Any], intent: str, cmp: dict[str, Any] | None = None) -> _Draft:
    d = _Draft()
    k = ctx["kpis"]
    t = ctx["time_label"]
    if intent == "asset" and ctx["selected_asset"]:
        s = ctx["selected_asset"]
        d.headline = f"{s['name']} is at {s['depth_m']:.2f} m at {t} (forecast peak {s['peak_m']:.2f} m)."
        d.cite("asset", s["name"], f"{s['depth_m']:.2f} m now, {s['peak_m']:.2f} m peak, damage {_usd(s['damage_usd'])}", "scene.assets")
        d.bullets += [
            f"Depth now {s['depth_m']:.2f} m; peak {s['peak_m']:.2f} m.",
            f"Estimated damage at peak {_usd(s['damage_usd'])}" + (f" ({float(s['damage_ratio']) * 100:.0f}% of exposed value)." if s.get("damage_ratio") else "."),
        ]
        d.act({"type": "select_asset", "asset_id": s["id"], "label": f"Fly to {s['name']}"})
        if s["type"] == "hospital":
            d.act({"type": "open_dispatch", "vehicle_profile": "ambulance", "label": "Check ambulance access"})
    elif intent == "access":
        n = len(ctx["dispatch"]["unreachable"]) if ctx["dispatch"] else 0
        hw = ctx["compromised"]["by_type"]["hospital"]
        d.headline = (
            f"{n} hospital(s) lose {ctx['dispatch']['vehicle'].replace('_', ' ')} access at {t}; {hw} hospital site(s) are wetted above {ASSET_THRESHOLD_M} m."
            if ctx["dispatch"]
            else f"Hospital access could not be solved at {t}."
        )
        _dispatch_block(ctx, d)
        if ctx["compromised"]["hospitals"]:
            h = ctx["compromised"]["hospitals"][0]
            d.act({"type": "select_asset", "asset_id": h["id"], "label": f"Inspect {h['name']} ({h['depth_m']:.2f} m)"})
    elif intent == "compare":
        d.headline = "Scenario comparison at the current timeline step."
        _compare_block(ctx, d, cmp)
    elif intent == "verify":
        c = ctx["cosmos"]
        d.headline = "Cosmos-Reason2 verifies street flooding from camera and field frames."
        if c["n_observations"]:
            d.cite("cosmos", "Recent Cosmos VLM observations", f"{c['n_observations']} observation(s) assimilated", "vision.cosmos_frames")
            d.bullets.append(f"{c['n_observations']} recent Cosmos observation(s) are feeding the assimilation.")
        else:
            d.bullets.append("No Cosmos observation has been assimilated yet this session — run an analysis to verify depth on the street.")
        if ctx["breaches"]:
            d.bullets.append(f"Verify first near {ctx['breaches'][0]['name']} ({ctx['breaches'][0]['depth_m']:.2f} m forecast).")
        d.act({"type": "open_cosmos", "label": "Open Cosmos Live Cams · verify street flooding"})
    elif intent == "trust":
        v = ctx["validate"]
        d.headline = f"Model is benchmarked against {v['n_floodnet']} FloodNet sensors and {v['n_311']} 311 reports."
        d.cite(
            "validate",
            "Validate metrics",
            f"RMSE {v['rmse_m']} m, bias {v['bias_m']} m, MAE {v['mae_m']} m; CSI@0.15 m {v['csi_0_15']}, POD@0.15 m {v['pod_0_15']}",
            "scene.validation_metrics",
        )
        d.bullets += [
            f"Depth error vs FloodNet: RMSE {v['rmse_m']} m, bias {v['bias_m']} m (positive = model too deep).",
            f"Skill at 0.15 m: CSI {v['csi_0_15']}, POD {v['pod_0_15']}.",
        ]
        if ctx["loss"].get("bias_adjusted_total_musd") is not None:
            d.bullets.append(
                f"Loss is {_musd(ctx['loss']['total_musd'])} raw vs {_musd(ctx['loss']['bias_adjusted_total_musd'])} bias-adjusted — treat the raw figure as an upper bound."
            )
        d.act({"type": "open_validation", "label": "Open Validate · ensemble verification"})
    elif intent == "intervene":
        d.headline = f"Priorities at {t}: protect the deepest lifelines, keep hospital access open, verify on the street."
        _breach_block(ctx, d, 2)
        if ctx["dispatch"]:
            dp = ctx["dispatch"]
            if dp["unreachable"]:
                d.bullets.append(
                    f"Pre-stage swift-water trucks for {', '.join(u['name'] for u in dp['unreachable'][:2])} — ambulances are cut off ({dp['h_max_m']} m limit)."
                )
                d.act({"type": "open_dispatch", "vehicle_profile": "swift_water", "label": "Dispatch swift-water truck"})
            if dp["blocked_corridors"]:
                bc = dp["blocked_corridors"][0]
                d.bullets.append(f"Close/reroute {bc['name']} ({bc['depth_m']} m); cuOpt routes already avoid {dp['blocked_segments']} blocked segments.")
            d.cite("dispatch", f"cuOpt · {dp['vehicle']}", f"{dp['hospitals_reachable_pct']}% hospitals reachable, +{dp['detour_delay_min']} min", "POST /api/routing/optimize")
        d.bullets.append("Confirm depths with Cosmos street cameras before committing crews.")
        d.act({"type": "open_cosmos", "label": "Verify with Cosmos Live Cams"})
        if cmp:
            d.act(
                {
                    "type": "set_scenario",
                    "quantile": cmp["alt_quantile"],
                    "sewer_blockage": cmp["alt_sewer"],
                    "step_idx": ctx["step_idx"],
                    "label": f"Stress-test: {cmp['alt_label']}",
                }
            )
    elif intent == "loss" and not ctx["breaches"] and not (ctx["loss"]["total_musd"] or 0):
        d.headline = f"No flood damage is forecast at {t} ({ctx['quantile']}, sewer {ctx['sewer_blockage']}%): no lifeline is above {ASSET_THRESHOLD_M} m."
        d.cite("kpi", f"Flood state at {t}", f"{k['flooded_arterials_now']} flooded arterials, peak depth {k['peak_depth_m']} m", "scene.kpis")
        d.bullets += [
            f"Estimated loss {_musd(ctx['loss']['total_musd'])}; {k['flooded_arterials_now']} flooded arterials; peak depth {k['peak_depth_m']} m.",
            "Move the timeline later in the nowcast window or stress-test P90 / sewer blockage to see where risk appears.",
        ]
        d.act({"type": "set_scenario", "quantile": "P90", "sewer_blockage": max(ctx["sewer_blockage"], 30), "step_idx": ctx["step_idx"], "label": "Stress-test: P90 · sewer 30%"})
    else:  # loss / summary
        d.headline = (
            f"At {t} ({ctx['quantile']}, sewer {ctx['sewer_blockage']}%): {_musd(ctx['loss']['total_musd'])} estimated loss, "
            f"{k['flooded_arterials_now']} flooded arterials, {sum(ctx['compromised']['by_type'].values())} compromised lifelines."
        )
        _loss_block(ctx, d)
        _breach_block(ctx, d)
        d.act({"type": "open_dispatch", "vehicle_profile": "ambulance", "label": "Check hospital access (cuOpt)"})
    # always offer a peak-step jump in Historical when the user is not at peak
    if ctx["mode"] == "historical" and ctx["step_idx"] != 84 and intent in ("loss", "intervene"):
        d.act(
            {
                "type": "set_scenario",
                "quantile": ctx["quantile"],
                "sewer_blockage": ctx["sewer_blockage"],
                "step_idx": 84,
                "label": "Jump to forecast peak (T+14h)",
            }
        )
    return d


def _action_payload(a: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in a.items() if v is not None}


# ── NVIDIA NIM ───────────────────────────────────────────────────────────────
def nim_config() -> dict[str, str] | None:
    key = (os.environ.get("NVIDIA_API_KEY") or os.environ.get("NGC_API_KEY") or "").strip()
    base = (os.environ.get("NIM_BASE_URL") or "").strip()
    if not key and not base:
        return None
    url = base.rstrip("/") + "/chat/completions" if base and not base.endswith("/chat/completions") else (base or NIM_URL_DEFAULT)
    return {"key": key, "url": url, "model": (os.environ.get("NIM_MODEL") or NIM_MODEL_DEFAULT).strip()}


def _post_nim(cfg: dict[str, str], messages: list[dict[str, str]]) -> str:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if cfg["key"]:
        headers["Authorization"] = f"Bearer {cfg['key']}"
    r = httpx.post(
        cfg["url"],
        headers=headers,
        json={"model": cfg["model"], "messages": messages, "temperature": 0.2, "max_tokens": 700, "stream": False},
        timeout=NIM_TIMEOUT_S,
    )
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


# Overridable in tests.
nim_transport: Callable[[dict[str, str], list[dict[str, str]]], str] = _post_nim


def _parse_json(text: str) -> dict[str, Any]:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    m = re.search(r"\{.*\}", text, flags=re.S)
    if not m:
        raise ValueError("no JSON object in NIM reply")
    return json.loads(m.group(0))


def nim_refine(message: str, ctx: dict[str, Any], d: _Draft, cfg: dict[str, str]) -> dict[str, Any]:
    system = (
        "You are the NYC FloodOps Ops Copilot for emergency operators. Answer ONLY from the JSON context and evidence "
        "provided; never invent assets, depths or dollar figures. Be crisp. Reply with ONE JSON object: "
        '{"answer": string (<=2 sentences), "takeaways": [string] (2-5 short bullets using exact numbers from the context), '
        '"citation_ids": [ids from evidence], "action_ids": [ids from candidate_actions, best first, max 3]}.'
    )
    user = json.dumps(
        {
            "question": message,
            "context": ctx,
            "evidence": list(d.evidence.values()),
            "candidate_actions": [{"id": a["id"], "label": a["label"], "type": a["type"]} for a in d.actions],
        },
        default=str,
    )
    raw = nim_transport(cfg, [{"role": "system", "content": system}, {"role": "user", "content": user}])
    out = _parse_json(raw)
    answer = str(out.get("answer") or "").strip()
    if not answer:
        raise ValueError("empty NIM answer")
    return {
        "answer": answer,
        "takeaways": [str(x) for x in (out.get("takeaways") or [])][:5],
        "citation_ids": [str(x) for x in (out.get("citation_ids") or [])],
        "action_ids": [str(x) for x in (out.get("action_ids") or [])],
    }


# ── entry point ──────────────────────────────────────────────────────────────
def answer_query(
    message: str,
    ctx: dict[str, Any],
    *,
    intent: str | None = None,
    compare: dict[str, Any] | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    intent = intent or classify_intent(message, bool(ctx.get("selected_asset")))
    d = grounded_answer(message, ctx, intent, compare)
    engine, engine_note = "grounded-fallback", None
    answer, takeaways = d.headline, d.bullets
    cite_ids, action_ids = list(d.evidence), [a["id"] for a in d.actions]
    cfg = nim_config()
    if cfg is not None:
        try:
            r = nim_refine(message, ctx, d, cfg)
            answer = r["answer"]
            takeaways = r["takeaways"] or d.bullets
            cite_ids = [c for c in r["citation_ids"] if c in d.evidence] or cite_ids
            picked = [a for a in r["action_ids"] if a in action_ids]
            action_ids = picked or action_ids
            engine = f"nvidia-nim:{cfg['model']}"
        except Exception as exc:  # network, auth, schema — never surface as a failure
            engine_note = f"NIM unavailable ({type(exc).__name__}); served by grounded engine"
    by_id = {a["id"]: a for a in d.actions}
    return {
        "answer": answer,
        "takeaways": takeaways,
        "citations": [d.evidence[c] for c in cite_ids if c in d.evidence],
        "recommended_actions": [_action_payload(by_id[i]) for i in action_ids if i in by_id][:4],
        "intent": intent,
        "engine": engine,
        "engine_note": engine_note,
        "context": {
            "scenario_label": ctx["scenario_label"],
            "mode": ctx["mode"],
            "step_idx": ctx["step_idx"],
            "quantile": ctx["quantile"],
            "sewer_blockage": ctx["sewer_blockage"],
        },
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }
