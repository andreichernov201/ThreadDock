"""Synchronous archive task lifecycle, sharing the repository connection."""

import json
import sqlite3
import time
from typing import TypedDict


class OutboxTask(TypedDict):
    id: int
    owner_id: int
    attempts: int
    kind: str
    payload: dict


def _dict(row):
    return dict(row) if row is not None else None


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
