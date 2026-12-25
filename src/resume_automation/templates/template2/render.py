"""Fill the supplied universal Word master using its own paragraphs and runs."""

import re
from copy import deepcopy
from itertools import chain
from pathlib import Path
from tempfile import NamedTemporaryFile

from docx import Document
from docx.oxml.ns import qn
from docx.shared import Inches
from docx.text.paragraph import Paragraph

from resume_automation.compat.table.template_engine import _items
from resume_automation.compat.universal.mapping import MARK, PROJECTS, mask
from resume_automation.core.evidence.overviews import WORK_ITEMS
from resume_automation.core.evidence.summary import summary_items
from resume_automation.templates.education import format_education
from resume_automation.templates.template2.presentation import (
    display_duration,
    display_resume,
    project_date_key,
)

INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def word_text(value):
    # Match the layout-aware PDF reader's treatment of encoded hyphens.
    value = value.replace("\x02", "-").replace("\ufffe", "-")
    return INVALID_XML.sub("", value)


def bullets(key, values):
    return [(key, clean) for value in values if (clean := mask(value))]


def project_contributions(project):
    """Use Template 1's bullet boundaries and support saved contribution groups."""
    groups = project.contribution_groups
    if not groups:
        return [("project_1_contribution_1", text) for text in _items(project.responsibilities)]

    headings = {mask(group.heading).casefold().rstrip(" :") for group in groups}
    seen = set()
    items = []
    for value in chain(project.responsibilities, *(group.items for group in groups)):
        text = MARK.sub("", mask(value))
        label, colon, remainder = text.partition(":")
        if label.casefold().strip() in headings or re.fullmatch(WORK_ITEMS, label.strip(), re.I):
            text = remainder.strip() if colon else ""
        key = text.casefold().rstrip(".")
        if key and key not in seen:
            seen.add(key)
            items.append(("project_1_contribution_1", text))
    return items


def project_entries(projects, additional_details):
    entries = bullets("project_1_contribution_1", additional_details)
    number = 0
    for project in sorted(projects, key=lambda p: project_date_key(p.duration), reverse=True):
        duration = (display_duration(project.duration) or project.duration).replace(" - ", " – ")
        title = project.project_title.strip()
        description = " ".join(project.description.split())
        duties = project_contributions(project)
        if not any((title, project.organization_name, duration, project.role, description, duties)):
            continue
        number += 1
        if project.show_employer:
            organization = [("project_1_client", label, value) for label, value in
                            (("Employer: ", project.employer), ("Client: ", project.client)) if value]
        else:
            organization = [("project_1_client", "Client: ", project.organization_name)]
        entries.extend([
            ("project_1_name", f"Project {number}: ", title),
            *organization,
            ("project_1_duration", "Duration: ", duration),
            ("project_1_role", "Role: ", project.role.strip()),
            ("project_1_description", "Project Description: ", description),
            ("Key Contributions:",),
            *duties,
        ])
        for child in project.sub_projects:
            entries.append(("project_1_name", "Sub-project: ", child.title or child.client))
            for style, label, value in (
                ("project_1_client", "Client: ", child.client),
                ("project_1_duration", "Duration: ", child.duration),
                ("project_1_role", "Role: ", child.role),
                ("project_1_description", "Project Description: ", child.description),
            ):
                if value:
                    entries.append((style, label, value))
            for responsibility in child.responsibilities:
                entries.extend(("project_1_contribution_1", line) for line in responsibility.splitlines())
    return entries


def _prepare_bookmarks(body, header, keep_bookmarks):
    if not keep_bookmarks:
        # Word for the web displays template field markers as blue flags in Editing view.
        for root in (body, header):
            for mark in root.xpath(".//w:bookmarkStart | .//w:bookmarkEnd"):
                mark.getparent().remove(mark)
        return

    # Repeated fields need distinct bookmark names and IDs in the universal layout.
    last_id = max(map(int, header.xpath(".//w:bookmarkStart/@w:id")), default=0)
    pairs = zip(body.xpath("w:p/w:bookmarkStart"), body.xpath("w:p/w:bookmarkEnd"), strict=True)
    for bookmark_id, (start, end) in enumerate(pairs, last_id + 1):
        start.set(qn("w:id"), str(bookmark_id))
        end.set(qn("w:id"), str(bookmark_id))
        start.set(qn("w:name"), f"{start.get(qn('w:name'))}_{bookmark_id}")


def write_document(data, template_path, output_path, *, additional_details=(), project_heading=PROJECTS,
                   keep_bookmarks=True):
    resume = display_resume(data)
    doc = Document(template_path)
    body = doc.element.body
    prototypes = {}
    for paragraph in doc.paragraphs:
        # The master names each example field with a Word bookmark.
        bookmarks = paragraph._p.xpath("w:bookmarkStart/@w:name")
        key = bookmarks[0] if bookmarks else paragraph.text
        prototypes[key] = paragraph._p
        body.remove(paragraph._p)

    # Continuation pages retain the selected master's static header.
    continuation_text = doc.sections[0].header._element.xpath(".//w:t/text()")
    header = doc.sections[0].first_page_header._element
    name_node, = header.xpath(".//w:t[text()='[CANDIDATE NAME]']")
    name = word_text(mask(resume.full_name)).strip() or "Candidate Profile"
    name_node.text = name
    doc.core_properties.title = name
    expected = []

    def emit(key, *parts):
        node = deepcopy(prototypes[key])
        body.sectPr.addprevious(node)
        paragraph = Paragraph(node, doc)
        if key == "project_1_contribution_1" and parts and re.match(r"\d+[.)]\s", parts[0]):
            paragraph._p.get_or_add_pPr().get_or_add_numPr().get_or_add_numId().val = 0
            paragraph.paragraph_format.left_indent = Inches(0.5)
        if parts:
            parts = tuple(map(word_text, parts))
            for run, value in zip(paragraph.runs, parts, strict=True):
                run.text = value
        expected.append((paragraph.style.name, "".join(parts) if parts else key))

    def section(title, entries, *heading):
        if entries:
            emit(title, *heading)
            for entry in entries:
                emit(*entry)

    section("Professional Summary:", bullets("professional_summary", summary_items(resume.profile_summary)))

    section("CERTIFICATIONS", bullets("certification_1", resume.certifications))
    skill_entries = []
    for category, skills in resume.technical_skills.items():
        values = ", ".join(filter(None, map(mask, skills)))
        if values:
            skill_entries.append(("skill_1_category", mask(category) or "Technical Skills", ": ", values))
    section("TECHNICAL SKILLS", skill_entries)
    section(project_heading, project_entries(resume.projects, additional_details))
    section("KEY ACHIEVEMENTS", bullets("achievement_1", resume.achievements))
    section("Education:", bullets("education_1", format_education(resume.education)))
    _prepare_bookmarks(body, header, keep_bookmarks)

    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as temp:
        staged = Path(temp.name)
    try:
        doc.save(staged)
        checked = Document(staged)
        actual = [(p.style.name, p.text) for p in checked.paragraphs]
        layout = checked.sections[0]
        header_names = layout.first_page_header._element.xpath(".//w:t/text()")
        if (actual != expected or not layout.different_first_page_header_footer or header_names != [name]
                or layout.header._element.xpath(".//w:t/text()") != continuation_text):
            raise ValueError("The saved universal resume differs from the populated template.")
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)
    return target
