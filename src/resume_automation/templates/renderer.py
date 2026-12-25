"""Render both branded masters from one ordered stream of canonical facts."""

import re
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZipFile

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, Twips
from docx.table import Table
from docx.text.paragraph import Paragraph

from resume_automation.compat.table.presentation import (
    DATE_RANGE,
    display_duration,
    project_date_key,
    without_contacts,
)
from resume_automation.compat.table.template_engine import (
    _bullets,
    _cell,
    _fill,
    _flow_layout,
    _remove_empty_header_footer_tables,
    _write,
)
from resume_automation.core.schema import Resume
from resume_automation.templates.education import format_education
from resume_automation.templates.template2.render import word_text

ROLE_WORDS = re.compile(
    r"\b(?:junior|senior|principal|staff|lead|chief|software|technical|platform|quality|"
    r"assurance|reporting|integration|data|engineer|developer|analyst|architect|"
    r"consultant|manager|director|specialist|tester|administrator)\b", re.I,
)


def lines(items):
    for item in items:
        for line in item.splitlines():
            clean = re.sub(r"^(?:(?:[•●▪➢☐☑✓✔*]|-(?=\s))\s*)+", "", line.strip()).strip()
            if clean:
                yield clean


def assignments(resume):
    for index, parent in enumerate(sorted(resume.projects, key=lambda p: project_date_key(p.duration),
                                          reverse=True), 1):
        for child_index, project in enumerate((parent, *parent.sub_projects)):
            fields = [(label, value) for label, value in (
                ("Employer", getattr(project, "employer", "")), ("Client", project.client),
                ("Duration", display_duration(project.duration).replace(" - ", " – ")
                 if DATE_RANGE.fullmatch(project.duration) else project.duration),
                ("Role", ROLE_WORDS.sub(lambda m: m[0].capitalize(), project.role)),
                ("Project Description", project.description),
            ) if value]
            duties = list(lines(project.responsibilities))
            if project.title or fields or duties or (not child_index and parent.sub_projects):
                label = "Sub-project" if child_index else f"Project {index}"
                yield label, project.title, fields, duties


def sections(resume):
    skills = [f"{category}: {values}" if category else values for category, items in resume.skills.items()
              if (values := ", ".join(lines(items)))]
    for heading, values in (
        ("Professional Summary", resume.summary), ("Certifications", resume.certifications),
        ("Technical Skills", skills), ("Total Experience", [resume.total_experience]),
        ("Project Experience", list(assignments(resume))), ("Key Achievements", resume.achievements),
        ("Education", format_education(resume.education)), ("Languages", [", ".join(lines(resume.languages))]),
        ("Additional Information", resume.additional_info),
    ):
        entries = values if heading == "Project Experience" else list(lines(values))
        if entries:
            yield heading, entries


def stationery(doc, resume):
    body = doc.element.body
    prototypes = {}
    for p in doc.paragraphs:
        keys = p._p.xpath("w:bookmarkStart/@w:name")
        prototypes[keys[0] if keys else p.text] = p._p
        body.remove(p._p)
    header = doc.sections[0].first_page_header._element
    header.xpath(".//w:t[text()='[CANDIDATE NAME]']")[0].text = resume.candidate_name

    def emit(key, *parts, keep=False):
        node = deepcopy(prototypes[key])
        body.sectPr.addprevious(node)
        p = Paragraph(node, doc)
        for run, value in zip(p.runs, parts, strict=True):
            run.text = word_text(value)
        p.paragraph_format.keep_with_next = keep
        p.paragraph_format.keep_together = True
        if re.match(r"^\d+[.)]\s", p.text):
            node.get_or_add_pPr().get_or_add_numPr().get_or_add_numId().val = 0

    for heading, entries in sections(resume):
        emit("Professional Summary:", heading + ":", keep=True)
        if heading != "Project Experience":
            for index, entry in enumerate(entries):
                keep = index == 0 and len(entries) > 1
                if heading == "Technical Skills":
                    category, separator, values = entry.partition(": ")
                    if separator and category in resume.skills:
                        emit("skill_1_category", category, separator, values, keep=keep)
                        continue
                emit("professional_summary", entry, keep=keep)
            continue
        for label, title, fields, duties in entries:
            emit("project_1_name", label + (": " if title else ""), title, keep=True)
            for index, (field, value) in enumerate(fields):
                emit("project_1_client", field + ": ", value, keep=index < len(fields) - 1 or bool(duties))
            if duties:
                emit("Key Contributions:", "Key Contributions:", keep=True)
            for index, duty in enumerate(duties):
                emit("project_1_contribution_1", duty, keep=index == 0 and len(duties) > 1)
    for root in (body, header):
        for mark in root.xpath(".//w:bookmarkStart | .//w:bookmarkEnd"):
            mark.getparent().remove(mark)


