# FloodOps collaborator guide

This guide is for developers who will change the **real** FloodOps React/TypeScript UI and contribute through Git. It is not a static demo.

FloodOps is a research prototype. Historical and Live scientific outputs are not independently re-validated by the UI-dev fixture mode.

## 1. Clone

```bash
git clone <repo-url>
cd nyc-flood-impact
git checkout cursor/flood-susceptibility-cleanup-2c1f
```

## 2. Install

Python 3.10+ and Node.js 20:

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -U pip
pip install -e ".[ui,test]"
cd frontend && npm install
```

UI development (`pip install -e ".[ui,test]"`) does not install CUDA, rasterio, hydromt, or StormScope.

Full integration additionally needs:

```bash
pip install -e ".[ui,test,science,historical,digital-twin,vision]"
# then, on a GPU machine:
#   CUDA-enabled torch
#   Earth2Studio
#   pip install --extra-index-url=https://pypi.nvidia.com cuopt-cu13
```

Copy `.env.example` / `frontend/.env.example` only if you need local overrides. Never commit keys.

## 3. Start FastAPI

**UI development** (labeled fixtures, no GPU):

```bash
. .venv/bin/activate
FLOODOPS_UI_DEV=1 PYTHONPATH=src uvicorn api.server:app --host 127.0.0.1 --port 8501
```

**Full integration**:

```bash
. .venv/bin/activate
PYTHONPATH=src uvicorn api.server:app --host 0.0.0.0 --port 8501
```

Equivalent Make targets: `make ui-api` and `make floodops`.

## 4. Start the React development server

```bash
cd frontend
npm run dev
```

Open [http://127.0.0.1:5173](http://127.0.0.1:5173).

## 5. Access the built app

```bash
cd frontend && npm run build
# FastAPI serves frontend/dist when present
```

Full integration production-style URL: [http://127.0.0.1:8501](http://127.0.0.1:8501).

## 6. Edit UI components

Source lives under `frontend/src/`:

| Path | Role |
| --- | --- |
| `App.tsx` | Mode, drawers, Copilot, DemoTour, scene wiring |
| `components/MapCanvas.tsx` | MapLibre + deck.gl flood/radar/cloud |
| `components/TopBar.tsx` | Historical/Live, Copilot, settings cog |
| `components/TimelineBar.tsx` | Playback |
| `components/AssetInspector.tsx` | Selected asset |
| `components/drawers/` | Triage, Cosmos, Validate, Dispatch, Copilot |
| `lib/api.ts` | Typed `/api` client |
| `lib/types.ts` | API contracts |

Vite HMR reloads the browser after saving a component.

## 7. How frontend requests reach the backend

`npm run dev` serves the UI on port 5173. `frontend/vite.config.ts` proxies `/api` to `FLOODOPS_API_PROXY` or `http://127.0.0.1:8501`. Components call `frontend/src/lib/api.ts`; they do not talk to scientific modules directly.

## 8. UI development vs full integration

| | UI development | Full integration |
| --- | --- | --- |
| Flag | `FLOODOPS_UI_DEV=1` | unset |
| Backend | `src/api/dev_app.py` fixtures | existing FastAPI science routes |
| GPU / weights | not required | required for StormScope / Cosmos / cuOpt |
| Data label | `development_fixture` + UI banner | observed / modeled provenance from the science stack |
| Purpose | edit and interact with the real UI | run Historical/Live FloodOps |

Do not treat fixture KPI, loss, radar, or Copilot text as scientific output.

## 9. Features that need GPU or external data

| Capability | Needs |
| --- | --- |
| Historical Ida radar structure | `data/raw/rainfall/mrms_qpe_01h/*.grib2.gz` via `scripts/fetch_ida_historical_archives.py` |
| Historical GOES-16 cloud | `data/raw/goes16/ida_2021_c13/` (same script; NOAA S3, no credentials) |
| Ida 311 archive | tracked `data/raw/impacts/nyc_311_ida.json`; live SODA if network is available |
| Live weather / nowcast obs | NWS, NOAA CO-OPS, IEM NEXRAD, GOES-19/MRMS |
| StormScope DiT | Earth2Studio + CUDA + `nvidia/stormscope-goes-mrms` weights |
| Cosmos VLM | CUDA + Hugging Face Cosmos weights |
| cuOpt dispatch | `cuopt-cu13` on NVIDIA GPU |
| OpenUSD interventions | optional `usd-core` |

If those prerequisites are missing, full-integration endpoints return errors or capability flags. They do not fall back to UI-dev fixtures.

## 10. Tests

```bash
. .venv/bin/activate
PYTHONPATH=. pytest tests/test_ui_dev_fixtures.py tests/test_ida_311_archive.py -v
PYTHONPATH=. pytest tests/ -v
cd frontend && npm run build
```

GPU tests skip or fail closed when CUDA/cuOpt/weights are absent. That is expected on a UI-only machine.

## 11. Contribute

```bash
git checkout -b feat/your-ui-change
# edit frontend/src, run tests/build
git add frontend/src
git commit -m "Describe the UI change"
git push -u origin feat/your-ui-change
# open a pull request against the FloodOps branch
```

Keep scientific algorithm changes separate from UI work unless the task requires both.

## API routes the UI uses

`/api/health`, `/api/config`, `/api/scene`, `/api/weather/live`, `/api/311/flood`, `/api/nowcast/status`, `/api/nowcast/reload`, `/api/historical/...png`, `/api/nowcast/snapshots/...png`, `/api/validation/ensemble`, `/api/validation/zero-shot`, `/api/block`, `/api/agent/query`, `/api/routing/optimize`, `/api/cosmos/analyze`, `/api/interventions/simulate`.
