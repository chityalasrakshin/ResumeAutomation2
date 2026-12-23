import re

MARKS = r"[▸●»•▪➢☐☑☒✓✔✕✗✘✅⬜◦⁃⮚○■□◆◇►➤★❖\uf076\uf0a7]\ufe0f?"
PAGE = re.compile(r"(?:.*\|\s*)?page\s*\d+(?:\s*(?:of|/)\s*\d+)?|\d+\s+of\s+\d+", re.I)


def normalize_bullet(line):
    return re.sub(r"^(?:(?:" + MARKS + r"|[-*–—·]\s+)\s*)+", "- ", line.strip())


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
        if PAGE.fullmatch(line) or re.fullmatch(r"official\s*:\s*sensitive", line, re.I):
            continue
        line = normalize_bullet(line)
        line = re.sub(MARKS, " ", line)
        line = re.sub(r"\|(?:\s*\|)+", " ", line)
        line = re.sub(r"\.(?:\s+\.)+\s*$", ".", line)
        line = " ".join(line.split())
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


def split_word_stories(text):
    """Separate running stories from section text while retaining textbox content."""
    if not text.startswith(("[Header", "[Footer", "[Textbox] ")):
        return [], [], text
    headers, footers, body = [], [], []
    for line in text.splitlines():
        match = re.match(r"^\[(Header|Footer)(?: textbox)?\] (.*)", line)
        if match:
            (headers if match[1] == "Header" else footers).append(match[2])
        else:
            body.append(line.removeprefix("[Textbox] "))
    return headers, footers, "\n".join(body).lstrip("\n")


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
