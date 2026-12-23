"""Read a source file and turn the gateway response into a validated resume."""

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from html import unescape
from pathlib import Path
from threading import Lock

import pypdfium2
import requests
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from pydantic import ValidationError

from resume_automation.compat.table.extraction import (
    _is_missing_huggingface_model,
    invalid_title,
    project_blocks,
    recover_project_metadata,
)
from resume_automation.compat.universal.mapping import EDUCATION, PROJECTS, SKILLS
from resume_automation.compat.universal.schema import (
    CoforgeResumeSchema,
    ProjectBlock,
    SkillCategory,
    split_skills,
)
from resume_automation.core.evidence.education import starts_qualification
from resume_automation.core.evidence.overviews import (
    NUMBERED_PROJECT,
    SECTION_END,
    WORK_ITEMS,
    Section,
    word_sections,
)
from resume_automation.core.evidence.section_evidence import repair_heading, section_heading
from resume_automation.core.evidence.skill_lists import is_skill_heading
from resume_automation.core.experience import consolidate_projects, missing_entries

# Older integrations import the gateway and evidence helpers from this module.
from resume_automation.core.gateway import (  # noqa: F401
    API_URL,
    EXTRACTION_INSTRUCTIONS,
    RESUME_RESPONSE_SCHEMA,
    Captions,
    CustomLLM,
    GatewayOutputError,
    call_coforge_ai_studio,
    configured_llm,
    request_captions,
)
from resume_automation.core.source import column_cut, page_order, positioned_lines
from resume_automation.templates.template2.presentation import DATE_RANGE, display_duration

SYSTEM = EXTRACTION_INSTRUCTIONS
schema = RESUME_RESPONSE_SCHEMA


def validation_paths(error):
    known = (
        CoforgeResumeSchema.model_fields.keys()
        | ProjectBlock.model_fields.keys()
        | SkillCategory.model_fields.keys()
    )
    return sorted(
        {
            ".".join(str(part) for part in item["loc"] if isinstance(part, int) or part in known)
            for item in error.errors(include_input=False)
        }
    )


@dataclass
class SourceDocument:
    text: str
    warnings: list[str]
    pdf_text: str = ""
    tables: tuple[Section, ...] = ()
    project_text: str = ""
    page_images: list[bytes] = field(default_factory=list, repr=False)


@lru_cache(maxsize=1)
def get_converter():
    from docling.document_converter import DocumentConverter

    return DocumentConverter()


_conversion_lock = Lock()


_PDF_BULLET = re.compile(r"^(?:[\uf076\uf0a7\uf0b7•●▪◦⁃➢]|o(?=\s)|[-*–—−])\s*(.+)$")
_PDF_NUMBER = re.compile(r"^(\d+[.)])(?!\d|[xX]\b)\s*(\S.*)$")
_PDF_HEADINGS = {
    "profilesummary",
    "professionalsummary",
    "careersummary",
    "executivesummary",
    "skill",
    "skills",
    "technicalskills",
    "keyskills",
    "coreskills",
    "professionalexperience",
    "workexperience",
    "employmenthistory",
    "experience",
    "education",
    "certification",
    "certifications",
    "projects",
    "references",
    "projectoverview",
    "projectdescription",
    "overview",
    "description",
    "responsibilities",
    "keyresponsibilities",
    "duties",
    "achievements",
    "tools",
    "technologies",
    "methodology",
    "methodologies",
    "role",
    "client",
    "duration",
    "period",
    "position",
    "environment",
    "majorprojectsummary",
    "rolesresponsibilities",
    "accolades",
}
_PDF_LABEL = re.compile(
    r"^(?:role|client(?: name)?|project(?: name| title)?|description|overview|"
    r"(?:(?:key|project) )?responsibilities|duties|achievements|duration|period|position|"
    r"environment|technical skills|key skills|tools(?:\s*(?:&|and)\s*technologies)?|"
    r"projects? (?:description|overview|summary)|domain|technologies\s*(?:&|and)\s*tools|"
    r"methodologies|education|certifications?)\s*[:|]\s*",
    re.I,
)


def _starts_pdf_field(line):
    label = line.rstrip(" :")
    return (section_heading(label) or re.sub(r"[^a-z]", "", label.casefold()) in _PDF_HEADINGS
            or NUMBERED_PROJECT.match(line) or SECTION_END.fullmatch(line) or _PDF_LABEL.match(line)
            or re.fullmatch(WORK_ITEMS, label, re.I) or is_skill_heading(label)
            or re.match(r"^[\w &/()-]{1,40}\s*:|^.{1,100}\bexperience\s*:", line, re.I)
            or ("|" in line and DATE_RANGE.search(line)))


