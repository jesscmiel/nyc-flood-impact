# FloodOps release / handoff notes

Research prototype. Not an official NYC or NWS release.

## What collaborators receive

The FloodOps React UI and FastAPI backend on the working branch. UI development can start from a clone without GPU weights or untracked archives. Full Historical/Live science still needs the datasets and optional NVIDIA stack listed in [COLLABORATOR.md](./COLLABORATOR.md).

## Cold start (UI development)

```bash
git clone <repo-url>
cd nyc-flood-impact
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[ui,test]"
FLOODOPS_UI_DEV=1 PYTHONPATH=src uvicorn api.server:app --host 127.0.0.1 --port 8501
# other terminal
cd frontend && npm install && npm run dev
```

## Cold start (full integration)

```bash
pip install -e ".[ui,test,science,historical,digital-twin]"
PYTHONPATH=src python scripts/fetch_ida_historical_archives.py
cd frontend && npm run build
PYTHONPATH=src uvicorn api.server:app --host 0.0.0.0 --port 8501
```

## Legacy demo tag

`demo-ida-v1` remains the older Asset Decision Desk / `product_map.html` pack. It is not the FloodOps React handoff.

```bash
make demo-tag   # local annotated tag only; publish only when intended
```

## Honesty

UI-dev fixtures are development data. Full-integration outputs keep their observed/modeled provenance. Do not present either as operational flood warnings.
