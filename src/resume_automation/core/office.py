import subprocess

from resume_automation.core.settings import executable


def writer_export(document, folder, output_filter, *, template2_overrides=True):
    office = executable("SOFFICE_BIN", "soffice", "LibreOffice/program/soffice.com",
                        template2_overrides=template2_overrides)
    result = subprocess.run(
        [office, "-env:UserInstallation=" + (folder / "office").resolve().as_uri(),
         "--headless", "--convert-to", output_filter, "--outdir", str(folder), str(document)],
        capture_output=True, timeout=80, check=False,
    )
    target = folder / (document.stem + "." + output_filter.split(":")[0])
    if result.returncode or not target.is_file() or not target.stat().st_size:
        raise RuntimeError("LibreOffice could not convert the document.")
    return target
