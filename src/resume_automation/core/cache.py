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
from resume_automation.core.extractor import request_repair, request_resume
from resume_automation.core.schema import Resume, from_extractor
from resume_automation.core.sources import load_source
from resume_automation.core.validation import repair_targets, verify_resume
from resume_automation.studio.config import Settings


@contextmanager
def transaction(digest):
    if not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("Invalid extraction cache key.")
    directory = Path(os.getenv("RESUME_CACHE_DIR") or Settings.load().directory / "canonical-v1")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    database = directory / (digest + ".sqlite")
    # One transaction per digest lets unrelated uploads proceed independently.
    # A worker failure releases the lock. Only verified, complete entries commit.
    with closing(sqlite3.connect(database, timeout=Settings.load().timeout)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS extraction (payload TEXT NOT NULL, issues TEXT NOT NULL, evidence TEXT NOT NULL)"
        )
        yield db


def cached_resume(suffix, content, extractor=None):
    with transaction(sha256(content).hexdigest()) as db:
        row = db.execute("SELECT payload, issues FROM extraction").fetchone()
        if row:
            return Resume.model_validate_json(row[0]), json.loads(row[1])
        source = load_source(suffix.lower(), content, preserve_layout=True)
        source.text = clean_text(source.text)
        if extractor is not None:
            resume = from_extractor(extractor(source))
        else:
            evidence = (source.text, source.page_images) if source.page_images else source.text
            resume = request_resume(evidence)
        issues = verify_resume(resume, source.text, source.tables)
        enabled = os.getenv("RESUME_REPAIR_PASS", "on").strip().lower() in {"1", "yes", "true", "on"}
        if extractor is None and enabled and repair_targets(resume, issues):
            try:
                patched = request_repair(resume.model_copy(deep=True), issues.copy(), source)
                remaining = verify_resume(patched, source.text, source.tables, baseline=resume, flags=issues)
            except Exception as exc:
                # Never log the response or Pydantic errors containing private evidence.
                status = getattr(getattr(exc, "response", None), "status_code", None)
                reason = f"HTTP {status}" if status else type(exc).__name__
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
