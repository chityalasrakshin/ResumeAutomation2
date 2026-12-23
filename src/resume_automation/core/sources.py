"""Read structured Word content, native PDF text, or locally OCR scanned pages."""

import re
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

from resume_automation.compat.table.studio.sources import has_large_image
from resume_automation.compat.universal.extraction import (
    SourceDocument,
    _repair_pdf_bullet_wraps,
    join_pdf_pages,
    pdf_page_text,
    repair_native_pdf_bullet_wraps,
)
from resume_automation.compat.universal.mapping import EDUCATION, SUMMARY
from resume_automation.core.cleaning import decode_text
from resume_automation.core.errors import BatchError
from resume_automation.core.evidence.overviews import _OVERVIEW, WORK_ITEMS, word_sections
from resume_automation.core.evidence.section_evidence import (
    field_pairs,
    include_profile_introduction,
    section_heading,
)
from resume_automation.core.ocr import MAX_PIXELS, ocr
from resume_automation.core.office import writer_export
from resume_automation.core.settings import TEXT_FORMATS, WRITER_FORMATS

MAX_PAGES = 60
MAX_CHARS = 120_000


_PROJECT_TITLES = {"project", "project name", "project title", "name of the project"}


def _project_column_order(pair):
    label, _ = pair
    if label in _PROJECT_TITLES:
        return 0
    if re.fullmatch(WORK_ITEMS, label, re.I):
        return 3
    return 2 if _OVERVIEW.fullmatch(label) else 1


def _word_field(label, value):
    if re.fullmatch(WORK_ITEMS, label, re.I):
        yield label + ":"
        for line in value.splitlines():
            if line.strip():
                yield "- " + re.sub(r"^(?:[-*\u2022\u25aa\u25cf]\s+)", "", line.strip())
    else:
        yield f"{label} | {' '.join(value.split())}"


def word_table_lines(table):
    section = ""
    columns = []
    for index, row in enumerate(table.rows):
        cells = ["\n".join(word_lines(_Cell(cell, table), preserve_layout=True)).strip() for cell in row._tr.tc_lst]
        if index == 0:
            labels = [value.strip(" :").casefold() for value in cells]
            if _PROJECT_TITLES.intersection(labels) and not field_pairs(cells) and any(
                re.fullmatch(r"(?:project )?(?:duration|dates?|period|description|overview)", label)
                for label in labels
            ):
                # A row of project headers describes one assignment per subsequent row.
                columns = labels
                continue
        if columns and len(columns) == len(cells):
            pairs = [(label, value) for label, value in zip(columns, cells) if value]
            for label, value in sorted(pairs, key=_project_column_order):
                yield from _word_field(label, value)
            continue
        if len(cells) == 1:
            section = section_heading(cells[0].split("\n", 1)[0].rstrip(":"))
        label = cells[0].rstrip(" :") if cells else ""
        if len(cells) == 2 and (_OVERVIEW.fullmatch(label) or re.fullmatch(WORK_ITEMS, label, re.I)):
            yield from _word_field(label, cells[1])
        elif len(cells) > 2 and (pairs := field_pairs(cells)):
            for label, value in pairs:
                yield from _word_field(label, value)
        elif section == EDUCATION and len(cells) > 1:
            yield " | ".join(line.strip() for cell in cells for line in cell.splitlines() if line.strip())
        else:
            yield " | ".join(cells)


def list_prefix(paragraph, counts):
    """Word stores automatic list numbers in numbering.xml, outside paragraph text."""
    properties = paragraph._p.xpath("./w:pPr/w:numPr")
    style = paragraph.style
    while not properties and style is not None:
        properties = style.element.xpath("./w:pPr/w:numPr")
        style = style.base_style
    if not properties:
        return "- " if paragraph.style.name.startswith("List Bullet") else ""
    num_id = properties[0].xpath("w:numId/@w:val")
    if not num_id or num_id[0] == "0":
        return ""
    level = next(iter(properties[0].xpath("w:ilvl/@w:val")), "0")
    numbering = paragraph.part.numbering_part.element
    numbers = numbering.xpath(f'w:num[@w:numId="{int(num_id[0])}"]')
    if not numbers:
        return "- "
    number = numbers[0]
    abstract = number.xpath("w:abstractNumId/@w:val")[0]
    level_path = f'w:abstractNum[@w:abstractNumId="{int(abstract)}"]/w:lvl[@w:ilvl="{int(level)}"]'
    if numbering.xpath(level_path + "/w:numFmt/@w:val") != ["decimal"]:
        return "- "
    start = number.xpath(f'w:lvlOverride[@w:ilvl="{int(level)}"]/w:startOverride/@w:val') or numbering.xpath(level_path + "/w:start/@w:val")
    identity = (num_id[0], level)
    counts[identity] = counts.get(identity, int(start[0]) - 1 if start else 0) + 1
    for deeper in list(counts):
        if deeper[0] == identity[0] and int(deeper[1]) > int(level):
            del counts[deeper]
    return f"{counts[identity]}. "


