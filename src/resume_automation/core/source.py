"""Collect source-addressable records from the same readers used by Studio."""

import re
from collections import Counter
from ctypes import byref, c_int, create_string_buffer
from dataclasses import dataclass
from statistics import median

import pypdfium2 as pdfium
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.table import Table
from docx.text.paragraph import Paragraph
from pydantic import BaseModel, Field


class Evidence(BaseModel):
    ref: str
    text: str
    strong: bool = False
    heading: bool = False
    bullet: bool = False
    soft: bool = False
    wraps_previous: bool = False
    rows: list[list[str]] = Field(default_factory=list)
    widths: list[int] = Field(default_factory=list)


@dataclass
class Positioned:
    item: Evidence
    left: float
    right: float
    y: float
    size: float
    page: int


def textbox_paragraphs(element):
    # Word often serializes a drawing twice, in Choice and VML Fallback.
    boxes = element.xpath(".//w:txbxContent[not(ancestor::*[local-name()='Fallback'])]//w:p")
    return boxes or element.xpath(".//w:txbxContent//w:p")


def word_evidence(doc, lines):
    items = []

    def paragraphs(p, ref):
        for i, box in enumerate(textbox_paragraphs(p._p)):
            paragraphs(Paragraph(box, p._parent), f"{ref}/textbox/{i + 1}")
        style = p.style.name if p.style is not None else ""
        bold = [r.bold for r in p.runs if r.text.strip()]
        for i, line in enumerate(p.text.splitlines(), 1):
            if line.strip():
                items.append(
                    Evidence(
                        ref=f"{ref}/{i}",
                        text=line.strip(),
                        heading=style.startswith("Heading"),
                        strong=bool(bold and all(bold)),
                        bullet=bool(p._p.xpath("./w:pPr/w:numPr")) or "List Bullet" in style,
                    )
                )

    def story(container, prefix):
        for i, block in enumerate(container.iter_inner_content(), 1):
            ref = f"{prefix}/{i}"
            if isinstance(block, Paragraph):
                paragraphs(block, ref)
            elif isinstance(block, Table):
                rows = []
                for row in block.rows:
                    values = [""] * row.grid_cols_before
                    for cell in row._tr.tc_lst:
                        ps = [Paragraph(p, container).text for p in cell.xpath(".//w:p[not(ancestor::w:txbxContent)]")]
                        ps.extend(Paragraph(p, container).text for p in textbox_paragraphs(cell))
                        values.append("\n".join(filter(None, ps)))
                        values.extend([""] * (cell.grid_span - 1))
                    rows.append(values + [""] * row.grid_cols_after)
                items.append(
                    Evidence(
                        ref=ref,
                        text="\n".join(" | ".join(r) for r in rows),
                        rows=rows,
                        widths=[int(c.width or 0) for c in block.columns],
                    )
                )

    for rel in doc.part.rels.values():
        if rel.reltype in (RT.HEADER, RT.FOOTER):
            for idx, node in enumerate(
                rel.target_part.element.xpath(".//w:p[not(ancestor::w:txbxContent)]"), 1
            ):
                paragraphs(Paragraph(node, doc), f"{rel.target_part.partname}/{idx}")
    story(doc, "body")
    if len(" ".join(i.text for i in items).strip()) < 32:
        # read_word has already OCR'd the embedded scans at the end of lines.
        for i, line in enumerate(lines):
            if line.strip() and not any(line.strip() == e.text for e in items):
                items.extend(
                    Evidence(ref=f"word/ocr/{i}/{n}", text=s) for n, s in enumerate(line.splitlines()) if s
                )
    return items


def line_text(tp, chars, size):
    text = "".join(c for _, c in chars).strip()
    # In tracked display capitals PDFium inserts zero-width spaces between glyphs.
    # Retain physical spaces and the larger advances that delimit actual words.
    if text.isupper() and len(re.findall(r"\b[A-Z]\b", text)) >= 3:
        letters = []
        for offset, (index, char) in enumerate(chars):
            if (char == " " and 0 < offset < len(chars) - 1 and chars[offset - 1][1].isalpha()
                    and chars[offset + 1][1].isalpha() and pdfium.raw.FPDFText_IsGenerated(tp, index)):
                gap = tp.get_charbox(chars[offset + 1][0])[0] - tp.get_charbox(index)[2]
                if gap < size * 0.17:
                    continue
            letters.append(char)
        text = "".join(letters).strip()
    text = text.replace("\ufffe", "-").replace("\x02", "-")
    return re.sub(r"[\x00-\x08\x0b-\x1f\ud800-\udfff]", "", text)


