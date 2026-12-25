"""Map only quoted source content. Record source locations even for excluded items."""

import re
from collections import OrderedDict, defaultdict
from typing import Literal

from pydantic import BaseModel, Field

from resume_automation.core.source import Evidence
from resume_automation.templates.template2.presentation import DATE_RANGE, display_duration, project_date_key

SUMMARY = "Professional Summary:"
CERTS = "Certifications:"
SKILLS = "Technical Skills:"
JOBS = "Professional Experience:"
PROJECTS = "Project Details:"
AWARDS = "Awards and Achievements:"
EDUCATION = "Education:"
ORDER = (SUMMARY, CERTS, SKILLS, JOBS, PROJECTS, AWARDS)

ALIASES = {
    SUMMARY: r"(?:(?:professional|profile|career|executive|personal) )?(?:summary|profile|objective)|about me",
    CERTS: r"(?:professional |technical )?certifications?|certificates?|licenses and certifications|training (?:and|&) certifications?",
    SKILLS: r"(?:(?:core|technical|key|professional) )*(?:skills|competencies|expertise)"
    r"(?: (?:and|&) (?:tools|technologies))?|tools (?:and|&) technologies|core .+ expertise",
    JOBS: r"(?:(?:professional|work|employment|career|organi[sz]ational) )?(?:experience|history)|employment",
    PROJECTS: r"(?:(?:key|academic|selected|personal) )?projects?(?: (?:details|experience|portfolio))?"
    r"|experience profile|(?:master['’]s |academic )?dissertation",
    AWARDS: r"(?:(?:key|engineering|professional) )*(?:achievements?|awards?|recognition|accomplishments?|accolades|honou?rs)"
    r"(?: (?:and|&) (?:achievements?|awards?|recognition))?",
    EDUCATION: r"education(?:al)?(?: (?:background|qualifications?|details))?|academic qualifications?",
}
EXTRA = re.compile(
    r"(?:languages(?: known)?|publications?|training|interpersonal skills|soft skills|"
    r"additional [\w &/-]+|testing & engineering strengths|key responsibilities|"
    r"(?:key )?project highlights|declaration|interests|volunteering|references|coursework|"
    r"social links|contact(?: details| information)?|hobbies|patents|research interests)",
    re.I,
)
PRIVATE = {"social links", "contact", "contact details", "contact information"}
MARK = re.compile(r"^(?:[•●▪✔➢⮚»\uf0b7]\s*|[-*o]\s+)")
ROLE = re.compile(
    r"\b(?:sdet|developer|engineer|architect|analyst|consultant|specialist|manager|tester|lead|"
    r"designer|director|coordinator|executive|advisor|scientist|intern|technician|teacher|"
    r"accountant|nurse|officer|associate|administrator|researcher|student|fresher)\b",
    re.I,
)
META = re.compile(
    r"^(?:#\d+\s+)?(employer|organi[sz]ation|company|client(?: name)?|role|designation|"
    r"position|location|period|duration(?: in project)?|project duration|dates|industry|domain|"
    r"environment|technology|technologies(?: & tools)?|module|team size|testing approach|project type)"
    r"\s*[:–—-]\s*(.*)$",
    re.I,
)
PROJECT = re.compile(r"^(?:project(?: name)?(?:\s*#?\s*\d+)?)\s*[:–—-]\s*(.*)$", re.I)
DUTIES = re.compile(
    r"^(?:(?:roles? (?:and|&) |key |project |my )?responsibilities|key contributions)\s*:?\s*$", re.I
)
OVERVIEW = re.compile(r"^(?:project )?(?:description|overview)\s*:\s*(.*)$", re.I)
YEAR_RANGE = re.compile(r"\b((?:19|20)\d{2})\s*(?:[-–—]|\bto\b)\s*((?:19|20)\d{2}|present)\b", re.I)
ELAPSED = re.compile(r"(?:\d+(?:\.\d+)?\+?\s*(?:years?|months?|yrs?|mos?)\s*)+", re.I)
META_ORDER = [
    "Employer",
    "Client",
    "Role",
    "Location",
    "Duration",
    "Period as supplied",
    "Duration as supplied",
    "Domain",
    "Environment",
]
LABELS = {
    "organization": "Employer",
    "organisation": "Employer",
    "company": "Employer",
    "client name": "Client",
    "designation": "Role",
    "industry": "Domain",
    "technologies": "Environment",
    "technology": "Environment",
    "position": "Role",
    "duration in project": "Duration",
    "project duration": "Duration",
    "period": "Duration",
    "dates": "Duration",
}
LINK = re.compile(
    r"(?:https?://|www\.|(?:linkedin|github|gitlab|bitbucket|twitter|instagram|facebook|"
    r"behance|medium)\.(?:com|net|org)/)\S+|[\w.+%-]+@[\w.-]+\.[a-z]+|"
    r"(?<![\w.])@[\w.-]+",
    re.I,
)
PHONE = re.compile(
    r"\b\d{10}\b|(?<![\w/])(?:(?:\+?\d{1,3}[\s.-]*)?(?:\(\d{2,5}\)|\d{2,5})[\s.-]*\d{3,5}"
    r"[\s.-]*\d{3,5}|\d{3}[- ]\d{4})(?![\w/])"
)
CONTACT_LABEL = re.compile(
    r"\b(?:(?:personal|alternate|secondary|primary)\s+)?(?:e-?mail|mobile|phone|cell|telephone|linkedin|github|portfolio|website|social(?: links)?)"
    r"\s*:\s*(?=$|[|,;])",
    re.I,
)


