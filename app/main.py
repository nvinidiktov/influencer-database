"""FastAPI application entry point."""

import os

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api.jobs import router as jobs_router
from app.api.stream import router as stream_router
from app.views.pages import router as pages_router
from app.config import settings

app = FastAPI(title="Objects Foto", version="0.1.0")

# Mount static files
app.mount("/static", StaticFiles(directory="app/static"), name="static")

# Serve output images
os.makedirs(settings.output_dir, exist_ok=True)
app.mount("/output", StaticFiles(directory=settings.output_dir), name="output")

# Register routers
app.include_router(jobs_router)
app.include_router(stream_router)
app.include_router(pages_router)
