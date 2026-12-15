#!/usr/bin/env python3
"""Playwright: Live StormScope DiT 10m, zero road chords, historical 10m scrub + weather pill."""

from __future__ import annotations

import json
import math
import sys
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

OUT = Path("outputs/playwright_verify")
OUT.mkdir(parents=True, exist_ok=True)
BASE = "http://127.0.0.1:8501"


def _get(path: str) -> dict:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=180) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _haversine_m(a, b) -> float:
    lon1, lat1 = a
    lon2, lat2 = b
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(x)))


def _tile_bytes(layer: str, step_min: int, z: int = 4, x: int = 3, y: int = 6) -> bytes:
    # XYZ over CONUS (z=3..9); default central-CONUS overview (storm seed ~95°W/38°N)
    url = f"{BASE}/api/nowcast/tiles/{layer}/{step_min}/{z}/{x}/{y}.png"
    with urllib.request.urlopen(url, timeout=60) as resp:
        assert resp.headers.get_content_type() == "image/png"
        return resp.read()


def _assert_valid_centerline(path: list) -> None:
    assert len(path) >= 4, f"chord/short path len={len(path)}"
    for i in range(1, len(path)):
        d = _haversine_m(path[i - 1], path[i])
        assert d <= 250.0, f"vertex jump {d:.1f}m > 250m"


