"""Graph helpers for evidence-based layouts and pending legacy Template 2 reviews."""

from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from resume_automation.compat.universal.mapping import MappedResume
from resume_automation.core.source import Evidence, read_evidence
from resume_automation.templates.registry import get_template


def mapping_node(state):
    path = Path(state["file_path"])
    records = read_evidence(path.suffix.lower(), path.read_bytes())
    data = get_template(state["template_id"]).evidence_mapper(records)
    return {
        "extracted_data": data.model_dump(),
        "source_records": [e.model_dump() for e in records],
        "coverage_issues": data.issues,
        "flagged_issues": data.issues,
        "overviews_checked": True,
    }


def corrected_records(state, decision):
    # Only an explicit reviewer edit changes evidence. Remap and repeat all
    # privacy, ordering and period checks before releasing the document.
    records = [Evidence.model_validate(e) for e in state["source_records"]]
    changes = decision.get("corrected_payload", {})
    if not isinstance(changes, dict) or not changes.keys() <= {e.ref for e in records}:
        raise ValueError("Supply corrected source text keyed by the source locations shown in review.")
    for e in records:
        if e.ref in changes:
            corrected = changes[e.ref]
            if e.rows:
                if not (
                    isinstance(corrected, list)
                    and len(corrected) == len(e.rows)
                    and all(
                        isinstance(row, list)
                        and len(row) == len(old)
                        and all(isinstance(c, str) for c in row)
                        for row, old in zip(corrected, e.rows)
                    )
                ):
                    raise ValueError("A reviewed table must preserve its rows and columns.")
                e.rows = corrected
                e.text = "\n".join(" | ".join(row) for row in e.rows)
            elif not isinstance(corrected, str):
                raise ValueError("A reviewed correction must contain source text.")
            else:
                e.text = corrected
    return records


def review_correction(state, decision):
    records = corrected_records(state, decision)
    data = get_template(state["template_id"]).evidence_mapper(records)
    return {
        "extracted_data": data.model_dump(),
        "source_records": [e.model_dump() for e in records],
        "coverage_issues": data.issues,
        "flagged_issues": data.issues,
        "validation_passed": not data.issues,
    }


def publish_pair(layout, payload, folder):
    from resume_automation.templates.preview import render_preview

    folder.mkdir(parents=True, exist_ok=True)
    data = MappedResume.model_validate(payload)
    # Writer creates a deep per-process profile. A short working directory is
    # essential on Windows when the queue already nests batch/lease/slot paths.
    with TemporaryDirectory() as tmp, TemporaryDirectory(dir=folder) as staging:
        stage = Path(tmp)
        word = layout.write(data, stage)
        pdf = render_preview(word, stage)
        pending = Path(staging)
        copyfile(word, pending / word.name)
        copyfile(pdf, pending / pdf.name)
        # The supervisor considers the slot publishable once the DOCX exists.
        preview = (pending / pdf.name).replace(folder / pdf.name)
        document = (pending / word.name).replace(folder / word.name)
    return {"output_docx_path": str(document), "output_pdf_path": str(preview)}
