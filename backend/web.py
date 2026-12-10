"""Serve the built browser UI alongside the API in a single process."""

from pathlib import Path

from fastapi.staticfiles import StaticFiles

from backend.main import app


frontend_dist = Path(__file__).resolve().parents[1] / "frontend" / "dist"
app.mount("/", StaticFiles(directory=frontend_dist, html=True), name="frontend")