def mask(text):
    text = LINK.sub("", re.sub(r"\b(?:mailto|tel):", "", text, flags=re.I))

    def phone(m):
        raw = m[0]
        if YEAR_RANGE.fullmatch(raw):
            return raw
        if re.match(
            r"\s*(?:rows|records|requests|users|transactions|items|events|bytes|USD|INR|%)\b",
            m.string[m.end() :],
            re.I,
        ):
            return raw
        return "" if 7 <= sum(c.isdigit() for c in raw) <= 15 else raw

    text = PHONE.sub(phone, text)
    text = re.sub(
        r"\b(?:portfolio|website|linkedin|github)\s*:\s*[\w.-]+\.[a-z]{2,}(?:/\S*)?", "", text, flags=re.I
    )
    text = CONTACT_LABEL.sub("", text)
    text = re.sub(r"(?:^|(?<=\|))\s*(?:PHONE|EMAIL|MOBILE|CELL)\s*:?\s*(?=\||$)", "", text, flags=re.I)
    return " ".join(text.split()).strip(" |;,")


class Item(BaseModel):
    text: str = ""
    refs: list[str]
    kind: Literal["text", "bullet", "field", "title", "duties", "table"] = "text"
    label: str = ""
    rows: list[list[str]] = Field(default_factory=list)
    widths: list[int] = Field(default_factory=list)


class MappedResume(BaseModel):
    name: str
    role: str
    sections: dict[str, list[Item]]
    issues: list[str]
    ledger: dict[str, str]


def heading(s, evidence, section=""):
    key = s.strip("# :").strip()
    for name, pattern in ALIASES.items():
        if re.fullmatch(pattern, key, re.I):
            return name
    if EXTRA.fullmatch(key):
        return key
    if ROLE.search(key):
        return None
    if section in (JOBS, PROJECTS, SKILLS) and not (
        evidence.heading
        or key.isupper()
        and len(key.split()) > 1
        and len(key) > 10
        and " " in key
        and not re.search(r"\b(?:SAP|API|SQL|AWS)\b", key)
    ):
        return None
    if evidence.heading or (
        len(key.split()) <= 7
        and (s.endswith(":") or key.isupper() and len(key) > 8)
        and re.fullmatch(r"[A-Za-z][\w &/'’-]{3,60}", key)
        and not (META.match(s) or ROLE.search(key) or DUTIES.match(s) or OVERVIEW.match(s))
    ):
        return key
    return None


