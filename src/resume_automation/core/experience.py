"""Read individual work entries independently of the resume's section names."""

import re
from collections import defaultdict
from dataclasses import dataclass, field

from resume_automation.compat.table.presentation import (
    CURRENT,
    DATE_RANGE,
    display_duration,
    project_date_key,
)
from resume_automation.core.evidence.overviews import _OVERVIEW

_WORK = re.compile(
    r"(?:(?:additional|other|earlier|prior|previous|relevant|past|professional|work|career|"
    r"employment|volunteer|voluntary|freelance|industry|related|internship|part[ -]time) )*"
    r"(?:experiences?|employment|work history|employment history|roles|assignments|internships?)"
    r"|(?:additional|other|earlier|prior|previous) [\w &/-]+ experiences?|volunteering|other", re.I,
)
_PROJECTS = re.compile(r"(?:(?:other|additional|major|selected|key) )?projects?(?: details| summary)?", re.I)
_BOUNDARY = re.compile(
    r"(?:[\w&/ -]+ )?(?:education|qualifications?|certifications?|certificates?|skills|summary|achievements?|"
    r"awards?|training|references?|publications?|interests|languages|hobbies|information|"
    r"personal details|competencies|declaration|coursework|courses|contact|profile|objective)"
    r"(?: background| details| known)?", re.I,
)
_ROLE = re.compile(
    r"\b(?:support|representative|agent|assistant|intern|trainee|volunteer|associate|officer|"
    r"administrator|engineer|analyst|developer|architect|consultant|specialist|manager|designer|"
    r"qa|sdet|tester|technician|lead|coordinator|executive|advisor|researcher|director|teacher|supervisor|cashier)\b", re.I,
)
_BULLET = re.compile(r"^(?:[•●▪\uf0b7]\s*|[-*]\s+|\d+[.)]\s+)")
_YEARS = re.compile(rf"\b(?:19|20)\d{{2}}\s*(?:[-–—]|to)\s*(?:(?:19|20)\d{{2}}|{CURRENT})\b", re.I)
_PROJECT = re.compile(r"^(?:project(?: name| title)?(?:\s*#?\d+)?|name of the project)\s*[:–—|]\s*(.+)", re.I)
_FIELD = re.compile(
    r"^(client|employer|company|organi[sz]ation|role|position|designation|"
    r"(?:project )?(?:duration|period|dates?))\s*[:|]\s*\|?\s*(.+)", re.I,
)
_CONTACT = re.compile(r"@|https?://|\b(?:phone|mobile|e-?mail|languages?|linkedin|references?)\s*:", re.I)
_COLUMN = re.compile(
    r"name of the project|project(?: name| title| overview| description| duration)?|client|company|"
    r"organi[sz]ation|employer|job title|role|position|"
    r"designation|duration|period|dates?|location|responsibilities", re.I,
)


def _key(value):
    return " ".join(re.findall(r"\w+", value.casefold()))


@dataclass
class Experience:
    role: str = ""
    organization_name: str = ""
    duration: str = ""
    project_title: str = ""
    responsibilities: list[str] = field(default_factory=list)

    def matches(self, project):
        if self.organization_name and project.organization_name:
            # A location after a comma is often absent from the extracted employer.
            if _key(self.organization_name.split(",")[0]) != _key(project.organization_name.split(",")[0]):
                return False
        if (self.duration and project.duration
                and project_date_key(self.duration) != project_date_key(project.duration)):
            return False
        if self.project_title:
            title = _PROJECT.match(project.project_title)
            return _key(self.project_title) == _key(title[1] if title else project.project_title)
        if project.role and _key(self.role) != _key(project.role):
            return False
        return bool((self.organization_name and project.organization_name) or project.role)


def work_heading(line):
    return _WORK.fullmatch(line.strip("# *|:"))


def employer_line(line):
    """A role and dates can be followed by employer | location or employer | Client: name."""
    employer, separator, location = line.partition("|")
    if not separator or DATE_RANGE.search(line) or _YEARS.search(line) or _CONTACT.search(line):
        return ""
    client = re.match(r"\s*client\s*:\s*(.+)", location, re.I)
    return client[1] if client else employer.strip()


def join_date_wraps(text):
    """Join only line breaks within a recognized date range."""
    return DATE_RANGE.sub(lambda m: " ".join(m[0].split()), text)


def location_or_roster(value):
    # A comma alone is weak evidence for a job. Require a job title in
    # "Role, Employer" and leave location pairs and client lists intact.
    if "|" in value:
        return False
    parts = re.split(r",\s*", value.strip(" |"))
    return len(parts) > 1 and (len(parts) > 2 or not any(_ROLE.search(p) for p in parts))


