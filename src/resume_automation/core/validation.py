"""Ground skills and role dates in source evidence before publishing a cache entry."""

import re
from collections import defaultdict

from resume_automation.compat.table.presentation import CURRENT, DATE_RANGE, display_duration
from resume_automation.compat.universal.mapping import (
    AWARDS,
    CERTS,
    EDUCATION,
    JOBS,
    LINK,
    PROJECTS,
    SKILLS,
    SUMMARY,
)
from resume_automation.compat.universal.schema import ProjectBlock, split_skills
from resume_automation.core.cleaning import HEADINGS, clean_text, normalize_bullet, split_word_stories
from resume_automation.core.evidence.overviews import match_sections, sections
from resume_automation.core.evidence.section_evidence import (
    QUALIFICATIONS,
    private_line,
    section_boundary,
    section_heading,
    section_parts,
)
from resume_automation.core.evidence.skill_lists import (
    _NARRATIVE,
    clean_skill,
    excluded_skill,
    is_skill_heading,
    recover_skill_lists,
    skill_boundary,
    skill_columns,
    skill_rows,
    skill_section,
)
from resume_automation.core.experience import join_date_wraps, location_or_roster, role_header, work_entries
from resume_automation.core.schema import Assignment, Project

YEAR_RANGE = re.compile(r"\b((?:19|20)\d\d)\s*(?:[-–—]|to)\s*((?:19|20)\d\d|" + CURRENT + r")\b", re.I)


def key(value):
    return re.sub(r"[\s-]+", "", value.casefold().strip(" ."))


def unique(values):
    seen = set()
    result = []
    for value in values:
        lines = [line.removeprefix("- ").strip() for line in clean_text(value).splitlines()]
        value = ""
        for line in filter(None, lines):
            if line in {"[Projects]", "[Skills]", "[Qualifications]"}:
                continue
            separator = "\n" if re.match(r"\d+[.)]\s", line) else " "
            value += (separator if value else "") + line
        if value and key(value) not in seen:
            seen.add(key(value))
            result.append(value)
    return result


def grounded(values, source, issues, field):
    result = []
    for value in unique(values):
        if value.isdecimal():
            continue
        # Compare content across visual line breaks and table delimiters.
        tokens = re.findall(r"[\w+#]+", value.casefold())
        if tokens and supported(" ".join(tokens), source):
            result.append(value)
        else:
            issues.append(f"Removed unsupported {field}.")
    return result


def responsibilities(values, source, issues):
    bullets = []
    for item in grounded(values, source, issues, "responsibility"):
        if re.search(r"(?:^|\s)1[.)]\s", item) and re.search(r"\s2[.)]\s", item):
            item = re.sub(r"[ \t]+(?=\d+[.)]\s)", "\n", item)
        step = re.match(r"(\d+)[.)]\s", item)
        if step and bullets and (bullets[-1].endswith(":") or "\n1." in bullets[-1] or "\n1)" in bullets[-1]):
            bullets[-1] += "\n" + item
        else:
            bullets.append(item)
    return unique(bullets)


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


def skill_key(item):
    token = key(item)
    if re.fullmatch(r"mssqlserver(?:\d{4}(?:/\d{4})*)?", token):
        return "mssqlserver"
    return {"hpalm": "alm", "msvsloadtester": "msvsloadtest"}.get(token, token)


