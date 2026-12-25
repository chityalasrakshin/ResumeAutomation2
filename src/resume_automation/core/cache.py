"""Persist one verified canonical extraction per file across CLI and Studio processes."""

import json
import logging
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path

from resume_automation.core.cleaning import clean_text
from resume_automation.core.extractor import request_repair, request_resume, request_sections
from resume_automation.core.schema import Resume, ResumeSections, from_extractor
from resume_automation.core.settings import strict_primary
from resume_automation.core.sources import load_source
from resume_automation.core.validation import repair_targets, verify_resume
from resume_automation.studio.config import Settings


@contextmanager
def transaction(digest):
    if not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("Invalid extraction cache key.")
    directory = Path(os.getenv("RESUME_CACHE_DIR") or Settings.load().directory / "canonical-v2")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if strict_primary():
        directory = directory / "strict-v2"
        directory.mkdir(exist_ok=True, mode=0o700)
    database = directory / (digest + ".sqlite")
    # One transaction per digest lets unrelated uploads proceed independently.
    # A worker failure releases the lock. Only verified, complete entries commit.
    with closing(sqlite3.connect(database, timeout=Settings.load().timeout)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS extraction (payload TEXT NOT NULL, issues TEXT NOT NULL, evidence TEXT NOT NULL)"
        )
        yield db


def cached_resume(suffix, content, extractor=None, *, require_primary=False):
    return _cached_resume(suffix, content, extractor, require_primary=require_primary)


def cached_pdf_sections(content):
    """Extract and verify six public sections using only PDF text at the gateway."""
    resume, issues = _cached_resume(".pdf", content, sections_only=True)
    return ResumeSections.model_validate(resume.model_dump(include=set(ResumeSections.model_fields))), issues


def _cached_resume(suffix, content, extractor=None, *, require_primary=False, sections_only=False):
    require_primary = require_primary or strict_primary()
    digest = sha256(content).hexdigest()
    if sections_only:
        digest = sha256(("pdf-sections-v1:" + digest).encode()).hexdigest()
    with transaction(digest) as db:
        row = db.execute("SELECT payload, issues FROM extraction").fetchone()
        if row:
            cached = Resume.model_validate_json(row[0])
            issues = json.loads(row[1])
            retry_identity = require_primary and "Review the candidate name." in issues
            retry_repair = strict_primary() and any(i.startswith("Repair failed") for i in issues)
            if not (retry_identity or retry_repair):
                return cached, issues
            db.execute("DELETE FROM extraction")
        include_images = not sections_only and os.getenv("RESUME_VISION", "off").strip().lower() in {"on", "1", "true", "yes"}
        source = load_source(suffix.lower(), content, preserve_layout=True, include_images=include_images)
        source.text = clean_text(source.text, preserve_skill_headings=True)
        if sections_only:
            resume = request_sections(source.text)
        elif extractor is not None:
            resume = from_extractor(extractor(source))
        else:
            evidence = (source.text, source.page_images) if source.page_images else source.text
            resume = request_resume(evidence)
        options = {"sections_only": True} if sections_only else {}
        issues = verify_resume(resume, source.text, source.tables, **options)
        if require_primary and extractor is None and "Review the candidate name." in issues:
            raise ValueError("Candidate name is missing or unsupported.")
        enabled = os.getenv("RESUME_REPAIR_PASS", "on").strip().lower() in {"1", "yes", "true", "on"}
        if extractor is None and enabled and repair_targets(resume, issues):
            try:
                patched = request_repair(resume.model_copy(deep=True), issues.copy(), source, **options)
                remaining = verify_resume(patched, source.text, source.tables, baseline=resume, flags=issues)
            except Exception as exc:
                if strict_primary():
                    raise
                # Never log the response or Pydantic errors containing private evidence.
                status = getattr(getattr(exc, "response", None), "status_code", None)
                reason = f"HTTP {status}" if status else type(exc).__name__
                issues.append(f"Repair failed ({reason}).")
                logging.getLogger(__name__).warning("Resume repair skipped (%s)", reason)
            else:
                resume, issues = patched, remaining
        issues = [*source.warnings, *issues]
        db.execute(
            "INSERT INTO extraction VALUES (?, ?, ?)",
            (resume.model_dump_json(), json.dumps(issues), source.text),
        )
        return resume, issues


def save_review(digest, previous, correction):
    """Share an approved correction and fence competing edits to the same extraction."""
    with transaction(digest) as db:
        row = db.execute("SELECT payload, evidence FROM extraction").fetchone()
        if not row or Resume.model_validate_json(row[0]).model_dump() != previous:
            raise ValueError(
                "This extraction changed. Reopen the current resume before applying corrections."
            )
        reviewed = Resume.model_validate(correction)
        issues = verify_resume(reviewed, row[1])
        db.execute(
            "UPDATE extraction SET payload=?, issues=?", (reviewed.model_dump_json(), json.dumps(issues))
        )
        return reviewed, issues
