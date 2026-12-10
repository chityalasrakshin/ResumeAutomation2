"""Fill the supplied universal Word master using its own paragraphs and runs."""

import re
from copy import deepcopy
from itertools import chain
from pathlib import Path
from tempfile import NamedTemporaryFile

from docx import Document
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

from .evidence.overviews import WORK_ITEMS
from .evidence.summary import summary_items
from .mapping import MARK, mask
from .presentation import display_duration, display_resume, project_date_key

INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def word_text(value):
    # Match the layout-aware PDF reader's treatment of encoded hyphens.
    value = value.replace("\x02", "-").replace("\ufffe", "-")
    return INVALID_XML.sub("", value)


def bullets(key, values):
    return [(key, clean) for value in values if (clean := mask(value))]


def project_contributions(project):
    """Keep source order and recover any bullets stored only in a named group."""
    groups = project.contribution_groups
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


def project_entries(projects, additional_details, *, employment=False):
    entries = bullets("project_1_contribution_1", additional_details)
    number = 0
    for project in sorted(projects, key=lambda p: project_date_key(p.duration), reverse=True):
        duration = display_duration(project.duration).replace(" - ", " – ") or project.duration
        employer = project.employer or (project.organization_name if not project.client else "")
        fields = [(label, mask(value)) for label, value in (
            ("Client", project.client), ("Organization", employer), ("Role", project.role),
            ("Duration", duration), ("Domain", project.domain), ("Environment", project.environment),
        )]
        title = "" if project.descriptive_title else mask(project.project_title)
        description = mask(project.description)
        duties = project_contributions(project)
        if not (title or description or duties or any(value for _, value in fields)):
            continue
        number += 1
        if employment:
            entries.append(("project_1_name", "Organization: ", mask(employer)))
        else:
            entries.append(("project_1_name", f"Project {number}: ", title))
        entries.extend(("project_1_" + label.lower(), label + ": ", value) for label, value in fields
                       if not employment or (value and label != "Organization"))
        if project.project_type:
            entries.append(("project_1_domain", "Project Type: ", mask(project.project_type)))
        if description or not employment:
            entries.append(("project_1_description", "Project Description: ", description))
        if duties:
            entries.append(("Key Contributions:",))
            entries.extend(duties)
    return entries


def write_document(data, template_path, output_path, *, additional_details=()):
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

    header = doc.sections[0].first_page_header._element
    name_node, = header.xpath(".//w:t[text()='[CANDIDATE NAME]']")
    name = word_text(mask(resume.full_name)).strip() or "Candidate Profile"
    name_node.text = name
    doc.core_properties.title = name
    expected = []
    bookmark_id = max(map(int, header.xpath(".//w:bookmarkStart/@w:id")), default=0)

    def emit(key, *parts):
        nonlocal bookmark_id
        node = deepcopy(prototypes[key])
        # Keep the master's run boundaries in Writer. Every cloned field needs
        # its own bookmark pair, including repeated skills and contributions.
        for start, end in zip(node.xpath("w:bookmarkStart"), node.xpath("w:bookmarkEnd"), strict=True):
            bookmark_id += 1
            start.set(qn("w:id"), str(bookmark_id))
            end.set(qn("w:id"), str(bookmark_id))
            start.set(qn("w:name"), f"{start.get(qn('w:name'))}_{bookmark_id}")
        body.sectPr.addprevious(node)
        paragraph = Paragraph(node, doc)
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
    employment = resume.employment_history and bool(resume.projects) and all(
        p.employer and p.role and p.duration and not (p.project_title or p.project_type) for p in resume.projects)
    work = project_entries(resume.projects, additional_details, employment=employment)
    if employment:
        section("Projects Details:", work, "Professional Experience:")
    else:
        section("Projects Details:", work)
    section("KEY ACHIEVEMENTS", bullets("achievement_1", resume.achievements))
    section("Education:", bullets("education_1", resume.education))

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
                or layout.header._element.xpath(".//w:t/text()")):
            raise ValueError("The saved universal resume differs from the populated template.")
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)
    return target
