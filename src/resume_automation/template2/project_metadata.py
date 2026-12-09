"""Match engagements across readings and recover their dates, organizations, and overviews."""

import re

from .overviews import (
    NUMBERED_PROJECT,
    PROJECT_LABEL,
    RESPONSIBILITIES,
    SECTION_END,
    Section,
    match_sections,
    sections,
)
from .presentation import DATE_RANGE, display_duration
from .section_evidence import dated_role


def _key(value):
    return " ".join(value.casefold().split())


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


def structured_header(block):
    for line in block.splitlines()[:4]:
        if NUMBERED_PROJECT.match(line) or PROJECT_LABEL.match(line):
            return True
        if ("|" in line or "\t" in line) and DATE_RANGE.search(line):
            return True
    return False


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


def project_blocks(projects, text):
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


def overview_evidence(block: str) -> str:
    paragraphs = []
    in_responsibilities = False
    for line in block.splitlines():
        content = line.strip("|* ")
        if re.match(r"^(?:projects?\s+)?(?:overview|summary|description)\b", content, re.I):
            in_responsibilities = False
        elif re.fullmatch(RESPONSIBILITIES, content.partition(":")[0].strip(), re.I) or re.match(
            r"^(?:responsibility|achievements)\b", content, re.I
        ):
            in_responsibilities = True
        if (
            in_responsibilities
            or re.match(r"^\s*(?:[-*•]|\d+[.)])\s+", line)
            or re.match(r"^(?:environment|tools|methods|technologies|tech stack)\s*[:|]", content, re.I)
        ):
            paragraphs.append("\n")
        else:
            paragraphs.append(" ".join(content.casefold().split()))
    return " ".join(paragraphs)


def overview_records(projects, source):
    """Prefer original Word cells, then bounded sections in Markdown and native PDF text."""
    resolved = list(match_sections(projects, source.tables))
    responsibilities = frozenset(" ".join(b.split()).casefold() for p in projects for b in p.responsibilities)
    for text in (source.text, source.pdf_text):
        if not text:
            continue
        records = sections(text, responsibilities)
        global_matches = (
            list(match_sections(projects, records)) if len(records) > 1 else [None] * len(projects)
        )
        for i, block in enumerate(project_blocks(projects, text)):
            if structured_header(block):
                local = sections(block, responsibilities)
                overviews = {row.overview for row in local if row.overview}
                if len(overviews) == 1 or not (resolved[i] and resolved[i].overview):
                    resolved[i] = Section(block, overviews.pop() if len(overviews) == 1 else "")
                continue
            if resolved[i] and resolved[i].overview:
                continue
            record = global_matches[i]
            if record is None and block:
                local = sections(block, responsibilities)
                if len(local) == 1:
                    record = local[0]
            if record and record.overview:
                resolved[i] = record
    return resolved


_TIMELINE_LABEL = re.compile(
    r"(?:(?:assignment|project)\s+)?(?:period|duration|dates)\s*[:|]", re.I
)
_TIMELINE_BOUNDARY = re.compile(
    r"(?:employer|company|organi[sz]ation)\s*[:|]|(?:education(?:al qualifications)?|certifications?|"
    r"achievements|professional experience|employment history|work experience)\s*:?$",
    re.I,
)


