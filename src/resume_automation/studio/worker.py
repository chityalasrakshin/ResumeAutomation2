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
from pathlib import Path

import requests
from pydantic import ValidationError

from resume_automation.compat.table.extraction import GatewayOutputError, validation_paths
from resume_automation.core.gateway import GatewayOutputError as Template2GatewayOutputError
from resume_automation.core.gateway import GatewayQuotaError
from resume_automation.studio.config import MIB, Settings
from resume_automation.studio.conversion import convert, published_document
from resume_automation.studio.store import LEASE_SECONDS, Store
from resume_automation.studio.uploads import BatchError
from resume_automation.templates.registry import get_template

log = logging.getLogger(__name__)
CGROUP = Path("/sys/fs/cgroup")
HEARTBEAT_SECONDS = LEASE_SECONDS / 3


def memory_limit():
    """Read a finite Linux container budget if cgroup v2 exposes one."""
    try:
        return int((CGROUP / "memory.max").read_text())
    except (OSError, ValueError):
        return None


def low_memory(limit):
    # Account for reclaimable file cache, especially LibreOffice binaries.
    try:
        used = int((CGROUP / "memory.current").read_text())
        stats = dict(line.split() for line in (CGROUP / "memory.stat").read_text().splitlines())
        working_set = used - int(stats["inactive_file"])
        return working_set > limit - min(48 * MIB, limit // 10)
    except (OSError, ValueError, KeyError):
        return False


def stop_child(child):
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"], capture_output=True, check=False)
    else:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    child.wait()


def supervise(child, store, batch, lease, slot):
    limit = memory_limit()
    interval = 0.25 if limit else HEARTBEAT_SECONDS
    started = time.monotonic()
    deadline = started + store.settings.timeout
    heartbeat = started + HEARTBEAT_SECONDS
    while True:
        remaining = deadline - time.monotonic()
        try:
            child.wait(timeout=max(0, min(interval, remaining)))
            return "The conversion worker stopped unexpectedly. Retry this file."
        except subprocess.TimeoutExpired:
            if remaining <= interval:
                message = "This resume exceeded the time limit. Try a smaller or clearer document."
                break
        if limit and low_memory(limit):
            message = "This file needs too much memory. Try a searchable PDF or a smaller scan."
            break
        if time.monotonic() >= heartbeat:
            if not store.renew(batch, lease, slot):
                message = "The worker lost its reservation for this file."
                break
            heartbeat = time.monotonic() + HEARTBEAT_SECONDS
    log.warning("Stopping conversion batch=%s slot=%s reason=%s", batch, slot, message)
    stop_child(child)
    return message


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
        elif isinstance(exc, GatewayQuotaError):
            message = "The extraction gateway's spending quota is exhausted. Restore quota before retrying this resume."
        elif isinstance(exc, ValidationError):
            log.error("Gateway validation batch=%s slot=%s fields=%s", batch, slot, ", ".join(validation_paths(exc)))
            message = "The extraction service returned invalid resume fields after a retry. Retry this file."
        elif isinstance(exc, (GatewayOutputError, Template2GatewayOutputError)):
            message = "The extraction service returned an incomplete response. Check the model's output budget and retry."
        elif isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code == 401:
            message = "The extraction gateway rejected authentication (401). Retry this file or check the configured keys."
        elif isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code == 403:
            message = "The extraction gateway denied access. Check the configured API keys."
        elif isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code == 429:
            message = "The extraction gateway reported a rate or quota limit. Check the provider limits and retry."
        elif isinstance(exc, requests.RequestException):
            message = "The extraction service is unavailable. Try again later."
        else:
            message = "Conversion could not finish. Check the original file or contact the operator."
        store.fail_slot(batch, lease, slot, message)
        return False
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
    log.info("Starting conversion batch=%s slot=%s", batch, slot)
    started = time.monotonic()
    child = subprocess.Popen(
        [sys.executable, "-m", "resume_automation.studio.worker", batch, lease, str(slot)],
        start_new_session=os.name != "nt",
        env={**os.environ, "STUDIO_DATA_DIR": str(store.settings.directory)},
    )
    try:
        message = supervise(child, store, batch, lease, slot)
    except Exception:
        if child.poll() is None:
            stop_child(child)
        raise
    log.info("Conversion exited batch=%s slot=%s elapsed=%.1fs exit_code=%s",
             batch, slot, time.monotonic() - started, child.returncode)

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
