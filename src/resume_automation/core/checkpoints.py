"""Checkpoint identity, verification and replay for registered layouts."""

from hashlib import sha256
from pathlib import Path
from threading import Lock

from langgraph.types import Command

from resume_automation.compat.table.coverage import source_coverage
from resume_automation.compat.universal.extraction import load_source_with_docling
from resume_automation.compat.universal.schema import CoforgeResumeSchema
from resume_automation.compat.universal.validation import verify
from resume_automation.templates.fields import LAYOUT_VERSION
from resume_automation.templates.registry import TEMPLATE2_ID, canonical_id, get_template

# Identical files in concurrent batch slots share one checkpoint and output.
_thread_locks = [Lock() for _ in range(64)]


def _source_digest(path: Path, template_id=TEMPLATE2_ID, *, canonical=True) -> str:
    if canonical:
        digest = sha256(b"canonical-resume-v1\0" + template_id.encode() + b"\0")
    elif template_id == TEMPLATE2_ID:
        digest = sha256(b"coforge-universal-v9\0")
    else:
        # Domain-separate new layouts from every legacy v7 source digest.
        digest = sha256(b"coforge-template\0" + template_id.encode() + b"\0")
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def process(graph, path, approve_all=False, *, template_id=TEMPLATE2_ID):
    # Regenerate with the current extraction and layout after the format upgrade.
    template_id = canonical_id(template_id)
    get_template(template_id)
    digest = _source_digest(path, template_id, canonical=graph.name == "canonical_resume")
    with _thread_locks[int(digest[:2], 16) % len(_thread_locks)]:
        return _process_thread(graph, path, approve_all, digest, template_id)


def _current_output(state, layout):
    if not Path(state["output_docx_path"]).is_file():
        return False
    if state.get("canonical_version") and layout.studio and layout.studio.public_id in ("template1", "template2", "template3"):
        if state.get("layout_version") != LAYOUT_VERSION:
            return False
    if layout.evidence_mapper:
        return Path(state["output_pdf_path"]).is_file()
    return state.get("master_digest") == sha256(layout.master.read_bytes()).hexdigest()


def _process_thread(graph, path, approve_all, digest, template_id):
    config = {"configurable": {"thread_id": digest}}
    snapshot = graph.get_state(config)
    if snapshot.values.get("extracted_data") and (
            not snapshot.values.get("overviews_checked") or "coverage_issues" not in snapshot.values):
        data = CoforgeResumeSchema.model_validate(snapshot.values["extracted_data"])
        source = load_source_with_docling(path)
        coverage = source_coverage(data, source, repair=True)
        updates = {"extracted_data": data.model_dump(), "overviews_checked": True, "coverage_issues": coverage}
        if coverage or updates["extracted_data"] != snapshot.values["extracted_data"] or snapshot.next:
            updates["flagged_issues"] = verify(data, source, coverage)
            graph.update_state(config, updates, as_node="extract")
        else:
            graph.update_state(config, {**updates, "validation_passed": True}, as_node="review")
        snapshot = graph.get_state(config)
    if snapshot.values.get("canonical_version"):
        from resume_automation.core.cache import cached_resume

        # A review of another layout can update the shared facts. Refresh the
        # checkpoint before reusing its document, even when the master is unchanged.
        latest, issues = cached_resume(path.suffix, path.read_bytes(), require_primary=True)
        if latest.model_dump() != snapshot.values["extracted_data"]:
            graph.update_state(config, {"extracted_data": latest.model_dump(), "flagged_issues": issues,
                                        "additional_details": latest.additional_info}, as_node="extract")
            snapshot = graph.get_state(config)
    if snapshot.interrupts:
        result = {"__interrupt__": snapshot.interrupts}
    elif snapshot.next:
        result = graph.invoke(None, config)
    elif snapshot.values and _current_output(snapshot.values, get_template(template_id)):
        return f"Generated {snapshot.values['output_docx_path']}"
    elif snapshot.values:
        # Re-render missing or outdated files without repeating extraction or review.
        graph.update_state(config, {"validation_passed": True}, as_node="review")
        result = graph.invoke(None, config)
    else:
        result = graph.invoke({"file_path": str(path.resolve()), "template_id": template_id}, config)
    if result.get("__interrupt__"):
        if not approve_all or result["__interrupt__"][0].value.get("coverage_issues"):
            return f"Review {digest}"
        result = graph.invoke(Command(resume={"approved": True}), config)
        if result.get("__interrupt__"):
            return f"Review {digest}"
    return f"Generated {result['output_docx_path']}"


