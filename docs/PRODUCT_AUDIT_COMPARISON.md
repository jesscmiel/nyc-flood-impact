# NYC Flood Impact — Product Audit & Version Comparison

**Workstation:** Alienware RTX 4090 (`100.99.103.37`)  
**Audit date:** 2026-12-07  
**Constraint:** Read-only forensic inspection; this document is the only intentional write from the audit.  
**Active git tip (committed):** `2599776` on `cursor/flood-susceptibility-cleanup-2c1f`  
**Running product UI:** largely **uncommitted working-tree** files under `src/app/` and `src/viz/` (not present on `HEAD`)

---

## Executive Verdict

| Axis | Winner | Why |
| --- | --- | --- |
| **Scientific / hydrodynamic fidelity (pipeline code on branches)** | **`ey-origin/cursor/nyc-phase123-enhancements-80f1` (`ce7ce6b`) + `sfincs-local-pipeline-80f1` (`b7bc19e`) + disk `outputs/alienware_gpu/`** | Real `sfincs_map.nc` → Zarr/COG downscale (`zsmax`/`hmax`), disconnected-flooding removal, empirical FVI/311/FloodNet sampling, CN/AMC GI NetCDFs, CPU↔GPU compare. |
| **GPU forcing + OpenACC SFINCS runner (committed on cleanup)** | **`HEAD` `2599776` (`earth2_pipeline` + `run_sfincs_gpu`)** | Strict CUDA Earth-2 ensemble + Docker OpenACC Hautacam image with `--strict-gpu`, hardened `sfincs.inp` (`dtmapout`, `timestep_analysis`, `prcfile`). |
| **UI ambition / Story Mode / client playback** | **Working-tree “Compound Flood Intelligence” dashboard** (`src/app/dashboard.py`, `data_bridge.py`, `webgl_flood_map.py`) | Full-bleed MapLibre + HTML5 fallback, glass HUD, Play/Pause, percentiles, Plotly tabs — but **not committed** and **mostly synthetic**. |
| **Product divergence** | Cleanup branch gained **GPU hydro runner** and later **UI theater**; Phase123/GPU-dashboard branches retained **real layer loaders** that never landed on cleanup `HEAD`. | Two lineages: Decision Desk / HAND / Folium-COG science UI vs. Hautacam GPU scaffold + new synthetic WebGL cockpit. |

**Bottom line:** The Alienware already holds higher-fidelity physics and validation artifacts on disk and on sibling branches than what the active Streamlit UI displays. The current cockpit optimizes for never-blank UX by **enriching with synthetic depth fields and GeoJSON** whenever COGs are stub-sized (`6×6`), while a real metro COG (`811×731`) and empirical modules sit unwired.

---

## 1. Historical Version Map

### Remotes & tips (post-`git fetch --all`)

| Ref | Tip | Role |
| --- | ---: | --- |
| `cursor/flood-susceptibility-cleanup-2c1f` (**checked out**) | `2599776` | Active Alienware GPU cleanup: Earth-2 CUDA + SFINCS OpenACC scaffold; Decision Desk MapLibre heritage in prior commits |
| `ey-origin/cursor/nyc-phase123-enhancements-80f1` | `ce7ce6b` | Empirical validation, GI infiltration, export refinement |
| `ey-origin/cursor/nyc-gpu-dashboard-ead-80f1` | `9784398` | CuPy compute abstraction, cascading EAD, Streamlit+PyDeck dashboard |
| `ey-origin/cursor/sfincs-local-pipeline-80f1` | `b7bc19e` | Offline SFINCS v2.5 fixtures, Zarr/COG export, CPU↔GPU compare, NYC scoring |
| `ey-origin/cursor/nyc-open-data-exposure-80f1` | `9388930` | NYC Open Data exposure + Alienware recovery runbook |
| `ey-origin/cursor/flood-susceptibility-architecture-3515` | (fetched) | Architecture sibling |
| `main` | `000c350` | STRATA→SFINCS feasibility notes (older / thinner product tree) |
| Tag `demo-ida-v1` | present | Decision Desk demo pack tag |
| `stash@{0}` | on `nyc-gpu-dashboard-ead-80f1` tip `9784398` | “pr7 alienware worker maps and export” (dashboard/export deltas) |

