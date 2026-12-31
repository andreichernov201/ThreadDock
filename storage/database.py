"""Bounded SQLite transactions owned by the application's event loop.

No awaits inside transactions. WAL permits independent health reads.
Downloader tables store operational metadata and public URLs. The separate archive
repository owns opt-in message storage in the same SQLite database.
"""

import hashlib
import json
import logging
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path

from core.errors import InvalidInlineTicket, QueueFull
from core.fairness import RequesterRotation
from core.instagram_apify import FREE_CYCLE_CENTS, RUN_CENTS, validate_cycle
from core.models import CHAT_TOOL_DOWNLOAD_PREFIX, CacheScope, Destination, Job, MediaBundle, RenderOptions
from core.scheduling import DEFAULT_REQUEST_TIMEOUT, Candidate, Estimate
from storage.business import BUSINESS_READY, BUSINESS_SCHEMA, BusinessDedup
from storage.cipher import SqlCipher
from storage.downloader_privacy import prune_tags, track_cache
from storage.keys import CoreKeys
from storage.replies import REPLY_SCHEMA, ReplyStore

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
 id INTEGER PRIMARY KEY, request_key TEXT NOT NULL UNIQUE, url TEXT NOT NULL,
 cache_key TEXT NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
 requester_id INTEGER NOT NULL, thread_id INTEGER, business_id TEXT NOT NULL DEFAULT '',
 mode TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
 progress INTEGER NOT NULL DEFAULT 0, available_at REAL NOT NULL DEFAULT 0,
 retryable INTEGER NOT NULL DEFAULT 0, requested_at REAL NOT NULL DEFAULT 0,
 created_at REAL NOT NULL, updated_at REAL NOT NULL, error_code TEXT
);
CREATE INDEX IF NOT EXISTS jobs_claim ON jobs(status, available_at, id);
CREATE INDEX IF NOT EXISTS jobs_route ON jobs(business_id, chat_id, id, status);
CREATE TABLE IF NOT EXISTS cache (
 key TEXT PRIMARY KEY, bundle TEXT NOT NULL, expires_at REAL NOT NULL, accessed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cache_aliases (
 alias_key TEXT PRIMARY KEY, cache_key TEXT NOT NULL, canonical_url TEXT NOT NULL, resolved_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS cache_aliases_target ON cache_aliases(cache_key);
CREATE TABLE IF NOT EXISTS telegram_cache (
 key TEXT PRIMARY KEY, bundle TEXT NOT NULL, accessed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS telegram_files (
 bot_id INTEGER NOT NULL, cache_key TEXT NOT NULL, filename TEXT NOT NULL, kind TEXT NOT NULL,
 file_id TEXT NOT NULL, PRIMARY KEY(bot_id, cache_key, filename, kind)
);
CREATE INDEX IF NOT EXISTS telegram_files_cache ON telegram_files(cache_key);
CREATE TABLE IF NOT EXISTS groups (chat_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS connections (
 id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, enabled INTEGER NOT NULL, can_reply INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS business_chats (
 connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL, incoming_at REAL NOT NULL,
 PRIMARY KEY(connection_id, chat_id)
);
CREATE TABLE IF NOT EXISTS deliveries (
 id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL, piece INTEGER NOT NULL,
 message_ids TEXT NOT NULL, created_at REAL NOT NULL, UNIQUE(job_id, piece)
);
CREATE TABLE IF NOT EXISTS download_preferences (
 scope TEXT NOT NULL, subject INTEGER NOT NULL, mode TEXT NOT NULL DEFAULT 'slideshow',
 photo_seconds INTEGER NOT NULL DEFAULT 3, live_limit INTEGER NOT NULL DEFAULT 0,
 senders TEXT NOT NULL DEFAULT 'all', PRIMARY KEY(scope,subject)
);
CREATE TABLE IF NOT EXISTS sender_allowlist (
 group_id INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY(group_id,user_id)
);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS guest_replies (query_hash TEXT PRIMARY KEY, expires_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS guest_replies_expiry ON guest_replies(expires_at);
"""


# Shared by claiming and timed wakes so a blocked follower is not treated as ready.
CONVERSATION_HEAD = """NOT EXISTS (SELECT 1 FROM jobs p WHERE p.chat_id=j.chat_id
    AND p.business_id=j.business_id AND p.status IN ('queued','running','ready','sending') AND p.id<j.id)"""


def _request_digest(key: str) -> str:
    # Preserve routing flags without repeating Telegram IDs in a unique index.
    prefix = next(
        (p for p in (CHAT_TOOL_DOWNLOAD_PREFIX, "instagram:", "apify:", "callback:") if key.startswith(p)), ""
    )
    return prefix + "sha256:" + hashlib.sha256(key.encode()).hexdigest()


class Database(BusinessDedup, ReplyStore):
    def __init__(
        self,
        path: Path,
        data_root: Path,
        *,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        cipher: SqlCipher | CoreKeys | None = None,
    ):
        self.request_timeout = request_timeout
        self.data_root = data_root.resolve()
        self._rotation = RequesterRotation()
        if cipher is None:
            self.error_types = (sqlite3.Error,)
            path.parent.mkdir(parents=True, exist_ok=True)
            self.connection = sqlite3.connect(path, timeout=1)
            self.connection.row_factory = sqlite3.Row
        else:
            import sqlcipher3

            self.error_types = (sqlite3.Error, sqlcipher3.Error)
            self.connection = cipher.open_existing(path)
        try:
            self._initialize()
        except BaseException:
            self.connection.close()
            raise

    def _initialize(self) -> None:
        self.connection.create_function(
            "scoped_key",
            4,
            lambda chat, requester, business, base: CacheScope.route(chat, requester, business).stored_key(base),
            deterministic=True,
        )
        self.connection.create_function(
            "previous_scoped_key",
            4,
            lambda chat, requester, business, base: CacheScope.route(chat, requester, business).stored_key(
                base, legacy=True
            ),
            deterministic=True,
        )
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA secure_delete=ON")
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if version > 2:
            raise RuntimeError("Database schema is newer than this application")
        self.connection.executescript(SCHEMA + BUSINESS_SCHEMA + REPLY_SCHEMA)
        group_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(groups)")}
        if "photo_mode" not in group_columns:
            self.connection.execute("ALTER TABLE groups ADD COLUMN photo_mode TEXT NOT NULL DEFAULT 'slideshow'")
        cache_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(cache)")}
        if "saved_at" not in cache_columns:
            self.connection.execute("ALTER TABLE cache ADD COLUMN saved_at REAL NOT NULL DEFAULT 0")
            # Old entries had no birth timestamp. Expire conservatively; early
            # eviction is allowed, extending old media retention is not.
            self.connection.execute("UPDATE cache SET saved_at=min(accessed_at,expires_at-7*86400)")
        self.connection.execute("UPDATE cache SET expires_at=min(expires_at,saved_at+72*3600)")
        self.connection.commit()
        columns = {row[1] for row in self.connection.execute("PRAGMA table_info(jobs)")}
        if "retryable" not in columns:
            self.connection.execute("ALTER TABLE jobs ADD COLUMN retryable INTEGER NOT NULL DEFAULT 0")
            self.connection.commit()
        if "requested_at" not in columns:
            with self.connection:
                self.connection.execute("ALTER TABLE jobs ADD COLUMN requested_at REAL NOT NULL DEFAULT 0")
                self.connection.execute("UPDATE jobs SET requested_at=created_at")
        for name, definition in (
            ("delivery_manifest", "TEXT NOT NULL DEFAULT ''"),
            ("delivery_pieces", "INTEGER NOT NULL DEFAULT 0"),
            ("source_manifest", "TEXT NOT NULL DEFAULT ''"),
            ("source_identity", "TEXT NOT NULL DEFAULT ''"),
            ("active_elapsed", "REAL NOT NULL DEFAULT 0"),
            ("active_since", "REAL NOT NULL DEFAULT 0"),
            ("render_options", "TEXT NOT NULL DEFAULT '{}'"),
            ("phase", "TEXT NOT NULL DEFAULT 'prepare'"),
            ("language", "TEXT NOT NULL DEFAULT 'ru'"),
            ("business_request_id", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in columns:
                self.connection.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
        self.connection.commit()
        self.connection.execute("CREATE INDEX IF NOT EXISTS jobs_business_request ON jobs(business_request_id,status)")
        self.connection.execute("UPDATE download_preferences SET senders='all' WHERE scope='user' AND senders!='all'")
        self.connection.commit()
        with self.connection:
            self.connection.execute(
                """INSERT OR IGNORE INTO telegram_cache(key,bundle,accessed_at)
                SELECT c.key,c.bundle,c.accessed_at FROM cache c
                WHERE EXISTS (SELECT 1 FROM telegram_files f WHERE f.cache_key=c.key)"""
            )
        files = {row[1] for row in self.connection.execute("PRAGMA table_info(telegram_files)")}
        if "generation" not in files:
            # Keep known, scoped Telegram IDs from older releases. A file ID without
            # an associated manifest cannot identify which bytes were accepted.
            with self.connection as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("ALTER TABLE telegram_files ADD COLUMN generation TEXT NOT NULL DEFAULT ''")
                db.execute("""UPDATE telegram_files SET generation=coalesce((
                    SELECT CASE WHEN json_valid(t.bundle) THEN json_extract(t.bundle,'$.directory') END
                    FROM telegram_cache t WHERE t.key=telegram_files.cache_key), '')""")
        if "publication_digest" not in columns:
            self._minimize_legacy_downloads()
        if version == 0:
            self.connection.execute("PRAGMA user_version=1")

    def _minimize_legacy_downloads(self) -> None:
        # Keep WAL growth bounded on upgrades. Only mark completion after
        # the last batch so a crash simply repeats idempotent redactions.
        for table, assignment, predicate in (
            ("deliveries", "message_ids='[]'", "message_ids!='[]'"),
            ("jobs", "url=''", "status='cancelled' AND progress=0 AND url!=''"),
            *(
                (
                    name,
                    """bundle=CASE WHEN json_extract(bundle,'$.platform')='TikTok' AND
                         (json_extract(bundle,'$.source_url') LIKE '%/story/%'
                          OR json_extract(bundle,'$.source_url') LIKE '%/stories/%')
                         THEN json_set(bundle,'$.source_url','','$.story',json('true'))
                         ELSE json_set(bundle,'$.source_url','') END""",
                    "CASE WHEN json_valid(bundle) THEN json_extract(bundle,'$.source_url')!='' END",
                )
                for name in ("cache", "telegram_cache")
            ),
        ):
            last = 0
            while True:
                upper = self.connection.execute(
                    f"SELECT MAX(rowid) FROM (SELECT rowid FROM {table} WHERE rowid>? ORDER BY rowid LIMIT 256)",
                    (last,),
                ).fetchone()[0]
                if upper is None:
                    break
                with self.connection:
                    self.connection.execute(
                        f"UPDATE {table} SET {assignment} WHERE rowid>? AND rowid<=? AND {predicate}",
                        (last, upper),
                    )
                last = upper
        self.connection.execute("ALTER TABLE jobs ADD COLUMN publication_digest TEXT NOT NULL DEFAULT ''")

    def close(self) -> None:
        self.connection.close()

    def bind_bot(self, bot_id: int) -> None:
        row = self.connection.execute("SELECT value FROM state WHERE key='bot_id'").fetchone()
        if row and row[0] != str(bot_id):
            raise RuntimeError("This data directory belongs to another bot. Use a separate DATA_DIR.")
        self.set_state("bot_id", str(bot_id))

    def set_state(self, key: str, value: str) -> None:
        with self.connection:
            self.connection.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (key, value))

    def reserve_apify_run(self, *, billing, code: str, measurement=()) -> bool:
        """Reserve before sending. Account usage is observed, not an invoice for this run."""
        start, end, remaining = billing
        now = time.time()
        validate_cycle(start, end, remaining, now)
        if not code:
            return False
        if measurement:
            usage, observed = measurement
            if (
                type(usage) is not int
                or not 0 <= usage < 2**64
                or type(observed) is not int
                or not max(start, int(now) - 60) <= observed <= min(end, int(now) + 5)
            ):
                raise ValueError("Invalid billing observation")
        post = hashlib.sha256(f"{start}:post:{code}".encode()).hexdigest()
        with self.connection as db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()
            ledger = json.loads(saved[0]) if saved else None
            if ledger and start != ledger["start"] and start < ledger["end"]:
                return False
            if not ledger or start != ledger["start"]:
                ledger = {"start": start, "end": end, "posts": {}}
            if ledger["end"] != end:
                return False
            if measurement and observed >= ledger.get("observed_at", 0):
                ledger.update(account_usage_microusd=usage, observed_at=observed)
            # A balance read can lag a POST. Neither an unbilled result nor
            # an uncertain timeout releases its reservation.
            ceiling = FREE_CYCLE_CENTS - len(ledger["posts"]) * RUN_CENTS
            available = min(remaining, ceiling, ledger.get("available_cents", ceiling))
            granted = post not in ledger["posts"] and available >= RUN_CENTS
            if granted:
                available -= RUN_CENTS
                ledger["posts"][post] = 1
            ledger.update(available_cents=available, remaining_cents=remaining)
            db.execute(
                "INSERT OR REPLACE INTO state VALUES ('apify-cycle-v2',?)", (json.dumps(ledger, separators=(",", ":")),)
            )
        return granted

    def recover(self) -> int:
        with self.connection:
            heartbeat = self.connection.execute("SELECT value FROM state WHERE key='heartbeat'").fetchone()
            until = min(time.time(), float(heartbeat[0]) + 10) if heartbeat else time.time()
            for active in self.connection.execute("SELECT id,active_since FROM jobs WHERE active_since>0").fetchall():
                self._pause(active["id"], max(active["active_since"], until))
            self.connection.execute(
                "UPDATE jobs SET status=CASE WHEN phase='deliver' THEN 'ready' ELSE 'queued' END WHERE status='running'"
            )
            result = self.connection.execute(
                "UPDATE jobs SET status='uncertain',error_code='interrupted_delivery' WHERE status='sending'"
            )
            for row in self.connection.execute(
                "SELECT id,status FROM jobs WHERE business_request_id>0 AND (status='uncertain' OR progress>0)"
            ).fetchall():
                self._business_transition(row["id"], row["status"])
            self.connection.execute("""UPDATE jobs SET status='cancelled',url=CASE WHEN progress=0 THEN '' ELSE url END,retryable=0,error_code='duplicate_delivered'
                WHERE status='queued' AND EXISTS (
                  SELECT 1 FROM jobs delivered WHERE delivered.status='done'
                  AND delivered.cache_key=jobs.cache_key AND delivered.chat_id=jobs.chat_id
                  AND delivered.message_id=jobs.message_id
                  AND delivered.business_id=jobs.business_id AND delivered.mode=jobs.mode
                  AND (jobs.business_request_id=0 OR jobs.business_request_id=delivered.business_request_id)
                  AND delivered.updated_at>=jobs.created_at)""")
            # Old callback IDs created one job per tap. Retire only those duplicate
            # actions; links sent in distinct Telegram messages remain distinct requests.
            self.connection.execute(
                """UPDATE jobs AS j SET status='cancelled',url=CASE WHEN progress=0 THEN '' ELSE url END,error_code='duplicate_action'
                WHERE j.status='queued' AND j.request_key LIKE 'callback:%'
                AND EXISTS (SELECT 1 FROM jobs p WHERE p.id<j.id
                  AND p.business_id=j.business_id AND p.chat_id=j.chat_id
                  AND p.message_id=j.message_id AND p.cache_key=j.cache_key AND p.mode=j.mode
                  AND p.status IN ('queued','running','ready','sending','done','uncertain'))"""
            )
        return result.rowcount

    def _check_capacity(self, requester: int, count: int, capacity: int, user_capacity: int | None) -> None:
        if not count:
            return
        total, personal = self.connection.execute(
            """SELECT count(*), count(*) FILTER (WHERE requester_id=?) FROM (
               SELECT requester_id FROM jobs WHERE status IN ('queued','running','ready','sending')
               UNION ALL SELECT requester_id FROM reply_jobs WHERE requester_id IS NOT NULL)""",
            (requester,),
        ).fetchone()
        if total + count > capacity or (user_capacity is not None and personal + count > user_capacity):
            raise QueueFull()

    def enqueue(
        self,
        requests: list[tuple[str, str, str]],
        destination: Destination,
        mode: str,
        capacity: int,
        render: RenderOptions = RenderOptions(),
        *,
        business_event: str = "",
        user_capacity: int | None = None,
        inline_ticket: str | None = None,
    ) -> int:
        """Admit the entire message atomically, preserving URL order."""
        now = time.time()
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            if inline_ticket is not None:
                if len(requests) != 1 or destination.business_id or destination.chat_id != destination.requester_id:
                    raise InvalidInlineTicket()
                self._redeem_ticket(inline_ticket, destination.requester_id, requests[0][1], mode)
            event_id = self._business_event(destination, business_event)
            if event_id is None:
                return 0
            new = [
                (*item, self._business_request(event_id, slot))
                for slot, item in enumerate(requests)
                if not self.connection.execute(
                    "SELECT 1 FROM jobs WHERE request_key IN (?,?)", (item[0], _request_digest(item[0]))
                ).fetchone()
                and (
                    event_id
                    or not self.connection.execute(
                        "SELECT 1 FROM jobs WHERE cache_key=? AND business_id=? AND chat_id=? AND mode=? AND status IN ('queued','running','ready','sending')",
                        (item[2], destination.business_id, destination.chat_id, mode),
                    ).fetchone()
                )
            ]
            new = [
                item
                for item in new
                if not item[3]
                or not self.connection.execute(
                    """SELECT 1 FROM business_requests r JOIN jobs w ON w.id=r.winner WHERE r.id=?
                AND (w.status IN ('done','uncertain') OR w.progress>0)""",
                    (item[3],),
                ).fetchone()
            ]
            try:
                self._check_capacity(destination.requester_id, len(new), capacity, user_capacity)
            except QueueFull:
                if not event_id:
                    raise
                # Keep the route binding without charging twice for links that
                # are already in progress on the other side of this event.
                covered = {
                    row[0]
                    for row in self.connection.execute(
                        """SELECT r.id FROM business_requests r JOIN jobs j ON j.business_request_id=r.id
                        WHERE r.event_id=? AND j.business_id!=? AND j.status IN ('queued','running','ready','sending')
                        AND (j.status!='ready' OR j.error_code IS NULL)""",
                        (event_id, destination.business_id),
                    )
                }
                new = [item for item in new if item[3] not in covered]
                self._check_capacity(destination.requester_id, len(new), capacity, user_capacity)
            self.connection.executemany(
                "INSERT INTO jobs(request_key,url,cache_key,chat_id,message_id,requester_id,thread_id,business_id,mode,created_at,updated_at,requested_at,render_options,business_request_id,language) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        _request_digest(key),
                        url,
                        cache_key,
                        destination.chat_id,
                        destination.message_id,
                        destination.requester_id,
                        destination.thread_id,
                        destination.business_id,
                        mode,
                        now,
                        now,
                        now,
                        json.dumps(asdict(render)),
                        business_request_id,
                        destination.language,
                    )
                    for key, url, cache_key, business_request_id in new
                ],
            )
        return len(new)

    def request_media(self, source_id: int, mode: str, capacity: int, *, user_capacity: int | None = None) -> str:
        """Reuse a failed job or admit one alternative format, atomically per source."""
        now = time.time()
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            source = self.get_job(source_id)
            if source is None or source["status"] == "cancelled":
                return "expired"
            row = self.connection.execute(
                """SELECT * FROM jobs WHERE business_id=? AND chat_id=?
                AND message_id=? AND cache_key=? AND mode=? AND status!='cancelled'
                ORDER BY (status='done') DESC,id DESC LIMIT 1""",
                (source["business_id"], source["chat_id"], source["message_id"], source["cache_key"], mode),
            ).fetchone()
            if row and row["status"] in {"queued", "running", "ready", "sending", "done", "uncertain"}:
                return row["status"]
            if not (row or source)["url"]:
                return "expired"
            self._check_capacity((row or source)["requester_id"], 1, capacity, user_capacity)
            if row:
                # Keep accepted album checkpoints: retry only the remaining pieces.
                self.connection.execute(
                    """UPDATE jobs SET status='queued',attempts=0,error_code=NULL,
                    available_at=0,active_elapsed=0,active_since=0,updated_at=?,requested_at=? WHERE id=?""",
                    (now, now, row["id"]),
                )
            else:
                prefix = (
                    CHAT_TOOL_DOWNLOAD_PREFIX if source["request_key"].startswith(CHAT_TOOL_DOWNLOAD_PREFIX) else ""
                )
                key = f"{prefix}media:{source['business_id']}:{source['chat_id']}:{source['message_id']}:{source['cache_key']}:{mode}"
                self.connection.execute(
                    """INSERT INTO jobs(request_key,url,cache_key,chat_id,message_id,requester_id,
                    thread_id,business_id,mode,created_at,updated_at,requested_at,render_options,language) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        _request_digest(key),
                        source["url"],
                        source["cache_key"],
                        source["chat_id"],
                        source["message_id"],
                        source["requester_id"],
                        source["thread_id"],
                        source["business_id"],
                        mode,
                        now,
                        now,
                        now,
                        source["render_options"],
                        source["language"],
                    ),
                )
        return "accepted"

    @staticmethod
    def _job(row) -> Job:
        return Job(
            row["id"],
            row["url"],
            row["cache_key"],
            Destination(
                row["chat_id"],
                row["message_id"],
                row["requester_id"],
                row["thread_id"],
                row["business_id"],
                language=row["language"],
            ),
            row["mode"],
            row["attempts"],
            row["progress"],
            RenderOptions(**json.loads(row["render_options"])),
            from_chat_tool=row["request_key"].startswith(CHAT_TOOL_DOWNLOAD_PREFIX),
            publication_digest=row["publication_digest"],
        )

    def _prepare_turn(self, requester: int, now: float) -> int:
        # Keep the rotation across requesters. Within a turn only inspect the
        # first four eligible rows. Never read unscoped cache aliases.
        rows = self.connection.execute(
            """SELECT id,chat_id,business_id,cache_key,mode,requested_at,active_elapsed
            FROM jobs WHERE requester_id=? AND status='queued'
            AND available_at<=? ORDER BY id LIMIT 4""",
            (requester, now),
        ).fetchall()
        if len(rows) == 1:
            return rows[0]["id"]
        has_cache = self.connection.execute(
            "SELECT EXISTS(SELECT 1 FROM cache) OR EXISTS(SELECT 1 FROM telegram_cache)"
        ).fetchone()[0]
        choices = []
        for row in rows:
            cached = False
            if has_cache:
                scope = CacheScope.route(row["chat_id"], requester, row["business_id"])
                key = scope.stored_key(row["cache_key"])
                cached = (
                    self.connection.execute(
                        """SELECT 1 FROM cache WHERE key=? AND expires_at>?
                    UNION ALL SELECT 1 FROM telegram_cache WHERE key=? LIMIT 1""",
                        (key, now, key),
                    ).fetchone()
                    is not None
                )
            estimate = Estimate(
                cached=cached, interactive=row["mode"] == "photos", items=2 if row["mode"] == "album" else 1
            )
            choices.append(
                Candidate(row["id"], now - row["requested_at"], estimate, self.request_timeout - row["active_elapsed"])
            )
        return min(choices, key=Candidate.rank).identifier

    def claim(self, *, parallel: bool = False) -> Job | None:
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            now = time.time()
            heads = dict(
                self.connection.execute(
                    f"""SELECT j.requester_id, min(j.id) FROM jobs j WHERE j.status='queued' AND j.available_at<=?
                AND (? OR {CONVERSATION_HEAD})
                GROUP BY j.requester_id ORDER BY min(j.id)""",
                    (now, int(parallel)),
                )
            )
            if not heads:
                return None
            # Only active preparation competes for media work. Do not charge
            # ordered delivery waits, cooldowns or already-completed attempts.
            active_cost = None
            if parallel and len(heads) > 1:
                active_cost = dict(
                    self.connection.execute(
                        """SELECT requester_id, sum(
                           CASE WHEN mode='album' THEN 2 ELSE 1 END +
                           CASE WHEN active_since>0 THEN
                           min(6, max(0, cast((?-active_since)/5 AS INTEGER))) ELSE 0 END
                           ) FROM jobs WHERE status='running' AND phase='prepare' GROUP BY requester_id""",
                        (now,),
                    )
                )
            requester = self._rotation.choose(heads, active_cost=active_cost)
            job_id = self._prepare_turn(requester, now) if parallel else heads[requester]
            queued_at = self.connection.execute(
                "SELECT max(created_at,available_at,requested_at) FROM jobs WHERE id=?", (job_id,)
            ).fetchone()[0]
            logging.getLogger(__name__).info(
                "media_stage stage=queue elapsed_ms=%d", round(max(0, now - (queued_at or now)) * 1000)
            )
            now = time.time()
            self.connection.execute(
                "UPDATE jobs SET status='running',phase='prepare',attempts=attempts+1,updated_at=?,active_since=CASE WHEN active_since=0 THEN ? ELSE active_since END WHERE id=?",
                (now, now, job_id),
            )
            return self._job(self.get_job(job_id))

    def retry_poll_interval(self, *, parallel: bool = False) -> float:
        # An overdue row can be blocked behind its conversation head. Only a
        # future deadline needs a timed wake. New work and freed heads signal the queue.
        now = time.time()
        due = self.connection.execute(
            f"""SELECT min(j.available_at) FROM jobs j WHERE j.status='queued'
            AND j.available_at>? AND (? OR {CONVERSATION_HEAD})""",
            (now, int(parallel)),
        ).fetchone()[0]
        return min(1.0, max(0.025, due - now)) if due is not None else 1.0

    def claim_ready(self) -> Job | None:
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                """SELECT j.* FROM jobs j WHERE j.status='ready' AND NOT EXISTS (
                SELECT 1 FROM jobs p WHERE p.chat_id=j.chat_id AND p.business_id=j.business_id
                AND p.id<j.id AND p.status IN ('queued','running','ready','sending'))"""
                + BUSINESS_READY
                + " ORDER BY j.updated_at,j.id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            if not self._business_claim(row["id"]):
                return None
            self.connection.execute(
                "UPDATE jobs SET status='running',phase='deliver',active_since=?,updated_at=? WHERE id=?",
                (time.time(), time.time(), row["id"]),
            )
            return self._job(self.get_job(row["id"]))

    def _pause(self, job_id: int, now: float) -> None:
        self.connection.execute(
            """UPDATE jobs SET active_elapsed=active_elapsed+CASE WHEN active_since>0 THEN max(0,?-active_since) ELSE 0 END,
            active_since=0 WHERE id=?""",
            (now, job_id),
        )

    def pause_request(self, job_id: int) -> None:
        with self.connection:
            self._pause(job_id, time.time())

    def status(self, job_id: int, status: str, code: str | None = None, delay: float = 0) -> None:
        with self.connection:
            row = self.get_job(job_id)
            if row and row["status"] == "cancelled":
                return
            if status in {"ready", "failed", "uncertain", "done", "cancelled"}:
                self._pause(job_id, time.time())
            elif status in {"running", "sending"}:
                self.connection.execute(
                    "UPDATE jobs SET active_since=? WHERE id=? AND active_since=0", (time.time(), job_id)
                )
            self.connection.execute(
                """UPDATE jobs SET status=?,error_code=?,available_at=?,updated_at=?,
                url=CASE WHEN ?='cancelled' AND progress=0 THEN '' ELSE url END WHERE id=?""",
                (status, code, time.time() + delay, time.time(), status, job_id),
            )
            self._business_transition(job_id, status)

    @staticmethod
    def _chat_tool_download_scope(requester_id: int, chat_id: int, business_id: str) -> tuple:
        return requester_id, chat_id, business_id, CHAT_TOOL_DOWNLOAD_PREFIX + "*"

    def chat_tool_download_counts(self, requester_id: int, chat_id: int, business_id: str) -> tuple[int, int]:
        ready = self.connection.execute(
            """SELECT status,count(*) FROM jobs
            WHERE requester_id=? AND chat_id=? AND business_id=? AND request_key GLOB ?
            AND status IN ('queued','ready','running','sending') GROUP BY status""",
            self._chat_tool_download_scope(requester_id, chat_id, business_id),
        )
        counts = dict(ready)
        return counts.get("queued", 0) + counts.get("ready", 0), counts.get("running", 0) + counts.get("sending", 0)

    def cancel_chat_tool_downloads(self, requester_id: int, chat_id: int, business_id: str) -> list[int]:
        """Cancel only this recipient's explicit tool requests before Telegram delivery starts."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            rows = self.connection.execute(
                """SELECT id FROM jobs
                WHERE requester_id=? AND chat_id=? AND business_id=? AND request_key GLOB ? AND progress=0
                AND (status IN ('queued','ready') OR (status='running' AND phase='prepare'))""",
                self._chat_tool_download_scope(requester_id, chat_id, business_id),
            ).fetchall()
            now = time.time()
            ids = [row["id"] for row in rows]
            for identifier in ids:
                self._pause(identifier, now)
                self.connection.execute(
                    """UPDATE jobs SET status='cancelled',url='', retryable=0, error_code='chat_tool_stopped',
                    updated_at=? WHERE id=?""",
                    (now, identifier),
                )
                self._business_transition(identifier, "cancelled")
        return ids

    def bind_source_manifest(self, job_id: int, kinds: tuple[str, ...], identity: str = "") -> bool:
        # Store source kinds and an ordered digest, not raw URLs or child IDs.
        value = ",".join(kinds)
        with self.connection as db:
            return (
                db.execute(
                    """UPDATE jobs SET source_manifest=?,source_identity=CASE WHEN ?='' THEN source_identity ELSE ? END
                    WHERE id=? AND source_manifest IN ('',?) AND (?='' OR source_identity IN ('',?))""",
                    (value, identity, identity, job_id, value, identity, identity),
                ).rowcount
                == 1
            )

    def bind_album(self, job_id: int, digest: str, pieces: int) -> bool:
        # Across process restarts 'sending' becomes 'uncertain', never 'running'.
        # Before the first receipt, running means preflight or a confirmed rejection.
        with self.connection as db:
            return (
                db.execute(
                    """UPDATE jobs SET delivery_manifest=?,delivery_pieces=? WHERE id=? AND status='running' AND (
                (delivery_manifest=? AND delivery_pieces IN (0,?)) OR
                (progress=0 AND NOT EXISTS(SELECT 1 FROM deliveries WHERE job_id=jobs.id)))""",
                    (digest, pieces, job_id, digest, pieces),
                ).rowcount
                == 1
            )

    def delivery_confirmed(self, job_id: int) -> bool:
        # An alternative preparation or a shortened cache is not delivery evidence.
        return (
            self.connection.execute(
                """SELECT 1 FROM jobs WHERE id=? AND delivery_pieces>0 AND progress=delivery_pieces
            AND delivery_pieces=(SELECT count(*) FROM deliveries
                WHERE job_id=jobs.id AND piece>=0 AND piece<jobs.delivery_pieces)""",
                (job_id,),
            ).fetchone()
            is not None
        )

    def delivered_piece(self, job_id: int, piece: int, message_ids: list[int]) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT OR REPLACE INTO deliveries(job_id,piece,message_ids,created_at) VALUES (?,?,?,?)",
                (job_id, piece, "[]", time.time()),
            )
            self.connection.execute(
                "UPDATE jobs SET progress=?,status='running',updated_at=? WHERE id=?", (piece + 1, time.time(), job_id)
            )
            self._business_transition(job_id, "running")

    def get_job(self, job_id: int):
        return self.connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    def request_remaining(self, job_id: int, timeout: float) -> float:
        row = self.get_job(job_id)
        if row is None:
            return 0
        elapsed = row["active_elapsed"]
        if row["active_since"]:
            elapsed += max(0, time.time() - row["active_since"])
        return max(0, timeout - elapsed)

    def offer_retry(self, job_id: int) -> None:
        with self.connection:
            self.connection.execute("UPDATE jobs SET retryable=1 WHERE id=? AND status='failed'", (job_id,))

    def related_deliveries(self, job_id: int) -> list[Job]:
        """Delivery evidence for this message and its mirrored Business routes only."""
        row = self.get_job(job_id)
        if row is None:
            return []
        rows = self.connection.execute(
            """WITH candidates AS (
                SELECT p.* FROM jobs p WHERE p.business_id=? AND p.chat_id=? AND p.message_id=? AND p.mode=?
                UNION
                SELECT p.* FROM business_requests current
                JOIN business_requests related ON related.event_id=current.event_id
                JOIN jobs p ON p.business_request_id=related.id WHERE current.id=?
            ) SELECT * FROM candidates
            WHERE id!=? AND (status IN ('done','uncertain') OR progress>0)""",
            (row["business_id"], row["chat_id"], row["message_id"], row["mode"], row["business_request_id"], job_id),
        )
        return [self._job(other) for other in rows]

    def complete_job(self, job_id: int, *, publication_digest: str = "") -> None:
        """A confirmed delivery supersedes queued retries of the same message and media."""
        with self.connection:
            row = self.get_job(job_id)
            if row is None:
                return
            self._pause(job_id, time.time())
            self.connection.execute(
                """UPDATE jobs SET status='done',retryable=0,error_code=NULL,updated_at=?,
                publication_digest=CASE WHEN ?!='' THEN ? ELSE publication_digest END,
                url=CASE WHEN ?!='' THEN '' ELSE url END WHERE id=?""",
                (time.time(), publication_digest, publication_digest, publication_digest, job_id),
            )
            self._business_transition(job_id, "done")
            self.connection.execute(
                """UPDATE jobs SET status='cancelled',url=CASE WHEN progress=0 THEN '' ELSE url END,retryable=0,error_code='duplicate_delivered',updated_at=?
                WHERE id!=? AND cache_key=? AND chat_id=? AND message_id=? AND business_id=? AND mode=?
                AND (business_request_id=0 OR business_request_id=?)
                AND status IN ('queued','failed')""",
                (
                    time.time(),
                    job_id,
                    row["cache_key"],
                    row["chat_id"],
                    row["message_id"],
                    row["business_id"],
                    row["mode"],
                    row["business_request_id"],
                ),
            )

    def retry_job(self, job_id: int, attempt: int, capacity: int, *, user_capacity: int | None = None) -> bool:
        """Consume one failure's retry button atomically; keep delivery checkpoints."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.get_job(job_id)
            if not row or row["status"] != "failed" or not row["retryable"] or row["attempts"] != attempt:
                return False
            business = self.business_state(job_id)
            if business["business_request_id"] and business["winner"] not in (0, job_id):
                return False
            self._check_capacity(row["requester_id"], 1, capacity, user_capacity)
            self.connection.execute(
                "UPDATE jobs SET status='queued',retryable=0,error_code=NULL,available_at=0,active_elapsed=0,active_since=0,updated_at=?,requested_at=? WHERE id=?",
                (time.time(), time.time(), job_id),
            )
            self.connection.execute(
                "UPDATE business_requests SET notified=0 WHERE id=?", (business["business_request_id"],)
            )
        return True

    def user_counts(self, requester_id: int, chat_id: int) -> dict[str, int]:
        return {
            row[0]: row[1]
            for row in self.connection.execute(
                """SELECT CASE WHEN status='failed' AND progress>0 AND progress<delivery_pieces
                THEN 'partial' ELSE status END AS display_status, count(*) FROM jobs
                WHERE requester_id=? AND chat_id=? GROUP BY display_status""",
                (requester_id, chat_id),
            )
        }

    def get_cache_alias(self, key: str) -> tuple[str, str] | None:
        row = self.connection.execute(
            "SELECT cache_key,canonical_url FROM cache_aliases WHERE alias_key=?", (key,)
        ).fetchone()
        return (row[0], row[1]) if row else None

    def remember_cache_alias(
        self, alias: str, key: str, canonical_url: str, *, scope: CacheScope | None = None
    ) -> None:
        if alias == key:
            return
        with self.connection:
            track_cache(self.connection, scope, alias)
            track_cache(self.connection, scope, key)
            # Older manifests may have a live job or Telegram file IDs using the
            # original key. Their retention and delivery behavior remain intact.
            self.connection.execute(
                """INSERT OR IGNORE INTO cache_aliases
                SELECT ?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM cache WHERE key=?)
                AND NOT EXISTS (SELECT 1 FROM telegram_cache WHERE key=?)""",
                (alias, key, canonical_url, time.time(), alias, alias),
            )

    def canonical_cache_key(self, key: str) -> str:
        alias = self.get_cache_alias(key)
        return alias[0] if alias else key

    def get_cache(self, key: str) -> MediaBundle | None:
        key = self.canonical_cache_key(key)
        row = self.connection.execute(
            "SELECT bundle FROM cache WHERE key=? AND expires_at>?", (key, time.time())
        ).fetchone()
        if row is None:
            return None
        with self.connection:
            self.connection.execute("UPDATE cache SET accessed_at=? WHERE key=?", (time.time(), key))
        try:
            return MediaBundle.deserialize(row[0], self.data_root, cache_key=key)
        except (ValueError, KeyError, TypeError):
            self.delete_cache(key)
            return None

    def put_cache(self, key: str, bundle: MediaBundle, ttl: int, *, scope: CacheScope | None = None) -> None:
        key = self.canonical_cache_key(key)
        now = time.time()
        with self.connection:
            track_cache(self.connection, scope, key)
            self.connection.execute(
                """INSERT INTO cache(key,bundle,expires_at,accessed_at,saved_at) VALUES (?,?,?,?,?)
                ON CONFLICT(key) DO UPDATE SET bundle=excluded.bundle,accessed_at=excluded.accessed_at,
                expires_at=CASE WHEN cache.expires_at<=excluded.saved_at THEN excluded.expires_at
                ELSE min(cache.expires_at,excluded.expires_at) END,
                saved_at=CASE WHEN cache.expires_at<=excluded.saved_at THEN excluded.saved_at ELSE cache.saved_at END""",
                (key, bundle.serialize(self.data_root), now + min(ttl, 72 * 3600), now, now),
            )

    def delete_cache(self, key: str) -> None:
        key = self.canonical_cache_key(key)
        with self.connection:
            self.connection.execute("DELETE FROM cache WHERE key=?", (key,))
            # Telegram file IDs outlive the disk cache. Their manifest is separate;
            # evicting a large local file must not require downloading it again.

    def update_cache_bundle(self, key: str, bundle: MediaBundle) -> None:
        # A derived track must not renew even a cache that expired during extraction.
        key = self.canonical_cache_key(key)
        with self.connection:
            self.connection.execute(
                "UPDATE cache SET bundle=?,accessed_at=? WHERE key=?",
                (bundle.serialize(self.data_root), time.time(), key),
            )

    def _active_generation(self, key: str) -> str:
        row = self.connection.execute(
            """SELECT CASE WHEN json_valid(bundle) THEN json_extract(bundle,'$.directory') END
            FROM cache WHERE key=? AND expires_at>?""",
            (key, time.time()),
        ).fetchone()
        return row[0] if row and isinstance(row[0], str) else ""

    def remember_delivery(self, key: str, bundle: MediaBundle) -> None:
        key = self.canonical_cache_key(key)
        current = self._active_generation(key)
        if current and current != f"cache/{bundle.directory.name}":
            # A slower upload finished after the replacement generation was published.
            return
        with self.connection:
            self.connection.execute(
                "INSERT OR REPLACE INTO telegram_cache VALUES (?,?,?)",
                (key, bundle.serialize(self.data_root), time.time()),
            )

    def get_delivery_cache(self, bot_id: int, key: str, mode: str) -> MediaBundle | None:
        key = self.canonical_cache_key(key)
        row = self.connection.execute("SELECT bundle FROM telegram_cache WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        try:
            bundle = MediaBundle.deserialize(row[0], self.data_root, cache_key=key)
        except (ValueError, KeyError, TypeError):
            return None
        current = self._active_generation(key)
        if current and current != f"cache/{bundle.directory.name}":
            return None
        if (bundle.motion_pending and mode != "audio") or (bundle.slideshow_pending and mode == "video"):
            return None
        if mode != "audio" and bundle.motion_unverified and bundle.motion_retry_at <= time.time():
            return None
        items = tuple(part for asset in bundle.items(mode) for part in asset.parts)
        if not items or not all(
            self.file_id(bot_id, key, asset.filename, asset.kind, generation=bundle.directory.name) for asset in items
        ):
            return None
        with self.connection:
            self.connection.execute("UPDATE telegram_cache SET accessed_at=? WHERE key=?", (time.time(), key))
        return bundle

    def cache_candidates(self):
        return self.connection.execute("""SELECT key,bundle,expires_at FROM cache c
            WHERE key NOT IN (
                SELECT coalesce(a.cache_key, j.scoped) FROM (
                    SELECT scoped_key(chat_id,requester_id,business_id,cache_key) AS scoped
                    FROM jobs WHERE status IN ('running','ready','sending')
                ) j LEFT JOIN cache_aliases a ON a.alias_key=j.scoped
            )
            ORDER BY accessed_at""").fetchall()

    def cache_keys(self) -> set[Path]:
        paths = set()
        for row, key in self.connection.execute("SELECT bundle,key FROM cache"):
            try:
                paths.add(MediaBundle.deserialize(row, self.data_root, cache_key=key).directory)
            except (ValueError, TypeError, KeyError):
                continue
        return paths

    def file_id(self, bot_id: int, key: str, filename: str, kind: str, *, generation: str | None = None) -> str | None:
        key = self.canonical_cache_key(key)
        row = self.connection.execute(
            """SELECT file_id FROM telegram_files WHERE bot_id=? AND cache_key=? AND filename=? AND kind=?
            AND (? IS NULL OR generation=?)""",
            (bot_id, key, filename, kind, generation, f"cache/{generation}"),
        ).fetchone()
        return row[0] if row else None

    def save_file_id(
        self, bot_id: int, key: str, filename: str, kind: str, file_id: str, *, generation: str | None = None
    ) -> None:
        key = self.canonical_cache_key(key)
        active_generation = self._active_generation(key)
        if generation is not None:
            current = f"cache/{generation}"
            if active_generation and active_generation != current:
                return
        else:
            current = active_generation
            if not current:
                row = self.connection.execute(
                    """SELECT CASE WHEN json_valid(bundle) THEN json_extract(bundle,'$.directory') END
                    FROM telegram_cache WHERE key=? UNION ALL
                    SELECT CASE WHEN json_valid(bundle) THEN json_extract(bundle,'$.directory') END
                    FROM cache WHERE key=? LIMIT 1""",
                    (key, key),
                ).fetchone()
                current = row[0] if row and isinstance(row[0], str) else ""
        with self.connection:
            self.connection.execute(
                """INSERT OR REPLACE INTO telegram_files(bot_id,cache_key,filename,kind,file_id,generation)
                VALUES (?,?,?,?,?,?)""",
                (bot_id, key, filename, kind, file_id, current),
            )

    def forget_file_id(self, bot_id: int, key: str, filename: str, kind: str, *, generation: str | None = None) -> None:
        key = self.canonical_cache_key(key)
        with self.connection:
            self.connection.execute(
                """DELETE FROM telegram_files WHERE bot_id=? AND cache_key=? AND filename=? AND kind=?
                AND (? IS NULL OR generation=?)""",
                (bot_id, key, filename, kind, generation, f"cache/{generation}"),
            )

    def preferences(self, scope: str, subject: int) -> dict:
        if scope not in {"user", "group"}:
            raise ValueError("Invalid preference scope")
        row = self.connection.execute(
            "SELECT * FROM download_preferences WHERE scope=? AND subject=?", (scope, subject)
        ).fetchone()
        values = {"mode": "slideshow", "photo_seconds": 3, "live_limit": 0, "senders": "all"}
        if row:
            values.update({key: row[key] for key in values})
        if scope == "group":
            values["mode"] = self.group_photo_mode(subject)
        else:
            values.pop("senders")
        return values

    def set_preference(self, scope: str, subject: int, name: str, value) -> None:
        allowed = {
            "mode": {"photos", "slideshow"},
            "photo_seconds": {2, 3, 5, 10},
            "live_limit": {0, 5, 10},
            "senders": {"all", "admins", "selected"} if scope == "group" else set(),
        }
        if scope not in {"user", "group"} or name not in allowed or value not in allowed[name]:
            raise ValueError("Invalid preference")
        if scope == "group" and name == "mode":
            self.set_group_photo_mode(subject, value)
            return
        with self.connection:
            self.connection.execute(
                "INSERT OR IGNORE INTO download_preferences(scope,subject) VALUES (?,?)", (scope, subject)
            )
            self.connection.execute(
                f"UPDATE download_preferences SET {name}=? WHERE scope=? AND subject=?", (value, scope, subject)
            )

    def allow_sender(self, group_id: int, user_id: int, enabled: bool) -> None:
        with self.connection:
            if enabled:
                self.connection.execute("INSERT OR IGNORE INTO sender_allowlist VALUES (?,?)", (group_id, user_id))
            else:
                self.connection.execute(
                    "DELETE FROM sender_allowlist WHERE group_id=? AND user_id=?", (group_id, user_id)
                )

    def sender_allowed(self, group_id: int, user_id: int) -> bool:
        return (
            self.connection.execute(
                "SELECT 1 FROM sender_allowlist WHERE group_id=? AND user_id=?", (group_id, user_id)
            ).fetchone()
            is not None
        )

    def only_sender(self, group_id: int, user_id: int) -> None:
        with self.connection:
            self.connection.execute("DELETE FROM sender_allowlist WHERE group_id=?", (group_id,))
            self.connection.execute("INSERT INTO sender_allowlist VALUES (?,?)", (group_id, user_id))
            self.connection.execute(
                "INSERT OR IGNORE INTO download_preferences(scope,subject) VALUES ('group',?)", (group_id,)
            )
            self.connection.execute(
                "UPDATE download_preferences SET senders='selected' WHERE scope='group' AND subject=?", (group_id,)
            )

    def group_enabled(self, chat_id: int, defaults: frozenset[int]) -> bool:
        row = self.connection.execute("SELECT enabled FROM groups WHERE chat_id=?", (chat_id,)).fetchone()
        return bool(row[0]) if row else chat_id in defaults

    def set_group(self, chat_id: int, enabled: bool) -> None:
        with self.connection:
            self.connection.execute(
                """INSERT INTO groups(chat_id,enabled) VALUES (?,?)
                ON CONFLICT(chat_id) DO UPDATE SET enabled=excluded.enabled""",
                (chat_id, int(enabled)),
            )

    def group_photo_mode(self, chat_id: int) -> str:
        row = self.connection.execute("SELECT photo_mode FROM groups WHERE chat_id=?", (chat_id,)).fetchone()
        return row[0] if row else "slideshow"

    def set_group_photo_mode(self, chat_id: int, mode: str) -> None:
        if mode not in {"photos", "slideshow"}:
            raise ValueError("Invalid group photo mode")
        with self.connection:
            self.connection.execute(
                """INSERT INTO groups(chat_id,enabled,photo_mode) VALUES (?,0,?)
                ON CONFLICT(chat_id) DO UPDATE SET photo_mode=excluded.photo_mode""",
                (chat_id, mode),
            )

    def save_connection(self, identifier: str, owner_id: int, enabled: bool, can_reply: bool) -> None:
        from core.private_vault_scope import approval_key

        with self.connection:
            old = self.connection_info(identifier)
            self.connection.execute("DELETE FROM state WHERE key=?", (approval_key(owner_id),))
            if old is not None and old["owner_id"] != owner_id:
                self.connection.execute("DELETE FROM state WHERE key=?", (approval_key(old["owner_id"]),))
                self.connection.execute("DELETE FROM business_chats WHERE connection_id=?", (identifier,))
            self.connection.execute(
                "INSERT OR REPLACE INTO connections VALUES (?,?,?,?)", (identifier, owner_id, enabled, can_reply)
            )

    def discover_connection(self, identifier: str, owner: int, enabled: bool, can_reply: bool):
        """An API lookup fills an unknown ID; Telegram updates always take precedence."""
        with self.connection:
            result = self.connection.execute(
                "INSERT INTO connections VALUES (?,?,?,?) ON CONFLICT(id) DO NOTHING",
                (identifier, owner, enabled, can_reply),
            )
            return self.connection_info(identifier), bool(result.rowcount)

    def other_enabled_connections(self, owner_id: int, identifier: str) -> tuple[str, ...]:
        return tuple(
            row[0]
            for row in self.connection.execute(
                "SELECT id FROM connections WHERE owner_id=? AND id!=? AND enabled=1 ORDER BY id",
                (owner_id, identifier),
            )
        )

    def has_other_enabled_connection(self, owner_id: int, identifier: str) -> bool:
        return (
            self.connection.execute(
                "SELECT 1 FROM connections WHERE owner_id=? AND id!=? AND enabled=1 LIMIT 1",
                (owner_id, identifier),
            ).fetchone()
            is not None
        )

    def connection_info(self, identifier: str):
        return self.connection.execute("SELECT * FROM connections WHERE id=?", (identifier,)).fetchone()

    def touch_business_chat(self, identifier: str, chat_id: int, timestamp: float) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT INTO business_chats VALUES (?,?,?) ON CONFLICT(connection_id,chat_id) DO UPDATE SET incoming_at=max(incoming_at,excluded.incoming_at)",
                (identifier, chat_id, timestamp),
            )

    def business_can_send(self, identifier: str, chat_id: int) -> bool:
        return (
            self.connection.execute(
                """SELECT 1 FROM connections c JOIN business_chats b ON c.id=b.connection_id
            WHERE c.id=? AND b.chat_id=? AND c.enabled=1 AND c.can_reply=1 AND b.incoming_at>?""",
                (identifier, chat_id, time.time() - 86400),
            ).fetchone()
            is not None
        )

    def prune_jobs(self, retention_days: int) -> None:
        cutoff = time.time() - retention_days * 86400
        with self.connection:
            self._prune_replies(time.time())
            self.connection.execute(
                "DELETE FROM deliveries WHERE job_id IN (SELECT id FROM jobs WHERE updated_at<? AND status IN ('done','failed','uncertain','cancelled'))",
                (cutoff,),
            )
            self.connection.execute(
                "DELETE FROM jobs WHERE updated_at<? AND status IN ('done','failed','uncertain','cancelled')", (cutoff,)
            )
            self.connection.execute("DELETE FROM business_chats WHERE incoming_at<?", (cutoff,))
            self.connection.execute(
                """DELETE FROM telegram_cache WHERE accessed_at<? AND key NOT IN (
                    SELECT coalesce(a.cache_key, j.scoped) FROM (
                        SELECT scoped_key(chat_id,requester_id,business_id,cache_key) AS scoped
                        FROM jobs WHERE status IN ('queued','running','ready','sending')
                    ) j LEFT JOIN cache_aliases a ON a.alias_key=j.scoped
                )""",
                (time.time() - 30 * 86400,),
            )
            self.connection.execute(
                """DELETE FROM telegram_files WHERE cache_key NOT IN
                (SELECT key FROM cache UNION SELECT key FROM telegram_cache)"""
            )
            self.connection.execute(
                """WITH evidence AS (
                    SELECT chat_id,requester_id,business_id,cache_key FROM jobs
                    WHERE status IN ('queued','running','ready','sending','done','uncertain') OR progress>0
                ) DELETE FROM cache_aliases WHERE resolved_at<? AND alias_key NOT IN (
                    SELECT scoped_key(chat_id,requester_id,business_id,cache_key) FROM evidence
                    UNION ALL SELECT previous_scoped_key(chat_id,requester_id,business_id,cache_key) FROM evidence
                    UNION ALL SELECT cache_key FROM evidence
                )""",
                (time.time() - 30 * 86400,),
            )
            prune_tags(self.connection)
            self._business_prune()
