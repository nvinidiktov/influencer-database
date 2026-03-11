"""Image download and validation service."""

import io
import logging
from dataclasses import dataclass

import httpx
from PIL import Image

from app.config import settings

logger = logging.getLogger(__name__)


@dataclass
class ValidationResult:
    valid: bool
    reason: str = ""
    image: Image.Image | None = None
    raw_bytes: bytes = b""
    width: int = 0
    height: int = 0
    aspect_ratio: float = 0.0


async def download_and_validate(url: str) -> ValidationResult:
    """Download an image and validate its technical properties."""
    try:
        async with httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        ) as client:
            response = await client.get(url)

            if response.status_code != 200:
                return ValidationResult(valid=False, reason=f"http_{response.status_code}")

            content = response.content

            if len(content) > settings.max_image_filesize:
                return ValidationResult(valid=False, reason="too_large")

            if len(content) < settings.min_image_filesize:
                return ValidationResult(valid=False, reason="too_small_filesize")

    except httpx.TimeoutException:
        return ValidationResult(valid=False, reason="timeout")
    except Exception as e:
        logger.error("Download failed for %s: %s", url, e)
        return ValidationResult(valid=False, reason="download_error")

    # Validate image dimensions
    try:
        img = Image.open(io.BytesIO(content))
        img.load()  # Force full decode to catch corrupt images
    except Exception:
        return ValidationResult(valid=False, reason="invalid_image")

    width, height = img.size

    if width < settings.min_image_width or height < settings.min_image_height:
        return ValidationResult(valid=False, reason=f"resolution_too_low_{width}x{height}")

    # Must be horizontal (landscape)
    if height > width:
        return ValidationResult(valid=False, reason="portrait_orientation")

    # Aspect ratio check: target 4:3 (1.333), accept 1.2 to 1.8
    ratio = width / height
    if ratio < settings.min_aspect_ratio or ratio > settings.max_aspect_ratio:
        return ValidationResult(valid=False, reason=f"wrong_aspect_ratio_{ratio:.2f}")

    # Convert to RGB JPEG if needed
    if img.mode != "RGB":
        img = img.convert("RGB")

    # Downscale if too large
    if width > 1920:
        new_width = 1920
        new_height = int(height * (1920 / width))
        img = img.resize((new_width, new_height), Image.LANCZOS)
        width, height = img.size
        ratio = width / height

    # Re-encode as JPEG
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    jpeg_bytes = buf.getvalue()

    return ValidationResult(
        valid=True,
        image=img,
        raw_bytes=jpeg_bytes,
        width=width,
        height=height,
        aspect_ratio=ratio,
    )
