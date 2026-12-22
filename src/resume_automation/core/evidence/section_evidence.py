"""Locate explicit resume sections before attributing extracted text to them."""

import re

from resume_automation.compat.universal.mapping import (
    ALIASES,
    AWARDS,
    CERTS,
    EDUCATION,
    EXTRA,
    JOBS,
    META,
    PROJECT,
    PROJECTS,
    SUMMARY,
    title_role,
)
from resume_automation.core.evidence.education import education_entries
from resume_automation.core.evidence.overviews import NUMBERED_PROJECT, PROJECT_LABEL
from resume_automation.core.evidence.skill_lists import is_skill_heading
from resume_automation.core.evidence.summary import summary_items
from resume_automation.templates.template2.presentation import DATE_RANGE, display_duration

_SECTION_SPELLINGS = {
    "employement history": JOBS, "previous experience": JOBS,
    "academic qualification": EDUCATION, "educational qualification": EDUCATION,
    "certfications": CERTS, "certifications and professional awards": CERTS,
}
_FIELD_LABEL = re.compile(
    r"(?:name of the project|project(?: name| title| type| duration| overview| description)?|"
    r"description|overview|role|designation|position|duration|period|dates|client(?: name)?|"
    r"organi[sz]ation(?: name)?|employer|company|domain|location|environment|technolog(?:y|ies))",
    re.I,
)
_FIELD_PREFIX = re.compile(r"(?:^[#| \t]*|(?<=\|)[ \t]*)" + _FIELD_LABEL.pattern + r"[ \t]*[:|][ \t]*",
                           re.I | re.M)


def field_values(text):
    return _FIELD_PREFIX.sub("", text)


def field_pairs(cells):
    """Distinguish alternating labels and values from a row of column headings."""
    if len(cells) % 2:
        return []
    labels = [value.strip().rstrip(":") for value in cells[::2]]
    values = [value.strip() for value in cells[1::2]]
    if all(_FIELD_LABEL.fullmatch(label) for label in labels) and not any(
        _FIELD_LABEL.fullmatch(value.rstrip(":")) for value in values
    ):
        return list(zip(labels, values))
    return []


def repair_heading(label):
    """Restore a known heading if PDF or OCR spacing split its words."""
    if label.isupper() or len(re.findall(r"\b[A-Za-z]\b", label)) >= 3:
        if not any(re.fullmatch(pattern, label, re.I) for pattern in ALIASES.values()):
            compact = re.sub(r"\s+", "", label)
            for name, pattern in ALIASES.items():
                if re.fullmatch(pattern.replace(" ", ""), compact, re.I):
                    return name.rstrip(":")
    return label


def section_heading(label):
    label = label.strip()
    if heading := _SECTION_SPELLINGS.get(label.casefold()):
        return heading
    label = repair_heading(label)
    return next((name for name, pattern in ALIASES.items() if re.fullmatch(pattern, label, re.I)), "")


def project_heading(line):
    return NUMBERED_PROJECT.match(line) or PROJECT_LABEL.match(line) or PROJECT.match(line)


def dated_role(line):
    cells = [part.strip() for part in line.split("|")]
    if len(cells) < 2:
        return None
    period = next((part for part in cells if DATE_RANGE.fullmatch(part)), "")
    role_cell = next((part for part in cells if title_role(part)), "")
    if not period or not role_cell:
        return None
    role, _, employer = role_cell.partition(", ")
    other = [part for part in cells if part and part not in (role_cell, period)]
    organization = employer or (other[0] if other else "")
    return dict(role=role, duration=period, employer=organization, organization_name=organization)


def employment_periods(text):
    """Identify dated roles in a work history that has no separate project list."""
    active = False
    periods = []
    for raw in text.splitlines():
        line = raw.strip("# |").replace("**", "")
        heading = section_heading(line.rstrip(":"))
        if heading == PROJECTS or project_heading(line):
            return []
        if heading:
            active = heading == JOBS
        elif active and (role := dated_role(line.replace("\t", "|"))):
            periods.append((role["role"].casefold(), display_duration(role["duration"])))
    return periods


def include_profile_introduction(text):
    """Keep introductory prose immediately above the first summary heading with its profile."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        heading = section_heading(line.strip("# *:"))
        if not heading:
            continue
        if heading == SUMMARY:
            start = index
            for pos in range(index - 1, -1, -1):
                paragraph = lines[pos].strip()
                if not paragraph:
                    continue
                if (not paragraph.endswith((".", "!", "?")) or len(paragraph.split()) < 6
                        or re.search(r"[:|@]|https?://", paragraph)):
                    break
                start = pos
            if start < index:
                lines.insert(start, lines.pop(index))
                return "\n".join(lines)
        break
    return text


def explicit_sections(text):
    """Read section entries from their heading up to the next boundary."""
    result = {}
    active = ""
    for raw in text.splitlines():
        line = raw.strip().strip("#| ").replace("**", "").strip()
        label, *values = re.split(r"[:|]", line, maxsplit=1)
        heading = section_heading(label)
        if heading in (SUMMARY, CERTS, AWARDS, EDUCATION):
            active = heading
            result.setdefault(active, [])
            if active == SUMMARY and result[active]:
                result[active].append("")
            line = values[0].strip() if values else ""
        elif (heading or project_heading(line) or META.match(line) or EXTRA.fullmatch(label.strip())
              or (active == SUMMARY and is_skill_heading(label.strip()))
              or (values and _FIELD_LABEL.fullmatch(label.strip())) or
              (raw.lstrip().startswith("#") and not (active == EDUCATION and re.match(r"^\s*#\d+\s", raw)))):
            active = ""
        if active and line:
            if active == EDUCATION and re.match(r"^\s*#\d+\s", raw):
                line = re.sub(r"^\d+\s+", "", line)
            result[active].append(line if active == SUMMARY else re.sub(r"^(?:[-*•▪●]|\d+[.)])\s+", "", line))
        elif active == SUMMARY and not raw.strip():
            result[active].append("")
    if SUMMARY in result:
        result[SUMMARY] = summary_items(["\n".join(result[SUMMARY])])
    if EDUCATION in result:
        result[EDUCATION] = education_entries(result[EDUCATION])
    return result
