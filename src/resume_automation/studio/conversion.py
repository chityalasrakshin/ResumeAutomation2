from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from resume_automation_template1.studio.uploads import BatchError as OriginalBatchError

from .. import template1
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


def render_document(suffix, content, folder, template=None, *, template_id=DEFAULT_TEMPLATE_ID, source_only=False):
    """Extract one upload and publish its Word document, returning the review warning count."""
    layout = get_template(template_id)
    if canonical_id(template_id) == DEFAULT_TEMPLATE_ID:
        try:
            return template1.render_document(suffix, content, Path(folder), template or layout.master)
        except OriginalBatchError as exc:
            raise BatchError(str(exc), exc.status) from exc
    if layout.evidence_mapper:
        return _render_evidence_document(suffix, content, folder, template_id)

    from ..template2.conversion import render_document as render_universal

    return render_universal(suffix, content, folder, layout, source_only=source_only)


def convert(suffix, content, folder, template=None, *, template_id=DEFAULT_TEMPLATE_ID, source_only=False):
    layout = get_template(template_id)
    if canonical_id(template_id) == DEFAULT_TEMPLATE_ID:
        try:
            return template1.convert(suffix, content, Path(folder), template or layout.master)
        except OriginalBatchError as exc:
            raise BatchError(str(exc), exc.status) from exc
    document, warnings = render_document(suffix, content, folder, template, template_id=template_id,
                                         source_only=source_only)
    if layout.evidence_mapper:
        return Result(document, document.with_suffix(".pdf"), warnings)
    return Result(document, optional_preview(document, folder), warnings)
