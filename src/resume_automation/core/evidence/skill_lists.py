"""Recover named skill categories and tool lists from paragraphs and table rows."""

import re

from resume_automation.compat.universal.mapping import PROJECTS, SKILLS
from resume_automation.compat.universal.schema import SOFT_SKILLS, split_skills
from resume_automation.core.cleaning import normalize_bullet
from resume_automation.core.evidence.section_evidence import (
    QUALIFICATIONS,
    private_line,
    section_boundary,
    section_heading,
    section_parts,
)
from resume_automation.templates.template2.presentation import DATE_RANGE

_SKILL_SECTION = re.compile(
    r"(?:(?:technical|technology|key|core|primary|secondary|professional|relevant|IT)\s+)*"
    r"(?:skills?(?: sets?)?|competenc(?:y|ies)|expertise|proficienc(?:y|ies)|toolkit|toolbox)"
    r"(?:\s+(?:and|&)\s+(?:tools|technologies))?"
    r"|system experience|technical environment|areas? of expertise|core [\w &/-]+ expertise|(?:tech(?:nology)?|technical) stacks?|technical proficiencies"
    r"|(?:tools|methods|methodologies|technologies)\s*(?:&|and|/)\s*(?:tools|technologies|methods)",
    re.I,
)
_SKILL_CATEGORY = re.compile(
    r"(?:(?:(?:programming|query|scripting) )?languages?|(?:cloud|data|cloud & data) platforms?|"
    r"databases?(?: & storage)?|frameworks?(?: & libraries)?|libraries|operating systems?|"
    r"(?:[\w&/-]+\s+){0,3}tools(?: used)?|"
    r"cloud(?: & devops)?|devops|ci/cd|data integration|etl(?: & data integration)?|"
    r"testing & quality|methodologies(?: & frameworks)?|methods|technolog(?:y|ies)|"
    r"(?:(?:SAP|ERP|project) )?modules?(?: knowledge)?|(?:project )?environment)",
    re.I,
)
_SKILL_BOUNDARY = re.compile(
    r"(?:.*\b(?:experience|projects?|education|qualifications?|certifications?|employment|"
    r"responsibilities|summary|achievements?|accomplishments?|awards?|interests|hobbies|publications)|"
    r"project(?:\s*#?\d+| (?:details|name|title|description|overview|duration))?|"
    r"role|(?:\d+[.)]?\s+)?client(?: name)?|organi[sz]ation|company|employer|duration|location|domain|languages known|"
    r"spoken languages|soft skills|interpersonal skills|contact(?: details)?|(?:work|employment|career) history|"
    r"personal (?:details|information)|references?|training)",
    re.I,
)

_EXPERIENCE_PREFIX = re.compile(
    r"^(?:(?:hands-on )?experience (?:with|in|using)|(?:working |strong )?(?:knowledge|understanding) of|"
    r"proficient in|familiar with|expertise in)\s+", re.I)
_NARRATIVE = re.compile(
    r"^(?:strong|excellent|responsible|ability|worked|working|managed|led|designed|developed|"
    r"built|created|delivered|supported|implemented|define|ensure|coordinate|align|track|proven|"
    r"automated|configured|performed|prepared|contributed|mentored|facilitated|provided|skilled in|"
    r"directed|executed|validated|tested|including|applied|maximizing|improving|ensuring|participated|"
    r"collaborated|knowledge of|experience in|no experience|not familiar)\b", re.I)
_TEST_LEVEL = (r"(?:system integration|user acceptance|factory acceptance|unit|system|acceptance|regression|"
               r"integration|cutover|smoke|performance|load|security|accessibility|end-to-end)")
_TEST_METHOD = re.compile(rf"\b({_TEST_LEVEL}(?:(?:,\s*(?:and )?| and ){_TEST_LEVEL})*) testing\b"
                          r"(?: \(([A-Z0-9-]+)\))?", re.I)
