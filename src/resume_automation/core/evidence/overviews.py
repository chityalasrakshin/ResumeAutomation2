"""Recover explicitly labelled project overviews with their engagement metadata."""
import re
from dataclasses import dataclass

from docx.table import _Cell

from resume_automation.compat.table.presentation import DATE_RANGE, display_duration

_OVERVIEW = re.compile(r"^(?:project\s+)?(?:overview|description|summary)\s*(?:[:|]\s*(.*)|$)", re.I)
RESPONSIBILITIES = r"(?:(?:my|key|project|primary|main|core)\s+)?(?:(?:roles?|duties)\s*(?:&|and)\s*)?responsibilities"
WORK_ITEMS = (
    r"(?:(?:my|key|project|primary|main|core)\s+)?"
    r"(?:(?:(?:roles?|duties)\s*(?:&|and)\s*)?responsibilities|duties|contributions?|tasks?|deliverables?)"
)
NUMBERED_PROJECT = re.compile(r"^project[ \t]*#?[ \t]*\d+[ \t]*[:|–—-][ \t]*(\S[^\n]*)", re.I)
PROJECT_LABEL = re.compile(r"^(?:project(?: name| title)?|name of the project)\s*[:|]\s*([^|]+)", re.I)
SECTION_END = re.compile(
    r"(?:additional(?: [\w&/-]+)* experience|(?:professional|work|organi[sz]ational) experience|employment history|"
    r"education(?:al qualifications?)?|(?:professional )?certifications?|"
    r"(?:professional |key )?(?:achievements|awards|accomplishments)|core competencies|technical skills|references)\s*:?", re.I)
_IDENTITY = re.compile(
    r"^(client(?: name)?|customer(?: name)?|organi[sz]ation(?: name)?|name of the project|"
    r"project(?: name| title|\s*#?\d+)?)\s*[:|]\s*(.+)", re.I)
_NEXT_FIELD = re.compile(
    r"^(?:roles?\b|responsibilit|duties\b|achievements?\b|environment\b|technolog|tools\b|"
    r"(?:project )?(?:duration|period|dates?)\b|employer\b|client\b|project\s*(?:name|title|\d|:)|team size\b|education\b|certification|"
    r"technical skills\b|work experience\b|professional experience\b|key skills\b|"
    r"qualifications\b|professional summary\b|employment history\b|references?\b|"
    r"page\s+\d+\s+of\s+\d+|[-*•●▪]\s*|\d+[.)]\s)", re.I)


def word_key(value: str) -> str:
    """Normalize evidence to case-folded words for whole-word comparisons."""
    return " ".join(re.findall(r"[^\W_]+", value.casefold()))


@dataclass(frozen=True)
class Section:
    text: str
    overview: str


def sections(text: str, responsibilities: frozenset[str] = frozenset()) -> list[Section]:
    """Split repeated metadata groups before reading overview paragraphs."""
    groups, lines, identities = [], [], set()
    has_overview = False
    source_lines = text.splitlines()
    for index, raw in enumerate(source_lines):
        line = raw.strip().strip("|").strip().replace("**", "").strip()
        content = line.lstrip("#").strip()
        identity = _IDENTITY.match(content)
        if re.match(r"^\d+[.)]\s+", content) and any(
            re.match(r"^\s*(?:technolog|& tools\b|tools\b|domain\s*:|project (?:overview|description)\b)",
                     following, re.I) for following in source_lines[index + 1:index + 3]
        ):
            groups.append(lines)
            lines, identities, has_overview = [], set(), False
        if identity:
            kind = "project" if "project" in identity[1].lower() else "client"
            if kind in identities or has_overview:
                groups.append(lines)
                lines, identities = [], set()
                has_overview = False
            identities.add(kind)
        has_overview |= bool(_OVERVIEW.match(content))
        lines.append(line)
    groups.append(lines)
    result = []
    for lines in groups:
        values = []
        for i, line in enumerate(lines):
            match = _OVERVIEW.match(line.lstrip("# "))
            if not match:
                continue
            value = (match[1] or "").lstrip(" |").split("|")[0].strip()
            if _NEXT_FIELD.match(value) and len(value.split()) <= 3 and "|" in line:
                continue  # Adjacent column headers are not an overview.
            parts = [value] if value else []
            # Table values end at their cell boundary. A standalone label may
            # introduce wrapped prose on the following lines.
            if "|" not in line:
                listed = value.casefold().endswith("listed below:")
                for following in lines[i+1:]:
                    if not following:
                        continue
                    if listed and re.match(r"^(?:[-*]|\d+[.)])\s+", following):
                        parts.append(following.removeprefix("- "))
                        continue
                    if (following.casefold() in responsibilities or following.startswith("#")
                            or "|" in following or _NEXT_FIELD.match(following)
                            or re.fullmatch(RESPONSIBILITIES, following.rstrip(" :"), re.I)
                            or _OVERVIEW.match(following) or (re.match(r"^[\w &/-]{1,35}\s*:", following)
                                and not following.casefold().endswith("listed below:"))):
                        break
                    listed |= following.casefold().endswith("listed below:")
                    parts.append(following)
            if parts:
                values.append(" ".join(" ".join(parts).split()))
        # Keep every labelled passage even if the text layer lost the project
        # boundary. The matcher can abstain and coverage can report the gap.
        for value in values or [""]:
            result.append(Section("\n".join(lines), value))
    return result


