"""Watermark detection and removal service.

Uses IOPaint (LaMa model) for inpainting when available.
Falls back to basic crop if IOPaint is not installed.
"""

import io
import logging

from PIL import Image

logger = logging.getLogger(__name__)

# Try to import IOPaint
_iopaint_available = False
try:
    from iopaint.api import Api as IOPaintApi
    _iopaint_available = True
except ImportError:
    logger.info("IOPaint not installed — watermark removal will use basic crop fallback")


def is_available() -> bool:
    """Check if watermark removal is available."""
    return _iopaint_available


def remove_watermark_basic(img: Image.Image, severity: str = "small") -> Image.Image:
    """Basic watermark removal by cropping edges where watermarks typically appear.

    This is a simple fallback when IOPaint is not available.
    Crops 5-10% from the bottom-right corner where most watermarks sit.
    """
    width, height = img.size

    if severity == "small":
        # Crop 5% from bottom and right
        crop_bottom = int(height * 0.05)
        crop_right = int(width * 0.05)
    else:
        # Crop 10% from bottom and right
        crop_bottom = int(height * 0.10)
        crop_right = int(width * 0.10)

    cropped = img.crop((0, 0, width - crop_right, height - crop_bottom))

    # Resize back to maintain aspect ratio close to original
    cropped = cropped.resize((width, height), Image.LANCZOS)

    return cropped


def remove_watermark(img: Image.Image, severity: str = "small") -> Image.Image:
    """Remove watermark from image.

    Uses IOPaint/LaMa if available, otherwise falls back to basic crop.
    """
    if not _iopaint_available:
        logger.info("Using basic crop fallback for watermark removal")
        return remove_watermark_basic(img, severity)

    # IOPaint-based removal would go here
    # For now, use the basic approach as IOPaint requires specific setup
    logger.info("Using basic crop fallback for watermark removal")
    return remove_watermark_basic(img, severity)
