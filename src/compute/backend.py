"""NVIDIA-ready compute abstraction with seamless Mac CPU fallback.

Detects ``cupy`` / ``cudf`` / ``cuspatial`` / ``torch.cuda`` at runtime and
exposes a uniform ``ComputeContext`` for array math, connected-component
labeling, and buffered spatial joins.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

import geopandas as gpd
import numpy as np
from scipy import ndimage as scipy_ndimage

ComputeMode = Literal["cuda", "cpu"]


def _probe_cuda() -> dict[str, bool]:
    """Return availability flags for optional CUDA stack packages."""
    flags = {"cupy": False, "cudf": False, "cuspatial": False, "torch_cuda": False}

    try:
        import cupy as cp  # noqa: F401

        # Confirm a device is actually usable
        _ = __import__("cupy").cuda.runtime.getDeviceCount()
        flags["cupy"] = True
    except Exception:
        flags["cupy"] = False

    try:
        import cudf  # noqa: F401

        flags["cudf"] = True
    except Exception:
        flags["cudf"] = False

    try:
        import cuspatial  # noqa: F401

        flags["cuspatial"] = True
    except Exception:
        flags["cuspatial"] = False

    try:
        import torch

        flags["torch_cuda"] = bool(torch.cuda.is_available())
    except Exception:
        flags["torch_cuda"] = False

    return flags


def _cuda_usable(flags: dict[str, bool] | None = None) -> bool:
    flags = flags or _probe_cuda()
    # Prefer cupy as the array backend; torch.cuda alone is not enough for
    # the ndimage / spatial helpers we expose, but it signals GPU presence.
    return bool(flags["cupy"])


@dataclass
class ComputeContext:
    """Uniform array / spatial compute handle.

    Attributes
    ----------
    mode:
        ``"cuda"`` when a CuPy device is available, else ``"cpu"``.
    xp:
        Array module (``cupy`` or ``numpy``).
    ndimage:
        ``cupyx.scipy.ndimage`` or ``scipy.ndimage``.
    flags:
        Raw package availability probes.
    """

    mode: ComputeMode
    xp: Any = field(repr=False)
    ndimage: Any = field(repr=False)
    flags: dict[str, bool] = field(default_factory=dict)

    # ------------------------------------------------------------------
    # Factories
    # ------------------------------------------------------------------
    @classmethod
    def detect(cls, *, prefer_cuda: bool = True, force_cpu: bool = False) -> "ComputeContext":
        flags = _probe_cuda()
        if force_cpu or not prefer_cuda or not _cuda_usable(flags):
            return cls(mode="cpu", xp=np, ndimage=scipy_ndimage, flags=flags)

        import cupy as cp
        import cupyx.scipy.ndimage as cupy_ndimage

        return cls(mode="cuda", xp=cp, ndimage=cupy_ndimage, flags=flags)

    @classmethod
    def cpu(cls) -> "ComputeContext":
        return cls.detect(force_cpu=True)

    @classmethod
    def cuda_or_raise(cls) -> "ComputeContext":
        ctx = cls.detect(prefer_cuda=True, force_cpu=False)
        if ctx.mode != "cuda":
            raise RuntimeError("CUDA ComputeContext requested but CuPy is unavailable")
        return ctx

    # ------------------------------------------------------------------
    # Array helpers
    # ------------------------------------------------------------------
    def asarray(self, arr: Any, dtype: Any = None) -> Any:
        if dtype is None:
            return self.xp.asarray(arr)
        return self.xp.asarray(arr, dtype=dtype)

    def to_numpy(self, arr: Any) -> np.ndarray:
        if self.mode == "cuda":
            try:
                return self.xp.asnumpy(arr)
            except Exception:
                return np.asarray(arr)
        return np.asarray(arr)

    def water_depth_from_zsmax(
        self,
        zsmax: Any,
        dem: Any,
        *,
        nodata: float | None = None,
        valid_mask: Any | None = None,
    ) -> np.ndarray:
        """High-resolution subgrid water depth: ``max(zsmax - dem, 0)``."""
        zs = self.asarray(zsmax, dtype=self.xp.float32)
        elev = self.asarray(dem, dtype=self.xp.float32)
        depth = self.xp.maximum(zs - elev, self.xp.float32(0.0))
        if valid_mask is not None:
            mask = self.asarray(valid_mask)
            fill = self.xp.float32(nodata if nodata is not None else np.nan)
            depth = self.xp.where(mask, depth, fill)
        elif nodata is not None:
            elev_np_nodata = self.xp.asarray(dem) == self.xp.float32(nodata)
            depth = self.xp.where(elev_np_nodata, self.xp.float32(nodata), depth)
        return self.to_numpy(depth).astype(np.float32, copy=False)

    def label_connected(self, mask: Any, *, structure: Any | None = None) -> tuple[np.ndarray, int]:
        """Connected-component labeling (CuPy on CUDA, SciPy on CPU)."""
        binary = self.asarray(mask).astype(bool)
        if structure is not None:
            labeled, n = self.ndimage.label(binary, structure=self.asarray(structure))
        else:
            labeled, n = self.ndimage.label(binary)
        return self.to_numpy(labeled).astype(np.int32, copy=False), int(n)

    def filter_disconnected_flood(
        self,
        hmax: np.ndarray,
        *,
        valid_mask: np.ndarray,
        wet_threshold_m: float = 0.05,
        min_connected_area_m2: float = 500.0,
        cell_area_m2: float = 1.0,
        nodata: float = -9999.0,
        seed_from_boundary: bool = True,
    ) -> tuple[np.ndarray, int]:
        """Remove disconnected micro-puddles; return filtered hmax + removed count."""
        h = np.asarray(hmax, dtype=np.float32)
        valid = np.asarray(valid_mask, dtype=bool)
        wet = np.isfinite(h) & (h > wet_threshold_m) & valid
        if not wet.any():
            return h, 0

        labeled, n = self.label_connected(wet)
        keep = np.zeros(n + 1, dtype=bool)

        if seed_from_boundary:
            seeds = np.zeros_like(wet, dtype=bool)
            seeds[0, :] = wet[0, :]
            seeds[-1, :] = wet[-1, :]
            seeds[:, 0] = wet[:, 0]
            seeds[:, -1] = wet[:, -1]
            seed_labels = np.unique(labeled[seeds & (labeled > 0)])
            keep[seed_labels] = True

        counts = np.bincount(labeled.ravel(), minlength=n + 1)
        min_cells = int(np.ceil(min_connected_area_m2 / max(cell_area_m2, 1e-6)))
        large_labels = np.where(counts >= min_cells)[0]
        keep[large_labels] = True

        filtered = wet & keep[labeled]
        removed = int(np.count_nonzero(wet & ~filtered))
        out = np.where(filtered, h, np.where(valid, np.float32(0.0), np.float32(nodata)))
        return out.astype(np.float32, copy=False), removed

    # ------------------------------------------------------------------
    # Spatial joins
    # ------------------------------------------------------------------
    def spatial_join(
        self,
        left: gpd.GeoDataFrame,
        right: gpd.GeoDataFrame,
        *,
        how: str = "inner",
        predicate: str = "intersects",
        buffer_m: float | None = None,
    ) -> gpd.GeoDataFrame:
        """Point-in-polygon / buffered spatial join.

        Uses ``cuspatial`` + ``cudf`` when available on Linux/WSL2 CUDA;
        falls back to ``geopandas.sjoin`` on macOS / CPU.
        """
        left_gdf = left.copy()
        right_gdf = right.copy()
        if buffer_m is not None and buffer_m > 0:
            # Buffer the right layer in a projected CRS (assumed already projected).
            right_gdf = right_gdf.copy()
            right_gdf["geometry"] = right_gdf.geometry.buffer(float(buffer_m))

        if (
            self.mode == "cuda"
            and self.flags.get("cuspatial")
            and self.flags.get("cudf")
            and predicate in {"intersects", "contains", "within"}
        ):
            try:
                return self._cuspatial_join(left_gdf, right_gdf, how=how, predicate=predicate)
            except Exception:
                # Seamless fallback — GPU path is best-effort.
                pass

        return gpd.sjoin(left_gdf, right_gdf, how=how, predicate=predicate)

    def _cuspatial_join(
        self,
        left: gpd.GeoDataFrame,
        right: gpd.GeoDataFrame,
        *,
        how: str,
        predicate: str,
    ) -> gpd.GeoDataFrame:
        """Best-effort GPU spatial join via cuspatial point-in-polygon.

        Only handles point→polygon. Other geometry pairs fall back to GeoPandas.
        """
        import cudf
        import cuspatial

        left_pts = left[left.geometry.type == "Point"]
        right_poly = right[right.geometry.type.isin(["Polygon", "MultiPolygon"])]
        if left_pts.empty or right_poly.empty or len(left_pts) != len(left):
            return gpd.sjoin(left, right, how=how, predicate=predicate)

        # cuspatial expects WGS84 lon/lat for some APIs; stay in projected coords
        # via geopandas when CRS is projected — use CPU fallback for safety.
        if left.crs is not None and not left.crs.is_geographic:
            return gpd.sjoin(left, right, how=how, predicate=predicate)

        xs = cudf.Series(left_pts.geometry.x.to_numpy())
        ys = cudf.Series(left_pts.geometry.y.to_numpy())
        # Build polygon offsets from shapely exteriors
        poly_points_x = []
        poly_points_y = []
        poly_offsets = [0]
        ring_offsets = [0]
        for geom in right_poly.geometry:
            if geom.geom_type == "MultiPolygon":
                geom = max(geom.geoms, key=lambda g: g.area)
            ring = list(geom.exterior.coords)
            for x, y in ring:
                poly_points_x.append(x)
                poly_points_y.append(y)
            ring_offsets.append(len(poly_points_x))
            poly_offsets.append(len(ring_offsets) - 1)

        result = cuspatial.point_in_polygon(
            xs,
            ys,
            cudf.Series(poly_offsets),
            cudf.Series(ring_offsets),
            cudf.Series(poly_points_x),
            cudf.Series(poly_points_y),
        )
        # result columns are per-polygon booleans
        hits = result.to_pandas()
        rows = []
        right_idx = list(right_poly.index)
        for i, (_, row) in enumerate(left_pts.iterrows()):
            for j, col in enumerate(hits.columns):
                if bool(hits.iloc[i, j]):
                    merged = {**row.to_dict(), **right_poly.loc[right_idx[j]].drop(labels="geometry").to_dict()}
                    merged["geometry"] = row.geometry
                    merged["index_right"] = right_idx[j]
                    rows.append(merged)
        if not rows:
            if how == "left":
                out = left_pts.copy()
                out["index_right"] = np.nan
                return out
            return gpd.GeoDataFrame(columns=list(left.columns) + ["index_right"], crs=left.crs, geometry="geometry")
        return gpd.GeoDataFrame(rows, crs=left.crs)


_DEFAULT_CONTEXT: ComputeContext | None = None


def get_compute_context(
    *,
    prefer_cuda: bool = True,
    force_cpu: bool = False,
    refresh: bool = False,
) -> ComputeContext:
    """Return a process-wide cached ``ComputeContext`` (CPU on macOS by default)."""
    global _DEFAULT_CONTEXT
    if force_cpu:
        return ComputeContext.cpu()
    if _DEFAULT_CONTEXT is None or refresh:
        _DEFAULT_CONTEXT = ComputeContext.detect(prefer_cuda=prefer_cuda, force_cpu=force_cpu)
    return _DEFAULT_CONTEXT