def role_header(line, in_work):
    """Accept unfamiliar job titles in work sections and strong dated rows elsewhere."""
    period = DATE_RANGE.search(line) or _YEARS.search(line)
    if not period and not in_work:
        return None
    value = line[:period.start()] + line[period.end():] if period else line
    value = value.replace("()", "").strip(" |\t,–—-")
    parts = re.split(r"\s*[|\t]+\s*|\s+[-–—@]\s+", value)
    if len(parts) == 1 and location_or_roster(value):
        return None
    if len(parts) == 1 and in_work:
        parts = re.split(r",\s+|\s+at\s+" if period else r"\s+at\s+", value, maxsplit=1, flags=re.I)
    if len(parts) > 2 or any(":" in p or len(p.split()) > 12 for p in parts):
        return None
    if any(part.count(",") >= 2 for part in parts):
        return None
    if len(parts) == 2 and not _ROLE.search(parts[0]) and _ROLE.search(parts[1]):
        parts.reverse()
    if len(parts) == 2 and _ROLE.search(parts[0]) and ", " in parts[0]:
        # "Role, Employer | Location | Dates" has the employer in the first cell.
        parts = parts[0].split(", ", 1)
    if len(parts) == 2 and any(_PROJECTS.fullmatch(p) or work_heading(p) for p in parts):
        return None
    role = parts[0]
    if not role or re.search(r"\b(?:degree|bachelor|master|diploma|certified|certificate|program)\b", role, re.I):
        return None
    if not period and (line.endswith(".") or len(role.split()) > 7):
        return None
    if not (in_work and len(parts) == 2 and period) and not _ROLE.search(role):
        return None
    if len(parts) == 1 and (not period or not in_work):
        return None
    return Experience(role, parts[1] if len(parts) == 2 else "", period[0] if period else "")


def work_entries(text):
    """Prefer detailed entries when a roster repeats the same appointment."""
    text = join_date_wraps(text)
    # A summary roster can use different titles and dates from the detailed
    # blocks. Do not turn its rows into additional jobs.
    lines = text.splitlines()
    detail = next((i for i, line in enumerate(lines)
                   if _PROJECTS.fullmatch(line.strip("# *|:")) or _PROJECT.match(line.strip("# *|:"))
                   or re.fullmatch(r"(?:(?:professional|work) )?experience", line.strip("# *|:"), re.I)), None)
    if detail is not None:
        roster = False
        for i in range(detail):
            label = lines[i].strip("# *|:")
            if re.fullmatch(r"(?:career|employment|work) (?:summary|history)", label, re.I):
                roster = True
            elif work_heading(label):
                roster = False
            if roster:
                lines[i] = ""
    entries = list(_read_entries("\n".join(lines)))
    for index, entry in enumerate(entries):
        if not entry.project_title and entry.organization_name and any(
            other.organization_name and entry.matches(other) and (
                other.project_title
                or len(other.responsibilities) > len(entry.responsibilities)
                or (not entry.responsibilities and j < index)
            )
            for j, other in enumerate(entries) if j != index
        ):
            continue
        yield entry


def _read_entries(text):
    """Keep wrapped duties with the preceding row. Stop at a new section or contact block."""
    current = None
    in_work = excluded = False
    for raw in text.splitlines():
        line = raw.replace("**", "").strip(" #|\t")
        if not line or re.fullmatch(r"[-:| ]+", line):
            continue
        bullet = _BULLET.match(line)
        line = _BULLET.sub("", line)
        label = line.rstrip(": ")
        projects = _PROJECTS.fullmatch(label)
        work = work_heading(label)
        boundary = _BOUNDARY.fullmatch(label)
        if projects or work or boundary:
            parent = label.casefold() == "projects" and current and not current.project_title
            if current and not parent:
                yield current
            current = None
            in_work = bool(work)
            excluded = bool(boundary and not projects)
            continue
        if ("|" in line or "\t" in line) and all(
            _COLUMN.fullmatch(cell.strip(" :")) for cell in re.split(r"[|\t]", line)
        ):
            continue
        if _CONTACT.search(line):
            if current:
                yield current
            current = None
            continue
        if project := _PROJECT.match(line):
            # An umbrella job above named client projects isn't another project.
            if current and current.project_title:
                yield current
                current = None
            current = current or Experience()
            name, _, dates = project[1].lstrip(" |").partition("|")
            current.project_title = name.strip()
            _split_heading_period(current)
            if DATE_RANGE.fullmatch(dates.strip()) or _YEARS.fullmatch(dates.strip()):
                current.duration = dates.strip()
            excluded = False
            continue
        if excluded and "|" not in line and (line.isupper() or raw.lstrip().startswith("#")):
            excluded = False
        if excluded:
            continue
        metadata = _FIELD.match(line)
        if metadata:
            name, value = metadata[1].lower(), metadata[2]
            if name in ("role", "position", "designation"):
                if current and current.role and in_work and not current.project_title:
                    yield current
                    current = None
                if not current and in_work:
                    current = Experience()
                if current:
                    current.role = value
            elif current:
                if name.split()[-1] in ("duration", "period", "date", "dates"):
                    current.duration = value
                elif name == "client" or not current.organization_name:
                    current.organization_name = value
            continue
        if (current and current.duration and not current.project_title
                and not current.organization_name and not current.responsibilities
                and not bullet and (organization := employer_line(line))):
            current.organization_name = organization
            continue
        period = DATE_RANGE.search(line) or _YEARS.search(line)
        if period and location_or_roster((line[:period.start()] + line[period.end():]).strip(" |")):
            if current and not current.duration and not current.responsibilities and line.count(",") == 1:
                current.duration = period[0]
            continue
        if entry := role_header(line, in_work):
            if current:
                yield current
            current = entry
            continue
        if not current:
            continue
        if re.fullmatch(r"(?:my |key |roles (?:and|&) )?(?:responsibilities|contributions|duties)", label, re.I):
            continue
        if (raw.lstrip().startswith("#") or line.isupper() or line.endswith(":") or "|" in line
                or _OVERVIEW.match(line)):
            yield current
            current = None
            continue
        duties = current.responsibilities
        if duties and not bullet and not duties[-1].endswith((".", "!", "?")):
            duties[-1] += " " + line
        else:
            duties.append(line)
    if current:
        yield current


