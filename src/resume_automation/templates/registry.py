"""Catalog used to select the independent template implementations."""

from resume_automation.templates.layouts import ResumeTemplate
from resume_automation.templates.template2.config import LAYOUT as UNIVERSAL_LAYOUT
from resume_automation.templates.template3.config import LAYOUT as COFORGE_STATIONERY

from .template1.config import LAYOUT as TABLE_LAYOUT

DEFAULT_TEMPLATE_ID = "template_1"
TEMPLATE2_ID = "template_2"
TEMPLATE3_ID = "template_3"

TEMPLATE_REGISTRY = {
    DEFAULT_TEMPLATE_ID: TABLE_LAYOUT,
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
