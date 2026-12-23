"""Read resume sections and project headings directly from source text."""

import re
from dataclasses import dataclass, field

from resume_automation.compat.universal.mapping import (
    AWARDS,
    CERTS,
    EDUCATION,
    JOBS,
    LABELS,
    MARK,
    META,
    PROJECTS,
    ROLE,
    SKILLS,
    SUMMARY,
    YEAR_RANGE,
    mask,
    title_role,
    valid_name,
)
from resume_automation.compat.universal.schema import CoforgeResumeSchema, ProjectBlock
from resume_automation.core.cleaning import split_word_stories
from resume_automation.core.evidence.overviews import WORK_ITEMS
from resume_automation.core.evidence.project_metadata import reconcile_summary_roles
from resume_automation.core.evidence.section_evidence import (
    dated_role,
    employment_periods,
    explicit_sections,
    field_pairs,
    project_heading,
    section_heading,
)
from resume_automation.core.evidence.skill_lists import recover_skill_lists
from resume_automation.core.evidence.summary import summary_items
from resume_automation.core.experience import consolidate_projects, employer_line, role_header, work_heading
from resume_automation.templates.template2.presentation import DATE_RANGE

_NAME_FIELD = re.compile(r"^(?:(?:full|consultant|candidate)\s+)?name\s*[:|]\s*([^|]+)", re.I)
_PRIVATE_SECTION = re.compile(r"personal (?:details|information)|visa details|references?|declaration", re.I)
_NUMBERED_CLIENT = re.compile(r"^\d+[.)]?\s+client(?: name)?\s*[:|–—-]\s*(.+)", re.I)
_CLIENT_PROJECT = re.compile(
    r"\b(?:conversion|development|implementation|migration|modernization|rollout|upgrade|testing)\b", re.I
)
_PROJECT_OVERVIEW = re.compile(r"(?:(?:projects?\s+)?(?:description|overview)|project summary)\s*(?::\s*(.*))?", re.I)
_PROJECT_DUTIES = re.compile(rf"{WORK_ITEMS}\s*(?::\s*(.*))?", re.I)


@dataclass
class ProjectInventory:
    numbered_clients: list[ProjectBlock] = field(default_factory=list)
    named_projects: list[ProjectBlock] = field(default_factory=list)


def source_line(raw):
    line = MARK.sub("", raw.replace("**", "").lstrip("# ")).lstrip("# ")
    if "\t" in line and (DATE_RANGE.search(line) or ROLE.search(line)):
        line = re.sub(r"\t+", " | ", line)
    line = re.split(r"\b(?:e-?mail|phone|mobile|telephone|contact)\s*:", line, maxsplit=1, flags=re.I)[0]
    return mask(line).strip(" \uf0b7•|")


def numbered_client_fields(header):
    fields = re.split(r"(?:\||(?<=\})\s+[Il])\s*modules?\s*[:–—-]\s*", header, maxsplit=1, flags=re.I)
    client = fields[0].strip("{} ")
    project_title = domain = ""
    # A braced client heading can include a slash-separated engagement or industry.
    if "/" in client and ("}" in fields[0] or " / " in client):
        name, _, qualifier = client.partition("/")
        if name.strip() and qualifier.strip():
            client = name.strip()
            if _CLIENT_PROJECT.search(qualifier):
                project_title = qualifier.strip()
            else:
                domain = qualifier.strip()
    return dict(client=client, organization_name=client, project_title=project_title, domain=domain,
                environment=fields[1].strip() if len(fields) > 1 else "")


