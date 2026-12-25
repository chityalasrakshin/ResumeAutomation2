"""Application-level preparation for the pinned Template 1 renderer."""

import logging
import re
from dataclasses import replace
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from docx import Document
from docx.shared import Inches

from resume_automation.compat.table.extraction import extract_source as extract_table_source
from resume_automation.compat.table.extraction import repair_titles
from resume_automation.compat.table.presentation import display_duration, project_date_key, resume_filename
from resume_automation.compat.table.schema import CoforgeResumeSchema, ProjectBlock
from resume_automation.compat.table.template_engine import populate_coforge_document
from resume_automation.core.experience import consolidate_projects, missing_entries
from resume_automation.templates.preview import Result, render_preview
from resume_automation.templates.template1.projects import reconcile_project_list

_INSTRUCTIONS = (
    "Include every distinct work assignment as a project, including additional, other, earlier, "
    "short or nontechnical experience anywhere in the resume. Keep entries even with no title, "
    "dates or duties. Leave unsupported fields empty. Do not duplicate parent employment for "
    "projects already listed. When a brief list repeats a detailed project, use the detailed "
    "entry and its dates once. Put heading dates in duration, outside project_title. Keep "
    "distinct assignments from Additional Projects even if numbering restarts.\n\nResume evidence:\n"
)


def extract_source(source, extractor=None):
    if extractor is None:
        raw = extract_table_source(replace(source, text=_INSTRUCTIONS + source.text))
    else:
        raw = extractor(source)
    resume = CoforgeResumeSchema.model_validate(raw)
    additions = [ProjectBlock(**vars(entry)) for entry in missing_entries(resume.projects, (source.text, source.pdf_text))]
    pending = [project for project in additions if not project.project_title and project.responsibilities]
    if pending and extractor is None:
        repair_titles(resume.model_copy(update={"projects": pending}), source)
    resume.projects = consolidate_projects(resume.projects, additions)
    reconcile_project_list(resume.projects, source, additions)
    return resume


def render_table(data, template, destination, *, additional_details=()):
    if hasattr(data, "candidate_name") or isinstance(data, dict) and "candidate_name" in data:
        from resume_automation.templates.renderer import write_canonical
        return write_canonical(data, template, destination, table=True)
    # Keep ordinary outputs byte-for-byte compatible. Apply the extra hierarchy
    # and year-only periods only when the fixed master has no equivalent field.
    numbered = re.compile(r"\d+[.)]\s")
    if not any((p.duration and not display_duration(p.duration))
               or any(b.startswith("Sub-project: ") or numbered.match(b) for b in p.responsibilities)
               for p in data.projects):
        return populate_coforge_document(data, template, destination, additional_details=additional_details)

    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as tmp:
        staged = Path(tmp) / destination.name
        populate_coforge_document(data, template, staged, additional_details=additional_details)
        doc = Document(staged)
        tables = [t for t in doc.tables if t.cell(0, 0).text.startswith("Name of the Project/Organization:")]
        projects = sorted(data.projects, key=lambda p: project_date_key(p.duration), reverse=True)
        for table, project in zip(tables, projects, strict=True):
            if project.duration and not display_duration(project.duration):
                table.cell(2, 1).paragraphs[0].add_run(project.duration)
            nested = False
            for paragraph in table.cell(4, 1).paragraphs:
                if paragraph.text.startswith("Sub-project: "):
                    nested = True
                    for run in paragraph.runs:
                        run.bold = True
                elif numbered.match(paragraph.text):
                    paragraph._p.get_or_add_pPr().get_or_add_numPr().get_or_add_numId().val = 0
                    paragraph.paragraph_format.left_indent = Inches(0.75 if nested else 0.5)
                elif nested:
                    paragraph.paragraph_format.left_indent = Inches(0.5)
        doc.save(staged)
        staged.replace(destination)
    return destination


def render_document(suffix, content, folder, template):
    from resume_automation.core.cache import cached_resume
    from resume_automation.templates.fields import canonical_filename

    resume, issues = cached_resume(suffix, content, require_primary=True)
    document = render_table(resume, template, folder / canonical_filename(resume, resume_filename))
    return document, len(issues)


def convert(suffix, content, folder, template):
    document, warnings = render_document(suffix, content, folder, template)
    try:
        with TemporaryDirectory() as tmp:
            rendered = render_preview(document, Path(tmp), template2_overrides=False)
            preview = Path(folder) / rendered.name
            copyfile(rendered, preview)
    except Exception as exc:
        logging.getLogger(__name__).warning("Preview unavailable error_type=%s", type(exc).__name__)
        preview = None
    return Result(document, preview, warnings)