def _repair_pdf_bullet_wraps(text: str) -> str:
    lines = []
    current_bullet: int | None = None
    section = ""
    for raw in text.splitlines():
        line = repair_heading(raw.strip())
        if not line:
            lines.append("")
            current_bullet = None
            continue
        if heading := section_heading(line.rstrip(":")):
            section = heading
        numbered = _PDF_NUMBER.match(line)
        if numbered:
            lines.append(f"{numbered[1]} {numbered[2]}")
            current_bullet = len(lines) - 1
            continue
        bullet = _PDF_BULLET.match(line)
        if bullet:
            lines.append("• " + bullet[1].strip())
            current_bullet = len(lines) - 1
            continue
        if (current_bullet is not None and not _starts_pdf_field(line)
                and not (section == EDUCATION and starts_qualification(line))):
            lines[current_bullet] += " " + line
            continue
        lines.append(line)
        current_bullet = None
    return "\n".join(lines)


def _pdf_continuation(previous, row, right, section):
    if section == SKILLS:
        return None
    if previous is None or previous.size != row.size or not 0 < previous.y - row.y < 1.7 * row.size:
        return None
    indent = row.left - previous.left
    if not -2 <= indent <= 3 * row.size:
        return None
    line, preceding = row.item.text, previous.item.text
    bullet = _PDF_BULLET.match(preceding)
    if section == EDUCATION and starts_qualification(line):
        return None
    if section == EDUCATION and re.match(r"^(?:CGPA|GPA|grade)\s*:", line, re.I):
        return " | "
    if (_starts_pdf_field(line) or section_heading(preceding.rstrip(":"))
            or preceding.endswith((".", "!", "?", ":")) or ("|" in preceding and DATE_RANGE.search(preceding))):
        return None
    if previous.item.strong != row.item.strong and not bullet:
        return None
    if previous.right < right - 5 * row.size:
        if not (bullet and indent > row.size):
            return None
        if section == EDUCATION:
            return " | "
    return "" if preceding.endswith("-") else " "


def pdf_page_text(page, number, native=None):
    """Read native lines in visual order and join only supported physical wraps."""
    try:
        rows = positioned_lines(page, number)
    except pypdfium2.PdfiumError:
        rows = []
    if not rows:
        if native is None:
            text_page = page.get_textpage()
            try:
                native = text_page.get_text_bounded()
            finally:
                text_page.close()
        return _repair_pdf_bullet_wraps(native)
    cut = column_cut(rows, page.get_width())
    columns = ([row for row in rows if row.left < cut], [row for row in rows if row.left >= cut]) if cut else (rows,)
    lines = []
    for column in columns:
        right = max((row.right for row in column), default=0)
        previous = None
        section = ""
        for row in page_order(column):
            line = repair_heading(row.item.text)
            bullet = _PDF_BULLET.match(line)
            numbered = _PDF_NUMBER.match(line)
            heading = section_heading(line.rstrip(":"))
            if heading:
                section = heading
            elif bullet:
                line = "• " + bullet[1].strip()
            elif numbered:
                line = f"{numbered[1]} {numbered[2]}"
            elif (separator := _pdf_continuation(previous, row, right, section)) is not None:
                lines[-1] += separator + line
                previous = row
                continue
            lines.append(line)
            previous = row
    return "\n".join(lines)


def join_pdf_pages(pages: list[str]) -> str:
    """Drop repeated running headers and footers between pages before joining bullet text."""
    rows = [page.strip().splitlines() for page in pages]
    for edge in (0, -1):
        seen = set()
        for lines in rows:
            if not lines:
                continue
            value = lines[edge].strip()
            if value in seen and (" | " in value or re.search(r"\bpage\s+\d+\b", value, re.I)):
                lines.pop(edge)
            seen.add(value)
    return "\n\n".join("\n".join(lines) for lines in rows)


