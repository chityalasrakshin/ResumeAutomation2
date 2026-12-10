"""Convert folder inputs independently and publish the successful Word documents."""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from resume_automation_template1.studio import directory as original
from resume_automation_template1.studio.uploads import BatchError as OriginalBatchError

from ..template_registry import DEFAULT_TEMPLATE_ID, canonical_id, get_template
from .config import Settings
from .conversion import optional_preview, published_document, render_document
from .uploads import BatchError, batch_member_name, read_upload, require_batch_size


def _convert_file(path, slot, root, template, template_id=DEFAULT_TEMPLATE_ID):
    if canonical_id(template_id) == DEFAULT_TEMPLATE_ID:
        return original._convert_file(path, slot, root, template)
    with path.open("rb") as stream:
        upload = read_upload(path.name, stream, Settings.load().file_mb)
    folder = root / str(slot)
    folder.mkdir(exist_ok=True)
    document, _ = render_document(upload.suffix, upload.content, folder, template,
                                  template_id=template_id)
    if get_template(template_id).export_cli_pdf:
        optional_preview(document, folder)


def _run_slot(item, *, root, template, template_id, timeout):
    slot, path = item
    command = [sys.executable, "-m", "resume_automation.studio.directory",
               str(path), str(slot), str(root), str(template), template_id]
    try:
        result = subprocess.run(command, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        reason = "Exceeded the time limit."
    except OSError:
        reason = "Could not start conversion."
    else:
        detail = result.stdout.decode("utf-8", errors="replace").strip().splitlines()
        reason = detail[-1] if detail else "The conversion worker stopped."
        if result.returncode == 2:  # The worker reported a conversion error.
            return None, f"Resume {slot} ({path.name}): {reason}"

    if document := published_document(root / str(slot)):
        return document, None
    return None, f"Resume {slot} ({path.name}): {reason}"


def _publish_slot(document, documents, slot, used):
    target = documents / batch_member_name(slot, document.name, used)
    target.parent.mkdir(exist_ok=True)
    document.rename(target)
    preview = document.with_suffix(".pdf")
    if preview.is_file():
        preview.rename(target.with_suffix(".pdf"))


def convert_directory(files, output, template, workers, template_id=DEFAULT_TEMPLATE_ID):
    template_id = canonical_id(template_id)
    if template_id == DEFAULT_TEMPLATE_ID:
        try:
            return original.convert_directory(files, output, template, workers)
        except OriginalBatchError as exc:
            raise BatchError(str(exc), exc.status) from exc
    get_template(template_id)
    require_batch_size(files, template_id)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output, prefix=".pending-") as scratch:
        root = Path(scratch)
        documents = root / "documents"
        documents.mkdir()
        run = partial(_run_slot, root=root, template=template, template_id=template_id,
                      timeout=Settings.load().timeout)
        used = set()
        with ThreadPoolExecutor(max_workers=min(workers, len(files))) as pool:
            for slot, (document, error) in enumerate(pool.map(run, enumerate(files, 1)), 1):
                if error:
                    print(error, file=sys.stderr)
                    continue
                _publish_slot(document, documents, slot, used)
        if not any(documents.iterdir()):
            raise BatchError("No resumes were converted.")
        destination = output / f"batch-{uuid4().hex}"
        documents.rename(destination)
        return destination


if __name__ == "__main__":
    path, slot, root, template, *selection = sys.argv[1:]
    try:
        _convert_file(Path(path), int(slot), Path(root), Path(template), *selection)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, (BatchError, OriginalBatchError)) else f"Conversion failed ({type(exc).__name__})."
        sys.stdout.buffer.write(reason.encode("utf-8"))
        sys.exit(2 if isinstance(exc, BatchError) else 1)
