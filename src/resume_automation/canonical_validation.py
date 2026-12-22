"""Ground skills and role dates in source evidence before publishing a cache entry."""

import re
from collections import defaultdict

from .canonical import HEADINGS, Assignment, Project, clean_text
from .experience import role_header, work_entries
from .template2.evidence.overviews import match_sections, sections
from .template2.evidence.skill_lists import is_skill_heading, recover_skill_lists
from .template2.presentation import DATE_RANGE, display_duration
from .template2.schema import ProjectBlock, split_skills

YEAR_RANGE = re.compile(r"\b((?:19|20)\d\d)\s*(?:[-–—]|to)\s*((?:19|20)\d\d|present|till date)\b", re.I)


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
    return bool(value and re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", text, re.I))


def skill_key(item):
    token = key(item)
    if re.fullmatch(r"mssqlserver(?:\d{4}(?:/\d{4})*)?", token):
        return "mssqlserver"
    return {"hpalm": "alm", "msvsloadtester": "msvsloadtest"}.get(token, token)


def verified_skills(categories, text, issues):
    explicit = defaultdict(list)
    active = False
    category = ""
    for line in text.splitlines():
        line = line.strip("- ")
        if re.fullmatch(
            r"\[Skills\]|(?:technical|key|core|professional) skills|skills", line.rstrip(":"), re.I
        ):
            active, category = True, ""
            continue
        if not active or not line:
            continue
        if dates(line) or re.search(
            r"^(?:client\b|role\b|\[|(?:work |professional )?experience\b|employ(?:ment|er)\b|projects?\b|"
            r"summary\b|education\b|certifications?\b|achievements?\b|languages known\b)",
            line,
            re.I,
        ):
            active = False
            continue
        pair = re.fullmatch(r"([^:|]{1,60})\s*[:|]\s*(.*)", line)
        if pair:
            category, line = pair[1].strip(), pair[2]
        if category and line:
            explicit[category].extend(split_skills(line))

    recovered = {}
    skill_text = "\n".join("Employment" if dates(line) else line for line in text.splitlines())
    recover_skill_lists(recovered, skill_text.replace("[Skills]", "Skills"))
    result = defaultdict(list)
    seen = set()
    for label, values in [*explicit.items(), *categories.items(), *recovered.items()]:
        label = label.strip(" :")
        category_heading = re.search(r"^(?:- )?" + re.escape(label) + r"\s*(?:[:|]|$)", text, re.I | re.M)
        corrupted = any(
            label.casefold().startswith(name.casefold() + " ") for name in explicit if name != label
        )
        if (
            not label
            or corrupted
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
            for item in split_skills(value):
                item = item.strip(" .") if not item.startswith(".") else item.strip()
                if not supported(item, text):
                    # Keep the stated base product if the model supplied unsupported qualifiers.
                    base = item.partition("(")[0].strip()
                    issues.append(f"Unsupported skill: {item}")
                    if base == item or not supported(base, text):
                        continue
                    item = base
                token = skill_key(item)
                if re.search(r"insurance|domain", label, re.I):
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
    for brief in resume.projects[:]:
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

    for entry in work_entries(text):
        if not entry.organization_name:
            continue
        # A named client project in the source may already be nested under a role.
        entries = [e for p in resume.projects for e in [p, *p.sub_projects]]
        candidates = [e for e in entries if entry.project_title and key(e.title) == key(entry.project_title)]
        if not candidates:
            candidates = [
                p for p in resume.projects if key(entry.organization_name) in {key(p.employer), key(p.client)}
            ]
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
        elif entry.project_title:
            # A newly recovered named assignment belongs to its role if the employer
            # is explicit. Unknown links are kept as separate sourced assignments.
            title = entry.project_title
            period = DATE_RANGE.search(title)
            if period:
                title = title[: period.start()].rstrip(" -|")
            if not any(p.title and supported(p.title, entry.project_title) for p in entries):
                resume.projects.append(
                    Project(
                        client=entry.organization_name,
                        title=title,
                        role=entry.role,
                        duration=entry.duration,
                        responsibilities=entry.responsibilities,
                    )
                )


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
    for records in (tables, sections(text)):
        records = [r for r in records if r.overview]
        for entry, match in zip(entries, match_sections(identities, records)):
            if match:
                entry.description = match.overview
    known = {key(e.description) for e in entries}
    for record in [*tables, *sections(text)]:
        if record.overview and key(record.overview) not in known:
            resume.additional_info.append(record.overview)
            known.add(key(record.overview))
            issues.append("Review the assignment of an unattributed project description.")


def recover_role_fields(projects, text):
    """Recover explicit metadata and complete duty lists inside named assignments."""
    entries = [e for p in projects for e in [p, *p.sub_projects]]
    current = None
    reading_duties = False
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
        label, value = label.strip().lower(), value.strip()
        if sep and re.fullmatch(
            r"client(?: name)?|employer|organi[sz]ation|project(?: name| title| \d+)?", label
        ):
            flush()
            reading_duties = False
            matches = [
                e
                for e in entries
                if any(a and supported(a, value) for a in (e.title, e.client, getattr(e, "employer", "")))
            ]
            if len(matches) == 1:
                current = matches[0]
            elif (
                label in {"employer", "organisation", "organization"}
                and isinstance(current, Project)
                and not current.employer
            ):
                current.employer = value
            elif label.startswith("client") and current is not None and not current.client:
                current.client = value
            else:
                current = None
        elif re.fullmatch(
            r"(?:(?:my|key|project|roles (?:&|and)) )?(?:responsibilities|duties|contributions|deliverables)",
            label,
        ):
            flush()
            reading_duties = True
        elif (
            sep
            or dates(line)
            or re.fullmatch(r"education|certifications|skills|experience|achievements|\[.+\]", line, re.I)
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
    for line in text.splitlines():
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


def recover_sections(resume, text):
    labels = {
        "education": "education",
        "academic qualifications": "education",
        "certifications": "certifications",
        "professional summary": "summary",
        "profile summary": "summary",
        "summary": "summary",
        "achievements": "achievements",
        "key achievements": "achievements",
        "languages known": "languages",
    }
    active = ""
    for line in text.splitlines():
        heading = line.strip(" #:").casefold()
        if heading in labels:
            active = labels[heading]
        elif line and (
            line.startswith("[")
            or re.match(
                r"^(?:technical skills|skills|projects?|client|employer|role|duration|experience|employment|responsibilities|additional information)\b",
                line,
                re.I,
            )
        ):
            active = ""
        elif active and line:
            value = line.removeprefix("- ").strip()
            values = getattr(resume, active)
            claimed = [v for field in set(labels.values()) if field != active for v in getattr(resume, field)]
            if key(value) not in {key(v) for v in claimed} and not any(
                key(value) in key(existing) for existing in values
            ):
                values.append(value)


def verify_resume(resume, text, tables=()):
    issues = []
    group_client_assignments(resume.projects, text)
    recover_role_fields(resume.projects, text)
    recover_sections(resume, text)
    recover_assignments(resume, text)
    recover_descriptions(resume, text, tables, issues)
    resume.skills = verified_skills(resume.skills, text, issues)
    resume.candidate_name = clean_text(resume.candidate_name)
    source_words = " ".join(line.strip().removeprefix("- ") for line in text.splitlines() if line.strip())
    source_tokens = " ".join(re.findall(r"[\w+#]+", source_words.casefold()))
    for field in ("summary", "certifications", "education", "achievements", "languages", "additional_info"):
        setattr(resume, field, grounded(getattr(resume, field), source_tokens, issues, field))
    if resume.candidate_name and not supported(resume.candidate_name, source_words):
        resume.candidate_name = ""
        issues.append("Review the candidate name.")
    for field in ("email", "phone", "total_experience"):
        value = getattr(resume, field)
        if value and not supported(value, source_words):
            setattr(resume, field, "" if field == "total_experience" else None)
            issues.append(f"Removed unsupported {field}.")
    fallback_name = text.splitlines()[0] if text else ""
    if (
        not resume.candidate_name
        and re.fullmatch(r"[^\d:|@\[\]]{2,65}", fallback_name)
        and 1 < len(fallback_name.split()) < 6
        and not re.search(r"profile|resume|summary|curriculum|skills", fallback_name, re.I)
    ):
        resume.candidate_name = fallback_name
    projects = []
    for project in resume.projects:
        for entry in [project, *project.sub_projects]:
            for field in ("employer", "client", "title", "role"):
                value = getattr(entry, field, "")
                if value and (not supported(value, source_words) or value.casefold() in HEADINGS):
                    setattr(entry, field, "")
            entry.responsibilities = responsibilities(entry.responsibilities, source_tokens, issues)
            entry.description = " ".join(grounded([entry.description], source_tokens, issues, "description"))
        if not (project.employer or project.client):
            issues.append(f"Unattributed project: {project.title or project.role}")
            for entry in [project, *project.sub_projects]:
                resume.additional_info.extend(
                    unique([entry.title, entry.description, *entry.responsibilities])
                )
            continue
        project.sub_projects = [s for s in project.sub_projects if s.title or s.client]
        projects.append(project)

    resume.projects = group_projects(projects)
    verify_periods(resume.projects, text, issues)
    resume.additional_info = unique(resume.additional_info)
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


def verify_periods(projects, text, issues):
    # Associate a range only inside its named block. Competing or ambiguous headings
    # reset ownership, so a duration cannot flow forward into another assignment.
    entries = [e for p in projects for e in [p, *p.sub_projects]]
    periods = defaultdict(set)
    detail_periods = defaultdict(set)
    detailed = False
    owner = None
    for line in text.splitlines():
        if not line:
            continue
        if re.fullmatch(r"(?:professional |work )?experience", line, re.I):
            detailed = True
        matches = []
        for i, entry in enumerate(entries):
            anchors = [entry.title, entry.client, getattr(entry, "employer", "")]
            hits = [len(a) for a in anchors if supported(a, line)]
            if hits:
                matches.append((len(hits) + int(supported(entry.role, line)), max(hits), i))
        if matches:
            matches.sort(reverse=True)
            owner = matches[0][-1] if len(matches) == 1 or matches[0][:2] != matches[1][:2] else None
        elif (
            re.match(r"(?:project(?: \d+)?|employer|client|company|organi[sz]ation)\s*[:|]", line, re.I)
            or re.fullmatch(r"employment summary|experience|education|responsibilities:?", line, re.I)
            or (
                not re.search(
                    r"^(?:duration|period|dates?|role|position|location|designation)\s*[:|]", line, re.I
                )
                and not (owner is not None and key(line) == key(entries[owner].role))
                and not dates(line)
            )
        ):
            owner = None
        if owner is not None and (
            matches
            or re.match(r"(?:duration|period|dates?)\s*[:|]", line, re.I)
            or DATE_RANGE.fullmatch(line)
            or YEAR_RANGE.fullmatch(line)
        ):
            periods[owner].update(dates(line))
            if detailed:
                detail_periods[owner].update(dates(line))
    for i, entry in enumerate(entries):
        values = periods[i]
        if len(values) > 1 or (entry.duration and not values):
            label = entry.title or entry.client or getattr(entry, "employer", "") or entry.role
            evidence = ", ".join(sorted(values)) if values else entry.duration
            issues.append(f"Unverified or conflicting duration for {label}: {evidence}")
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
            identity = (key(child.title), key(child.client), key(child.role), key(child.duration))
            if identity in children:
                existing = children[identity]
                existing.responsibilities = unique([*existing.responsibilities, *child.responsibilities])
                existing.description = existing.description or child.description
            else:
                children[identity] = child
        p.sub_projects = list(children.values())
        counts = defaultdict(int)
        for s in p.sub_projects:
            for bullet in s.responsibilities:
                counts[key(bullet)] += 1
        repeated = [b for s in p.sub_projects for b in s.responsibilities if counts[key(b)] > 1]
        p.responsibilities = unique(p.responsibilities + repeated)
        shared = {key(b) for b in p.responsibilities}
        for s in p.sub_projects:
            s.responsibilities = [b for b in s.responsibilities if key(b) not in shared]
    return result