def project_timelines(projects, text):
    """Bind dated headings to their client entries before matching extracted projects."""
    lines = [line.replace("**", "").strip(" #*|\t") for line in text.splitlines() if line.strip()]
    headings = {}
    periods = {}
    for line_index, line in enumerate(lines):
        heading = re.sub(r"^(?:[-*•\uf000-\uf8ff]|o\s|\d+[.)])\s*", "", line, flags=re.I)
        heading = re.sub(
            r"^(?:client|customer|project)(?: name| title)?\s*[:|–—-]\s*", "", heading, flags=re.I
        )
        matches = []
        for project_index, project in enumerate(projects):
            names = (project.organization_name, project.project_title)
            if any(
                name and re.match(re.escape(name) + r"(?:$|\s*[(|:]|\s+[-–—])", heading, re.I)
                for name in names
            ):
                matches.append(project_index)
        if matches:
            headings[line_index] = matches
        date_match = DATE_RANGE.search(line)
        if date_match and (
            _TIMELINE_LABEL.match(line)
            or DATE_RANGE.fullmatch(line)
            or (
                not line[date_match.end() :].strip(" )|")
                and len(line[: date_match.start()].split()) <= 10
                and not re.match(r"^[-•\uf000-\uf8ff]", line)
            )
        ):
            periods[line_index] = date_match[0]
        elif _TIMELINE_LABEL.fullmatch(line) and line_index + 1 < len(lines):
            if date_match := DATE_RANGE.match(lines[line_index + 1]):
                periods[line_index] = date_match[0]

    # A date on or immediately below a client heading belongs to that client.
    # Other dated headings end the current context.
    project_periods = {}
    boundaries = {line_index for line_index, line in enumerate(lines) if _TIMELINE_BOUNDARY.match(line)}
    for line_index, period in periods.items():
        if line_index and line_index - 1 in periods and _TIMELINE_LABEL.fullmatch(lines[line_index - 1]):
            continue
        heading_index = next(
            (candidate_line for candidate_line in range(line_index, -1, -1) if candidate_line in headings),
            None,
        )
        # Role and title metadata can sit between a client heading and its dates.
        # An intervening employer name or responsibility starts a different context.
        date_in_header = False
        if heading_index is not None and (
            _TIMELINE_LABEL.match(lines[line_index]) or DATE_RANGE.fullmatch(lines[line_index])
        ):
            roles = {projects[project_index].role.casefold() for project_index in headings[heading_index]}
            date_in_header = all(
                row.casefold() in roles
                or re.match(r"(?:project(?: name| title)?|title|role|position)\s*[:|]", row, re.I)
                for row in lines[heading_index + 1 : line_index]
            )
        if line_index == heading_index or date_in_header:
            project_periods[heading_index] = period
        else:
            boundaries.add(line_index)

    period_candidates = [[] for _ in projects]
    for line_index in range(len(lines)):
        if line_index not in headings:
            continue
        end = next(
            (
                candidate_line
                for candidate_line in range(line_index + 1, len(lines))
                if candidate_line in headings or candidate_line in boundaries
            ),
            len(lines),
        )
        evidence = " ".join(" ".join(lines[line_index:end]).casefold().split())
        for project_index in headings[line_index]:
            project = projects[project_index]
            score = sum(
                " ".join(duty.casefold().split()) in evidence for duty in project.responsibilities if duty
            )
            period_candidates[project_index].append(
                (score, project_periods.get(line_index))
            )
    for options in period_candidates:
        best = max((score for score, _ in options), default=0)
        best_periods = {period for score, period in options if score == best}
        yield best_periods.pop() if len(best_periods) == 1 else None


