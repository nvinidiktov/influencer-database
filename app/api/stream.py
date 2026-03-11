"""Server-Sent Events endpoint for real-time job progress."""

import asyncio
import json

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from app.database import get_db, async_session
from app.models.job import Job

router = APIRouter(prefix="/api/jobs", tags=["stream"])


@router.get("/{job_id}/stream")
async def job_stream(job_id: str):
    """SSE endpoint — streams job progress updates."""

    async def event_generator():
        while True:
            async with async_session() as db:
                result = await db.execute(select(Job).where(Job.id == job_id))
                job = result.scalar_one_or_none()

                if not job:
                    yield {"event": "error", "data": json.dumps({"error": "Job not found"})}
                    break

                data = {
                    "status": job.status,
                    "total": job.total_establishments,
                    "completed": job.completed_establishments,
                    "error": job.error_message,
                }
                yield {"event": "progress", "data": json.dumps(data)}

                if job.status in ("completed", "failed"):
                    yield {"event": "done", "data": json.dumps(data)}
                    break

            await asyncio.sleep(2)

    return EventSourceResponse(event_generator())
