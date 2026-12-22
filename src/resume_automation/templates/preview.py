"""Render the optional universal resume PDF from its completed Word file."""

import logging
from dataclasses import dataclass
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

import pypdfium2 as pdfium

from resume_automation.core.office import writer_export


@dataclass
class Result:
    document: Path
    preview: Path | None
    warnings: int


def render_preview(document, folder, *, template2_overrides=True):
    preview = writer_export(document, folder, "pdf:writer_pdf_Export", template2_overrides=template2_overrides)
    with pdfium.PdfDocument(preview) as pdf:
        if not len(pdf):
            raise RuntimeError("PDF rendering produced an empty document.")
    return preview


def optional_preview(document, folder):
    try:
        # A short Writer profile path also works in deeply nested Windows batch slots.
        with TemporaryDirectory() as tmp:
            rendered = render_preview(document, Path(tmp))
            preview = Path(folder) / rendered.name
            copyfile(rendered, preview)
            return preview
    except Exception as exc:
        logging.getLogger(__name__).warning("Preview unavailable error_type=%s", type(exc).__name__)
        return None
