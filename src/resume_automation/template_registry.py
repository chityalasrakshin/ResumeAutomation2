"""Catalog used to select the independent template implementations."""

from pathlib import Path

from resume_automation_template1 import studio as original_studio
from resume_automation_template1.paths import MASTER_TEMPLATE
from resume_automation_template1.presentation import resume_filename

from .canonical_render import canonical_filename
from .layouts import ResumeTemplate, StudioLayout
from .template1 import render_table
from .template2.config import LAYOUT as UNIVERSAL_LAYOUT
from .template3.config import LAYOUT as COFORGE_STATIONERY

DEFAULT_TEMPLATE_ID = "template_1"
TEMPLATE2_ID = "template_2"
TEMPLATE3_ID = "template_3"

TEMPLATE_REGISTRY = {
    DEFAULT_TEMPLATE_ID: ResumeTemplate(
        master=MASTER_TEMPLATE,
        filename=lambda data: canonical_filename(data, resume_filename),
        export_cli_pdf=True,
        renderer=render_table,
        studio=StudioLayout(
            "template1",
            "Template 1",
            "Profile and project tables",
            "template-page.webp",
            preview_pdf="template-preview.pdf",
            asset_directory=Path(original_studio.__file__).with_name("static"),
        ),
    ),
    TEMPLATE2_ID: UNIVERSAL_LAYOUT,
    TEMPLATE3_ID: COFORGE_STATIONERY,
}


def canonical_id(value):
    """Accept either the Studio identifier or the internal checkpoint identifier."""
    for template_id, template in TEMPLATE_REGISTRY.items():
        if template.studio and template.studio.public_id == value:
            return template_id
    return value


def get_template(template_id: str) -> ResumeTemplate:
    try:
        return TEMPLATE_REGISTRY[canonical_id(template_id)]
    except KeyError as exc:
        raise ValueError(f"Unknown resume template: {template_id!r}") from exc
