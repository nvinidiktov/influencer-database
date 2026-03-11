"""Celery application configuration."""

from celery import Celery

from app.config import settings

celery_app = Celery(
    "objects_foto",
    broker=settings.redis_url,
    backend=settings.redis_url.replace("/0", "/1"),
    include=[
        "app.tasks.pipeline",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    task_track_started=True,
    task_default_retry_delay=30,
    task_max_retries=3,
)