### Merged PRs visible on cleanup ancestry

| PR | Merge commit | Theme |
| --- | ---: | --- |
| #1 | `baa1ea2` | Access signals shortlist |
| #2 | `4641602` | Live feeds / second storm (Henri) |
| #3 | `182589d` | Official inventory layers |

No `Merge pull request #5` found in `git log --all`; “PR7” exists only as **stash naming** and informal Alienware worker context, not as a numbered GitHub PR merge on this clone.

### Cleanup GPU lineage (recent)

```
2599776 Emit valid sfincs.inp and run OpenACC SFINCS under --strict-gpu.
fce730e Run Earth2 forcing on the RTX and refuse silent SFINCS GPU fallbacks.
16d0335 Add Earth2 forcing, SFINCS GPU scaffold, and MapLibre Decision Desk.
```

### Critical working-tree vs commit split

| Path | On `HEAD` commit? | On disk now? | Wired into live `dashboard.py`? |
| --- | --- | --- | --- |
| `src/forcing/earth2_pipeline.py` | Yes | Yes | Indirect (benchmarks only; UI uses synthetic Earth-2 curves) |
| `src/hydro/build_quadtree.py` / `run_sfincs_gpu.py` | Yes (WT also modified) | Yes | No (UI does not open `sfincs_map.nc`) |
| `src/app/dashboard.py` | **No** | Yes (untracked) | **Yes — this is the live UI** |
| `src/app/data_bridge.py` | **No** | Yes (untracked) | **Yes — primary scene loader** |
| `src/viz/webgl_flood_map.py` | **No** | Yes (untracked) | **Yes — map iframe** |
| `src/validation/benchmark_gpu_ensemble.py` | **No** | Yes | Diagnostics drawer only (JSON telemetry) |
| Phase123 `nyc_empirical_validation.py` | Only on other branches | Not in WT tree as that module | **No** |
| GPU-dashboard `cascading_risk.py` | Only on other branches | Not in WT | **No** |
| `src/viz/map_preview.py` (Folium COG overlay) | On phase123/gpu-dashboard; stub/`__init__` lineage on cleanup WT | WT has `map_preview.py` helper, not Folium product map | **No** (WebGL replaces it) |

---

## 2. Dimension Audits

### 2.1 Scientific & Hydrodynamic Physics Fidelity

#### Earlier science branches (higher fidelity design)

| Capability | Where | Mechanism |
| --- | --- | --- |
| Quadtree → DEM downscale of `hmax`/`zsmax` | `sfincs-local-pipeline` / phase123 `src/export/cloud_native_export.py` | Reads UGRID map; writes COGs; optional HydroMT path |
| Disconnected flooding removal | Disk `outputs/alienware_gpu/export_manifest.json` | `"remove_disconnected_flooding": true`, `min_connected_area_m2: 500`, `compute_mode: "cuda"` |
| Curve Number / AMC / GI NetCDF | phase123 `src/preprocessing/build_nyc_infiltration.py` | `AMC_I/II/III`, CN→Smax, GI CN deltas → baseline vs GI grids |
| Empirical FVI / 311 / FloodNet | phase123 `src/validation/nyc_empirical_validation.py` | `sample_depths_at_points`, `classify_blindspots` → `fvi_blindspot_tracts.gpkg` |
| CPU↔GPU map compare | `src/validation/compare_runs.py` (science branches) | RMSE/MAE/CSI + CFL bottleneck extract |
| Cascading EAD + S06/S07 GI benefit | gpu-dashboard `src/impact/cascading_risk.py` | Graph outages, tract EAD, `gi_counterfactual_benefit` |
| NYC susceptibility scoring | `src/impact/nyc_susceptibility.py` | Depth tiers + tract scores against real COGs |

#### Committed cleanup `HEAD` (`2599776`)

