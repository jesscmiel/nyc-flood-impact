"""Real archived GOES-16 ABI-L2 CMIPC Band-13 (10.3 µm) fetch + regrid for Hurricane Ida.

Source: NOAA's public ``noaa-goes16`` S3 bucket (no credentials). One CONUS scan
(5-min cadence) is selected per 10-min Ida step (T+0 = 2021-09-01 12:00 UTC) and
cached on disk, then regridded from the ABI fixed grid onto the Ida lon/lat canvas.
"""

from __future__ import annotations

import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
BUCKET = "https://noaa-goes16.s3.amazonaws.com"
GOES_DIR = REPO_ROOT / "data" / "raw" / "goes16" / "ida_2021_c13"
T0 = datetime(2021, 9, 1, 12, 0, tzinfo=timezone.utc)
_NS = {"s": "http://s3.amazonaws.com/doc/2006-03-01/"}
_SCAN_RE = re.compile(r"_s(\d{4})(\d{3})(\d{2})(\d{2})(\d{2})")


def _get(url: str, timeout: float = 60.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "nyc-flood-impact-goes/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def scan_start(key: str) -> datetime:
    m = _SCAN_RE.search(key)
    if not m:
        raise ValueError(key)
    y, doy, hh, mm, ss = (int(g) for g in m.groups())
    return datetime(y, 1, 1, tzinfo=timezone.utc) + timedelta(days=doy - 1, hours=hh, minutes=mm, seconds=ss)


def list_hour(when: datetime, band: str = "C13") -> list[tuple[datetime, str, int]]:
    prefix = f"ABI-L2-CMIPC/{when:%Y}/{when.timetuple().tm_yday:03d}/{when:%H}/"
    root = ET.fromstring(_get(f"{BUCKET}/?list-type=2&prefix={prefix}&max-keys=200"))
    out = []
    for c in root.findall("s:Contents", _NS):
        key = c.find("s:Key", _NS).text
        if f"-M6{band}_" in key or f"-M3{band}_" in key or f"-M4{band}_" in key:
            out.append((scan_start(key), key, int(c.find("s:Size", _NS).text)))
    return sorted(out)


def select_scans(n_steps: int = 145, step_minutes: int = 10) -> list[tuple[int, datetime, str]]:
    """(step, scan_start, key) — the CMIPC scan whose start is nearest each step time."""
    hours: dict[datetime, list] = {}
    plan = []
    for s in range(n_steps):
        t = T0 + timedelta(minutes=s * step_minutes)
        h = t.replace(minute=0, second=0, microsecond=0)
        if h not in hours:
            hours[h] = list_hour(h)
            # neighbours so a step at :00 can pick a scan that began at :5x of prior hour
        cand = list(hours[h])
        hp = h - timedelta(hours=1)
        if hp not in hours:
            hours[hp] = list_hour(hp)
        cand += hours[hp]
        best = min(cand, key=lambda c: abs((c[0] - t).total_seconds()))
        plan.append((s, best[0], best[1]))
    return plan


def fetch_all(n_steps: int = 145, *, log=print) -> dict[str, Any]:
    GOES_DIR.mkdir(parents=True, exist_ok=True)
    plan = select_scans(n_steps)
    got = 0
    t0 = time.perf_counter()
    for s, st, key in plan:
        dest = GOES_DIR / Path(key).name
        if dest.exists() and dest.stat().st_size > 1_000_000:
            got += 1
            continue
        for attempt in range(3):
            try:
                tmp = dest.with_suffix(".part")
                tmp.write_bytes(_get(f"{BUCKET}/{key}", timeout=120))
                tmp.rename(dest)
                got += 1
                break
            except Exception as exc:  # noqa: BLE001
                log(f"step {s} attempt {attempt}: {exc}")
                time.sleep(2)
        if s % 12 == 0:
            log(f"step {s}/{n_steps} {st:%m-%d %H:%MZ} {Path(key).name} ({time.perf_counter() - t0:.0f}s)")
    import json

    manifest = {
        "source": "NOAA GOES-16 ABI-L2-CMIPC C13 (noaa-goes16 S3)",
        "t0_utc": T0.isoformat(),
        "steps": [{"step": s, "scan_start_utc": st.isoformat(), "file": Path(k).name} for s, st, k in plan],
    }
    (GOES_DIR / "manifest.json").write_text(json.dumps(manifest, indent=1))
    return {"files": got, "n_steps": n_steps}


class GeosCanvasMap:
    """Precomputed ABI fixed-grid → lon/lat canvas nearest-neighbour index map (projection is constant)."""

    def __init__(self, path: Path, lons: np.ndarray, lats: np.ndarray):
        import xarray as xr
        from pyproj import Proj

        with xr.open_dataset(path, engine="h5netcdf") as ds:
            proj = ds["goes_imager_projection"]
            h = float(proj.perspective_point_height)
            p = Proj(proj="geos", h=h, lon_0=float(proj.longitude_of_projection_origin),
                     sweep=str(proj.sweep_angle_axis), a=float(proj.semi_major_axis), b=float(proj.semi_minor_axis))
            x = np.asarray(ds["x"].values, dtype=np.float64) * h
            y = np.asarray(ds["y"].values, dtype=np.float64) * h
        Lon, Lat = np.meshgrid(lons.astype(np.float64), lats.astype(np.float64))
        X, Y = p(Lon, Lat)
        ok = np.isfinite(X) & np.isfinite(Y) & (np.abs(X) < 1e20)
        ix = np.rint((np.where(ok, X, 0) - x[0]) / (x[1] - x[0])).astype(np.int32)
        iy = np.rint((np.where(ok, Y, 0) - y[0]) / (y[1] - y[0])).astype(np.int32)
        ok &= (ix >= 0) & (ix < x.size) & (iy >= 0) & (iy < y.size)
        self.ok, self.ix, self.iy, self.shape = ok, ix[ok], iy[ok], Lon.shape

    def tb(self, path: Path) -> np.ndarray:
        """Brightness temperature (K) on the canvas; NaN outside the CONUS scan / bad pixels."""
        import xarray as xr

        with xr.open_dataset(path, engine="h5netcdf") as ds:
            cmi = np.asarray(ds["CMI"].values, dtype=np.float32)
        out = np.full(self.shape, np.nan, dtype=np.float32)
        out[self.ok] = cmi[self.iy, self.ix]
        return out


def load_ida_tb_cube(lons: np.ndarray, lats: np.ndarray, n_steps: int = 145) -> tuple[np.ndarray, list[dict[str, Any]]]:
    """(n_steps, ny, nx) real GOES-16 C13 Tb (K) on the canvas + the per-step scan provenance."""
    import json

    man = json.loads((GOES_DIR / "manifest.json").read_text())
    steps = man["steps"][:n_steps]
    if len(steps) < n_steps:
        raise FileNotFoundError(f"GOES manifest has {len(steps)} steps, need {n_steps}")
    files = [GOES_DIR / s["file"] for s in steps]
    missing = [f.name for f in files if not f.exists()]
    if missing:
        raise FileNotFoundError(f"{len(missing)} GOES scans missing (run `python -m forecast.goes_archive`): {missing[:3]}")
    gm = GeosCanvasMap(files[0], lons, lats)
    cube = np.empty((n_steps, *gm.shape), dtype=np.float32)
    for i, f in enumerate(files):
        cube[i] = gm.tb(f)
    return cube, steps


if __name__ == "__main__":
    print(fetch_all())
