"""Template 1 table master and preview assets."""

from pathlib import Path

from resume_automation.compat.table.presentation import resume_filename
from resume_automation.paths import MASTER_TEMPLATE
from resume_automation.templates.fields import canonical_filename
from resume_automation.templates.layouts import ResumeTemplate, StudioLayout
from resume_automation.templates.template1.render import render_table

LAYOUT = ResumeTemplate(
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
        asset_directory=Path(__file__).with_name("resources"),
    ),
)
