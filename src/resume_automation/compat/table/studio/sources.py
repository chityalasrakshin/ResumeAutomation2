"""Read structured Word content, native PDF text, or locally OCR scanned pages."""

from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

import pypdfium2 as pdfium
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
from lxml import etree, html
from PIL import Image

from resume_automation.compat.table.extraction import SourceDocument, _repair_pdf_bullet_wraps
from resume_automation.compat.table.overviews import word_sections
from resume_automation.compat.table.studio.ocr import MAX_PIXELS, ocr
from resume_automation.core.cleaning import decode_text
from resume_automation.core.errors import BatchError
from resume_automation.core.office import writer_export
from resume_automation.studio.config import TEXT_FORMATS, WRITER_FORMATS

MAX_PAGES = 60
MAX_CHARS = 120_000


def word_lines(container):
    for block in container.iter_inner_content():
        if isinstance(block, Paragraph):
            text = block.text
            if text and (block._p.xpath("./w:pPr/w:numPr") or block.style.name.startswith("List Bullet")):
                text = "- " + text
            yield text
        elif isinstance(block, Table):
            for row in block.rows:
                yield " | ".join("\n".join(word_lines(_Cell(cell, block))) for cell in row._tr.tc_lst)


def read_word(content):
    doc = Document(BytesIO(content))
    lines = list(word_lines(doc))
    if len(" ".join(lines).strip()) < 32:
        images = doc.element.body.xpath(".//a:blip/@r:embed")
        if len(images) > MAX_PAGES:
            raise BatchError("The document contains too many scanned pages.")
        for image_id in images:
            with Image.open(BytesIO(doc.part.related_parts[image_id].blob)) as image:
                lines.append(ocr(image))
    stories = [
        rel.target_part.element for rel in doc.part.rels.values() if rel.reltype in (RT.HEADER, RT.FOOTER)
    ]
    paragraphs = [p for story in stories for p in story.xpath(".//w:p")]
    paragraphs.extend(doc.element.body.xpath(".//w:txbxContent//w:p"))
    extra = ["".join(p.xpath(".//w:t/text()")).strip() for p in paragraphs]
    warnings = ["Review embedded graphics."] if doc.element.body.xpath(".//w:drawing | .//w:pict") else []
    return SourceDocument("\n".join([*dict.fromkeys(extra), *lines]), warnings, tables=word_sections(doc))


def read_pdf(content):
    pages = []
    scanned = False
    with pdfium.PdfDocument(content) as document:
        if len(document) > MAX_PAGES:
            raise BatchError(f"PDFs can contain at most {MAX_PAGES} pages.")
        for page in document:
            try:
                text_page = page.get_textpage()
                try:
                    text = text_page.get_text_bounded().strip()
                finally:
                    text_page.close()
                width, height = page.get_size()
                if len(text) < 32 or (len(text) < 500 and has_large_image(page, width * height)):
                    if min(width, height) <= 0 or width * height * 4 > MAX_PIXELS:
                        raise BatchError("A PDF page exceeds the rendering limit.")
                    bitmap = page.render(scale=2)
                    try:
                        text = ocr(bitmap.to_pil()) or text
                    finally:
                        bitmap.close()
                    scanned = True
                pages.append(text)
            finally:
                page.close()
    return SourceDocument(
        _repair_pdf_bullet_wraps("\n\n".join(pages)),
        ["Review text recognized from scans."] if scanned else [],
    )


def has_large_image(page, area):
    # Scanned pages can contain a searchable running header or footer.
    for image in page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE]):
        left, bottom, right, top = image.get_bounds()
        if abs((right - left) * (top - bottom)) > area * 0.60:
            return True
    return False


def load_source(suffix, content):
    try:
        if suffix == ".docx":
            source = read_word(content)
        elif suffix in WRITER_FORMATS:
            with TemporaryDirectory() as tmp:
                folder = Path(tmp)
                original = folder / ("resume" + suffix)
                original.write_bytes(content)
                normalized = writer_export(original, folder, "docx:Office Open XML Text", template2_overrides=False)
                source = read_word(normalized.read_bytes())
        elif suffix in TEXT_FORMATS:
            text = decode_text(content)
            if suffix in {".html", ".htm"}:
                root = html.fromstring(text, parser=html.HTMLParser(no_network=True))
                etree.strip_elements(root, "script", "style", "head", "template", "noscript", with_tail=False)
                for element in root.iter("p", "div", "br", "li", "tr", "td", "section", "h1", "h2", "h3", "h4"):
                    element.tail = "\n" + (element.tail or "")
                    element.text = ("\n- " if element.tag == "li" else "\n") + (element.text or "")
                text = root.text_content()
            source = SourceDocument(text, [])
        elif suffix == ".pdf":
            source = read_pdf(content)
        else:
            with Image.open(BytesIO(content)) as image:
                frame_count = getattr(image, "n_frames", 1)
                if frame_count > MAX_PAGES:
                    raise BatchError(f"Images can contain at most {MAX_PAGES} frames.")
                frames = []
                for index in range(frame_count):
                    image.seek(index)
                    frames.append(ocr(image))
            source = SourceDocument("\n\n".join(frames), ["Review text recognized from scans."])
    except BatchError:
        raise
    except Exception as exc:
        raise BatchError("The file could not be read. Export an unlocked PDF or DOCX and retry.") from exc
    if not source.text.strip():
        raise BatchError("No readable text was found. Supply a searchable PDF, DOCX or clearer scan.")
    if len(source.text) > MAX_CHARS:
        raise BatchError("The resume exceeds the supported text length.")
    return source
