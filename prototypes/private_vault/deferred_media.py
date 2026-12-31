"""One retryable ordinary Telegram file per sealed event. Never persist its caption or bytes."""

import hmac
import json
import os
from dataclasses import astuple, dataclass

from archive.private_vault import RecordRef
from archive.private_vault_enrollment import VaultAccessDenied

# A capped schedule, separate from the Telegram client's transfer timeout.
DELAYS = (5, 30, 120, 600, 1800, 3600, 7200)
RETRY_TTL = 6 * 3600
TABLE = "private_vault_media_retries"
SCHEMA = """
CREATE TABLE private_vault_media_thumbs (
 vault_id TEXT NOT NULL, child_id TEXT NOT NULL, ciphertext BLOB NOT NULL CHECK(length(ciphertext) BETWEEN 56 AND 16384),
 PRIMARY KEY(vault_id,child_id),
 FOREIGN KEY(vault_id,child_id) REFERENCES private_vault_attachments(vault_id,record_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;
CREATE TABLE private_vault_media_usage (
 vault_id TEXT PRIMARY KEY REFERENCES private_vaults(vault_id) ON DELETE CASCADE, bytes INTEGER NOT NULL CHECK(bytes>=0)
) STRICT, WITHOUT ROWID;
CREATE TRIGGER private_vault_file_bytes AFTER INSERT ON private_vault_attachments BEGIN
 INSERT INTO private_vault_media_usage VALUES(NEW.vault_id,NEW.ciphertext_size)
 ON CONFLICT(vault_id) DO UPDATE SET bytes=bytes+NEW.ciphertext_size;
END;
CREATE TRIGGER private_vault_forget_bytes AFTER DELETE ON private_vault_attachments BEGIN
 UPDATE private_vault_media_usage SET bytes=bytes-OLD.ciphertext_size WHERE vault_id=OLD.vault_id;
END;
CREATE TRIGGER private_vault_preview_bytes AFTER INSERT ON private_vault_media_thumbs BEGIN
 UPDATE private_vault_media_usage SET bytes=bytes+length(NEW.ciphertext) WHERE vault_id=NEW.vault_id;
END;
CREATE TRIGGER private_vault_forget_preview AFTER DELETE ON private_vault_media_thumbs BEGIN
 UPDATE private_vault_media_usage SET bytes=bytes-length(OLD.ciphertext) WHERE vault_id=OLD.vault_id;
END;
CREATE TABLE private_vault_media_retries (
 vault_id TEXT NOT NULL, parent_id TEXT NOT NULL, child_id TEXT NOT NULL, due_at INTEGER NOT NULL,
 valid_until INTEGER NOT NULL, attempts INTEGER NOT NULL CHECK(attempts BETWEEN 0 AND 8),
 descriptor BLOB CHECK(descriptor IS NULL OR length(descriptor) BETWEEN 29 AND 8192),
 PRIMARY KEY(vault_id,parent_id), UNIQUE(vault_id,child_id),
 FOREIGN KEY(vault_id,parent_id) REFERENCES private_vault_records_v2(vault_id,record_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;
CREATE INDEX private_vault_media_due ON private_vault_media_retries(due_at,valid_until) WHERE descriptor IS NOT NULL;
CREATE INDEX private_vault_media_until ON private_vault_media_retries(valid_until) WHERE descriptor IS NOT NULL;
CREATE TRIGGER private_vault_media_revoked AFTER UPDATE OF consent_epoch,key_epoch,capture_enabled ON private_vaults
 WHEN NEW.capture_enabled=0 OR OLD.consent_epoch!=NEW.consent_epoch OR OLD.key_epoch!=NEW.key_epoch BEGIN
 UPDATE private_vault_media_retries SET descriptor=NULL WHERE vault_id=NEW.vault_id AND descriptor IS NOT NULL;
END;
CREATE TRIGGER private_vault_media_excluded AFTER INSERT ON private_vault_record_exclusions BEGIN
 UPDATE private_vault_media_retries SET descriptor=NULL WHERE vault_id=NEW.vault_id AND descriptor IS NOT NULL AND (
   (NEW.kind='attachment' AND child_id=NEW.identity) OR (NEW.kind='record' AND parent_id=NEW.identity)
   OR (NEW.kind='route' AND parent_id IN (SELECT record_id FROM private_vault_live_history
       WHERE vault_id=NEW.vault_id AND route_id=NEW.identity)));
END;
"""


@dataclass(frozen=True, slots=True, repr=False)
class MediaJob:
    parent: RecordRef
    child: str
    valid_until: int
    descriptor: bytes | None

    @property
    def key(self):
        return self.parent.vault_id, self.parent.record_id, self.child

    def binding(self):
        return json.dumps([*astuple(self.parent), self.child, self.valid_until], separators=(",", ":")).encode()


