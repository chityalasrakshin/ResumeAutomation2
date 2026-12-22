"""Bounded upload validation. Client names are labels and never filesystem paths."""

import logging
import re
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from PIL import Image, UnidentifiedImageError

from resume_automation.core.cleaning import decode_text
from resume_automation.core.errors import BatchError
from resume_automation.studio.config import FORMATS, MAX_BATCH_SIZE, MIB, TEXT_FORMATS
from resume_automation.templates.registry import DEFAULT_TEMPLATE_ID, get_template


@dataclass(frozen=True)
class Upload:
    name: str
    suffix: str
    content: bytes
    error: str | None = None
    rejected_digest: bytes | None = None


def read_upload(name, stream, file_mb):
    label = upload_label(name)
    suffix = Path(label).suffix.lower()
    if len(label) > 200 or suffix not in FORMATS or label.startswith("~$"):
        raise BatchError("Choose a supported resume file with a filename under 201 characters.")
    content = stream.read(file_mb * MIB + 1)
    if not content:
        raise BatchError(f"{label} is empty.")
    if len(content) > file_mb * MIB:
        raise BatchError(f"{label} exceeds {file_mb} MB.", 413)
    try:
        if suffix in {".docx", ".odt"}:
            with ZipFile(BytesIO(content)) as archive:
                members = archive.infolist()
                if (
                    len(members) > 2500
                    or sum(m.file_size for m in members) > 64 * MIB
                    or any(m.flag_bits & 1 for m in members)
                ):
                    raise ValueError
                required = {"content.xml", "mimetype"} if suffix == ".odt" else {"word/document.xml", "[Content_Types].xml"}
                if not required.issubset(archive.namelist()):
                    raise ValueError
                if suffix == ".odt" and archive.read("mimetype") != b"application/vnd.oasis.opendocument.text":
                    raise ValueError
        elif suffix in TEXT_FORMATS:
            decode_text(content)
        elif suffix == ".doc":
            if not content.startswith((bytes.fromhex("D0 CF 11 E0 A1 B1 1A E1"), b"{\\rtf")):
                raise ValueError
        elif suffix == ".rtf":
            if not content.lstrip().startswith(b"{\\rtf"):
                raise ValueError
        elif suffix == ".pdf":
            if b"%PDF-" not in content[:1024]:
                raise ValueError
        else:
            expected = {".jpg": "JPEG", ".jpeg": "JPEG", ".tif": "TIFF", ".tiff": "TIFF"}
            with Image.open(BytesIO(content)) as image:
                if (
                    image.format != expected.get(suffix, suffix[1:].upper())
                    or image.width * image.height > 25_000_000
                ):
                    raise ValueError
                image.verify()
    except (
        BadZipFile,
        ValueError,
        OSError,
        SyntaxError,
        UnidentifiedImageError,
        Image.DecompressionBombError,
    ) as exc:
        raise BatchError(f"{label} is damaged, too complex, or does not match its file type.") from exc
    return Upload(label, suffix, content)


def read_batch_upload(file, file_mb):
    try:
        return read_upload(file.filename, file.stream, file_mb)
    except Exception as exc:
        if isinstance(exc, BatchError):
            message = str(exc)
        else:
            logging.getLogger(__name__).warning("Upload validation failed error_type=%s", type(exc).__name__)
            message = "The file could not be read. Check the original or export it again."
        # Multipart streams are seekable. Include rejected bytes in replay detection
        # without retaining those bytes in the queue.
        file.stream.seek(0)
        digest = sha256()
        for chunk in iter(lambda: file.stream.read(64 * 1024), b""):
            digest.update(chunk)
        label = upload_label(file.filename) or "Unnamed file"
        return Upload(label, "", b"", message, digest.digest())


def require_batch_size(items, template_id=None):
    card = get_template(template_id or DEFAULT_TEMPLATE_ID).studio
    if card and card.min_files > 1 and len(items) < card.min_files:
        rule = "exactly" if card.min_files == MAX_BATCH_SIZE else "at least"
        raise BatchError(f"Select {rule} {card.min_files} resumes for a {card.title} batch.")
    if not 1 <= len(items) <= MAX_BATCH_SIZE:
        raise BatchError("Select one to five resumes for each batch.")


def batch_member_name(slot, filename, used):
    key = filename.casefold()
    if key in used:
        return f"{slot}/{filename}"
    used.add(key)
    return filename



def upload_label(name):
    return re.sub(
        r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", (name or "").replace("\\", "/").split("/")[-1]
    ).strip()


def fingerprint(uploads):
    digest = sha256()
    for upload in uploads:
        digest.update(sha256(upload.name.encode()).digest())
        digest.update(upload.rejected_digest or sha256(upload.content).digest())
    return digest.hexdigest()
