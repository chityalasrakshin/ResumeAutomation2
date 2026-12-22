"""Recover fields used by the universal Word layout from matched engagements."""

import re
from bisect import bisect_right
from collections import Counter, defaultdict
from functools import cache
from typing import Iterator

from resume_automation.compat.universal.schema import ProjectBlock
from resume_automation.core.evidence.overviews import NUMBERED_PROJECT, PROJECT_LABEL, SECTION_END, word_key
from resume_automation.core.evidence.section_evidence import dated_role, employment_periods
from resume_automation.templates.template2.presentation import DATE_RANGE, display_duration, project_date_key


def _key(value):
    return " ".join(value.casefold().split())


def _title(value):
    heading = NUMBERED_PROJECT.match(value) or PROJECT_LABEL.match(value)
    return word_key(heading[1] if heading else value)


def _period(value):
    return word_key(display_duration(value) or value)


def reconcile_summary_roles(projects, summary_roles):
    """Link two-line employment summary rows to dated projects for the same company."""
    named = [p for p in projects if p.project_title and p.organization_name and DATE_RANGE.search(p.duration)]
    for row in summary_roles:
        if (row.project_title or row.description or not DATE_RANGE.search(row.duration)
                or len(row.responsibilities) != 1):
            continue
        # The employer/location line follows the role and dates in a compact roster.
        company = re.split(r",|\s+\(via\b", row.responsibilities[0], maxsplit=1, flags=re.I)[0]
        key = word_key(company)
        if not key:
            continue
        end, start = project_date_key(row.duration)
        matches = []
        for project in named:
            project_end, project_start = project_date_key(project.duration)
            if project_start > end or start > project_end:
                continue
            client = word_key(project.organization_name)
            if (key == client or key in map(word_key, project.organization_name.split("/"))
                    or (" " in key and client.startswith(key + " ") and start <= project_start <= project_end <= end)):
                matches.append(project)
        if matches:
            for project in matches:
                project.role = project.role or row.role
            projects.remove(row)


def _unique_anchor(lines: list[str], anchor: str) -> int | None:
    """Return the line index only when the anchor occurs on exactly one line."""
    pattern = re.compile(r"(?<!\w)" + re.escape(anchor) + r"(?!\w)", re.I)
    matches = (i for i, line in enumerate(lines) if pattern.search(line))
    first = next(matches, None)
    return first if next(matches, None) is None else None


def project_blocks(projects: list[ProjectBlock], text: str) -> Iterator[str]:
    """Locate engagements in a reading even when extracted projects are reordered."""
    lines = [line.strip().lstrip("#").strip() for line in text.splitlines() if line.strip()]

    @cache
    def find_anchor(anchor: str) -> int | None:
        return _unique_anchor(lines, anchor)

    starts = []
    for project in projects:
        hits = []
        for anchor in (project.organization_name, project.project_title):
            if (anchor := anchor.strip()) and (hit := find_anchor(anchor)) is not None:
                hits.append(hit)
        start = min(hits) if hits else None
        if start and project.role and lines[start - 1].casefold().startswith(project.role.casefold()):
            start -= 1
        starts.append(start)

    start_counts = Counter(n for n in starts if n is not None)
    boundaries = sorted([*start_counts, len(lines)])
    for start in starts:
        if start is None or start_counts[start] > 1:
            yield ""
            continue
        end = boundaries[bisect_right(boundaries, start)]
        block = []
        for i in range(start, end):
            line = lines[i]
            if re.fullmatch(r"education(?:al qualifications?)?|certifications?|employment history", line, re.I):
                break
            block.append(line)
        yield "\n".join(block)


def _matches_numbered_client(project, entry):
    title = _title(project.project_title) if not project.descriptive_title else ""
    if title and title == _title(entry.project_title):
        return True
    # The gateway can join a client with its slash qualifier or module label.
    client = word_key(entry.client)
    for name in (project.client, project.organization_name):
        name = word_key(re.split(r"[/|]", name, maxsplit=1)[0])
        if name and name == client:
            return True
    if (project.duration and _period(project.duration) == _period(entry.duration)
            and word_key(entry.employer) in {word_key(project.employer), word_key(project.organization_name)}
            and entry.employer):
        return True
    return _shares_responsibilities(project, entry)


def _shares_responsibilities(project, entry):
    duties = {word_key(duty) for duty in entry.responsibilities}
    return any(duty and duty in duties for duty in map(word_key, project.responsibilities))