def verified_skills(categories, text, issues):
    # A pipe-separated bullet can wrap in the middle of a product name.
    skill_lines = []
    for line in skill_rows(text).splitlines():
        if (
            skill_lines
            and skill_lines[-1].startswith("- ")
            and "|" in skill_lines[-1]
            and ("|" in line or skill_lines[-1].endswith("|"))
            and not line.startswith("- ")
            and not dates(line)
        ):
            skill_lines[-1] += " " + line
        else:
            skill_lines.append(line)
    text = "\n".join(skill_lines)
    explicit = defaultdict(list)
    active = False
    category = ""
    columns = []
    for line in text.splitlines():
        if line.startswith("- ") and category and ":" not in line and "|" not in line:
            category = ""
        line = line.strip("- ")
        label, detail = section_parts(line)
        if skill_section(label):
            active, category, columns = True, "", []
            if not detail:
                continue
            line = detail
        elif not active or not line:
            continue
        elif dates(line) or skill_boundary(line, label):
            active, category = False, ""
            continue
        cells = line.strip("| ").split("|")
        if headers := skill_columns(line):
            columns = headers
            continue
        if columns and len(columns) == len(cells):
            for column, value in zip(columns, cells):
                explicit[column].extend(split_skills(value))
            continue
        columns = []
        if line.lower() in {"domains", "testing & quality engineering"}:
            category = line
            continue
        if line.count("|") >= 2 and ":" not in line.partition("|")[0]:
            explicit[category or "Tools"].extend(line.split("|"))
            continue
        pair = re.fullmatch(r"([^:|]{1,90})\s*[:|]\s*(.*)", line)
        if pair:
            category, line = pair[1].strip(), pair[2]
        if category and line:
            explicit[category].extend(split_skills(line))

    recovered = {}
    skill_text = "\n".join("Employment" if dates(line) else line for line in text.splitlines())
    recover_skill_lists(
        recovered,
        "\n".join(
            line for line in skill_text.replace("[Skills]", "Skills").splitlines() if line.count("|") < 2
        ),
        prepared=True,
    )
    listed = [clean_skill(v) for group in (explicit, recovered) for values in group.values() for v in values]
    listed_keys = {key(v) for v in listed}
    result = defaultdict(list)
    seen = set()
    for label, values in [*explicit.items(), *categories.items(), *recovered.items()]:
        if excluded_skill(label.strip(" :")):
            continue
        if label.casefold() == "skill sets / testing methodology":
            # This section mixes named methods with descriptions of work.
            # Recover quoted product names from usage statements independently.
            values = [
                v
                for v in values
                if len(v.split()) <= 4
                and not re.search(r"^(?:and|with|for|across)\b|[,;]|\b(?:using|within|across)\b", v, re.I)
            ]
        label = label.strip(" :")
        if label.casefold() in {"[skills]", "tools & technologies", "tools & technology"}:
            label = "Tools"
        category_heading = re.search(r"^(?:- )?" + re.escape(label) + r"\s*(?:[:|]|$)", text, re.I | re.M)
        corrupted = any(
            label.casefold().startswith(name.casefold() + " ") for name in explicit if name != label
        )
        if (
            not label
            or "|" in label
            or re.search(r"[;:]", label)
            or (len(label.split()) > 8 and not category_heading)
            or (corrupted and not category_heading)
            or any(label.casefold().endswith(" " + h) for h in HEADINGS)
            or not (
                category_heading
                or is_skill_heading(label)
                or label in recovered
                or ("insurance" in label.casefold() and supported(label, text))
                or label
                in {
                    "Languages",
                    "Testing",
                    "Skills",
                    "Cloud & DevOps",
                    "Programming Languages",
                    "Methodologies & Frameworks",
                    "Health Insurance",
                    "General Insurance",
                }
            )
        ):
            label = "Skills"
        for value in values:
            if _NARRATIVE.match(value):
                continue
            for item in (s for part in value.split("|") for s in split_skills(part)):
                item = clean_skill(" ".join(item.split()))
                if not item:
                    continue
                if item.casefold() in {"domains", "testing & quality engineering", "[skills]"}:
                    continue
                if ":" in item and item.partition(":")[0] in explicit:
                    item = item.partition(":")[2].strip()
                for column in explicit:
                    if item.startswith(column + " ") and item[len(column) + 1 :] in explicit[column]:
                        item = item[len(column) + 1 :]
                        break
                if item.isdecimal() or item.count("(") != item.count(")"):
                    continue
                if key(item) not in listed_keys and any(supported(item, v) for v in listed):
                    continue
                if _NARRATIVE.match(item) or (len(item.split()) > 10 and "(" not in item):
                    continue
                if not supported(item, text):
                    # Keep the stated base product if the model supplied unsupported qualifiers.
                    base = item.partition("(")[0].strip()
                    issues.append(f"Unsupported skill: {item}")
                    if base == item or not supported(base, text):
                        continue
                    item = base
                token = skill_key(item)
                if re.search(r"insurance", label, re.I):
                    token = key(label) + ":" + token
                if token and token not in seen:
                    seen.add(token)
                    result[label].append(item)
    return dict(result)


def dates(line):
    line = re.sub(r"\bApil\b", "Apr", line, flags=re.I)
    ranges = [display_duration(m[0]).replace(" - ", " – ") for m in DATE_RANGE.finditer(line)]
    for m in YEAR_RANGE.finditer(DATE_RANGE.sub("", line)):
        ranges.append(f"{m[1]} – {m[2] if m[2].isdigit() else 'Present'}")
    return ranges


