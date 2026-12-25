"""Read structured Word content, native PDF text, or locally OCR scanned pages."""

import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

import pypdfium2 as pdfium
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
from lxml import etree, html
from PIL import Image, ImageOps

from resume_automation.compat.table.studio.sources import has_large_image
from resume_automation.compat.universal.extraction import (
    SourceDocument as BaseSourceDocument,
)
from resume_automation.compat.universal.extraction import (
    _repair_pdf_bullet_wraps,
    join_pdf_pages,
    pdf_page_text,
    repair_native_pdf_bullet_wraps,
)
from resume_automation.compat.universal.mapping import EDUCATION, SUMMARY
from resume_automation.core.cleaning import PAGE, decode_text, join_ordinals, normalize_bullet
from resume_automation.core.errors import BatchError
from resume_automation.core.evidence.overviews import _OVERVIEW, WORK_ITEMS, word_sections
from resume_automation.core.evidence.section_evidence import (
    field_pairs,
    include_profile_introduction,
    section_heading,
)
from resume_automation.core.evidence.skill_lists import is_skill_heading, skill_columns
from resume_automation.core.ocr import MAX_PIXELS, ocr
from resume_automation.core.office import writer_export
from resume_automation.core.scan_engine import uniform_image
from resume_automation.core.settings import TEXT_FORMATS, WRITER_FORMATS
from resume_automation.core.source import textbox_paragraphs


@dataclass
class SourceDocument(BaseSourceDocument):
    # Parallel to page_images, including when blank pages were skipped.
    image_texts: tuple[str, ...] = ()


MAX_PAGES = 60
MAX_CHARS = 120_000
MAX_VISION_PAGES = 12
MAX_VISION_EDGE = 2000
MAX_VISION_BYTES = 512 * 1024  # Per page, at most 8 MiB total after base64.


