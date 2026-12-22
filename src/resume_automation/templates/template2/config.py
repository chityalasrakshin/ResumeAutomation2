"""Word master, document styling and catalog configuration for Template 2."""

from pathlib import Path

from resume_automation.templates.fields import canonical_filename
from resume_automation.templates.layouts import ResumeTemplate, StudioLayout

RESOURCES = Path(__file__).with_name("resources")


def filename(data):
    from resume_automation.templates.template2.presentation import resume_filename

    return resume_filename(data)


def render(data, template_path, output_path, *, additional_details=()):
    from resume_automation.compat.universal.schema import CoforgeResumeSchema

    if not isinstance(data, CoforgeResumeSchema):
        from resume_automation.templates.renderer import write_canonical

        return write_canonical(data, template_path, output_path, table=False)
    from resume_automation.templates.template2.render import write_document

    return write_document(data, template_path, output_path, additional_details=additional_details)


LAYOUT = ResumeTemplate(
    master=RESOURCES / "template2.docx",
    filename=lambda data: canonical_filename(data, filename),
    renderer=render,
    studio=StudioLayout(
        "template2",
        "Template 2",
        "Coforge universal resume",
        "template2-page.webp",
        preview_pdf="template2-preview.pdf",
        asset_directory=RESOURCES,
    ),
    export_cli_pdf=True,
)
