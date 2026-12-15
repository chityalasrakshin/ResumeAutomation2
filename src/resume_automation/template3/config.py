"""Keep Template 2's processing and output contract, changing only the design."""

from dataclasses import replace
from pathlib import Path

from ..layouts import StudioLayout
from ..template2.config import LAYOUT as UNIVERSAL_LAYOUT

RESOURCES = Path(__file__).with_name("resources")

LAYOUT = replace(
    UNIVERSAL_LAYOUT,
    master=RESOURCES / "template3.docx",
    studio=StudioLayout(
        "template3",
        "Template 3",
        "Coforge blue and orange",
        "template3-page.webp",
        preview_pdf="template3-preview.pdf",
        asset_directory=RESOURCES,
    ),
)
