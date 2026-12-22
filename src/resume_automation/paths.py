import os
from pathlib import Path

# pyrefly: ignore[missing-import]
from dotenv import load_dotenv

_source_root = Path(__file__).resolve().parents[2]
PROJECT_ROOT = _source_root if (_source_root / "pyproject.toml").is_file() else Path.cwd()
load_dotenv(PROJECT_ROOT / ".env", override=False)


def _configured_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    path = Path(value).expanduser() if value else default
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


_data_home = Path(os.getenv("LOCALAPPDATA") or os.getenv("XDG_DATA_HOME") or Path.home() / ".local" / "share")
DATA_DIR = _data_home / "Coforge" / "ResumeStudio"
INPUT_DIR = _configured_path("RESUME_INPUT_DIR", DATA_DIR / "incoming")
OUTPUT_DIR = _configured_path("RESUME_OUTPUT_DIR", DATA_DIR / "output")
_bundled_template = Path(__file__).with_name("templates") / "template1" / "resources" / "master_template.docx"
MASTER_TEMPLATE = _configured_path("RESUME_TEMPLATE_PATH", _bundled_template)
if not MASTER_TEMPLATE.exists() and MASTER_TEMPLATE in {
    PROJECT_ROOT / "templates" / "coforge" / "master_template.docx",
    PROJECT_ROOT / "templates" / "Role - Name - Coforge.docx",
}:
    MASTER_TEMPLATE = _bundled_template
LEGACY_INPUT_DIR = PROJECT_ROOT / "Inputs"


def resolve_input_path(path: Path) -> Path:
    candidate = path.expanduser()
    if candidate.exists():
        return candidate

    if candidate.is_absolute():
        try:
            relative = candidate.resolve().relative_to(LEGACY_INPUT_DIR.resolve())
        except ValueError:
            return candidate
    elif candidate.parts and candidate.parts[0].casefold() == "inputs":
        relative = Path(*candidate.parts[1:])
    else:
        return candidate

    redirected = INPUT_DIR / relative
    return redirected if redirected.exists() else candidate
