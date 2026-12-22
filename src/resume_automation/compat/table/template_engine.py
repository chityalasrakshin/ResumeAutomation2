import re
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZipFile

from docx import Document
from docx.oxml.ns import qn
from docx.shared import Pt
from docx.table import Table, _Cell

from resume_automation.compat.table.presentation import (
    display_duration,
    display_resume,
    project_date_key,
    without_contacts,
)
from resume_automation.compat.table.schema import CoforgeResumeSchema

SECTION_GAP = Pt(24)


def _cell(table, row, column=0):
    # row.cells repeats merged cells for each occupied grid column.
    return _Cell(table.rows[row]._tr.tc_lst[column], table)


def _write(paragraph, value):
    runs = paragraph.runs
    if runs:
        runs[0].text = value
        for run in runs[1:]:
            run.text = ""
        return runs[0]
    run = paragraph.add_run(value)
    props = paragraph._p.xpath("./w:pPr/w:rPr")
    if props:
        run._r.insert(0, deepcopy(props[0]))
    return run


def _fill(cell, entries, numbers, *, keep=0):
    old = cell.paragraphs[keep:]
    props = deepcopy(old[0]._p.pPr) if old else None
    for p in old:
        cell._tc.remove(p._p)
    for value, kind in entries:
        p = cell.add_paragraph()
        if props is not None:
            p._p.insert(0, deepcopy(props))
        run = _write(p, value)
        if kind in ("bullet", "skill"):
            if kind == "bullet":
                p.style = "List Paragraph"
            numbering = p._p.get_or_add_pPr().get_or_add_numPr()
            numbering.get_or_add_ilvl().val = 0
            numbering.get_or_add_numId().val = numbers[kind]
        if kind in ("category", "skill"):
            run.font.name = "Cambria"
            run.font.size = Pt(12)
            run.bold = kind == "category"
    if not cell.paragraphs:
        p = cell.add_paragraph()
        if props is not None:
            p._p.insert(0, props)


def _bullets(doc):
    # Both reference lists use a Symbol dot. Skill markers have a 10 pt override.
    numbering = doc.part.numbering_part.element
    numbers = {}
    for num in numbering.num_lst:
        level = f"./w:abstractNum[@w:abstractNumId='{num.abstractNumId.val}']/w:lvl[@w:ilvl='0']"
        if numbering.xpath(level + "/w:numFmt[@w:val='bullet']"):
            kind = "skill" if numbering.xpath(level + "/w:rPr/w:sz[@w:val='20']") else "bullet"
            numbers.setdefault(kind, num.numId)
    if not numbers:
        raise ValueError("Template lacks a bullet numbering definition")
    fallback = next(iter(numbers.values()))
    return {kind: numbers.get(kind, fallback) for kind in ("bullet", "skill")}


def _remove_empty_header_footer_tables(doc):
    for section in doc.sections:
        for story in (section.header, section.first_page_header, section.even_page_header,
                      section.footer, section.first_page_footer, section.even_page_footer):
            for table in story.tables:
                has_graphics = table._tbl.xpath(".//w:drawing | .//w:pict | .//w:object")
                has_text = any(cell.text.strip() for row in table.rows for cell in row.cells)
                if not has_text and not has_graphics:
                    table._tbl.getparent().remove(table._tbl)


def _items(values):
    for value in values:
        # Collapse soft wraps while retaining explicit source bullet boundaries.
        chunks = re.split(r"(?:^|\n)\s*[-*]\s+|[•●▪➢]|(?:^|\s)·(?=\S)", value)
        for chunk in chunks:
            line = " ".join(chunk.split())
            if line:
                yield line


_SUMMARY_LABEL = re.compile(
    r"^\s*[#*•●▪➢-]*\s*(?:(?:career|professional) objective|objective|"
    r"(?:(?:professional|profile|career|executive) )?summary)[* ]*(?:\s*[:.–—-]\s*|$)", re.I)


def _summary_items(values):
    cleaned = ("\n".join(_SUMMARY_LABEL.sub("", line.strip()) for line in value.splitlines()) for value in values)
    pending = ""
    for item in _items(cleaned):
        item = _SUMMARY_LABEL.sub("", item).strip()
        if not item or re.fullmatch(r"(?:Sr|Jr)\.?", item, re.I):
            continue
        item = pending + item
        pending = ""
        if re.search(r"\b(?:Sr|Jr)\.$", item, re.I):
            pending = item + " "
            continue
        yield from re.split(r"(?<!\b[A-Z]\.)(?<!\bSr\.)(?<!\bJr\.)(?<!\be\.g\.)(?<!\bi\.e\.)"
                            r"(?<=[.!?])\s+(?=[A-Z])", item)
    if pending:
        yield pending.strip()