def valid_name(s):
    words = s.split()
    return (
        1 <= len(words) <= 7
        and not ROLE.search(s)
        and not re.search(
            r"\b(?:resume|curriculum vitae|contact|experience|skills|summary|education|"
            r"profile|address|location|objective|page|confidential)\b",
            s,
            re.I,
        )
        and all(re.fullmatch(r"[^\W\d_]+(?:[.'’-][^\W\d_]*)*", w) for w in words)
        and (len(words) > 1 or len(s) >= 2)
    )


def filename(data):
    role = data.role if not re.search(r"\d", data.role) else ""
    parts = [re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", mask(p)) for p in (data.name, role)]
    stem = " - ".join(" ".join(p.split())[:95].strip(" .") for p in parts if p.strip())
    if not stem or re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])", stem, re.I):
        raise ValueError("Review the candidate's filename.")
    return stem + ".docx"


def normalize_dates(text, ref, issues):
    def numeric(m):
        from datetime import date

        first, second, year = map(int, m.groups())
        if first <= 12 and second <= 12 and first != second:
            issues.append(f"Ambiguous numeric date at {ref}: {m[0]}")
            return m[0]
        day, month = (second, first) if second > 12 else (first, second)
        try:
            value = date(year, month, day)
        except ValueError:
            issues.append(f"Invalid calendar date at {ref}: {m[0]}")
            return m[0]
        return f"{value.year:04d}-{value.month:02d}-{value.day:02d}"

    text = re.sub(r"\b(\d{1,2})[/.](\d{1,2})[/.]((?:19|20)\d{2})\b", numeric, text)

    def replace(m):
        for day, month in re.findall(r"\b(\d{1,2})[/. -](\d{1,2})[/. -]\d{4}\b", m[0]):
            if int(day) <= 12 and int(month) <= 12 and day != month:
                issues.append(f"Ambiguous numeric date at {ref}: {m[0]}")
                return m[0]
        value = display_duration(m[0])
        start, end = value.split(" - ")
        if project_date_key(start) > project_date_key(end):
            issues.append(f"Reversed duration at {ref}: {m[0]}")
            return m[0]
        return f"{start} to {end}"

    def years(m):
        if m[2].isdigit() and int(m[2]) < int(m[1]):
            issues.append(f"Reversed duration at {ref}: {m[0]}")
            return m[0]
        return f"{m[1]} to {m[2]}"

    return YEAR_RANGE.sub(years, DATE_RANGE.sub(replace, text))


def title_role(value):
    value = re.sub(r"^\d+(?:\.\d+)?\+?\s*(?:yoe|years?(?: of experience)?)\s*[-–|]\s*", "", value, flags=re.I)
    part = re.split(
        r"\s*\|\s*|\s+[–—]\s+| –? ?(?:Profile Summary|Professional Summary)", value, maxsplit=1, flags=re.I
    )[0].strip(" .:-")
    return (
        part
        if ROLE.search(part)
        and len(part.split()) <= 12
        and not re.search(
            r"\b(?:with|currently|having|worked|experience|responsible|worked|seeking)\b", part, re.I
        )
        else ""
    )


