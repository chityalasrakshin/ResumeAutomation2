"""Select one skills evidence scope before reconciling source rows and model suggestions."""

import re
from dataclasses import dataclass, field

from resume_automation.compat.universal.mapping import title_role
from resume_automation.compat.universal.schema import split_skills
from resume_automation.core.cleaning import normalize_bullet
from resume_automation.core.evidence.section_evidence import section_heading, section_parts, supported
from resume_automation.core.evidence.skill_lists import (
    COLUMN_LABEL, _NARRATIVE, _SKILL_CATEGORY, _TEST_LEVEL, clean_skill, recover_usage,
    skill_boundary, skill_columns, skill_section,
)


@dataclass
class Block:
    rows: list[tuple[str, str]] = field(default_factory=list)
    narrative: list[str] = field(default_factory=list)


def section_title(label):
    return skill_section(label) or re.match(
        r"^(?:skill sets?\s*[/&]|technical\b.*\b(?:expertise|skills)\b)", label, re.I
    )


def heading_like(line):
    words = re.findall(r"[\w]+", line)
    return (bool(words) and len(words) <= 9 and not re.search(r"[,.;|()]", line)
            and all(w[0].isupper() or w in {"and", "of", "in", "the", "to", "for"} for w in words))


def named_pair(line, bullet, hints, previous_category):
    match = re.fullmatch(r"([\w ,&/()+.-]{1,90}?)\s*(?::|\s[-\u2013\u2014]\s)\s*(.+)", line)
    if match:
        return match.groups()
    if bullet or (line.startswith("|") and not line.endswith("|")):
        return None
    cells = line.strip("| ").split("|")
    if len(cells) == 2:
        return tuple(cell.strip() for cell in cells)
    if "," in line:
        match = COLUMN_LABEL.match(line)
        prefix = match[1] if match else next((
            h for h in hints if h != previous_category and "," not in h and line.startswith(h + " ")
        ), "")
        if prefix:
            return prefix, line[len(prefix):].strip()
    return None


def skill_blocks(text, hints):
    blocks = []
    block = None
    group = ""
    columns = []
    last_named = False
    lines = [normalize_bullet(raw) for raw in text.splitlines() if raw.strip()]
    for i, raw in enumerate(lines):
        bullet = raw.startswith("- ")
        line = re.sub(r"^#{1,6}\s+", "", raw.removeprefix("- ")).strip("* _")
        label, detail = section_parts(line)
        following = lines[i + 1] if i + 1 < len(lines) else ""
        if not bullet and section_title(label) and (not detail or (block is None and not blocks)):
            if block is None:
                block = Block()
                blocks.append(block)
            # A secondary heading over pipe-delimited lists is itself a category.
            group = label if block.rows and following.startswith("- ") and "|" in following else ""
            columns = []
            last_named = False
            if detail:
                block.narrative.append(detail)
            continue
        if block is None:
            # Headerless tables still supply an authoritative block. Require a column
            # header or adjacent skill fields to distinguish them from project metadata.
            next_label, next_value = section_parts(following)
            header = re.fullmatch(r"(?:skill )?category\s*\|.+", line.strip("| "), re.I)
            if not header and not (detail and _SKILL_CATEGORY.fullmatch(label)
                                   and next_value and _SKILL_CATEGORY.fullmatch(next_label)):
                continue
            if blocks:
                continue
            block = Block()
            blocks.append(block)
            last_named = False
            if header:
                continue
        if headers := skill_columns(line):
            columns = headers
            continue
        if columns and len(cells := line.strip("| ").split("|")) == len(columns):
            block.rows.extend(zip(columns, cells))
            continue
        columns = []
        if line.casefold().strip("| ").startswith(("category |", "skill category |")) or re.fullmatch(r"[ |:-]+", line):
            continue
        pair = named_pair(line, bullet, hints, block.rows[-1][0] if last_named else "")
        boundary = skill_boundary(line, label)
        if pair and not boundary and not _NARRATIVE.match(pair[0]) and len(pair[0].split()) <= 10:
            block.rows.append(pair)
            group = ""
            last_named = True
            continue
        if not bullet and (boundary or section_heading(label)):
            block = None
            continue
        if not bullet and heading_like(line.rstrip(":")) and following.startswith("- ") and "|" in following:
            group = line.rstrip(":")
            continue
        previous = block.rows[-1][1] if last_named and block.rows else (block.narrative or [""])[-1]
        wrapped = (previous.endswith((",", "&", "|", " and")) or previous.count("(") > previous.count(")")
                   or line.startswith("|") or line[:1].islower())
        formatted_heading = raw.startswith(("#", "**")) or line.endswith(":")
        next_heading = previous and heading_like(line) and (
            following.startswith("- ") or line.isupper() or len(line.split()) > 1 or _NARRATIVE.match(following)
        )
        if not bullet and (formatted_heading or (not wrapped and next_heading)):
            block = None
            continue
        if group and bullet:
            block.rows.append((group, line))
            last_named = True
        elif not bullet and last_named and block.rows:
            category, value = block.rows[-1]
            block.rows[-1] = (category, value + " " + line)
        elif not bullet and block.narrative:
            block.narrative[-1] += " " + line
        else:
            block.narrative.append(line)
            last_named = False
    for candidate in blocks:
        candidate.narrative = [line for line in candidate.narrative
                               if not re.fullmatch(r"[-\u2013\u2014?]|n/?a|none|not (?:listed|provided|applicable)", line, re.I)]
    structured = [b for b in blocks if b.rows]
    return structured or [b for b in blocks if b.narrative]