def source_resume(text, *, inventory=None):
    """Read explicit sections, fields and dated role headers from the source."""
    headers, _, text = split_word_stories(text)
    text = "\n".join([*headers, text])
    resume = CoforgeResumeSchema(full_name="", projects=[], technical_skills={}, certifications=[], profile_summary=[])
    sections = {SUMMARY: resume.profile_summary, AWARDS: resume.achievements,
                CERTS: resume.certifications, EDUCATION: resume.education}
    section = SUMMARY
    project = None
    description = False
    skills = {}
    in_header = True
    preamble = []

    def engagement(**values):
        item = ProjectBlock(**{"organization_name": "", "role": "", "project_title": "",
                               "responsibilities": [], **values})
        resume.projects.append(item)
        return item

    lines = [raw.strip() for raw in text.splitlines()]
    for raw in lines[:24]:
        match = _NAME_FIELD.match(raw)
        if match and valid_name(match[1].strip()):
            resume.full_name = match[1].strip()
            break
    # Candidate reports can include a cover sheet before the original resume.
    if any(line.casefold() == "candidate report summary" for line in lines):
        start = next((i for i, line in enumerate(lines) if line.casefold() == "resume"), 0)
        lines = lines[start:]
    parent_employer = ""
    employment_summary = False
    summary_roles = []
    cleaned = []
    paragraph_break = False
    for raw in lines:
        if not raw:
            paragraph_break = True
            continue
        pairs = field_pairs(raw.strip("| ").split("|"))
        for item in ([f"{label}: {value}" for label, value in pairs] if pairs else [raw]):
            if line := source_line(item):
                prefix = ("\n" if paragraph_break else "") + ("- " if MARK.match(item) else "")
                cleaned.append((line, prefix))
                paragraph_break = False
    lines = [line for line, _ in cleaned]
    for index, line in enumerate(lines):
        if (_NAME_FIELD.match(line) or line.casefold() == resume.full_name.casefold()
                or re.fullmatch(r"resume|cv|curriculum vitae|page \d+ of \d+|\d+\s*\|\s*page", line, re.I)):
            continue
        next_line = lines[index + 1] if index + 1 < len(lines) else ""
        # The following numbered client entry records this role and its module list.
        if not cleaned[index][1].endswith("- ") and title_role(line) and _NUMBERED_CLIENT.match(next_line):
            continue
        if client_header := _NUMBERED_CLIENT.match(line):
            previous = lines[index - 1] if index else ""
            role = title_role(previous) if index and not cleaned[index - 1][1].endswith("- ") else ""
            employer = previous[len(role):].strip(" |–—-") if role else ""
            project = engagement(role=role, employer=employer, **numbered_client_fields(client_header[1]))
            if inventory is not None:
                inventory.numbered_clients.append(project)
            section, description, in_header = PROJECTS, False, False
            continue
        if (project and index and _NUMBERED_CLIENT.match(lines[index - 1])
                and (DATE_RANGE.fullmatch(line) or YEAR_RANGE.fullmatch(line))):
            project.duration = line
            continue
        label, _, rest = line.partition(":")
        heading = section_heading(label)
        if label.casefold() == "employment summary":
            heading = JOBS
        if (label.casefold() in ("project summary", "projects undertaken")
                and not rest.strip() and project_heading(next_line)):
            heading = PROJECTS
        if _PRIVATE_SECTION.fullmatch(label.strip()):
            employment_summary = False
            section, project, in_header = "private", None, False
            continue
        if label.casefold() in ("other", "other projects", "additional projects"):
            employment_summary = False
            section, project, in_header = "other", None, False
            continue
        if not heading and work_heading(label):
            heading = JOBS
        title = project_heading(line)
        if section == "private" and not (heading or title):
            continue
        if title and title[1].strip():
            heading = ""
        if heading or title:
            employment_summary = label.casefold() == "employment summary"
        if heading:
            if project and heading == PROJECTS and label.strip().casefold() == "projects":
                description = True
                if rest.strip():
                    project.description = rest.strip()
                continue
            section, project, description, in_header = heading, None, False, False
            parent_employer = ""
            if not rest.strip():
                continue
            line = rest.strip()
            title = project_heading(line)
        if in_header and not preamble and not resume.full_name:
            first, separator, suffix = line.partition("|")
            if valid_name(first.strip()):
                resume.full_name = first.strip()
                if not separator:
                    continue
                line = suffix.strip()
                title = project_heading(line)
        if (section == JOBS and project and project.duration and not project.organization_name
                and not project.responsibilities and not cleaned[index][1].endswith("- ")
                and (organization := employer_line(line))):
            project.organization_name = organization
            continue
        header = dated_role(line)
        if (not header and section not in (EDUCATION, CERTS, SKILLS)
                and (entry := role_header(line, section in (JOBS, "other")))):
            header = dict(role=entry.role, duration=entry.duration, employer=entry.organization_name,
                          organization_name=entry.organization_name)
        if header:
            if not header["employer"]:
                header["organization_name"] = header["employer"] = parent_employer
            else:
                parent_employer = ""
            project = engagement(**header)
            if employment_summary and next_line and not cleaned[index + 1][1].endswith("- "):
                summary_roles.append(project)
            section, description, in_header = JOBS, False, False
            continue
        if section == JOBS and line.count("|") == 1 and dated_role(next_line):
            parent_employer = line.partition("|")[0].strip()
            continue
        if (section in (JOBS, PROJECTS) and not cleaned[index][1].endswith("- ")
                and title_role(line) and project_heading(next_line)):
            project = engagement(role=line)
            description = False
            continue
        if title and (name := title[1].partition("|")[0].strip()):
            if project and project.role and not (project.project_title or project.duration or project.responsibilities):
                project.project_title = name
            else:
                project = engagement(project_title=name)
            dates = title[1].partition("|")[2].strip()
            if DATE_RANGE.fullmatch(dates) or YEAR_RANGE.fullmatch(dates):
                project.duration = dates
            if inventory is not None:
                inventory.named_projects.append(project)
            section, description, in_header = PROJECTS, False, False
            continue
        metadata = META.match(line)
        overview = _PROJECT_OVERVIEW.fullmatch(line)
        duties = _PROJECT_DUTIES.fullmatch(line)
        skill_label = section == SKILLS and metadata and metadata[1].casefold() in {
            "domain", "industry", "environment", "technology", "technologies", "technologies & tools"
        }
        if (section in (JOBS, PROJECTS) or (metadata and not skill_label) or overview or duties) and project is None:
            project = engagement()
            section = PROJECTS
        if project is not None:
            if metadata:
                field = LABELS.get(metadata[1].lower(), metadata[1]).lower().replace(" ", "_")
                if field in {"employer", "client", "role", "duration", "domain", "environment", "location", "project_type"}:
                    value = metadata[2].strip()
                    if getattr(project, field) and getattr(project, field) != value:
                        if field in ("client", "employer"):
                            project = engagement()
                        else:
                            project.responsibilities.append(line)
                            continue
                    setattr(project, field, value)
                    project.organization_name = project.client or project.employer or project.organization_name
                    description = False
                    continue
            if overview or duties:
                description = bool(overview)
                if overview and overview[1]:
                    project.description = " ".join(filter(None, (project.description, overview[1])))
                elif duties and duties[1]:
                    project.responsibilities.append(duties[1])
            elif description:
                project.description = " ".join(filter(None, (project.description, line)))
            else:
                project.responsibilities.append(line)
        elif section == SKILLS:
            # The skill reader scans the full text and collects skills across sections.
            continue
        elif in_header:
            if not title_role(line):
                preamble.append(cleaned[index][1] + line)
        else:
            sections.get(section, resume.profile_summary).append(line)

    profile = explicit_sections(text).get(SUMMARY)
    if profile is None:
        profile = summary_items(resume.profile_summary or ["\n".join(preamble)])
    resume.profile_summary = profile
    recover_skill_lists(skills, text)
    for item in resume.projects:
        if item.environment:
            recover_skill_lists(skills, "Environment: " + item.environment)
    resume.technical_skills = skills
    resume.projects = consolidate_projects(resume.projects)
    if summary_roles:
        reconcile_summary_roles(resume.projects, summary_roles)
    resume.employment_history = bool(employment_periods(text))
    return resume


def read_project_inventories(source):
    """Collect explicit project headings from each distinct reading of the resume."""
    inventories = []
    for reading in dict.fromkeys((getattr(source, "project_text", ""), source.text, source.pdf_text)):
        if not reading:
            continue
        if not any(_NUMBERED_CLIENT.match(line) or project_heading(line)
                   for raw in reading.splitlines() if (line := source_line(raw))):
            continue
        inventory = ProjectInventory()
        source_resume(reading, inventory=inventory)
        inventories.append(inventory)
    return inventories
