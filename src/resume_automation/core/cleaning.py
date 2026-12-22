import re

MARKS = r"[▸●»•▪➢]"
HEADINGS = {
    "key projects": "Projects",
    "selected project highlights": "Projects",
    "tools & technology": "Skills",
    "tools & technologies": "Skills",
    "education, certifications & professional development": "Qualifications",
}


def clean_text(raw):
    lines = []
    in_skills = False
    raw = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", raw.replace("\x02", "-"))
    raw = re.sub(r"(?<=[a-z])(?=(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{4})", " ", raw)
    for line in raw.splitlines():
        line = line.strip()
        if re.fullmatch(r"(?:.*\|.*?)?page\s+\d+\s+of\s+\d+|official\s*:\s*sensitive", line, re.I):
            continue
        bullet = re.match(r"(?:[-*]\s*)?" + MARKS, line)
        line = re.sub(MARKS, " ", line)
        line = re.sub(r"\|(?:\s*\|)+", " ", line)
        line = re.sub(r"\.(?:\s+\.)+\s*$", ".", line)
        line = " ".join(line.split())
        if bullet:
            line = "- " + line.lstrip("-* ")
        label = line.casefold().strip(" #-:")
        heading = HEADINGS.get(label)
        if heading or re.fullmatch(
            r"(?:technical |key |core )?skills|education|experience|projects|summary|certifications|achievements",
            label,
        ):
            in_skills = heading == "Skills" or label.endswith("skills")
        if heading:
            line = f"[{heading}]"
        elif (
            not in_skills
            and line
            and lines
            and lines[-1]
            and not re.search(r"[:|]", line)
            and not re.match(r"[-*]|\d+[.)]\s", line)
            and line[0].islower()
            and re.search(r"\b(?:and|or|with|of|for|to|the|a|an|including|across)$", lines[-1], re.I)
        ):
            lines[-1] += " " + line
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def decode_text(content):
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        value = content.decode("utf-16")
    else:
        try:
            value = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            value = content.decode("cp1252")
    if re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f]", value):
        raise ValueError("Binary data in text file.")
    return value.replace("\f", "\n")
