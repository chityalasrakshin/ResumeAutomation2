"""Prepare source-backed data for unattended Template 2 conversion."""

from resume_automation.compat.table.coverage import source_coverage
from resume_automation.compat.universal.extraction import extract_source, recover_experience
from resume_automation.compat.universal.schema import CoforgeResumeSchema
from resume_automation.compat.universal.validation import verify
from resume_automation.core.errors import BatchError
from resume_automation.core.evidence.education import education_entries
from resume_automation.core.evidence.skill_lists import organize_skills
from resume_automation.core.evidence.source_parser import ProjectInventory as ProjectInventory
from resume_automation.core.evidence.source_parser import numbered_client_fields as numbered_client_fields
from resume_automation.core.evidence.source_parser import source_line as source_line
from resume_automation.core.evidence.source_parser import source_resume


def prepare_extracted(source, extractor, *, additional_details=None):
    """Reconcile extracted data with source evidence and collect review warnings."""
    resume = CoforgeResumeSchema.model_validate(extractor(source))
    if extractor is not extract_source:
        recover_experience(resume, source)
    coverage = source_coverage(resume, source, repair=True, additional_details=additional_details)
    warnings = verify(resume, source, coverage)
    return resume, coverage, warnings


def prepare_resume(source, extractor):
    if extractor is None:
        return prepare_source_only(source)

    details = []
    resume, _, warnings = prepare_extracted(source, extractor, additional_details=details)
    if not any((resume.profile_summary, resume.projects, resume.technical_skills, resume.certifications,
                resume.education, resume.achievements, details)):
        raise BatchError("Insufficient resume content was recognized. Supply a clearer original.")
    if not resume.full_name.strip():
        resume.full_name = "Candidate Profile"
    return resume, details, warnings


def prepare_source_only(source):
    text = source.text or source.pdf_text
    resume = source_resume(text)
    if not any((resume.full_name, resume.profile_summary, resume.certifications, resume.education,
                resume.achievements, resume.technical_skills, resume.projects)):
        raise BatchError("The file contains no identifiable resume content to place in the template.")
    resume.full_name = resume.full_name or "Candidate Profile"
    resume.education = education_entries(resume.education)
    resume = CoforgeResumeSchema.model_validate(resume.model_dump())
    resume.technical_skills = organize_skills(resume.technical_skills, text)
    details = []
    if any(project.client for project in resume.projects):
        # With explicit client projects present, publish unattributed duties separately.
        for project in list(resume.projects):
            if not project.responsibilities:
                continue
            has_project_metadata = any((
                project.project_title, project.role, project.duration, project.organization_name,
                project.client, project.employer, project.description, project.domain, project.location,
                project.environment, project.project_type, project.contribution_groups,
            ))
            if not has_project_metadata:
                details.extend(project.responsibilities)
                resume.projects.remove(project)
    return resume, details, [*source.warnings, "Used source-based extraction."]
