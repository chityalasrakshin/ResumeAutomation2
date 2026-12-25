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
    SKILLS,
    SUMMARY,
    title_role,
)
from resume_automation.core.cleaning import PAGE, normalize_bullet
from resume_automation.core.evidence.education import education_entries
from resume_automation.core.evidence.overviews import NUMBERED_PROJECT, PROJECT_LABEL
from resume_automation.core.evidence.summary import summary_items
from resume_automation.templates.template2.presentation import DATE_RANGE, display_duration

_SECTION_SPELLINGS = {
    "summary of qualifications": SUMMARY, "qualifications summary": SUMMARY,
    "technical summary": SKILLS, "technical skill set": SKILLS, "areas of expertise": SKILLS,
    "academic details": EDUCATION, "major project summary": PROJECTS,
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


CONTACT = re.compile(
    r"(?:full |candidate )?name|e-?mail(?: id| address)?|phone|mobile|contact"
    r"|telephone|location|(?:mobile|phone|contact) (?:no\.?|number)",
    re.I,
)
ADMIN = re.compile(r"availability|notice period|visa(?: status)?|citizenship|references?|referees?|declaration", re.I)
QUALIFICATIONS = re.compile(r"(?:educational )?qualifications?\s*(?:and|&|\|)\s*certifications?", re.I)
_OTHER = re.compile(
    r"(?:roles?\s*(?:&|and)\s*|key )?responsibilities|business domains?|target role alignment|"
    r"professional development|languages & work rights|career highlights|other skills|"
    r"stakeholder engagement|industry experience|(?:major )?project summary|project\s*#?\s*\d+.*",
    re.I,
)


def section_parts(raw):
    line = normalize_bullet(raw).removeprefix("- ").replace("**", "").strip("# |")
    parts = re.split(r"\s*(?:[:|]|\s[-–—]\s)\s*", line, maxsplit=1)
    return parts[0], parts[1] if len(parts) > 1 else ""


def private_line(raw):
    line = normalize_bullet(raw).removeprefix("- ").replace("**", "").strip("| ")
    label, _ = section_parts(line)
    return bool(
        re.search(r"#HRJ#", line, re.I)
        or re.search(r"\b\d{10}\b", line)
        or PAGE.fullmatch(line)
        or ADMIN.fullmatch(label)
        or re.match(
            r"^(?:references? (?:available|on request)|available upon request|"
            r"notice period\b|visa status\b|availability\b|citizenship\b)",
            line,
            re.I,
        )
        or CONTACT.fullmatch(label)
    )


def ends_qualification_or_profile(raw, label):
    """Recognize adjacent headings, including qualified labels with no output field."""
    if raw.lstrip().startswith(("# ", "##")):
        return True
    parts = label.split("/")
    return any(re.fullmatch(r"(?:technical )?skill sets?|projects? undertaken", part.strip(), re.I)
               or (len(parts) > 1 and (section_heading(part) or _OTHER.fullmatch(part.strip())))
               for part in parts)


def section_boundary(raw, label):
    return bool(
        private_line(raw)
        or EXTRA.fullmatch(label)
        or _OTHER.fullmatch(label)
        or QUALIFICATIONS.fullmatch(raw.strip("| :"))
        or _FIELD_LABEL.fullmatch(label)
        or META.match(raw)
        or project_heading(raw)
        or raw.startswith("[")
    )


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
    label = re.sub(r"\s*/\s*", " and ", label.strip("# *:|-"))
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
    from resume_automation.core.evidence.skill_lists import is_skill_heading

    result = {}
    active = ""
    for raw in text.splitlines():
        line = raw.strip().strip("#| ").replace("**", "").strip()
        if PAGE.fullmatch(line):
            continue
        label, detail = section_parts(line)
        heading = section_heading(label)
        if heading in (SUMMARY, CERTS, AWARDS, EDUCATION):
            active = heading
            result.setdefault(active, [])
            if active == SUMMARY and result[active]:
                result[active].append("")
            line = detail
        elif (heading or section_boundary(raw, label.strip())
              or (active in (SUMMARY, CERTS, EDUCATION) and ends_qualification_or_profile(raw, label))
              or (active == SUMMARY and is_skill_heading(label.strip()))
              or (raw.lstrip().startswith("#") and not (active == EDUCATION and re.match(r"^\s*#\d+\s", raw)))):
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


def supported(value, text):
    # Keep product punctuation and token boundaries (AP must not match SAP).
    if not value:
        return False
    value = " ".join(value.split())
    text = " ".join(text.split())
    if any(mark in value for mark in "(),"):
        value = re.sub(r"\s*([,(])\s*|\s*(\))", r"\1\2", value)
        text = re.sub(r"\s*([,(])\s*|\s*(\))", r"\1\2", text)
    if re.fullmatch(r"[\w-]+ testing", value, re.I):
        level = value.split()[0]
        if re.search(
            r"\b" + re.escape(level) + r"(?:,\s*| and )(?:(?:[\w-]+,\s*)*(?:and )?[\w-]+) testing\b",
            text,
            re.I,
        ):
            return True
    return bool(value and re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", text, re.I))
