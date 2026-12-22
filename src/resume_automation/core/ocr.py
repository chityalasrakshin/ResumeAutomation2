"""Offline OCR with a second reading of visibly separated words."""

from functools import lru_cache

from PIL import ImageOps

from resume_automation.compat.table.studio.ocr import restore_spaces
from resume_automation.core.errors import BatchError
from resume_automation.core.scan_engine import tesseract_text, uniform_image
from resume_automation.core.settings import setting

MAX_PIXELS = 25_000_000


@lru_cache(maxsize=1)
def recognition_engine():
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)


def ocr(image):
    if image.width * image.height > MAX_PIXELS:
        raise BatchError("An image exceeds the 25 megapixel limit.")
    if uniform_image(image):
        return ""
    if setting("STUDIO_OCR_ENGINE") == "tesseract":
        return tesseract_text(image)
    import numpy as np

    pixels = np.asarray(ImageOps.exif_transpose(image).convert("RGB"))[:, :, ::-1].copy()
    engine = recognition_engine()
    results, _ = engine(pixels)
    if not results:
        return ""
    crops = engine.get_crop_img_list(pixels, [np.array(line[0], dtype=np.float32) for line in results])
    return "\n".join(restore_spaces(engine, crop, line[1]) for crop, line in zip(crops, results))