def recover_assignments(resume, text):
    for p in resume.projects:
        # Some source inventories repeat a detailed project as a dated caption.
        if m := DATE_RANGE.search(p.title):
            if not p.title[m.end() :].strip():
                p.title = p.title[: m.start()].rstrip(" -|")
    locations = {
        key(value) for line in text.splitlines()
        if DATE_RANGE.search(line) and location_or_roster(value := DATE_RANGE.sub("", line).strip(" |"))
    }
    for brief in resume.projects[:]:
        # An extractor can also have interpreted a dated location as a job.
        if (brief.role and brief.employer and not (brief.title or brief.client or brief.sub_projects)
                and key(f"{brief.role}, {brief.employer}") in locations):
            resume.projects.remove(brief)
            continue
        if (
            brief.employer
            and not any(
                (
                    brief.title,
                    brief.client,
                    brief.role,
                    brief.responsibilities,
                    brief.sub_projects,
                    brief.description,
                )
            )
            and any(p is not brief and p.employer == brief.employer and p.role for p in resume.projects)
        ):
            resume.projects.remove(brief)
            continue
        if not any((brief.role, brief.description, brief.responsibilities, brief.sub_projects)) and any(
            p is not brief
            and p.title
            and p.title == brief.title
            and p.client == brief.client
            and (p.role or p.responsibilities)
            for p in resume.projects
        ):
            resume.projects.remove(brief)
    # Two consecutive lines may identify the actual employer/date and project name.
    # Require the extracted role on the next line before reassigning a misplaced client.
    lines = [line for line in text.splitlines() if line]
    for header, title, role in zip(lines, lines[1:], lines[2:]):
        match = DATE_RANGE.search(header)
        if not match:
            continue
        employer = header[: match.start()].strip(" |,-")
        if location_or_roster(employer):
            continue
        for p in resume.projects:
            if p.client == title and p.role == role and employer and not p.employer:
                p.employer, p.client, p.title = employer, "", title
                p.duration = match[0]
                resume.projects[:] = [
                    other
                    for other in resume.projects
                    if other is p
                    or not (other.client == employer and not other.responsibilities and other.role == role)
                ]

    claimed = set()
    for entry in work_entries(text):
        if not entry.project_title and (
            not entry.organization_name or entry.organization_name.count(",") >= 2
        ):
            continue
        # A named client project in the source may already be nested under a role.
        entries = [e for p in resume.projects for e in [p, *p.sub_projects]]
        candidates = [e for e in entries if entry.project_title and key(e.title) == key(entry.project_title)]
        if entry.project_title and entry.duration:
            # A repeated title is not sufficient to merge two dated engagements.
            candidates = [
                e for e in candidates if not e.duration or dates(e.duration) == dates(entry.duration)
                or id(e) not in claimed
            ]
            if candidates:
                match = next((e for e in candidates if dates(e.duration) == dates(entry.duration)), candidates[0])
                claimed.add(id(match))
        if not entry.project_title:
            org = key(entry.organization_name.partition(",")[0])
            candidates = [
                p for p in resume.projects
                if any(org == key(v.partition(",")[0].partition("|")[0]) for v in (p.employer, p.client))
                and (not p.role or key(p.role) == key(entry.role))
            ]
            if candidates and not any(p.title or p.sub_projects for p in candidates):
                # Match each chronological row once. An incorrect extracted
                # date alone should not create a second copy of the job.
                available = [p for p in candidates if id(p) not in claimed]
                exact = [p for p in available if dates(p.duration) == dates(entry.duration)]
                candidates = (exact or available)[:1]
                if candidates:
                    claimed.add(id(candidates[0]))
        if candidates:
            if len(candidates) == 1 and isinstance(candidates[0], Project):
                p = candidates[0]
                if not p.employer and not p.client:
                    p.employer = entry.organization_name
            continue
        if entry.role and entry.duration and not entry.project_title:
            resume.projects.append(
                Project(
                    employer=entry.organization_name,
                    role=entry.role,
                    duration=entry.duration,
                    responsibilities=entry.responsibilities,
                )
            )
            claimed.add(id(resume.projects[-1]))
        elif entry.project_title:
            resume.projects.append(
                Project(
                    client=entry.organization_name,
                    title=entry.project_title,
                    role=entry.role,
                    duration=entry.duration,
                    responsibilities=entry.responsibilities,
                )
            )
            claimed.add(id(resume.projects[-1]))


def recover_named_assignments(resume, text):
    projects = resume.projects
    parent = None
    inventory = False
    in_experience = False
    employer_achievements = False
    lines = text.splitlines()
    for index, raw in enumerate(lines):
        line = raw.removeprefix("- ").strip()
        heading = line.casefold().rstrip(":")
        if heading in {"professional experience", "experience", "work history", "employment history"}:
            in_experience = True
        elif heading in {
            "education",
            "certifications",
            "languages",
            "professional development",
            "additional information",
            "[qualifications]",
        }:
            in_experience = False
            parent = None
            continue
        owners = [
            p
            for p in projects
            if p.employer and not raw.startswith("- ") and line.casefold().startswith(p.employer.casefold())
        ]
        if owners:
            parent = owners[0] if len(owners) == 1 else None
            inventory = False
            employer_achievements = False
            continue
        if parent is None:
            continue
        if line.casefold() in {"[projects]", "key projects"}:
            inventory = True
            employer_achievements = False
            continue
        if not raw.startswith("- "):
            inventory = False
        if in_experience and heading in {"key achievements", "achievements"}:
            employer_achievements = True
            continue
        if employer_achievements and raw.startswith("- "):
            for achievement in resume.achievements[:]:
                if key(achievement).startswith(key(line)):
                    parent.responsibilities = unique([*parent.responsibilities, achievement])
                    resume.achievements.remove(achievement)
            continue
        dated = re.fullmatch(r"([^:()]+) \(([^()]+)\)(?::\s*(.+))?", line)
        records = []
        if dated and DATE_RANGE.fullmatch(dated[2]):
            desc = dated[3] or ""
            if not desc and index + 1 < len(lines) and lines[index + 1].startswith("- "):
                desc = lines[index + 1][2:]
            # Some replies turn each clause of the overview into a title.
            parent.sub_projects = [
                child
                for child in parent.sub_projects
                if child.description
                or child.responsibilities
                or child.client
                or ":" not in child.title
                or not supported(child.title, desc)
            ]
            records.append((dated[1], dated[2], desc))
        elif inventory and ":" in line:
            for part in re.split(r"(?<=\.)\s+(?=[\w.& -]+ \([^()\d]+\):)", line):
                title, _, desc = part.partition(":")
                records.append((title, "", desc.strip()))
        for title, duration, desc in records:
            child = next(
                (
                    e
                    for e in parent.sub_projects
                    if e.title in (title, title + " (" + duration + ")")
                    or e.title.startswith(title + ": ")
                    or e.client == title
                    or (e.title and title.startswith(e.title + " (") and not e.title.endswith(")"))
                ),
                None,
            )
            if child is None:
                child = Assignment(title=title)
                parent.sub_projects.append(child)
            child.title = title
            child.duration = duration or child.duration
            child.description = desc or child.description
            if parent.description in (line, desc):
                parent.description = ""
            parent.responsibilities = [
                v for v in parent.responsibilities if v not in (line, desc, title + ": " + desc)
            ]


