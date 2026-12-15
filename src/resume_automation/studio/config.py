import os
from dataclasses import dataclass
from pathlib import Path

from resume_automation_template1.studio.config import executable as executable
from resume_automation_template1.studio.config import positive

from ..paths import MASTER_TEMPLATE, OUTPUT_DIR

MAX_BATCH_SIZE = 5
TEXT_FORMATS = {".txt", ".md", ".html", ".htm"}
WRITER_FORMATS = {".doc", ".odt", ".rtf"}
FORMATS = TEXT_FORMATS | WRITER_FORMATS | {
    ".docx", ".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp", ".gif",
}
MIB = 1024 * 1024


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