def positioned_lines(page, number):
    records = []
    tp = page.get_textpage()
    try:
        # PDFium's character index includes generated spaces and CR/LF. Use its
        # own Unicode indices for geometry, including missing or ligature glyphs.
        chars = []
        count = tp.count_chars()
        for i in range(count):
            cp = pdfium.raw.FPDFText_GetUnicode(tp, i)
            c = chr(cp) if cp and cp <= 0x10FFFF else ""
            if c not in ("\r", "\n") and i + 1 < count:
                chars.append((i, c))
                continue
            if c not in ("\r", "\n"):
                chars.append((i, c))
            visible = [(j, v) for j, v in chars if v.strip()]
            if visible:
                a, b = visible[0][0], visible[-1][0]
                # A marker can have a different baseline, size and typeface.
                letter = next((j for j, v in visible if v.isalnum()), a)
                box = tp.get_charbox(letter)
                face = create_string_buffer(200)
                flags = c_int()
                pdfium.raw.FPDFText_GetFontInfo(tp, letter, face, len(face), byref(flags))
                font = face.value.decode("ascii", errors="ignore")
                size = pdfium.raw.FPDFText_GetFontSize(tp, letter)
                item = Evidence(
                    ref=f"page {number}/chars {a}-{b}",
                    text=line_text(tp, chars, size),
                    soft=True,
                    strong="bold" in font.lower(),
                )
                records.append(
                    Positioned(
                        item,
                        tp.get_charbox(a)[0],
                        tp.get_charbox(b)[2],
                        box[1],
                        size,
                        number,
                    )
                )
            chars = []
    finally:
        tp.close()
    return records


def column_cut(records, width):
    """Find a full-height gutter. Ordinary indents and isolated date columns do not qualify."""
    for fraction in range(28, 69, 2):
        cut = width * fraction / 100
        left = [r for r in records if r.right < cut - 3]
        right = [r for r in records if r.left > cut + 3]
        if len(left) + len(right) == len(records) and min(len(left), len(right)) >= 5:
            if min(max(r.y for r in group) - min(r.y for r in group) for group in (left, right)) > 100:
                return cut
    return None


def page_order(records):
    # Preserve the PDF's native order within inline multi-column lists. Repair
    # out-of-order full-width headings (common with layered PDF exports).
    vertical = sorted(records, key=lambda r: -r.y)
    if not any(
        abs(a.y - b.y) < 3 and (a.right < b.left or b.right < a.left) for a, b in zip(vertical, vertical[1:])
    ):
        return vertical
    ordered = []
    for rec in records:
        insertion = len(ordered)
        while insertion:
            prev = ordered[insertion - 1]
            overlaps = min(prev.right, rec.right) - max(prev.left, rec.left) > 2
            if prev.y >= rec.y - 3 or not overlaps:
                break
            insertion -= 1
        ordered.insert(insertion, rec)
    return ordered


def read_evidence(suffix, content):
    from resume_automation.core.sources import load_source

    pages = []
    word = []

    def capture(page, number, text, scanned):
        if scanned:
            records = [
                Positioned(Evidence(ref=f"page {number}/ocr {i}", text=v), 0, 0, -i, 0, number)
                for i, v in enumerate(text.splitlines(), 1)
                if v.strip()
            ]
        else:
            records = positioned_lines(page, number)
        pages.append((records, page.get_width(), page.get_height()))

    source = load_source(
        suffix,
        content,
        preserve_layout=True,
        capture_pdf=capture,
        capture_word=lambda doc, lines: word.extend(word_evidence(doc, lines)),
    )
    if not pages:
        return word or [
            Evidence(ref=f"line {i}", text=s.strip(), heading=s.startswith("#"))
            for i, s in enumerate(source.text.splitlines(), 1)
            if s.strip()
        ]

    # OCR supplies ordered lines but no page coordinates. Only native text can
    # be identified as recurring footer furniture by its physical position.
    margins = Counter(r.item.text for recs, _, h in pages for r in recs if 0 <= r.y < h * 0.065)
    side, main = [], []
    for recs, width, height in pages:
        recs = [
            r
            for r in recs
            if not (margins[r.item.text] > 1 and 0 <= r.y < height * 0.065)
        ]
        cut = column_cut(recs, width)
        if cut:
            side.extend(sorted((r for r in recs if r.left < cut), key=lambda r: -r.y))
            main.extend(sorted((r for r in recs if r.left >= cut), key=lambda r: -r.y))
        else:
            main.extend(page_order(recs))
    for stream in (side, main):
        for prev, curr in zip(stream, stream[1:]):
            curr.item.wraps_previous = (
                prev.page == curr.page
                and abs(prev.left - curr.left) < 22
                and 0 < prev.y - curr.y < max(curr.size * 1.7, 10)
                and prev.size == curr.size
                and prev.right - prev.left > 185
            )
        # Join split sidebar/category labels before classifying the following list.
        for prev, curr in zip(stream, stream[1:]):
            if (
                prev.item.strong
                and curr.item.strong
                and prev.size == curr.size
                and abs(prev.left - curr.left) < 4
                and prev.page == curr.page
                and 0 < prev.y - curr.y < prev.size * 1.3
                and curr.item.text.endswith(":")
                and not prev.item.text.endswith(":")
                and len(curr.item.text.split()) <= 3
                and prev.right - prev.left > 100
            ):
                curr.item.text = prev.item.text + " " + curr.item.text
                curr.item.ref = prev.item.ref + " + " + curr.item.ref
                prev.item.text = ""
    ordered = side + main
    if side:
        # Adjacent large-font lines in the identity column are often a wrapped name.
        for left, right in zip(side, side[1:]):
            if (
                left.page == right.page == 1
                and left.size == right.size
                and left.size > median(r.size for r in side)
                and len(left.item.text.split()) == len(right.item.text.split()) == 1
                and left.item.text.isalpha()
                and right.item.text.isalpha()
                and abs(left.y - right.y) < 40
            ):
                left.item.text += " " + right.item.text
                left.item.ref += " + " + right.item.ref
                right.item.text = ""
    return [r.item for r in ordered if r.item.text.strip()]