def reconcile_projects(resume, inventories):
    """Keep one project per numbered client block and recover omitted named projects."""
    numbered = max((item.numbered_clients for item in inventories), key=len, default=[])
    named = max((item.named_projects for item in inventories), key=len, default=[])

    # A document may contain both standalone named projects and a numbered
    # client roster. Match explicit names before the roster's client names.
    named_titles = {_title(entry.project_title) for entry in named}
    remaining = [
        project for project in resume.projects
        if (not project.descriptive_title and _title(project.project_title) in named_titles)
        or not any(_matches_numbered_client(project, entry) for entry in numbered)
    ]
    unmatched = remaining.copy()
    for entry in named:
        matches = [project for project in unmatched
                   if not project.descriptive_title and _title(project.project_title) == _title(entry.project_title)]
        period = _period(entry.duration)
        match = next((p for p in matches if period and _period(p.duration) == period), None)
        if match is None and len(matches) == 1:
            match = matches[0]
        if match is not None:
            unmatched.remove(match)
        elif not matches:
            attributed = [p for p in unmatched if (p.descriptive_title or not p.project_title)
                          and _shares_responsibilities(p, entry)]
            if len(attributed) == 1:
                project, = attributed
                project.project_title = entry.project_title
                project.descriptive_title = False
                unmatched.remove(project)
            else:
                remaining.append(entry)

    resume.projects = [*numbered, *remaining]
    return frozenset(range(1, len(numbered) + 1))


def listed_project(block, title):
    """A title in a Projects list shares the enclosing role's metadata, excluding its dates."""
    if not title:
        return ""
    def title_key(value):
        return re.sub(r"\s*([()])\s*", r"\1", _key(value))

    matches = []
    active = False
    for line in block.splitlines():
        if line.casefold().rstrip(" :") == "projects":
            active = True
        elif active and line.startswith(("- ", "• ")):
            item = line[2:].strip()
            heading = re.split(r"\s+[–—-]\s+", item, maxsplit=1)[0]
            if title_key(title) in (title_key(heading), title_key(item)):
                matches.append(item)
        elif line.strip():
            active = False
    return matches[0] if len(matches) == 1 else ""


def _layout_blocks(projects: list[ProjectBlock], lines: list[str]) -> Iterator[str | None]:
    """Bind labelled projects and dated roles before considering incidental mentions."""
    titles = {}
    title_positions = defaultdict(list)
    roles = {}
    parents = {}
    parent = ""
    projects_by_title = defaultdict(list)
    employers = set()
    for project in projects:
        projects_by_title[_key(project.project_title)].append(project)
        employers.update(_key(name) for name in (project.employer, project.organization_name) if name)
    for i, line in enumerate(lines):
        title = NUMBERED_PROJECT.match(line) or PROJECT_LABEL.match(line)
        if title:
            titles[i] = _key(title[1])
            title_positions[titles[i]].append(i)
        elif SECTION_END.fullmatch(line) or line.casefold() == "experience":
            parent = ""
        elif DATE_RANGE.search(line) and ("|" in line or "\t" in line) and not re.match(
            r"^(?:[-*•]|(?:duration|period|dates)\s*[:|])", line, re.I
        ):
            roles[i] = _key(line)
            cells = line.split("|")
            if len(cells) == 2 and DATE_RANGE.fullmatch(cells[1].strip()):
                parents[i] = parent
            else:
                parent = ""
        elif line.count("|") == 1 and not line.startswith(("-", "•")):
            parent = line if _key(line.partition("|")[0]) in employers else ""

    # Client, employer, location and role are often printed directly above the
    # title. Include only header lines that match those fields in their entirety.
    starts = {}
    for i, title in titles.items():
        start = i
        for project in projects_by_title.get(title, ()):
            metadata = {_key(value) for value in (
                project.organization_name, project.client, project.employer, project.role,
                ", ".join(filter(None, (project.employer, project.location))),
            ) if value}
            while start:
                previous = re.sub(r"^(?:client|customer|employer|company|organi[sz]ation|role|position)"
                                  r"(?: name)?\s*[:|]\s*", "", lines[start - 1], flags=re.I)
                if _key(previous) not in metadata:
                    break
                start -= 1
            # The gateway can correct a typo in the employer. Bind the original
            # employer/location line when a matching role and location frame it.
            if start < i and start and project.location and _key(lines[start]) == _key(project.role):
                prev = lines[start - 1]
                if not prev.startswith(("-", "•")) and _key(prev).endswith(", " + _key(project.location)):
                    start -= 1
        if start and start - 1 in roles and dated_role(lines[start - 1].replace("\t", "|")):
            start -= 1
        starts[i] = start
    parent_lines = set(parents.values())
    boundaries = sorted({*starts.values(), *roles, len(lines),
                         *(i for i, line in enumerate(lines) if SECTION_END.fullmatch(line)
                           or line in parent_lines)})

    def block(i):
        start = starts.get(i, i)
        end = boundaries[bisect_right(boundaries, start)]
        return "\n".join(lines[start:end])

    for project in projects:
        title = _key(project.project_title)
        hits = title_positions.get(title, ())
        if len(hits) == 1:
            yield block(hits[0])
            continue
        candidates = []
        for i, heading in roles.items():
            role_cells = re.split(r"\s*[,|\t→]\s*|\s+[–—-]\s+", lines[i])
            if header := dated_role(lines[i].replace("\t", "|")):
                role_cells.append(header["role"])
            if not project.role or _key(project.role) not in {_key(cell) for cell in role_cells}:
                continue
            body = block(i)
            if title and not listed_project(body, title):
                continue
            context = parents.get(i, "")
            names = (project.organization_name, project.employer, project.client)
            evidence = _key(context + " " + body)
            score = sum(bool(name and _key(name) in evidence) for name in names)
            score += sum(_key(d) in evidence for d in project.responsibilities if d)
            if title or score or (project.duration and _key(project.duration) in heading):
                candidates.append((score, "\n".join(filter(None, (context, body)))))
        best = max((score for score, _ in candidates), default=None)
        winners = [body for score, body in candidates if score == best]
        yield winners[0] if len(winners) == 1 else ("" if winners else None)


