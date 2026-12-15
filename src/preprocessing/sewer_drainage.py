"""1D-2D subsurface sewer capacity & catch-basin clogging sensitivity.

Models NYC DEP combined-sewer trunk drainage (design storm mm/hr) and
catch-basin grate blockage scenarios that intensify inland pluvial ponding
before coastal surge peaks.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal

import numpy as np

# NYC DEP approximate 5-year design storm conveyance for combined sewer trunks.
DEP_DESIGN_STORM_MM_HR = 44.0

BlockageLevel = Literal[0, 30, 60]

BLOCKAGE_SCENARIOS: dict[int, dict[str, Any]] = {
    0: {
        "label": "0% Clear",
        "description": "Clear maintenance baseline — full grate capacity",
        "capacity_factor": 1.00,
        "cn_delta": 0.0,
        "ponding_surcharge_m": 0.0,
    },
    30: {
        "label": "30% Leaf/Debris",
        "description": "Typical autumn / pre-storm street debris clogging",
        "capacity_factor": 0.70,
        "cn_delta": 4.0,
        "ponding_surcharge_m": 0.08,
    },
    60: {
        "label": "60% Severe Clogging",
        "description": "Compound street ponding trigger — severe grate blockage",
        "capacity_factor": 0.40,
        "cn_delta": 9.0,
        "ponding_surcharge_m": 0.22,
    },
}


@dataclass
class SewerState:
    blockage_pct: int
    design_mm_hr: float
    effective_mm_hr: float
    capacity_factor: float
    cn_sewer_adjusted: float
    ponding_surcharge_m: float
    label: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def resolve_blockage(blockage_pct: int | str) -> int:
    if isinstance(blockage_pct, str):
        digits = "".join(ch for ch in blockage_pct if ch.isdigit())
        blockage_pct = int(digits or 0)
    pct = int(blockage_pct)
    if pct not in BLOCKAGE_SCENARIOS:
        # Snap to nearest supported scenario
        pct = min(BLOCKAGE_SCENARIOS.keys(), key=lambda k: abs(k - pct))
    return pct


def sewer_state(
    blockage_pct: int | str = 0,
    *,
    base_cn: float = 85.0,
    design_mm_hr: float = DEP_DESIGN_STORM_MM_HR,
) -> SewerState:
    pct = resolve_blockage(blockage_pct)
    cfg = BLOCKAGE_SCENARIOS[pct]
    effective = float(design_mm_hr) * float(cfg["capacity_factor"])
    cn = float(np.clip(base_cn + float(cfg["cn_delta"]), 30.0, 98.0))
    return SewerState(
        blockage_pct=pct,
        design_mm_hr=float(design_mm_hr),
        effective_mm_hr=round(effective, 2),
        capacity_factor=float(cfg["capacity_factor"]),
        cn_sewer_adjusted=round(cn, 2),
        ponding_surcharge_m=float(cfg["ponding_surcharge_m"]),
        label=str(cfg["label"]),
    )


def apply_catch_basin_clogging(
    depth: np.ndarray,
    *,
    blockage_pct: int | str = 0,
    rain_mm_hr: float | np.ndarray | None = None,
    low_lying_mask: np.ndarray | None = None,
    base_cn: float = 85.0,
) -> dict[str, Any]:
    """Intensify inland pluvial ponding under catch-basin clogging.

    Returns adjusted depth grid plus ``cn_sewer_adjusted`` / surcharge metadata.
    Ponding increases monotonically: 0% < 30% < 60%.
    """
    h = np.asarray(depth, dtype=np.float32).copy()
    state = sewer_state(blockage_pct, base_cn=base_cn)

    if rain_mm_hr is None:
        rain = np.full(h.shape, 25.0, dtype=np.float32)
    elif np.ndim(rain_mm_hr) == 0:
        rain = np.full(h.shape, float(rain_mm_hr), dtype=np.float32)
    else:
        rain = np.asarray(rain_mm_hr, dtype=np.float32)
        if rain.shape != h.shape:
            rain = np.full(h.shape, float(np.nanmean(rain)), dtype=np.float32)

    if low_lying_mask is None:
        # Approximate low-lying basins: already-wet or shallow prior cells
        low_lying_mask = (h >= 0.02) | (rain >= 15.0)
    mask = np.asarray(low_lying_mask, dtype=bool)

    # Excess rainfall beyond remaining sewer capacity becomes street ponding.
    excess_mm_hr = np.maximum(0.0, rain - state.effective_mm_hr)
    # Convert excess intensity to depth increment (≈ 12-min street storage window)
    excess_depth = (excess_mm_hr / 1000.0) * 0.20  # hours of storage proxy
    surcharge = float(state.ponding_surcharge_m)

    delta = np.zeros_like(h)
    delta[mask] = excess_depth[mask] + surcharge * (0.55 + 0.45 * np.clip(h[mask] / 0.5, 0.0, 1.0))
    # Mild citywide background so Queens/Brooklyn/LM inland cells respond even if dry prior
    inland_boost = surcharge * 0.35 * (1.0 - state.capacity_factor)
    delta += inland_boost

    h_adj = np.clip(h + delta, 0.0, None).astype(np.float32)
    return {
        "depth_adjusted": h_adj,
        "delta_depth": delta.astype(np.float32),
        "cn_sewer_adjusted": state.cn_sewer_adjusted,
        "ponding_surcharge_m": state.ponding_surcharge_m,
        "effective_mm_hr": state.effective_mm_hr,
        "blockage_pct": state.blockage_pct,
        "label": state.label,
        "mean_delta_m": float(delta.mean()),
        "max_delta_m": float(delta.max()),
        "state": state.to_dict(),
    }


def clogging_sensitivity_curve(
    depth: np.ndarray,
    *,
    rain_mm_hr: float = 35.0,
) -> dict[str, Any]:
    """Compare 0/30/60% blockage mean ponding for UI / tests."""
    out: dict[str, Any] = {}
    for pct in (0, 30, 60):
        res = apply_catch_basin_clogging(depth, blockage_pct=pct, rain_mm_hr=rain_mm_hr)
        out[str(pct)] = {
            "mean_depth_m": float(np.mean(res["depth_adjusted"])),
            "mean_delta_m": res["mean_delta_m"],
            "cn_sewer_adjusted": res["cn_sewer_adjusted"],
            "ponding_surcharge_m": res["ponding_surcharge_m"],
        }
    assert out["0"]["mean_depth_m"] <= out["30"]["mean_depth_m"] <= out["60"]["mean_depth_m"]
    return out
