"""Recognize qualification boundaries and their continuation lines within education."""

import re


def school_qualification(value: str) -> bool:
    return bool(re.search(
        r"\b(?:high school|higher secondary|senior secondary|secondary school|matriculation|"
        r"intermediate|SSC|SSLC|HSC|CBSE|ICSE|(?:10th|12th)(?:\s+(?:grade|standard))?|"
        r"(?:class|grade|standard)\s+(?:10|12|X|XII))\b", value, re.I))


_QUALIFICATION = re.compile(
    r"\b(?:bachelor(?:['’]?s)?|master(?:['’]?s)?|doctorate|doctor of|diploma|degree(?! college)|"
    r"(?:post[ -]?)?graduat(?:ion|e)|ph\.?\s?d|[bm]\.?\s?(?:tech|eng|sc|com|ca|ba|phil)|"
    r"[bm]\.?[aes])\b", re.I)
_INSTITUTION = re.compile(r"\b(?:university|college|institute|polytechnic|academy|school of)\b", re.I)
_DETAIL = re.compile(
    r"^(?:(?:19|20)\d{2}\b|(?:[a-z]{3,9}\.?\s+(?:19|20)\d{2})\b|"
    r"(?:c?gpa|grade|percentage|marks|score|graduation (?:date|year)|year of (?:passing|graduation|completion))\b|"
    r"\d+(?:\.\d+)?\s*(?:%|/\s*(?:10|4|100)\b|c?gpa\b))", re.I)
_COLUMN = re.compile(r"(?:degree|qualification|course|speciali[sz]ation|institution|institute|university|college|"
                     r"board|year(?: of (?:passing|graduation|completion))?|dates|grade|c?gpa|percentage|marks)", re.I)


def starts_qualification(line):
    return bool(_QUALIFICATION.search(line) or school_qualification(line))


def education_entries(values):
    """Keep one entry per qualification, including its institution, dates and grades."""
    entries = []
    for value in values:
        for raw in value.splitlines():
            line = re.sub(r"^\s*(?:[-*•▪●»]|#?\d+[.)]|#\d+)\s+", "", raw).strip(" |\t")
            if not line or ("|" in line and all(_COLUMN.fullmatch(cell.strip()) for cell in line.split("|"))):
                continue
            number = re.match(r"^\d{1,2}\s+(?=[A-Za-z])", line)
            if number and _QUALIFICATION.match(line[number.end():]):
                line = line[number.end():]
            previous = entries[-1] if entries else ""
            detail = _DETAIL.match(line)
            if previous and not starts_qualification(line[detail.end():] if detail else line):
                if detail or (_INSTITUTION.search(line) and starts_qualification(previous)
                              and not _INSTITUTION.search(previous)):
                    entries[-1] = previous + " | " + line
                    continue
                if previous.endswith((",", ":", "(", " &", " –", " -")) or re.search(r"\b(?:in|of|and)$", previous, re.I):
                    entries[-1] = previous + " " + line
                    continue
            elif (previous and _INSTITUTION.search(previous) and not starts_qualification(previous)
                  and not _INSTITUTION.search(line)):
                entries[-1] = previous + " | " + line
                continue
            entries.append(line)
    return entries
