"""Pydantic schemas for API request/response."""

from datetime import datetime

from pydantic import BaseModel


class JobCreate(BaseModel):
    text: str
    agent_name: str = ""


class ImageOut(BaseModel):
    id: str
    source_url: str
    file_path: str
    width: int
    height: int
    is_valid: bool
    relevance_score: float | None
    has_watermark: bool
    watermark_removed: bool

    model_config = {"from_attributes": True}


class EstablishmentOut(BaseModel):
    id: str
    name: str
    category: str | None
    status: str
    images_found: int
    filename: str | None
    images: list[ImageOut] = []

    model_config = {"from_attributes": True}


class JobOut(BaseModel):
    id: str
    status: str
    created_at: datetime
    input_text: str
    agent_name: str | None
    total_establishments: int
    completed_establishments: int
    zip_path: str | None
    error_message: str | None

    model_config = {"from_attributes": True}


class JobDetail(JobOut):
    establishments: list[EstablishmentOut] = []