def _flow_layout(doc, has_projects):
    # The template uses heading styles inside table cells. Clear pagination
    # controls in both styles and body XML so Word and Writer can split rows.
    for root in (doc.styles.element, doc.element.body):
        for node in root.xpath(".//w:keepNext | .//w:keepLines | .//w:pageBreakBefore | .//w:cantSplit"
                               " | .//w:tblHeader | .//w:br[@w:type='page'] | .//w:lastRenderedPageBreak"
                               " | .//w:trHeight"):
            node.getparent().remove(node)
    for p in doc.paragraphs:
        if p.text.strip().rstrip(":").casefold() == "project experience":
            if has_projects:
                p.paragraph_format.space_before = SECTION_GAP
            else:
                p._p.getparent().remove(p._p)
        elif not p.text.strip() and not p._p.xpath(".//w:drawing | .//w:pict | .//w:object | .//w:sectPr"):
            p._p.getparent().remove(p._p)

    # Adjacent Word tables need a paragraph between them for an external gap.
    for table in doc.tables:
        previous = table._tbl.getprevious()
        if previous is not None and previous.tag == qn("w:tbl"):
            gap = doc.add_paragraph()
            table._tbl.addprevious(gap._p)
            gap.paragraph_format.space_before = Pt(0)
            gap.paragraph_format.space_after = Pt(0)
            gap.paragraph_format.line_spacing = SECTION_GAP


SECTION_FIELDS = {
    "additional project details": "additional_details",
    "education": "education",
    "educational qualifications": "education",
    "professional achievements/awards": "achievements",
    "awards": "achievements",
    "achievements": "achievements",
    "professional achievements": "achievements",
    "total experience": "total_experience",
}


def section_field(table):
    if len(table.rows) == 2 and len(table.rows[1]._tr.tc_lst) == 1:
        label = _cell(table, 0).text.strip().rstrip(":").casefold()
        return SECTION_FIELDS.get(re.sub(r"\s*/\s*", "/", label))


def section_values(resume, field, additional_details=()):
    if field == "additional_details":
        return additional_details
    if field == "total_experience":
        return [resume.total_experience] if resume.total_experience else []
    return getattr(resume, field)


def check_rendered_content(path, resume, expected_sections, additional_details=()):
    """Reopen the staged Word package and check the actual destination cells."""
    def check(label, actual, expected):
        if actual != expected:
            raise ValueError(f"Generated document failed content verification for {label}.")

    doc = Document(path)
    profile, *remaining = doc.tables
    tables = []
    found_sections = []
    for table in remaining:
        if field := section_field(table):
            found_sections.append(field)
            check(field, _cell(table, 1).text, "\n".join(section_values(resume, field, additional_details)))
        else:
            tables.append(table)
    check("optional sections", sorted(found_sections), sorted(expected_sections))
    check("section and project table count", len(tables),
          bool(resume.technical_skills) + bool(resume.certifications) + len(resume.projects))
    check("candidate name", _cell(profile, 0).text.strip(), resume.full_name.strip())
    summary = list(_summary_items(resume.profile_summary))
    check("profile row count", len(profile.rows), 1 + bool(summary))
    if summary:
        check("profile summary", [p.text for p in _cell(profile, 1).paragraphs[1:]], summary)
    remaining = iter(tables)
    if resume.technical_skills:
        check("technical skills", _cell(next(remaining), 1).text,
              "\n".join(v for k, vs in resume.technical_skills.items() for v in (k, *vs) if v))
    if resume.certifications:
        check("certifications", _cell(next(remaining), 1).text, "\n".join(resume.certifications))
    for i, (table, project) in enumerate(zip(remaining, resume.projects), 1):
        for row, col, label, value in (
            (0, 0, "organization", f"Name of the Project/Organization: {project.organization_name}".rstrip()),
            (1, 1, "description", " ".join(project.description.split())),
            (2, 1, "duration", display_duration(project.duration)),
            (2, 3, "title", project.project_title.strip()),
            (3, 1, "role", project.role.strip()),
            (4, 1, "responsibilities", "\n".join(_items(project.responsibilities))),
        ):
            check(f"project {i} {label}", _cell(table, row, col).text, value)