def recover_descriptions(resume, text, tables, issues):
    entries = [e for p in resume.projects for e in [p, *p.sub_projects]]
    identities = [
        ProjectBlock(
            project_title=e.title,
            organization_name=e.client or getattr(e, "employer", ""),
            role=e.role,
            duration=e.duration,
            description=e.description,
            responsibilities=e.responsibilities,
        )
        for e in entries
    ]
    passages = sections(text)
    for records in (passages, tables):
        records = [r for r in records if r.overview]
        for entry, match in zip(entries, match_sections(identities, records)):
            if match:
                entry.description = match.overview
    # A project inventory can place an unlabeled overview after the last
    # metadata field and immediately before its responsibilities heading.
    for match in re.finditer(
        r"^Project \d+:\s*(?P<header>[^\n]+)\n(?P<body>.*?)(?=^Project \d+:|\Z)",
        text,
        re.I | re.M | re.S,
    ):
        overview = re.search(
            r"^Team size\s*:[^\n]*\n(.+?)^Responsibilities\s*:",
            match["body"],
            re.M | re.I | re.S,
        )
        if overview:
            for entry in entries:
                if entry.title and supported(entry.title, match["header"]):
                    entry.description = " ".join(overview[1].split())
    known = {key(e.description) for e in entries}
    for record in [*tables, *passages]:
        if record.overview and not any(key(record.overview) in value for value in known):
            resume.additional_info.append(record.overview)
            known.add(key(record.overview))
            issues.append("Review the assignment of an unattributed project description.")


def recover_role_fields(projects, text):
    """Recover explicit metadata and complete duty lists inside named assignments."""
    entries = [e for p in projects for e in [p, *p.sub_projects]]
    current = None
    reading_duties = False
    named = False
    duties = []

    def flush():
        if current is not None and duties:
            current.responsibilities = unique([*current.responsibilities, *duties])
        duties.clear()

    for raw in text.splitlines():
        line = raw.removeprefix("- ").strip()
        if not line:
            continue
        label, sep, value = (
            re.split(r"([:|])", line, maxsplit=1) if re.search("[:|]", line) else (line, "", "")
        )
        label, value = label.strip().lower(), value.strip(" |")
        if sep and re.fullmatch(
            r"client(?: name)?|employer|organi[sz]ation|name of the project|project(?: name| title|\s*#?\d+)?", label
        ):
            flush()
            reading_duties = False
            if "project" in label:
                matches = [e for e in entries if supported(e.title, value)]
                exact = [e for e in matches if key(e.title) == key(value)]
                matches = exact or matches
                current = matches[0] if len(matches) == 1 else None
                named = current is not None
                continue
            field = "client" if label.startswith("client") else "employer"
            if named and current is not None:
                if not hasattr(current, field):
                    continue  # Employer belongs to the parent of this assignment.
                if not getattr(current, field):
                    setattr(current, field, value)
                    continue
                if supported(getattr(current, field), value):
                    continue
            matches = [
                e for e in entries if supported(e.client, value) or supported(getattr(e, "employer", ""), value)
            ]
            current = matches[0] if len(matches) == 1 else None
            named = current is not None
        elif sep and label in {"role", "position", "designation"} and current is not None:
            flush()
            reading_duties = False
            if not current.role:
                current.role = value
        elif re.fullmatch(
            r"(?:(?:my|key|project|roles (?:&|and)) )?(?:responsibilities|duties|contributions|deliverables)",
            label,
        ):
            flush()
            reading_duties = True
            named = False
        elif (
            sep
            or dates(line)
            or re.fullmatch(
                r"education|certifications|skills|experience|(?:key )?achievements|\[.+\]", line, re.I
            )
        ):
            flush()
            reading_duties = False
            if not sep:
                current = None
        elif reading_duties and current is not None:
            if duties and re.match(r"\d+[.)]\s", line):
                duties[-1] += "\n" + line
            elif duties and raw == line and not duties[-1].endswith((".", "!", "?")):
                duties[-1] += " " + line
            else:
                duties.append(line)
    flush()


def group_client_assignments(projects, text):
    """Attach flat client assignments only when one dated employer block names them."""
    blocks = []
    in_history = False
    for line in text.splitlines():
        if line.casefold().strip(" #:") in {"employment history", "employment summary", "career summary"}:
            in_history = True
        elif line.casefold().strip(" #:") in {"experience", "professional experience", "work experience"}:
            in_history = False
        elif in_history and line.casefold().strip(" #:") == "projects":
            break
        header = role_header(line, True) if dates(line) else None
        if header and header.organization_name:
            blocks.append((header, []))
        elif blocks:
            blocks[-1][1].append(line)
    attached = defaultdict(list)
    for p in projects:
        if p.sub_projects or not (p.client or p.title):
            continue
        candidates = []
        for i, (header, lines) in enumerate(blocks):
            if p.employer and key(p.employer) != key(header.organization_name):
                continue
            if p.role and key(p.role) != key(header.role):
                continue
            if p.client == header.organization_name:
                continue
            if any(supported(p.title, line) or supported(p.client, line) for line in lines):
                candidates.append(i)
        if len(candidates) == 1:
            attached[candidates[0]].append(p)

    for index, children in attached.items():
        header, lines = blocks[index]
        if len(children) == 1 and not any(
            re.match(r"(?:- )?client(?: name)?\s*[:|]", line, re.I) for line in lines
        ):
            continue
        parents = [
            p
            for p in projects
            if p not in children
            and (p.employer or p.client) == header.organization_name
            and p.role == header.role
        ]
        if len(parents) > 1:
            continue
        if parents:
            parent = parents[0]
        else:
            parent = Project(employer=header.organization_name, role=header.role, duration=header.duration)
            projects.insert(projects.index(children[0]), parent)
        if parent.client == header.organization_name:
            parent.employer, parent.client = parent.client, ""
        for child in children:
            assignment = Assignment(**child.model_dump(exclude={"employer", "sub_projects"}))
            if set(dates(assignment.duration)) == set(dates(header.duration)):
                assignment.duration = ""
            parent.sub_projects.append(assignment)
            projects.remove(child)
        for line in lines:
            if any(supported(c.title, line) or supported(c.client, line) for c in children):
                break
            if line.startswith("- "):
                parent.responsibilities.append(line[2:])