_TOOL_USAGE = re.compile(
    r"\b(?:using|built with|written in|deployed on|(?:built|developed|automated) [\w -]{1,50}? with)\s+"
    r"(.+?)(?=\s+(?:to|for|across|within|during|while|which|that)\s+|\s+and\s+[a-z]+ed\b|[;|]|\.\s|$)", re.I)
_DELIVERY_METHOD = re.compile(r"\b(?:Agile|Scrum|Kanban|Waterfall)\b(?=\s+(?:daily |software )?"
                              r"(?:stand[- ]?ups?|methodolog\w*|practices?|process(?:es)?|development|sprints?))", re.I)


def skill_items(content, *, coordinated=False):
    """Read short names, keeping versions and qualifications inside parentheses intact."""
    content = content.strip().rstrip(".")
    if _NARRATIVE.match(content):
        return
    content = re.sub(r"(?<=\))\s+or\s+(?=[A-Z])", ", ", content)
    for value in split_skills(content, separators=",;\u2022\n"):
        value = clean_skill(value)
        # In a product list, two names may share the final comma-separated cell.
        # A competency such as "Research and Development" is a single entry.
        names = value.split(" and ") if coordinated else [value]
        if not all(re.fullmatch(r"[A-Z.][\w.+/#-]*", name) for name in names):
            names = [value]
        for item in names:
            if (item and len(item.split()) <= 8 and not item.endswith(":") and not _NARRATIVE.match(item)
                    and item.casefold() not in SOFT_SKILLS):
                yield item


def skill_category(label):
    if re.fullmatch(r"(?:(?:SAP|ERP|project) )?modules?(?: knowledge)?", label, re.I):
        return "Modules & Products"
    return {
        "methods": "Methodologies & Frameworks", "methodologies": "Methodologies & Frameworks",
        "tools": "Tools & Technologies", "environment": "Tools & Technologies",
        "project environment": "Tools & Technologies",
    }.get(label.casefold(), label)


def specific_modules(items):
    """Keep the most specific quoted name when a SAP module code repeats in shorthand."""
    by_code = {}
    for item in items:
        match = re.fullmatch(r"(?:SAP(?: S/?4(?:\s*HANA)?)? )?([A-Z]{2,5})", item, re.I)
        key = match[1].upper() if match and match[1].isupper() else item
        if key not in by_code or len(item) > len(by_code[key]):
            by_code[key] = item
    return list(by_code.values())


COLUMN_LABEL = re.compile(
    r"^(API & Automation|API Testing|Quality Engineering|Tools & CI/CD|Platforms & Practices|"
    r"RDBMS|Test Management Tool|Repository|AI Tools|Other Tools|Data & SQL|Tools|Delivery|Testing|Oracle(?= Oracle)|Integration|Language)\s+(?=[A-Z][^:,]*,)"
)


_EXCLUDED = re.compile(r"(?:soft|interpersonal|other) skills?|stakeholder engagement|industry experience", re.I)
_PROJECT_TECH = re.compile(r"(?:project )?(?:technolog(?:y|ies)|environment)(?: used)?", re.I)


def skill_section(label):
    return (
        label.casefold() == "[skills]" or _SKILL_SECTION.fullmatch(label) or section_heading(label) == SKILLS
    )


def excluded_skill(label):
    return (
        label.casefold() in SOFT_SKILLS
        or _EXCLUDED.fullmatch(label)
        or QUALIFICATIONS.fullmatch(label)
        or (not skill_section(label) and _SKILL_BOUNDARY.fullmatch(label))
    )


def skill_boundary(line, label):
    if label.casefold() in {"languages", "domain"} or _SKILL_CATEGORY.fullmatch(label):
        return False
    return (
        excluded_skill(label)
        or section_heading(label)
        or section_boundary(line, label)
        or DATE_RANGE.search(line)
    )


