"""Render the optional universal resume PDF from its completed Word file."""

import logging
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

import pypdfium2 as pdfium

from resume_automation.core.office import writer_batch, writer_executable, writer_export


@dataclass
class Result:
    document: Path
    preview: Path | None
    warnings: int


def render_preview(document, folder, *, template2_overrides=True):
    preview = writer_export(
        document, folder, "pdf:writer_pdf_Export", template2_overrides=template2_overrides
    )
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


def batch_previews(results):
    """Fill deferred previews keyed by template ID. Return individual export errors."""
    from resume_automation.templates.registry import DEFAULT_TEMPLATE_ID, canonical_id

    groups = defaultdict(dict)
    errors = {}
    for key, result in results.items():
        try:
            office = writer_executable(canonical_id(key) != DEFAULT_TEMPLATE_ID)
            groups[office][key] = result
        except RuntimeError as exc:
            errors[key] = str(exc)

    def export(office, group):
        pairs = [(result.document, result.document.with_suffix(".pdf")) for result in group.values()]
        try:
            writer_batch(office, pairs, "pdf:writer_pdf_Export")
        except RuntimeError as exc:
            # Isolate malformed documents without repeatedly retrying timeouts.
            if len(group) == 1:
                errors[next(iter(group))] = str(exc)
            else:
                for key, result in group.items():
                    export(office, {key: result})
        except Exception as exc:
            errors.update(dict.fromkeys(group, f"{type(exc).__name__}: {exc}"))
        else:
            for result in group.values():
                result.preview = result.document.with_suffix(".pdf")

    for office, group in groups.items():
        export(office, group)
    return errors
