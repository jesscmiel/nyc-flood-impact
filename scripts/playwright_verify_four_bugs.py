#!/usr/bin/env python3
"""Verify the four UI/nowcast bugfixes at 1280×800."""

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
    with urllib.request.urlopen(f"{BASE}{path}", timeout=300) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _post(path: str) -> dict:
    req = urllib.request.Request(f"{BASE}{path}", method="POST", data=b"")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    notes: list[str] = []
    old = _get("/api/nowcast/status")
    old_id = old.get("snapshot_id")
    _post("/api/nowcast/reload")
    new = None
    for _ in range(120):
        st = _get("/api/nowcast/status")
        if st.get("state") == "ready" and st.get("snapshot_id") and st["snapshot_id"] != old_id:
            new = st
            break
        import time

        time.sleep(1)
    assert new, "reload did not commit a new snapshot"
    snap = str(new["snapshot_id"])
    notes.append(f"snapshot {snap}")

    # Confirm 1600×1000 GOES / MRMS frames
    for layer in ("goes_ir", "mrms_radar"):
        url = f"{BASE}/api/nowcast/snapshots/{snap}/{layer}/0.png"
        with urllib.request.urlopen(url, timeout=60) as resp:
            png = resp.read()
        path = OUT / f"{layer}_0.png"
        path.write_bytes(png)
        im = Image.open(path)
        assert im.size == (1600, 1000), f"{layer} size {im.size}"
        notes.append(f"{layer} {im.size}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        page.goto(BASE, wait_until="domcontentloaded", timeout=60000)
        page.get_by_test_id("reload-live-data").wait_for(timeout=30000)
        page.wait_for_timeout(1500)

        # Live header: no P10/P50/Sewer, drawers stay on one strip
        assert page.get_by_role("button", name="P50", exact=True).count() == 0
        assert page.get_by_role("button", name="Sewer 0%", exact=True).count() == 0
        ice = page.get_by_test_id("icechunk-status").inner_text()
        assert "Icechunk" in ice and "/" in ice
        drawers = ["Triage", "cuOpt Dispatch", "Cosmos Live Cams", "Validation"]
        ys = []
        for label in drawers:
            box = page.evaluate(
                "(label) => { const b=[...document.querySelectorAll('button')].find(x=> (x.getAttribute('aria-label')||x.textContent||'').trim()===label || x.textContent.trim()===label.split(' ')[0] || (label==='cuOpt Dispatch' && x.textContent.includes('cuOpt')) || (label==='Cosmos Live Cams' && x.textContent.includes('Cosmos')) || (label==='Validation' && x.textContent.includes('Validate'))); const r=b.getBoundingClientRect(); return {y:r.y, bottom:r.bottom, t:b.textContent.trim()}; }",
                label,
            )
            ys.append(box["y"])
        assert max(ys) - min(ys) < 6, f"drawer row wrap ys={ys}"
        header_h = page.evaluate(
            "() => document.querySelector('header').getBoundingClientRect().height"
        )
        assert header_h <= 68, f"header too tall {header_h}"
        notes.append(f"live header h={header_h:.1f} ice={ice} drawerYs={ys}")

        # No stray breach circles in Live
        page.evaluate(
            "() => [...document.querySelectorAll('button')].find(b=>b.textContent.trim()==='CONUS')?.click()"
        )
        page.wait_for_timeout(800)
        layers = page.evaluate(
            """() => {
              const map = window.__floodMap;
              const ids = (map.getStyle()?.layers || []).map(l => l.id);
              const deck = window.__deskDeckLayerIds || [];
              return {
                circleLayers: ids.filter(id => /breach|circle/i.test(id)),
                deckBreach: deck.filter(id => /breach/i.test(id)),
                deck311: deck.filter(id => /311/i.test(id)),
              };
            }"""
        )
        assert layers["circleLayers"] == []
        assert layers["deckBreach"] == []
        assert layers["deck311"] == []
        page.screenshot(path=str(OUT / "live_1280_no_breach.png"), full_page=False)
        notes.append("live: no breach/311 circles until toggled")

        # Historical 3D: bold compromised roads below buildings
        page.evaluate(
            "() => [...document.querySelectorAll('button')].find(b=>b.textContent.trim()==='Historical').click()"
        )
        page.get_by_role("tab", name="Peak T+14h").wait_for(timeout=60000)
        page.get_by_role("tab", name="Peak T+14h").click()
        page.wait_for_timeout(1000)
        page.evaluate(
            "() => [...document.querySelectorAll('button')].find(b=>b.textContent.trim()==='3D').click()"
        )
        page.wait_for_function(
            "() => window.__floodMap && window.__floodMap.getLayer('3d-buildings')",
            timeout=20000,
        )
        page.wait_for_function(
            "() => window.__floodMap && window.__floodMap.getLayer('compromised-roads-core')",
            timeout=30000,
        )
        page.wait_for_timeout(800)
        road = page.evaluate(
            """() => {
              const map = window.__floodMap;
              const layers = map.getStyle().layers;
              const ids = layers.map(l => l.id);
              const at = ids.indexOf('3d-buildings');
              const casingAt = ids.indexOf('compromised-roads-casing');
              const coreAt = ids.indexOf('compromised-roads-core');
              const hasCasing = casingAt >= 0;
              const hasCore = coreAt >= 0;
              return {
                at, casingAt, coreAt,
                casingVis: hasCasing ? map.getLayoutProperty('compromised-roads-casing','visibility') : null,
                coreVis: hasCore ? map.getLayoutProperty('compromised-roads-core','visibility') : null,
                casingW: hasCasing ? map.getPaintProperty('compromised-roads-casing','line-width') : null,
                coreW: hasCore ? map.getPaintProperty('compromised-roads-core','line-width') : null,
                casingColor: hasCasing ? map.getPaintProperty('compromised-roads-casing','line-color') : null,
                hasExposed: ids.includes('exposed-buildings'),
                hasBreach: ids.some(id => /breach/i.test(id)),
                deckBreach: (window.__deskDeckLayerIds || []).filter(id => /breach/i.test(id)),
              };
            }"""
        )
        assert road["casingVis"] == "visible"
        assert road["coreVis"] == "visible"
        assert road["casingW"] == 9
        assert road["coreW"] == 5
        assert road["casingColor"] == "#020408"
        assert road["casingAt"] < road["at"] and road["coreAt"] < road["at"]
        assert road["hasBreach"] is False
        assert road["deckBreach"] == []
        page.screenshot(path=str(OUT / "ida_3d_roads_1280.png"), full_page=False)
        notes.append(f"ida 3d roads {road}")

        # Historical still has quantile/sewer
        assert page.get_by_role("button", name="P50", exact=True).count() == 1
        assert page.get_by_role("button", name="Sewer 0%", exact=True).count() == 1
        notes.append("historical keeps P50/Sewer")
        browser.close()

    print("\n".join(notes))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
