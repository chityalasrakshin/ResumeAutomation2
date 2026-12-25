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
from resume_automation.core.cleaning import (
    HEADINGS,
    clean_text,
    join_ordinals,
    normalize_bullet,
    split_word_stories,
)
from resume_automation.core.evidence.overviews import match_sections, sections
from resume_automation.core.evidence.section_evidence import (
    ADMIN,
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
from resume_automation.core.settings import strict_primary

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
        if tokens and (supported(" ".join(tokens), source) or (
            field == "certifications" and len(tokens) >= 4 and "".join(tokens) in source.replace(" ", "")
        )):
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
    source_text = text
    # Honor explicit skill boundaries, including column bullets flattened by Word.
    normalized = {}
    for label, values in categories.items():
        items = []
        for value in values:
            if items and items[-1] + "\n" + value in text and re.match(r"(?:DevOps|Management)\b", value):
                items[-1] += " " + value
            elif " - " in value and (value.replace(" - ", "\n- ") in text
                                    or value.replace(" - ", " | - ") in text or "- " + value in text):
                items.extend(value.split(" - "))
            else:
                items.append(value)
        normalized[label] = items
    categories = normalized
    text = re.sub(r"(?<=\bAzure)\n(?=DevOps\b)|(?<=\bDeployment)\n(?=Management\b)", " ", text, flags=re.I)
    # Narrative competency sections precede the actual technical list in some PDFs.
    text = re.sub(
        r"^core competencies[ \t]*\n.*?(?=^technical skills[ \t]*$)",
        lambda m: "" if re.search(r"\b(?:extensive experience|proficient in|in-depth knowledge)\b", m[0], re.I)
        else m[0], text, flags=re.I | re.M | re.S,
    )
    text = re.sub(r"^(\d+\.[\dx]+,.*),\s*([A-Za-z ]+:)$", r"\1\n\2", text, flags=re.M)
    for category in categories:
        if len(category) > 4 and "," not in category:
            text = re.sub(r"^(" + re.escape(category) + r") +(?=\w)", r"\1: ", text, flags=re.M)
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
    quoted = [item for group in categories.values() for item in group if supported(item, source_text)]
    listed = [v for v in listed if sum(supported(item, v) for item in quoted) < 2 or v in quoted]
    listed_keys = {key(v) for v in listed}
    result = defaultdict(list)
    seen = set()
    for label, values in [*explicit.items(), *categories.items(), *recovered.items()]:
        if label.casefold() != "domain" and excluded_skill(label.strip(" :")):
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
            if value not in quoted and sum(supported(item, value) for item in quoted) >= 2 and "," not in value:
                continue
            if _NARRATIVE.match(value):
                continue
            for item in (s for part in value.split("|") for s in split_skills(part)):
                item = " ".join(item.split())
                version = re.fullmatch(r"\d+(?:\.\d+)+", item) and re.search(
                    r"\b[A-Za-z][\w ]+ \d+(?:\.\d+)+(?:,\s*\d+(?:\.\d+)+)*,\s*"
                    + re.escape(item) + r"\b", source_text
                )
                if not version:
                    item = clean_skill(item)
                if item.lower() in {"investigation", "triage", "prioritization", "retesting", "developers"}:
                    continue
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
    line = join_ordinals(line)
    line = re.sub(r"\bApil\b", "Apr", line, flags=re.I)
    ranges = [display_duration(m[0]).replace(" - ", " – ") for m in DATE_RANGE.finditer(line)]
    for m in YEAR_RANGE.finditer(DATE_RANGE.sub("", line)):
        ranges.append(f"{m[1]} – {m[2] if m[2].isdigit() else 'Present'}")
    return ranges


def recover_assignments(resume, text):
    for p in resume.projects:
        p.title = " ".join(p.title.split())
        # Some source inventories repeat a detailed project as a dated caption.
        if m := DATE_RANGE.search(p.title):
            if not p.title[m.end() :].strip():
                p.title = p.title[: m.start()].rstrip(" -|")
    locations = {
        key(value) for line in text.splitlines()
        if dates(line) and location_or_roster(value := YEAR_RANGE.sub("", DATE_RANGE.sub("", line)).strip(" |"))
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
    # A dated employer, a standalone caption and the exact role may be
    # split across a bare roster row and a detailed assignment. Require both.
    lines = [line for line in text.splitlines() if line]
    for header, caption, role in zip(lines, lines[1:], lines[2:]):
        match = DATE_RANGE.search(header)
        if not match or header[match.end():].strip():
            continue
        employer = header[:match.start()].strip(" |,-")
        if not employer or location_or_roster(employer):
            continue
        rows = [p for p in resume.projects if p.role == role and not supported(p.title, text)]
        bare = [p for p in rows if p.client == employer and not
                (p.employer or p.description or p.responsibilities or p.sub_projects)]
        detailed = [p for p in rows if p.client == caption and not p.employer
                    and (p.description or p.responsibilities)]
        if len(bare) == len(detailed) == 1:
            project = detailed[0]
            project.employer, project.title, project.client = employer, caption, ""
            project.duration = project.duration or match[0]
            resume.projects.remove(bare[0])

    claimed = set()
    for entry in work_entries(text):
        if not entry.project_title and (
            not entry.organization_name or entry.organization_name.count(",") >= 2
        ):
            continue
        # A named client project in the source may already be nested under a role.
        entries = [e for p in resume.projects for e in [p, *p.sub_projects]]
        candidates = [e for e in entries if entry.project_title and key(e.title) == key(entry.project_title)]
        if entry.project_title and not candidates and entry.project_title.endswith("."):
            candidates = [e for e in entries if e.title.startswith(entry.project_title + " ")
                          and (not entry.organization_name or entry.organization_name == e.client)]
        if entry.project_title and not candidates and entry.responsibilities:
            # A missing title with the same verbatim duties is a gap, not a second job.
            matching = [e for e in entries if not e.title and not getattr(e, "sub_projects", ())
                        and (not e.client or not entry.organization_name or e.client == entry.organization_name)
                        and set(e.responsibilities).intersection(entry.responsibilities)]
            if len(matching) == 1:
                matching[0].title = entry.project_title
                candidates = matching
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
                if any(org == key(v.partition(",")[0].partition("|")[0])
                       or (v and "," in entry.organization_name and entry.organization_name.startswith(v + " ")
                           and dates(p.duration) == dates(entry.duration))
                       for v in (p.employer, p.client))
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
            if not entry.responsibilities and any(p.title or p.sub_projects for p in resume.projects):
                continue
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
        if dated and DATE_RANGE.fullmatch(dated[2]) and not location_or_roster(dated[1]):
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
                if location_or_roster(title):
                    continue
                child = Assignment(title=title)
                parent.sub_projects.append(child)
            child.title = child.title or title
            child.duration = child.duration or duration
            child.description = child.description or desc
            if parent.description in (line, desc):
                parent.description = ""
            parent.responsibilities = [
                v for v in parent.responsibilities if v not in (line, desc, title + ": " + desc)
            ]


UNATTRIBUTED = "Review the assignment of an unattributed project description."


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
    # A standalone profile summary is not a project overview.
    passages = sections("\n".join(
        line for line in text.splitlines() if section_heading(section_parts(line)[0]) != SUMMARY
    ))
    for records in (passages, tables):
        records = [r for r in records if r.overview]
        for entry, match in zip(entries, match_sections(identities, records)):
            if match and not entry.description:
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
                if not entry.description and entry.title and supported(entry.title, match["header"]):
                    entry.description = " ".join(overview[1].split())
    known = {key(e.description) for e in entries}
    for record in [*tables, *passages]:
        if record.overview and not any(value and (key(record.overview) in value or value in key(record.overview)) for value in known):
            resume.additional_info.append(record.overview)
            known.add(key(record.overview))
            issues.append(UNATTRIBUTED)


def recover_role_fields(projects, text):
    """Recover explicit metadata and complete duty lists inside named assignments."""
    entries = [e for p in projects for e in [p, *p.sub_projects]]
    current = None
    reading_duties = False
    named = False
    duties = []

    def flush():
        if current is not None and duties:
            existing = section_tokens(" ".join(current.responsibilities))
            missing = [d for d in duties if not supported(section_tokens(d), existing)]
            current.responsibilities = unique([*current.responsibilities, *missing])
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
            r"title|company|client(?: name)?|employer|organi[sz]ation|name of the project|project(?: name| title|\s*#?\d+)?", label
        ):
            flush()
            reading_duties = False
            if "project" in label or label == "title":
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
                r"education|certifications|skills(?: and knowledge)?|referees|experience|(?:key )?achievements|\[.+\]", line, re.I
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
    active = None
    for line in text.splitlines():
        if line.casefold().strip(" #:") in {
            "employment history", "employment summary", "career summary", "projects",
            "experience", "professional experience", "work experience", "[projects]",
        }:
            active = None
            continue
        header = role_header(line, True) if dates(line) else None
        if header and header.organization_name:
            active = []
            blocks.append((header, active))
        elif re.match(r"client(?: name)?\s*[:|]", line, re.I) and dates(line):
            active = None
        elif active is not None:
            active.append(line)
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
            parent.sub_projects.append(assignment)
            projects.remove(child)
        for line in lines:
            if any(supported(c.title, line) or supported(c.client, line) for c in children):
                break
            if line.startswith("- "):
                parent.responsibilities.append(line[2:])


def section_tokens(value):
    return " ".join(re.findall(r"[\w+#]+", value.casefold()))


def public_evidence(text):
    """Exclude reference blocks before grounding any public field, including repairs."""
    lines = []
    private = False
    for line in text.splitlines():
        label, detail = section_parts(line)
        if ADMIN.fullmatch(label):
            private = not detail or bool(re.fullmatch(r"references?|referees?|declaration", label, re.I))
            continue
        if section_heading(label) or QUALIFICATIONS.fullmatch(label) or line.startswith("["):
            private = False
        if not private and not re.search(r"\b\d{10}\b", line):
            lines.append(line)
    return "\n".join(lines)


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
    outside = []
    pending = []

    def flush():
        if pending:
            collected[active].append(" ".join(pending))
            pending.clear()

    summary_break = False
    for raw in text.splitlines():
        raw = normalize_bullet(raw)
        line = raw.removeprefix("- ").replace("**", "").strip()
        if not line and active == "summary":
            flush()
            summary_break = bool(resume.summary and len(collected[active]) >= len(resume.summary))
        if summary_break and active == "summary" and raw.startswith("- "):
            active = ""
            summary_break = False
        if not line or re.fullmatch(r"[ |:-]+", line):
            continue
        label, detail = section_parts(line)
        heading = section_heading(label)
        if label.casefold() == "career summary" and resume.summary:
            heading = JOBS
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
            if line and not active:
                outside.append(line)
            continue
        if active != "summary":
            line = re.sub(r"^\d+[.)]\s+", "", line)
        if active == "combined":
            if line.startswith("|") and line.endswith("|") and line.count("|") >= 3:
                line = line[1:-1]
            left, sep, right = line.partition("|")
            if sep:
                if left.strip() and right.strip():
                    combined_rows.add(section_tokens(line))
                for field, cell in (("education", left), ("certifications", right)):
                    if cell.strip() and not private_line(cell):
                        cell = normalize_bullet(cell).removeprefix("- ")
                        if re.search(r"\b(?:certifi(?:ed|cate|cation)|ISTQB)\b", cell, re.I):
                            field = "certifications"
                        collected[field].append(cell)
            continue
        if raw.startswith("- ") or active not in {"summary", "achievements"}:
            flush()
        pending.append(line.strip("| "))
    flush()

    # Check the extractor's candidates before merging. A row copied into the
    # wrong field must not prevent recovery of the correctly attributed fact.
    evidence = section_tokens(text)
    for field in (*fields.values(), "additional_info"):
        values = getattr(resume, field)
        cleaned = []
        scoped = field in {"summary", "certifications"} and field in collected
        local = section_tokens(" ".join(collected.get(field, [])))
        elsewhere = section_tokens(" ".join([
            *outside, *banner, *(v for name, rows in collected.items() if name != field for v in rows)
        ]))
        for value in values:
            lines = [part for part in value.splitlines() if not private_line(part)]
            value = "\n".join(lines).strip("| ")
            token = section_tokens(value)
            if not token or token in combined_rows:
                continue
            if scoped and not supported(token, local) and supported(token, elsewhere):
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
            if (field == "summary" or "|" in value) and any(
                supported(section_tokens(v), token) and supported(section_tokens(v), evidence) for v in values
            ):
                continue
            values.append(value)
    if not resume.certifications:
        for match in re.finditer(r"\bCertified in ([^.\n]{3,140})\.", text, re.I):
            items = re.split(r",\s*(?:and )?|\s+and\s+", match[1])
            if len(items) >= 2 and all(0 < len(v.split()) <= 5 for v in items):
                resume.certifications.extend(items)
    awards = {section_tokens(v) for v in resume.achievements}
    resume.certifications = unique([
        re.sub(r"^\d+[.)]\s+", "", v) for v in resume.certifications
        if section_tokens(v) not in awards and not section_heading(v.strip(" :"))
        and not re.fullmatch(
            r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
            r"Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?|v|v?\d+(?:\.\d+)*v?)\.?", v, re.I
        )
    ])
    certs = {section_tokens(v) for v in resume.certifications}
    resume.education = [
        v for v in resume.education if section_tokens(v) not in certs and not section_heading(v.strip(" :"))
        and not re.search(r"\b(?:SSC|HSC|SSLC|HSSC|High School|Board of Intermediate|Secondary School|"
                          r"CBSE|ICSE)\b", v, re.I)
        and section_tokens(v) != "degree university year"
    ]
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
        for duty in entry.responsibilities[:]:
            if not isinstance(entry, Project):
                continue
            if key(duty) not in highlights:
                continue
            if any(supported(duty.rstrip("."), detail) for detail in details):
                entry.responsibilities.remove(duty)


def recover_experience_lists(projects, text):
    """Match repeated role/location captions to their own contiguous bullet lists."""
    captions = defaultdict(list)
    for project in projects:
        if re.fullmatch(r".{3,80} experience:\s*\(.+\)", project.title, re.I):
            captions[project.title].append(project)
    if not captions:
        return
    blocks = defaultdict(list)
    current = None
    for line in text.splitlines():
        if line in captions:
            current = []
            blocks[line].append(current)
        elif current is not None and line.startswith("- "):
            current.append(line[2:])
        elif current and line and line[0].islower() and not current[-1].endswith("."):
            current[-1] += " " + line
        elif line:
            current = None
    for title, group in captions.items():
        if len(group) != len(blocks[title]):
            continue
        for p, rows in zip(group, blocks[title]):
            if not rows:
                continue
            intro = rows[0]
            client = re.search(r"(?:for (?:initiative at )?)([^,.]{3,60}?) to establish\b", intro, re.I)
            if client and not p.client:
                p.client = client[1]
            if not p.client and p.sub_projects:
                names = [re.search(r"\bfor ([A-Z]{2,10})\.?$", child.description) for child in p.sub_projects]
                if all(names) and len({m[1] for m in names}) == 1:
                    p.client = names[0][1]
            program = re.search(r"\bon (.{3,60} Program \([A-Z]+\)) is\b", intro)
            if program:
                p.title = program[1]
                owners = {other.client for other in projects if other.client
                          and any(supported(p.title, child.description) for child in other.sub_projects)}
                if not p.client and len(owners) == 1:
                    p.client = next(iter(owners))
            elif p.role:
                p.title = ""
            if p.duration and not dates(p.duration) and supported(p.duration, intro):
                p.duration = ""
            for child in p.sub_projects:
                subject = re.search(r"\bfor ([^.,]{3,80}\([A-Z]+\)) in ", child.description)
                if subject and supported(subject[1], text):
                    child.title = subject[1]
            if p.description and key(re.sub(r"\b(\w+) \1\b", r"\1", p.description)) == key(intro):
                p.description = intro
                rows = rows[1:]
            # Replace a model copy only with the corresponding verbatim source bullet.
            for row in rows:
                matches = [i for i, duty in enumerate(p.responsibilities)
                           if key(duty) == key(row) or (len(row) > 80 and duty[:60] == row[:60])]
                if len(matches) == 1:
                    p.responsibilities[matches[0]] = row
                elif not matches:
                    p.responsibilities.append(row)


def reconcile_shared_work(projects, source):
    """Keep a single shared list with the role immediately preceding it."""
    evidence = section_tokens(source)
    owners = defaultdict(list)
    for parent in projects:
        for entry in [parent, *parent.sub_projects]:
            for duty in entry.responsibilities:
                owners[section_tokens(duty)].append((parent, entry, duty))
    for parent in projects:
        if parent.description and parent.employer and parent.role:
            peers = [p for p in projects if p.employer == parent.employer and p.description == parent.description]
            if len(peers) > 1:
                prefix = evidence.partition(section_tokens(parent.description))[0]
                if any(prefix.rfind(section_tokens(p.role)) > prefix.rfind(section_tokens(parent.role))
                       for p in peers if p.role):
                    parent.description = ""
    for token, rows in owners.items():
        if len(rows) < 2 or not token or evidence.count(token) != 1:
            continue
        prefix = evidence.partition(token)[0]

        def position(row):
            parent, entry, _ = row
            anchors = [entry.title, entry.role, entry.client]
            return max((prefix.rfind(section_tokens(v)) for v in anchors if v), default=-1)

        owner = max(rows, key=position)[1]
        for _, entry, duty in rows:
            if entry is not owner:
                entry.responsibilities.remove(duty)


def project_paths(resume):
    for index, project in enumerate(resume.projects):
        path = f"projects.{index}"
        yield path, project
        for number, child in enumerate(project.sub_projects):
            yield f"{path}.sub_projects.{number}", child


def restore_quoted_spaces(resume, text):
    """Apply only unambiguous source spacing to fused gateway words."""
    pattern = re.compile(r"\b[A-Za-z0-9-]{6,}\b")
    words = set(pattern.findall(resume.model_dump_json())) - set(pattern.findall(text))
    if not any(len(word) >= 15 for word in words):
        return
    evidence = defaultdict(set)
    for line in text.splitlines():
        tokens = re.findall(r"[A-Za-z0-9-]+|[^\sA-Za-z0-9-]", line)
        for i in range(len(tokens)):
            for size in range(2, min(10, len(tokens) - i) + 1):
                phrase = tokens[i:i + size]
                compact = "".join(phrase)
                if compact in words:
                    evidence[compact].add(" ".join(phrase))
    replacements = {k: next(iter(v)) for k, v in evidence.items() if len(v) == 1}
    if not replacements:
        return

    def spaced(value):
        if isinstance(value, str):
            return pattern.sub(lambda m: replacements.get(m[0], m[0]), value)
        if isinstance(value, list):
            return [spaced(v) for v in value]
        if isinstance(value, dict):
            return {k: spaced(v) for k, v in value.items()}
        return value

    aligned = type(resume).model_validate(spaced(resume.model_dump(exclude={"email", "phone"})))
    for field in type(resume).model_fields:
        if field not in {"email", "phone"}:
            setattr(resume, field, getattr(aligned, field))


def verify_resume(resume, text, tables=(), *, baseline=None, flags=()):
    """Ground a full extraction or recheck only edits to a verified baseline."""
    if baseline is not None:
        return verify_edits(resume, text, baseline, flags)
    issues = []
    restore_quoted_spaces(resume, text)
    text = join_date_wraps(text)
    # A wrapped client list is part of the dated role header.
    text = re.sub(r"\(clients?\s*:[^)]+\)", lambda m: " ".join(m[0].split()), text, flags=re.I)
    headers, footers, text = split_word_stories(text)
    expanded = []
    for p in resume.projects:
        if p.sub_projects and not any((p.title, p.client, p.role, p.duration, p.employer,
                                       p.description, p.responsibilities)):
            expanded.extend(Project(**child.model_dump()) for child in p.sub_projects)
        else:
            expanded.append(p)
    resume.projects = expanded
    identity_body = text
    text = public_evidence(text)
    group_client_assignments(resume.projects, text)
    excluded, has_profile = recover_sections(resume, text)
    recover_assignments(resume, text)
    recover_role_fields(resume.projects, text)
    recover_experience_lists(resume.projects, text)
    # Recover verbatim wording if a long gateway bullet omitted an article.
    quoted = {}
    for line in text.splitlines():
        if line.startswith("- ") and len(line.split()) >= 10:
            quoted.setdefault(re.sub(r"\bthe ", "", section_tokens(line)), set()).add(line[2:])
    for _, entry in project_paths(resume):
        for i, duty in enumerate(entry.responsibilities):
            matches = quoted.get(re.sub(r"\bthe ", "", section_tokens(duty)), ())
            if len(matches) == 1:
                entry.responsibilities[i] = next(iter(matches))
    recover_named_assignments(resume, text)
    recover_descriptions(resume, text, tables, issues)
    resume.skills = verified_skills(resume.skills, text, issues)
    resume.candidate_name = clean_text(resume.candidate_name)
    source_words = " ".join(line.strip().removeprefix("- ") for line in text.splitlines() if line.strip())
    source_tokens = " ".join(re.findall(r"[\w+#]+", source_words.casefold()))
    for field in ("summary", "certifications", "education", "achievements", "languages", "additional_info"):
        setattr(resume, field, grounded(getattr(resume, field), source_tokens, issues, field))
    identity_text = " ".join([*headers, *footers, identity_body])
    if resume.candidate_name and not supported(resume.candidate_name, identity_text):
        resume.candidate_name = ""
        issues.append("Review the candidate name.")
    for field in ("email", "phone", "total_experience"):
        value = getattr(resume, field)
        if value and not supported(value, identity_text):
            setattr(resume, field, "" if field == "total_experience" else None)
            issues.append(f"Removed unsupported {field}.")
    if not resume.candidate_name:
        if strict_primary():
            raise ValueError("Candidate name is missing or unsupported.")
        issues.append("Review the candidate name.")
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
    if alignment:
        resume.summary = [v for v in resume.summary if not supported(v, alignment[0])]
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


    def has_identity(entry):
        return entry.title or entry.client or (
            entry.role and (entry.duration or entry.description or entry.responsibilities)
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
        if not project.employer and not project.client and project.title:
            prefix = re.split(r"\s*[-\u2013\u2014]\s*", project.title, maxsplit=1)
            if len(prefix) == 2 and re.search(
                r"name of the project\s*[:|]\s*" + re.escape(project.title), text, re.I
            ):
                project.client = prefix[0]
        if not (project.employer or has_identity(project) or any(map(has_identity, project.sub_projects))):
            issues.append(f"Unattributed project: {project.title or project.role}")
            for entry in [project, *project.sub_projects]:
                resume.additional_info.extend(
                    unique([entry.title, entry.description, *entry.responsibilities])
                )
            continue
        project.sub_projects = list(filter(has_identity, project.sub_projects))
        projects.append(project)

    resume.projects = projects
    period_flags = verify_periods(projects, text)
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
        if len(group) < 2 or any(id(p) in period_flags for p in group):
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
    for project in projects:
        for entry in [project, *project.sub_projects]:
            if entry.client and (not entry.title or key(entry.title) == key(entry.client)):
                subject = re.match(r"([^.:|]{3,70}?) (?:is (?:an?|the)|was (?:an?|the|developed)|focused on) ",
                                   entry.description)
                if subject and subject[1].lower() not in {"this", "this project", "the project"}:
                    entry.title = subject[1]
            if entry is project:
                continue
            if (not entry.title and entry.client and entry.description and len(entry.description) <= 80
                    and re.search(re.escape(entry.client) + r"\s+[-\u2013\u2014]\s+"
                                  + re.escape(entry.description) + r"\s*$", text, re.M)):
                entry.title, entry.description = entry.description, ""
            if entry.duration == project.duration:
                entry.duration = ""
            for duty in entry.responsibilities[:]:
                meta = re.fullmatch(r"(Domain|Technologies & Tools):\s*(.+)", duty, re.I)
                if meta:
                    if meta[1].lower() == "domain" and supported(meta[2], entry.description):
                        entry.title = meta[2]
                    elif not supported(duty, entry.description):
                        entry.description = " ".join(filter(None, (entry.description, duty)))
                    entry.responsibilities.remove(duty)
    resume.projects = group_projects(projects, period_flags)
    for project in resume.projects:
        for match in re.finditer(r"\(clients?\s*:\s*([^)]+)\)", source_words, re.I):
            clients = match[1].strip()
            context = source_words[max(0, match.start() - 120) : match.end() + 120]
            if project.employer and not supported(project.employer, context):
                continue
            listed = []
            for child in project.sub_projects:
                name = re.sub(r"^clients?\s*:\s*", "", child.title, flags=re.I)
                if not (child.duration or child.description or child.responsibilities) and supported(name or child.client, clients):
                    listed.append(child)
            if project.title.endswith(match[0]) and key(project.title.removesuffix(match[0])) == key(
                project.role
            ):
                project.title = ""
            elif not listed:
                continue
            project.client = project.client or clients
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
                and not child.description and not child.responsibilities
                and child.role in ("", project.role)
                and (not child.duration or dates(child.duration) == dates(project.duration))
            ):
                project.responsibilities = unique(project.responsibilities + child.responsibilities)
                project.sub_projects.remove(child)
    reconcile_shared_work(resume.projects, source_words)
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
        if key(project.client) == key(project.employer):
            project.client = ""
        for entry in [project, *project.sub_projects]:
            if any(key(entry.description) == key(v) for v in entry.responsibilities):
                entry.description = ""
        if project.sub_projects:
            for child in project.sub_projects:
                if child.client and supported(child.client, child.title):
                    child.client = ""
    remove_repeated_highlights(resume.projects, text)
    duties = [v for p in resume.projects for e in [p, *p.sub_projects] for v in e.responsibilities]
    duty_text = " ".join(duties)
    resume.achievements = [v for v in resume.achievements if not supported(v, duty_text)]
    skills_text = section_tokens(" ".join(v for group in resume.skills.values() for v in group))
    competencies = re.search(r"^core competencies\s*$([\s\S]*?)^technical skills\s*$", text, re.I | re.M)
    resume.additional_info = [
        v
        for v in resume.additional_info
        if not supported(section_tokens(v), skills_text)
        and not (competencies and supported(section_tokens(v), section_tokens(competencies[1])))
        and not re.search(
            r"^(?:linkedin|github|experience\s*:.*years?|(?:Australian )?PR|"
            r".*\bpermanent resident.*|[\w .-]+,\s*(?:India|Australia|VIC|NSW|QLD|SA|WA|TAS|ACT|NT))$|"

            r"\b(?:linkedin|github|declaration)\s*:|\b[\w-]+\.(?:com|net|org|au)\b|"
            r"\b(?:VIC|NSW|QLD|SA|WA|TAS|ACT|NT)\s+\d{4}\b|"
            r"^(?:technical environment|tech stack|target role alignment|professional summary)(?:\s*:|$)",
            v,
            re.I,
        )
    ]
    if suspicious_items(resume, "skills"):
        issues.append("Review skills: possible heading or soft skill.")
    if suspicious_items(resume, "certifications"):
        issues.append("Review certifications: possible cross-section content.")
    if has_profile and not resume.summary:
        issues.append("Review summary: missing summary under a source heading.")
    for path, entry in project_paths(resume):
        if id(entry) in period_flags:
            issues.append(f"Review {path}.duration: {period_flags[id(entry)]}.")
        if not entry.title and (entry.description or entry.responsibilities) and (
            entry.client or not getattr(entry, "employer", "")
        ):
            issues.append(f"Review {path}.title: missing project title.")
        if not entry.description and UNATTRIBUTED in issues:
            issues.append(f"Review {path}.description: unattributed project description.")
    finish_verification(resume)
    return list(dict.fromkeys(issues))


def finish_verification(resume):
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


_PERIOD_FIELD = re.compile(
    r"^(?P<field>name of the project|project(?: name| title|\s*#?\d+)?|client(?: name)?|"
    r"employer|company|organi[sz]ation|role|position|designation|location|"
    r"(?:project )?(?:duration|period|dates?))\s*[:|]\s*", re.I,
)


def _period_blocks(text, entries):
    """Collect contiguous heading fields, ending at a new identity or body text."""
    header, fields = [], set()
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
            composite = re.search(r"(?:^|[,|])\s*(?:client|project)\s*:", line, re.I) or (
                re.search(r"\s[-\u2013\u2014]\s", line) and len(line) <= 120
                and any(supported(e.role, line) for e in entries)
            )
            if line.startswith("- ") or not (key(value) in anchors or composite or role_header(line, True)):
                header, fields = [], set()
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
            # In column-major PDF tables the first value after the label column
            # is the client. Keep it paired with this dated employer block only.
            following = lines[index + 1:index + 18]
            labels = [v.casefold().rstrip(":") for v in following]
            if "client" in labels and "key result areas" in labels:
                start = labels.index("client")
                end = labels.index("key result areas")
                if start < end < len(labels) - 1 and not any(dates(v) for v in following[:end]):
                    client = following[end + 1]
                    if any(isinstance(e, Project) and e.client == client and supported(e.employer, line)
                           for e in entries):
                        header.append("Client: " + client)
            yield " | ".join(header), spans
            header, fields = [], set()


def verify_periods(projects, text, *, repaired=()):
    entries = [e for p in projects for e in [p, *p.sub_projects]]
    periods = defaultdict(set)
    named_periods = set()
    ambiguous = set()
    all_dates = set(dates(text))
    attributed = set()
    evidence = defaultdict(list)
    for header, spans in _period_blocks(text, entries):
        scores = {}
        for i, entry in enumerate(entries):
            title = supported(entry.title, header)
            role = supported(entry.role, header)
            orgs = [a for a in (entry.client, getattr(entry, "employer", "")) if supported(a, header)]
            role_only = not (entry.title or entry.client or getattr(entry, "employer", ""))
            if not (title or orgs or (role and role_only)):
                continue
            explicit_client = entry.client and header.endswith(" | Client: " + entry.client)
            scores[i] = (2 if explicit_client else int(title), len(orgs), int(role), max(map(len, orgs), default=0))
        if scores:
            attributed.update(spans)
            best = max(scores.values())
            owners = tuple(i for i in scores if scores[i] == best)
            if best[0] == 1:
                # Prefer a full title over a substring, never the longer of two unrelated titles.
                owners = tuple(i for i in owners if not any(
                    len(entries[j].title) > len(entries[i].title)
                    and supported(entries[i].title, entries[j].title) for j in owners
                ))
            evidence[owners, best[0] == 1].append(spans)

    # Only a named heading can contradict a project's explicit dates.
    # A shared employer row alone cannot assign dates to individual projects.
    for (owners, named), blocks in sorted(evidence.items(), key=lambda item: not item[0][1]):
        available = [i for i in owners if named or not periods[i] or i in ambiguous]
        values = {span for spans in blocks for span in spans}
        if named:
            named_periods.update(available)
        if len(owners) == 1:
            if available:
                periods[available[0]].update(values)
            continue
        if not named and all(not entries[i].title for i in available) and len(blocks) == len(available):
            # Repeated jobs without titles can fill empty slots in source order.
            remaining = list(blocks)
            for i in available:
                parsed = dates(entries[i].duration)
                if parsed in remaining:
                    periods[i].update(parsed)
                    remaining.remove(parsed)
            for i, spans in zip([i for i in available if not periods[i]], remaining):
                periods[i].update(spans)
            continue
        for i in available:
            periods[i].update(values)
            ambiguous.add(i)

    flags = {}
    for i, entry in enumerate(entries):
        values = periods[i]
        supplied = entry.duration
        parsed = dates(supplied)
        actual = parsed[0] if len(parsed) == 1 and parsed[0] in all_dates else ""
        if supplied and not parsed and supported(supplied, text):
            actual = supplied
        if id(entry) in repaired:
            if not actual or (i in named_periods and actual not in values) or (
                actual in attributed and actual not in values and i not in ambiguous
            ):
                raise ValueError("Repair conflicts with dated source evidence.")
            continue
        if repaired:
            continue
        conflict = len(values) > 1 or i in ambiguous
        if conflict or (supplied and not values):
            flags[id(entry)] = "Unverified or conflicting duration"
        if supplied and values and actual not in values:
            flags[id(entry)] = "Unverified or conflicting duration"
        if not values and actual in attributed and not isinstance(entry, Project):
            actual = ""
        if actual and (not values or actual in values or i not in named_periods):
            entry.duration = actual
        elif len(values) == 1 and not conflict:
            entry.duration = next(iter(values))
        else:
            entry.duration = ""
    return flags


def group_projects(projects, period_flags):
    grouped = {}
    for p in projects:
        identity = (key(p.employer or p.client), key(p.role), p.duration)
        if id(p) in period_flags:
            grouped[(*identity, len(grouped))] = p
        elif identity in grouped and p.employer and p.role:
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
            identity = (key(child.title), key(child.client), key(child.role), key(child.duration))
            if id(child) in period_flags or not (child.title or child.client):
                children[(*identity, len(children))] = child
            elif identity in children:
                existing = children[identity]
                existing.responsibilities = unique([*existing.responsibilities, *child.responsibilities])
                existing.description = existing.description or child.description
            else:
                children[identity] = child
        p.sub_projects = list(children.values())
    return result


def suspicious_items(resume, field):
    skills = {v for items in resume.skills.values() for v in items}
    if field == "skills":
        return {v for v in skills if section_heading(v) or excluded_skill(v)
                or re.search(r"\b(?:soft skills?|communication|collaboration|teamwork|leadership)\b", v, re.I)}
    other = skills.union(resume.education, resume.achievements, resume.summary)
    return {v for v in resume.certifications if v in other or section_heading(v)
            or excluded_skill(v) or re.match(r"(?:bachelor|master|degree|experience)\b", v, re.I)}


def repair_targets(resume, issues):
    """Resolve review paths against the final, grouped resume. Never traverse model-supplied paths."""
    flagged = {issue.partition(":")[0].removeprefix("Review ") for issue in issues if issue.startswith("Review ")}
    targets = {name: (resume, name) for name in ("summary", "skills", "certifications") if name in flagged}
    for path, entry in project_paths(resume):
        for field in ("duration", "title", "description"):
            if f"{path}.{field}" in flagged:
                targets[f"{path}.{field}"] = (entry, field)
    return targets


def verify_edits(resume, text, baseline, flags):
    """Re-ground the entire delta atomically. Running recovery again could undo deliberate removals."""
    expected = baseline.model_copy(deep=True)
    originals = repair_targets(expected, flags)
    proposed = repair_targets(resume, flags)
    _, _, body = split_word_stories(join_date_wraps(text))
    body = public_evidence(body)
    tokens = section_tokens(body)
    resolved = set()
    repaired_dates = set()
    for target, (original, field) in originals.items():
        value = getattr(proposed[target][0], field)
        old = getattr(original, field)
        if value == old:
            continue
        if field == "duration":
            if not (DATE_RANGE.fullmatch(value) or YEAR_RANGE.fullmatch(value)):
                raise ValueError("Invalid repair period.")
            period, = dates(value)
            repaired_dates.add(id(proposed[target][0]))
            value = period
            setattr(proposed[target][0], field, period)
        elif field == "skills":
            if any(not set(items) <= set(old.get(k, [])) for k, items in value.items()):
                raise ValueError("Unexpected skill addition.")
        elif field == "certifications":
            if not set(value) <= set(old):
                raise ValueError("Unexpected certification addition.")
        else:
            if field == "title" and (
                len(value) > 120 or re.search(r"[.!?]\s+[A-Z]", value)
                or key(value) == key(original.description)
                or not re.search(r"(?<!\w)" + r"\s+".join(map(re.escape, value.split())) + r"(?!\w)", body, re.I)
            ):
                raise ValueError("Invalid project title.")
            rows = value if field == "summary" else [value]
            if not rows or any(private_line(v) or section_heading(v) for v in rows):
                raise ValueError("Invalid repaired content.")
            if grounded(rows, tokens, [], field) != rows or any(not supported(section_tokens(v), tokens) for v in rows):
                raise ValueError("Unsupported repaired content.")
        setattr(original, field, value)
        resolved.add("Review " + target)
    if repaired_dates:
        verify_periods(resume.projects, body, repaired=repaired_dates)
    if expected != resume:
        raise ValueError("Repair modified unflagged facts.")
    descriptions = {entry.description for path, entry in project_paths(resume)
                    if f"Review {path}.description" in resolved}
    if descriptions:
        resume.additional_info = [v for v in resume.additional_info if v not in descriptions]
        overviews = {r.overview for r in sections(body) if r.overview}
        if overviews and overviews <= {e.description for _, e in project_paths(resume)}:
            resolved.add(UNATTRIBUTED)
            resolved.update(issue.partition(":")[0] for issue in flags if ".description:" in issue)
    finish_verification(resume)
    for field in ("skills", "certifications"):
        if suspicious_items(resume, field):
            resolved.discard("Review " + field)
    return [issue for issue in flags if issue.partition(":")[0] not in resolved]
