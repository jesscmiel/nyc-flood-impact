# NYC FloodOps — product one-pager

Interactive research desk for NYC flood operations. Historical mode replays Hurricane Ida; Live mode uses NOAA observations and StormScope when the GPU stack is installed.

**Not NWS. Not decision-grade. Not an official NYC operational system.**

## Current product surface

- React/TypeScript UI in `frontend/`
- FastAPI backend in `src/api/server.py`
- Built UI served from `frontend/dist` on port 8501
- Vite development server on port 5173 with `/api` proxy

Collaborator setup: [COLLABORATOR.md](./COLLABORATOR.md).

## Modes

| Mode | What it is | What it is not |
| --- | --- | --- |
| Historical | Ida 2021 replay using committed science inputs plus downloaded MRMS/GOES archives | A live forecast |
| Live | NOAA-fed nowcast + StormScope when Earth2Studio/CUDA/weights are available | A certified warning product |
| UI development (`FLOODOPS_UI_DEV=1`) | Labeled fixtures for frontend work | Scientific results |

## Cold start (UI development)

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[ui,test]"
cd frontend && npm install && npm run dev
# separate terminal:
FLOODOPS_UI_DEV=1 PYTHONPATH=src uvicorn api.server:app --host 127.0.0.1 --port 8501
```

## Cold start (full integration)

```bash
pip install -e ".[ui,test,science,historical]"
PYTHONPATH=src python scripts/fetch_ida_historical_archives.py
cd frontend && npm run build
PYTHONPATH=src uvicorn api.server:app --host 0.0.0.0 --port 8501
```

## Honesty

- Observed: FloodNet, 311, MRMS, GOES, NWS/CO-OPS when those feeds are actually loaded.
- Modeled: HAND/SFINCS depths, StormScope nowcast, HAZUS-style loss.
- Development fixtures: UI-dev mode only, explicitly labeled.
- Legacy Leaflet `product_map.html` and Streamlit dashboard are not the FloodOps React product.