def recover_project_metadata(resume, source):
    readings = [list(project_blocks(resume.projects, text)) for text in (source.pdf_text, source.text)]
    records = overview_records(resume.projects, source)
    # A transposed Word table can retain explicit project names even when the
    # Markdown reading loses every column. Use only uniquely matched records.
    if source.tables:
        readings.append([record.text if record in source.tables else "" for record in records])
    # A title or responsibility can identify an engagement even when the
    # router replaced its organization with a generic description.
    matched_readings = [
        list(match_sections(resume.projects, reading))
        for reading in (source.tables, sections(source.text), sections(source.pdf_text))
    ]
    for project, matches in zip(resume.projects, zip(*matched_readings)):
        for label in (r"(?:client|customer)", r"organi[sz]ation"):
            names = {
                value.strip()
                for record in matches
                if record
                for value in re.findall(
                    rf"(?im)^\s*[#| ]*(?:{label})(?: name)?\s*[:|]\s*([^|\n]+)", record.text
                )
                if value.strip()
            }
            if names:
                if len(names) == 1:
                    project.organization_name = names.pop()
                break
    timelines = list(
        zip(*(project_timelines(resume.projects, text) for text in (source.pdf_text, source.text)))
    )
    for index, project in enumerate(resume.projects):
        titles, durations = set(), {}
        named_blocks = [r[index] for r in readings if NUMBERED_PROJECT.match(r[index])]
        blocks = named_blocks or [r[index] for r in readings]
        listed_titles = {name for block in blocks if (name := listed_project(block, project.project_title))}
        if len(listed_titles) == 1:
            project.project_title = listed_titles.pop()
            project.descriptive_title = False
        for block in blocks:
            header = block.splitlines()
            if not any(PROJECT_LABEL.match(line) for line in header[:3]):
                continue
            if (len(header) >= 3 and _key(header[1]) == _key(project.role) and project.location
                    and _key(header[0]).endswith(", " + _key(project.location))):
                project.employer = re.sub(r",\s*" + re.escape(project.location) + r"\s*$", "",
                                          header[0], flags=re.I).strip(" ,")
            # A project code can identify a listed client without supporting
            # a division or product qualifier supplied elsewhere in the resume.
            alias = re.match(r"^([\w]+)\s*\(", project.client)
            if (alias and _key(project.client) not in _key(block)
                    and re.match(re.escape(alias[1]) + r"\s*[-–—]", project.project_title, re.I)
                    and _key(project.client) in _key(source.text + "\n" + source.pdf_text)):
                if _key(project.organization_name) == _key(project.client):
                    project.organization_name = alias[1]
                project.client = alias[1]
        # Read each field only from a block matched to this engagement.
        for field, label in (
            ("client", r"(?:client|customer)(?: name)?"),
            ("employer", r"(?:employer|company|organi[sz]ation)(?: name)?"),
            ("role", r"(?:candidate |project )?role|position|designation"),
            ("location", r"(?:project )?location"),
            ("domain", r"(?:business )?domain|industry"),
            ("environment", r"(?:project )?environment|tech(?:nology)? stack|technolog(?:y|ies)|testing approach"),
            ("project_type", r"project type"),
        ):
            values = {
                value.strip()
                for block in blocks
                for value in re.findall(
                    rf"(?:^|\|)[ \t]*(?:{label})[ \t]*[:|][ \t]*([^|\n]+)", block, re.M | re.I
                )
                if value.strip()
            }
            if len(values) == 1:
                setattr(project, field, values.pop())
            elif named_blocks and field == "client":
                # An organization named in a project need not be its client.
                project.client = ""
        for block in blocks:
            # Recover only header metadata. Later dates can describe another assignment.
            lines = block.splitlines()
            nested = listed_project(block, project.project_title)
            for offset, line in enumerate(lines):
                if nested and "|" in line and DATE_RANGE.search(line):
                    continue
                if offset + 1 < len(lines) and re.fullmatch(r"[|:\s-]+", lines[offset + 1]):
                    continue  # Adjacent cells in a Markdown header are other labels.
                if offset and not named_blocks and re.match(r"(?:client|organization)\s*[:|]", line, re.I):
                    if not any(
                        a and a.casefold() in line.casefold()
                        for a in (project.organization_name, project.project_title)
                    ):
                        break
                if (offset and not re.search(r"[:|]", line) and not DATE_RANGE.fullmatch(line)
                        and line.casefold() not in {v.casefold() for v in
                            (project.organization_name, project.project_title, project.role)}):
                    break
                cells = [v.strip().strip("*").strip() for v in line.strip("|").split("|")]
                for j, cell in enumerate(cells):
                    label, _, value = cell.partition(":")
                    value = value.strip() or (cells[j + 1] if j + 1 < len(cells) else "")
                    if (
                        offset < 8
                        and re.fullmatch(r"(?:project(?: name| title)?|title)", label.strip(), re.I)
                        and value
                        and value.casefold()
                        not in (project.role.casefold(), project.organization_name.casefold())
                    ):
                        cleaned_title = re.sub(
                            r"(?:\s*[,|–—-]?\s*Client(?: Name)?\s*[:|].*)$", "", value, flags=re.I
                        ).strip()
                        if cleaned_title and cleaned_title.casefold() not in (
                            project.role.casefold(),
                            project.organization_name.casefold(),
                        ):
                            titles.add(cleaned_title)
                    if re.fullmatch(
                        r"(?:(?:project|assignment) )?(?:duration|period|dates)", label.strip(), re.I
                    ):
                        value = value or (lines[offset + 1] if offset + 1 < len(lines) else "")
                        matches = DATE_RANGE.finditer(value)
                        if re.fullmatch(r"(?:year\s+)?(?:19|20)\d{2}(?:\s*(?:[-–—]|to)\s*(?:(?:19|20)\d{2}|present))?"
                                        r"|(?:\d+(?:\.\d+)?\s*(?:years?|months?)\s*)+", value, re.I):
                            durations.setdefault(value.casefold(), value)
                    elif offset < 8 and (
                        DATE_RANGE.fullmatch(cell)
                        or any(
                            anchor and anchor.casefold() in cell.casefold()
                            for anchor in (project.organization_name, project.project_title, project.role)
                        )
                    ):
                        matches = DATE_RANGE.finditer(cell)
                    else:
                        continue
                    for match in matches:
                        candidate = match[0]
                        durations.setdefault(display_duration(candidate), candidate)
        description = " ".join(project.description.split())
        if records[index] and records[index].overview:
            project.description = records[index].overview
        elif named_blocks:
            project.description = ""
        elif description:
            # A layout error can turn a responsibility or an environment cell into prose.
            quote = description.casefold()
            in_block = any(quote in overview_evidence(block) for block in blocks)
            in_bullet = any(
                quote in " ".join(bullet.casefold().split()) for bullet in project.responsibilities
            )
            if not in_block or in_bullet:
                project.description = ""
        if len(titles) == 1:
            project.project_title = titles.pop()
            project.descriptive_title = False
        # Explicit project metadata takes precedence over dates from matching headings.
        if len(durations) == 1:
            project.duration = next(iter(durations.values()))
        elif durations or named_blocks or any(listed_project(b, project.project_title) for b in blocks):
            project.duration = ""
        else:
            periods = {period for period in timelines[index] if period}
            project.duration = periods.pop() if len(periods) == 1 else ""
