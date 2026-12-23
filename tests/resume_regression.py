"""Run with python -m tests.resume_regression (PATH_TO_PROJECTS | --folder DIR) [--run DIRECTORY]."""

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from dotenv import load_dotenv

from resume_automation.core import cache
from resume_automation.core.cache import cached_resume
from resume_automation.core.extractor import request_json
from resume_automation.core.schema import Resume
from resume_automation.core.validation import dates, skill_key, supported
from resume_automation.studio.config import FORMATS
from resume_automation.studio.conversion import convert
from resume_automation.templates.audit import (
    LEAK,
    audit_docx,
    audit_pages,
    compact,
    contact_leak,
    pages,
    visual_audit,
)
from resume_automation.templates.preview import batch_previews
from resume_automation.templates.renderer import write_canonical

EMPLOYERS = (
    "DX1 / DevOps1",
    "Infosys Limited",
    "TCS",
    "Cigniti Technologies",
    "VML",
    "HCL Technologies",
    "Planit Testing",
    "Cognizant",
)


def duplicates(values):
    return [v for v, count in Counter(values).items() if count > 1]


# Line numbers refer to layout-preserving text extracted from the eight originals.
# Each pair binds the assignment period to a source identity, independently of the model.
ASSIGNMENTS = {
    "aaina": [
        (17, "DevOps1"),
        (36, "DSB Law"),
        (40, "Veddislabs"),
        (46, "Siemens"),
        (50, "Australian National College"),
        (52, "Hoban"),
    ],
    "heena": [(31, "State Trustees"), (47, "FR Consultancy"), (55, "Step Sharp"), (61, "Onetec")],
    "jaya": [
        (19, "Belong"),
        (31, "TCS"),
        (39, "OR Technologies"),
        (43, "Cigniti"),
        (47, "Infosys"),
        (51, "Atos"),
    ],
    "pavani": [
        (43, "Keno"),
        (61, "Defense Health"),
        (81, "Cornerstone"),
        (120, "Alpha Insurance"),
        (142, "EZCorp"),
    ],
    "akansha": [(56, "Bupa"), (89, "Allianz"), (93, "Aetna"), (96, "Training")],
    "sharan": [
        (6, "IAG"),
        (52, "VML"),
        (77, "HCL Technologies"),
        (87, "Insurance Australia Group"),
        (101, "Web Central Group"),
        (113, "Planit Testing"),
        (126, "Teleperformance"),
        (133, "Byte IT"),
    ],
    "suja": [(32, "Findex"), (48, "Computershare"), (74, "Cognizant")],
}


def source_inventory(path, source, resume):
    lines = source.splitlines()
    candidate = next((k for k in ASSIGNMENTS if path.stem.lower().startswith(k)), "arif")
    expected = ASSIGNMENTS.get(candidate, [])
    if candidate == "arif":
        expected = [
            (
                i,
                re.split(r"\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)", line)[0]
                .split(":", 1)[1]
                .strip(),
            )
            for i, line in enumerate(lines, 1)
            if re.match(r"^Project \d+:", line)
        ]
    entries = [e for p in resume.projects for e in (p, *p.sub_projects)]
    errors = []
    for num, identity in expected:
        line = re.sub(r"(?<=[a-z])(?=Feb 2020)", " ", lines[num - 1])
        periods = dates(line)
        hits = [
            e
            for e in entries
            if compact(identity) in compact(" ".join([e.title, e.client, getattr(e, "employer", ""), e.role]))
        ]
        if len(periods) != 1 or not any(dates(e.duration) == periods for e in hits):
            errors.append(f"Assignment period differs from source line {num} ({identity})")
        if candidate in ("arif", "pavani") and not any(e.description for e in hits):
            errors.append("Missing description for " + identity)
    if candidate == "pavani":
        for start, end in [(45, 45), (64, 64), (83, 84), (122, 122), (144, 144)]:
            overview = compact(" ".join(lines[start - 1 : end]))
            if not any(overview == compact(e.description) for e in entries):
                errors.append(f"Incomplete description on source line {start}")
    if candidate == "arif":
        for number, identity in expected:
            block = lines[number:]
            start = next(i for i, v in enumerate(block) if v.startswith("Team Size"))
            end = block.index("Responsibilities:")
            overview = compact(" ".join(block[start + 1 : end]))
            if not any(
                compact(identity) == compact(e.title) and compact(e.description) == overview for e in entries
            ):
                errors.append("Incomplete description for " + identity)
    if candidate == "suja":
        for n in [*range(63, 69), *range(89, 95)]:
            engagements = re.split(r"(?<=\.)\s+(?=[\w.& -]+ \([^()\d]+\):)", lines[n - 1].lstrip("? â€¢"))
            if n == 93 and len(engagements) != 3:
                errors.append("Expected three client engagements on line 93")
            for engagement in engagements:
                title, description = engagement.split(":", 1)
                if not any(
                    compact(title) == compact(e.title) and compact(description) == compact(e.description)
                    for e in entries
                ):
                    errors.append(f"Missing project title or description from line {n}: {title}")
        for n, identity in [(51, "Registry systems"), (71, "Enterprise CRMoD and App User")]:
            if not any(
                e.title == identity and dates(e.duration) == dates(lines[n - 1]) and e.description
                for e in entries
            ):
                errors.append("Missing assignment details for " + identity)
    for p in resume.projects:
        for child in p.sub_projects:
            if child.duration and not any(
                compact(child.title or child.client) in compact(line) and dates(child.duration) == dates(line)
                for line in lines
            ):
                errors.append("Unverified child dates for " + (child.title or child.client))
    if candidate in ("aaina", "heena", "jaya", "sharan", "suja", "akansha") and len(resume.projects) != len(
        expected
    ):
        errors.append("Unexpected number of employment blocks")
    if candidate in ("arif", "pavani") and len(entries) != len(expected):
        errors.append("Unexpected number of projects")
    return errors


