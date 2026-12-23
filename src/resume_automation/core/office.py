"""Isolated Writer exports with a document-free, process-local profile seed."""

import os
import shutil
import signal
import subprocess
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

from resume_automation.core.settings import executable

_seed_lock = Lock()


def _run_writer(command, timeout=80):
    # A surviving soffice.bin must never keep communicate() blocked on inherited pipes.
    with subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=os.name != "nt",
    ) as process:
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                        check=False,
                    )
                else:
                    os.killpg(process.pid, signal.SIGKILL)
            except (OSError, subprocess.TimeoutExpired):
                pass
            finally:
                process.kill()
                process.wait()
            raise


def _command(office, profile):
    return [office, "-env:UserInstallation=" + profile.resolve().as_uri(), "--headless", "--norestore"]


@lru_cache(maxsize=4)
def _profile_seed(office):
    # Never cache a profile that opened an upload (history, recovery data, locks).
    with TemporaryDirectory() as tmp:
        profile = Path(tmp) / "office"
        if _run_writer([*_command(office, profile), "--terminate_after_init"]):
            return ()
        return tuple(
            (path.relative_to(profile), path.read_bytes())
            for path in profile.rglob("*")
            if path.is_file() and path.name != ".lock"
        )


def writer_executable(template2_overrides):
    return executable(
        "SOFFICE_BIN", "soffice", "LibreOffice/program/soffice.com", template2_overrides=template2_overrides
    )


def writer_batch(office, documents, output_filter):
    """Export (source, destination) pairs in a private workspace, even for identical stems."""
    extension = output_filter.split(":")[0]
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        profile = work / "office"
        if os.getenv("RESUME_OFFICE_SEED", "1") != "0":
            with _seed_lock:
                seed = _profile_seed(office)
            for relative, data in seed:
                path = profile / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        sources = []
        for index, (document, _) in enumerate(documents):
            source = work / f"input{index}{document.suffix}"
            shutil.copyfile(document, source)
            sources.append(source)
        status = _run_writer(
            [
                *_command(office, profile),
                "--convert-to",
                output_filter,
                "--outdir",
                str(work),
                *map(str, sources),
            ]
        )
        outputs = [s.with_suffix("." + extension) for s in sources]
        if status or any(not p.is_file() or not p.stat().st_size for p in outputs):
            raise RuntimeError("LibreOffice could not convert the document.")
        for output, (_, target) in zip(outputs, documents):
            shutil.copyfile(output, target)


def writer_export(document, folder, output_filter, *, template2_overrides=True):
    target = folder / (document.stem + "." + output_filter.split(":")[0])
    writer_batch(writer_executable(template2_overrides), [(document, target)], output_filter)
    return target
