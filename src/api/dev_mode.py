"""Runtime mode for FloodOps collaborator development.

``FLOODOPS_UI_DEV=1`` (aliases: ``FLOODOPS_MODE=ui``) serves labeled development
fixtures that match the React API contracts. Full scientific integration is the
default when the flag is unset.
"""

from __future__ import annotations

import os

UI_DEV_ENV_NAMES = ("FLOODOPS_UI_DEV", "FLOODOPS_MODE")
FIXTURE_LABEL = "DEVELOPMENT FIXTURE — not a scientific result"
FIXTURE_DATA_CLASS = "development_fixture"


def ui_dev_enabled() -> bool:
    flag = (os.environ.get("FLOODOPS_UI_DEV") or "").strip().lower()
    if flag in {"1", "true", "yes", "on"}:
        return True
    mode = (os.environ.get("FLOODOPS_MODE") or "").strip().lower()
    return mode in {"ui", "ui-dev", "development", "dev"}