def items_from_source(records, issues, ledger):
    """Partition sections first so a wrapped line can never consume a section heading."""
    groups = OrderedDict()
    section = SUMMARY
    clean = []
    previous_was_link = False
    for e in records:
        raw = e.text.strip()
        if e.soft and previous_was_link and re.fullmatch(r"[a-z]{1,3}", raw):
            ledger[e.ref] = "wrapped personal link"
            previous_was_link = False
            continue
        previous_was_link = bool(LINK.search(raw))
        clean_text = mask(raw)
        if re.fullmatch(r"(?:n/?a|not applicable|none|[-–—])", clean_text, re.I):
            ledger[e.ref] = "empty source field"
            continue
        if not clean_text or re.fullmatch(r"(?:page \d+|\d+\s*[|/]\s*(?:page|\d+))", clean_text, re.I):
            ledger[e.ref] = "privacy or page furniture"
            continue
        if LINK.search(raw) and clean_text.casefold() in {
            "email",
            "mail",
            "phone",
            "cell",
            "github",
            "linkedin",
        }:
            ledger[e.ref] = "privacy"
            continue
        clean.append((e, clean_text))
    name = ""
    name_ref = ""
    for e, s in clean[:12]:
        candidate = re.sub(r"^(?:full name|name)\s*:\s*", "", s, flags=re.I)
        identity = re.split(r"\s*[|]\s*|\s+[–—-]\s+", candidate, maxsplit=1)
        if len(identity) == 2 and valid_name(identity[0]) and title_role(identity[1]):
            name, name_ref = identity[0], e.ref
            break
        if re.fullmatch(r"(?:curriculum vitae|resume|cv)", s, re.I):
            continue
        if heading(s, e) in (*ORDER, EDUCATION) or EXTRA.fullmatch(s.strip(":")):
            if e is clean[0][0] and e.soft:
                continue
            break
        if valid_name(candidate) and (not name or s != candidate):
            name, name_ref = candidate, e.ref
            break
    if not name:
        issues.append("Review the missing or ambiguous candidate name.")
    role = ""
    in_intro = True
    for idx, (e, s) in enumerate(clean):
        following = clean[idx + 1][1] if idx + 1 < len(clean) else ""
        if e.ref == name_ref or s.casefold() == name.casefold() or s.casefold() == f"name: {name}".casefold():
            ledger[e.ref] = "running name or duplicate identity"
            parts = re.split(r"\s*\|\s*|\s+[–—-]\s+", s, maxsplit=1)
            if len(parts) == 2 and title_role(parts[1]):
                s = parts[1]
            else:
                continue
        if re.fullmatch(r"(?:resume|curriculum vitae|cv)", s, re.I):
            ledger[e.ref] = "source document title"
            continue
        pieces = re.split(r"(?<=\w)\s+(?=[●•])", s, maxsplit=1) if not MARK.match(s) else [s]
        label, colon, value = s.partition(":")
        if colon and value.strip() and not e.rows and not e.bullet and not MARK.match(s):
            slot = next(
                (key for key, pattern in ALIASES.items() if re.fullmatch(pattern, label.strip(), re.I)), None
            )
            if slot and slot not in (PROJECTS, JOBS):
                pieces = [label.strip(), value.strip()]
        for piece in pieces:
            m = MARK.match(piece)
            val = piece[m.end() :].strip() if m else re.sub(r"^#{1,6}\s+", "", piece).strip()
            if not val or re.fullmatch(r"(?:n/?a|not applicable|none|[-–—])", val, re.I):
                ledger[e.ref] = "list marker"
                continue
            # A role sometimes shares a line with the summary heading.
            summary_role = re.match(r"^(.+?)\s+[–—-]\s+(?:Profile|Professional) Summary\b", val, re.I)
            if summary_role:
                section = SUMMARY
                val = summary_role[1]
            destination = (
                None
                if (
                    summary_role
                    or e.rows
                    or m
                    or e.bullet
                    or PROJECT.match(val)
                    or DUTIES.match(val)
                    and section in (JOBS, PROJECTS)
                    or OVERVIEW.match(val)
                    or META.match(val)
                )
                else heading(val, e, section)
            )
            if (
                section == PROJECTS
                and destination
                and destination not in ALIASES
                and not EXTRA.fullmatch(destination)
                and META.match(following)
            ):
                destination = None
            if re.search(r"(?:tools used|tools & api framework|modules experience)\s*:$", val, re.I):
                section = SKILLS
                destination = None
            if section.casefold() in PRIVATE and re.match(r"^(?:location|experience)\s+\w", val, re.I):
                section = SUMMARY
            if destination:
                section = destination
                in_intro = False
                ledger[e.ref] = "section: " + destination
                continue
            if PROJECT.match(val) and (
                section not in (JOBS, PROJECTS)
                or re.match(r"^project\s+\d", val, re.I)
                and section == JOBS
                and not re.match(r"^project\s+\d+\s*:", val, re.I)
            ):
                section = PROJECTS
            if section.casefold() in PRIVATE:
                ledger[e.ref] = "privacy"
                continue
            if (in_intro or section == SUMMARY and not groups.get(SUMMARY)) and not role:
                role = title_role(val)
            dest = section
            break_match = re.match(r"^((?:career|maternity|employment|parental) break)\s*:\s*(.+)", val, re.I)
            if break_match:
                dest, val = break_match.groups()
            if dest == CERTS and re.search(r"\b(?:pursuing|in progress|studying for)\b", val, re.I):
                dest = "Training"
            value = normalize_dates(val, e.ref, issues)
            item = Item(text=value, refs=[e.ref], kind="bullet" if m or e.bullet else "text")
            if (
                dest == SUMMARY
                and (LINK.search(e.text) or PHONE.search(e.text))
                and re.fullmatch(r"[\w .'-]+,\s*[\w .'-]+", value)
            ):
                item = field(item, "Location", value)
            if e.rows:
                rows = [[normalize_dates(mask(c), e.ref, issues) for c in row] for row in e.rows]
                item.rows = [row for row in rows if any(row)]
                if not item.rows:
                    ledger[e.ref] = "privacy"
                    continue
                item.kind, item.widths = "table", e.widths
            groups.setdefault(dest, []).append((e, item))
            ledger[e.ref] = dest
    return name, role, groups


