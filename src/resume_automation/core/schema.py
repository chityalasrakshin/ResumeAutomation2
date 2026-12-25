"""Canonical resume schema and gateway wire contract."""


from pydantic import BaseModel, ConfigDict, Field

from resume_automation.compat.universal.schema import SkillCategory


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Assignment(Record):
    title: str = ""
    client: str = ""
    duration: str = ""
    role: str = ""
    description: str = ""
    responsibilities: list[str] = Field(default_factory=list)


class Project(Assignment):
    employer: str = ""
    sub_projects: list[Assignment] = Field(default_factory=list)


class ResumeSections(Record):
    candidate_name: str
    summary: list[str]
    certifications: list[str]
    skills: dict[str, list[str]]
    achievements: list[str]
    education: list[str]


class Resume(ResumeSections):
    projects: list[Project]
    languages: list[str] = Field(default_factory=list)
    additional_info: list[str] = Field(default_factory=list)
    email: str | None = None
    phone: str | None = None
    total_experience: str = ""


def from_extractor(payload):
    """Accept canonical payloads and the historical custom-extractor return contract."""
    if isinstance(payload, BaseModel):
        payload = payload.model_dump()
    if "full_name" not in payload:
        return Resume.model_validate(payload)
    from resume_automation.compat.universal.schema import CoforgeResumeSchema

    data = CoforgeResumeSchema.model_validate(payload)
    projects = [
        Project(
            title=p.project_title,
            employer=p.employer,
            client=p.client or p.organization_name,
            role=p.role,
            duration=p.duration,
            description=p.description,
            responsibilities=p.responsibilities,
            sub_projects=[s.model_dump() for s in p.sub_projects],
        )
        for p in data.projects
    ]
    return Resume(
        candidate_name=data.full_name,
        summary=data.profile_summary,
        certifications=data.certifications,
        skills=data.technical_skills,
        education=data.education,
        achievements=data.achievements,
        projects=projects,
        email=data.email,
        phone=data.phone,
        total_experience=data.total_experience,
    )


class GatewaySections(ResumeSections):
    skills: list[SkillCategory]


class GatewayResume(Resume):
    # Strict structured outputs require closed objects, so transmit the map as rows.
    skills: list[SkillCategory]


class RepairEdit(Record):
    target: str
    values: list[str]


class RepairPatch(Record):
    edits: list[RepairEdit]
