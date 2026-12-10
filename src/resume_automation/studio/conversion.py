"""Route an uploaded resume to its Word renderer and optional PDF export."""

from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from resume_automation_template1.studio import conversion as original
from resume_automation_template1.studio.conversion import render_preview as render_preview
from resume_automation_template1.studio.uploads import BatchError as OriginalBatchError

from ..template_registry import DEFAULT_TEMPLATE_ID, canonical_id, get_template
from .uploads import BatchError


@dataclass
class Result:
    document: Path
    preview: Path | None
    warnings: int


def published_document(folder):
    documents = [p for p in folder.glob("*.docx") if not p.name.startswith(("~$", ".~lock."))]
    return documents[0] if len(documents) == 1 else None


def optional_preview(document, folder):
    from ..template2.preview import optional_preview as render

    return render(document, folder)


def _render_evidence_document(suffix, content, folder, template_id):
    from ..pipeline import build_graph

    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder) as tmp:
        source_file = Path(tmp) / ("source" + suffix)
        source_file.write_bytes(content)
        result = build_graph(output_dir=tmp).invoke(
            {"file_path": str(source_file), "template_id": canonical_id(template_id)},
            {"configurable": {"thread_id": "slot"}},
        )
        if result.get("__interrupt__"):
            raise BatchError("Review required. " + " ".join(result["flagged_issues"]))
        generated_pdf = Path(result["output_pdf_path"])
        generated_docx = Path(result["output_docx_path"])
        generated_pdf.replace(folder / generated_pdf.name)
        return generated_docx.replace(folder / generated_docx.name), 0


def _convert_template1(action, suffix, content, folder, template, layout):
    try:
        return action(suffix, content, Path(folder), template or layout.master)
    except OriginalBatchError as exc:
        raise BatchError(str(exc), exc.status) from exc


def _render_for_layout(suffix, content, folder, layout, template_id, *, source_only):
    if layout.evidence_mapper:
        return _render_evidence_document(suffix, content, folder, template_id)

    from ..template2.conversion import render_document as render_universal

    return render_universal(suffix, content, folder, layout, source_only=source_only)


def render_document(suffix, content, folder, template=None, *, template_id=DEFAULT_TEMPLATE_ID, source_only=False):
    """Publish one Word document and return its review warning count."""
    layout = get_template(template_id)
    if canonical_id(template_id) == DEFAULT_TEMPLATE_ID:
        return _convert_template1(original.render_document, suffix, content, folder, template, layout)
    return _render_for_layout(suffix, content, folder, layout, template_id, source_only=source_only)


def convert(suffix, content, folder, template=None, *, template_id=DEFAULT_TEMPLATE_ID, source_only=False):
    """Publish one Word document with its PDF preview when available."""
    layout = get_template(template_id)
    if canonical_id(template_id) == DEFAULT_TEMPLATE_ID:
        return _convert_template1(original.convert, suffix, content, folder, template, layout)
    document, warnings = _render_for_layout(suffix, content, folder, layout, template_id, source_only=source_only)
    if layout.evidence_mapper:
        return Result(document, document.with_suffix(".pdf"), warnings)
    return Result(document, optional_preview(document, folder), warnings)