def row_items(value):
    # Pipes mark complete cells. Commas inside a pipe cell can qualify one item.
    separators = "|" if "|" in value else ",;"
    for item in split_skills(value, separators=separators):
        # Separately named products after a parenthetical list or a product name.
        item = re.sub(r"(?<=\))\s+and\s+(?=[A-Z])", ";", item)
        if re.fullmatch(r"[A-Z][\w.+/#-]*(?: [A-Z][\w.+/#-]*)* and [A-Z][\w.+/#-]*(?: [\w.+/#-]+)*", item):
            item = item.replace(" and ", ";")
        for part in split_skills(item, separators=";"):
            if name := clean_skill(part):
                yield name


def skill_key(item):
    token = re.sub(r"[\s-]+", "", item.casefold())
    if re.fullmatch(r"mssqlserver(?:\d{4}(?:/\d{4})*)?", token):
        return "mssqlserver"
    return {"hpalm": "alm", "msvsloadtester": "msvsloadtest"}.get(token, token)


def named_skill_items(text, hints):
    return {item for block in skill_blocks(text, hints) for _, row in block.rows for item in row_items(row)}


def skill_prompt(text):
    blocks = skill_blocks(text, {})
    if not blocks:
        return ""
    rows = [f"{label}: {value}" for block in blocks for label, value in block.rows]
    narrative = [line for block in blocks for line in block.narrative]
    return ("\n\nSelected skills evidence (same resume). Named rows:\n" + "\n".join(rows)
            + "\nUncategorized skills evidence. Group these under short subject labels. "
            "Do not use the bullet text or section title as a category. Copy complete names only:\n"
            + "\n".join(narrative))


# Recover shared suffixes in enumerations such as "unit, system and integration testing".
_COORDINATED = re.compile(
    r"(?<![\w-])((?:[\w-]+(?:,\s*(?:and\s+)?| and ))+[\w-]+) "
    r"(API testing|testing|validation)\b", re.I
)


def coordinated_items(lines):
    groups = []
    for line in lines:
        for match in _COORDINATED.finditer(line):
            qualifiers = re.split(r",\s*(?:and\s+)?| and ", match[1], flags=re.I)
            suffix = match[2]
            if suffix.lower() == "testing":
                qualifiers = [q for q in qualifiers if re.fullmatch(
                    _TEST_LEVEL + r"|functional|compatibility|exploratory|sanity|UAT|SIT", q, re.I)]
            else:
                # "data migration testing, SQL validation" contains two complete
                # activities. Only coordinate parallel acronyms such as XML and JSON.
                qualifiers = [q for q in qualifiers if q.isupper()]
            groups.append([q if q.upper() in {"UAT", "SIT"} else f"{q} {suffix}" for q in qualifiers])
    return groups


def fitting_group(label, named):
    words = set(label.casefold().split())
    for category in named:
        if category.casefold() == label.casefold():
            return category
    # A source's general tools row can accommodate a more specific tool group.
    for category in named:
        if category.casefold() in {"tools", "other tools"} and "tools" in words:
            return category
        source_words = set(re.findall(r"\w+", category.casefold()))
        if source_words and words and (source_words <= words or words <= source_words):
            return category
    return label