_NATIVE_PDF_HEADINGS = {
    "profilesummary", "professionalsummary", "careersummary", "executivesummary",
    "skill", "skills", "technicalskills", "keyskills", "coreskills",
    "professionalexperience", "workexperience", "employmenthistory", "experience",
    "education", "certification", "certifications", "projects", "references",
    "projectoverview", "projectdescription", "overview", "description", "responsibilities",
    "keyresponsibilities", "duties", "achievements", "tools", "technologies",
    "methodology", "methodologies", "role", "client", "duration", "period", "position", "environment",
    "majorprojectsummary", "rolesresponsibilities", "accolades",
}
_NATIVE_PDF_LABEL = re.compile(
    r"^(?:role|client(?: name)?|project(?: name| title)?|description|overview|"
    r"(?:(?:key|project) )?responsibilities|duties|achievements|duration|period|position|"
    r"environment|technical skills|key skills|tools(?:\s*(?:&|and)\s*technologies)?|"
    r"project (?:description|overview|summary)|domain|technologies\s*(?:&|and)\s*tools|"
    r"methodologies|education|certifications?)\s*[:|]\s*",
    re.I,
)


def repair_native_pdf_bullet_wraps(text: str) -> str:
    lines = []
    current_bullet: int | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            lines.append("")
            current_bullet = None
            continue
        numbered = _PDF_NUMBER.match(line)
        if numbered:
            lines.append(f"{numbered[1]} {numbered[2]}")
            current_bullet = len(lines) - 1
            continue
        bullet = _PDF_BULLET.match(line)
        if bullet:
            lines.append("• " + bullet[1].strip())
            current_bullet = len(lines) - 1
            continue
        heading = re.sub(r"[^a-z]", "", line.casefold())
        if (current_bullet is not None and heading not in _NATIVE_PDF_HEADINGS and not _NATIVE_PDF_LABEL.match(line)
                and not re.match(r"^[\w &/()-]{1,40}\s*:|^.{1,100}\bexperience\s*:", line, re.I)):
            lines[current_bullet] += " " + line
            continue
        lines.append(line)
        current_bullet = None
    return "\n".join(lines)


def _read_pdf_text(path: Path) -> str:
    with _conversion_lock, pypdfium2.PdfDocument(path) as pdf:
        return "\n\n".join(page.get_textpage().get_text_bounded() for page in pdf)


def _load_pdf_without_docling(path: Path, model_error: Exception) -> SourceDocument:
    try:
        native = _read_pdf_text(path)
        pdf_text = repair_native_pdf_bullet_wraps(native)
    except pypdfium2.PdfiumError as exc:
        message = f"Docling could not download its model and local text extraction failed for {path.name}."
        raise ValueError(message) from exc
    if not pdf_text.strip():
        raise ValueError(
            f"Docling could not download its model and {path.name} has no extractable text. "
            "Scanned PDFs require Docling model access."
        ) from model_error
    warning = ("Docling's layout model was unavailable; extracted the PDF text locally. "
               "Review the generated resume for layout-related omissions.")
    return SourceDocument("", [warning], pdf_text, project_text=native)


def load_source_with_docling(path: Path) -> SourceDocument:
    from resume_automation.core.settings import TEXT_FORMATS, WRITER_FORMATS
    from resume_automation.core.sources import load_source, word_lines

    if path.suffix.lower() in TEXT_FORMATS | WRITER_FORMATS:
        return load_source(path.suffix.lower(), path.read_bytes())
    # Share local models across batch workers while gateway requests run concurrently.
    try:
        with _conversion_lock:
            result = get_converter().convert(path, raises_on_error=False)
            status = result.status.value
            if status not in {"success", "partial_success"}:
                raise ValueError(f"Docling conversion failed for {path.name} ({status}).")
            markdown = result.document.export_to_markdown()
    except Exception as exc:
        if isinstance(exc, ModuleNotFoundError) and exc.name == "docling":
            return load_source(path.suffix.lower(), path.read_bytes())
        if path.suffix.lower() != ".pdf" or not _is_missing_huggingface_model(exc):
            raise
        return _load_pdf_without_docling(path, exc)
    if not markdown.strip():
        raise ValueError(f"Docling produced empty Markdown for {path.name}.")
    warnings = [f"Docling: {error.error_message}" for error in result.errors]
    if status == "partial_success":
        warnings.append("Docling converted only part of the document. Inspect the original.")
    tables = ()
    project_text = ""
    if path.suffix.lower() == ".docx":
        # Docling can log skipped DrawingML without marking the conversion partial.
        doc = Document(path)
        tables = word_sections(doc)
        project_text = "\n".join(word_lines(doc, preserve_layout=True))
        roots = [doc.element.body] + [rel.target_part.element for rel in doc.part.rels.values()
                                      if rel.reltype in (RT.HEADER, RT.FOOTER)]
        # Candidate contact information can live exclusively in a Word header or text box.
        paragraphs = [p for root in roots[1:] for p in root.xpath(".//w:p")]
        paragraphs.extend(roots[0].xpath(".//w:txbxContent//w:p"))
        extra = ["".join(p.xpath(".//w:t/text()")).strip() for p in paragraphs]
        missing = dict.fromkeys(line for line in extra if line and line not in markdown)
        if missing:
            markdown = "\n".join(missing) + "\n\n" + markdown
        if any(root.xpath(".//w:drawing | .//w:pict") for root in roots):
            warnings.append("Inspect embedded Word graphics for additional resume content.")
    pdf_text = ""
    if path.suffix.lower() == ".pdf":
        try:
            project_text = _read_pdf_text(path)
            pdf_text = repair_native_pdf_bullet_wraps(project_text)
        except pypdfium2.PdfiumError:
            warnings.append("Could not read the PDF text layer to cross-check project metadata.")
    return SourceDocument(unescape(markdown), warnings, pdf_text, tables, project_text)


