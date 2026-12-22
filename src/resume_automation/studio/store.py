"""SQLite-backed queue and artifacts for workers sharing one local volume."""

import sqlite3
import time
from contextlib import contextmanager
from uuid import uuid4

from resume_automation.studio.uploads import BatchError, fingerprint, require_batch_size
from resume_automation.templates.registry import DEFAULT_TEMPLATE_ID, canonical_id, get_template

# The supervisor refreshes this while a slot runs. A killed supervisor must
# not reserve a batch for the entire per-file conversion timeout.
LEASE_SECONDS = 45

_SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
    state TEXT NOT NULL, created REAL NOT NULL, expires REAL, lease TEXT, lease_until REAL,
    attempts INTEGER NOT NULL DEFAULT 0, active_slot INTEGER, error TEXT, template_id TEXT NOT NULL DEFAULT 'template_1',
    UNIQUE(owner, request_key)
);
CREATE TABLE IF NOT EXISTS files (
    batch TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    slot INTEGER NOT NULL, name TEXT NOT NULL, suffix TEXT NOT NULL, source BLOB,
    output_name TEXT, document BLOB, preview BLOB, warnings INTEGER, error TEXT,
    PRIMARY KEY(batch, slot)
);
CREATE INDEX IF NOT EXISTS queue_order ON batches(state, created);
CREATE INDEX IF NOT EXISTS batch_expiry ON batches(expires) WHERE expires IS NOT NULL;
"""


class Store:
    def __init__(self, settings):
        self.settings = settings
        self.path = settings.directory / "batches.sqlite3"

    @contextmanager
    def connection(self, *, write=False):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA secure_delete = ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            file_columns = {r["name"] for r in db.execute("PRAGMA table_info(files)")}
            for name, kind in (("source", "BLOB"), ("document", "BLOB"), ("preview", "BLOB"), ("error", "TEXT")):
                if name not in file_columns:
                    db.execute(f"ALTER TABLE files ADD COLUMN {name} {kind}")
            batch_columns = {r["name"] for r in db.execute("PRAGMA table_info(batches)")}
            if "active_slot" not in batch_columns:
                db.execute("ALTER TABLE batches ADD COLUMN active_slot INTEGER")
            if "template_id" not in batch_columns:
                db.execute("ALTER TABLE batches ADD COLUMN template_id TEXT NOT NULL DEFAULT 'template_1'")

    def submit(self, owner, key, uploads, template_id=DEFAULT_TEMPLATE_ID):
        template_id = canonical_id(template_id)
        get_template(template_id)
        require_batch_size(uploads, template_id)
        signature = fingerprint(uploads)
        with self.connection(write=True) as db:
            now = time.time()
            db.execute("DELETE FROM batches WHERE expires <= ?", (now,))
            previous = db.execute(
                "SELECT id, fingerprint, template_id FROM batches WHERE owner=? AND request_key=?", (owner, key)
            ).fetchone()
            if previous:
                if previous["fingerprint"] != signature or previous["template_id"] != template_id:
                    raise BatchError("This submission key already belongs to a different batch.", 409)
                return previous["id"]
            active = db.execute(
                "SELECT COUNT(*) FROM batches WHERE state IN ('queued','processing')"
            ).fetchone()[0]
            if active >= self.settings.capacity:
                raise BatchError("The conversion queue is full. Try again shortly.", 503)
            batch = uuid4().hex
            db.execute(
                """INSERT INTO batches(id,owner,request_key,fingerprint,state,created,expires,template_id)
                          VALUES(?,?,?,?,'queued',?,?,?)""",
                (batch, owner, key, signature, now, now + self.settings.retention_hours * 3600, template_id),
            )
            db.executemany(
                "INSERT INTO files(batch,slot,name,suffix,source,error) VALUES(?,?,?,?,?,?)",
                [(batch, i, f.name, f.suffix, None if f.error else f.content, f.error)
                 for i, f in enumerate(uploads, 1)],
            )
            self._finish_if_ready(db, batch)
            return batch

    def _finish_if_ready(self, db, batch):
        total, converted, failed = db.execute(
            "SELECT count(*), sum(document IS NOT NULL), count(error) FROM files WHERE batch=?",
            (batch,),
        ).fetchone()
        if converted + failed < total:
            return False
        state = "complete" if not failed else "partial" if converted else "failed"
        db.execute(
            "UPDATE batches SET state=?,error=?,expires=?,lease=NULL,lease_until=NULL WHERE id=?",
            (state, "No resumes were converted." if not converted else None,
             time.time() + self.settings.retention_hours * 3600, batch),
        )
        return True

    def _fail_pending(self, db, batch, message):
        db.execute(
            "UPDATE files SET source=NULL,error=? WHERE batch=? AND error IS NULL AND document IS NULL",
            (message, batch),
        )
        self._finish_if_ready(db, batch)

    def claim(self):
        with self.connection(write=True) as db:
            now = time.time()
            db.execute("DELETE FROM batches WHERE expires <= ?", (now,))
            row = db.execute(
                """SELECT id,attempts,active_slot FROM batches
                WHERE state='queued' OR (state='processing' AND lease_until <= ?)
                ORDER BY created LIMIT 1""",
                (now,),
            ).fetchone()
            if row is None:
                return None
            batch = row["id"]
            if row["attempts"] >= 3:
                if row["active_slot"] is not None:
                    db.execute(
                        "UPDATE files SET source=NULL,error=? WHERE batch=? AND slot=? AND error IS NULL AND document IS NULL",
                        ("Processing this file was interrupted repeatedly.", batch, row["active_slot"]),
                    )
                    db.execute("UPDATE batches SET attempts=0 WHERE id=?", (batch,))
                    if self._finish_if_ready(db, batch):
                        return None
                else:
                    self._fail_pending(db, batch, "Processing was interrupted repeatedly. Please retry this file.")
                    return None
            lease = uuid4().hex
            db.execute(
                """UPDATE batches SET state='processing',active_slot=NULL,lease=?,lease_until=?,attempts=attempts+1,expires=NULL
                          WHERE id=?""",
                (lease, now + LEASE_SECONDS, batch),
            )
            return batch, lease

    def pending(self, batch):
        with self.connection() as db:
            return [
                r[0]
                for r in db.execute(
                    "SELECT slot FROM files WHERE batch=? AND error IS NULL AND document IS NULL ORDER BY slot", (batch,)
                )
            ]

    def is_pending(self, batch: str, slot: int) -> bool:
        """Check a single slot after its conversion process exits."""
        with self.connection() as db:
            return db.execute(
                "SELECT 1 FROM files WHERE batch=? AND slot=? AND error IS NULL AND document IS NULL",
                (batch, slot),
            ).fetchone() is not None

    def source(self, batch, slot):
        with self.connection() as db:
            return db.execute(
                """SELECT name,suffix,source,template_id FROM files JOIN batches ON files.batch=batches.id
                   WHERE batch=? AND slot=?""", (batch, slot)
            ).fetchone()

    def renew(self, batch, lease, slot):
        with self.connection(write=True) as db:
            return db.execute(
                """UPDATE batches SET lease_until=?,active_slot=?,attempts=max(1,attempts)
                   WHERE id=? AND lease=?""",
                (time.time() + LEASE_SECONDS, slot, batch, lease),
            ).rowcount == 1

    def save(self, batch, lease, slot, filename, document, preview, warnings):
        with self.connection(write=True) as db:
            if not db.execute("SELECT 1 FROM batches WHERE id=? AND lease=?", (batch, lease)).fetchone():
                raise RuntimeError("Batch lease expired.")
            db.execute(
                """UPDATE files SET source=NULL,output_name=?,document=?,preview=?,warnings=?
                          WHERE batch=? AND slot=? AND document IS NULL AND error IS NULL""",
                (filename, document, preview, warnings, batch, slot),
            )
            db.execute("UPDATE batches SET attempts=0,active_slot=NULL WHERE id=?", (batch,))
            self._finish_if_ready(db, batch)

    def fail_slot(self, batch, lease, slot, message):
        with self.connection(write=True) as db:
            if db.execute("SELECT 1 FROM batches WHERE id=? AND lease=?", (batch, lease)).fetchone():
                db.execute(
                    "UPDATE files SET source=NULL,error=? WHERE batch=? AND slot=? AND document IS NULL AND error IS NULL",
                    (message, batch, slot),
                )
                db.execute("UPDATE batches SET attempts=0,active_slot=NULL WHERE id=?", (batch,))
                self._finish_if_ready(db, batch)

    def interrupted(self, batch, lease):
        # Let the next supervisor reclaim this attempt immediately. The claim
        # transaction caps repeated crashes and retains finished slots.
        with self.connection(write=True) as db:
            db.execute("UPDATE batches SET lease_until=0 WHERE id=? AND lease=?", (batch, lease))

    def status(self, batch, owner):
        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute(
                """SELECT state,error,template_id,active_slot,attempts FROM batches WHERE id=? AND owner=?
                                AND (expires IS NULL OR expires>?)""",
                (batch, owner, time.time()),
            ).fetchone()
            if row is None:
                raise BatchError("This batch has expired or belongs to another browser session.", 404)
            files = db.execute(
                """SELECT slot,name,output_name,warnings,error,document IS NOT NULL AS done,preview IS NOT NULL AS preview
                                  FROM files WHERE batch=? ORDER BY slot""",
                (batch,),
            ).fetchall()
        failed = sum(f["error"] is not None for f in files)
        result = dict(id=batch, **dict(row), total=len(files), completed=sum(f["done"] for f in files),
                      failed=len(files) if row["state"] == "failed" else failed)
        card = get_template(row["template_id"]).studio
        result["template_id"] = card.public_id if card else row["template_id"]
        active_slot = result.pop("active_slot")
        retrying = result.pop("attempts") > 1
        if row["state"] in ("queued", "processing"):
            result["progress"] = [
                dict(slot=f["slot"], name=f["name"], error=f["error"],
                     download_url=f"/api/batches/{batch}/files/{f['slot']}/download" if f["done"] else None,
                     retrying=retrying and f["slot"] == active_slot, status=(
                    "failed" if f["error"] else "complete" if f["done"] else
                    "processing" if f["slot"] == active_slot else "queued"
                )) for f in files
            ]
        if row["state"] in ("complete", "partial", "failed"):
            result["files"] = [
                dict(slot=f["slot"], name=f["name"], filename=f["output_name"], review=bool(f["warnings"]),
                     preview=bool(f["preview"]), error=f["error"] or row["error"])
                for f in files
            ]
            for f in result["files"]:
                base = f"/api/batches/{batch}/files/{f['slot']}"
                f.update(status="failed" if f["error"] else "complete",
                         download_url=None if f["error"] else base + "/download",
                         preview_url=base + "/preview" if f["preview"] else None)
        return result

    def artifact(self, batch, owner, slot, *, preview):
        column = "preview" if preview else "document"
        with self.connection() as db:
            row = db.execute(
                f"""SELECT output_name,{column} FROM files JOIN batches ON batches.id=files.batch
                              WHERE batch=? AND owner=? AND slot=?
                              AND ((state IN ('complete','partial') AND expires>?) OR (state='processing' AND ?))
                              AND {column} IS NOT NULL""",
                (batch, owner, slot, time.time(), not preview),
            ).fetchone()
        if row is None:
            raise BatchError("This file is unavailable.", 404)
        return row[0], row[1]
