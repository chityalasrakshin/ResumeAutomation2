"""Prepare source-backed data for unattended conversion with either Word master."""

import re

from ..studio.uploads import BatchError
from .coverage import source_coverage
from .extraction import extract_source
from .mapping import (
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
    mask,
    title_role,
    valid_name,
)
from .overviews import RESPONSIBILITIES
from .presentation import DATE_RANGE
from .schema import CoforgeResumeSchema, ProjectBlock
from .section_evidence import (
    dated_role,
    employment_periods,
    explicit_sections,
    field_pairs,
    project_heading,
    section_heading,
)
from .skill_lists import organize_skills, recover_skill_lists
from .summary import summary_items
from .validation import verify

_NAME_FIELD = re.compile(r"^(?:(?:full|consultant|candidate)\s+)?name\s*[:|]\s*([^|]+)", re.I)
_PRIVATE_SECTION = re.compile(r"personal (?:details|information)|visa details|references?|declaration", re.I)
_NUMBERED_CLIENT = re.compile(r"^\d+[.)]?\s+client(?: name)?\s*[:–—-]\s*(.+)", re.I)


def source_line(raw):
    line = MARK.sub("", raw.strip("#").strip()).strip()
    if "\t" in line and DATE_RANGE.search(line) and ROLE.search(line):
        line = re.sub(r"\t+", " | ", line)
    line = re.split(r"\b(?:e-?mail|phone|mobile|telephone|contact)\s*:", line, maxsplit=1, flags=re.I)[0]
    return mask(line).strip(" \uf0b7•|")


def source_resume(source):
    """Read explicit sections, fields and dated role headers for source-only extraction."""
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

    lines = [raw.strip() for raw in (source.text.strip() or source.pdf_text).splitlines()]
    for raw in lines[:24]:
        match = _NAME_FIELD.match(raw)
        if match and valid_name(match[1].strip()):
            resume.full_name = match[1].strip()
            break
    if any(line.casefold() == "candidate report summary" for line in lines):
        start = next((i for i, line in enumerate(lines) if line.casefold() == "resume"), 0)
        lines = lines[start:]
    parent_employer = ""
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
        if title_role(line) and _NUMBERED_CLIENT.match(next_line):
            continue  # The client header below owns this role and its module list.
        if client_header := _NUMBERED_CLIENT.match(line):
            fields = re.split(r"(?:\||(?<=\})\s+[Il])\s*modules?\s*[:–—-]\s*",
                              client_header[1], maxsplit=1, flags=re.I)
            client = fields[0].strip("{} ")
            previous = lines[index - 1] if index else ""
            role = title_role(previous) or ""
            employer = previous[len(role):].strip(" |–—-") if role else ""
            project = engagement(client=client, organization_name=client, role=role, employer=employer,
                                 environment=fields[1].strip() if len(fields) > 1 else "")
            section, description, in_header = PROJECTS, False, False
            continue
        if project and index and _NUMBERED_CLIENT.match(lines[index - 1]) and DATE_RANGE.fullmatch(line):
            project.duration = line
            continue
        label, _, rest = line.partition(":")
        heading = section_heading(label)
        if _PRIVATE_SECTION.fullmatch(label.strip()):
            section, project, in_header = "private", None, False
            continue
        title = project_heading(line)
        if section == "private" and not (heading or title):
            continue
        if title and title[1].strip():
            heading = ""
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
        header = dated_role(line)
        if header:
            if not header["employer"]:
                header["organization_name"] = header["employer"] = parent_employer
            else:
                parent_employer = ""
            project = engagement(**header)
            section, description, in_header = JOBS, False, False
            continue
        if section == JOBS and line.count("|") == 1 and dated_role(next_line):
            parent_employer = line.partition("|")[0].strip()
            continue
        if section in (JOBS, PROJECTS) and title_role(line) and project_heading(next_line):
            project = engagement(role=line)
            description = False
            continue
        if title:
            if project and project.role and not (project.project_title or project.duration or project.responsibilities):
                project.project_title = title[1].strip()
            else:
                project = engagement(project_title=title[1].strip())
            section, description, in_header = PROJECTS, False, False
            continue
        metadata = META.match(line)
        overview = re.match(r"^(?:projects?\s+)?(?:description|overview)\s*:\s*(.*)$", line, re.I)
        duties = re.fullmatch(RESPONSIBILITIES, line.rstrip(" :"), re.I)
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
            elif description:
                project.description = " ".join(filter(None, (project.description, line)))
            else:
                project.responsibilities.append(line)
        elif section == SKILLS:
            continue  # The skill reader handles these rows and fields elsewhere in the resume together.
        elif in_header:
            if not title_role(line):
                preamble.append(cleaned[index][1] + line)
        else:
            sections.get(section, resume.profile_summary).append(line)

    profile = explicit_sections(source.text or source.pdf_text).get(SUMMARY)
    if profile is None:
        profile = summary_items(resume.profile_summary or ["\n".join(preamble)])
    resume.profile_summary = profile
    recover_skill_lists(skills, source.text or source.pdf_text)
    for item in resume.projects:
        if item.environment:
            recover_skill_lists(skills, "Environment: " + item.environment)
    resume.technical_skills = skills
    resume.employment_history = bool(employment_periods(source.text or source.pdf_text))
    if not any((resume.full_name, resume.profile_summary, resume.certifications, resume.education,
                resume.achievements, skills, resume.projects)):
        raise BatchError("The file contains no identifiable resume content to place in the template.")
    resume.full_name = resume.full_name or "Candidate Profile"
    return CoforgeResumeSchema.model_validate(resume.model_dump())


