"""Application-level preparation for the pinned Template 1 renderer."""

import logging
from dataclasses import replace

from resume_automation_template1.extraction import _read_pdf_text, _repair_pdf_bullet_wraps, repair_titles
from resume_automation_template1.presentation import DATE_RANGE
from resume_automation_template1.schema import CoforgeResumeSchema, ProjectBlock
from resume_automation_template1.studio import conversion as original

from .experience import consolidate_projects, missing_entries, work_heading
from .template1_projects import reconcile_project_list
from .template1_sources import load_source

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
        raw = original.extract_source(replace(source, text=_INSTRUCTIONS + source.text))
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


def render_document(suffix, content, folder, template):
    source = load_source(suffix, content)
    # The pinned PDF reader can fold a new role into the previous responsibility.
    # Restore those boundaries from native lines without replacing OCR text.
    if suffix == ".pdf" and not source.warnings and any(
        line.startswith("•") and "|" in line and DATE_RANGE.search(line) for line in source.text.splitlines()
    ):
        lines = _read_pdf_text(content).splitlines()
        source.text = _repair_pdf_bullet_wraps("\n".join(
            ("\n" if work_heading(line) or ("|" in line and DATE_RANGE.search(line)) else "") + line
            for line in lines
        ))
    resume = extract_source(source)
    details = []
    coverage = original.source_coverage(resume, source, repair=True, additional_details=details)
    if not any((resume.profile_summary, resume.projects, resume.technical_skills, resume.certifications,
                resume.education, resume.achievements, details)):
        raise original.BatchError("Insufficient resume content was recognized. Supply a clearer original.")
    warnings = original.verify(resume, source, coverage)
    if not resume.full_name.strip():
        resume.full_name = "Candidate Profile"
    document = original.populate_coforge_document(
        resume, template, folder / original.resume_filename(resume), additional_details=details,
    )
    return document, len(warnings)


def convert(suffix, content, folder, template):
    document, warnings = render_document(suffix, content, folder, template)
    try:
        preview = original.render_preview(document, folder)
    except Exception as exc:
        logging.getLogger(__name__).warning("Preview unavailable error_type=%s", type(exc).__name__)
        preview = None
    return original.Result(document, preview, warnings)
