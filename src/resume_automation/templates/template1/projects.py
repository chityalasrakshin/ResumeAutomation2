"""Reconcile Template 1 project lists with the detailed assignments."""

import re
from collections import defaultdict

from resume_automation.compat.table.coverage import normalized
from resume_automation.compat.table.extraction import _PDF_BULLET, _PDF_NUMBER, SourceDocument
from resume_automation.compat.table.presentation import DATE_RANGE, display_duration, project_date_key
from resume_automation.compat.table.schema import ProjectBlock

_LIST = re.compile(
    r"(?:(?:major|selected|key|additional) )?projects?(?: list| summary| details| experience)?", re.I,
)


def _listed_periods(readings):
    """Index only client, role, period rows within a project list."""
    periods = defaultdict(dict)
    for lines in readings:
        active = False
        for line in lines:
            if _LIST.fullmatch(line.rstrip(":")):
                active = True
                continue
            if not active:
                continue
            row = _PDF_NUMBER.sub(r"\2", _PDF_BULLET.sub(r"\1", line))
            cells = re.split(r"[,|\t]", row)
            if len(cells) != 3:
                active = False
                continue
            client, role, period = cells
            key = normalized(client), normalized(role)
            period = period.strip().rstrip(".")
            if all(key) and DATE_RANGE.fullmatch(period):
                periods[key].setdefault(display_duration(period), period)
    return {key: next(iter(values.values())) for key, values in periods.items() if len(values) == 1}


def _reconcile_headings(projects, readings, periods):
    """Recognize a dated employer heading followed by the project name and role."""
    detailed = set()
    for lines in readings:
        for heading, title, role in zip(lines, lines[1:], lines[2:]):
            date = DATE_RANGE.search(heading)
            if not date or date.end() != len(heading):
                continue
            employer = heading[:date.start()].strip()
            key = normalized(employer), normalized(role)
            if key not in periods:
                continue
            end, start = project_date_key(periods[key])
            detail_end, detail_start = project_date_key(date[0])
            if not start <= detail_start <= detail_end <= end:
                continue

            # The extractor can put the explicit title in the organization field
            # and generate a caption instead. Require the role and dates to agree.
            matches = []
            duration = display_duration(date[0])
            for project in projects:
                if normalized(project.role) != key[1] or display_duration(project.duration) != duration:
                    continue
                client = normalized(project.organization_name)
                if project.descriptive_title:
                    if client == normalized(title):
                        matches.append(project)
                elif client == key[0] and normalized(project.project_title) == normalized(title):
                    matches.append(project)
            if len(matches) != 1:
                continue
            detail = matches[0]
            if detail.descriptive_title:
                detail.organization_name = employer
                detail.project_title = title
                detail.descriptive_title = False

            detailed.add(key)
    return detailed


def _summary_row(project, duration):
    return (
        not project.responsibilities and not project.description
        and (not project.project_title or project.descriptive_title)
        and display_duration(project.duration) == duration
    )


def reconcile_project_list(projects: list[ProjectBlock], source: SourceDocument, additions) -> None:
    readings = [
        [line.replace("**", "").strip(" #*|\t") for line in text.splitlines() if line.strip()]
        for text in (source.text, source.pdf_text) if text
    ]
    periods = _listed_periods(readings)
    if not periods:
        return
    detailed = _reconcile_headings(projects, readings, periods)

    # Count dated assignments too. Never give two projects a shared employer's dates.
    assignments = defaultdict(list)
    for project in projects:
        assignments[normalized(project.organization_name), normalized(project.role)].append(project)
    for key, period in periods.items():
        matches = assignments[key]
        # A table row can also be recovered as a bare job by the work history reader.
        # Without a matching heading, only discard that reader's own duplicate.
        duration = display_duration(period)
        rows, details = [], []
        for project in matches:
            if _summary_row(project, duration) and (key in detailed or project in additions):
                rows.append(project)
            else:
                details.append(project)
        if rows and (key in detailed or (len(details) == 1 and not DATE_RANGE.search(details[0].duration))):
            for row in rows:
                projects.remove(row)
            matches = details
        if len(matches) == 1 and not DATE_RANGE.search(matches[0].duration):
            matches[0].duration = period