def audit_source(r, source, *, legacy=True):
    failures = []
    skills = [s for values in r.skills.values() for s in values]
    flat = " ".join(source.split())
    for s in skills:
        if not supported(s, flat):
            failures.append("Unsupported skill " + s)
        if s.count("(") != s.count(")") or re.search(
            r"\b(?:and|using|across)$|^(?:API & Automation Java|Testing Functional|Language C|"
            r"maximizing test coverage|Tested core|Directed accessibility|including customer)\b",
            s,
            re.I,
        ):
            failures.append("Broken skill " + s)
    for value in duplicates(map(skill_key, skills)):
        failures.append("Duplicate skill " + value)
    for field in ("education", "achievements", "summary"):
        if duplicates(compact(v).strip(".") for v in getattr(r, field)):
            failures.append("Duplicate " + field)
    entries = [e for p in r.projects for e in [p, *p.sub_projects]]
    for entry in entries:
        if entry.title and any(compact(entry.title) == compact(v) for v in entry.responsibilities):
            failures.append("Repeated assignment title " + entry.title)
        if entry.description and any(
            compact(entry.description) == compact(v) for v in entry.responsibilities
        ):
            failures.append("Repeated project description " + entry.title)
    for value in r.additional_info + r.summary:
        if re.search(
            r"linkedin\.com|github\.com|\b[\w-]+\.com(?:\.au)?\b|^declaration:|"
            r"^technical environment|^target role alignment|^tech stack:",
            value,
            re.I,
        ):
            failures.append("Leaked contact or section " + value[:50])
    if not r.candidate_name or compact(r.candidate_name) not in compact(source):
        failures.append("Missing or unsupported candidate name")
    if LEAK.search(r.model_dump_json()) or "[Skills]" in r.skills:
        failures.append("Header or footer in JSON")
    for p in r.projects:
        if p.employer and compact(p.employer) == compact(p.client):
            failures.append("Duplicate employer and client " + p.employer)
        if not (p.employer or p.client):
            failures.append("Missing organization")
        for child in p.sub_projects:
            if child.duration and child.duration == p.duration:
                failures.append("Repeated parent duration " + child.duration)
            if (
                child.client
                and not child.title
                and compact(child.client) in compact(p.client)
                and not child.description
                and not child.responsibilities
            ):
                failures.append("Repeated client " + child.client)
    if duplicates(
        (
            compact(e.title),
            compact(e.client),
            compact(getattr(e, "employer", "")),
            compact(e.role),
            compact(e.duration),
        )
        for e in entries
    ):
        failures.append("Duplicate project block")
    orgs = " ".join(p.employer + " " + p.client for p in r.projects)
    for org in EMPLOYERS if legacy else ():
        if org.casefold() in flat.casefold() and org.casefold() not in orgs.casefold():
            failures.append("Dropped organization " + org)
    periods = set(dates(re.sub(r"(?<=[a-z])(?=Feb 2020)", " ", flat)))
    for e in entries:
        if e.duration and not set(dates(e.duration)).intersection(periods):
            failures.append("Unsupported period " + e.duration)
    for duty, count in Counter(compact(b) for e in entries for b in e.responsibilities).items():
        if count > 1 and count > compact(source).count(duty):
            failures.append("Repeated duty " + duty[:100])
    if not legacy:
        return failures
    if "pavani" in r.candidate_name.lower() and sum(bool(e.description) for e in entries) != 5:
        failures.append("Expected five project descriptions")
    if "heena" in r.candidate_name.lower() and len(r.projects) != 4:
        failures.append("Expected four employer blocks")
    if len(r.projects) >= 18 and "sujatha" in r.candidate_name.lower():
        failures.append("Unexpected Project 18")
    return failures


