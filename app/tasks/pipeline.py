"""Main processing pipeline — Celery tasks for the image finding workflow."""

import asyncio
import logging

from app.tasks.celery_app import celery_app
from app.services import llm, image_search, image_validator, watermark, file_storage
from app.config import settings

logger = logging.getLogger(__name__)


def _run_async(coro):
    """Run an async coroutine from sync Celery task."""
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor() as pool:
                return pool.submit(asyncio.run, coro).result()
        return loop.run_until_complete(coro)
    except RuntimeError:
        return asyncio.run(coro)


def _update_job_status(job_id: str, status: str, **kwargs):
    """Update job status in database (sync version for Celery)."""
    from sqlalchemy import create_engine, text
    from app.config import settings

    sync_url = settings.database_url.replace("+asyncpg", "+psycopg2").replace("postgresql+psycopg2", "postgresql")
    engine = create_engine(sync_url)

    set_parts = ["status = :status", "updated_at = NOW()"]
    params = {"job_id": job_id, "status": status}

    for key, value in kwargs.items():
        set_parts.append(f"{key} = :{key}")
        params[key] = value

    query = text(f"UPDATE jobs SET {', '.join(set_parts)} WHERE id = :job_id")

    with engine.connect() as conn:
        conn.execute(query, params)
        conn.commit()
    engine.dispose()


def _update_establishment_status(est_id: str, status: str, **kwargs):
    """Update establishment status in database."""
    from sqlalchemy import create_engine, text
    from app.config import settings

    sync_url = settings.database_url.replace("+asyncpg", "+psycopg2").replace("postgresql+psycopg2", "postgresql")
    engine = create_engine(sync_url)

    set_parts = ["status = :status"]
    params = {"est_id": est_id, "status": status}

    for key, value in kwargs.items():
        set_parts.append(f"{key} = :{key}")
        params[key] = value

    query = text(f"UPDATE establishments SET {', '.join(set_parts)} WHERE id = :est_id")

    with engine.connect() as conn:
        conn.execute(query, params)
        conn.commit()
    engine.dispose()


def _insert_establishment(job_id: str, name: str, category: str, search_query: str, filename: str) -> str:
    """Insert an establishment record and return its ID."""
    import uuid
    from sqlalchemy import create_engine, text
    from app.config import settings

    sync_url = settings.database_url.replace("+asyncpg", "+psycopg2").replace("postgresql+psycopg2", "postgresql")
    engine = create_engine(sync_url)

    est_id = str(uuid.uuid4())
    query = text("""
        INSERT INTO establishments (id, job_id, name, category, search_query, filename, status)
        VALUES (:id, :job_id, :name, :category, :search_query, :filename, 'pending')
    """)

    with engine.connect() as conn:
        conn.execute(query, {
            "id": est_id, "job_id": job_id, "name": name,
            "category": category, "search_query": search_query,
            "filename": filename,
        })
        conn.commit()
    engine.dispose()
    return est_id


def _insert_image(est_id: str, source_url: str, file_path: str, width: int, height: int,
                   aspect_ratio: float, relevance_score: float, has_watermark: bool,
                   watermark_removed: bool, is_valid: bool, rejection_reason: str = ""):
    """Insert an image record."""
    import uuid
    from sqlalchemy import create_engine, text
    from app.config import settings

    sync_url = settings.database_url.replace("+asyncpg", "+psycopg2").replace("postgresql+psycopg2", "postgresql")
    engine = create_engine(sync_url)

    query = text("""
        INSERT INTO images (id, establishment_id, source_url, file_path, width, height,
                           aspect_ratio, relevance_score, has_watermark, watermark_removed,
                           is_valid, rejection_reason)
        VALUES (:id, :est_id, :source_url, :file_path, :width, :height,
                :aspect_ratio, :relevance_score, :has_watermark, :watermark_removed,
                :is_valid, :rejection_reason)
    """)

    with engine.connect() as conn:
        conn.execute(query, {
            "id": str(uuid.uuid4()), "est_id": est_id, "source_url": source_url,
            "file_path": file_path or "", "width": width, "height": height,
            "aspect_ratio": aspect_ratio, "relevance_score": relevance_score,
            "has_watermark": has_watermark, "watermark_removed": watermark_removed,
            "is_valid": is_valid, "rejection_reason": rejection_reason,
        })
        conn.commit()
    engine.dispose()


