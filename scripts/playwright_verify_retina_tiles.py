#!/usr/bin/env python3
"""Retina tiles / zero-stripe / Ida CONUS / NYC weather pill verification."""

from __future__ import annotations

import json
import struct
import sys
import urllib.request
from io import BytesIO
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

OUT = Path("outputs/playwright_verify")
OUT.mkdir(parents=True, exist_ok=True)
BASE = "http://127.0.0.1:8501"


def _get_json(path: str, timeout: float = 180) -> dict:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get_bytes(path: str, timeout: float = 120) -> bytes:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=timeout) as resp:
        return resp.read()


def _png_size(data: bytes) -> tuple[int, int]:
    img = Image.open(BytesIO(data))
    return img.size


def _stripe_score(data: bytes) -> float:
    """Diagonal FFT peak ratio on opaque pixels — sine stripes ≫ organic fBm."""
    import numpy as np

    img = Image.open(BytesIO(data)).convert("RGBA")
    a = np.asarray(img)
    mask = a[..., 3] > 20
    if int(mask.sum()) < 200:
        return 0.0  # clear / sparse radar — not a stripe field
    ys, xs = np.where(mask)
    vals = a[ys, xs, 0].astype(np.float32)
    d = xs + ys
    bins = np.bincount(d, weights=vals, minlength=int(d.max()) + 1)
    counts = np.bincount(d, minlength=int(d.max()) + 1)
    m = bins / np.maximum(counts, 1)
    m = m[counts > 0]
    m = m - m.mean()
    if len(m) < 32:
        return 0.0
    spec = np.abs(np.fft.rfft(m))
    spec[0] = 0
    return float(spec.max() / (spec.mean() + 1e-6))


def main() -> int:
    notes: list[str] = []
    health = _get_json("/api/health")
    notes.append(f"health ok gpu={health.get('gpu')}")

    status = _get_json("/api/nowcast/status")
    sid = status.get("snapshot_id") or "latest"
    notes.append(f"live snapshot_id={sid} state={status.get('state')}")

    # Retina 512×512 earthmover tiles
    live_cloud = _get_bytes(f"/api/tiles/live/{sid}/cloud/0/4/4/6.png")
    live_radar = _get_bytes(f"/api/tiles/live/{sid}/radar/0/4/4/6.png")
    cw, ch = _png_size(live_cloud)
    rw, rh = _png_size(live_radar)
    assert (cw, ch) == (512, 512), f"cloud tile {cw}x{ch}"
    assert (rw, rh) == (512, 512), f"radar tile {rw}x{rh}"
    notes.append(f"Retina tiles 512×512 ok ({len(live_cloud)}/{len(live_radar)} B)")

    # Historical Ida CONUS tiles over Mid-Atlantic/NYC (z=5 ≈ Tri-State)
    ida_radar = _get_bytes("/api/tiles/historical/ida_2021/radar/84/5/9/12.png")
    ida_cloud = _get_bytes("/api/tiles/historical/ida_2021/cloud/84/4/4/6.png")
    assert _png_size(ida_radar) == (512, 512)
    assert _png_size(ida_cloud) == (512, 512)
    assert len(ida_radar) > 2000, "Ida CONUS radar tile too empty/small"
    notes.append(f"Ida CONUS tiles ok radar={len(ida_radar)}B cloud={len(ida_cloud)}B")

    sc = _stripe_score(live_cloud)
    sr = _stripe_score(live_radar)
    # Ida's SW–NE rainband is naturally diagonal — only flag LIVE cloud (former stripe bug)
    notes.append(f"stripe_fft_peak live_cloud={sc:.2f} live_radar={sr:.2f}")
    assert sc < 12, f"diagonal stripe artifact on live cloud: {sc}"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1280, "height": 800},
            device_scale_factor=2,
        )
        page = context.new_page()
        page.goto(BASE, wait_until="networkidle", timeout=120_000)
        page.wait_for_timeout(2500)

        pill = page.locator('[data-testid="weather-pill"]')
        pill_text = pill.inner_text(timeout=15_000)
        assert "NYC" in pill_text, f"weather pill missing NYC: {pill_text!r}"
        notes.append(f"weather pill: {pill_text[:80]}")

        # CONUS view
        page.evaluate(
            """() => {
              const m = window.__floodMap;
              if (m) m.easeTo({center: [-96.5, 38.5], zoom: 3.8, duration: 0});
            }"""
        )
        page.wait_for_timeout(1500)
        page.screenshot(path=str(OUT / "retina_live_conus.png"), full_page=False)

        # Tri-State
        page.evaluate(
            """() => {
              const m = window.__floodMap;
              if (m) m.easeTo({center: [-74.0, 40.73], zoom: 8.6, duration: 0});
            }"""
        )
        page.wait_for_timeout(1500)
        page.screenshot(path=str(OUT / "retina_live_tristate.png"), full_page=False)

        # Historical Ida CONUS
        page.get_by_role("button", name="Historical", exact=True).click()
        page.wait_for_timeout(4000)
        page.evaluate(
            """() => {
              const m = window.__floodMap;
              if (m) m.easeTo({center: [-96.5, 38.5], zoom: 3.8, duration: 0});
            }"""
        )
        page.wait_for_timeout(2500)
        page.screenshot(path=str(OUT / "retina_ida_conus.png"), full_page=False)

        # NYC 3D
        page.evaluate(
            """() => {
              const m = window.__floodMap;
              if (m) m.easeTo({center: [-74.006, 40.7128], zoom: 14, pitch: 52, bearing: -18, duration: 0});
            }"""
        )
        try:
            page.get_by_role("button", name="3D", exact=True).click(timeout=3000)
        except Exception:
            pass
        page.wait_for_timeout(2500)
        page.screenshot(path=str(OUT / "retina_ida_nyc_3d.png"), full_page=False)

        # Update Live Forecast button present when switching back
        page.get_by_role("button", name="Live", exact=True).click()
        page.wait_for_timeout(2000)
        btn = page.locator('[data-testid="reload-live-data"]')
        assert btn.count() == 1
        notes.append(f"Update Live Forecast btn: {btn.inner_text()[:60]}")

        browser.close()

    meta = {
        "ok": True,
        "notes": notes,
        "snapshot_id": sid,
        "ida_snapshot": _get_json("/api/nowcast/status").get("snapshot_id"),
        "urls": ["http://localhost:8501", "http://100.99.103.37:8501"],
    }
    # Prefer committed Ida meta
    ida_meta_path = Path("outputs/nowcast/icechunk_repo/ida_2021_meta.json")
    if ida_meta_path.exists():
        meta["ida_icechunk_snapshot_id"] = json.loads(ida_meta_path.read_text())["snapshot_id"]
    (OUT / "retina_verify.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("FAIL:", exc, file=sys.stderr)
        raise