def looks_like_record(s):
    return bool(
        PROJECT.match(s)
        or META.match(s)
        or DUTIES.match(s)
        or OVERVIEW.match(s)
        or DATE_RANGE.search(s)
        or YEAR_RANGE.search(s)
        or "|" in s
        or title_role(s)
        or re.match(r"^(?:#\d+|B[. ]?Tech|B[.]Sc|Bachelor|Master|MBA|B\.Com)\b", s, re.I)
    )


def unwrap(rows, section):
    result = []
    previous = None
    for e, item in rows:
        s = item.text
        portfolio_title = (
            section == PROJECTS
            and previous
            and ("|" in previous.text or re.search(r".+ - .+\(", previous.text))
            and not previous.text.endswith(",")
        )
        if (
            result
            and e.soft
            and item.kind == "text"
            and not portfolio_title
            and not (looks_like_record(s) and not (e.wraps_previous and s[:1].islower()))
            and not re.match(r"^[^:]{1,55}:", s)
        ):
            prev = result[-1]
            # Keep short names, credentials and labels as independent facts.
            if (
                prev.kind not in ("table", "field")
                and not DUTIES.match(prev.text)
                and not prev.text.endswith(":")
                and (
                    e.wraps_previous
                    and (section == SUMMARY or prev.kind == "bullet")
                    or len(previous.text) > 68
                    and not re.match(r"^.{1,80} [-–—] ", s)
                    or s[:1].islower()
                    or s.startswith("(")
                    or prev.text.endswith((",", " and", " And", " of", " |", " &", " -"))
                    or section == CERTS
                    and s.startswith("For ")
                )
                and (not prev.text.endswith((".", "!", "?")) or s[:1].islower())
                and not DATE_RANGE.fullmatch(prev.text)
            ):
                prev.text += " " + s
                prev.refs.extend(item.refs)
                previous = e
                continue
        result.append(item)
        previous = e
    return result


def field(item, label, text):
    return Item(kind="field", label=label, text=text.strip(" |"), refs=item.refs)