def main() -> int:
    notes: list[str] = []
    console_errors: list[str] = []

    status = _get("/api/nowcast/status")
    notes.append(
        f"nowcast n_steps={status.get('n_steps')} step={status.get('step_minutes')} "
        f"max={status.get('max_lead_minutes')} engine={status.get('engine')}"
    )
    assert status.get("n_steps") == 37
    assert status.get("step_minutes") == 10
    assert status.get("max_lead_minutes") == 360
    obs = status.get("observation_window") or {}
    assert obs.get("t0_utc") or status.get("t0_utc"), "status must log observation window t0"
    assert obs.get("t_minus_10m_utc") or status.get("t_minus_10m_utc"), "status must log t−10m window"
    notes.append(
        f"obs_window {status.get('t_minus_10m_utc') or obs.get('t_minus_10m_utc')} → "
        f"{status.get('t0_utc') or obs.get('t0_utc')}"
    )
    bounds = status.get("bounds") or {}
    if bounds:
        assert float(bounds.get("west", 0)) <= -120, "CONUS west bound"
        assert float(bounds.get("east", 0)) >= -70, "CONUS east bound"
        notes.append(f"CONUS bounds {bounds.get('west')}..{bounds.get('east')}")

    # Tiles must differ across leads (not static) — cloud under radar dual stack
    t0 = _tile_bytes("cloud", 0)
    t30 = _tile_bytes("cloud", 30)
    t120 = _tile_bytes("cloud", 120)
    t360 = _tile_bytes("cloud", 360)
    r0 = _tile_bytes("radar", 0)
    r120 = _tile_bytes("radar", 120)
    assert t0 != t120 or t30 != t360, "cloud tiles must evolve across lead times"
    assert r0 != r120, "radar tiles must evolve across lead times"
    assert t0 != r0, "GOES cloud and MRMS radar tiles must differ (dual composite)"
    notes.append("cloud+radar XYZ dual stack evolve Now→+30m→+2h→+6h")

    live = _get("/api/scene?mode=live&scenario=S01&quantile=P50&hour=0")
    ls = live.get("live_status") or {}
    notes.append(
        f"live dry_clear={ls.get('dry_clear')} engine={ls.get('nowcast_engine') or ls.get('model_engine')} "
        f"n_steps={ls.get('nowcast_n_steps')}"
    )
    if ls.get("dry_clear"):
        cells = live.get("flood_cells") or []
        assert max((max(c.get("h_hourly") or [0]) for c in cells), default=0) == 0.0
        notes.append("dry gate: 0 NYC flood depth under dry skies")

    hist = _get("/api/scene?mode=historical&event_id=ida_2021&hour=14&scenario=S01&quantile=P50")
    assert (hist.get("playback") or {}).get("n_frames") == 145
    assert (hist.get("playback") or {}).get("step_minutes") == 10
    cell0 = (hist.get("flood_cells") or [{}])[0]
    assert len(cell0.get("h_hourly") or []) == 145
    roads = [a for a in (hist.get("assets") or []) if a.get("type") == "road" and a.get("path")]
    peak_step = 14 * 6  # T+14h at 10m cadence
    wet = [
        a
        for a in roads
        if (a.get("depth_hourly") or [0])[min(peak_step, len(a.get("depth_hourly") or [0]) - 1)] >= 0.15
    ]
    assert wet, "expected flooded arterials at Ida peak"
    for a in wet:
        _assert_valid_centerline(a["path"])
    notes.append(f"historical 145-step roads wet@peak={len(wet)} all ≥4 verts / ≤250m jumps")

    def _boro(lon: float, lat: float) -> str:
        if lon < -74.05 and lat < 40.65:
            return "SI"
        if -74.03 <= lon <= -73.93 and 40.70 <= lat <= 40.88:
            return "MN"
        if lat > 40.79 and lon > -73.95:
            return "BX"
        if lon > -73.96 and 40.55 <= lat <= 40.80:
            return "BK/QN"
        return "OT"

    wet_boros = {_boro(float(a["lon"]), float(a["lat"])) for a in wet if a.get("lon") is not None}
    notes.append(f"wet road boroughs={sorted(wet_boros)}")
    assert "MN" in wet_boros, f"expected Manhattan compromised roads, got {wet_boros}"
    # Tri-State rainband coverage
    cells = hist.get("flood_cells") or []
    lons = [float(c["lon"]) for c in cells if c.get("lon") is not None]
    lats = [float(c["lat"]) for c in cells if c.get("lat") is not None]
    assert lons and min(lons) <= -74.5 and max(lons) >= -73.2, f"rainband lon span too small: {min(lons)}..{max(lons)}"
    assert lats and min(lats) <= 40.3 and max(lats) >= 41.0, f"rainband lat span too small: {min(lats)}..{max(lats)}"
    notes.append(f"tri-state cells lon={min(lons):.2f}..{max(lons):.2f} lat={min(lats):.2f}..{max(lats):.2f}")

    geo = hist.get("compromised_roads_geojson") or {}
    for f in geo.get("features") or []:
        coords = (f.get("geometry") or {}).get("coordinates") or []
        _assert_valid_centerline(coords)
    notes.append(f"compromised_roads_geojson features={len(geo.get('features') or [])} chord-free")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
        page.on("pageerror", lambda e: console_errors.append(str(e)))
        page.goto(BASE, wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_selector('button:has-text("3D")', timeout=60_000)
        page.wait_for_timeout(2500)

        assert page.locator('button:has-text("Live")[data-active="true"]').count() >= 1
        for label in ("Now", "+10m", "+30m", "+2h", "+6h"):
            assert page.locator(f'button:has-text("{label}")').count() >= 1, label
        notes.append("Live timeline Now…+6h markers present")

        # Ensure GOES cloud + radar overlays are ON (buttons start active; only click if off)
        goes_btn = page.locator('button:has-text("Live GOES Cloud Cover")').first
        if goes_btn.count() and goes_btn.get_attribute("data-active") != "true":
            goes_btn.click()
            page.wait_for_timeout(400)
        radar_btn = page.locator('button:has-text("StormScope Radar")').first
        if radar_btn.count() and radar_btn.get_attribute("data-active") != "true":
            radar_btn.click()
            page.wait_for_timeout(400)

        for mins in (0, 30, 120, 360):
            btn = page.locator(f'button[data-minutes="{mins}"]').first
            if btn.count():
                btn.click()
            probe = None
            for _ in range(12):
                page.wait_for_timeout(400)
                probe = page.evaluate(
                    """(mins) => {
                      const m = window.__floodMap;
                      if (!m) return { ok: false };
                      const cloud = m.getSource('stormscope-cloud-xyz') || m.getSource('stormscope-cloud');
                      const radar = m.getSource('stormscope-radar-xyz') || m.getSource('stormscope-radar');
                      const ct = cloud && cloud.tiles ? cloud.tiles[0] : (cloud && cloud._options && cloud._options.tiles ? cloud._options.tiles[0] : null);
                      const rt = radar && radar.tiles ? radar.tiles[0] : (radar && radar._options && radar._options.tiles ? radar._options.tiles[0] : null);
                      return {
                        ok: true,
                        cloudTile: ct,
                        radarTile: rt,
                        hasCloud: !!m.getLayer('live-goes-cloud-cover'),
                        hasRadar: !!m.getLayer('live-nexrad-radar'),
                        pitch: m.getPitch(),
                        zoom: m.getZoom(),
                        mins,
                      };
                    }""",
                    mins,
                )
                tile = str((probe or {}).get("cloudTile") or (probe or {}).get("radarTile") or "")
                if f"/{mins}/" in tile or not tile:
                    break
            notes.append(f"+{mins}m probe={probe}")
            assert probe and probe.get("ok"), f"map missing at +{mins}m"
            tile = str(probe.get("cloudTile") or probe.get("radarTile") or "")
            if (probe.get("hasCloud") or probe.get("hasRadar")) and tile:
                assert f"/{mins}/" in tile, f"unexpected tile template {tile} for +{mins}m"
            page.screenshot(path=str(OUT / f"live_step_{mins}.png"), full_page=True)

        page.screenshot(path=str(OUT / "05_live_10m_nowcast.png"), full_page=True)

        # Historical 10-minute scrubber + Peak T+14h chord check
        page.locator('button:has-text("Historical")').first.click()
        page.wait_for_timeout(2500)
        assert page.locator('button:has-text("T+0")').count() >= 1
        assert page.locator('button:has-text("Peak T+14h")').count() >= 1
        notes.append("Historical 10m quick-jump markers present")

        # Advance 21:00 → 21:10 → 21:20 via scrubber (T+9h = 540m … +20m)
        for lead in (540, 550, 560):
            page.locator(f'button[data-minutes="{lead}"]').count()  # may be 0 for non-markers
            page.evaluate(
                f"""() => {{
                  const input = document.querySelector('input[type="range"]');
                  if (input) {{
                    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                    setter.call(input, {lead});
                    input.dispatchEvent(new Event('input', {{ bubbles: true }}));
                    input.dispatchEvent(new Event('change', {{ bubbles: true }}));
                  }}
                }}"""
            )
            page.wait_for_timeout(700)
            clock = page.locator("footer").inner_text()
            notes.append(f"hist lead={lead}m footer≈{clock[:120]!r}")
            page.screenshot(path=str(OUT / f"hist_step_{lead}.png"), full_page=True)

        # Weather pill must not use ellipsis truncation
        pill = page.locator("button").filter(has_text="SEPT").first
        if pill.count():
            style = pill.evaluate(
                """el => {
                  const span = el.querySelector('span');
                  const cs = span ? getComputedStyle(span) : getComputedStyle(el);
                  return { text: (span||el).innerText, overflow: cs.overflow, tw: span ? span.className : el.className };
                }"""
            )
            assert "..." not in (style.get("text") or ""), f"weather pill truncated: {style}"
            assert "whitespace-nowrap" in (style.get("tw") or "")
            notes.append(f"weather pill ok: {style.get('text')}")

        page.locator('button:has-text("Peak T+14h")').first.click()
        page.wait_for_timeout(2000)
        page.screenshot(path=str(OUT / "06_ida_peak_t14h_roads.png"), full_page=True)
        notes.append("Ida Peak T+14h screenshot captured")

        # 2D | 3D segmented toggle
        btn3d = page.locator('button:has-text("3D")').first
        btn2d = page.locator('button:has-text("2D")').first
        assert btn3d.count() and btn2d.count()
        btn3d.click()
        page.wait_for_timeout(1200)
        pitch3 = page.evaluate("() => window.__floodMap ? window.__floodMap.getPitch() : -1")
        assert float(pitch3) > 45, f"3D pitch expected >45, got {pitch3}"
        notes.append(f"3D pitch={pitch3}")
        page.screenshot(path=str(OUT / "07_3d_buildings.png"), full_page=True)
        btn2d.click()
        page.wait_for_timeout(1000)
        pitch2 = page.evaluate("() => window.__floodMap ? window.__floodMap.getPitch() : -1")
        assert abs(float(pitch2)) < 1.0, f"2D pitch expected 0, got {pitch2}"
        notes.append(f"2D pitch={pitch2}")

        # Quick-zoom pills present (no yank to zoom 3.5 on load)
        for label in ("CONUS", "Tri-State", "NYC"):
            assert page.locator(f'button:has-text("{label}")').count() >= 1, label
        z0 = page.evaluate("() => window.__floodMap ? window.__floodMap.getZoom() : -1")
        notes.append(f"default zoom={z0}")
        assert float(z0) >= 8.5, f"expected Tri-State framing, zoom={z0}"

        browser.close()

    report = {"ok": True, "notes": notes, "console_errors": console_errors}
    (OUT / "live_weather_311.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        raise
