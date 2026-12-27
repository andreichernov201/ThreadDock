"""Synchronous archive task lifecycle, sharing the repository connection."""

import json
import sqlite3
import time
from typing import NamedTuple, TypedDict


class OutboxTask(TypedDict):
    id: int
    owner_id: int
    attempts: int
    kind: str
    payload: dict


class PendingNotification(NamedTuple):
    id: int
    event_ids: list[int]


def _dict(row):
    return dict(row) if row is not None else None


class VaultTopicBusy(Exception):
    """Another worker is still awaiting the topic receipt."""


class VaultTopicUncertain(Exception):
    """An attempt cannot be reconciled automatically."""


class ArchiveOutbox:
    db: sqlite3.Connection

    def recover(self) -> None:
        with self.db:
            self.db.execute("UPDATE archive_tasks SET status='pending' WHERE status='running'")
            self.db.execute(
                "UPDATE archive_tasks SET status='uncertain',error_code='interrupted_send' WHERE status='sending'"
            )

    def claim(self, *, lane: str = "all", busy_owners: set[int] | None = None) -> OutboxTask | None:
        urgent = "(kind='media' AND coalesce(json_extract(payload,'$.urgent'),0)=1)"
        conditions = {
            "urgent": urgent,
            "standard": f"NOT {urgent}",
            "all": "1",
        }
        busy = tuple(busy_owners or ())
        placeholders = ",".join("?" for _ in busy)
        with self.db:
            row = self.db.execute(
                f"""SELECT * FROM archive_tasks t WHERE status='pending' AND available_at<=?
                AND ({conditions[lane]}) AND owner_id NOT IN ({placeholders})
                ORDER BY {"coalesce((SELECT max(updated_at) FROM archive_tasks recent WHERE recent.owner_id=t.owner_id AND recent.attempts>0),0)," if lane == "standard" else ""}
                CASE WHEN {urgent} THEN -1 WHEN kind='media' THEN 0 WHEN kind='notify' THEN 1
                     WHEN kind='prefetch' THEN 3 ELSE 2 END,id LIMIT 1""",
                (time.time(), *busy),
            ).fetchone()
            if row is None:
                return None
            claimed = self.db.execute(
                "UPDATE archive_tasks SET status='running',attempts=attempts+1,updated_at=? WHERE id=? AND status='pending'",
                (time.time(), row["id"]),
            )
            if not claimed.rowcount:
                return None
        return {**dict(row), "payload": json.loads(row["payload"]), "attempts": row["attempts"] + 1}

    def pending_notifications(self, owner_id: int, *, through: float) -> list[PendingNotification]:
        rows = self.db.execute(
            """SELECT id,payload FROM archive_tasks WHERE owner_id=? AND kind='notify'
               AND status='pending' AND available_at<=? ORDER BY id LIMIT 100""",
            (owner_id, through),
        ).fetchall()
        return [PendingNotification(row["id"], json.loads(row["payload"])["event_ids"]) for row in rows]

    def begin_vault_topic(self, task: dict, chat_id: int, vault_id: int) -> None:
        # The urgent and standard lanes may process different files for the same chat.
        # Seal both the task and the shared creation attempt before contacting Telegram.
        key = (task["owner_id"], chat_id, vault_id)
        with self.db:
            started = self.db.execute(
                """UPDATE archive_tasks SET status='sending',updated_at=?
                WHERE id=? AND created_at=? AND kind='media' AND status='running' AND owner_id=?
                AND EXISTS (SELECT 1 FROM archive_chats c JOIN archive_owners o ON o.owner_id=c.owner_id
                  WHERE c.owner_id=archive_tasks.owner_id AND c.id=? AND o.vault_chat_id=? AND c.topic_id IS NULL)""",
                (time.time(), task["id"], task["created_at"], *key),
            )
            if not started.rowcount:
                raise VaultTopicUncertain
            reserved = self.db.execute(
                """INSERT INTO archive_vault_topic_attempts(owner_id,chat_id,vault_id,task_id,task_created_at)
                VALUES (?,?,?,?,?) ON CONFLICT(owner_id,chat_id,vault_id) DO NOTHING""",
                (*key, task["id"], task["created_at"]),
            )
            if not reserved.rowcount:
                active = self.db.execute(
                    """SELECT 1 FROM archive_vault_topic_attempts a JOIN archive_tasks t
                    ON t.id=a.task_id AND t.created_at=a.task_created_at AND t.owner_id=a.owner_id
                    WHERE a.owner_id=? AND a.chat_id=? AND a.vault_id=? AND t.status='sending'""",
                    key,
                ).fetchone()
                if active:
                    raise VaultTopicBusy
                raise VaultTopicUncertain

    def finish_vault_topic(self, task: dict, chat_id: int, vault_id: int, topic_id: int | None) -> None:
        """Atomically persist the topic receipt or an explicit rejection (None) before allowing retries."""
        owner_id = task["owner_id"]
        with self.db:
            removed = self.db.execute(
                """DELETE FROM archive_vault_topic_attempts WHERE owner_id=? AND chat_id=? AND vault_id=?
                AND task_id=? AND task_created_at=?""",
                (owner_id, chat_id, vault_id, task["id"], task["created_at"]),
            )
            resumed = self.db.execute(
                """UPDATE archive_tasks SET status='running',updated_at=?
                WHERE id=? AND created_at=? AND owner_id=? AND status='sending'""",
                (time.time(), task["id"], task["created_at"], owner_id),
            )
            if not removed.rowcount or not resumed.rowcount:
                raise VaultTopicUncertain
            if topic_id is not None:
                saved = self.db.execute(
                    """UPDATE archive_chats SET topic_id=? WHERE owner_id=? AND id=? AND topic_id IS NULL
                    AND EXISTS (SELECT 1 FROM archive_owners WHERE owner_id=? AND vault_chat_id=?)""",
                    (topic_id, owner_id, chat_id, owner_id, vault_id),
                )
                if not saved.rowcount:
                    raise VaultTopicUncertain

    def task_status(
        self, identifier: int, status: str, *, code: str | None = None, delay: float = 0, result: dict | None = None
    ):
        with self.db:
            self.db.execute(
                "UPDATE archive_tasks SET status=?,error_code=?,available_at=?,updated_at=?,result=? WHERE id=?",
                (status, code, time.time() + delay, time.time(), json.dumps(result) if result else None, identifier),
            )

    def task(self, owner_id: int, identifier: int) -> dict | None:
        row = _dict(
            self.db.execute(
                "SELECT id,kind,status,error_code,result,created_at FROM archive_tasks WHERE owner_id=? AND id=?",
                (owner_id, identifier),
            ).fetchone()
        )
        if row and row["result"]:
            row["result"] = json.loads(row["result"])
        return row
