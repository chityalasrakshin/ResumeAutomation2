"""Supervise each resume in a time-bounded process. SQLite leases fence stale workers."""

import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback

import requests
from pydantic import ValidationError

from ..extraction import GatewayOutputError, validation_paths
from ..template2.gateway import GatewayOutputError as Template2GatewayOutputError
from ..template_registry import get_template
from .config import Settings
from .conversion import convert, published_document
from .store import Store
from .uploads import BatchError

log = logging.getLogger(__name__)


def process_slot(store, batch, lease, slot, folder):
    source = store.source(batch, slot)
    target = folder / str(slot)
    target.mkdir(parents=True, exist_ok=True)
    try:
        result = convert(source["suffix"], source["source"], target, store.settings.template,
                         template_id=source["template_id"])
    except Exception as exc:
        location = traceback.extract_tb(exc.__traceback__)[-1]
        log.error("Conversion failed batch=%s slot=%s error_type=%s function=%s line=%s",
                  batch, slot, type(exc).__name__, location.name, location.lineno)
        if isinstance(exc, BatchError):
            message = str(exc)
        elif isinstance(exc, ValidationError):
            log.error("Gateway validation batch=%s slot=%s fields=%s", batch, slot, ", ".join(validation_paths(exc)))
            message = "The extraction service returned invalid resume fields after a retry. Retry this file."
        elif isinstance(exc, (GatewayOutputError, Template2GatewayOutputError)):
            message = "The extraction service returned an incomplete response. Check the model's output budget and retry."
        elif isinstance(exc, requests.RequestException):
            message = "The extraction service is unavailable. Try again later."
        else:
            message = "Conversion could not finish. Check the original file or contact the operator."
        store.fail_slot(batch, lease, slot, message)
        return True
    store.save(batch, lease, slot, result.document.name, result.document.read_bytes(),
               result.preview.read_bytes() if result.preview else None, result.warnings)
    return True


def clean_scratch(store):
    root = store.settings.directory / "work"
    for folder in root.glob("*/*"):
        if not (
            re.fullmatch("[0-9a-f]{32}", folder.parent.name) and re.fullmatch("[0-9a-f]{32}", folder.name)
        ):
            continue
        with store.connection() as db:
            active = db.execute(
                "SELECT 1 FROM batches WHERE id=? AND lease=?", (folder.parent.name, folder.name)
            ).fetchone()
        if not active:
            shutil.rmtree(folder, ignore_errors=True)
            try:
                folder.parent.rmdir()
            except OSError:
                pass


def run_slot(store, batch, lease, slot, folder):
    child = subprocess.Popen(
        [sys.executable, "-m", "resume_automation.studio.worker", batch, lease, str(slot)],
        start_new_session=os.name != "nt",
        env={**os.environ, "STUDIO_DATA_DIR": str(store.settings.directory)},
    )
    try:
        child.wait(timeout=store.settings.timeout)
        if not store.is_pending(batch, slot):
            return
        message = "The conversion worker stopped unexpectedly. Retry this file."
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"], capture_output=True, check=False)
        else:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        child.wait()
        message = "This resume exceeded the time limit. Try a smaller or clearer document."

    # The renderer atomically publishes this path only after checking the Word cells.
    # A timeout or native crash during preview rendering can still leave a usable DOCX.
    if not store.is_pending(batch, slot):
        return
    if document := published_document(folder / str(slot)):
        pdf = document.with_suffix(".pdf")
        preview = None
        if get_template(store.source(batch, slot)["template_id"]).evidence_mapper:
            if not pdf.is_file():
                store.fail_slot(batch, lease, slot, message)
                return
            preview = pdf.read_bytes()
        store.save(batch, lease, slot, document.name, document.read_bytes(), preview, 1)
    else:
        store.fail_slot(batch, lease, slot, message)


def run_once(store):
    claim = store.claim()
    if claim is None:
        return False
    batch, lease = claim
    root = store.settings.directory / "work" / batch
    folder = root / lease
    folder.mkdir(parents=True, mode=0o700)
    log.info("Processing batch=%s", batch)
    try:
        for slot in store.pending(batch):
            if not store.renew(batch, lease, slot):
                break
            run_slot(store, batch, lease, slot, folder)
            shutil.rmtree(folder / str(slot), ignore_errors=True)
    except Exception:
        store.interrupted(batch, lease)
        raise
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        try:
            root.rmdir()
        except OSError:
            pass
    return True


def serve_worker(settings, stop):
    store = Store(settings)
    store.initialize()
    next_cleanup = 0
    while not stop.is_set():
        try:
            if time.monotonic() >= next_cleanup:
                clean_scratch(store)
                next_cleanup = time.monotonic() + 60
            if not run_once(store):
                stop.wait(1)
        except Exception as exc:
            log.error("Worker unavailable error_type=%s", type(exc).__name__)
            stop.wait(3)


if __name__ == "__main__":
    settings = Settings.load()
    batch, lease, slot = sys.argv[-3:]
    finished = process_slot(Store(settings), batch, lease, int(slot), settings.directory / "work" / batch / lease)
    sys.exit(0 if finished else 1)
