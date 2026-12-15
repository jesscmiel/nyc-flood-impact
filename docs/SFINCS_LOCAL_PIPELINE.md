# SFINCS v2.5.0 local GPU pipeline (Hautacam / RTX 4090)

End-to-end Earth-2 CUDA forcing → SFINCS OpenACC (`deltares/sfincs-gpu:sfincs-v2.5.0-Hautacam`) → COG / PMTiles. The current interactive product is FloodOps (FastAPI + React) on port 8501. Streamlit remains available as `make dashboard` on port 8502.

## Quick start

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -U pip && pip install -e '.[test,hydro-gpu]'
pip install streamlit pydeck starlette   # optional legacy Streamlit dashboard

# Earth-2 historical Ida forcing (CUDA)
make forcing
# or: PYTHONPATH=src python -m forcing.earth2_pipeline --mode historical-ida --n-ens 16 --strict-gpu

# Quadtree + Hautacam sfincs.inp (dtmapout, timestep_analysis=1)
make quadtree

# OpenACC GPU ensemble → P10/P50/P90 COGs + tippecanoe PMTiles
make sfincs-gpu

# 16-member RTX 4090 benchmark (JSON + Markdown telemetry)
make benchmark-gpu
# 32-member tuned CFL run:
PYTHONPATH=src python -m validation.benchmark_gpu_ensemble --mode historical-ida --n-ens 32 --strict-gpu
# quick CI path:
PYTHONPATH=src python -m validation.benchmark_gpu_ensemble --mode historical-ida --n-ens 4 --dry-run

# Audit latest Hautacam sfincs.log (process flags + OpenACC/cc89 footer)
PYTHONPATH=src python -m validation.audit_sfincs_log --log outputs/sfincs_quadtree_v25/sfincs.log --write-gpu-footer

# FloodOps React + FastAPI (full integration)
make app
# Legacy Streamlit cockpit:
# make dashboard
```

## Hautacam `sfincs.inp` hardening

| Key | Value | Why |
| --- | --- | --- |
| `dtmapout` | `3600` | Replaces deprecated `dtout` for unambiguous map output intervals |
| `prcfile` | `sfincs.prcp` | Replaces deprecated `precipfile` |
| `timestep_analysis` | `1` | Exports `average_required_timestep` / `percentage_limiting_timestep` |
| `storecumprcp` | `1` | Set whenever infiltration (`qinf` or spatial CN) is enabled |
| `inftype` / `inffile` | `cna` / `sfincs.infiltration.nc` | Spatial Curve Number NetCDF (`scs` + companion `CN`/`Smax`/`inf_rate`) |
| `alpha` / `hmin` / `advlim` | from `configs/nyc_scenarios.yaml` `sfincs_defaults` | CFL stabilization for micro-cells |
| `srcfile` / `disfile` | optional | Drainage sources are deduped onto distinct quadtree cells (cell-width offset) so OpenACC discharge loops avoid `atomic` collapse |

Legacy DEM SHA **must** remain `854232ba…f48c` (`data/raw/terrain/dem_usgs_metro_work30m.tif`). `data/source/` stays gitignored / untracked.

## Benchmark artifacts

`make benchmark-gpu` writes:

- `outputs/benchmarks/rtx4090_ensemble_benchmark.json` / `.md` (16-member)
- `outputs/benchmarks/rtx4090_ensemble_32_benchmark.json` / `.md` (32-member + 16↔32 comparison)
- `outputs/benchmarks/sfincs_log_audit.json`

Fields include VRAM (`torch.cuda.max_memory_allocated` + `nvidia-smi`), stage latencies (Earth-2, quadtree, SFINCS OpenACC, COG validate, PMTiles validate), `ensemble_members_per_min`, top-20 CFL cells, `min_cfl_dt`, and COG/PMTiles validation.

## Dashboard — NYC Compound Flood Intelligence Platform

`src/app/dashboard.py` + `src/app/data_bridge.py` + `src/viz/webgl_flood_map.py`:

- **No markdown HTML leaks** — layout uses Streamlit primitives; MapLibre HTML/CSS/JS only via `components.html`.
- **Story Mode presets** — Gowanus compound surge, Inland Queens blind-spot, DEP GI counterfactual, Lower Manhattan cascade.
- **Full-bleed MapLibre WebGL** — georeferenced P10/P50/P90/Spread/GI-delta flood rasters, 3D extruded buildings, FVI tracts, facilities, layer drawer + tooltips.
- **Earth-2 forecast panels** — Plotly rainfall uncertainty band + surge/depth hydrograph; GI ROI; blind-spot matrix.
- **Engineering & GPU Solver Diagnostics** — collapsed expander only.

```bash
make app
# PYTHONPATH=src uvicorn api.server:app --host 0.0.0.0 --port 8501
# → http://localhost:8501
# UI development: FLOODOPS_UI_DEV=1 make ui-api  and  cd frontend && npm run dev
```

## Sync GPU workstation → MacBook (offline dashboard)

Two-step workflow after a GPU ensemble/benchmark on the local CUDA workstation:

```bash
# On the workstation — package lightweight dashboard artifacts only
# (excludes sfincs_map.nc and data/source/)
scripts/sync_to_mac.sh --pack-tar outputs/nyc_flood_portable_bundle.tar.gz
# or direct Tailscale rsync:
# scripts/sync_to_mac.sh --push-mac <mac-tailscale-host>

