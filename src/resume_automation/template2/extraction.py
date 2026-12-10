"""Read a source file and turn the gateway response into a validated resume."""

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from html import unescape
from pathlib import Path
from threading import Lock

import pypdfium2
import requests
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from pydantic import ValidationError

from .education import starts_qualification

# Older integrations import the gateway and evidence helpers from this module.
from .gateway import (  # noqa: F401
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
from .mapping import EDUCATION
from .overviews import (
    NUMBERED_PROJECT,
    SECTION_END,
    WORK_ITEMS,
    Section,
    match_sections,
    sections,
    word_sections,
)
from .presentation import DATE_RANGE, display_duration
from .schema import CoforgeResumeSchema, ProjectBlock, SkillCategory, split_skills
from .section_evidence import repair_heading, section_heading
from .skill_lists import is_skill_heading
from .source import column_cut, page_order, positioned_lines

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


def _is_missing_huggingface_model(error: Exception) -> bool:
    seen = set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if (
            type(current).__module__ == "huggingface_hub.errors"
            and type(current).__name__ == "LocalEntryNotFoundError"
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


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
        pdf_text = repair_native_pdf_bullet_wraps(_read_pdf_text(path))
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
    return SourceDocument("", [warning], pdf_text)


def load_source_with_docling(path: Path) -> SourceDocument:
    from .config import TEXT_FORMATS, WRITER_FORMATS
    from .sources import load_source, word_lines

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
            pdf_text = repair_native_pdf_bullet_wraps(_read_pdf_text(path))
        except pypdfium2.PdfiumError:
            warnings.append("Could not read the PDF text layer to cross-check project metadata.")
    return SourceDocument(unescape(markdown), warnings, pdf_text, tables, project_text)


def invalid_title(title: str, project: ProjectBlock, skills: set[str]) -> bool:
    key = title.strip().casefold()
    # Geographic qualifications often appear on the same line as the client.
    unqualified = re.sub(r"\s*\([^()]*\)\s*$", "", key)
    organization = project.organization_name.strip().casefold()
    return (not key or key in skills or key in {project.role.strip().casefold(), organization}
            or (bool(organization) and unqualified == organization)
            or all(item.strip() in skills for item in re.split(r"[,;/|]", key)))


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


def project_blocks(projects, text):
    """Locate engagements independently in each reading, even when output is reordered."""
    lines = [line.strip().lstrip("#").strip() for line in text.splitlines() if line.strip()]
    starts = []
    for project in projects:
        hits = []
        for anchor in (project.organization_name, project.project_title):
            if not anchor.strip():
                continue
            pattern = re.compile(r"(?<!\w)" + re.escape(anchor.strip()) + r"(?!\w)", re.I)
            matches = [i for i, line in enumerate(lines) if pattern.search(line)]
            if len(matches) == 1:
                hits.extend(matches)
        start = min(hits) if hits else None
        if start and project.role and lines[start - 1].casefold().startswith(project.role.casefold()):
            start -= 1
        starts.append(start)
    for start in starts:
        if start is None or starts.count(start) > 1:
            yield ""
            continue
        end = min((n for n in starts if n is not None and n > start), default=len(lines))
        block = []
        for line in lines[start:end]:
            if re.fullmatch(r"education(?:al qualifications?)?|certifications?|employment history", line, re.I):
                break
            block.append(line)
        yield "\n".join(block)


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


def overview_evidence(block: str) -> str:
    paragraphs = []
    in_responsibilities = False
    for line in block.splitlines():
        content = line.strip("|* ")
        if re.match(r"^(?:project\s+)?(?:overview|summary|description)\b", content, re.I):
            in_responsibilities = False
        elif re.match(r"^(?:(?:roles?(?:\s+(?:and|&)\s+))?responsibilit(?:y|ies)|duties|achievements)\b",
                      content, re.I):
            in_responsibilities = True
        if (in_responsibilities or re.match(r"^\s*(?:[-*•]|\d+[.)])\s+", line)
                or re.match(r"^(?:environment|tools|methods|technologies|tech stack)\s*[:|]", content, re.I)):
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
        global_matches = list(match_sections(projects, records)) if len(records) > 1 else [None] * len(projects)
        for i, block in enumerate(project_blocks(projects, text)):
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


_TIMELINE_LABEL = re.compile(r"(?:(?:employment|assignment|project|role)\s+)?(?:period|duration|dates)\s*[:|]", re.I)
_TIMELINE_BOUNDARY = re.compile(
    r"(?:employer|company|organi[sz]ation)\s*[:|]|(?:education(?:al qualifications)?|certifications?|"
    r"achievements|professional experience|employment history|work experience)\s*:?$", re.I)


def project_timelines(projects, text):
    """Bind dated headings to their client entries before matching extracted projects."""
    lines = [line.replace("**", "").strip(" #*|\t") for line in text.splitlines() if line.strip()]
    headings = {}
    periods = {}
    for i, line in enumerate(lines):
        heading = re.sub(r"^(?:[-*•\uf000-\uf8ff]|o\s|\d+[.)])\s*", "", line, flags=re.I)
        heading = re.sub(r"^(?:client|customer|project)(?: name| title)?\s*[:|–—-]\s*", "", heading, flags=re.I)
        matches = []
        for j, project in enumerate(projects):
            names = (project.organization_name, project.project_title)
            if any(name and re.match(re.escape(name) + r"(?:$|\s*[(|:]|\s+[-–—])", heading, re.I)
                   for name in names):
                matches.append(j)
        if matches:
            headings[i] = matches
        date = DATE_RANGE.search(line)
        if date and (_TIMELINE_LABEL.match(line) or DATE_RANGE.fullmatch(line)
                     or (not line[date.end():].strip(" )|") and len(line[:date.start()].split()) <= 10
                         and not re.match(r"^[-•\uf000-\uf8ff]", line))):
            periods[i] = date[0]
        elif _TIMELINE_LABEL.fullmatch(line) and i + 1 < len(lines):
            if date := DATE_RANGE.match(lines[i + 1]):
                periods[i] = date[0]

    # A date on or immediately below a client heading belongs to that client.
    # Other dated headings open a parent period for the client entries below.
    local = {}
    parents = {}
    boundaries = {i for i, line in enumerate(lines) if _TIMELINE_BOUNDARY.match(line)}
    for i, period in periods.items():
        if i and i - 1 in periods and _TIMELINE_LABEL.fullmatch(lines[i - 1]):
            continue
        owner = next((k for k in range(i, -1, -1) if k in headings), None)
        # Role and title metadata can sit between a client heading and its dates.
        # An intervening employer name or responsibility starts a different context.
        date_in_header = False
        if owner is not None and (_TIMELINE_LABEL.match(lines[i]) or DATE_RANGE.fullmatch(lines[i])):
            roles = {projects[j].role.casefold() for j in headings[owner]}
            date_in_header = all(
                row.casefold() in roles or re.match(r"(?:project(?: name| title)?|title|role|position)\s*[:|]", row, re.I)
                for row in lines[owner + 1:i]
            )
        if i == owner or date_in_header:
            local[owner] = period
        else:
            parents[i] = period
            boundaries.add(i)

    candidates = [[] for _ in projects]
    active = None
    for i in range(len(lines)):
        if i in boundaries:
            active = parents.get(i)
        if i not in headings:
            continue
        end = next((k for k in range(i + 1, len(lines)) if k in headings or k in boundaries), len(lines))
        evidence = " ".join(" ".join(lines[i:end]).casefold().split())
        for j in headings[i]:
            project = projects[j]
            score = sum(" ".join(duty.casefold().split()) in evidence for duty in project.responsibilities if duty)
            candidates[j].append((score, local.get(i, active)))
    for options in candidates:
        best = max((score for score, _ in options), default=0)
        dates = {period for score, period in options if score == best}
        yield dates.pop() if len(dates) == 1 else None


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
                value.strip() for record in matches if record for value in re.findall(
                    rf"(?im)^\s*[#| ]*(?:{label})(?: name)?\s*[:|]\s*([^|\n]+)", record.text)
                if value.strip()
            }
            if names:
                if len(names) == 1:
                    project.organization_name = names.pop()
                break
    timelines = list(zip(*(project_timelines(resume.projects, text) for text in (source.pdf_text, source.text))))
    for index, project in enumerate(resume.projects):
        titles, durations = set(), {}
        for blocks in readings:
            # Recover only header metadata. Later dates can describe another assignment.
            lines = blocks[index].splitlines()
            for offset, line in enumerate(lines):
                if offset + 1 < len(lines) and re.fullmatch(r"[|:\s-]+", lines[offset + 1]):
                    continue  # Adjacent cells in a Markdown header are other labels.
                if offset and re.match(r"(?:client|organization)\s*[:|]", line, re.I):
                    if not any(a and a.casefold() in line.casefold() for a in
                               (project.organization_name, project.project_title)):
                        break
                cells = [v.strip(" *") for v in line.strip("|").split("|")]
                for j, cell in enumerate(cells):
                    label, _, value = cell.partition(":")
                    value = value.strip() or (cells[j + 1] if j + 1 < len(cells) else "")
                    if (offset < 8 and re.fullmatch(r"(?:project(?: name| title)?|title)", label.strip(), re.I) and value
                            and value.casefold() not in (project.role.casefold(), project.organization_name.casefold())):
                        cleaned_title = re.sub(r"(?:\s*[,|–—-]?\s*Client(?: Name)?\s*[:|].*)$", "", value, flags=re.I).strip()
                        if cleaned_title and cleaned_title.casefold() not in (project.role.casefold(), project.organization_name.casefold()):
                            titles.add(cleaned_title)
                    if re.fullmatch(r"(?:(?:project|employment) )?(?:duration|period|dates)", label.strip(), re.I):
                        value = value or (lines[offset + 1] if offset + 1 < len(lines) else "")
                        matches = DATE_RANGE.finditer(value)
                    elif offset < 8 and (DATE_RANGE.fullmatch(cell) or any(
                            anchor and anchor.casefold() in cell.casefold()
                            for anchor in (project.organization_name, project.project_title, project.role))):
                        matches = DATE_RANGE.finditer(cell)
                    else:
                        continue
                    for match in matches:
                        candidate = match[0]
                        durations.setdefault(display_duration(candidate), candidate)
        description = " ".join(project.description.split())
        if records[index] and records[index].overview:
            project.description = records[index].overview
        elif description:
            # A layout error can turn a responsibility or an environment cell into prose.
            blocks = [reading[index] for reading in readings]
            quote = description.casefold()
            in_block = any(quote in overview_evidence(block) for block in blocks)
            in_bullet = any(quote in " ".join(bullet.casefold().split()) for bullet in project.responsibilities)
            if not in_block or in_bullet:
                project.description = ""
        if (not project.project_title or project.descriptive_title) and len(titles) == 1:
            project.project_title = titles.pop()
            project.descriptive_title = False
        timeline = next((period for period in timelines[index] if period), None)
        if timeline:
            project.duration = timeline
        elif not DATE_RANGE.search(project.duration) and len(durations) == 1:
            project.duration = next(iter(durations.values()))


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
    recover_project_metadata(resume, source)
    repair_titles(resume, source)
    return resume.model_dump()
