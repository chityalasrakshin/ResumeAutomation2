from hashlib import sha256
from pathlib import Path
from threading import Lock

from langgraph.types import Command

from resume_automation.compat.table.coverage import source_coverage
from resume_automation.compat.table.extraction import load_source_with_docling
from resume_automation.compat.table.pipeline import verify
from resume_automation.compat.table.schema import CoforgeResumeSchema

# Identical files in concurrent batch slots share one checkpoint and output.
_thread_locks = [Lock() for _ in range(64)]


def _source_digest(path: Path) -> str:
    digest = sha256(b"coforge-v7\0")
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def process(graph, path, approve_all=False):
    # Regenerate with the current extraction and layout after the format upgrade.
    digest = _source_digest(path)
    with _thread_locks[int(digest[:2], 16) % len(_thread_locks)]:
        return _process_thread(graph, path, approve_all, digest)


def _process_thread(graph, path, approve_all, digest):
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
    if snapshot.interrupts:
        result = {"__interrupt__": snapshot.interrupts}
    elif snapshot.next:
        result = graph.invoke(None, config)
    elif snapshot.values and Path(snapshot.values["output_docx_path"]).is_file():
        return f"Generated {snapshot.values['output_docx_path']}"
    elif snapshot.values:
        # Re-render a removed output from the approved checkpoint.
        graph.update_state(config, {"validation_passed": True}, as_node="review")
        result = graph.invoke(None, config)
    else:
        result = graph.invoke({"file_path": str(path.resolve())}, config)
    if result.get("__interrupt__"):
        if not approve_all or result["__interrupt__"][0].value.get("coverage_issues"):
            return f"Review {digest}"
        result = graph.invoke(Command(resume={"approved": True}), config)
        if result.get("__interrupt__"):
            return f"Review {digest}"
    return f"Generated {result['output_docx_path']}"


