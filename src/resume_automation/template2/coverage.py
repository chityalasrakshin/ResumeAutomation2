"""Compare identifiable source content with the fields destined for the resume."""

import re
from collections import Counter

from resume_automation_template1.coverage import compact, normalized

from .evidence.overviews import RESPONSIBILITIES, sections
from .extraction import overview_records, project_blocks, recover_skill_lists
from .schema import CoforgeResumeSchema, school_qualification


def regroup_wrapped_items(items: list[str], expected: list[str]) -> list[str]:
    """Rejoin model fragments at explicit source-bullet boundaries."""
    if not expected or len(items) <= len(expected):
        return items
    grouped = []
    index = 0
    for source_item in expected:
        target = compact(source_item)
        pieces = []
        while index < len(items):
            pieces.append(items[index].strip())
            candidate = compact(" ".join(pieces))
            if candidate == target:
                grouped.append(" ".join(pieces).strip())
                index += 1
                break
            if not target.startswith(candidate) or len(candidate) >= len(target):
                return items
            index += 1
        else:
            return items
    return grouped if index == len(items) else items


def listed_items(text, heading):
    """Read explicit list items under a heading, stopping at the next section."""
    active = False
    item = ""
    for line in text.splitlines():
        content = line.strip().strip("|#* ").rstrip(":").strip()
        if re.fullmatch(heading, content, re.I):
            active = True
        elif active:
            bullet = re.match(r"^\s*(?:[-*•▪●]|\d+[.)])\s+(.+)", line)
            if bullet:
                if item:
                    yield item
                item = bullet[1].strip()
            elif item and line.startswith(("  ", "\t")) and content and not content.endswith(":"):
                item += " " + content
            elif content:
                active = False
        if not active and item:
            yield item
            item = ""
    if item:
        yield item


def source_coverage(data, source, *, repair=False, additional_details=None, confirmed_projects=frozenset()):
    """Repair attributable omissions and optionally retain unassigned evidence for Studio."""
    issues = []

    def compare_items(label, items, expected):
        expected = list(expected)
        if not expected:
            return
        if repair:
            items[:] = regroup_wrapped_items(items, expected)
        combined = " ".join(items)
        normalized_items, compact_items = normalized(combined), compact(combined)
        for index, value in enumerate(expected):
            if normalized(value) in normalized_items or compact(value) in compact_items:
                continue
            if repair:
                # Insert before the next retained source bullet, preserving the
                # source ordering even when extraction dropped a middle item.
                later = {normalized(v) for v in expected[index + 1:]}
                position = next((i for i, v in enumerate(items) if normalized(v) in later), len(items))
                items.insert(position, value)
                combined = " ".join(items)
                normalized_items, compact_items = normalized(combined), compact(combined)
            else:
                issues.append(f"Missing {label} from source: {value!r}.")

    degree_heading = r"education(?:al qualifications?)?|academic qualifications?"
    entries = list(listed_items(source.text, degree_heading)) or listed_items(source.pdf_text, degree_heading)
    compare_items("degree", data.education, (v for v in entries if not school_qualification(v)))
    degrees = {normalized(v).rstrip(".") for v in data.education}
    for label, items, heading in [
        ("profile summary item", data.profile_summary, r"(?:profile|professional|career|executive) summary"),
        ("professional achievement", data.achievements, r"(?:professional )?(?:achievements?|awards?)(?:\s*(?:[/&]|and)\s*(?:awards?|achievements?))?"),
        ("certification", data.certifications, r"(?:professional |technical )?certifications?"),
    ]:
        entries = list(listed_items(source.text, heading)) or listed_items(source.pdf_text, heading)
        compare_items(label, items, (v for v in entries if normalized(v).rstrip(".") not in degrees))

    skills = {category: items.copy() for category, items in data.technical_skills.items()}
    recover_skill_lists(skills, source.text)
    cleaned = CoforgeResumeSchema.clean_skills(skills)
    if repair:
        data.technical_skills = cleaned
    else:
        present = {normalized(v) for items in data.technical_skills.values() for v in items}
        issues.extend(f"Missing technical skill from source: {v!r}." for items in cleaned.values()
                      for v in items if normalized(v) not in present)

    records = overview_records(data.projects, source)
    text_blocks = list(project_blocks(data.projects, source.text))
    pdf_blocks = list(project_blocks(data.projects, source.pdf_text))
    for i, (project, record, text_block, pdf_block) in enumerate(
            zip(data.projects, records, text_blocks, pdf_blocks), 1):
        if i in confirmed_projects:
            continue
        block = text_block or pdf_block
        if record and record.overview and normalized(project.description) != normalized(record.overview):
            if repair:
                project.description = record.overview
            else:
                issues.append(f"Project {i} needs the full source overview: {record.overview!r}.")
        if record:
            for field, label in (("role", r"(?:candidate |project )?role"),
                                 ("duration", r"(?:project )?duration|period"),
                                 ("organization_name", r"(?:client|organisation|organization)(?: name)?"),
                                 ("project_title", r"project (?:title|name)|name of the project")):
                if getattr(project, field).strip():
                    continue
                values = {m.strip() for m in re.findall(
                    rf"(?:^|\|)\s*(?:{label})\s*[:|]\s*([^|\n]+)", record.text, re.I | re.M) if m.strip()}
                if len(values) == 1 and repair:
                    setattr(project, field, values.pop())
                    if field == "project_title":
                        project.descriptive_title = False
                elif values:
                    issues.append(f"Project {i} missing source {field}: {sorted(values)!r}.")
                    if additional_details is not None:
                        additional_details.extend(f"{field.replace('_', ' ').capitalize()}: {v}" for v in sorted(values))
        duties = list(listed_items(record.text, RESPONSIBILITIES)) if record else []
        compare_items(f"project {i} responsibility", project.responsibilities,
                      duties or listed_items(block, RESPONSIBILITIES))

    project_duties = [normalized(d) for p in data.projects for d in p.responsibilities]
    for record in source.tables:
        duties = list(listed_items(record.text, RESPONSIBILITIES))
        if duties and record not in records and not any(
                all(normalized(d) in normalized(" ".join(p.responsibilities)) for d in duties)
                for p in data.projects):
            issues.append(f"Match source responsibilities to a project: {duties[0]!r}.")
            if additional_details is not None:
                additional_details.extend(d for d in duties if not any(
                    f" {normalized(d)} " in f" {existing} " for existing in project_duties))

    # Count occurrences separately in each reading. A second reading of a PDF
    # and two distinct engagements using the same overview have different meanings.
    required = Counter()
    originals = {}
    duties = frozenset(normalized(b) for p in data.projects for b in p.responsibilities)
    for reading, native_table in ((source.tables, True), (sections(source.text, duties), False),
                                  (sections(source.pdf_text, duties), False)):
        counts = Counter()
        for record in reading:
            if record.overview and (native_table or re.search(
                r"(?im)^#*\s*(?:project\s+(?:description|overview|summary)|overview|description)\s*[:|\n]?",
                record.text
            )):
                key = normalized(record.overview)
                originals.setdefault(key, record.overview)
                counts[key] += 1
        required |= counts
    descriptions = [normalized(p.description) for p in data.projects if p.description]
    for value, count in required.items():
        missing = count - sum(f" {value} " in f" {description} " for description in descriptions)
        if missing > 0:
            issues.append(f"Match source overview to a project: {value!r} ({missing} missing).")
            if additional_details is not None and missing == count:
                additional_details.append(originals[value])
    if additional_details is not None:
        unique = {}
        for detail in additional_details:
            unique.setdefault(normalized(detail), detail)
        additional_details[:] = unique.values()
    return issues