def prepare_resume(source, extractor):
    """Check structured extraction and retry substantive discrepancies."""
    if extractor is None:
        return prepare_source_only(source)

    corrections = []
    verified_skills = {}
    attempts = 2 if extractor is extract_source else 1
    for attempt in range(attempts):
        raw = extractor(source, corrections=corrections) if corrections else extractor(source)
        resume = CoforgeResumeSchema.model_validate(raw)
        details = []
        corrections = []
        coverage = source_coverage(resume, source, repair=True, additional_details=details, unresolved=corrections)
        # Coverage discarded unsupported skills. An unrelated project or identity
        # discrepancy should not discard verified technologies from narrative text.
        for category, entries in verified_skills.items():
            resume.technical_skills.setdefault(category, []).extend(entries)
        resume.technical_skills = CoforgeResumeSchema.clean_skills(resume.technical_skills)
        verified_skills = resume.technical_skills
        final_attempt = attempt == attempts - 1
        warnings = verify(resume, source, coverage, unsupported=corrections, repair_metadata=True,
                          discard_unverified=final_attempt)
        projects_have_content = any(
            project.project_title or project.organization_name or project.client or project.employer
            or project.role or project.description or project.responsibilities or project.contribution_groups
            for project in resume.projects
        )
        has_content = any((resume.profile_summary, projects_have_content, resume.technical_skills,
                           resume.certifications, resume.education, resume.achievements, details))
        if not has_content:
            if final_attempt:
                raise BatchError("Insufficient resume content was recognized. Supply a clearer original.")
            corrections.append("No resume sections were extracted.")
        elif not resume.projects and any(
            project_heading(line.strip()) or dated_role(line.replace("\t", "|"))
            for line in (source.text or source.pdf_text).splitlines()
        ):
            corrections.append("Extract the engagements shown in the project and dated role headings.")
        if final_attempt or not corrections:
            resume.full_name = resume.full_name.strip() or "Candidate Profile"
            resume.technical_skills = organize_skills(resume.technical_skills, source.text or source.pdf_text)
            return resume, details, warnings


def prepare_source_only(source):
    resume = source_resume(source)
    resume.technical_skills = organize_skills(resume.technical_skills, source.text or source.pdf_text)
    details = []
    if any(p.client for p in resume.projects):
        for project in list(resume.projects):
            if project.responsibilities and not any((project.project_title, project.role, project.duration,
                    project.organization_name, project.client, project.employer, project.description,
                    project.domain, project.location, project.environment, project.project_type,
                    project.contribution_groups)):
                details.extend(project.responsibilities)
                resume.projects.remove(project)
    return resume, details, [*source.warnings, "Used source-based extraction."]
