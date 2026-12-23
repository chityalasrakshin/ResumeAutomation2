"""Canonical gateway fixtures shared by integration tests for the three Word masters."""

import json
import os
from tempfile import TemporaryDirectory
from unittest.mock import patch

from resume_automation.core.schema import GatewayResume, Resume


def canonical_payload(data):
    if isinstance(data, str):
        data = json.loads(data)
    skills = data.get("technical_skills", {})
    if isinstance(skills, list):
        skills = {row["category"]: row["items"] for row in skills}
    projects = []
    for p in data.get("projects", []):
        projects.append(
            dict(
                title=p["project_title"],
                client=p.get("client") or p["organization_name"],
                employer=p.get("employer", ""),
                role=p["role"],
                duration=p.get("duration", ""),
                description=p.get("description", ""),
                responsibilities=p["responsibilities"],
            )
        )
    return Resume(
        candidate_name=data["full_name"],
        projects=projects,
        summary=data.get("profile_summary", []),
        skills=skills,
        certifications=data.get("certifications", []),
        email=data.get("email"),
        phone=data.get("phone"),
        education=data.get("education", []),
        achievements=data.get("achievements", []),
        total_experience=data.get("total_experience")
        if isinstance(data.get("total_experience"), str)
        else "",
    )


def canonical_json(data):
    resume = canonical_payload(data)
    rows = [dict(category=k, items=v) for k, v in resume.skills.items()]
    return GatewayResume(**{**resume.model_dump(), "skills": rows}).model_dump_json()


def isolate_cache(case):
    folder = TemporaryDirectory()
    case.addCleanup(folder.cleanup)
    env = patch.dict(os.environ, RESUME_CACHE_DIR=folder.name, RESUME_REPAIR_PASS="off")
    env.start()
    case.addCleanup(env.stop)