| Capability | Status |
| --- | --- |
| Earth-2 historical Ida ensemble on CUDA | **Present** — `src/forcing/earth2_pipeline.py` (`--strict-gpu`, `torch.cuda`, refuse silent CPU) |
| SFINCS Hautacam OpenACC Docker | **Present** — `src/hydro/run_sfincs_gpu.py` (`deltares/sfincs-gpu:sfincs-v2.5.0-Hautacam`, `--gpus all`) |
| `sfincs.inp` Hautacam hardening | **Present / extended in WT** — `dtmapout`, `timestep_analysis=1`, `prcfile`, CFL knobs `alpha`/`hmin`/`advlim`, optional `inftype=cna` |
| Pilot mesh scale | **Scaffold** — `_QTR_NMAX/_MMAX = 6` → **6×6** faces; log shows ~36 z-points |
| Subgrid `sbgfile` | Scaffold NetCDF writer in `build_quadtree.py` (not full HydroMT city mesh) |
| `zsmax − dem` citywide downscale | **Not on cleanup HEAD**; exists on science branches + Alienware export path |

#### Current UI loader (working tree) — synthetic substitution

`src/app/data_bridge.py`:

1. `_find_cog()` looks for `hmax_p{10,50,90}*.tif` under ensemble/portable paths.
2. `_cog_is_stub()` returns true if width/height `< 32`.
3. Observed disk: `outputs/sfincs_gpu_ensemble/cogs/hmax_p50.tif` is **6×6** → always stub.
4. Therefore `load_product_scene()` sets `enriched=True` and builds:
   - `_base_depth_field()` Gaussian compound “physics theater” (not `sfincs_map.nc` `h`/`zs`)
   - `_synthetic_buildings` / `_synthetic_points` / `_synthetic_tracts`
   - `earth2_forcing_series()` analytic hydrographs (not the NetCDF under `data/processed/earth2_forcing/`)
5. Real assets **not opened by the UI**:
   - `outputs/alienware_gpu/hmax_cog.tif` (**811×731**, EPSG:32618)
   - `outputs/sfincs_metro_ida/sfincs_map.nc`, `outputs/sfincs_queens_ida/sfincs_map.nc`
   - `outputs/benchmarks/rtx4090_ensemble_*.json` (except optional diagnostics expander)
   - `outputs/sfincs_gpu_ensemble/vector/exposed_assets.geojson` (102 real features) — UI uses synthetic buildings instead

**Fidelity judgment:** Pipeline code on cleanup is a legitimate GPU smoke/pilot path; the **dashboard scene is not a view of that physics**. Phase123/GPU-dashboard + `alienware_gpu` remain the scientifically stronger product surfaces.

---

### 2.2 Feature Inventory Matrix

| Feature | Decision Desk era (cleanup pre-16d0335 / Folium branches) | phase123 (`ce7ce6b`) | gpu-dashboard (`9784398`) | cleanup `HEAD` `2599776` | **Current WT UI** |
| --- | --- | --- | --- | --- | --- |
| MOCEJ FVI blind-spot quadrants | Partial via desk validation JSON | **Yes** (`nyc_empirical_validation`) | **Yes** (loads GPKG) | No module | **Synthetic** tracts/quadrants |
| NYC 311 / FloodNet hit metrics | Desk + validation scripts | **Yes** sampled vs COG | Loads layers if paths exist | No | **Synthetic** points + hard-coded hit rates |
| DEP GI S06 vs S07 | Limited | **CN GI NetCDF** | **EAD GI counterfactual** | No | **Synthetic** depth×0.72 / Plotly ROI |
| 3D buildings `heightroof` | MapLibre HAND desk / later 3D commits | Folium 2D markers | **PyDeck extrusions** from GeoJSON | No dashboard | **Synthetic** isometric/WebGL buildings |
| MTA / critical facilities | Official inventory PR #3 | Exposure hooks | Dashboard scatter layers | No | **Synthetic** |
| P10/P50/P90 COGs | N/A / single hmax | Export pipeline | Prefer `hmax_cog` | Ensemble GPU runner writes **6×6** COGs | Finds stubs → **ignores for display** |
| tippecanoe `.pmtiles` | N/A | Emerging | Stash/export work | Ensemble writes pmtiles on disk | Specs exist; map uses PNG frames / GeoJSON, not MVT stream |
| Story Mode presets | Desk hotspots / flyTo | N/A | Scenario list in YAML | N/A | **Yes** (4 presets) |
| Hourly flood replay | Radar/timeline desk UX | N/A | N/A | N/A | **Yes** (client JS; synthetic frames) |
| Basemap reliability | Leaflet/OSM desk HTML | Folium OSM | PyDeck Carto dark | N/A | Local MapLibre + OSM tiles + **FallbackMapEngine** |
| Cascading EAD $ | N/A | N/A | **Yes** | No | Proxy `$M` from synthetic depths |
| RTX ensemble benchmark JSON | N/A | N/A | N/A | Produced on disk (WT tools) | Collapsed diagnostics only |

