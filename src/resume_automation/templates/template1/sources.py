"""Read Template 1 scans without starting OCR for blank export pages."""

import os
from io import BytesIO

import pypdfium2 as pdfium
from PIL import Image

from resume_automation.compat.table.extraction import SourceDocument, _repair_pdf_bullet_wraps
from resume_automation.compat.table.studio import sources
from resume_automation.core.errors import BatchError
from resume_automation.core.scan_engine import tesseract_text, uniform_image


def _recognize(image):
    if image.width * image.height > sources.MAX_PIXELS:
        raise BatchError("An image exceeds the 25 megapixel limit.")
    # A white page can contain PDF objects. Check the pixels before OCR.
    if uniform_image(image):
        return None
    if os.getenv("STUDIO_OCR_ENGINE") == "tesseract":
        return tesseract_text(image)
    return sources.ocr(image)


def _pdf_page(page):
    text_page = page.get_textpage()
    try:
        text = text_page.get_text_bounded().strip()
    finally:
        text_page.close()
    width, height = page.get_size()
    if len(text) >= 500 or (len(text) >= 32 and not sources.has_large_image(page, width * height)):
        return text, False
    if min(width, height) <= 0 or width * height * 4 > sources.MAX_PIXELS:
        raise BatchError("A PDF page exceeds the rendering limit.")
    bitmap = page.render(scale=2)
    try:
        recognized = _recognize(bitmap.to_pil())
        return recognized or text, recognized is not None
    finally:
        bitmap.close()


def _pdf_source(content):
    pages = []
    scanned = False
    with pdfium.PdfDocument(content) as pdf:
        if len(pdf) > sources.MAX_PAGES:
            raise BatchError(f"PDFs can contain at most {sources.MAX_PAGES} pages.")
        for page in pdf:
            try:
                text, used_ocr = _pdf_page(page)
                scanned |= used_ocr
                if text:
                    pages.append(text)
            finally:
                page.close()
    return SourceDocument(_repair_pdf_bullet_wraps("\n\n".join(pages)),
                          ["Review text recognized from scans."] if scanned else [])


def _image_source(content):
    frames = []
    with Image.open(BytesIO(content)) as image:
        count = getattr(image, "n_frames", 1)
        if count > sources.MAX_PAGES:
            raise BatchError(f"Images can contain at most {sources.MAX_PAGES} frames.")
        for index in range(count):
            image.seek(index)
            if text := _recognize(image):
                frames.append(text)
    return SourceDocument("\n\n".join(frames), ["Review text recognized from scans."])


def load_source(suffix, content):
    if suffix == ".docx" or suffix in sources.TEXT_FORMATS or suffix in sources.WRITER_FORMATS:
        return sources.load_source(suffix, content)
    try:
        source = _pdf_source(content) if suffix == ".pdf" else _image_source(content)
    except BatchError:
        raise
    except Exception as exc:
        raise BatchError("The file could not be read. Export an unlocked PDF or DOCX and retry.") from exc
    if not source.text.strip():
        raise BatchError("No readable text was found. Supply a searchable PDF, DOCX or clearer scan.")
    if len(source.text) > sources.MAX_CHARS:
        raise BatchError("The resume exceeds the supported text length.")
    return source
