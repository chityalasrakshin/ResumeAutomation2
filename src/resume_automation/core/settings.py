"""Shared input settings with support for existing TEMPLATE2_ overrides."""

import os
import shutil
from pathlib import Path

TEXT_FORMATS = {".txt", ".md", ".html", ".htm"}
WRITER_FORMATS = {".doc", ".odt", ".rtf"}


def strict_primary():
    return os.getenv("RESUME_STRICT_PRIMARY", "").lower() in {"on", "true", "1", "yes"}


def setting(name, default=None):
    """Template-specific overrides take precedence over existing installation settings."""
    return os.getenv("TEMPLATE2_" + name, os.getenv(name, default))


def executable(variable, name, windows_path, *, template2_overrides=True):
    configured = setting(variable) if template2_overrides else os.getenv(variable)
    value = configured or shutil.which(name)
    if not value and os.name == "nt":
        value = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / windows_path
    if not value or not Path(value).is_file():
        raise RuntimeError(f"Install {name} or set {variable} to its executable.")
    return str(value)
