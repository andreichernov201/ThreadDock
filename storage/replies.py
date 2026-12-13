"""Persistent, single-process inline edits and guest answers."""

import hashlib
import time
from dataclasses import dataclass
from typing import Literal

from core.errors import InvalidInlineTicket, QueueFull
from core.models import DeliveryMode

REPLY_SCHEMA = """
CREATE TABLE IF NOT EXISTS reply_jobs (
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('inline','guest')),
 digest TEXT NOT NULL,
 target TEXT, requester_id INTEGER, url TEXT, mode TEXT, language TEXT,
 status TEXT NOT NULL CHECK(status IN ('queued','uploading','sending','rejected','done','failed','uncertain','expired')),
 expires_at REAL NOT NULL, keyboard_attempted INTEGER NOT NULL DEFAULT 0,
 UNIQUE(kind,digest)
);
CREATE INDEX IF NOT EXISTS reply_jobs_expiry ON reply_jobs(expires_at);
CREATE INDEX IF NOT EXISTS reply_jobs_active ON reply_jobs(requester_id) WHERE requester_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS inline_tickets (
 digest TEXT PRIMARY KEY, requester_id INTEGER NOT NULL, url TEXT NOT NULL,
 mode TEXT NOT NULL, expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS inline_tickets_expiry ON inline_tickets(expires_at);
"""

RECEIPT_TTL = 86400
TICKET_TTL = 600
MAX_TICKETS = 512
ReplyOutcome = Literal["done", "failed", "uncertain"]


