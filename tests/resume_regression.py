"""Run with python -m tests.resume_regression PATH_TO_PROJECTS [--run DIRECTORY]."""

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

import pypdfium2 as pdfium
from docx import Document
from dotenv import load_dotenv

from resume_automation.compat.table.presentation import project_date_key
from resume_automation.core.cache import cached_resume
from resume_automation.core.extractor import request_json
from resume_automation.core.sources import load_source
from resume_automation.core.validation import dates, skill_key, supported
from resume_automation.studio.conversion import convert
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
LEAK = re.compile(
    r"page\s+\d+\s+of\s+\d+|\|\s*\||official:\s*sensitive|key projects|"
    r"tools & technolog(?:y|ies)(?!\s*:)|▸|\.\s+\.",
    re.I,
)
HEADER = re.compile(
    r"(?:professional summary|certifications|technical skills|total experience|"
    r"project experience|key achievements|education|languages|additional information|"
    r"key contributions|my responsibilities|project description|description|"
    r"(?:sub-project|project \d+|name of the project/organization)(?::.*)?)\s*:?$",
    re.I,
)


def compact(s):
    return re.sub(r"[\s\uf0b7»•]+", "", s.casefold()).replace("\x02", "-").replace("–", "-").replace("—", "-")


def pages(path):
    with pdfium.PdfDocument(path) as pdf:
        return [page.get_textpage().get_text_bounded() for page in pdf]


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
            engagements = re.split(r"(?<=\.)\s+(?=[\w.& -]+ \([^()\d]+\):)", lines[n - 1].lstrip("? •"))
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


def audit_source(r, source):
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
    for org in EMPLOYERS:
        if org.casefold() in flat.casefold() and org.casefold() not in orgs.casefold():
            failures.append("Dropped organization " + org)
    periods = set(dates(re.sub(r"(?<=[a-z])(?=Feb 2020)", " ", flat)))
    for e in entries:
        if e.duration and not set(dates(e.duration)).intersection(periods):
            failures.append("Unsupported period " + e.duration)
    for duty, count in Counter(compact(b) for e in entries for b in e.responsibilities).items():
        if count > 1 and count > compact(source).count(duty):
            failures.append("Repeated duty " + duty[:100])
    if "pavani" in r.candidate_name.lower() and sum(bool(e.description) for e in entries) != 5:
        failures.append("Expected five project descriptions")
    if "heena" in r.candidate_name.lower() and len(r.projects) != 4:
        failures.append("Expected four employer blocks")
    if len(r.projects) >= 18 and "sujatha" in r.candidate_name.lower():
        failures.append("Unexpected Project 18")
    return failures


def expected_units(r, table):
    """Ordered (visible text, keep with next) pairs from the cached data."""
    yield r.candidate_name, False
    projects = sorted(r.projects, key=lambda p: project_date_key(p.duration), reverse=True)
    skills = ([entry for k, v in r.skills.items() if v for entry in (k, *v) if entry] if table
              else [(k + ": " if k else "") + ", ".join(v) for k, v in r.skills.items() if v])
    for heading, items in [
        ("Professional Summary", r.summary),
        ("Certifications", r.certifications),
        ("Technical Skills", skills),
        ("Total Experience", [r.total_experience] if r.total_experience else []),
        ("Project Experience", projects),
        ("Key Achievements", r.achievements),
        ("Education", r.education),
        ("Languages", [", ".join(r.languages)] if r.languages else []),
        ("Additional Information", r.additional_info),
    ]:
        if not items:
            continue
        yield heading + ("" if table else ":"), True
        if heading != "Project Experience":
            for value in items:
                yield value, False
            continue
        for index, parent in enumerate(projects, 1):
            for j, e in enumerate((parent, *parent.sub_projects)):
                label = "Sub-project" if j else f"Project {index}"
                if table and not j and e.title:
                    label = "Name of the Project/Organization"
                yield label + (": " + e.title if e.title else ""), True
                fields = [
                    ("Employer", getattr(e, "employer", "")),
                    ("Client", e.client),
                    ("Duration", e.duration),
                    ("Role", e.role),
                    ("Description" if table else "Project Description", e.description),
                ]
                if table:
                    employer, client, duration, role, description = fields
                    if e.duration and e.client:
                        fields = [description, employer, duration, client, role]
                    elif e.duration and employer[1]:
                        fields = [description, duration, employer, role]
                    else:
                        fields = [description, employer, client, duration, role]
                for field, value in fields:
                    if value:
                        yield field + (" " if table else ": ") + value, table and bool(e.responsibilities)
                if e.responsibilities:
                    if not table:
                        yield "Key Contributions:", True
                    for n, duty in enumerate(e.responsibilities):
                        for m, line in enumerate(duty.splitlines()):
                            yield ("My Responsibilities " if table and not n and not m else "") + line, False