def recover_listed_durations(projects: list[ProjectBlock], source: SourceDocument) -> None:
    """Fill missing dates from unique 'client, role, period' rows in project lists."""
    if all(DATE_RANGE.search(project.duration) for project in projects):
        return

    def key(client, role):
        return tuple(" ".join(value.casefold().split()) for value in (client, role))

    # Include dated projects when checking uniqueness. Two assignments can share a role.
    assignments = {}
    for project in projects:
        identity = key(project.organization_name, project.role)
        if all(identity):
            assignments.setdefault(identity, []).append(project)

    periods = {}
    for text in (source.text, source.pdf_text):
        in_projects = False
        for raw in text.splitlines():
            line = raw.replace("**", "").strip(" #*|\t")
            label = line.rstrip(":")
            if heading := section_heading(label):
                in_projects = heading == PROJECTS
                continue
            if label.casefold() in ("project summary", "project list"):
                in_projects = True
                continue
            if not in_projects:
                continue
            line = _PDF_NUMBER.sub(r"\2", _PDF_BULLET.sub(r"\1", line))
            cells = re.split(r"[,|\t]", line)
            if len(cells) != 3:
                continue
            client, role, period = cells
            identity = key(client, role)
            period = period.strip().rstrip(".")
            if len(assignments.get(identity, ())) == 1 and DATE_RANGE.fullmatch(period):
                periods.setdefault(identity, {}).setdefault(display_duration(period), period)

    for identity, candidates in periods.items():
        project = assignments[identity][0]
        if len(candidates) == 1 and not DATE_RANGE.search(project.duration):
            project.duration = next(iter(candidates.values()))


def repair_titles(resume: CoforgeResumeSchema, source: SourceDocument) -> None:
    skills = {item.casefold() for items in resume.technical_skills.values() for item in items}
    pending = []
    engagements = []
    for project, block, native in zip(resume.projects, project_blocks(resume.projects, source.text),
                                      project_blocks(resume.projects, source.pdf_text)):
        title = project.project_title
        # A real project can share a product or client name. A labelled project name wins.
        if title and re.search(r"(?im)^\s*[|* ]*(?:name of the project|project(?: name| title)?)"
                               r"\s*[:|]\s*\**" + re.escape(title) + r"\**\s*(?:\||$)", block + "\n" + native):
            project.descriptive_title = False
            continue
        if not invalid_title(title, project, skills) and (
                not project.descriptive_title or 3 <= len(title.split()) <= 6):
            continue
        if not title and not any(quote and (quote in block or quote in native)
                                 for quote in [project.role, *project.responsibilities]):
            continue  # No attributable work to name. Verification flags the missing title.
        pending.append(project)
        engagements.append({"organization": project.organization_name, "role": project.role,
                            "overview": project.description, "responsibilities": project.responsibilities,
                            "source": block or native})
    if pending:
        try:
            titles = request_captions(engagements)
        except (ValueError, requests.RequestException):
            titles = []
        if len(titles) != len(pending):
            titles = [""] * len(pending)
        for project, title in zip(pending, titles):
            if invalid_title(title, project, skills) or not 3 <= len(title.split()) <= 6:
                project.project_title = ""
                project.descriptive_title = False
                source.warnings.append("Check the project title against the original resume.")
                continue
            project.project_title = title.strip()
            project.descriptive_title = True


_SKILL_SECTION = re.compile(
    r"^(technical skills|key skills|core competencies|tools (?:&|and) technologies|"
    r"methodologies|areas of expertise|primary skills|professional skills|"
    r"(?:methods|methodologies) (?:&|and) tools|environment|tools|methods)"
    r"\s*(?:[:|]\s*(.*))?$", re.I
)