def _align_table(table, width):
    # Writer and Word can prefer different width hints. Keep the fixed grid,
    # spanning cells and preferred table width in agreement.
    props = table._tbl.tblPr
    for indent in props.xpath("./w:tblInd"):
        props.remove(indent)
    preferred = props.xpath("./w:tblW")[0]
    preferred.set(qn("w:type"), "dxa")
    preferred.set(qn("w:w"), str(width))
    widths = [col.width.twips for col in table.columns]
    widths[-1] += width - sum(widths)
    table.columns[-1].width = Twips(widths[-1])
    for row in table.rows:
        start = 0
        for cell in row._tr.tc_lst:
            end = start + cell.grid_span
            cell.width = Twips(sum(widths[start:end]))
            start = end


def _table_skills(table, skills, numbers):
    entries = []
    for category, items in skills.items():
        items = list(lines(items))
        if not items:
            continue
        if category:
            entries.append((category, "category"))
        entries.extend((item, "skill") for item in items)
    # Use the master's borderless body cells so the list can flow across
    # pages without introducing visible grid lines between entries.
    prototype = table.rows[1]._tr
    table._tbl.remove(prototype)
    category_rows = []
    for entry in entries:
        table._tbl.append(deepcopy(prototype))
        _fill(_cell(table, -1), [entry], numbers)
        if entry[1] == "category":
            category_rows.append(table.rows[-1])
    bottom = table._tbl.xpath("./w:tblPr/w:tblBorders/w:bottom")
    cell_bottom = _cell(table, -1)._tc.xpath("./w:tcPr/w:tcBorders/w:bottom")
    if bottom and cell_bottom:
        cell_bottom[0].getparent().replace(cell_bottom[0], deepcopy(bottom[0]))
    return category_rows


def _table_project(table, fields, duties, numbers):
    description, paired, role, responsibilities = [row._tr for row in table.rows[1:]]
    for row in table.rows[1:]:
        table._tbl.remove(row._tr)

    values = dict(fields)
    keep_rows = []

    def add_row(prototype, *texts):
        table._tbl.append(deepcopy(prototype))
        for index, value in enumerate(texts):
            _write(_cell(table, -1, index).paragraphs[0], value)
        keep_rows.append(table.rows[-1])

    if value := values.get("Project Description"):
        add_row(description, "Description", value)

    # The project title stays in the caption. Use the second field pair for
    # the existing organization label when both it and Duration are present.
    duration = values.get("Duration")
    companion = next((label for label in ("Client", "Employer") if label in values), None)
    for label in ("Employer", "Client"):
        if label in values and not (duration and label == companion):
            add_row(role, label, values[label])
    if duration:
        if companion:
            add_row(paired, "Duration", duration, companion, values[companion])
        else:
            add_row(role, "Duration", duration)
    if value := values.get("Role"):
        add_row(role, "Role", value)
    # Separate rows let Writer break between duties. Hide the seams on both
    # sides and leave continuation labels blank, even across a page break.
    for index, duty in enumerate(duties):
        table._tbl.append(deepcopy(responsibilities))
        _write(_cell(table, -1).paragraphs[0], "My Responsibilities" if index == 0 else "")
        kind = "plain" if re.match(r"^\d+[.)]\s", duty) else "bullet"
        _fill(_cell(table, -1, 1), [(duty, kind)], numbers)
        for edge, internal in (("top", index > 0), ("bottom", index < len(duties) - 1)):
            if internal:
                for border in table.rows[-1]._tr.xpath(f"./w:tc/w:tcPr/w:tcBorders/w:{edge}"):
                    border.set(qn("w:val"), "nil")
    return keep_rows


