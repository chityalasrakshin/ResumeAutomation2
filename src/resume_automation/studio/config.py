import os
from dataclasses import dataclass
from pathlib import Path

from resume_automation.core.settings import TEXT_FORMATS, WRITER_FORMATS
from resume_automation.paths import MASTER_TEMPLATE, OUTPUT_DIR

MAX_BATCH_SIZE = 5

FORMATS = TEXT_FORMATS | WRITER_FORMATS | {
    ".docx", ".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp", ".gif",
}
MIB = 1024 * 1024


def positive(name, default, maximum):
    value = int(os.getenv(name, default))
    if not 1 <= value <= maximum:
        raise ValueError(f"{name} must be between 1 and {maximum}.")
    return value


@dataclass(frozen=True)
class Settings:
    directory: Path
    template: Path
    file_mb: int
    capacity: int
    retention_hours: int
    timeout: int
    secure_cookie: bool

    @classmethod
    def load(cls):
        return cls(
            Path(os.getenv("STUDIO_DATA_DIR", OUTPUT_DIR / "studio")).resolve(),
            MASTER_TEMPLATE,
            positive("STUDIO_FILE_MB", 10, 32),
            positive("STUDIO_MAX_BATCHES", 16, 1000),
            positive("STUDIO_RETENTION_HOURS", 24, 168),
            positive("STUDIO_JOB_SECONDS", 1200, 7200),
            os.getenv("STUDIO_SECURE_COOKIE", "false").lower() == "true",
        )

    @property
    def body_limit(self):
        return (self.file_mb * MAX_BATCH_SIZE + 1) * MIB