TEMPLATES = {"T1": "template1", "T2": "template2", "T3": "template3"}


def inputs(args, parser):
    if args.folder:
        if not args.folder.is_dir():
            parser.error("--folder must be a directory")
        files = sorted(
            p
            for p in args.folder.iterdir()
            if p.is_file() and p.suffix.lower() in FORMATS and not p.name.startswith(("~$", ".~lock."))
        )
        if not files:
            parser.error("No supported resumes found")
        return [("folder", p) for p in files]
    originals = []
    for day, count in [("1512", 5), ("1612", 3)]:
        files = sorted((args.root / "Inputs" / day).glob("*.pdf"))
        if len(files) != count:
            parser.error(f"{day} requires {count} originals, found {len(files)}")
        originals.extend((day, p) for p in files)
    return originals


def coverage_gaps(source, resume):
    """Heuristic review list, not a failure. Ignore contacts and short headings."""

    def tokens(text):
        return set(re.findall(r"[\w+#]+", text.casefold()))

    known = tokens(resume.model_dump_json(exclude={"email", "phone"}))
    gaps = []
    for number, line in enumerate(source.splitlines(), 1):
        words = tokens(line)
        missing = words - known
        if len(words) >= 4 and len(missing) >= len(words) / 2 and not contact_leak(line, resume):
            gaps.append(dict(line=number, text=line.strip(), missing=sorted(missing)))
    return gaps


def extract_record(args, suffix, content, row):
    def gateway(source):
        if args.responses:
            text = source[0] if isinstance(source, tuple) else source
            raw = (args.responses / (sha256(text.encode()).hexdigest() + ".response")).read_text("utf8")
        else:
            raw = request_json(source)
        row["raw"] = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.I))
        return raw

    def verify(resume, *values, **kwargs):
        stage = "repaired" if kwargs.get("baseline") is not None else "initial"
        row[stage] = resume.model_dump()
        issues = verify_resume(resume, *values, **kwargs)
        row[stage + "_issues"] = issues.copy()
        if stage == "repaired":
            row["repair_status"] = "verified"
        return issues

    def repair(*values, **kwargs):
        row["repair_status"] = "failed"
        return request_repair(*values, **kwargs)

    def read(*values, **kwargs):
        nonlocal source_text
        source = load_source(*values, **kwargs)
        source_text = source.text
        return source

    source_text = ""
    row.update(repaired=None, repair_status="skipped", gateway="recorded" if args.responses else "live")
    verify_resume, load_source, request_repair = cache.verify_resume, cache.load_source, cache.request_repair
    with (
        patch("resume_automation.core.extractor.request_json", side_effect=gateway) as extract,
        patch.object(cache, "verify_resume", side_effect=verify),
        patch.object(cache, "load_source", side_effect=read),
        patch.object(cache, "request_repair", side_effect=repair),
    ):
        r, issues = cached_resume(suffix, content)
    extract.assert_called_once()
    row.update(extraction_issues=issues, canonical=r.model_dump())
    database = args.run / "cache" / (row["input_sha256"] + ".sqlite")
    with closing(sqlite3.connect(database)) as db:
        [(payload,)] = db.execute("select payload from extraction")
    if payload != r.model_dump_json():
        raise ValueError("Canonical cache mismatch")
    row["canonical_sha256"] = sha256(payload.encode()).hexdigest()
    row["coverage_gaps"] = coverage_gaps(source_text, r)
    row["source_failures"] = audit_source(r, source_text, legacy=bool(args.root))
    row["source_failures"].extend(i for i in issues if "duration" in i or "Unattributed" in i)
    return source_text