def populate_coforge_document(data, template_path, output_path, *, additional_details=()):
    data = CoforgeResumeSchema.model_validate(data)
    resume = display_resume(data)
    resume.projects = [
        p for p in resume.projects
        if any((p.organization_name, p.project_title, p.role, display_duration(p.duration), p.description))
        or any(_items(p.responsibilities))
    ]
    resume.projects.sort(key=lambda project: project_date_key(project.duration), reverse=True)
    additional_details = without_contacts(data, list(additional_details))
    output = Path(output_path)
    if Path(template_path).resolve() == output.resolve():
        raise ValueError("Choose an output path distinct from the master template")
    doc = Document(template_path)
    doc.core_properties.author = "Coforge"
    doc.core_properties.last_modified_by = "Coforge"
    doc.core_properties.title = f"{resume.full_name} - Coforge Resume"
    _remove_empty_header_footer_tables(doc)
    tables = []
    numbers = _bullets(doc)
    sections = {}
    for table in doc.tables:
        if field := section_field(table):
            sections[field] = table
        else:
            tables.append(table)
    profile, skills, certifications, master = tables
    last_table = doc.tables[-1]._tbl
    for field, heading in (("achievements", "Professional Achievements/Awards"),
                           ("education", "Educational Qualifications"),
                           ("additional_details", "Additional Project Details")):
        if section_values(resume, field, additional_details) and field not in sections:
            xml = deepcopy(certifications._tbl)
            for paragraph in xml.xpath(".//w:p"):
                paragraph.attrib.pop(qn("w14:paraId"), None)
                paragraph.attrib.pop(qn("w14:textId"), None)
            last_table.addnext(xml)
            last_table = xml
            sections[field] = Table(xml, certifications._parent)
            _write(_cell(sections[field], 0).paragraphs[0], heading)
    expected_sections = []
    for field, table in sections.items():
        values = section_values(resume, field, additional_details)
        if values:
            expected_sections.append(field)
            _fill(_cell(table, 1), ((item, "bullet") for item in values), numbers)
        else:
            table._tbl.getparent().remove(table._tbl)

    _write(_cell(profile, 0).paragraphs[0], "  " + resume.full_name)
    summary = list(_summary_items(resume.profile_summary))
    if summary:
        _fill(_cell(profile, 1), ((s, "bullet") for s in summary), numbers, keep=1)
    else:
        profile._tbl.remove(profile.rows[1]._tr)
    entries = []
    for category, items in resume.technical_skills.items():
        category = category.strip()
        if category:
            entries.append((category, "category"))
        entries.extend((item, "skill") for item in items)
    if entries:
        _fill(_cell(skills, 1), entries, numbers)
    else:
        skills._tbl.getparent().remove(skills._tbl)
    if resume.certifications:
        _fill(_cell(certifications, 1), ((s, "bullet") for s in resume.certifications), numbers)
    else:
        certifications._tbl.getparent().remove(certifications._tbl)

    for index, project in enumerate(resume.projects):
        xml = deepcopy(master._tbl)
        if index:
            for paragraph in xml.xpath(".//w:p"):
                paragraph.attrib.pop(qn("w14:paraId"), None)
                paragraph.attrib.pop(qn("w14:textId"), None)
        master._tbl.addprevious(xml)
        table = Table(xml, master._parent)
        header = _cell(table, 0).paragraphs[0]
        role = project.role.strip()
        _write(header, f"Name of the Project/Organization: {project.organization_name}".rstrip())
        for row, col, value in [(1, 1, " ".join(project.description.split())),
                                (2, 1, display_duration(project.duration)),
                                (2, 3, project.project_title.strip()), (3, 1, role)]:
            _write(_cell(table, row, col).paragraphs[0], value)
        _fill(_cell(table, 4, 1), ((s, "bullet") for s in _items(project.responsibilities)), numbers)
    master._tbl.getparent().remove(master._tbl)
    _flow_layout(doc, bool(resume.projects))
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, suffix=".tmp", delete=False) as temp:
        path = Path(temp.name)
    try:
        # python-docx timestamps each ZIP member with the current wall clock.
        package = BytesIO()
        doc.save(package)
        with ZipFile(package) as source, ZipFile(path, "w") as target:
            for member in source.infolist():
                content = source.read(member)
                member.date_time = (1980, 1, 1, 0, 0, 0)
                target.writestr(member, content)
        check_rendered_content(path, resume, expected_sections, additional_details)
        path.replace(output)
    finally:
        path.unlink(missing_ok=True)
    return output