**Gained in current WT UI:** Story Mode, glass HUD, client-side Play/Pause, dual MapLibre/canvas engines, Plotly forecast/GI/blind-spot tabs, portable Mac sync docs/scripts.  
**Dropped / disconnected vs earlier Alienware science:** Real COG ImageOverlay (`map_preview._rgba_overlay_from_cog`), empirical GPKG blind-spots, cascading EAD, CuPy connected-component flood cleanup in-UI, reading `alienware_gpu` / metro `sfincs_map.nc`.

---

### 2.3 NVIDIA GPU Stack Utilization

| Stack element | phase123 / local-pipeline | gpu-dashboard (`compute/backend.py`) | cleanup `HEAD` + WT runners | Current Streamlit process |
| --- | --- | --- | --- | --- |
| PyTorch CUDA / Earth-2 | Limited / offline fixtures | Torch probe in compute | **Yes** — ensemble on RTX (`strict_gpu`) | **No** (analytic curves in `data_bridge`) |
| OpenACC SFINCS Docker | External / Alienware export | Remote worker hooks | **Yes** — Hautacam image | **No** |
| CuPy / RAPIDS cuspatial | Export manifest `compute_mode: cuda` on disk | **Detect + ndimage/label** | Not primary path on cleanup | **No** |
| Torch VRAM in benchmarks | N/A | N/A | WT `benchmark_gpu_ensemble` samples VRAM | JSON only in expander |
| CPU fallback honesty | Explicit in docs | Mac→CPU seamless | Refuse silent GPU fallback when strict | UI always “succeeds” via synthetic |

**Net:** GPU cycles are spent in **offline** forcing/SFINCS/benchmark jobs. The interactive product **does not stream GPU physics**; it animates precomputed PNG frames of a synthetic field.

---

### 2.4 Frontend / Visualization Root-Cause Audit

#### Why the map was a solid black box (`#0B0F17`)

1. **Streamlit `components.html` iframe** cannot reliably fetch CDN scripts (`unpkg.com/maplibre-gl`) or WebGL contexts → MapLibre never `load`s; CSS background remains product dark slate.
2. Early basemap used **key-gated CARTO PNG** tiles → “API key required” watermark (fixed later toward OpenFreeMap/OSM).
3. Even with MapLibre up, **flood content** depended on `image` sources fed by `data_bridge` overlays; HUD glass panels rendered in HTML overlay space, creating the illusion of a finished UI over an empty GL canvas.
4. Mitigation now in WT `webgl_flood_map.py`: **inline local** `src/viz/assets/maplibre-gl.{js,css}`, OSM raster style, and **`FallbackMapEngine`** HTML5 canvas after **500ms** if MapLibre/WebGL fails — draws coastlines, flood PNG frames, isometric buildings.

#### Why forward replay felt broken / empty

1. First designs coupled hour changes to **Streamlit reruns** (slow) or MapLibre-only updates that never ran inside a dead WebGL context.
2. Current design pre-encodes **25 hourly PNG frames** + JS transport (`Play` resets to `T+00h`, default seed **`T+14h`**). Replay works on **FallbackMapEngine** even when MapLibre is dead — but still animates **synthetic** inundation, not metro SFINCS `h(t)`.