# On the MacBook
cd ~/projects/nyc-flood-impact   # or your clone path
git pull
# Option A: unpack the tarball into the repo (preserves outputs/cogs + outputs/pmtiles layout)
tar -xzf /path/to/nyc_flood_portable_bundle.tar.gz
# Option B: if you used --push-mac, rsync already landed files under ~/nyc-flood-impact-portable —
#           copy/symlink outputs/cogs, outputs/pmtiles, outputs/benchmarks into this clone.

python3 -m venv .venv && source .venv/bin/activate
pip install -U pip && pip install -e '.[test,hydro-gpu]'
pip install streamlit pydeck starlette
make dashboard   # optional legacy Streamlit cockpit on port 8502
make floodops    # FloodOps FastAPI + React UI on port 8501
```

`scripts/sync_to_mac.sh` writes `bundle_manifest.json` (SHA-256 per file). After `--pack-tar` it extracts to a temp dir and re-validates checksums before exiting 0.

## Modules

| Path | Role |
| --- | --- |
| `src/forcing/earth2_pipeline.py` | Earth-2 CUDA precip ensembles |
| `src/hydro/build_quadtree.py` | Quadtree mesh + Hautacam `sfincs.inp` |
| `src/hydro/run_sfincs_gpu.py` | Docker OpenACC runner + COG/PMTiles export |
| `src/preprocessing/build_nyc_infiltration.py` | Spatial CN NetCDF (`inftype=cna`) |
| `src/validation/benchmark_gpu_ensemble.py` | RTX 4090 ensemble harness |
| `src/validation/audit_sfincs_log.py` | Hautacam `sfincs.log` process/GPU audit |
| `src/viz/ensemble_layers.py` | Percentile COG/PMTiles + KPI helpers |
| `src/app/dashboard.py` | Streamlit decision desk |
| `src/app/pmtiles_static.py` | Byte-range PMTiles static mount |
| `scripts/sync_to_mac.sh` | Portable MacBook bundle / rsync |

## Tests

```bash
make test
# PYTHONPATH=. pytest tests/ -v
```

Expect `> 78 passed`, DEM SHA intact, and coverage in:

- `tests/test_gpu_ensemble_benchmark.py`
- `tests/test_dashboard_pmtiles_ensemble.py`
- `tests/test_sfincs_quadtree_gpu.py`
- `tests/test_audit_sfincs_log.py`
