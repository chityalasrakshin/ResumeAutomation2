"""Project the canonical contract onto the existing Word masters."""

from resume_automation.compat.table.schema import CoforgeResumeSchema as TableResume
from resume_automation.compat.universal.schema import CoforgeResumeSchema as UniversalResume

LAYOUT_VERSION = 3


def canonical_filename(data, fallback):
    # Older checkpoints pass the historical renderer model.
    if isinstance(data, dict) and "candidate_name" in data:
        from resume_automation.core.schema import Resume
        data = Resume.model_validate(data)
    if hasattr(data, "candidate_name"):
        from resume_automation.templates.template2.presentation import filename_from_role, without_contacts

        role = next((p.role for p in data.projects if p.role), "")
        return filename_from_role(without_contacts(data, data.candidate_name), without_contacts(data, role))
    return fallback(data)


def project_fields(project, table_layout):
    duties = [line for bullet in project.responsibilities for line in bullet.splitlines()]
    for child in project.sub_projects if table_layout else ():
        caption = " | ".join(filter(None, (child.title, child.client, child.role, child.duration)))
        duties.append("Sub-project: " + caption)
        if child.description:
            duties.append(child.description)
        duties.extend(line for bullet in child.responsibilities for line in bullet.splitlines())
    organization = " / ".join(dict.fromkeys(filter(None, (project.employer, project.client))))
    metadata = (
        {}
        if table_layout
        else dict(
            show_employer=True,
            employer=project.employer,
            client=project.client,
            sub_projects=[s.model_dump() for s in project.sub_projects],
        )
    )
    return dict(
        **metadata,
        organization_name=organization,
        project_title=project.title,
        role=project.role,
        duration=project.duration,
        description=project.description,
        responsibilities=duties,
    )


def render_fields(resume, table_layout):
    fields = dict(
        full_name=resume.candidate_name or "Candidate Profile",
        email=resume.email,
        phone=resume.phone,
        profile_summary=resume.summary,
        certifications=resume.certifications,
        technical_skills=resume.skills,
        achievements=resume.achievements,
        education=resume.education,
        total_experience=resume.total_experience,
        projects=[project_fields(project, table_layout) for project in resume.projects],
    )
    details = list(resume.additional_info)
    if resume.languages:
        details.append("Languages: " + ", ".join(resume.languages))
    model = TableResume if table_layout else UniversalResume
    return model.model_validate(fields), details
