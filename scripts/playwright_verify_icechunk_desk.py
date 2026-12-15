#!/usr/bin/env python3
"""Browser checks for Icechunk reload, zero-flash playback, 3D occlusion, Ida 311, weather, drawers."""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8501"
OUT = Path("outputs/playwright_verify")
OUT.mkdir(parents=True, exist_ok=True)


def _get(path: str) -> dict:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=180) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _black_fraction(png: Path) -> float:
    im = Image.open(png).convert("RGB")
    im.thumbnail((320, 180))
    px = list(im.getdata())
    if not px:
        return 1.0
    black = sum(1 for r, g, b in px if r < 8 and g < 8 and b < 8)
    return black / len(px)


def main() -> int:
    notes: list[str] = []
    before = _get("/api/nowcast/status")
    assert before.get("state") == "ready"
    assert before.get("steps_ready") == 37
    old_snap = str(before["snapshot_id"])
    notes.append(f"serving snapshot {old_snap}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        page.goto(BASE, wait_until="domcontentloaded", timeout=60000)
        page.get_by_test_id("reload-live-data").wait_for(timeout=30000)
        page.get_by_test_id("icechunk-status").wait_for(timeout=120000)
        page.wait_for_function(
            "() => (window.__frameCache && window.__frameCache.ready === 37) || false",
            timeout=120000,
        )
        label = page.get_by_test_id("icechunk-status").inner_text()
        assert "37/37" in label or "Cached 37/37" in label
        notes.append(f"cache pill {label}")

        page.get_by_test_id("reload-live-data").click()
        page.wait_for_timeout(500)
        # Last snapshot keeps serving while reload runs, then a new id is published.
        deadline_status = None
        for _ in range(90):
            status = _get("/api/nowcast/status")
            if status.get("state") == "ready" and status.get("snapshot_id") and status["snapshot_id"] != old_snap:
                deadline_status = status
                break
            page.wait_for_timeout(1000)
        assert deadline_status, "reload did not publish a new Icechunk snapshot"
        new_snap = str(deadline_status["snapshot_id"])
        notes.append(f"reload snapshot {new_snap} steps={deadline_status.get('steps_ready')}")
        page.wait_for_function(
            "() => window.__frameCache && window.__frameCache.ready === 37 && window.__frameCache.total === 37",
            timeout=120000,
        )

        page.get_by_role("button", name="Play", exact=True).click()
        blacks: list[float] = []
        for i in range(12):
            shot = OUT / f"live_play_{i:02d}.png"
            page.locator("canvas.maplibregl-canvas").screenshot(path=str(shot))
            blacks.append(_black_fraction(shot))
            page.wait_for_timeout(350)
        assert max(blacks) < 0.85, f"black flash fractions {blacks}"
        notes.append(f"playback black-fraction max={max(blacks):.3f}")

        page.evaluate(
            "() => [...document.querySelectorAll('button')].find((b) => b.textContent.trim()==='3D').click()"
        )
        page.wait_for_function(
            "() => window.__floodMap && window.__floodMap.getLayer('3d-buildings')",
            timeout=20000,
        )
        page.wait_for_timeout(1200)
        occlusion = page.evaluate(
            """() => {
              const map = window.__floodMap;
              const layers = map.getStyle().layers;
              const ids = layers.map(l => l.id);
              const at = ids.indexOf('3d-buildings');
              const roadsAbove = layers.filter((l, i) => i > at && l.type === 'line' && /road|street|bridge|tunnel|highway|compromised/i.test(l.id + (l['source-layer']||''))).map(l => l.id);
              return {
                at,
                hasExposed: ids.includes('exposed-buildings'),
                roadsAbove,
                opacity: map.getPaintProperty('3d-buildings', 'fill-extrusion-opacity'),
                height: map.getPaintProperty('3d-buildings', 'fill-extrusion-height'),
              };
            }"""
        )
        assert occlusion["at"] >= 0
        assert occlusion["hasExposed"] is False
        assert occlusion["roadsAbove"] == []
        assert occlusion["opacity"] == 0.92
        page.locator("canvas.maplibregl-canvas").screenshot(path=str(OUT / "live_3d.png"))
        notes.append(f"3d occlusion ok roadsAbove={occlusion['roadsAbove']}")

        weather = page.get_by_test_id("weather-pill").inner_text()
        assert "Weather unavailable" not in weather
        assert "in/hr" in weather
        notes.append(f"weather {weather}")

        page.evaluate(
            "() => [...document.querySelectorAll('button')].find((b) => b.textContent.trim()==='Historical').click()"
        )
        page.get_by_role("tab", name="Peak T+14h", exact=True).wait_for(timeout=60000)
        page.get_by_role("button", name="311 Reports", exact=True).click()
        page.get_by_role("tab", name="Peak T+14h", exact=True).click()
        page.wait_for_timeout(800)
        peak_txt = page.get_by_test_id("reports-311-count").inner_text()
        page.get_by_role("tab", name="T+0", exact=True).click()
        page.wait_for_timeout(800)
        start_txt = page.get_by_test_id("reports-311-count").inner_text()
        peak_n = int(peak_txt.split()[-1])
        start_n = int(start_txt.split()[-1])
        assert peak_n > start_n, f"311 did not accumulate {start_txt} -> {peak_txt}"
        hist = _get("/api/scene?mode=historical&event_id=ida_2021&scenario=S01&quantile=P50")
        boroughs = {str((f.get("properties") or {}).get("borough") or "").upper() for f in (hist.get("reports_311") or {}).get("features") or []}
        assert {"MANHATTAN", "BROOKLYN", "QUEENS", "BRONX", "STATEN ISLAND"} <= boroughs
        page.locator("canvas.maplibregl-canvas").screenshot(path=str(OUT / "ida_311_peak.png"))
        notes.append(f"311 {start_txt} -> {peak_txt} boroughs={sorted(boroughs)}")

        for label_btn, heading in (
            ("Triage", "Triage HUD"),
            ("cuOpt Dispatch", "Flood-Aware Dispatch"),
            ("Cosmos Live Cams", "Cosmos Live Cams"),
            ("Validation", "Validation & archive"),
        ):
            page.evaluate(
                "(label) => [...document.querySelectorAll('button')].find((b) => b.textContent.trim()===label).click()",
                label_btn,
            )
            page.get_by_role("heading", name=heading).wait_for(timeout=20000)
            page.evaluate(
                "(label) => [...document.querySelectorAll('button')].find((b) => b.textContent.trim()===label).click()",
                label_btn,
            )
        notes.append("drawers ok")
        browser.close()

    (OUT / "icechunk_notes.json").write_text(json.dumps({"notes": notes, "snapshot_id": new_snap}, indent=2), encoding="utf-8")
    print("\n".join(notes))
    print("SNAPSHOT", new_snap)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
