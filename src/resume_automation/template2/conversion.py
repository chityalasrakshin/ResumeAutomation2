"""Prepare and publish a resume with the universal Word layout."""

from ..canonical_render import render_fields
from ..resume_cache import cached_resume
from .preparation import prepare_resume
from .sources import load_source


def render_document(suffix, content, folder, layout, *, source_only=False):
    if layout.studio.public_id == "template3":
        canonical, warnings = cached_resume(suffix, content)
        return layout.write(canonical, folder), len(warnings)
    if source_only:
        source = load_source(suffix, content, preserve_layout=True)
        resume, additional_details, warnings = prepare_resume(source, None)
    else:
        canonical, warnings = cached_resume(suffix, content)
        resume, additional_details = render_fields(canonical, table_layout=False)
    document = layout.write(
        resume,
        folder,
        additional_details=additional_details,
    )
    return document, len(warnings)