#### Earlier viz that rendered real layers more reliably

| Approach | File / branch | Why more reliable for “real” flood |
| --- | --- | --- |
| Folium + `rasterio` COG → PNG ImageOverlay | phase123/gpu-dashboard `src/viz/map_preview.py` `create_preview_map` / `_rgba_overlay_from_cog` | Server-side warps real GeoTIFF to WGS84; no WebGL/CDN; OSM tiles via Folium |
| Decision Desk static HTML | `figures/product_map.html`, `figures/desk/` | Pre-baked Leaflet assets; offline-friendly |
| PyDeck GeoJSON from scored exposure | gpu-dashboard `dashboard.build_deck_layers` | Uses on-disk GeoJSON/GPKG paths when present |

Those paths fail soft (empty map) when files missing, but **when COGs exist they show physics**, unlike the current stub→synthetic gate.

---

## 3. Orphaned / Unwired Assets on Disk

| Asset | Path | Evidence | UI status |
| --- | --- | --- | --- |
| Metro Ida hmax/zsmax COGs | `outputs/alienware_gpu/hmax_cog.tif`, `zsmax_cog.tif` | 811×731; manifest CUDA + disconnected removal | **Unwired** |
| Zarr store | `outputs/alienware_gpu/sfincs_quadtree.zarr/` | From metro map | **Unwired** |
| Metro / Queens / strata maps | `outputs/sfincs_metro_ida/sfincs_map.nc`, `…/sfincs_queens_ida/…`, `…/strata_sfincs_spike/…` | Full SFINCS NetCDFs | **Unwired** (UI ignores) |
| Pilot Hautacam map | `outputs/sfincs_quadtree_v25/sfincs_map.nc` | 6×6 scaffold; has `h`,`zs`,`hmax`,`zsmax` | Used by GPU runner only |
| Ensemble COGs / PMTiles | `outputs/sfincs_gpu_ensemble/cogs/*.tif`, `vector/*.pmtiles` | Valid COG/PMTiles headers but **6×6** rasters | Detected as stub → replaced |
| Exposed assets GeoJSON | `outputs/sfincs_gpu_ensemble/vector/exposed_assets.geojson` | 102 features, citywide bbox | **Unwired** (synthetics used) |
| RTX benchmarks | `outputs/benchmarks/rtx4090_ensemble_{,32_}benchmark.json` | VRAM, CFL, COG validation | Diagnostics expander only |
| SFINCS log audit | `outputs/benchmarks/sfincs_log_audit.json` | Process flags / GPU footer | Not shown in executive UI |
| Science validation | `outputs/validation/science_validation_*.json/geojson` | Desk-era pipeline | Not in Story Mode |
| FloodNet / validation JSON | `outputs/floodnet_*.json`, `ida_floodnet_reproduction.json` | Empirical products | Unwired |
| Decision Desk assets | `outputs/decision_desk_assets.json` (~3MB) | Production desk payload | Parallel product, not Streamlit bridge |
| Portable bundle | `outputs/nyc_flood_portable_bundle.tar.gz` | Staged COGs/PMTiles/benchmarks | Packaging only |
| Stash PR7 deltas | `stash@{0}` | dashboard/export patches on gpu-dashboard | Not applied to cleanup |

---

## 4. Side-by-Side Fidelity Snapshot (commits & paths)

| Concern | Best prior reference | Current WT behavior |
| --- | --- | --- |
| Read real `hmax` COG | `map_preview._rgba_overlay_from_cog` @ phase123; `alienware_gpu/hmax_cog.tif` | `data_bridge._base_depth_field` after stub check |
| Hourly `h(x,y,t)` from SFINCS | `sfincs_map.nc` vars `h`/`zs` (metro/queens) | Hydrograph scale × synthetic peak field → PNG frames |
| CN infiltration | phase123 `build_nyc_infiltration` AMC/GI | WT module exists (Hautacam `scs`/`CN`) but **not driving Story Mode** |
| FVI blind-spots | `classify_blindspots` → GPKG | Synthetic tracts + fixed 311/FloodNet hit rates |
| GI S06/S07 | `gi_counterfactual_benefit` + CN grids | `gi_counterfactual_breakdown` synthetic tiers |
| GPU ensemble metrics | WT benchmarks JSON | Expander only |
| Map engine | Folium OSM / Leaflet desk | Local MapLibre + FallbackMapEngine |