def clean_skill(item):
    item = re.sub(r"^(?:[-–—]\s*|and\s+)+", "", item.strip(), flags=re.I).rstrip(" .-")
    item = re.sub(r"\s+etc$", "", item, flags=re.I)
    if (
        excluded_skill(item)
        or re.fullmatch(r"(?:v?\d+(?:\.[\dx]+)*|etc|Jm)", item, re.I)
        or item.endswith("&")
    ):
        return ""
    return item


def skill_columns(line):
    cells = [part.strip() for part in line.strip("| ").split("|")]
    return cells if len(cells) > 1 and all(_SKILL_CATEGORY.fullmatch(cell) for cell in cells) else []


def skill_rows(markdown):
    """Join visual continuations and exclude nontechnical blocks before tokenizing."""
    rows = []
    active = blocked = False
    lines = [normalize_bullet(line).replace("**", "") for line in markdown.splitlines()]
    explicit = any(skill_section(section_parts(line)[0]) for line in lines)
    for line in lines:
        label, detail = section_parts(line)
        heading = section_heading(label)
        if private_line(line):
            active = False
            rows.append("[Boundary]")
            continue
        line = line.strip("# ")
        if skill_section(label) or (label.casefold() == "testing skills" and detail):
            active, blocked = True, False
        elif active and line.startswith("- ") and label.lower() == "stakeholder engagement":
            continue
        elif skill_boundary(line, label):
            active = False
            project = heading == PROJECTS or re.match(r"^(?:project\b|name of the project)", label, re.I)
            blocked = bool(_EXCLUDED.fullmatch(label) or QUALIFICATIONS.fullmatch(label))
            if blocked or (explicit and project):
                rows.append("[Boundary]")
                continue
        elif blocked or (explicit and not active and _PROJECT_TECH.fullmatch(label)):
            continue
        elif active and line.startswith("- ") and " - " in line[2:]:
            line = line.replace(" - ", "\n- ")
        elif active and detail and re.match(r"^[^:|]+\s[-–—]\s", line):
            line = f"{label}: {detail}"
        elif active and COLUMN_LABEL.match(line):
            line = COLUMN_LABEL.sub(r"\1: ", line)
        elif (
            active
            and rows
            and line
            and label.casefold() not in {"domains", "testing & quality engineering"}
            and not line.startswith("- ")
            and not re.search(r"[:|]", line)
            and not is_skill_heading(label)
        ):
            previous = rows[-1]
            if (
                previous.endswith((",", ";", "&", " and"))
                or previous.count("(") > previous.count(")")
                or re.match(r"^(?:and |Management\b|\d+\.[\dx])", line)
                or (": " in previous and "," in previous and not previous.endswith("."))
            ):
                rows[-1] += " " + line.strip()
                continue
        rows.append(line)
    return "\n".join(rows)