def map_engagements(items, section, issues):
    blocks = []
    current = []

    def new():
        nonlocal current
        if current:
            blocks.append(current)
        current = []

    for idx, item in enumerate(items):
        s = item.text
        nxt = items[idx + 1].text if idx + 1 < len(items) else ""
        project = PROJECT.match(s)
        period = DATE_RANGE.search(s) or YEAR_RANGE.search(s)
        metadata = META.match(s)
        if item.kind == "table":
            labels = [c.strip(" :").casefold() for c in item.rows[0]]
            known = {
                "role",
                "designation",
                "project",
                "project name",
                "employer",
                "company",
                "client",
                "duration",
                "period",
                "location",
                "responsibilities",
                "description",
                "environment",
            }
            if any(c in known for c in labels):
                for values in item.rows[1:]:
                    new()
                    for label, value in zip(labels, values):
                        if not value:
                            continue
                        if label in ("project", "project name", "role", "designation") and not any(
                            entry.kind == "title" for entry in current
                        ):
                            current.append(
                                item.model_copy(update={"kind": "title", "text": value, "rows": []})
                            )
                        elif label == "responsibilities":
                            current.append(
                                item.model_copy(update={"kind": "bullet", "text": value, "rows": []})
                            )
                        else:
                            current.append(field(item, LABELS.get(label, label.capitalize()), value))
            elif all(
                len(row) == 2 and (DATE_RANGE.fullmatch(row[1]) or YEAR_RANGE.fullmatch(row[1]))
                for row in item.rows
            ):
                for title, duration in item.rows:
                    new()
                    current.append(item.model_copy(update={"kind": "title", "text": title, "rows": []}))
                    current.append(
                        field(
                            item,
                            "Duration" if DATE_RANGE.fullmatch(duration) else "Period as supplied",
                            duration,
                        )
                    )
            else:
                current.append(item)
            continue
        if DUTIES.match(s):
            continue
        ov = OVERVIEW.match(s)
        if ov:
            if ov[1]:
                current.append(item.model_copy(update={"kind": "text", "text": ov[1]}))
            continue
        if metadata:
            for segment in re.split(r"\s*\|\s*(?=[\w ]+:)", s):
                m = META.match(segment)
                if m and m[2].strip():
                    label = LABELS.get(m[1].lower(), m[1].capitalize())
                    if label == "Duration" and not DATE_RANGE.search(m[2]):
                        label = (
                            "Duration as supplied"
                            if ELAPSED.fullmatch(m[2].strip(" ."))
                            else "Period as supplied"
                        )
                    current.append(field(item, label, m[2]))
            continue
        if project and section == JOBS:
            current.append(field(item, "Project", project[1]))
            continue
        elapsed = ELAPSED.search(s.split("|")[-1]) if "|" in s else None
        role = title_role(s.strip("| "))
        job_sentence = re.match(
            r"^(?:working|worked)\s+as\s+(?:an?\s+)?(.+?)\s+(?:at|in|with)\s+(.+?)\s+from\s+", s, re.I
        )
        if job_sentence and period:
            role = job_sentence[1]
        parts = re.split(r"\s+[–—]\s+", s, maxsplit=1)
        employer_first = len(parts) == 2 and title_role(parts[1]) and not title_role(parts[0])
        new_record = (
            project
            or job_sentence
            or employer_first
            or (
                role
                and item.kind != "bullet"
                and s[:1].isupper()
                and ("|" in s or period or s == role or re.search(r"\s[–—-]\s", s))
            )
            or (
                section == PROJECTS
                and (
                    "|" in s
                    or not current
                    or re.match(r"^.{1,70} - .+\(", s)
                    or re.match(r"(?:environment|role|description)\s*:", nxt, re.I)
                )
            )
            or (
                section == JOBS
                and (DATE_RANGE.fullmatch(nxt) or YEAR_RANGE.fullmatch(nxt))
                and not any(i.kind == "title" for i in current)
            )
        )
        if section == JOBS and current and current[-1].label == "Duration" and not period and s == role:
            new_record = False
        if new_record and (item.kind != "bullet" or job_sentence):
            new()
            title = project[1] if project else s
            if period:
                title = title.replace(period[0], "").strip(" |():.–-")
            if employer_first:
                title = parts[1]
                current.append(field(item, "Employer", parts[0]))
            elif job_sentence:
                title = role
                current.append(field(item, "Employer", job_sentence[2]))
            elif elapsed:
                title = title[: title.rfind("|")].strip()
            if not project and role and "|" in title.strip("| "):
                left, right = title.strip("| ").split("|", 1)
                title = left.strip()
                if right.strip():
                    current.append(field(item, "Employer", right))
            elif not project and role and " – " in title:
                left, right = title.split(" – ", 1)
                if title_role(left):
                    title = left
                    current.append(field(item, "Employer", right))
            if title:
                current.insert(0, item.model_copy(update={"kind": "title", "text": title}))
            if period:
                current.append(
                    field(
                        item, "Duration" if DATE_RANGE.search(period[0]) else "Period as supplied", period[0]
                    )
                )
            elif elapsed:
                current.append(field(item, "Duration as supplied", elapsed[0]))
        elif period and item.kind != "bullet":
            before = s[: period.start()].strip(" |,")
            if before:
                if re.fullmatch(r"[\w .'-]+,\s*[\w .'-]+", before):
                    current.append(field(item, "Location", before))
                else:
                    current.append(item.model_copy(update={"text": before}))
            current.append(
                field(item, "Duration" if DATE_RANGE.search(period[0]) else "Period as supplied", period[0])
            )
            if after := s[period.end() :].strip(" |."):
                current.append(item.model_copy(update={"text": after}))
        else:
            current.append(item)
    new()
    # A preamble (for example the employer heading above several promotions)
    # belongs before its records, even when their dates sort differently.
    preamble = []
    if blocks and not any(i.kind == "title" or i.label == "Duration" for i in blocks[0]):
        preamble = blocks.pop(0)

    def date_key(block):
        value = next((i.text for i in block if i.label == "Duration"), "")
        return project_date_key(value)

    blocks.sort(key=date_key, reverse=True)
    output = preamble
    fallback_role = ""
    for block in blocks:
        if not fallback_role:
            fallback_role = next((i.text for i in block if i.label == "Role"), "")
            if not fallback_role and (section == JOBS or any(i.label == "Employer" for i in block)):
                fallback_role = next((title_role(i.text) for i in block if i.kind == "title"), "")
        # Reorder explicit metadata only before the narrative. Retain nested client
        # assignments, their dates and their duties in their original context.
        start = 0
        while start < len(block) and block[start].kind in ("title", "field"):
            start += 1
        periods = {i.text for i in block[:start] if i.label == "Duration"}
        if len(periods) > 1 and not any(i.label == "Project" for i in block[:start]):
            issues.append("Conflicting durations at " + block[0].refs[0] + ": " + " / ".join(sorted(periods)))

        def order(i):
            if i.kind == "title":
                return -1
            return META_ORDER.index(i.label) if i.label in META_ORDER else len(META_ORDER)

        group = sorted(block[:start], key=order) + block[start:]
        contributions_started = False
        for item in group:
            if item.kind == "bullet" and not contributions_started:
                output.append(Item(kind="duties", text="Key Contributions:", refs=item.refs))
                contributions_started = True
            output.append(item)
    return output, fallback_role


