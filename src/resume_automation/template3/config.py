"""Keep Template 2's processing and output contract, changing only the design."""

from dataclasses import replace
from pathlib import Path

from ..canonical_render import canonical_filename
from ..layouts import StudioLayout
from ..template2.config import LAYOUT as UNIVERSAL_LAYOUT

RESOURCES = Path(__file__).with_name("resources")


def render(data, template_path, output_path, *, additional_details=()):
    if hasattr(data, "candidate_name") or isinstance(data, dict) and "candidate_name" in data:
        from ..canonical_docx import write_canonical
        return write_canonical(data, template_path, output_path, table=False)
    from ..template2.render import write_document

    return write_document(
        data, template_path, output_path, additional_details=additional_details,
        project_heading="Project Experience:",
        keep_bookmarks=False,
    )


LAYOUT = replace(
    UNIVERSAL_LAYOUT,
    master=RESOURCES / "template3.docx",
    renderer=render,
    filename=lambda data: canonical_filename(data, UNIVERSAL_LAYOUT.filename),
    studio=StudioLayout(
        "template3",
        "Template 3",
        "Coforge blue and orange",
        "template3-page.webp",
        preview_pdf="template3-preview.pdf",
        asset_directory=RESOURCES,
    ),
)
