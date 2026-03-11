"""HTML page routes — server-side rendered views."""

from fastapi import APIRouter, Depends, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.models.job import Job
from app.models.establishment import Establishment

templates = Jinja2Templates(directory="app/templates")

router = APIRouter(tags=["pages"])


@router.get("/")
async def index(request: Request, db: AsyncSession = Depends(get_db)):
    """Main page — form + recent jobs list."""
    result = await db.execute(
        select(Job).order_by(Job.created_at.desc()).limit(20)
    )
    jobs = result.scalars().all()
    return templates.TemplateResponse("index.html", {"request": request, "jobs": jobs})


@router.get("/jobs/{job_id}")
async def job_detail(request: Request, job_id: str, db: AsyncSession = Depends(get_db)):
    """Job detail page — progress and results."""
    result = await db.execute(
        select(Job)
        .where(Job.id == job_id)
        .options(
            selectinload(Job.establishments).selectinload(Establishment.images)
        )
    )
    job = result.scalar_one_or_none()

    if not job:
        return templates.TemplateResponse("index.html", {
            "request": request, "jobs": [], "error": "Job not found",
        })

    # Filter to valid images only
    for est in job.establishments:
        est.images = [img for img in est.images if img.is_valid]

    return templates.TemplateResponse("job_detail.html", {"request": request, "job": job})
