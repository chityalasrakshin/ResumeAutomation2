"""Format verified education entries for the generated documents."""

import re

from resume_automation.core.evidence.education import starts_qualification

_YEAR = r"(?:19|20)\d{2}"
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+|(?:0?[1-9]|1[0-2])/"
_PERIOD = re.compile(
    rf"\b(?:{_MONTH})?(?P<start>{_YEAR})\b"
    rf"(?:\s*(?:[-–—]|to)\s*(?:{_MONTH})?(?P<end>{_YEAR}|\d{{2}}|present|ongoing)\b)?", re.I,
)
_INSTITUTION = re.compile(
    r"\b(?:college|university|institute|polytechnic|academy|school|IIT|NIT|MIT|BITS)\b", re.I,
)
_GRADE = re.compile(
    r"\b(?:with\s+)?(?:an?\s+)?(?:aggregate|c?gpa|percentage|marks|grade|score)\b"
    r"|\b\d+(?:\.\d+)?\s*(?:%|c?gpa\b)", re.I,
)
_LABEL = re.compile(r"^(?:qualification|institution|college(?: name)?|university(?: name)?|degree|"
                    r"(?:graduation )?year(?: of (?:study|passing|graduation|completion))?)\s*:\s*", re.I)
_SPLIT = re.compile(r"(\s*[,;:–—]\s*|\s+-\s+|\s+(?:from|at)\s+)", re.I)


def format_education(values: list[str]) -> list[str]:
    """Emit one qualification | institution | year line per verified entry."""
    result = []
    for value in values:
        program = institution = ""
        years = []
        for cell in re.split(r"[|\n]", value):
            cell = " ".join(cell.split())
            label = _LABEL.match(cell)
            cell = cell[label.end():] if label else cell
            date = _PERIOD.search(cell)
            if date:
                years.extend(year for year in date.group("start", "end") if year)
                after = cell[date.end():].lstrip(" ),–—-")
                before = re.sub(r"\b(?:in|from|during)\s*$", "", cell[:date.start()].rstrip(" ("))
                # A dated column can end with a description of the coursework.
                if after.startswith(":") and not starts_qualification(after) and not _INSTITUTION.search(after):
                    after = ""
                cell = before + ", " + after

            if _GRADE.match(cell):
                continue
            pieces = _SPLIT.split(cell)
            for index in range(0, len(pieces), 2):
                part = _GRADE.split(pieces[index], maxsplit=1)[0].strip(" .")
                if not part:
                    continue
                named_institution = label and label[0].lower().startswith(("institution", "college", "university"))
                if starts_qualification(part) and not (_INSTITUTION.search(part) or named_institution):
                    program = part if not program else program + " " + part
                elif _INSTITUTION.search(part) or named_institution:
                    if not institution:
                        institution = re.sub(r"\s+under$", "", part, flags=re.I)
                elif not program and (not institution or index == 0):
                    program = part
                elif program and not institution:
                    if index == 0 or pieces[index - 1].strip().lower() in {"at", "from"}:
                        institution = part
                    else:
                        program += pieces[index - 1] + part
        period = " – ".join(dict.fromkeys(years))
        entry = " | ".join(filter(None, (program, institution, period)))
        if entry:
            result.append(entry)
    return result
