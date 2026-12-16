"""Run the optional low-memory OCR executable for one image at a time."""

import os
import subprocess
from io import BytesIO

from PIL import ImageOps


def uniform_image(image):
    """Check every channel, including for grayscale and palette images."""
    extrema = image.getextrema()
    if len(image.getbands()) == 1:
        extrema = (extrema,)
    return all(low == high for low, high in extrema)


def tesseract_text(image):
    # Release the OCR process before reading another page or starting LibreOffice.
    with BytesIO() as data:
        gray = ImageOps.exif_transpose(image.convert("L"))
        gray.thumbnail((2400, 2400))
        gray.save(data, format="PPM")
        result = subprocess.run(
            ["tesseract", "stdin", "stdout", "-l", "eng"],
            input=data.getvalue(), capture_output=True, check=True, timeout=60,
            env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        )
    return result.stdout.decode("utf-8").strip()