def complete_narrative_lists(result, lines, seen):
    """Recover a coordinated peer of verified items in a comma-separated competency list."""
    for line in lines:
        cells = list(split_skills(line))
        if len(cells) < 3 or _NARRATIVE.match(line):
            continue
        tail = re.fullmatch(r"([\w -]+) and ([\w -]+)\.?", cells[-1])
        if not tail:
            continue
        for group in result.values():
            keys = {skill_key(item) for item in group}
            if skill_key(tail[1]) not in keys or not any(skill_key(c) in keys for c in cells[:-1]):
                continue
            peer = tail[2].strip()
            if 1 <= len(peer.split()) <= 4 and skill_key(peer) not in seen:
                group.append(peer)
                seen.add(skill_key(peer))
            break


def selected_skills(categories, text, *, issues=None):
    blocks = skill_blocks(text, categories)
    result = {}
    for block in blocks:
        for category, value in block.rows:
            items = result.setdefault(category, [])
            seen = {skill_key(s) for s in items}
            for item in row_items(value):
                if skill_key(item) not in seen:
                    items.append(item)
                    seen.add(skill_key(item))
    narrative = [line for block in blocks for line in block.narrative]
    if issues is not None:
        issues.extend(f"Unsupported skill: {item}" for values in categories.values() for item in values
                      if not supported(item, text))
    recovered = {}
    if not blocks:
        # Job titles and isolated words cannot support a fallback model item.
        narrative = [line for line in text.splitlines() if re.search(
            r"\b(?:using|uses?|used|built|implemented|designed|developed|automated|tested|"
            r"performed|managed|experience in|proficient in)\b", line, re.I)
            and not title_role(line)
            and not re.search(r"\b(?:no|never|not|without)\b", line, re.I)]
        for line in text.splitlines():
            label, detail = section_parts(line)
            if detail and _SKILL_CATEGORY.fullmatch(label):
                category = "Tools" if label.lower().endswith("environment") else label
                recovered.setdefault(category, []).extend(row_items(detail))
    recover_usage(recovered, "\n".join(narrative))
    coordinated = coordinated_items(narrative)
    narrative.extend(item for group in coordinated for item in group)
    named = list(result)
    # PDF wraps within a noun phrase must not turn its halves into separate skills.
    joined = " ".join(narrative)
    wrapped_pairs = re.findall(r"(\b[\w-]+)\s*\n[ \t]*([a-z][\w-]*)", text)
    fragments = {part.casefold() for left, right in wrapped_pairs
                 if supported(left + " " + right, joined) for part in (left, right)}
    qualified = {item.split(" ", 1)[0].casefold() for group in coordinated for item in group
                 if " " in item}
    seen = {skill_key(s) for values in result.values() for s in values}
    suggestions = [*categories.items(), *recovered.items()]
    if not named and blocks and not any(categories.values()):
        suggestions.extend(("Tools" if "|" in line else "Technical Skills", list(row_items(line))) for line in narrative
                           if not _NARRATIVE.match(line))
    for group in coordinated:
        overlap = {item.casefold() for item in group}
        category = next((k for k, values in categories.items()
                         if any(v.casefold() in overlap for v in values)), "Testing Methods")
        if group and category == "Testing Methods":
            category = next((k for k, values in categories.items() if any(
                item.casefold().startswith(v.casefold() + " ") for item in group for v in values
            )), category)
        suggestions.append((category, group))
    # A purpose or scope clause describes where the skill was applied.
    # It cannot independently establish a skill in that sentence.
    contexts = [re.split(r"\s+(?:for|to ensure|to validate)\s+", line,
                         maxsplit=1, flags=re.I)[0] for line in narrative]
    for label, values in suggestions:
        label = label.strip()
        if (not label or re.search(r"[:|\n]", label) or len(label.split()) > 8
                or any(label.casefold() == line.casefold() for line in narrative)):
            continue
        target = fitting_group(label, result if label in recovered else named)
        if not blocks and target == "Tools & Technologies":
            target = "Tools"
        for value in values:
            item = clean_skill(value)
            if (not item or item.casefold() in fragments or item.casefold() in qualified
                    or _NARRATIVE.match(item) or len(item.split()) > 12):
                continue
            if not (not blocks and value in recovered.get(label, [])
                    or any(supported(item, line) for line in contexts)):
                continue
            if any(supported(item, other) for group in result.values() for other in group
                   if other.casefold().startswith(item.casefold() + " (")):
                continue
            if skill_key(item) not in seen:
                if label in recovered and any(k.casefold() == item.casefold() for k in result):
                    continue
                result.setdefault(target, []).append(item)
                seen.add(skill_key(item))
    complete_narrative_lists(result, [line for block in blocks for line in block.narrative], seen)
    return {k: v for k, v in result.items() if v}
