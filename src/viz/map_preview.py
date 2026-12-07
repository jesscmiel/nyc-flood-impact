"""Map preview helpers for ensemble COG overlays (Folium / PNG)."""

from __future__ import annotations

import base64
import io
from pathlib import Path
from typing import Any

import numpy as np

from viz.ensemble_layers import (
    PercentileKey,
    load_depth_array,
    resolve_percentile_cog,
)


def rgba_overlay_from_depth(
    depth: np.ndarray,
    *,
    dry_threshold: float = 0.05,
    vmin: float = 0.05,
    vmax: float = 3.0,
) -> np.ndarray:
    """Return HxWx4 uint8 RGBA for a depth array (nan = transparent)."""
    rgba = np.zeros((*depth.shape, 4), dtype=np.uint8)
    valid = np.isfinite(depth) & (depth >= dry_threshold)
    if not valid.any():
        return rgba
    # Teal → amber → crimson ramp
    t = np.clip((depth - vmin) / max(vmax - vmin, 1e-6), 0.0, 1.0)
    r = (40 + 180 * t).astype(np.uint8)
    g = (140 - 100 * t).astype(np.uint8)
    b = (160 - 120 * t).astype(np.uint8)
    rgba[valid, 0] = r[valid]
    rgba[valid, 1] = g[valid]
    rgba[valid, 2] = b[valid]
    rgba[valid, 3] = 200
    return rgba


def depth_overlay_data_uri(
    percentile: PercentileKey | str = "P50",
    *,
    root: Path | None = None,
) -> dict[str, Any]:
    """Build a data-URI PNG overlay + path metadata for the active percentile."""
    from pathlib import Path as _Path

    root = root or _Path(__file__).resolve().parents[2]
    depth, meta, cog_path = load_depth_array(percentile, root=root)
    rgba = rgba_overlay_from_depth(depth)
    buf = io.BytesIO()
    try:
        from PIL import Image

        Image.fromarray(rgba, mode="RGBA").save(buf, format="PNG")
    except Exception:
        # Minimal PNG-less fallback for headless tests: report array stats only.
        return {
            "cog_path": str(cog_path),
            "percentile": str(percentile).upper(),
            "data_uri": None,
            "shape": list(depth.shape),
            "wet_fraction": float(np.isfinite(depth).mean()),
            "bounds": meta.get("bounds"),
        }
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return {
        "cog_path": str(cog_path),
        "percentile": str(percentile).upper(),
        "data_uri": f"data:image/png;base64,{b64}",
        "shape": list(depth.shape),
        "bounds": meta.get("bounds"),
    }


def active_cog_for_ui(percentile: str, *, root: Path | None = None) -> str:
    root = root or Path(__file__).resolve().parents[2]
    return str(resolve_percentile_cog(percentile, root=root))