def map_resume(records: list[Evidence]) -> MappedResume:
    issues, ledger = [], {}
    name, role, groups = items_from_source(records, issues, ledger)
    sections = {}
    for section in (*ORDER, *(s for s in groups if s not in (*ORDER, EDUCATION)), EDUCATION):
        rows = groups.get(section, [])
        items = unwrap(rows, section)
        if section in (JOBS, PROJECTS):
            items, derived = map_engagements(items, section, issues)
            if not role or re.search(r"\d", role) and derived and not re.search(r"\d", derived):
                role = derived or role
        elif section == SKILLS:
            skills = []
            source = {e.ref: e for e, _ in rows}
            pending = None
            category = ""
            category_refs = []
            for i in items:
                if i.kind == "table":
                    for row in i.rows:
                        entry = (
                            field(i, row[0], ", ".join(filter(None, row[1:])))
                            if any(row[1:])
                            else field(i, "", row[0])
                        )
                        entry.kind = "bullet"
                        skills.append(entry)
                else:
                    if i.text.endswith(":"):
                        category = i.text.rstrip(":")
                        category_refs = i.refs
                        pending = None
                        continue
                    if pending is not None:
                        if not source[i.refs[0]].strong:
                            i.label = pending.text
                            i.refs = pending.refs + i.refs
                            skills.pop()
                        pending = None
                    label, sep, values = i.text.partition(":")
                    if sep and values.strip():
                        i = field(i, label.strip(), values.strip())
                        category = ""
                    elif category:
                        i.label = category
                        i.refs = category_refs + i.refs
                    elif not source[i.refs[-1]].soft and source[i.refs[-1]].strong and not i.label:
                        pending = i
                    i.kind = "bullet"
                    skills.append(i)
            items = []
            for i in skills:
                if items and i.label and i.label == items[-1].label:
                    items[-1].text += ", " + i.text
                    items[-1].refs.extend(i.refs)
                else:
                    items.append(i)
        elif section == EDUCATION:
            qualifications = []
            for item in items:
                starts_degree = re.match(
                    r"^(?:#?\d+[.) ]+)?(?:bachelor|master|graduat|post grad|b[ .]?(?:sc|a\b|tech|com|e\b)|"
                    r"m[ .]?(?:sc|tech|ca\b|ba\b)|diploma|ph\.?d|(?:10|12)th|high school|secondary)",
                    item.text,
                    re.I,
                )
                if (
                    qualifications
                    and not starts_degree
                    and item.kind == "text"
                    and qualifications[-1].kind != "table"
                ):
                    qualifications[-1].text += " · " + item.text
                    qualifications[-1].refs.extend(item.refs)
                else:
                    qualifications.append(item)
            items = qualifications
        if section not in (JOBS, PROJECTS):
            seen = set()
            unique = []
            for item in items:
                key = (item.label.casefold(), item.text.casefold())
                if key in seen:
                    ledger.update(dict.fromkeys(item.refs, "duplicate in " + section))
                else:
                    unique.append(item)
                    seen.add(key)
            items = unique
        if items:
            sections[section] = items
    if not sections:
        issues.append("No publishable resume sections were recognized.")
    audit_coverage(records, groups, sections, ledger, issues, name)
    return MappedResume(
        name=name, role=role, sections=sections, issues=list(dict.fromkeys(issues)), ledger=ledger
    )


