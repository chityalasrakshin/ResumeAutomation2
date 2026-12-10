"""Recover fields used by the universal Word layout from matched engagements."""

import re

from .overviews import NUMBERED_PROJECT, PROJECT_LABEL, SECTION_END
from .presentation import DATE_RANGE, display_duration
from .section_evidence import dated_role, employment_periods


def _key(value):
    return " ".join(value.casefold().split())


def _words(value):
    return " ".join(re.findall(r"[^\W_]+", value.casefold()))


def _title(value):
    heading = NUMBERED_PROJECT.match(value) or PROJECT_LABEL.match(value)
    return _words(heading[1] if heading else value)


def _period(value):
    return _words(display_duration(value) or value)


def _matches_numbered_client(project, entry):
    title = _title(project.project_title) if not project.descriptive_title else ""
    if title and title == _title(entry.project_title):
        return True
    # The gateway can join a client with its slash qualifier or module label.
    client = _words(entry.client)
    for name in (project.client, project.organization_name):
        name = _words(re.split(r"[/|]", name, maxsplit=1)[0])
        if name and name == client:
            return True
    if (project.duration and _period(project.duration) == _period(entry.duration)
            and _words(entry.employer) in {_words(project.employer), _words(project.organization_name)}
            and entry.employer):
        return True
    return _shares_responsibilities(project, entry)


def _shares_responsibilities(project, entry):
    duties = {_words(duty) for duty in entry.responsibilities}
    return any(duty and duty in duties for duty in map(_words, project.responsibilities))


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


def _layout_blocks(projects, lines):
    """Bind labelled projects and dated roles before considering incidental mentions."""
    titles = {}
    roles = {}
    parents = {}
    parent = ""
    for i, line in enumerate(lines):
        title = NUMBERED_PROJECT.match(line) or PROJECT_LABEL.match(line)
        if title:
            titles[i] = _key(title[1])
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
            parent = line if any(
                _key(line.partition("|")[0]) == _key(name)
                for project in projects for name in (project.employer, project.organization_name) if name
            ) else ""

    # Client, employer, location and role are often printed directly above the
    # title. Include only header lines that match those fields in their entirety.
    starts = {}
    for i, title in titles.items():
        start = i
        for project in projects:
            if _key(project.project_title) != title:
                continue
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
    boundaries = sorted({*starts.values(), *roles, len(lines),
                         *(i for i, line in enumerate(lines) if SECTION_END.fullmatch(line)
                           or line in parents.values())})

    def block(i):
        start = starts.get(i, i)
        end = next(b for b in boundaries if b > start)
        return "\n".join(lines[start:end])

    for project in projects:
        title = _key(project.project_title)
        hits = [i for i, name in titles.items() if name == title]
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


def _project_blocks(projects, text):
    """Locate engagements independently in each reading, even when output is reordered."""
    lines = [line.replace("**", "").strip().strip("#| ") for line in text.splitlines() if line.strip()]
    numbered = {i: match[1] for i, line in enumerate(lines) if (match := NUMBERED_PROJECT.match(line))}
    starts = []
    for project in projects:
        named = [i for i, title in numbered.items() if title.casefold() == project.project_title.casefold()]
        if len(named) == 1:
            starts.append(named[0])
            continue
        hits = []
        for anchor in (project.organization_name, project.project_title):
            if not anchor.strip():
                continue
            pattern = re.compile(r"(?<!\w)" + re.escape(anchor.strip()) + r"(?!\w)", re.I)
            exact = [i for i, line in enumerate(lines) if line.casefold() == anchor.strip().casefold()]
            matches = exact or [i for i, line in enumerate(lines) if pattern.search(line)]
            if len(matches) == 1:
                hits.extend(matches)
        start = min(hits) if hits else None
        if start and project.role and lines[start - 1].casefold().startswith(project.role.casefold()):
            start -= 1
        starts.append(start)
    for start, layout in zip(starts, _layout_blocks(projects, lines)):
        if layout is not None:
            yield layout
            continue
        if start is None or starts.count(start) > 1:
            yield ""
            continue
        end = min((n for n in (*starts, *numbered) if n is not None and n > start), default=len(lines))
        block = []
        for line in lines[start:end]:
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
