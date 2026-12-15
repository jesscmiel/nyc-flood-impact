PYTHON ?= python3
VENV ?= .venv
ACTIVATE = . $(VENV)/bin/activate
E2S_PYTHON ?= python3
DEMO_TAG ?= demo-ida-v1
FLOODOPS_HOST ?= 0.0.0.0
FLOODOPS_PORT ?= 8501

.PHONY: help setup install map validation validation-legacy live-ida live clean desk html access-pack disagreement henri-parity corridor denser-drains nest-exchange live-mrms relativize vendor test ci-guard demo-tag forcing quadtree sfincs-gpu desk-ui benchmark-gpu app dashboard pack-mac audit-log ui-api floodops frontend-dev fetch-ida-archives

help:
	@echo "FloodOps UI-dev: ui-api frontend-dev desk-ui"
	@echo "FloodOps full integration: floodops app fetch-ida-archives"
	@echo "Decision Desk / science: desk html validation henri-parity corridor denser-drains nest-exchange live-mrms vendor test demo-tag"
	@echo "Phase 2–4: forcing quadtree sfincs-gpu"
	@echo "GPU ensemble: benchmark-gpu dashboard audit-log pack-mac"
	@echo "Legacy: validation-legacy live-ida live clean"
	@echo "Earth2Studio is a dependency — set E2S_PYTHON to the Earth2Studio interpreter."

forcing:
	$(ACTIVATE) && PYTHONPATH=src $(PYTHON) -m forcing.earth2_pipeline --mode historical-ida --n-ens 4

quadtree:
	$(ACTIVATE) && PYTHONPATH=src $(PYTHON) -m hydro.build_quadtree

sfincs-gpu:
	$(ACTIVATE) && PYTHONPATH=src $(PYTHON) -m hydro.run_sfincs_gpu

# 16-member RTX 4090 Earth-2 + SFINCS v2.5.0 OpenACC benchmark → outputs/benchmarks/
benchmark-gpu:
	$(ACTIVATE) && PYTHONPATH=src $(PYTHON) -m validation.benchmark_gpu_ensemble --mode historical-ida --n-ens 16 --strict-gpu

# FloodOps FastAPI + built React frontend (full scientific integration)
app:
	$(ACTIVATE) && PYTHONPATH=src uvicorn api.server:app --host $(FLOODOPS_HOST) --port $(FLOODOPS_PORT)

floodops: app

# UI development API: labeled fixtures, no CUDA / StormScope / untracked archives
ui-api:
	$(ACTIVATE) && FLOODOPS_UI_DEV=1 PYTHONPATH=src uvicorn api.server:app --host 127.0.0.1 --port $(FLOODOPS_PORT)

frontend-dev:
	cd frontend && npm install && npm run dev

fetch-ida-archives:
	$(ACTIVATE) && PYTHONPATH=src python scripts/fetch_ida_historical_archives.py

# Legacy Streamlit cockpit (not the FloodOps React product)
dashboard:
	$(ACTIVATE) && PYTHONPATH=src streamlit run src/app/dashboard.py \
		--server.address=0.0.0.0 --server.port=8502 --server.headless=true

audit-log:
	$(ACTIVATE) && PYTHONPATH=src $(PYTHON) -m validation.audit_sfincs_log --log outputs/sfincs_quadtree_v25/sfincs.log --write-gpu-footer

# Lightweight MacBook bundle (COGs/PMTiles/benchmarks; no sfincs_map.nc / data/source)
pack-mac:
	./scripts/sync_to_mac.sh --pack-tar outputs/nyc_flood_portable_bundle.tar.gz

desk-ui:
	cd frontend && npm install && npm run build
	rm -rf figures/desk && mkdir -p figures/desk && cp -R frontend/dist/. figures/desk/

setup:
	$(PYTHON) -m venv $(VENV)

install:
	$(ACTIVATE) && python -m pip install -U pip && python -m pip install -e ".[ui,test,science,historical,digital-twin,vision]"

# Rebuild ranked desk + access demotion (needs depth TIF + exposure GPKG)
desk:
	$(ACTIVATE) && python scripts/build_decision_desk_assets.py
	$(ACTIVATE) && python scripts/expand_ida_access_replay_pack.py
	$(ACTIVATE) && python scripts/apply_desk_demo_curation.py

# Expand labeled synthetic Ida access pack + re-join
access-pack:
	$(ACTIVATE) && python scripts/expand_ida_access_replay_pack.py