def recover_skill_lists(skills: dict[str, list[str]], markdown: str) -> None:
    """Supplement model categorization with short, explicitly labelled source lists."""
    seen = {item.casefold() for items in skills.values() for value in items for item in split_skills(value)}
    section = ""
    for line in markdown.splitlines():
        line = line.strip().strip("|").strip()
        if not line:
            continue
        content = line.strip("#* ").strip()
        heading = _SKILL_SECTION.fullmatch(content)
        if heading:
            section = heading[1].casefold()
            content = (heading[2] or "").strip()
            if not content:
                continue
        elif not section:
            continue
        elif line.startswith("#") or ":" in content or "|" in content:
            section = ""
            continue
        elif not (line.startswith(("- ", "* ", "• ")) or "," in content or ";" in content):
            section = ""
            continue
        content = content.removeprefix("- ").removeprefix("• ").strip()
        items = list(split_skills(content))
        if (not items or any(len(item.split()) > 6 or item.endswith((".", ":")) for item in items)
                or "|" in content):
            section = ""
            continue
        category = ("Methodologies & Frameworks" if section in {"methods", "methodologies"}
                    else "Tools & Technologies" if section in {"environment", "tools", "tools & technologies"}
                    else "Technical Skills")
        for item in items:
            if item.casefold() not in seen:
                skills.setdefault(category, []).append(item)
                seen.add(item.casefold())
        if heading and heading[2]:
            section = ""


def parse_gateway_resume(content: str, source: SourceDocument) -> CoforgeResumeSchema:
    try:
        raw = json.loads(content)
    except json.JSONDecodeError as exc:
        raise GatewayOutputError("Router response did not contain the requested bare JSON object.") from exc
    if not isinstance(raw, dict) or set(schema["required"]) - raw.keys():
        raise GatewayOutputError("Incomplete resume JSON from Coforge AI Studio.")
    if not isinstance(raw["technical_skills"], list):
        raise GatewayOutputError("Expected an array of skill categories.")
    skills = {}
    for entry in raw["technical_skills"]:
        group = SkillCategory.model_validate(entry)
        skills.setdefault(group.category, []).extend(group.items)
    recover_skill_lists(skills, source.text)
    raw["technical_skills"] = skills
    # Some gateway models encode an absent or single experience phrase as a list.
    # Multiple distinct claims still require validation and structured re-extraction.
    experience = raw["total_experience"]
    if experience is None or experience == []:
        raw["total_experience"] = ""
    elif isinstance(experience, list) and len(experience) == 1 and isinstance(experience[0], str):
        raw["total_experience"] = experience[0]
    resume = CoforgeResumeSchema.model_validate(raw)
    if any(set(schema["$defs"]["ProjectBlock"]["required"]) - project.model_fields_set for project in resume.projects):
        raise GatewayOutputError("Incomplete project JSON from Coforge AI Studio.")
    return resume


def recover_experience(resume: CoforgeResumeSchema, source: SourceDocument, *, captions=False) -> None:
    readings = (source.text, source.pdf_text, getattr(source, "project_text", ""))
    additions = [ProjectBlock(**vars(entry)) for entry in missing_entries(resume.projects, readings)]
    pending = [project for project in additions if not project.project_title and project.responsibilities]
    if captions and pending:
        repair_titles(resume.model_copy(update={"projects": pending}), source)
    resume.projects = consolidate_projects(resume.projects, additions)


def extract_source(source: SourceDocument) -> dict:
    evidence = source.text
    if source.pdf_text.strip():
        evidence += "\n\nPDF text layer (same resume):\n" + source.pdf_text
    raw = call_coforge_ai_studio(evidence)
    try:
        resume = parse_gateway_resume(raw, source)
    except (GatewayOutputError, ValidationError) as exc:
        hint = "Return a complete bare JSON object with every required field and the specified types."
        if isinstance(exc, ValidationError):
            # Include schema fields only, never log candidate values or repeat unknown response keys.
            fields = validation_paths(exc)
            if fields:
                hint += " Check the types of these fields: " + ", ".join(fields) + "."
        raw = call_coforge_ai_studio(hint + "\n\nResume evidence:\n" + evidence)
        resume = parse_gateway_resume(raw, source)
    resume.projects = consolidate_projects(resume.projects)
    recover_project_metadata(resume, source)
    recover_listed_durations(resume.projects, source)
    repair_titles(resume, source)
    recover_experience(resume, source, captions=True)
    return resume.model_dump()