def section_tokens(value):
    return " ".join(re.findall(r"[\w+#]+", value.casefold()))


def recover_sections(resume, text):
    """Collect complete entries before reconciling them with the extractor's rows."""
    fields = {
        EDUCATION: "education",
        CERTS: "certifications",
        SUMMARY: "summary",
        AWARDS: "achievements",
        "languages known": "languages",
    }
    collected = defaultdict(list)
    banner = []
    combined_rows = set()
    in_banner = True
    active = ""
    experience = False
    pending = []

    def flush():
        if pending:
            collected[active].append(" ".join(pending))
            pending.clear()

    for raw in text.splitlines():
        raw = normalize_bullet(raw)
        line = raw.removeprefix("- ").replace("**", "").strip()
        if not line and active == "summary":
            flush()
        if not line or re.fullmatch(r"[ |:-]+", line):
            continue
        label, detail = section_parts(line)
        heading = section_heading(label)
        if label.casefold() == "languages known":
            heading = "languages known"
        combined = QUALIFICATIONS.fullmatch(line.strip("| :"))
        boundary = (
            heading
            or combined
            or section_boundary(raw, label)
            or is_skill_heading(label)
            or (active not in {"education", "combined"} and dates(line))
            or re.search(r"\(clients?\s*:", line, re.I)
        )
        if in_banner:
            if (
                heading
                or combined
                or is_skill_heading(label)
                or raw.startswith("- ")
                or (not private_line(raw) and (len(line.split()) > 7 or line.endswith(".")))
            ):
                in_banner = False
            else:
                banner.append(line)
        if boundary:
            flush()
            if heading in (JOBS, PROJECTS):
                experience = True
            elif heading in (SUMMARY, EDUCATION, CERTS, SKILLS) or combined:
                experience = False
            active = fields.get(heading, "")
            if experience and heading == AWARDS:
                active = ""
            if combined:
                active = "combined"
                continue
            if not active:
                continue
            collected.setdefault(active, [])
            line = detail
        if not active or not line:
            continue
        if active == "combined":
            if line.startswith("|") and line.endswith("|") and line.count("|") >= 3:
                line = line[1:-1]
            left, sep, right = line.partition("|")
            if sep:
                if left.strip() and right.strip():
                    combined_rows.add(section_tokens(line))
                for field, cell in (("education", left), ("certifications", right)):
                    if cell.strip() and not private_line(cell):
                        collected[field].append(cell.strip())
            continue
        if raw.startswith("- ") or active not in {"summary", "achievements"}:
            flush()
        pending.append(line.strip("| "))
    flush()

    # Check the extractor's candidates before merging. A row copied into the
    # wrong field must not prevent recovery of the correctly attributed fact.
    for field in (*fields.values(), "additional_info"):
        values = getattr(resume, field)
        cleaned = []
        scoped = field in {"summary", "certifications"} and field in collected
        local = section_tokens(" ".join(collected.get(field, [])))
        for value in values:
            lines = [part for part in value.splitlines() if not private_line(part)]
            value = "\n".join(lines).strip("| ")
            token = section_tokens(value)
            if not token or token in combined_rows or (scoped and not supported(token, local)):
                continue
            cleaned.append(value)
        values[:] = cleaned

    for field, entries in collected.items():
        values = getattr(resume, field)
        claimed = (
            {section_tokens(v) for other in fields.values() if other != field for v in getattr(resume, other)}
            if field == "education"
            else set()
        )
        for value in entries:
            token = section_tokens(value)
            if not token or token in claimed or supported(token, section_tokens(" ".join(values))):
                continue
            if "|" in value and any(supported(section_tokens(v), token) for v in values):
                continue
            values.append(value)
    return ("\n".join(banner) if not in_banner else ""), "summary" in collected


def remove_repeated_highlights(projects, text):
    """A highlights list can be attached to the last employer by the extractor."""
    highlights = set()
    reading = False
    for line in text.splitlines():
        if line.casefold() in {"[projects]", "selected project highlights"}:
            reading = True
        elif reading and line.startswith("- "):
            highlights.add(key(line[2:]))
        elif line:
            reading = False
    if not highlights:
        return
    entries = [entry for project in projects for entry in (project, *project.sub_projects)]
    details = [
        value
        for entry in entries
        for value in (entry.description, *entry.responsibilities)
        if value and key(value) not in highlights
    ]
    for entry in entries:
        if key(entry.title) in highlights and supported(entry.title.rstrip("."), entry.description):
            entry.title = ""
        for duty in entry.responsibilities[:]:
            if key(duty) not in highlights:
                continue
            # Match a distinctive trailing phrase when the introduction differs.
            words = duty.rstrip(".").split()
            phrase = " ".join(words[-8:]) if len(words) >= 8 else duty.rstrip(".")
            if any(supported(phrase, detail) for detail in details):
                entry.responsibilities.remove(duty)