def table_layout(doc, resume):
    profile, section, _, project = doc.tables[:4]
    width = section.columns[0].width.twips
    for prototype in (profile, section, project):
        _align_table(prototype, width)
    # Writer offsets the entire grid by half the first cell's side border.
    # Let the project caption inherit the same outer borders as the other bars.
    for border in _cell(project, 0)._tc.xpath("./w:tcPr/w:tcBorders/*[self::w:left or self::w:right]"):
        border.getparent().remove(border)
    heading = next(p for p in doc.paragraphs if p.text.strip() == "Project Experience")
    for p in doc.paragraphs:
        if p.text.strip():
            doc.element.body.remove(p._p)
    for table in doc.tables:
        doc.element.body.remove(table._tbl)

    def copy_table(master):
        node = deepcopy(master._tbl)
        doc.element.body.sectPr.addprevious(node)
        return Table(node, master._parent)

    name = copy_table(profile)
    name._tbl.remove(name.rows[1]._tr)
    _write(_cell(name, 0).paragraphs[0], resume.candidate_name)
    numbers = _bullets(doc)
    keep_rows = []
    for title, entries in sections(resume):
        if title != "Project Experience":
            table = copy_table(section)
            _write(_cell(table, 0).paragraphs[0], title)
            keep_rows.append(table.rows[0])
            if title == "Technical Skills":
                keep_rows.extend(_table_skills(table, resume.skills, numbers))
                continue
            row = table.rows[1]._tr
            table._tbl.remove(row)
            for index, entry in enumerate(entries):
                table._tbl.append(deepcopy(row))
                kind = "plain" if title == "Total Experience" or re.match(r"^\d+[.)]\s", entry) else "bullet"
                _fill(_cell(table, -1), [(entry, kind)], numbers)
                if title == "Certifications" and index < len(entries) - 1:
                    keep_rows.append(table.rows[-1])
            continue
        doc.element.body.sectPr.addprevious(heading._p)
        for label, project_title, fields, duties in entries:
            table = copy_table(project)
            caption = "Name of the Project/Organization" if project_title and label.startswith("Project ") else label
            _write(_cell(table, 0).paragraphs[0], caption + (": " + project_title if project_title else ""))
            metadata = _table_project(table, fields, duties, numbers)
            project_rows = [table.rows[0], *metadata]
            keep_rows.extend(project_rows if duties else project_rows[:-1])
    _remove_empty_header_footer_tables(doc)
    _flow_layout(doc, bool(resume.projects))
    heading.paragraph_format.keep_with_next = True
    for table in doc.tables:
        for row in table.rows:
            row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
    for row in keep_rows:
        for cell in row.cells:
            for p in cell.paragraphs:
                p.paragraph_format.keep_with_next = True
                p.paragraph_format.keep_together = True
    for p in doc.paragraphs:
        if not p.text and not p._p.xpath(".//w:drawing"):
            p.paragraph_format.line_spacing = Pt(6)


def write_canonical(data, master, destination, *, table):
    resume = Resume.model_validate(data)
    resume = Resume.model_validate(without_contacts(resume, resume.model_dump(exclude={"email", "phone"})))
    resume.candidate_name = word_text(resume.candidate_name).strip() or "Candidate Profile"
    destination = Path(destination)
    if Path(master).resolve() == destination.resolve():
        raise ValueError("Choose an output path distinct from the master")
    doc = Document(master)
    (table_layout if table else stationery)(doc, resume)
    doc.core_properties.title = resume.candidate_name
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, delete=False) as temp:
        staged = Path(temp.name)
    try:
        package = BytesIO()
        doc.save(package)
        with ZipFile(package) as source, ZipFile(staged, "w") as target:
            for member in source.infolist():
                content = source.read(member)
                member.date_time = (1980, 1, 1, 0, 0, 0)
                target.writestr(member, content)
        staged.replace(destination)
    finally:
        staged.unlink(missing_ok=True)
    return destination
