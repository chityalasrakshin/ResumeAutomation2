"""Organize quoted profile text into the statements used by the Word list."""

import re

_MARKER = re.compile(
    r"[•●▪◦⁃✔➢⮚»\uf076\uf0a7\uf0b7]|(?:^|(?<=\s))·(?=\S)|\n[ \t]*\n|"
    r"^[ \t]*(?:[-*o–—]|\(?\d+[.)])(?=\s|$)", re.M
)
_LABEL = re.compile(
    r"^[#*\s]*(?:(?:professional|profile|career|executive|personal)\s+)?"
    r"(?:summary|objective|profile)\b[* ]*(?:\s*[:.–—-]\s*|$)", re.I
)
_SENTENCE = re.compile(
    r"(?<!\b[A-Z]\.)(?<!\bSr\.)(?<!\bJr\.)(?<!\be\.g\.)(?<!\bi\.e\.)"
    r"(?<=[.!?])\s+(?=[A-Z])"
)


def summary_items(values):
    items = []
    pending = ""
    for value in values:
        for fragment in _MARKER.split(value):
            text = " ".join(_LABEL.sub("", line.strip()) for line in fragment.splitlines())
            text = " ".join(text.split())
            if not text or re.fullmatch(r"(?:Sr|Jr)\.?", text, re.I):
                continue
            text = pending + text
            pending = ""
            if re.search(r"\b(?:Sr|Jr)\.$", text, re.I):
                pending = text + " "
            else:
                items.extend(_SENTENCE.split(text))
    if pending:
        items.extend(_SENTENCE.split(pending.strip()))
    return items
