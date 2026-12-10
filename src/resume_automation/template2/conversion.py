"""Prepare and publish a resume with the universal Word layout."""

from .extraction import extract_source
from .preparation import prepare_resume
from .sources import load_source


def render_document(suffix, content, folder, layout, *, source_only=False):
    source = load_source(suffix, content, preserve_layout=source_only)
    resume, additional_details, warnings = prepare_resume(source, None if source_only else extract_source)
    document = layout.write(
        resume,
        folder,
        additional_details=additional_details,
    )
    return document, len(warnings)
