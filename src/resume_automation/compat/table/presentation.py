import re

from resume_automation.compat.table.schema import CoforgeResumeSchema

MONTHS = "January February March April May June July August September October November December".split()
MONTH_NUMBER = r"(?:0?[1-9]|1[0-2])"
YEAR = r"(?:19|20)\d{2}"
MONTH_WORD = "|".join(sorted({s for m in MONTHS for s in (m, m[:3])} | {"Sept"}, key=len, reverse=True))
DAY = r"(?:0?[1-9]|[12]\d|3[01])"
DAY_WORD = rf"{DAY}(?:st|nd|rd|th)?"
MONTH_NAME = rf"(?:{MONTH_WORD})\.?"
WORD_DATE = (rf"(?:{MONTH_NAME}\s+{DAY_WORD},?\s+{YEAR}|(?:{DAY_WORD}[\s./-]+)?"
             rf"{MONTH_NAME}(?:[\s,’'/-]*{YEAR}|[\s,’'/-]*\d{{2}}))")
DATE = rf"(?:(?:{DAY}[/.-])?{MONTH_NUMBER}[/.-]{YEAR}|{YEAR}[-/.]{MONTH_NUMBER}(?:[-/.]{DAY})?|{WORD_DATE})"
CURRENT = r"(?:present|current|ongoing|now|(?:till|to)\s+(?:date|now))"
DATE_RANGE = re.compile(
    rf"(?<!\w)({DATE})\s*(?:[-–—]|\bto\b|\buntil\b|(?=\btill\s+(?:now|date)\b))\s*"
    rf"({DATE}|{CURRENT})(?!\w)", re.I,
)


def project_date_key(value):
    """Sort by latest end date, then start date; unknown dates come last."""
    token = rf"(?:{DATE}|{YEAR}|{CURRENT})"
    parts = re.findall(rf"(?<!\w){token}(?!\w)", value, re.I)

    def date(part):
        if re.fullmatch(CURRENT, part, re.I):
            return (9999, 12, 31)
        numbers = re.findall(r"\d+", part)
        word = re.search(MONTH_WORD, part, re.I)
        if word:
            year = int(numbers[-1])
            year += (1900 if year >= 69 else 2000) if year < 100 else 0
            month = next(i for i, name in enumerate(MONTHS, 1)
                         if name.lower().startswith(word[0][:3].lower()))
            day = int(numbers[0]) if len(numbers) > 1 else 0
        elif len(numbers) == 1:
            year, month, day = int(numbers[0]), 0, 0
        elif len(numbers[0]) == 4:
            year, month = map(int, numbers[:2])
            day = int(numbers[2]) if len(numbers) > 2 else 0
        else:
            year, month = int(numbers[-1]), int(numbers[-2])
            day = int(numbers[0]) if len(numbers) > 2 else 0
        return year, month, day

    dates = [date(part) for part in parts]
    return (dates[-1], dates[0]) if dates else ((0, 0, 0), (0, 0, 0))


def display_duration(value):
    match = DATE_RANGE.search(value)
    if not match:
        return ""

    def endpoint(token):
        if re.fullmatch(CURRENT, token, re.I):
            return "Present"
        parts = re.findall(r"\d+", token)
        word = re.search(MONTH_WORD, token, re.I)
        if word:
            month, year = word[0], parts[-1]
        elif len(parts[0]) == 4:
            year, month = parts[:2]
        else:
            month, year = parts[-2:]
        if len(year) == 2:
            year = ("19" if int(year) >= 69 else "20") + year
        name = MONTHS[int(month) - 1] if month.isdigit() else next(
            m for m in MONTHS if m.lower().startswith(month[:3].lower()))
        return f"{name[:3]} {year}"

    return " - ".join(endpoint(part) for part in match.groups())


def resume_filename(resume):
    visible = display_resume(resume)
    role = next((p.role for p in visible.projects if p.role.strip()), "")
    role = re.split(r"\s+experience\s*:|\s*\(", role, maxsplit=1, flags=re.I)[0].strip(" –—-")
    # Use the core lead title when the resume gives a consulting designation.
    lead = re.fullmatch(r"(?:(?:Sr\.?|Senior)\s+)?(.+?\bLead)\s+Consultant", role, re.I)
    if lead:
        role = lead[1]

    def clean(part):
        part = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "", part)
        return " ".join(part.split())[:100].strip(" .")

    name = clean(visible.full_name) or "Candidate Profile"
    stem = " - ".join(filter(None, (name, clean(role))))
    # Windows also reserves device names followed by a period.
    if re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", stem, re.I):
        stem = "_" + stem
    return stem + ".docx"


def without_contacts(resume, value):
    patterns = [r"[\w.+%-]+@[\w.-]+\.[A-Za-z]{2,}"]
    digits = re.sub(r"\D", "", resume.phone or "")
    if digits:
        patterns.append(r"(?<!\d)\+?" + r"[\s().-]*".join(digits) + r"(?!\d)")
    contact = re.compile("|".join(patterns), re.I)

    def clean(value):
        if isinstance(value, str):
            return contact.sub("", value).strip()
        if isinstance(value, list):
            return [item for entry in value if (item := clean(entry))]
        if isinstance(value, dict):
            return {clean(k): clean(v) for k, v in value.items()}
        return value

    return clean(value)


def display_resume(resume):
    """Remove contact details repeated in narrative fields before publishing."""
    return CoforgeResumeSchema.model_validate(without_contacts(resume, resume.model_dump(exclude={"email", "phone"})))
