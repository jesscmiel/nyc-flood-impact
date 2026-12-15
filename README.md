# NYC FloodOps / Flood Impact

Research flood-operations desk for **New York City** (Hurricane Ida replay + live nowcast) and a sibling **Portugal** build (Lisbon & Lower Tagus, Storm Kristin & Leonardo) on branch `feat/portugal-floodops`.

**Research screening prototype — not NWS, not official warnings, not decision-grade.**

Primary product: React/TypeScript UI (`frontend/`) + FastAPI (`src/api/server.py`). Older `figures/product_map.html` and Streamlit (`src/app/dashboard.py`) remain as science utilities, not the collaborator UI.

## Capabilities (from source)

### NYC (`main` / FloodOps branches)

- **Models / engines:** Earth2Studio precip / StormScope DiT (GPU), SFINCS / HAND pluvial screening, sewer/drainage capacity layers, cuOpt flood-aware dispatch, Ops Copilot (NVIDIA NIM when keyed, else grounded fallback), optional Cosmos VLM / OpenUSD interventions.
- **Geospatial layers:** USGS DEM screening, NLCD impervious, FEMA NFHL context, OSM drains/highways, FloodNet + 311 validation, MRMS QPE / GOES cloud when archives present.
- **API (FastAPI, port 8501):** `/api/health`, `/api/config`, `/api/scene`, `/api/weather/live`, `/api/311/flood`, `/api/nowcast/*`, `/api/historical/*`, `/api/tiles/*`, `/api/validation/ensemble`, `/api/validation/zero-shot`, `/api/block`, `/api/agent/query`, `/api/routing/optimize`, `/api/cosmos/*`, `/api/interventions/simulate`, `/api/street/*`, `/api/artifacts/*`.
- **Frontend:** MapLibre + deck.gl map, Historical/Live modes, triage / Validate / Dispatch / Copilot drawers, DemoTour (`frontend/src/`).

### Portugal (sibling worktree / branch)

- **Location on this machine:** `/home/jesscmiel/projects/portugal-floodops` (git worktree of this repo on `feat/portugal-floodops`). Shares the same remotes; checkout that branch or add a worktree.
- **Scope:** Lisbon & Lower Tagus; event `kristin_leonardo_2026`; IPMA/APA/Copernicus EMS labeling; Tagus / Sentinel-1 validation; EUR loss catalog.
- **API:** `src/api/portugal_server.py` on **port 8502** — same JSON contract as NYC plus `/api/portugal/rain/...` and `/api/validation/sentinel1`.
- **Run:** `PYTHONPATH=src python scripts/portugal/run_server.py` (or `uvicorn api.portugal_server:app --host 0.0.0.0 --port 8502`).

## Repo tree (brief)

```
frontend/          React + Vite FloodOps UI
src/api/           FastAPI server (+ portugal_server on Portugal branch)
src/forcing|forecast|hydro|ingestion|vision|viz/
data/raw|processed|forecasts|validation/   sample + regenerable rasters
figures/           legacy HTML desk + product assets
scripts/           fetch/build/run helpers
tests/             pytest
docs/COLLABORATOR.md
```

## Prerequisites

| Tool | Verified / required |
| --- | --- |
| OS | Ubuntu 22.04+ (developed on Ubuntu 22.04.5) |
| Python | **3.10+** (`requires-python`); Alienware `.venv` is **3.14.9** |
| Node.js | **20.x** (frontend); avoid mixing system Node 12 npm with Node 24 |
| Optional conda | `environment.yml` (GDAL/PROJ/GEOS/eccodes + Node 20) via mamba/conda-forge |
| Optional GPU | NVIDIA CUDA (RTX 4090 / CUDA 13 used here), Earth2Studio, StormScope weights, `cuopt-cu13` |

System libs for full science: GDAL/PROJ/GEOS (rasterio wheels usually suffice), eccodes (for `pygrib`/`cfgrib`). No paid map keys — OpenFreeMap/OSM only.

## Environment variables

```bash
cp .env.example .env
cp frontend/.env.example frontend/.env   # FLOODOPS_API_PROXY=http://127.0.0.1:8501
```

Placeholders only in `.env.example`: `FLOODOPS_UI_DEV`, `NVIDIA_API_KEY` / `NGC_API_KEY`, `NIM_BASE_URL`, `NYSDOT_511_API_KEY`, `MTA_BUS_TIME_API_KEY`. Never commit real keys.

## Quickstart (UI development — first try)

No CUDA, StormScope, or untracked archives required. Fixture responses are labeled `development_fixture`.

```bash
git clone https://github.com/jesscmiel/nyc-flood-impact.git
cd nyc-flood-impact
python3 -m venv .venv && . .venv/bin/activate
pip install -U pip
pip install -e ".[ui,test]"
# optional pin mirror: pip install -r requirements.txt  # then still pip install -e .
cd frontend && npm install && cd ..

# terminal 1 — API on :8501
FLOODOPS_UI_DEV=1 PYTHONPATH=src uvicorn api.server:app --host 127.0.0.1 --port 8501

# terminal 2 — Vite HMR
cd frontend && npm run dev
# open http://127.0.0.1:5173
```

Smoke checks:

```bash
curl -s http://127.0.0.1:8501/api/health
PYTHONPATH=. pytest tests/test_ui_dev_fixtures.py -v
```

Equivalent: `make ui-api` and `make frontend-dev`.

## Full integration (science + optional GPU)

```bash
. .venv/bin/activate
pip install -e ".[ui,test,science,historical,digital-twin,vision]"
# GPU separately: CUDA torch, Earth2Studio, cuopt-cu13 (see docs/COLLABORATOR.md)
PYTHONPATH=src python scripts/fetch_ida_historical_archives.py   # MRMS + GOES (no keys)
cd frontend && npm install && npm run build && cd ..
PYTHONPATH=src uvicorn api.server:app --host 0.0.0.0 --port 8501
# http://127.0.0.1:8501
```

Or `make floodops` / `make install`.

## Data setup

| Path | Role |
| --- | --- |
| Tracked samples under `data/forecasts/`, `data/raw/context/`, `data/processed/**` (allowlisted) | Demo / tests |
| `data/raw/impacts/nyc_311_ida.json` (~30 MB, tracked) | Offline Ida 311 archive for tests |
| `data/raw/terrain/dem_usgs_metro_work30m.tif` | Legacy DEM — keep local; do not replace casually |
| `data/source/` | Gitignored LiDAR / large DEM cache — never commit |
| `data/raw/rainfall/mrms_qpe_01h/`, `data/raw/goes16/` | Fetched via `scripts/fetch_ida_historical_archives.py` |
| `outputs/sfincs_queens_ida/forcing/mrms_spatial_precip_mmhr.nc` | Regenerable (~49 MB); not tracked |

UI-dev mode does not need rasters. Full Historical/Live returns errors or capability flags when archives/GPU are missing — it does not silently swap in fixtures.

## Tests

```bash
. .venv/bin/activate
PYTHONPATH=. pytest tests/ -v
cd frontend && npm run build
```

GPU / archive-dependent tests skip or fail closed without CUDA/weights — expected on a UI-only machine.

## Remotes

- Collaborator GitHub: `https://github.com/jesscmiel/nyc-flood-impact.git` (`origin`)
- Alternate remote on this machine: `ey-origin` → `https://github.com/jess-cmiel/nyc-flood-impact.git`

## License

Apache-2.0 for application code. Earth2Studio, OSM, NYC Open Data, NOAA MRMS/GOES, Copernicus EMS retain their own terms.
