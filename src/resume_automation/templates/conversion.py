"""Prepare and publish a resume with the universal Word layout."""

from resume_automation.compat.universal.preparation import prepare_resume
from resume_automation.core.cache import cached_resume
from resume_automation.core.sources import load_source
from resume_automation.templates.fields import render_fields


def render_document(suffix, content, folder, layout, *, source_only=False):
    if layout.studio.public_id == "template3" or (layout.studio.public_id == "template2" and not source_only):
        canonical, warnings = cached_resume(suffix, content, require_primary=True)
        return layout.write(canonical, folder), len(warnings)
    if source_only:
        source = load_source(suffix, content, preserve_layout=True)
        resume, additional_details, warnings = prepare_resume(source, None)
    else:
        canonical, warnings = cached_resume(suffix, content, require_primary=True)
        resume, additional_details = render_fields(canonical, table_layout=False)
    document = layout.write(
        resume,
        folder,
        additional_details=additional_details,
    )
    return document, len(warnings)