def _project_blocks(projects: list[ProjectBlock], text: str) -> Iterator[str]:
    """Locate engagements independently in each reading, even when output is reordered."""
    lines = [line.replace("**", "").strip().strip("#| ") for line in text.splitlines() if line.strip()]
    exact_lines = defaultdict(list)
    numbered_titles = defaultdict(list)
    numbered_starts = []
    for i, line in enumerate(lines):
        exact_lines[line.casefold()].append(i)
        if match := NUMBERED_PROJECT.match(line):
            numbered_titles[match[1].casefold()].append(i)
            numbered_starts.append(i)

    @cache
    def unique_anchor(anchor: str) -> int | None:
        exact = exact_lines.get(anchor.casefold())
        if exact:
            return exact[0] if len(exact) == 1 else None
        return _unique_anchor(lines, anchor)

    starts = []
    for project in projects:
        named = numbered_titles.get(project.project_title.casefold(), ())
        if len(named) == 1:
            starts.append(named[0])
            continue
        hits = []
        for anchor in (project.organization_name, project.project_title):
            if (anchor := anchor.strip()) and (hit := unique_anchor(anchor)) is not None:
                hits.append(hit)
        start = min(hits) if hits else None
        if start and project.role and lines[start - 1].casefold().startswith(project.role.casefold()):
            start -= 1
        starts.append(start)
    start_counts = Counter(n for n in starts if n is not None)
    boundaries = sorted({*start_counts, *numbered_starts, len(lines)})
    for start, layout in zip(starts, _layout_blocks(projects, lines)):
        if layout is not None:
            yield layout
            continue
        if start is None or start_counts[start] > 1:
            yield ""
            continue
        end = boundaries[bisect_right(boundaries, start)]
        block = []
        for i in range(start, end):
            line = lines[i]
            if SECTION_END.fullmatch(line):
                break
            block.append(line)
        yield "\n".join(block)


def recover_layout_fields(resume, source, *, confirmed_projects=frozenset()):
    """Recover the universal layout's extra fields from matched project blocks."""
    resume.employment_history = not confirmed_projects and bool(employment_periods(source.text or source.pdf_text))
    fields = (
        ("client", r"(?:client|customer)(?: name)?"),
        ("employer", r"(?:employer|company|organi[sz]ation)(?: name)?"),
        ("location", r"(?:project )?location"),
        ("domain", r"(?:business )?domain|industry"),
        ("environment", r"(?:project )?environment|tech(?:nology)? stack|technolog(?:y|ies)|testing approach"),
        ("project_type", r"project type"),
    )
    for index, (project, primary, native) in enumerate(zip(
        resume.projects, _project_blocks(resume.projects, source.text), _project_blocks(resume.projects, source.pdf_text)
    ), 1):
        if index in confirmed_projects:
            continue
        blocks = [block for block in (primary, native) if NUMBERED_PROJECT.match(block)] or [primary, native]
        for field, label in fields:
            values = {
                value.strip()
                for block in blocks
                for value in re.findall(rf"(?:^|\|)[ \t]*(?:{label})[ \t]*[:|][ \t]*([^|\n]+)", block, re.M | re.I)
                if value.strip()
            }
            value = getattr(project, field)
            if len(values) == 1:
                setattr(project, field, values.pop())
            elif len(values) > 1 or (value and not any(_key(value) in _key(block) for block in blocks)):
                setattr(project, field, "")
