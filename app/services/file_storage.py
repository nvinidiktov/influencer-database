"""File storage service — save images to a flat folder per job."""

import logging
import os
import re
import zipfile

from app.config import settings

logger = logging.getLogger(__name__)


def slugify(text: str) -> str:
    """Convert text to a safe file name."""
    translit = {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
        "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
        "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    }
    result = ""
    for char in text.lower():
        result += translit.get(char, char)

    result = re.sub(r"[^a-z0-9]+", "_", result)
    result = result.strip("_")
    return result[:80] or "unnamed"


def ensure_job_dir(job_id: str) -> str:
    """Create and return the single flat output directory for a job."""
    job_dir = os.path.join(settings.output_dir, job_id)
    os.makedirs(job_dir, exist_ok=True)
    return job_dir


def save_image(image_bytes: bytes, job_id: str, filename: str) -> str:
    """Save image to flat job folder. Filename should be like 'NEF_Dubrovka.jpg'."""
    job_dir = ensure_job_dir(job_id)
    if not filename.endswith(".jpg"):
        filename += ".jpg"
    filepath = os.path.join(job_dir, filename)

    with open(filepath, "wb") as f:
        f.write(image_bytes)

    logger.info("Saved image: %s", filepath)
    return filepath


def create_zip(job_id: str) -> str:
    """Create a ZIP archive of all images for a job."""
    job_dir = ensure_job_dir(job_id)
    zip_path = os.path.join(job_dir, "results.zip")

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for file in os.listdir(job_dir):
            if file == "results.zip":
                continue
            file_path = os.path.join(job_dir, file)
            if os.path.isfile(file_path):
                zf.write(file_path, file)

    logger.info("Created ZIP: %s", zip_path)
    return zip_path