class RetryQueue:
    def __init__(self, store, routing_key):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        self.store = store
        self.db = store._db
        self._box = AESGCM(hmac.digest(routing_key, b"ThreadDock/media-retry/v1", "sha256"))

    def job(self, parent, child, valid_until, source):
        job = MediaJob(parent, child, valid_until, None)
        if source is None:
            return job
        nonce = os.urandom(12)
        sealed = self._box.encrypt(nonce, json.dumps(source, separators=(",", ":")).encode(), job.binding())
        return MediaJob(parent, child, valid_until, nonce + sealed)

    def decode(self, job):
        raw = job.descriptor
        return json.loads(self._box.decrypt(raw[:12], raw[12:], job.binding()))

    def lookup(self, parent):
        row = self.db.execute(
            "SELECT child_id,valid_until,descriptor FROM private_vault_media_retries WHERE vault_id=? AND parent_id=?",
            (parent.vault_id, parent.record_id),
        ).fetchone()
        return MediaJob(parent, *row) if row else None

    def next(self, now):
        row = self.db.execute(
            """SELECT r.vault_id,r.record_id,r.key_epoch,r.consent_epoch,r.recipient_fingerprint,
            r.expires_at,q.child_id,q.valid_until,q.descriptor FROM private_vault_media_retries q
            JOIN private_vault_records_v2 r ON (r.vault_id,r.record_id)=(q.vault_id,q.parent_id)
            WHERE q.descriptor IS NOT NULL AND q.due_at<=? AND q.valid_until>? ORDER BY q.due_at LIMIT 1""",
            (now, now),
        ).fetchone()
        return MediaJob(RecordRef(*row[:6]), *row[6:]) if row else None

    def defer(self, job, now, *, terminal=False, retry_after=0):
        with self.store._write():
            row = self.db.execute(
                """SELECT attempts FROM private_vault_media_retries
                WHERE (vault_id,parent_id,child_id)=(?,?,?) AND descriptor IS NOT NULL""",
                job.key,
            ).fetchone()
            if row is None:
                return False
            attempts = row[0]
            due = now + max(min(retry_after, RETRY_TTL), DELAYS[min(attempts, len(DELAYS) - 1)])
            retry = not terminal and attempts < len(DELAYS) and due < job.valid_until
            self.db.execute(
                """UPDATE private_vault_media_retries SET attempts=?,due_at=?,
                descriptor=CASE WHEN ? THEN descriptor ELSE NULL END WHERE (vault_id,parent_id,child_id)=(?,?,?)""",
                (min(attempts + 1, 8), due, retry, *job.key),
            )
            return retry

    def check(self, job, owner, author, child_ref, now):
        if self.lookup(job.parent) != job or now >= job.valid_until:
            raise VaultAccessDenied("Attachment retry expired or was revoked")
        state = self.store._authorize_write(job.parent, now, paired=True, role="record")
        self.store._authorize_write(child_ref, now, paired=True, role="attachment")
        tag = self.store._record_author(job.parent, state, author, now=now)
        row = self.db.execute(
            """SELECT r.author_tag,h.retained,h.context_until FROM private_vault_records_v2 r
            JOIN private_vault_live_history h USING(vault_id,record_id) WHERE (r.vault_id,r.record_id)=(?,?)""",
            job.key[:2],
        ).fetchone()
        if state.owner_id != owner or not row or tag != row[0] or (not row[1] and row[2] <= now):
            raise VaultAccessDenied("Attachment no longer belongs to this event")
        return bool(row[1])

    def complete(self, job, owner, author, staged, files, quota, now, preview=None):
        attachment = staged.attachment
        if attachment.parent_id != job.parent.record_id or attachment.ref.record_id != job.child:
            raise VaultAccessDenied("Attachment retry identity changed")
        with self.store._write():
            visible = self.check(job, owner, author, attachment.ref, now)
            from archive.private_vault_retention import HiddenContextFull

            used = self.store.media_bytes(job.parent.vault_id)
            cost = attachment.receipt.size
            if used + cost > quota:
                raise VaultAccessDenied("Private attachment quota reached")
            if preview and used + cost + len(preview) > quota:
                preview = None
            if not visible:
                if preview:
                    try:
                        self.store._check_hidden_growth(job.parent.vault_id, objects=1, size=cost + len(preview))
                    except HiddenContextFull:
                        preview = None
                if not preview:
                    self.store._check_hidden_growth(job.parent.vault_id, objects=1, size=cost)
            self.store._authorize_attachment(attachment, now=now, paired=True)
            self.store._insert_attachment(staged, files, paired=True, reserved_hidden=not visible)
            if preview:
                self.db.execute(
                    "INSERT INTO private_vault_media_thumbs VALUES(?,?,?)", (job.parent.vault_id, job.child, preview)
                )
            self.db.execute(
                "INSERT INTO private_vault_ordinary_captures(vault_id,record_id) VALUES(?,?)",
                (job.parent.vault_id, job.child),
            )
            self.db.execute(
                """UPDATE private_vault_live_history SET objects=2,ciphertext_bytes=ciphertext_bytes+?
                WHERE (vault_id,record_id)=(?,?) AND objects=1""",
                (cost + len(preview or b""), *job.key[:2]),
            )
            self.db.execute(
                "DELETE FROM private_vault_media_retries WHERE (vault_id,parent_id,child_id)=(?,?,?)", job.key
            )