def word_sections(document) -> tuple[Section, ...]:
    records = []
    for table in document.tables:
        # Read each physical cell once, including horizontally merged cells.
        rows = []
        for row in table.rows:
            raw = [_Cell(tc, table).text for tc in row._tr.tc_lst]
            cells = [" ".join(value.split()) for value in raw]
            if len(cells) == 2 and re.fullmatch(RESPONSIBILITIES, cells[0].rstrip(" :"), re.I):
                bullets = [re.sub(r"^[-*•▪●]\s*", "", line.strip()) for line in raw[1].splitlines() if line.strip()]
                rows.append(["\n".join([cells[0].rstrip(" :"), *("- " + value for value in bullets)])])
            else:
                rows.append(cells)
        if not rows:
            continue
        labels = [cell.rstrip(" :").casefold() for cell in rows[0]]
        if (any(_OVERVIEW.fullmatch(label) for label in labels)
                and any(label in {"client", "client name", "organization", "project", "project name", "project title", "name of the project"}
                        for label in labels)):
            for cells in rows[1:]:
                if len(cells) == len(labels):
                    # Transpose the row into a single engagement with metadata first.
                    pairs = list(zip(labels, cells))
                    lines = [f"{label} | {value}" for label, value in pairs if not _OVERVIEW.fullmatch(label)]
                    descriptions = [value for label, value in pairs if _OVERVIEW.fullmatch(label)]
                    overview = descriptions[0] if len(descriptions) == 1 else ""
                    records.append(Section("\n".join([*lines, f"Project Overview | {overview}"]), overview))
        else:
            records.extend(sections("\n".join(" | ".join(cells) for cells in rows)))
    return tuple(records)


def match_sections(projects, records):
    """Accept only a unique strongest engagement in both directions."""
    def score(project, record):
        body = " " + word_key(record.text) + " "
        heading = []
        for line in record.text.splitlines():
            if _OVERVIEW.match(line.lstrip("# ")):
                break
            heading.append(line)
        header = " " + word_key(" ".join(heading)) + " "

        def contains(value, evidence=body):
            key = word_key(value)
            return bool(key and " " + key + " " in evidence)

        org = contains(project.organization_name, header)
        title = not project.descriptive_title and contains(project.project_title, header)
        duties = sum(contains(b) for b in project.responsibilities if len(b.split()) >= 4)
        overview = bool(record.overview and project.description
                        and word_key(record.overview) == word_key(project.description))
        if not (org or title or duties or overview):
            return 0
        dates = re.findall(r"(?:duration|period|dates)\s*[:|]\s*([^|\n]+)", record.text, re.I)
        date = bool(project.duration) and (contains(project.duration) or any(
            DATE_RANGE.search(d) and display_duration(d) == display_duration(project.duration) for d in dates))
        if dates and project.duration and not date and not (title or duties):
            return 0
        return (16 * int(overview) + 8 * int(title) + 6 * int(org) + 5 * int(date)
                + 4 * min(duties, 3) + int(contains(project.role)))

    column_best = [0] * len(records)
    column_unique = [False] * len(records)
    matches = []
    for project in projects:
        row = [score(project, record) for record in records]
        best = max(row, default=0)
        matches.append((row.index(best), best) if best and row.count(best) == 1 else None)
        for index, value in enumerate(row):
            if value > column_best[index]:
                column_best[index] = value
                column_unique[index] = True
            elif value == column_best[index]:
                column_unique[index] = False

    for match in matches:
        if match is not None:
            index, best = match
            if column_best[index] == best and column_unique[index]:
                yield records[index]
                continue
        yield None
