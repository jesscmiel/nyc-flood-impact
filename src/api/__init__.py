"""Commercial FastAPI surface for the NYC Flood Decision Desk."""

from .server import app, create_app

__all__ = ["app", "create_app"]