def recover_skill_lists(skills: dict[str, list[str]], markdown: str, *, prepared=False) -> None:
    """Recover explicit lists across sections and table cells, preserving model categories."""
    if not prepared:
        markdown = skill_rows(markdown)
    seen_skills = {
        item.rstrip(".").casefold() for items in skills.values() for value in items for item in split_skills(value)
    }
    category_names = {key.casefold(): key for key in skills}
    active_category = ""
    in_skills_section = False
    table_categories = []

    def add_skills(category, content):
        category = category_names.setdefault(category.casefold(), category)
        coordinated = re.search(r"tools?|technolog|languages?|modules?|databases?", category, re.I)
        for item in skill_items(content, coordinated=bool(coordinated)):
            if item.casefold() not in seen_skills:
                skills.setdefault(category, []).append(item)
                seen_skills.add(item.casefold())

    for raw in re.split(r"\n|[;|][ \t]*(?=[\w &/+-]{2,45}(?::|[ \t]+[-–—][ \t]+))"
                        r"|(?<=\})[ \t]+[Il][ \t]+(?=modules?[ \t]*[:–—-])", markdown, flags=re.I):
        line = raw.strip().strip("| ").replace("**", "").strip("# ").strip()
        line = re.sub(r"^(?:[-*•▪●]\s+)", "", line)
        if not line or re.fullmatch(r"[ |:-]+", line):
            continue
        cells = [value.strip() for value in line.split("|")]
        if len(cells) > 1 and cells[0].casefold() in {"category", "skill category", "skill area"}:
            active_category = "Technical Skills"
            in_skills_section = True
            table_categories = []
            continue
        if skill_columns(line):
            table_categories = cells
            continue
        if (
            table_categories
            and len(cells) == len(table_categories)
            and not _SKILL_CATEGORY.fullmatch(cells[0])
            and not _SKILL_BOUNDARY.fullmatch(cells[0])
        ):
            for category, value in zip(table_categories, cells):
                add_skills(category, value)
            continue
        table_categories = []
        if len(cells) >= 4 and len(cells) % 2 == 0:
            pairs = [(label, value) for label, value in zip(cells[::2], cells[1::2])
                     if _SKILL_CATEGORY.fullmatch(label)]
            if pairs:
                for label, value in pairs:
                    add_skills(skill_category(label), value)
                active_category = ""
                continue
        parts = re.split(r"\s*(?::|\||\s[-–—]\s)\s*", line, maxsplit=1)
        label = parts[0].strip()
        value = parts[1].strip() if len(parts) == 2 else ""
        if skill_section(label):
            if "competenc" in label.casefold():
                active_category = label.title()
            elif "tools" in label.casefold() and "skills" in label.casefold():
                active_category = "Tools & Technologies"
            else:
                active_category = "Technical Skills"
            in_skills_section = not value
        elif _SKILL_CATEGORY.fullmatch(label) and not _NARRATIVE.match(label):
            active_category = skill_category(label)
        elif in_skills_section and label.casefold() == "domain" and value:
            active_category = label
        elif skill_boundary(line, label):
            active_category = ""
            in_skills_section = False
            continue
        elif in_skills_section and len(parts) == 2 and re.fullmatch(r"[\w ,&/()+.-]{1,90}", label):
            active_category = label
        elif active_category and len(parts) == 1:
            qualifier = _EXPERIENCE_PREFIX.match(line)
            if qualifier and in_skills_section:
                name = line[qualifier.end():].rstrip(".")
                category = ("Methodologies & Frameworks" if re.search(r"\bmethodolog(?:y|ies)\b", name, re.I)
                            else "Platforms" if re.search(r"\b(?:cloud|platform)\b", name, re.I)
                            else "Technical Skills")
                add_skills(category, name)
                continue
            # Accept a single technology under a heading, including a one-item column.
            if (
                len(line.split()) <= 3
                or any(c in line for c in ",;•")
                or raw.lstrip().startswith(("-", "*", "•"))
            ):
                add_skills(active_category, line)
                continue
            active_category = ""
            in_skills_section = False
            continue
        else:
            active_category = ""
            in_skills_section = False
            continue
        if value:
            add_skills(active_category, value.replace("|", ","))
            # An inline field outside a block does not introduce subsequent prose.
            if not in_skills_section and (not value.endswith((",", ";")) or _SKILL_SECTION.fullmatch(label)):
                active_category = ""

    recover_usage(skills, markdown)
    if modules := skills.get("Modules & Products"):
        skills["Modules & Products"] = specific_modules(modules)