---

## 5. Concrete Recovery & Integration Plan

Goal: keep new Story Mode / playback / glass cockpit **without** abandoning Alienware physics.

### Phase A — Wire real rasters into `data_bridge` (highest ROI)

1. Prefer COGs in order: `outputs/alienware_gpu/hmax_cog.tif` → metro/queens derived → ensemble `hmax_p*.tif` **only if** `width≥32`.
2. For percentiles: either run true ensemble reduction on metro map, or scale a single high-res `hmax` with documented P10/P50/P90 factors **after** reading real raster (not Gaussian theater).
3. Build playback frames by downsampling the **real** WGS84 RGBA overlay (reuse `map_preview._rgba_overlay_from_cog` warping) × hour hydrograph from Earth-2 NetCDF or SFINCS `h(time)`.
4. Keep synthetic path only behind explicit `allow_synthetic=True` for CI.

### Phase B — Reattach science modules from branches (cherry-pick / copy)

| Module | Source tip | Integrate into |
| --- | ---: | --- |
| `src/validation/nyc_empirical_validation.py` | `ce7ce6b` | Blind-spot tab + KPI inland tracts |
| `src/impact/cascading_risk.py` | `9784398` | Loss KPI + Manhattan cascade story |
| `src/impact/nyc_susceptibility.py` | `b7bc19e` / `ce7ce6b` | Building depth tiers from COG sampling |
| `src/export/cloud_native_export.py` (incl. stash improvements) | `b7bc19e` + `stash@{0}` | Refresh `alienware_gpu` / ensemble COGs |
| Folium helpers | phase123 `map_preview.py` | Server-side COG→PNG when WebGL fails (complement FallbackMapEngine) |
| `src/compute/backend.py` | `9784398` | Optional CuPy disconnected-flood cleanup on export |

### Phase C — Commit hygiene on cleanup branch

1. Commit or discard the large untracked UI/validation/preprocessing tree deliberately (today **`HEAD` has no dashboard**).
2. Add `configs/nyc_scenarios.yaml` from phase123/gpu-dashboard as the shared scenario SSOT (S01–S07, `sfincs_defaults`).
3. Point Story Mode “DEP GI” at real S06/S07 COGs once exported, not `depth*0.72` alone.

### Phase D — Do not regress

- Preserve: local MapLibre bundle, FallbackMapEngine, client Play/Pause, Story presets, portable `sync_to_mac.sh`, Hautacam `sfincs.inp` hardening, Earth-2 `--strict-gpu`.
- Preserve DEM SHA `854232ba…f48c` and `data/source/` gitignore rules.

### Suggested merge topology (conceptual)

```
sfincs-local-pipeline (export/compare)
        ↓
phase123 (empirical + CN GI)
        ↓
nyc-gpu-dashboard-ead (cascading EAD + compute + PyDeck loaders)
        ↓ cherry-pick loaders into
cleanup-2c1f HEAD (Earth-2 + OpenACC runner) + WT cockpit shell
        ↓
data_bridge reads alienware_gpu / metro COGs → webgl_flood_map frames
```

---

## 6. Audit Method Notes

Commands used (non-exhaustive): `git fetch --all`, `git branch -a`, `git tag`, `git stash list`, `git log --oneline --graph --all -n 40`, `git ls-tree` across tips, `git show` on key modules, disk inventory under `outputs/` / `data/`, `rasterio`/`xarray` probes of COG/NetCDF shapes, ripgrep of WT UI for synthetic gates.

**No source/config/data files were modified for this audit except creation of this report.**
