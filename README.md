# NYC FloodOps

Interactive NYC flood operations desk: React/TypeScript UI + FastAPI backend.

Research prototype for Hurricane Ida replay and live StormScope nowcasting. **Not NWS. Not decision-grade.**

The current product is the FloodOps React app served by FastAPI. Older `product_map.html` and Streamlit surfaces remain in the repo for science utilities; they are not the collaborator UI.

## Collaborator UI development

This path is for editing the real FloodOps React application. It does **not** require CUDA, StormScope weights, rasterio, hydromt, or untracked historical archives.

```bash
git clone <repo-url>
cd nyc-flood-impact
python3 -m venv .venv && . .venv/bin/activate
pip install -U pip && pip install -e ".[ui,test]"
cd frontend && npm install && cd ..

# terminal 1 — labeled development fixtures
FLOODOPS_UI_DEV=1 PYTHONPATH=src uvicorn api.server:app --host 127.0.0.1 --port 8501

# terminal 2 — Vite HMR
cd frontend && npm run dev
# http://127.0.0.1:5173
```

Vite proxies `/api` to `FLOODOPS_API_PROXY` (default `http://127.0.0.1:8501`). Fixture responses are tagged `development_fixture` and the UI shows a **DEVELOPMENT FIXTURE** banner. Those values are not scientific results.

See [docs/COLLABORATOR.md](docs/COLLABORATOR.md).

## Full integration

Uses the existing FastAPI science stack when prerequisites are present.

```bash
. .venv/bin/activate
pip install -e ".[ui,test,science,historical,digital-twin,vision]"
# GPU extras, installed separately:
#   CUDA torch matching the local driver
#   Earth2Studio
#   pip install --extra-index-url=https://pypi.nvidia.com cuopt-cu13

PYTHONPATH=src python scripts/fetch_ida_historical_archives.py   # observed MRMS + GOES-16
cd frontend && npm install && npm run build && cd ..
PYTHONPATH=src uvicorn api.server:app --host 0.0.0.0 --port 8501
# http://127.0.0.1:8501
```

Missing GPU / archives produce API errors or capability flags. Full integration does not silently replace StormScope, MRMS, GOES, FloodNet, or 311 observations with fixtures.

## Requirements

| Tool | Version |
| --- | --- |
| Python | 3.10+ (3.12–3.14 used in development) |
| Node.js | 20.x |
| npm | bundled with Node 20 |

Optional: NVIDIA GPU, Earth2Studio, StormScope / Cosmos weights, `cuopt-cu13`, `usd-core`.

## Tests and build

```bash
PYTHONPATH=. pytest tests/ -v
cd frontend && npm run build
```

## Architecture

- `frontend/src/` — React UI (`App.tsx`, `components/`, drawers, `lib/api.ts`)
- `src/api/server.py` — FastAPI routes; UI-dev fixtures when `FLOODOPS_UI_DEV=1`
- `src/forcing/`, `src/forecast/`, `src/ingestion/` — live/historical science paths
- Vite dev: browser → `http://127.0.0.1:5173/api/...` → FastAPI `:8501`

## License

Apache-2.0 for application code. Earth2Studio, OSM, NYC Open Data, NOAA MRMS/GOES retain their own terms.
