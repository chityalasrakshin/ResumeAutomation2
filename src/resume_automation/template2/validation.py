"""Check structured extraction against identifiable source evidence."""

import re

from .coverage import compact, source_coverage
from .mapping import AWARDS, CERTS, EDUCATION, SUMMARY, title_role, valid_name
from .overviews import NUMBERED_PROJECT
from .presentation import DATE_RANGE, display_duration
from .project_metadata import overview_records, project_blocks, structured_header
from .schema import CoforgeResumeSchema, school_qualification
from .section_evidence import explicit_sections, field_values
from .skill_lists import source_skill


def verify(data: CoforgeResumeSchema, source, coverage=None, *, unsupported=None, repair_metadata=False,
           discard_unverified=False):
    issues = list(source.warnings) + (source_coverage(data, source) if coverage is None else coverage)
    if data.confidence_score < 0.90:
        issues.append(f"Low extraction confidence ({data.confidence_score}).")
    issues.extend(f"Reported missing: {item}" for item in data.missing_sections)

    def quote_text(value):
        # Docling and the native text layer may encode the same date separator differently.
        value = re.sub(r"(?<=[\w,)])[^\S\n]*\n\s*[-•]\s+(?=[a-z])", " ", value)
        return " ".join(value.replace("–", "-").replace("—", "-").split())

    text = quote_text(source.text) + "\n" + quote_text(source.pdf_text)

    def matches(value, evidence, flags=re.I):
        quote = quote_text(value)
        return bool(quote and re.search(r"(?<!\w)" + re.escape(quote) + r"(?!\w)", evidence, flags))

    def check(label, values, evidence=text, *, flags=re.I):
        verified = []
        if not values:
            issues.append(f"Missing {label}.")
        # Education field separators can be literal pipes, line breaks or table cells.
        if label == "education":
            evidence = quote_text(evidence.replace("|", " "))
        for value in values:
            quoted = value.replace("|", " ") if label == "education" else value
            if not matches(quoted, evidence, flags):
                issue = f"Inspect {label}: {value!r}."
                issues.append(issue)
                if unsupported is not None and value.strip():
                    unsupported.append(issue)
            else:
                verified.append(value)
        return verified

    header = [line.strip("# |") for line in (source.text or source.pdf_text).splitlines() if line.strip()][:2]
    name_evidence = text
    if (len(header) == 2 and valid_name(header[0]) and
            (title_role(header[1]) or re.match(r"(?:e-?mail|phone|mobile)\s*:", header[1], re.I))):
        name_evidence = quote_text(header[0])
    if not check("candidate name", [data.full_name], name_evidence) and discard_unverified:
        data.full_name = header[0] if name_evidence != text else ""
    for field in ("email", "phone"):
        value = getattr(data, field)
        check(field, [value] if value else [])
    readings = [explicit_sections(reading) for reading in (source.text, source.pdf_text)]
    for field, heading in (("profile_summary", SUMMARY), ("certifications", CERTS),
                           ("achievements", AWARDS), ("education", EDUCATION)):
        sections = [reading[heading] for reading in readings if heading in reading]
        evidence = "\n".join(quote_text("\n".join(items)) for items in sections) if sections else text
        values = getattr(data, field)
        if values or sections or heading in (SUMMARY, CERTS):
            verified = check(field, values, evidence)
            if discard_unverified:
                setattr(data, field, verified)
                values = verified
        if sections:
            extracted = compact(" ".join(values))
            for item in sections[0]:
                if heading == EDUCATION and school_qualification(item):
                    continue
                if compact(item) and compact(item) not in extracted:
                    issue = f"Missing source content in {field}: {item!r}."
                    issues.append(issue)
                    if unsupported is not None:
                        unsupported.append(issue)
    if data.total_experience:
        check("total experience", [data.total_experience])
    if not data.technical_skills:
        issues.append("Missing technical skills.")
    for category, items in data.technical_skills.items():
        for item in items:
            if source_skill(item, text) != item:
                check(f"skills in {category}", [item], flags=re.I)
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
        named = [block for block in (markdown, native) if NUMBERED_PROJECT.match(block)]
        blocks = named or [markdown, native]
        if named:
            periods = {
                display_duration(value) or quote_text(value).casefold()
                for block in named
                for value in re.findall(r"(?im)^(?:project )?(?:duration|period|dates)[ \t]*[:|][ \t]*([^|\n]+)", block)
                if value.strip()
            }
            duration = display_duration(project.duration) or quote_text(project.duration).casefold()
            if periods and periods != {duration}:
                issue = f"Resolve the source duration for {label}."
                issues.append(issue)
                if unsupported is not None:
                    unsupported.append(issue)
                if discard_unverified:
                    project.duration = ""
        if record and not named and (record in source.tables or not any(map(structured_header, (native, markdown)))):
            blocks.append(record.text)
            if record.overview and not project.description:
                issues.append(f"Explicit overview missing from {label}.")
        evidence = "\n".join(quote_text(block) for block in blocks)
        metadata_evidence = "\n".join(quote_text(field_values(block)) for block in blocks)
        if not evidence.strip():
            issues.append(f"Verify which source block belongs to {label}.")
        for field in ("organization_name", "project_title", "role", "duration", "description"):
            if field == "description" and not project.description:
                continue
            field_evidence = evidence if field == "description" else metadata_evidence
            if not check(f"{label} {field}", [getattr(project, field)], field_evidence) and discard_unverified:
                setattr(project, field, "")
        duties = check(f"{label} responsibilities", project.responsibilities, evidence)
        if discard_unverified:
            project.responsibilities = duties
        for field in ("client", "employer", "location", "domain", "environment", "project_type"):
            if value := getattr(project, field):
                if repair_metadata and not matches(value, metadata_evidence):
                    # Explicit source labels were recovered during extraction. An optional
                    # assertion still lacking evidence can be left empty in either master.
                    setattr(project, field, "")
                    issues.append(f"Omitted unverified {label} {field}.")
                    continue
                check(f"{label} {field}", [value], metadata_evidence)
        for group in project.contribution_groups:
            check(f"{label} contribution group", [group.heading, *group.items], evidence)
        if discard_unverified:
            project.contribution_groups = [
                group for group in project.contribution_groups
                if all(matches(value, evidence) for value in (group.heading, *group.items))
            ]
    return issues