def audit_coverage(records, groups, sections, ledger, issues, name):
    """Catch discarded evidence after splitting records, merging skills or reordering tables."""
    visible = defaultdict(set)

    def words(s):
        return set(re.findall(r"\w+", s.casefold()))

    for section, items in sections.items():
        for i in items:
            value = words(section + " " + i.label + " " + i.text)
            for ref in i.refs:
                visible[ref].update(value)
    # Only source labels and structural glue can disappear when fields are split.
    labels = words(
        " ".join(
            [
                *LABELS,
                *META_ORDER,
                "roles responsibilities profile summary name project "
                "description overview key contributions as at in from working worked an a and "
                "professional core engineering achievements period technologies",
            ]
        )
    )
    for record in records:
        ref = record.ref
        if ledger.get(ref) not in groups:
            continue
        raw = MARK.sub("", mask(record.text))
        if re.fullmatch(r".{1,50}:\s*(?:n/?a|not applicable|none|[-–—])", raw, re.I):
            continue
        if DUTIES.match(raw) or re.fullmatch(r"[^:]{1,50}:\s*", raw):
            continue
        raw = re.sub(r"^(?:#\d+|project\s+\d+)\s*[:–—-]?", "", raw, flags=re.I)
        if words(normalize_dates(raw, ref, [])) - visible[ref] - labels - words(name) - words(ledger[ref]):
            issues.append(f"Review unmapped source content at {ref}.")
