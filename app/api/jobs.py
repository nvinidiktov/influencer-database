"""API endpoints for job management."""

import os
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.models.job import Job
from app.models.establishment import Establishment
from app.models.image import Image
from app.schemas.job import JobCreate, JobOut, JobDetail
from app.tasks.pipeline import process_job

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


@router.post("", status_code=201)
async def create_job(data: JobCreate, db: AsyncSession = Depends(get_db)):
    """Submit a new text description for processing."""
    if not data.text.strip():
        raise HTTPException(400, "Text cannot be empty")

    job = Job(
        id=str(uuid.uuid4()),
        input_text=data.text.strip(),
        agent_name=data.agent_name or None,
        status="pending",
    )
    db.add(job)
    await db.commit()

    # Dispatch Celery task
    task = process_job.delay(job.id, job.input_text)

    # Save task ID
    job.celery_task_id = task.id
    await db.commit()

    return {"job_id": job.id, "status": "pending", "message": "Job created. Processing will begin shortly."}


@router.get("", response_model=list[JobOut])
async def list_jobs(limit: int = 20, db: AsyncSession = Depends(get_db)):
    """List recent jobs."""
    result = await db.execute(
        select(Job).order_by(Job.created_at.desc()).limit(limit)
    )
    return result.scalars().all()


@router.get("/{job_id}", response_model=JobDetail)
async def get_job(job_id: str, db: AsyncSession = Depends(get_db)):
    """Get job status and results with establishments and images."""
    result = await db.execute(
        select(Job)
        .where(Job.id == job_id)
        .options(
            selectinload(Job.establishments).selectinload(Establishment.images)
        )
    )
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(404, "Job not found")

    # Filter only valid images for the response
    for est in job.establishments:
        est.images = [img for img in est.images if img.is_valid]

    return job


@router.get("/{job_id}/download")
async def download_zip(job_id: str, db: AsyncSession = Depends(get_db)):
    """Download ZIP archive of all images for a job."""
    result = await db.execute(select(Job).where(Job.id == job_id))
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(404, "Job not found")

    if not job.zip_path or not os.path.exists(job.zip_path):
        raise HTTPException(404, "ZIP not ready yet")

    return FileResponse(
        job.zip_path,
        media_type="application/zip",
        filename=f"images_{job_id[:8]}.zip",
    )


@router.post("/{job_id}/retry")
async def retry_job(job_id: str, db: AsyncSession = Depends(get_db)):
    """Retry a failed job."""
    result = await db.execute(select(Job).where(Job.id == job_id))
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(404, "Job not found")

    if job.status not in ("failed", "completed"):
        raise HTTPException(400, "Job is still processing")

    # Reset and re-dispatch
    job.status = "pending"
    job.error_message = None
    job.completed_establishments = 0
    await db.commit()

    task = process_job.delay(job.id, job.input_text)
    job.celery_task_id = task.id
    await db.commit()

    return {"job_id": job.id, "status": "pending", "message": "Job retrying."}