def recover_usage(skills, markdown):
    def add_skills(category, value):
        for item in skill_items(value, coordinated=True):
            if not any(item.casefold() == entry.casefold() for group in skills.values() for entry in group):
                skills.setdefault(category, []).append(item)

    for line in markdown.splitlines():
        if re.search(r"\b(?:no|not|never|without)\b", line, re.I):
            continue
        label, separator, detail = line.partition("|")
        if separator and re.fullmatch(r"(?:test|defect) [\w &/-]{2,50}(?:planning|management)", label.strip(), re.I):
            add_skills("Test Management", label.strip())
        prose = detail if separator else line
        if not is_skill_heading(prose.strip(" :-")) and len(prose.split()) > 3:
            for method in _DELIVERY_METHOD.finditer(prose):
                add_skills("Methodologies & Frameworks", method[0])
            for method in _TEST_METHOD.finditer(prose):
                levels = re.split(r",\s*(?:and )?| and ", method[1], flags=re.I)
                if len(levels) == 1:
                    add_skills("Testing Methods", method[0])
                else:
                    for level in levels:
                        add_skills("Testing Methods", level + " testing")
        for usage in _TOOL_USAGE.finditer(line):
            for name in skill_items(usage[1], coordinated=True):
                if re.fullmatch(r"[A-Z.][\w./+#-]*(?: [A-Z0-9][\w./+#-]*){0,3}(?: \([A-Z0-9/-]+\))?", name):
                    add_skills("Tools & Technologies", name)



def is_skill_heading(text: str) -> bool:
    return bool(skill_section(text) or _SKILL_CATEGORY.fullmatch(text))


def organize_skills(skills, source_text):
    """Merge quoted short names with their qualified forms across extraction attempts."""
    sourced = {}
    recover_skill_lists(sourced, source_text)
    # Prefer an explicit module, platform or tool category in the resume over a
    # broad model category when the two name the same product.
    source_groups = {name.casefold(): group for group, names in sourced.items()
                     if group in {"Modules & Products", "Platforms", "Test Management"}
                     or group.lower().endswith(" tools") for name in names}
    entries = []
    aliases = {}
    for category, names in skills.items():
        for item in names:
            field = re.match(r"^(modules?|environment|technologies|tools)\s*(?:[:|]|\s[-–—])\s*(.+)$", item, re.I)
            group = skill_category(field[1]) if field else category
            name = field[2] if field else item
            if re.fullmatch(r"(?:(?:SAP|ERP|project) )?modules?(?: knowledge)?", group, re.I):
                group = "Modules & Products"
            elif re.fullmatch(r"testing (?:types?(?: & (?:practices|processes))?|methods?)", group, re.I):
                group = "Testing Methods"
            key = name.casefold()
            # Only resolve a bare SAP code in a module category, where its meaning is explicit.
            module = re.fullmatch(r"(?:SAP(?: S/?4(?:\s*HANA)?)? )?([A-Z]{2,5})", name, re.I)
            if module and module[1].isupper() and ("module" in group.casefold() or name.startswith("SAP ")):
                key = "module:" + module[1].casefold()
                if "module" in group.casefold():
                    aliases[module[1].casefold()] = key
            entries.append((group, name, key))
            base = re.fullmatch(r"(.+?)\s+\(([^()]+)\)", name)
            if base:
                aliases[base[1].casefold()] = key
                initials = "".join(word[0].upper() for word in re.findall(r"[A-Za-z]+", base[1]))
                if base[2] == initials or ("module" in group.casefold() and "/" in base[2]):
                    aliases[base[2].casefold()] = key
            if name.casefold().endswith(" methodology"):
                aliases[key.removesuffix(" methodology")] = key
            if re.fullmatch(_TEST_LEVEL + " testing", name, re.I):
                aliases[key.removesuffix(" testing")] = key

    unique = {}
    for group, name, key in entries:
        # Unqualified words such as "Unit" refer to test levels only in a testing category.
        alias = aliases.get(key, key)
        if alias.startswith("module:") and re.search(r"module|technolog|environment", group, re.I):
            key = alias
        elif not alias.startswith("module:") and (not re.fullmatch(_TEST_LEVEL, key, re.I)
                                                   or re.search(r"test|quality|\bqa\b", group, re.I)):
            key = alias
        if key not in unique:
            unique[key] = group, name
        else:
            old_group, old_name = unique[key]
            if key.startswith("module:") and group == "Modules & Products":
                old_group = group
            unique[key] = old_group, max((old_name, name), key=len)
    result = {}
    for group, name in unique.values():
        group = source_groups.get(name.casefold(), group)
        result.setdefault(group, []).append(name)
    return result