def missing_entries(projects, readings):
    """Compare both text readings against the same inventory, retaining repeat appointments."""
    seen = list(projects)
    for text in dict.fromkeys(readings):
        for entry in work_entries(text):
            if not any(entry.matches(other) for other in seen):
                seen.append(entry)
                yield entry


def _period(value):
    return _key(display_duration(value) or value)


def _split_heading_period(project) -> bool:
    """Move a trailing date range out of a project name, keeping version numbers."""
    title = project.project_title
    match = DATE_RANGE.search(title) or _YEARS.search(title)
    if not match or title[match.end():].strip(" )]."):
        return False
    # The general date parser accepts a day, swallowing the 2 in "Stage 2 Jun 2024".
    if day := re.match(r"\d\s+", match[0]):
        month = DATE_RANGE.match(title, match.start() + day.end())
        if month and title[:match.start()].rstrip()[-1:].isalnum():
            match = month
    name = title[:match.start()].rstrip(" ([|,–—-")
    if not name:
        return False
    project.project_title = name
    project.duration = match[0]
    return True


def _detail(project):
    duties = project.responsibilities or getattr(project, "contribution_groups", None)
    return (
        bool(project.description) + bool(duties),
        bool(project.role) + bool(project.organization_name),
        len(project.responsibilities),
    )


def _client_key(project):
    return _key((getattr(project, "client", "") or project.organization_name).partition(",")[0])


def _matching_slot(project, candidates, result, heading_dates, inline):
    client = _client_key(project)
    slots = [i for i in candidates if not client or _client_key(result[i]) in ("", client)]
    period = _period(project.duration)
    matches = [i for i in slots if period and _period(result[i].duration) == period]
    if matches:
        return matches[0] if len(matches) == 1 else None
    if len(slots) != 1:
        return None
    slot = slots[0]
    existing = result[slot]
    if not period or not existing.duration:
        return slot
    # Employment and project end months can differ. Only resolve this when a
    # single dated heading agrees with the extracted title, client and start.
    if (inline != (slot in heading_dates) and client and _client_key(existing)
            and project_date_key(existing.duration)[1] == project_date_key(project.duration)[1]):
        return slot
    return None


def consolidate_projects(projects, recovered=()):
    """Prefer detailed assignments over roster rows and repeated PDF readings."""
    result = []
    by_title = defaultdict(list)
    heading_dates = {}
    for index, project in enumerate([*projects, *recovered]):
        if project.descriptive_title or not project.project_title:
            result.append(project)
            continue
        inline = _split_heading_period(project)
        heading = _PROJECT.match(project.project_title)
        key = _key(heading[1] if heading else project.project_title)
        slot = _matching_slot(project, by_title[key], result, heading_dates, inline) if key else None
        if slot is None:
            slot = len(result)
            by_title[key].append(slot)
            result.append(project)
        else:
            existing = result[slot]
            # A raw reading can mistake metadata for duties. Keep structured detail.
            if _detail(project) > _detail(existing) and (index < len(projects) or not _detail(existing)[0]):
                project.duration = project.duration or existing.duration
                result[slot] = project
            elif not existing.duration:
                existing.duration = project.duration
        if inline:
            heading_dates[slot] = project.duration
        if slot in heading_dates:
            result[slot].duration = heading_dates[slot]
    return result
