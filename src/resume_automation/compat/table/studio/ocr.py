"""Offline OCR with a second reading of visibly separated words."""

from functools import lru_cache

from PIL import ImageOps

from resume_automation.core.errors import BatchError

MAX_PIXELS = 25_000_000


@lru_cache(maxsize=1)
def recognition_engine():
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)


def restore_spaces(engine, crop, text):
    import cv2
    import numpy as np

    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    _, ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    if ink.mean() > 127:
        ink = 255 - ink
    blank = ~ink.any(axis=0)
    edges = np.diff(np.r_[False, blank, False].astype(int))
    gaps = [
        (a, b)
        for a, b in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1))
        if a and b < crop.shape[1]
    ]
    if not gaps:
        return text
    typical = np.median([b - a for a, b in gaps])
    threshold = max(3, 2.1 * typical, 0.18 * crop.shape[0])
    cuts = [(a + b) // 2 for a, b in gaps if b - a >= threshold]
    if len(cuts) < len(text.split()) or len(cuts) >= 80:
        return text
    words, _ = engine.text_rec(np.split(crop, cuts, axis=1))
    if any(score < 0.90 or not word for word, score in words):
        return text
    spaced = " ".join(word.strip() for word, _ in words)
    # Only add spaces when both readings agree on every character and retain
    # all original word boundaries. Names and brand spellings stay intact.
    if "".join(spaced.split()) != "".join(text.split()):
        return text
    boundaries = {len("".join(spaced[:i].split())) for i, c in enumerate(spaced) if c == " "}
    if any(len("".join(text[:i].split())) not in boundaries for i, c in enumerate(text) if c == " "):
        return text
    return spaced


def ocr(image):
    import numpy as np

    if image.width * image.height > MAX_PIXELS:
        raise BatchError("An image exceeds the 25 megapixel limit.")
    pixels = np.asarray(ImageOps.exif_transpose(image).convert("RGB"))[:, :, ::-1].copy()
    engine = recognition_engine()
    results, _ = engine(pixels)
    if not results:
        return ""
    crops = engine.get_crop_img_list(pixels, [np.array(line[0], dtype=np.float32) for line in results])
    return "\n".join(restore_spaces(engine, crop, line[1]) for crop, line in zip(crops, results))