def verify_resume(resume, text, tables=()):
    issues = []
    text = join_date_wraps(text)
    # A wrapped client list is part of the dated role header.
    text = re.sub(r"\(clients?\s*:[^)]+\)", lambda m: " ".join(m[0].split()), text, flags=re.I)
    headers, footers, text = split_word_stories(text)
    group_client_assignments(resume.projects, text)
    excluded, has_profile = recover_sections(resume, text)
    recover_assignments(resume, text)
    recover_role_fields(resume.projects, text)
    recover_descriptions(resume, text, tables, issues)
    resume.skills = verified_skills(resume.skills, text, issues)
    resume.candidate_name = clean_text(resume.candidate_name)
    source_words = " ".join(line.strip().removeprefix("- ") for line in text.splitlines() if line.strip())
    source_tokens = " ".join(re.findall(r"[\w+#]+", source_words.casefold()))
    for field in ("summary", "certifications", "education", "achievements", "languages", "additional_info"):
        setattr(resume, field, grounded(getattr(resume, field), source_tokens, issues, field))
    identity_text = " ".join([*headers, *footers, source_words])
    if resume.candidate_name and not supported(resume.candidate_name, identity_text):
        resume.candidate_name = ""
        issues.append("Review the candidate name.")
    for field in ("email", "phone", "total_experience"):
        value = getattr(resume, field)
        if value and not supported(value, identity_text):
            setattr(resume, field, "" if field == "total_experience" else None)
            issues.append(f"Removed unsupported {field}.")
    fallback_name = headers[0] if headers else text.partition("\n")[0]
    if (
        not resume.candidate_name
        and re.fullmatch(r"[^\d:|@\[\]]{2,65}", fallback_name)
        and 1 < len(fallback_name.split()) < 6
        and not section_heading(fallback_name)
        and not re.search(r"profile|resume|summary|curriculum|skills", fallback_name, re.I)
    ):
        resume.candidate_name = fallback_name
    # Restrict header and alignment exclusions to their actual source spans.
    alignment = re.search(r"^TARGET ROLE ALIGNMENT\s*\n((?:- [^\n]*\n?)+)", text, re.M | re.I)
    if alignment:
        excluded += "\n" + alignment[0]
    resume.additional_info = [v for v in resume.additional_info if not supported(v, excluded)]
    if not has_profile:
        resume.summary = [v for v in resume.summary if not supported(v, excluded)]
    for index in range(len(resume.education) - 1, 0, -1):
        program, detail = resume.education[index - 1 : index + 1]
        if (
            "program" in program.casefold()
            and detail.endswith(".")
            and supported(program + " " + detail, source_words)
        ):
            resume.education[index - 1 : index + 1] = [program + " " + detail]
    seen_sentences = set()
    summary = []
    for paragraph in resume.summary:
        fresh = []
        for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z])", paragraph):
            if key(sentence) not in seen_sentences:
                fresh.append(sentence)
                seen_sentences.add(key(sentence))
        if fresh:
            summary.append(" ".join(fresh))
    resume.summary = summary
    organization_text = LINK.sub(" ", source_words)
    organization_text = re.sub(
        r"\b(?:[\w-]+\.)+(?:com|org|net|edu|io|co\.uk|in|au)\b\S*", " ", organization_text, flags=re.I
    )
    projects = []
    for project in resume.projects:
        for entry in [project, *project.sub_projects]:
            for field in ("employer", "client", "title", "role"):
                value = getattr(entry, field, "")
                evidence = organization_text if field in {"employer", "client"} else source_words
                if value and (not supported(value, evidence) or value.casefold() in HEADINGS):
                    setattr(entry, field, "")
            entry.responsibilities = responsibilities(entry.responsibilities, source_tokens, issues)
            entry.description = " ".join(grounded([entry.description], source_tokens, issues, "description"))
        if not (project.employer or project.client or project.title
                or any(child.title or child.client for child in project.sub_projects)
                or (project.role and (project.duration or project.description or project.responsibilities))):
            issues.append(f"Unattributed project: {project.title or project.role}")
            for entry in [project, *project.sub_projects]:
                resume.additional_info.extend(
                    unique([entry.title, entry.description, *entry.responsibilities])
                )
            continue
        project.sub_projects = [s for s in project.sub_projects if s.title or s.client]
        projects.append(project)

    resume.projects = projects
    recover_named_assignments(resume, text)
    verify_periods(projects, text, issues)
    # Separate dated initiatives can share a single, explicitly dated employer heading.
    by_employer = defaultdict(list)
    for project in projects:
        if project.employer and project.title:
            by_employer[project.employer].append(project)
    for employer, group in by_employer.items():
        roles = {p.role for p in group if p.role}
        if len(roles) != 1:
            continue
        role = next(iter(roles))
        if len(group) < 2:
            continue
        headings = [
            line
            for line in text.splitlines()
            if line.startswith(employer + " ") and DATE_RANGE.fullmatch(line[len(employer) :].strip())
        ]
        if len(headings) == 1 and all(
            any(supported(p.title, line) and dates(line) for line in text.splitlines()) for p in group
        ):
            parent = Project(employer=employer, role=role, duration=dates(headings[0])[0])
            projects.insert(projects.index(group[0]), parent)
            for project in group:
                parent.sub_projects.append(
                    Assignment(**project.model_dump(exclude={"employer", "sub_projects"}))
                )
                parent.sub_projects.extend(project.sub_projects)
                projects.remove(project)
    resume.projects = group_projects(projects)
    for project in resume.projects:
        for match in re.finditer(r"\(clients?\s*:\s*([^)]+)\)", source_words, re.I):
            clients = match[1].strip()
            context = source_words[max(0, match.start() - 120) : match.end() + 120]
            if project.employer and not supported(project.employer, context):
                continue
            listed = []
            for child in project.sub_projects:
                name = re.sub(r"^clients?\s*:\s*", "", child.title, flags=re.I)
                if supported(name or child.client, clients):
                    listed.append(child)
            if project.title.endswith(match[0]) and key(project.title.removesuffix(match[0])) == key(
                project.role
            ):
                project.title = ""
            elif not listed:
                continue
            project.client = clients
            for child in listed:
                project.responsibilities = unique(
                    [*project.responsibilities, child.description, *child.responsibilities]
                )
                project.sub_projects.remove(child)
        # Names listed together on one client line are part of the role.
        for child in project.sub_projects[:]:
            if (
                child.client
                and not child.title
                and supported(child.client, project.client)
                and not child.description
                and child.role in ("", project.role)
                and (not child.duration or dates(child.duration) == dates(project.duration))
            ):
                project.responsibilities = unique(project.responsibilities + child.responsibilities)
                project.sub_projects.remove(child)
    # Remove a copied parent duty only when the source lists it once.
    for parent in resume.projects:
        shared = {
            key(duty) for duty in parent.responsibilities
            if source_words.casefold().count(duty.casefold()) == 1
        }
        for child in parent.sub_projects:
            child.responsibilities = [duty for duty in child.responsibilities if key(duty) not in shared]
    resume.additional_info = [v for v in unique(resume.additional_info) if not private_line(v)]
    for project in resume.projects:
        for child in project.sub_projects:
            if child.title:
                child.responsibilities = [
                    duty for duty in child.responsibilities if key(duty) != key(child.title)
                ]
        project.sub_projects = [
            child
            for child in project.sub_projects
            if child.duration
            or child.description
            or child.responsibilities
            or not any(supported(child.title, duty) for duty in project.responsibilities)
        ]
        captions = [
            c
            for c in project.sub_projects
            if c.title
            and c.role in ("", project.role)
            and not any((c.client, c.duration, c.description, c.responsibilities))
        ]
        project.responsibilities = unique([*project.responsibilities, *(c.title for c in captions)])
        if key(project.client) == key(project.employer):
            project.client = ""
        for entry in [project, *project.sub_projects]:
            entry.responsibilities = [
                v
                for v in entry.responsibilities
                if not any(other != v and supported(v.rstrip("."), other) for other in entry.responsibilities)
            ]
            if any(key(entry.description) == key(v) for v in entry.responsibilities):
                entry.description = ""
        if project.sub_projects:
            for child in project.sub_projects:
                if child.client and supported(child.client, child.title):
                    child.client = ""
        project.sub_projects = [c for c in project.sub_projects if c not in captions]
    remove_repeated_highlights(resume.projects, text)
    duties = [v for p in resume.projects for e in [p, *p.sub_projects] for v in e.responsibilities]
    duty_text = " ".join(duties)
    resume.achievements = [v for v in resume.achievements if not supported(v, duty_text)]
    resume.additional_info = [
        v
        for v in resume.additional_info
        if not re.search(
            r"\b(?:linkedin|github|declaration)\s*:|\b[\w-]+\.(?:com|net|org|au)\b|"
            r"\b(?:VIC|NSW|QLD|SA|WA|TAS|ACT|NT)\s+\d{4}\b|"
            r"^(?:technical environment|tech stack|target role alignment|professional summary)(?:\s*:|$)",
            v,
            re.I,
        )
    ]
    # Keep contact details in their dedicated private fields. The public facts in
    # the cache should be identical to the facts passed on to both renderers.
    from resume_automation.compat.table.presentation import without_contacts

    public = without_contacts(resume, resume.model_dump(exclude={"email", "phone"}))
    cleaned = type(resume).model_validate(public)
    for field in public:
        setattr(resume, field, getattr(cleaned, field))
    if not any(
        (
            resume.summary,
            resume.skills,
            resume.projects,
            resume.certifications,
            resume.education,
            resume.achievements,
            resume.additional_info,
            resume.languages,
        )
    ):
        raise ValueError("No verified resume content was recognized.")
    return issues


