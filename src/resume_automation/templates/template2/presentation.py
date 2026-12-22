"""Format Template 2 output using its own schema and the shared date helpers."""

import re

from resume_automation.compat.table.presentation import (
    CURRENT,
    DATE,
    DATE_RANGE,
    DAY,
    DAY_WORD,
    MONTH_NAME,
    MONTH_NUMBER,
    MONTH_WORD,
    MONTHS,
    WORD_DATE,
    YEAR,
    display_duration,
    project_date_key,
    without_contacts,
)
from resume_automation.compat.universal.schema import CoforgeResumeSchema

__all__ = [
    "CURRENT", "DATE", "DATE_RANGE", "DAY", "DAY_WORD", "MONTHS", "MONTH_NAME",
    "MONTH_NUMBER", "MONTH_WORD", "WORD_DATE", "YEAR", "display_duration",
    "display_resume", "project_date_key", "resume_filename", "without_contacts",
]


def resume_filename(resume):
    visible = display_resume(resume)
    role = next((p.role for p in visible.projects if p.role.strip()), "")
    return filename_from_role(visible.full_name, role)


def filename_from_role(full_name, role):
    role = re.split(r"\s+experience\s*:|\s*\(", role, maxsplit=1, flags=re.I)[0].strip(" –—-")
    # Use the core lead title when the resume gives a consulting designation.
    lead = re.fullmatch(r"(?:(?:Sr\.?|Senior)\s+)?(.+?\bLead)\s+Consultant", role, re.I)
    if lead:
        role = lead[1]

    def clean(part):
        part = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "", part)
        return " ".join(part.split())[:100].strip(" .")

    name = clean(full_name) or "Candidate Profile"
    stem = " - ".join(filter(None, (name, clean(role))))
    # Windows also reserves device names followed by a period.
    if re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", stem, re.I):
        stem = "_" + stem
    return stem + ".docx"


def display_resume(resume):
    """Remove contact details repeated in narrative fields before publishing."""
    return CoforgeResumeSchema.model_validate(without_contacts(resume, resume.model_dump(exclude={"email", "phone"})))