@dataclass(frozen=True)
class ReplyRequest:
    kind: Literal["inline", "guest"]
    target: str
    requester_id: int
    url: str | None
    mode: DeliveryMode
    language: str
    expires_at: float


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class ReplyStore:
    def _prune_replies(self, now: float) -> None:
        self.connection.execute("DELETE FROM guest_replies WHERE expires_at<=?", (now,))
        self.connection.execute("DELETE FROM inline_tickets WHERE expires_at<=?", (now,))
        self.connection.execute("DELETE FROM reply_jobs WHERE requester_id IS NULL AND expires_at<=?", (now,))

    def enqueue_reply(self, request: ReplyRequest, capacity: int, user_capacity: int) -> int | None:
        """Deduplicate before charging and remember overload responses before attempting them."""
        now = time.time()
        digest = _digest(request.target)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self._prune_replies(now)
            if self.connection.execute(
                "SELECT 1 FROM reply_jobs WHERE kind=? AND digest=?", (request.kind, digest)
            ).fetchone():
                return None
            if (
                request.kind == "guest"
                and self.connection.execute("SELECT 1 FROM guest_replies WHERE query_hash=?", (digest,)).fetchone()
            ):
                return None
            try:
                self._check_capacity(request.requester_id, 1, capacity, user_capacity)
            except QueueFull:
                self.connection.execute(
                    "INSERT INTO reply_jobs(kind,digest,status,expires_at) VALUES (?,?,'rejected',?)",
                    (request.kind, digest, now + RECEIPT_TTL),
                )
            else:
                return self.connection.execute(
                    """INSERT INTO reply_jobs(kind,digest,target,requester_id,url,mode,language,expires_at,status)
                       VALUES (?,?,?,?,?,?,?,?,'queued')""",
                    (
                        request.kind,
                        digest,
                        request.target,
                        request.requester_id,
                        request.url,
                        request.mode,
                        request.language,
                        request.expires_at,
                    ),
                ).lastrowid
        raise QueueFull()

    def recover_replies(self) -> list[tuple[int, ReplyRequest, bool]]:
        now = time.time()
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self._prune_replies(now)
            self.connection.execute(
                """UPDATE reply_jobs SET status=CASE WHEN status='queued' THEN 'expired' ELSE 'uncertain' END,
                   target=NULL,requester_id=NULL,url=NULL,mode=NULL,language=NULL,expires_at=?
                   WHERE requester_id IS NOT NULL AND (status!='queued' OR expires_at<=?)""",
                (now + RECEIPT_TTL, now),
            )
            return [
                (
                    row["id"],
                    ReplyRequest(
                        row["kind"],
                        row["target"],
                        row["requester_id"],
                        row["url"],
                        row["mode"],
                        row["language"],
                        row["expires_at"],
                    ),
                    bool(row["keyboard_attempted"]),
                )
                for row in self.connection.execute(
                    "SELECT * FROM reply_jobs WHERE requester_id IS NOT NULL ORDER BY id"
                )
            ]

    def mark_reply_keyboard(self, job_id: int) -> None:
        with self.connection:
            self.connection.execute("UPDATE reply_jobs SET keyboard_attempted=1 WHERE id=?", (job_id,))

    def mark_reply_io(self, job_id: int, phase: Literal["uploading", "sending"]) -> None:
        """Commit before the first Telegram upload or final reply, never after it."""
        with self.connection:
            updated = self.connection.execute(
                "UPDATE reply_jobs SET status=? WHERE id=? AND status IN ('queued','uploading')", (phase, job_id)
            )
            if updated.rowcount != 1:
                raise RuntimeError("Reply is no longer pending")

    def interrupt_reply(self, job_id: int, *, fail_pending: bool = False) -> None:
        row = self.connection.execute("SELECT status FROM reply_jobs WHERE id=?", (job_id,)).fetchone()
        if row and row["status"] in {"uploading", "sending"}:
            self.finish_reply(job_id, "uncertain")
        elif fail_pending:
            self.finish_reply(job_id, "failed")

    def finish_reply(self, job_id: int, outcome: ReplyOutcome) -> None:
        with self.connection:
            self.connection.execute(
                """UPDATE reply_jobs SET status=?,target=NULL,requester_id=NULL,url=NULL,mode=NULL,language=NULL,expires_at=?
                   WHERE id=? AND requester_id IS NOT NULL""",
                (outcome, time.time() + RECEIPT_TTL, job_id),
            )

    def claim_guest_reply(self, query_id: str) -> bool:
        query_hash = _digest(query_id)
        now = time.time()
        with self.connection:
            self.connection.execute("DELETE FROM guest_replies WHERE expires_at <= ?", (now,))
            claim = self.connection.execute(
                "INSERT OR IGNORE INTO guest_replies VALUES (?,?)", (query_hash, now + RECEIPT_TTL)
            )
            return claim.rowcount == 1

    def save_ticket(self, token: str, user_id: int, url: str, mode: DeliveryMode) -> None:
        now = time.time()
        with self.connection:
            self.connection.execute("DELETE FROM inline_tickets WHERE expires_at<=?", (now,))
            self.connection.execute(
                "INSERT INTO inline_tickets VALUES (?,?,?,?,?)", (_digest(token), user_id, url, mode, now + TICKET_TTL)
            )
            self.connection.execute(
                """DELETE FROM inline_tickets WHERE rowid IN (
                    SELECT rowid FROM inline_tickets ORDER BY expires_at DESC,rowid DESC LIMIT -1 OFFSET ?)""",
                (MAX_TICKETS,),
            )

    def _redeem_ticket(self, token: str, user_id: int, url: str, mode: str) -> None:
        """Called inside the job admission transaction. Queue rejection rolls back redemption."""
        claim = self.connection.execute(
            """DELETE FROM inline_tickets
               WHERE digest=? AND requester_id=? AND url=? AND mode=? AND expires_at>?""",
            (_digest(token), user_id, url, mode, time.time()),
        )
        if claim.rowcount != 1:
            raise InvalidInlineTicket()

    def find_ticket(self, user_id: int, token: str, *, consume: bool = False) -> tuple[str, DeliveryMode] | None:
        digest = _digest(token)
        with self.connection:
            if consume:
                self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                "SELECT url,mode FROM inline_tickets WHERE digest=? AND requester_id=? AND expires_at>?",
                (digest, user_id, time.time()),
            ).fetchone()
            if row and consume:
                self.connection.execute(
                    "DELETE FROM inline_tickets WHERE digest=? AND requester_id=?", (digest, user_id)
                )
            return (row["url"], row["mode"]) if row else None