_PERIOD_FIELD = re.compile(
    r"^(?P<field>name of the project|project(?: name| title|\s*#?\d+)?|client(?: name)?|"
    r"employer|company|organi[sz]ation|role|position|designation|location|"
    r"(?:project )?(?:duration|period|dates?))\s*[:|]\s*", re.I,
)


def _period_blocks(text, entries):
    """Collect contiguous heading fields, ending at a new identity or body text."""
    header, fields = [], set()
    detailed = False
    anchors = {key(v) for e in entries for v in (e.title, e.client, getattr(e, "employer", ""), e.role) if v}
    lines = [line.strip(" #|").replace("**", "") for line in join_date_wraps(text).splitlines() if line.strip()]
    for index, line in enumerate(lines):
        field = _PERIOD_FIELD.match(line)
        name = field["field"].casefold() if field else ""
        value = line[field.end():] if field else line
        spans = dates(value)
        if "project" in name and not re.search(r"duration|period|date", name):
            name = "project"
        if not field and not spans:
            # Plain employer, title and role headings can surround a date line.
            if line.startswith("- ") or (key(value) not in anchors and not role_header(line, True)):
                header, fields = [], set()
                if re.fullmatch(r"(?:professional |work )?experience", line, re.I):
                    detailed = True
                continue
            name = "heading"
        if name in fields and name != "heading":
            header, fields = [], set()
        if name:
            fields.add(name)
        header.append(value)
        if spans:
            # "Role | Period" can also precede "Employer | Location".
            if index + 1 < len(lines) and len(header) == 1:
                following = lines[index + 1]
                if (any(supported(e.role, line) for e in entries)
                        and not dates(following) and key(following.partition("|")[0]) in anchors):
                    header.append(following)
            yield " | ".join(header), spans, detailed
            header, fields = [], set()