def vision_jpeg(image):
    page = ImageOps.exif_transpose(image)
    page.thumbnail((MAX_VISION_EDGE, MAX_VISION_EDGE))
    if "A" in page.getbands() or "transparency" in page.info:
        rgba = page.convert("RGBA")
        page = Image.new("RGB", rgba.size, "white")
        page.paste(rgba, mask=rgba.getchannel("A"))
    else:
        page = page.convert("RGB")
    while True:
        output = BytesIO()
        page.save(output, "JPEG", quality=85)
        if output.tell() <= MAX_VISION_BYTES:
            return output.getvalue()
        page.thumbnail((max(1, page.width * 3 // 4), max(1, page.height * 3 // 4)))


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
    rows = [
        ["\n".join(word_lines(_Cell(cell, table), preserve_layout=True)).strip() for cell in row._tr.tc_lst]
        for row in table.rows
    ]
    if rows and len(rows[0]) > 1 and all(len(row) == len(rows[0]) for row in rows):
        # Side-by-side sections can span many rows or share one tall row.
        headings = [cell.partition("\n")[0].rstrip(" :") for cell in rows[0]]
        if all(section_heading(h) for h in headings):
            for column in zip(*rows):
                yield from filter(None, column)
            return
        if len(rows) > 1 and all("\n" not in c for c in rows[0]) and skill_columns(" | ".join(headings)):
            for row in rows[1:]:
                for label, value in zip(headings, row):
                    if value:
                        yield from _word_field(label, value)
            return
    for index, cells in enumerate(rows):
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
        elif len(cells) >= 4 and len(cells) % 2 == 0 and all(
            is_skill_heading(c.rstrip(" :")) for c in cells[::2]
        ):
            for label, value in zip(cells[::2], cells[1::2]):
                yield from _word_field(label.rstrip(" :"), value)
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
    extra = []

    def add_story(nodes, tag):
        for node in nodes:
            for line in Paragraph(node, doc).text.splitlines():
                if value := line.strip():
                    extra.append(f"[{tag}] {value}" if preserve_layout else value)

    for rel in doc.part.rels.values():
        if rel.reltype in (RT.HEADER, RT.FOOTER):
            story = rel.target_part.element
            tag = "Header" if rel.reltype == RT.HEADER else "Footer"
            add_story(story.xpath(".//w:p[not(ancestor::w:txbxContent)]"), tag)
            add_story(textbox_paragraphs(story), tag + " textbox")
    add_story(textbox_paragraphs(doc.element.body), "Textbox")
    warnings = ["Review embedded graphics."] if doc.element.body.xpath(".//w:drawing | .//w:pict") else []
    if capture:
        capture(doc, lines)
    return SourceDocument(
        "\n".join([*dict.fromkeys(extra), *lines]),
        warnings,
        tables=word_sections(doc),
        project_text="" if preserve_layout else "\n".join(word_lines(doc, preserve_layout=True)),
    )


def restore_pdf_spaces(page, text):
    """Some PDFs position words separately without encoding the space glyph."""
    if not re.search(r"[A-Za-z]{25,}|[A-Z]{15,}", text):
        return text
    native = page.get_textpage()
    try:
        count = native.count_chars()
        raw = native.get_text_range(0, count)
        if len(raw) != count:
            return text  # Ligatures can invalidate the character offsets.
        replacements = {}
        for match in re.finditer(r"\b[A-Za-z0-9-]{6,}\b", raw):
            parts = []
            right = None
            for index in range(*match.span()):
                left, bottom, end, top = native.get_charbox(index, loose=True)
                height = top - bottom
                if right is not None and 0 < height and .06 * height < left - right < height:
                    parts.append(" ")
                parts.append(raw[index])
                right = end
            # Uniform tracking separates nearly every letter, not distinct words.
            if parts.count(" ") * 2 < len(match[0]):
                replacements.setdefault(match[0], set()).add("".join(parts))
    finally:
        native.close()
    words = {k: next(iter(v)) for k, v in replacements.items() if len(v) == 1 and k not in v}
    return re.sub(r"\b[A-Za-z0-9-]{6,}\b", lambda m: words.get(m[0], m[0]), text)


def strip_running_stories(pages):
    """Remove repeated margin text only at page edges, before joining soft wraps."""
    from collections import Counter

    rows = [page.splitlines() for page in pages]

    def edges(lines):
        for line in lines[:1] + lines[-2:]:
            value = line.strip().rstrip(".")
            if (len(value) >= 8 and not section_heading(value)
                    and not normalize_bullet(line).startswith(("- ", "[", "|"))
                    and (value.isupper() or re.search(r"-[A-Z]{5,}$", value)
                         or line == lines[0])):
                yield value

    counts = Counter(value for lines in rows for value in set(edges(lines)))
    running = {v for v, count in counts.items() if count > 1}
    for index, lines in enumerate(rows):
        pages[index] = "\n".join(line for line in lines if line.strip().rstrip(".") not in running and not PAGE.fullmatch(line.strip()))


def read_pdf(content, capture=None, *, preserve_layout=False, include_images=False):
    pages = []
    image_texts = []
    page_images = []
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
                vision = include_images and preserve_layout and len(pages) < MAX_VISION_PAGES
                if use_ocr or vision:
                    if min(width, height) <= 0 or (use_ocr and width * height * 4 > MAX_PIXELS):
                        raise BatchError("A PDF page exceeds the rendering limit.")
                    # Reuse the existing 144 DPI OCR raster without reducing OCR resolution.
                    scale = 2 if use_ocr else min(2, MAX_VISION_EDGE / max(width, height))
                    bitmap = page.render(scale=scale)
                    try:
                        image = bitmap.to_pil()
                        # Word exports can end with a blank page. Only start the OCR
                        # model when at least one channel contains visible variation.
                        visible = not uniform_image(image)
                        if vision and visible:
                            page_images.append(vision_jpeg(image))
                        use_ocr = use_ocr and visible
                        if use_ocr:
                            text = ocr(image) or text
                            scanned = True
                    finally:
                        bitmap.close()
                if preserve_layout:
                    pages.append(_repair_pdf_bullet_wraps(text) if use_ocr
                                 else restore_pdf_spaces(page, pdf_page_text(page, len(pages) + 1, text)))
                else:
                    pages.append(text)
                if len(page_images) > len(image_texts):
                    image_texts.append(pages[-1])
                if capture:
                    capture(page, len(pages), text, use_ocr)
            finally:
                page.close()
    if preserve_layout:
        strip_running_stories(pages)
    return SourceDocument(
        join_ordinals(join_pdf_pages(pages)) if preserve_layout else repair_native_pdf_bullet_wraps("\n\n".join(pages)),
        ["Review text recognized from scans."] if scanned else [],
        # Preserve role headers that the narrative reader might join to a preceding bullet.
        project_text="" if preserve_layout else "\n\n".join(pages),
        page_images=page_images,
        image_texts=tuple(image_texts),
    )


def load_source(suffix, content, *, capture_pdf=None, capture_word=None, preserve_layout=False, include_images=False):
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
            source = read_pdf(content, capture_pdf, preserve_layout=preserve_layout, include_images=include_images)
        else:
            with Image.open(BytesIO(content)) as image:
                frame_count = getattr(image, "n_frames", 1)
                if frame_count > MAX_PAGES:
                    raise BatchError(f"Images can contain at most {MAX_PAGES} frames.")
                frames = []
                image_texts = []
                page_images = []
                for index in range(frame_count):
                    image.seek(index)
                    frames.append(ocr(image))
                    if include_images and index < MAX_VISION_PAGES and not uniform_image(image):
                        page_images.append(vision_jpeg(image))
                        image_texts.append(frames[-1])
            source = SourceDocument("\n\n".join(frames), ["Review text recognized from scans."],
                                    page_images=page_images, image_texts=tuple(image_texts))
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