def audit_templates(args, day, path, content, row):
    resume = Resume.model_validate(row["canonical"])
    results = {}
    for label, template in TEMPLATES.items():
        detail = row["templates"][label]
        try:
            folder = args.run / day / (path.name if args.folder else path.stem) / label
            folder.mkdir(parents=True)
            with patch(
                "resume_automation.templates.renderer.write_canonical", wraps=write_canonical
            ) as render:
                result = convert(
                    path.suffix.lower(), content, folder, template_id=template, defer_preview=True
                )
            render.assert_called_once()
            digest = sha256(render.call_args.args[0].model_dump_json().encode()).hexdigest()
            row.setdefault("rendered_from", {})[label] = digest
            if digest != row["canonical_sha256"]:
                raise ValueError("Renderer received different canonical JSON")
            results[label] = result
            detail["document"] = str(result.document.relative_to(args.run))
            if args.root:
                baselines = args.root / "Outputs" / day / label
                if baselines.is_dir():
                    (baseline,) = baselines.glob(path.stem.split("_")[0].split()[0][:3] + "*.pdf")
                    row["before"][label] = len(pages(baseline))
        except Exception as exc:
            detail["failures"].append(f"{type(exc).__name__}: {exc}")
    errors = batch_previews({TEMPLATES[key]: result for key, result in results.items()})
    for label, result in results.items():
        detail = row["templates"][label]
        try:
            detail["ooxml_failures"] = audit_docx(result.document, resume, label == "T1")
            detail["failures"].extend(detail["ooxml_failures"])
            if not result.preview:
                raise RuntimeError(errors.get(TEMPLATES[label], "Missing PDF preview"))
            detail["pdf"] = str(result.preview.relative_to(args.run))
            sheets = pages(result.preview)
            row["after"][label] = detail["pages"] = len(sheets)
            detail["pdf_failures"] = audit_pages(result.document, sheets, resume, label == "T1")
            detail["failures"].extend(detail["pdf_failures"])
            report = visual_audit(result.preview, resume, TEMPLATES[label], enabled=args.visual_audit)
            if report:
                detail["visual"] = report.model_dump()
                detail["visual_pages"] = min(10, len(sheets))
                if not report.passed:
                    detail["failures"].extend(report.defects)
        except Exception as exc:
            detail["failures"].append(f"{type(exc).__name__}: {exc}")


def write_reports(run, rows):
    lines = [
        "| Batch | Resume | T1 before -> after | T2 before -> after | T3 before -> after | Issues | Gaps | Result |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        counts = [
            f"{row['before'].get(t, '-')} -> {row['after'].get(t, '-')} {row['templates'][t]['status']}"
            for t in TEMPLATES
        ]
        name = row["file"].replace("|", r"\|")
        lines.append(
            "| "
            + " | ".join(
                [
                    row["batch"],
                    name,
                    *counts,
                    str(len(row.get("extraction_issues", []))),
                    str(len(row.get("coverage_gaps", []))),
                    row["status"],
                ]
            )
            + " |"
        )
    (run / "report.json").write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf8")
    summary = "\n".join(lines) + "\n"
    (run / "summary.md").write_text(summary, encoding="utf8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, nargs="?")
    parser.add_argument("--folder", type=Path)
    parser.add_argument(
        "--visual-audit", action="store_true", help="Send up to ten rendered pages to the VLM"
    )
    parser.add_argument(
        "--run", type=Path, default=Path("artifacts") / datetime.now().strftime("regression-%Y%m%d-%H%M%S")
    )
    parser.add_argument(
        "--responses", type=Path, help="Replay gateway responses keyed by cleaned source SHA-256"
    )
    args = parser.parse_args()
    if bool(args.root) == bool(args.folder):
        parser.error("Provide either a project root or --folder DIR")
    files = inputs(args, parser)
    args.run.mkdir(parents=True, exist_ok=False)
    load_dotenv()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    report = []
    seen = {}
    with patch.dict(os.environ, RESUME_CACHE_DIR=str(args.run / "cache")):
        for day, path in files:
            row = dict(
                batch=day,
                resume=path.stem,
                file=path.name,
                before={},
                after={},
                failures=[],
                templates={t: dict(failures=[], visual=None) for t in TEMPLATES},
            )
            report.append(row)
            try:
                content = path.read_bytes()
                digest = row["input_sha256"] = sha256(content).hexdigest()
                if digest not in seen:
                    trace = {"input_sha256": digest}
                    try:
                        source = extract_record(args, path.suffix.lower(), content, trace)
                    finally:
                        row.update(trace)
                    seen[digest] = source, trace
                else:
                    source, trace = seen[digest]
                    row.update(trace, gateway="cache")
                row["failures"].extend(row["source_failures"])
                if args.root:
                    row["failures"].extend(
                        source_inventory(path, source, Resume.model_validate(row["canonical"]))
                    )
                audit_templates(args, day, path, content, row)
            except Exception as exc:
                row["failures"].append(f"{type(exc).__name__}: {exc}")
            for label, detail in row["templates"].items():
                detail["status"] = "FAIL" if detail["failures"] else "PASS" if "pages" in detail else "SKIP"
                row["failures"].extend(label + " " + f for f in detail["failures"])
            row["status"] = "FAIL" if row["failures"] else "PASS"
            print(day, path.name, row["after"], row["status"], flush=True)
            summary = write_reports(args.run, report)
    print(summary)
    return int(any(r["failures"] for r in report))


if __name__ == "__main__":
    sys.exit(main())