def word_lines(container, *, preserve_layout=False):
    counts = {}
    section = ""
    for block in container.iter_inner_content():
        if isinstance(block, Paragraph):
            text = block.text
            if preserve_layout:
                heading = section_heading(text.partition(":")[0].strip())
                if heading:
                    section = heading
                elif section == SUMMARY or (not section and not isinstance(container, _Cell)):
                    # A Word paragraph is a source boundary. A line break within it is a wrap.
                    yield ""
            if text:
                text = list_prefix(block, counts) + text
            yield text
        elif isinstance(block, Table):
            if preserve_layout:
                yield from word_table_lines(block)
            else:
                for row in block.rows:
                    yield " | ".join(
                        "\n".join(word_lines(_Cell(cell, block), preserve_layout=False)) for cell in row._tr.tc_lst
                    )


def read_word(content, capture=None, *, preserve_layout=False):
    doc = Document(BytesIO(content))
    lines = list(word_lines(doc, preserve_layout=preserve_layout))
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
    if capture:
        capture(doc, lines)
    return SourceDocument(
        "\n".join([*dict.fromkeys(extra), *lines]),
        warnings,
        tables=word_sections(doc),
        project_text="" if preserve_layout else "\n".join(word_lines(doc, preserve_layout=True)),
    )


def read_pdf(content, capture=None, *, preserve_layout=False):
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
                use_ocr = len(text) < 32 or (len(text) < 500 and has_large_image(page, width * height))
                if use_ocr:
                    if min(width, height) <= 0 or width * height * 4 > MAX_PIXELS:
                        raise BatchError("A PDF page exceeds the rendering limit.")
                    bitmap = page.render(scale=2)
                    try:
                        image = bitmap.to_pil()
                        # Word exports can end with a blank page. Only start the OCR
                        # model when at least one channel contains visible variation.
                        use_ocr = any(low != high for low, high in image.getextrema())
                        if use_ocr:
                            text = ocr(image) or text
                            scanned = True
                    finally:
                        bitmap.close()
                if preserve_layout:
                    pages.append(_repair_pdf_bullet_wraps(text) if use_ocr
                                 else pdf_page_text(page, len(pages) + 1, text))
                else:
                    pages.append(text)
                if capture:
                    capture(page, len(pages), text, use_ocr)
            finally:
                page.close()
    return SourceDocument(
        join_pdf_pages(pages) if preserve_layout else repair_native_pdf_bullet_wraps("\n\n".join(pages)),
        ["Review text recognized from scans."] if scanned else [],
        # Preserve role headers that the narrative reader might join to a preceding bullet.
        project_text="" if preserve_layout else "\n\n".join(pages),
    )


def load_source(suffix, content, *, capture_pdf=None, capture_word=None, preserve_layout=False):
    try:
        if suffix == ".docx":
            source = read_word(content, capture_word, preserve_layout=preserve_layout)
        elif suffix in WRITER_FORMATS:
            with TemporaryDirectory() as tmp:
                folder = Path(tmp)
                original = folder / ("resume" + suffix)
                original.write_bytes(content)
                normalized = writer_export(original, folder, "docx:Office Open XML Text")
                source = read_word(normalized.read_bytes(), capture_word, preserve_layout=preserve_layout)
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
            source = read_pdf(content, capture_pdf, preserve_layout=preserve_layout)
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
    if preserve_layout:
        source.text = include_profile_introduction(source.text)
    return source