def verify_periods(projects, text, issues):
    entries = [e for p in projects for e in [p, *p.sub_projects]]
    periods = defaultdict(set)
    detail_periods = defaultdict(set)
    evidence = defaultdict(list)
    for header, spans, detailed in _period_blocks(text, entries):
        scores = {}
        for i, entry in enumerate(entries):
            title = supported(entry.title, header)
            role = supported(entry.role, header)
            orgs = [a for a in (entry.client, getattr(entry, "employer", "")) if supported(a, header)]
            role_only = not (entry.title or entry.client or getattr(entry, "employer", ""))
            if not (title or orgs or (role and role_only)):
                continue
            scores[i] = (len(entry.title) if title else 0, len(orgs), int(role), max(map(len, orgs), default=0))
        if scores:
            best = max(scores.values())
            owners = tuple(i for i in scores if scores[i] == best)
            evidence[owners, bool(best[0])].append((spans, detailed))

    # A named project's own range outranks an employment roster. For repeated
    # appointments use a corroborated extracted range, then source order only
    # when the remaining blocks and assignments correspond one to one.
    for (owners, named), blocks in sorted(evidence.items(), key=lambda item: not item[0][1]):
        available = [i for i in owners if named or not periods[i]]
        if len(owners) == 1:
            if available:
                for spans, detailed in blocks:
                    periods[owners[0]].update(spans)
                    if detailed:
                        detail_periods[owners[0]].update(spans)
            continue
        remaining = []
        for spans, _ in blocks:
            matching = [i for i in available if dates(entries[i].duration) == spans]
            if len(matching) == 1:
                periods[matching[0]].update(spans)
                available.remove(matching[0])
            else:
                remaining.append(spans)
        if len(remaining) == len(available):
            for i, spans in zip(available, remaining):
                periods[i].update(spans)
    for i, entry in enumerate(entries):
        values = periods[i]
        if len(values) > 1 or (entry.duration and not values):
            label = entry.title or entry.client or getattr(entry, "employer", "") or entry.role
            periods_text = ", ".join(sorted(values)) if values else entry.duration
            issues.append(f"Unverified or conflicting duration for {label}: {periods_text}")
        if entry.duration and values and set(dates(entry.duration)).isdisjoint(values):
            issues.append(f"Corrected unsupported duration for {entry.title or entry.client or entry.role}")
        if len(values) > 1 and len(detail_periods[i]) == 1 and not any("Present" in v for v in values):
            values = detail_periods[i]
        entry.duration = next(iter(values)) if len(values) == 1 else ""


def group_projects(projects):
    grouped = {}
    for p in projects:
        identity = (key(p.employer or p.client), key(p.role), p.duration)
        if identity in grouped and p.employer and p.role:
            parent = grouped[identity]
            if (p.title, p.client) != (parent.title, parent.client):
                if not (p.title or p.client):
                    parent, p = p, parent
                    grouped[identity] = parent
                if parent.title or parent.client:
                    parent.sub_projects.insert(
                        0, Assignment(**parent.model_dump(exclude={"employer", "sub_projects"}))
                    )
                    parent.title = parent.client = parent.description = ""
                    parent.responsibilities = []
                parent.sub_projects.append(Assignment(**p.model_dump(exclude={"employer", "sub_projects"})))
            else:
                parent.responsibilities = unique(parent.responsibilities + p.responsibilities)
                parent.description = parent.description or p.description
            parent.sub_projects.extend(p.sub_projects)
        else:
            grouped[identity if p.employer and p.role else (*identity, len(grouped))] = p
    result = list(grouped.values())
    for p in result:
        children = {}
        for child in p.sub_projects:
            if child.duration and dates(child.duration) == dates(p.duration) and dates(p.duration):
                child.duration = ""
            identity = (key(child.title), key(child.client), key(child.role), key(child.duration))
            if identity in children:
                existing = children[identity]
                existing.responsibilities = unique([*existing.responsibilities, *child.responsibilities])
                existing.description = existing.description or child.description
            else:
                children[identity] = child
        p.sub_projects = list(children.values())
    return result
