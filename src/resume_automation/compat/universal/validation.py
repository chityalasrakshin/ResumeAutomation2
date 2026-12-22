"""Check structured extraction against identifiable source evidence."""

import re

from resume_automation.compat.table.coverage import source_coverage
from resume_automation.compat.table.extraction import overview_records, project_blocks
from resume_automation.compat.universal.schema import CoforgeResumeSchema
from resume_automation.templates.template2.presentation import DATE_RANGE


def verify(data: CoforgeResumeSchema, source, coverage=None):
    issues = list(source.warnings) + (source_coverage(data, source) if coverage is None else coverage)
    if data.confidence_score < 0.90:
        issues.append(f"Low extraction confidence ({data.confidence_score}).")
    issues.extend(f"Reported missing: {item}" for item in data.missing_sections)

    def quote_text(value):
        # Docling and the native text layer may encode the same date separator differently.
        return " ".join(value.replace("–", "-").replace("—", "-").split())

    text = quote_text(source.text) + "\n" + quote_text(source.pdf_text)

    def check(label, values, evidence=text, *, flags=0):
        if not values:
            issues.append(f"Missing {label}.")
        for value in values:
            quote = quote_text(value)
            if not quote or not re.search(r"(?<!\w)" + re.escape(quote) + r"(?!\w)", evidence, flags):
                issues.append(f"Inspect {label}: {value!r}.")

    check("candidate name", [data.full_name])
    for field in ("email", "phone"):
        value = getattr(data, field)
        check(field, [value] if value else [])
    for field in ("profile_summary", "certifications"):
        check(field, getattr(data, field))
    if data.achievements:
        check("professional achievement", data.achievements)
    if data.total_experience:
        check("total experience", [data.total_experience])
    if data.education:
        check("education", data.education)
    if not data.technical_skills:
        issues.append("Missing technical skills.")
    for category, items in data.technical_skills.items():
        check(f"skills in {category}", items, flags=re.I)
    if not data.projects:
        issues.append("Zero project history detected.")
    records = overview_records(data.projects, source)
    for i, (project, markdown, native, record) in enumerate(
        zip(
            data.projects,
            project_blocks(data.projects, source.text),
            project_blocks(data.projects, source.pdf_text),
            records,
        )
    ):
        label = f"project {i + 1}"
        if project.duration and not DATE_RANGE.search(project.duration):
            issues.append(f"Check {label} duration: a start and end month/year or Present is required.")
        if project.descriptive_title:
            issues.append(f"Confirm descriptive title for {label}: {project.project_title!r}.")
        evidence = quote_text(markdown) + "\n" + quote_text(native)
        if record:
            evidence += "\n" + quote_text(record.text)
            if record.overview and not project.description:
                issues.append(f"Explicit overview missing from {label}.")
        if not evidence.strip():
            issues.append(f"Verify which source block belongs to {label}.")
        for field in ("organization_name", "project_title", "role", "duration", "description"):
            if (field == "description" and not project.description) or (
                field == "project_title" and project.descriptive_title
            ):
                continue
            check(f"{label} {field}", [getattr(project, field)], evidence)
        check(f"{label} responsibilities", project.responsibilities, evidence)
    return issues