@celery_app.task(bind=True, name="process_job")
def process_job(self, job_id: str, input_text: str):
    """Main pipeline task — process a single job end-to-end."""
    logger.info("Starting job %s", job_id)

    # Step 1: Parse text
    _update_job_status(job_id, "parsing")
    establishments = llm.parse_description(input_text)

    if not establishments:
        _update_job_status(job_id, "failed", error_message="No establishments found in text")
        return {"job_id": job_id, "status": "failed", "reason": "no_establishments"}

    _update_job_status(job_id, "searching", total_establishments=len(establishments))
    logger.info("Job %s: found %d establishments", job_id, len(establishments))

    # Step 2: Process each establishment — 1 photo per establishment, flat folder
    completed = 0
    job_dir = file_storage.ensure_job_dir(job_id)

    for est in establishments:
        name = est["name"]
        category = est.get("category", "other")
        search_query = est.get("search_query", name)
        filename = est.get("filename", file_storage.slugify(name))

        est_id = _insert_establishment(job_id, name, category, search_query, filename)
        _update_establishment_status(est_id, "searching")

        # Build search queries and search
        queries = image_search.build_search_queries(name, category)
        if search_query and search_query not in queries:
            queries.insert(0, search_query)

        candidates = _run_async(
            image_search.search_images(queries, max_candidates=settings.max_candidates_per_establishment)
        )

        if not candidates:
            _update_establishment_status(est_id, "failed")
            logger.warning("Job %s: no candidates for '%s'", job_id, name)
            continue

        _update_establishment_status(est_id, "downloading")

        # Step 3: Download, validate, check relevance — find 1 good photo
        found = False
        for candidate in candidates:
            if found:
                break

            # Technical validation
            validation = _run_async(image_validator.download_and_validate(candidate.url))
            if not validation.valid:
                _insert_image(est_id, candidate.url, "", 0, 0, 0, 0, False, False, False, validation.reason)
                logger.debug("Rejected %s: %s", candidate.url, validation.reason)
                continue

            # LLM relevance check
            relevance = llm.check_image_relevance(validation.raw_bytes, name, category)

            if not relevance["is_relevant"] or relevance["confidence"] < 0.6:
                _insert_image(
                    est_id, candidate.url, "", validation.width, validation.height,
                    validation.aspect_ratio, relevance["confidence"], False, False, False,
                    "irrelevant",
                )
                logger.debug("Rejected %s: irrelevant (%.2f)", candidate.url, relevance["confidence"])
                continue

            # Watermark handling
            image_bytes = validation.raw_bytes
            wm_removed = False
            has_wm = relevance["has_watermark"]

            if has_wm:
                severity = relevance["watermark_severity"]
                if severity == "large":
                    _insert_image(
                        est_id, candidate.url, "", validation.width, validation.height,
                        validation.aspect_ratio, relevance["confidence"], True, False, False,
                        "large_watermark",
                    )
                    logger.debug("Rejected %s: large watermark", candidate.url)
                    continue

                if severity == "small" and validation.image:
                    try:
                        cleaned = watermark.remove_watermark(validation.image, severity)
                        import io
                        buf = io.BytesIO()
                        cleaned.save(buf, format="JPEG", quality=90)
                        image_bytes = buf.getvalue()
                        wm_removed = True
                    except Exception as e:
                        logger.warning("Watermark removal failed: %s", e)

            # Save the image — flat folder, named by establishment
            filepath = file_storage.save_image(image_bytes, job_id, filename)

            _insert_image(
                est_id, candidate.url, filepath, validation.width, validation.height,
                validation.aspect_ratio, relevance["confidence"], has_wm, wm_removed, True,
            )
            found = True
            logger.info("Accepted image for '%s': %s -> %s", name, candidate.url, filename)

        status = "completed" if found else "failed"
        _update_establishment_status(est_id, status, images_found=1 if found else 0)

        if found:
            completed += 1

        _update_job_status(job_id, "downloading", completed_establishments=completed)

    # Step 4: Create ZIP and finalize
    zip_path = ""
    if completed > 0:
        zip_path = file_storage.create_zip(job_id)

    final_status = "completed" if completed > 0 else "failed"
    error_msg = "" if completed > 0 else "No images found for any establishment"

    _update_job_status(
        job_id, final_status,
        completed_establishments=completed,
        output_path=job_dir,
        zip_path=zip_path,
        error_message=error_msg,
    )

    logger.info("Job %s: %s (%d/%d establishments)", job_id, final_status, completed, len(establishments))
    return {"job_id": job_id, "status": final_status, "completed": completed, "total": len(establishments)}
