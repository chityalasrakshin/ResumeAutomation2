"""Read individual work entries independently of the resume's section names."""

import re
from dataclasses import dataclass, field

from resume_automation_template1.presentation import DATE_RANGE, project_date_key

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
    r"tester|technician|lead|coordinator|executive|advisor|researcher|director|teacher|supervisor|cashier)\b", re.I,
)
_BULLET = re.compile(r"^(?:[•●▪\uf0b7]\s*|[-*]\s+|\d+[.)]\s+)")
_YEARS = re.compile(r"\b(?:19|20)\d{2}\s*(?:[-–—]|to)\s*(?:(?:19|20)\d{2}|present)\b", re.I)
_PROJECT = re.compile(r"^(?:project(?: name| title)?(?:\s*#?\d+)?|name of the project)\s*[:–—|]\s*(.+)", re.I)
_FIELD = re.compile(
    r"^(client|employer|company|organi[sz]ation|role|position|designation|duration|period)\s*[:|]\s*(.+)", re.I,
)
_CONTACT = re.compile(r"@|https?://|\b(?:phone|mobile|e-?mail|languages?|linkedin|references?)\s*:", re.I)
_COLUMN = re.compile(
    r"project(?: name| title)?|client|company|organi[sz]ation|employer|job title|role|position|"
    r"designation|duration|period|dates?|location|responsibilities", re.I,
)


@dataclass
class Experience:
    role: str = ""
    organization_name: str = ""
    duration: str = ""
    project_title: str = ""
    responsibilities: list[str] = field(default_factory=list)

    def matches(self, project):
        def key(value):
            return " ".join(re.findall(r"\w+", value.casefold()))

        if self.organization_name and project.organization_name:
            # A location after a comma is often absent from the extracted employer.
            if key(self.organization_name.split(",")[0]) != key(project.organization_name.split(",")[0]):
                return False
        if self.project_title:
            title = _PROJECT.match(project.project_title)
            return key(self.project_title) == key(title[1] if title else project.project_title)
        if (self.duration and project.duration
                and project_date_key(self.duration) != project_date_key(project.duration)):
            return False
        if project.role and key(self.role) != key(project.role):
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


def role_header(line, in_work):
    """Accept unfamiliar job titles in work sections and strong dated rows elsewhere."""
    period = DATE_RANGE.search(line) or _YEARS.search(line)
    if not period and not in_work:
        return None
    value = line[:period.start()] + line[period.end():] if period else line
    value = value.replace("()", "").strip(" |\t,–—-")
    parts = re.split(r"\s*[|\t]+\s*|\s+[-–—@]\s+", value)
    if len(parts) == 1 and in_work:
        parts = re.split(r",\s+|\s+at\s+" if period else r"\s+at\s+", value, maxsplit=1, flags=re.I)
    if len(parts) > 2 or any(":" in p or len(p.split()) > 12 for p in parts):
        return None
    if len(parts) == 2 and not _ROLE.search(parts[0]) and _ROLE.search(parts[1]):
        parts.reverse()
    if len(parts) == 2 and _ROLE.search(parts[0]) and ", " in parts[0]:
        # "Role, Employer | Location | Dates" has the employer in the first cell.
        parts = parts[0].split(", ", 1)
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
            current.project_title = project[1].partition("|")[0].strip()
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
                if current and current.role and in_work:
                    yield current
                    current = None
                if not current and in_work:
                    current = Experience()
                if current:
                    current.role = value
            elif current:
                if name in ("duration", "period"):
                    current.duration = value
                elif name == "client" or not current.organization_name:
                    current.organization_name = value
            continue
        if (current and current.duration and not current.project_title
                and not current.organization_name and not current.responsibilities
                and not bullet and (organization := employer_line(line))):
            current.organization_name = organization
            continue
        if entry := role_header(line, in_work):
            if current:
                yield current
            current = entry
            continue
        if not current:
            continue
        if re.fullmatch(r"(?:key |roles (?:and|&) )?(?:responsibilities|contributions|duties)", label, re.I):
            continue
        if raw.lstrip().startswith("#") or line.isupper() or line.endswith(":") or "|" in line:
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