# HAND vs SFINCS non-peer disagreement chips (shortlist + top-100)
disagreement:
	$(ACTIVATE) && python scripts/build_engine_disagreement.py

# Full Henri Event parity (radar + official inventory desk + shortlist + compare)
henri-parity:
	$(ACTIVATE) && python scripts/build_henri_parity.py

# P2.3 research corridor impassability (LION × HAND; not DOT closures)
corridor:
	$(ACTIVATE) && python scripts/build_corridor_impassability.py

# P2.5 denser open catch-basin inventory for capacity proxy (not SWMM)
denser-drains:
	$(ACTIVATE) && python scripts/build_denser_drain_inventory.py

# Vendor Leaflet + fonts for offline serve
vendor:
	$(ACTIVATE) && python scripts/vendor_static_assets.py

# Regenerate product_map.html from current manifest
html:
	$(ACTIVATE) && python -c "import json,sys; from pathlib import Path; \
sys.path.insert(0,'scripts'); from product_map_html import write_product_html; \
from nyc_flash_flood_case_study.config import FIGURES_DIR; \
A=FIGURES_DIR/'product_assets'; \
m=json.loads((A/'product_manifest.json').read_text()); \
p=json.loads((A/'pluvial_meta.json').read_text()) if (A/'pluvial_meta.json').exists() else {}; \
v=json.loads((A/'validation_product.json').read_text()) if (A/'validation_product.json').exists() else {}; \
print(write_product_html(m,p,v))"

relativize:
	$(ACTIVATE) && python scripts/relativize_product_paths.py

test:
	$(ACTIVATE) && PYTHONPATH=src:. python -m pytest tests/ -q --tb=short

ci-guard: test
	$(ACTIVATE) && python scripts/relativize_product_paths.py

# Annotated local tag for demo pack (does not push). See docs/RELEASE.md.
# Ignores untracked local data/outputs; fails only on modified/staged tracked files.
demo-tag:
	@test -z "$$(git status --porcelain --untracked-files=no)" || (echo "Tracked files dirty — commit or stash before tagging."; exit 1)
	@git rev-parse "$(DEMO_TAG)" >/dev/null 2>&1 && (echo "Tag $(DEMO_TAG) already exists locally."; exit 1) || true
	git tag -a "$(DEMO_TAG)" -m "Ida Decision Desk demo pack v1 (research fixtures + vendored UI)"
	@echo "Created annotated tag $(DEMO_TAG). Publish with: git push origin $(DEMO_TAG)"

# Track 3/5 product map from existing Ida assets
map:
	$(ACTIVATE) && python scripts/build_product_map.py

# Scientific factor validation pipeline (observed/modeled/synthetic tagged)
# Regenerates figures/product_assets/science_validation_*.json + validation_diags/
validation:
	$(ACTIVATE) && python scripts/run_validation_pipeline.py

# Legacy Earth2-vs-311 exploratory card
validation-legacy:
	$(ACTIVATE) && python scripts/run_validation_report.py

# Track 4: rebuild map from existing Ida clipped forecast (no new GPU run)
live-ida:
	$(ACTIVATE) && python scripts/run_live_pipeline.py --skip-forecast --with-mrms-qa

# Track 4: live-ish forecast (requires earth2studio in E2S_PYTHON env)
# Example: make live INIT=2021-09-01T12:00:00
INIT ?= 2021-09-01T12:00:00
live:
	$(E2S_PYTHON) scripts/run_earth2_forecast.py --init-time $(INIT) --steps 4 --members 1 \
		--output data/forecasts/earth2_precip_live.nc
	$(ACTIVATE) && python -c "from nyc_flash_flood_case_study.forecast import normalize_earth2_forecast; \
print(normalize_earth2_forecast('data/forecasts/earth2_precip_live.nc','data/forecasts/nyc_precip_live.nc'))"
	$(ACTIVATE) && python scripts/build_ida_v0_map.py --skip-normalize --skip-infra \
		--clipped-forecast data/forecasts/nyc_precip_live.nc --with-mrms-qa || true
	$(ACTIVATE) && python scripts/build_product_map.py

clean:
	rm -rf $(VENV) outputs/validation_product.json outputs/live_pipeline_meta.json

# P2.6 feathered nested SFINCS exchange + non-peer HAND calib (Advanced only)
nest-exchange:
	$(ACTIVATE) && python scripts/build_sfincs_nest_exchange.py

# P2.7 live MRMS QPE probe + fixture honesty status
live-mrms:
	$(ACTIVATE) && python scripts/build_live_mrms_path.py