def audit_pdf(docpath, sheets, r, table):
    failures = []
    doc = Document(docpath)
    footer = r"(?m)^(?:www\.coforge\.com\s*\d+|\u00a9 2024 Coforge\. All rights reserved\. \d+ \| Page)\s*$"
    bodies = [re.sub(footer, "", s, flags=re.I) for s in sheets]
    normalized = [compact(s) for s in bodies]
    all_text = "".join(normalized)
    xml_text = compact("".join(doc.element.body.xpath(".//w:t/text()")))
    if not table:
        xml_text = compact(r.candidate_name) + xml_text
    if all_text != xml_text:
        failures.append("PDF differs from the complete ordered Word text")
    facts = [
        r.candidate_name,
        *r.summary,
        r.total_experience,
        *r.languages,
        *r.additional_info,
        *r.education,
        *r.certifications,
        *r.achievements,
        *(s for items in r.skills.values() for s in items),
    ]
    for p in r.projects:
        facts.append(p.employer)
        for e in (p, *p.sub_projects):
            facts.extend([e.title, e.role, e.client, e.description, e.duration, *e.responsibilities])
    for fact in filter(None, facts):
        if compact(fact) not in all_text:
            failures.append("Missing PDF fact " + fact[:100])
    for i, body in enumerate(bodies, 1):
        if match := LEAK.search(body):
            failures.append(f"Leaked text on page {i}: {match[0]}")
        lines = [line.strip() for line in body.splitlines() if line.strip()]
        if lines and HEADER.fullmatch(lines[-1]):
            failures.append(f"Orphan on page {i}: {lines[-1]}")
    if table:
        for t in doc.tables:
            if t.cell(0, 0).text == "Technical Skills":
                paragraphs = [row.cells[0].paragraphs[0] for row in t.rows[1:]]
                expected = [(value, bool(k and i == 0)) for k, v in r.skills.items() if v
                            for i, value in enumerate((k, *v)) if value]
                actual = [(p.text, bool(p.runs[0].bold)) for p in paragraphs]
                if actual != expected:
                    failures.append("Incorrect Technical Skills grouping or bolding")
            for row in t.rows:
                cells = list(dict.fromkeys(c._tc for c in row.cells))
                values = [" ".join(c.xpath(".//w:t/text()")) for c in cells]
                if len(values) == 2 and values[0] and not values[1].strip():
                    failures.append("Empty row " + values[0])
                if row._tr.xpath("./w:trPr/w:cantSplit") and not any(
                    all(compact(v) in page for v in values) for page in normalized
                ):
                    failures.append("Row missing from a single page " + " ".join(values)[:90])
    else:
        for i, p in enumerate(doc.paragraphs):
            if re.fullmatch(
                r"(?:Project Description|Description|My Responsibilities):?", p.text.strip(), re.I
            ):
                failures.append("Empty " + p.text)
            if p.text == "Key Contributions:" and (
                i + 1 == len(doc.paragraphs)
                or not doc.paragraphs[i + 1].text.strip()
                or HEADER.fullmatch(doc.paragraphs[i + 1].text)
            ):
                failures.append("Empty Key Contributions")
    units = [(compact(v), keep) for v, keep in expected_units(r, table)]
    expected = "".join(v for v, _ in units)
    if expected != all_text:
        failures.append("PDF content differs from the complete ordered canonical facts and labels")
    else:
        boundaries = set()
        offset = 0
        for page in normalized[:-1]:
            offset += len(page)
            boundaries.add(offset)
        offset = 0
        for value, keep in units:
            end = offset + len(value)
            if keep and end in boundaries:
                failures.append("Orphan header " + value[:80])
            if table and any(offset < pos < end for pos in boundaries):
                failures.append("Split table row " + value[:80])
            offset = end
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument(
        "--run", type=Path, default=Path("artifacts") / datetime.now().strftime("regression-%Y%m%d-%H%M%S")
    )
    parser.add_argument(
        "--responses", type=Path, help="Replay recorded raw gateway replies keyed by cleaned source SHA-256"
    )
    args = parser.parse_args()
    args.run.mkdir(parents=True, exist_ok=False)
    os.environ["RESUME_CACHE_DIR"] = str(args.run / "cache")
    load_dotenv()

    def gateway(source):
        if args.responses:
            text = source[0] if isinstance(source, tuple) else source
            return (args.responses / (sha256(text.encode()).hexdigest() + ".response")).read_text(
                encoding="utf8"
            )
        return request_json(source)

    report = []
    for day, count in [("1512", 5), ("1612", 3)]:
        files = sorted((args.root / "Inputs" / day).glob("*.pdf"))
        if len(files) != count:
            parser.error(f"{day} requires {count} originals, found {len(files)}")
        for path in files:
            row = dict(batch=day, resume=path.stem, before={}, after={}, failures=[])
            report.append(row)
            try:
                content = path.read_bytes()
                row["gateway"] = "recorded" if args.responses else "live"
                row["input_sha256"] = sha256(content).hexdigest()
                with patch("resume_automation.core.extractor.request_json", side_effect=gateway) as extract:
                    r, issues = cached_resume(".pdf", content)
                extract.assert_called_once()
                row["extraction_issues"] = issues
                row["failures"].extend(i for i in issues if "duration" in i or "Unattributed" in i)
                database = args.run / "cache" / (sha256(content).hexdigest() + ".sqlite")
                with closing(sqlite3.connect(database)) as db:
                    [(payload,)] = db.execute("select payload from extraction")
                if payload != r.model_dump_json():
                    raise ValueError("Canonical cache mismatch")
                row["canonical_sha256"] = sha256(payload.encode()).hexdigest()
                source = load_source(".pdf", content, preserve_layout=True).text
                row["failures"].extend(audit_source(r, source))
                row["failures"].extend(source_inventory(path, source, r))
                for label, template in [("T1", "template1"), ("T2", "template2"), ("T3", "template3")]:
                    try:
                        folder = args.run / day / path.stem / label
                        folder.mkdir(parents=True, exist_ok=False)
                        baselines = args.root / "Outputs" / day / label
                        if baselines.is_dir():
                            (baseline,) = baselines.glob(path.stem.split("_")[0].split()[0][:3] + "*.pdf")
                            row["before"][label] = len(pages(baseline))
                        with patch(
                            "resume_automation.templates.renderer.write_canonical", wraps=write_canonical
                        ) as render:
                            result = convert(".pdf", content, folder, template_id=template)
                        render.assert_called_once()
                        if render.call_args.args[0].model_dump_json() != payload:
                            raise ValueError("Renderer received different canonical JSON")
                        row.setdefault("rendered_from", {})[label] = sha256(
                            render.call_args.args[0].model_dump_json().encode()
                        ).hexdigest()
                        sheets = pages(result.preview)
                        row["after"][label] = len(sheets)
                        errors = audit_pdf(result.document, sheets, r, label == "T1")
                        row["failures"].extend(label + " " + f for f in errors)
                    except Exception as exc:
                        row["failures"].append(f"{label} {type(exc).__name__}: {exc}")
            except Exception as exc:
                row["failures"].append(f"{type(exc).__name__}: {exc}")
            print(
                day, path.stem, row["before"], row["after"], "FAIL" if row["failures"] else "PASS", flush=True
            )
            (args.run / "report.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    print("Batch | Resume | T1 before -> after | T2 before -> after | T3 before -> after | Result")
    for row in report:
        counts = [f"{row['before'].get(t, '?')} -> {row['after'].get(t, '?')}" for t in ("T1", "T2", "T3")]
        print(row["batch"], row["resume"], *counts, "FAIL" if row["failures"] else "PASS", sep=" | ")
    return int(any(r["failures"] for r in report))


if __name__ == "__main__":
    sys.exit(main())
