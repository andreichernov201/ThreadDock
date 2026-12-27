"""Authenticated owner-scoped commitment to the legacy transfer source."""

import hmac
import json
import shutil
import stat
from pathlib import Path

from archive.blobs import BlobRef
from archive.categories import RETAINED_MESSAGE
from archive.private_vault_enrollment import VaultAccessDenied

# These queries cover the legacy projection, its settings, retained references,
# aliases, publication eligibility and numeric source statistics. All are scoped.
_OWNED = (
    ("archive_owners", "owner_id"),
    ("archive_chats", "id"),
    ("archive_messages", "id"),
    ("archive_versions", "id"),
    ("archive_events", "id"),
    ("archive_media", "id"),
    ("archive_media_removals", "token"),
    ("archive_tasks", "id"),
    ("archive_vault_topic_attempts", "chat_id,vault_id"),
    ("archive_vault_copies", "chat_id,telegram_id"),
    ("archive_connection_details", "connection_id"),
    ("archive_current_connections", "owner_id"),
    ("connections", "id"),
    ("archive_chat_aliases", "old_id"),
    ("archive_message_aliases", "old_id"),
    ("archive_statistics_resets", "owner_id"),
    ("archive_stat_messages", "id"),
    ("archive_stat_events", "rowid"),
)
_JOINED = (
    (
        "cache",
        """SELECT p.* FROM archive_media_cache p JOIN archive_media a ON a.id=p.media_id
                 WHERE a.owner_id=?1 ORDER BY p.media_id""",
    ),
    (
        "stat-media",
        """SELECT a.* FROM archive_stat_media a
                      JOIN archive_stat_messages m ON m.id=a.message_id
                      WHERE m.owner_id=?1 ORDER BY a.message_id,a.kind""",
    ),
    (
        "author-policy",
        """SELECT sender_id,created_at FROM archive_author_optouts
        WHERE sender_id=?1 OR sender_id IN (SELECT sender_id FROM archive_messages WHERE owner_id=?1)
           OR sender_id IN (SELECT telegram_id FROM archive_chats WHERE owner_id=?1)
        ORDER BY sender_id""",
    ),
    (
        "cross-chat-alias",
        """SELECT a.old_id,a.owner_id,a.chat_id FROM archive_chat_aliases a JOIN archive_chats c
                            ON c.id=a.chat_id WHERE c.owner_id=?1 AND a.owner_id!=?1 ORDER BY a.old_id""",
    ),
    (
        "cross-message-alias",
        """SELECT a.old_id,a.owner_id,a.message_id FROM archive_message_aliases a
                        JOIN archive_messages m ON m.id=a.message_id
                        WHERE m.owner_id=?1 AND a.owner_id!=?1 ORDER BY a.old_id""",
    ),
)
_MAX_ROWS = 200_000
_MAX_METADATA = 96 * 1024**2


def _bytes(value):
    if isinstance(value, bytes):
        return {"blob": value.hex()}
    raise ValueError("Invalid source field")


def source_snapshot(db, blobs, owner: int, key: bytes) -> str:
    """Hash exact committed row values and authenticated blob identities, never a count/max surrogate."""
    if not db.in_transaction:
        raise VaultAccessDenied("A stable source transaction is required")
    mac = hmac.new(key, b"ThreadDock/history-source/v1\0", "sha256")
    rows = width = 0

    def append(value):
        nonlocal width, rows
        body = json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False, default=_bytes).encode()
        width += len(body)
        rows += 1
        if width > _MAX_METADATA or rows > _MAX_ROWS:
            raise VaultAccessDenied("Source snapshot exceeds the transfer budget")
        mac.update(len(body).to_bytes(8, "big"))
        mac.update(body)

    append(owner)
    for table, order in _OWNED:
        append(table)
        for row in db.execute(f"SELECT * FROM {table} WHERE owner_id=? ORDER BY {order}", (owner,)):
            append(tuple(row))
    for label, query in _JOINED:
        append(label)
        for row in db.execute(query, (owner,)):
            append(tuple(row))
    # The migration authenticates the ciphertext header/blocks while copying.
    # Pin file system identity and ctime as well so replacing or rewriting a
    # referenced encrypted blob during staging cannot retain the same proof.
    append("stored-attachments")
    for identifier, size, relative in db.execute(
        f"""SELECT a.id,a.size,a.local_path FROM archive_media a
            JOIN archive_messages m ON m.id=a.message_id AND m.owner_id=a.owner_id
            WHERE a.owner_id=? AND a.local_path IS NOT NULL AND {RETAINED_MESSAGE} ORDER BY a.id""",
        (owner,),
    ):
        ref = BlobRef(owner, identifier, size)
        if relative != ref.relative:
            raise VaultAccessDenied("Unexpected source attachment")
        info = blobs.encrypted_path(ref).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise VaultAccessDenied("Unexpected source attachment")
        append((identifier, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return mac.hexdigest()


class TransferBudget:
    """A pinned source read must not hold an unbounded live WAL."""

    DISK_RESERVE = 512 * 1024**2
    MAX_WAL_BYTES = 64 * 1024**2
    MAX_WAL_GROWTH = 32 * 1024**2

    def __init__(self, db):
        main = next(row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main")
        self.path = Path(main)
        if not self.path.is_absolute() or self.path.resolve() != self.path:
            raise VaultAccessDenied("Unexpected protected source path")
        self.wal = self.path.with_name(self.path.name + "-wal")
        self.initial = self._size()
        self.pressure = False
        self.check()

    def _size(self):
        try:
            info = self.wal.lstat()
        except FileNotFoundError:
            return 0
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise VaultAccessDenied("Unexpected source WAL")
        return info.st_size

    def check(self):
        size = self._size()
        if (
            size > self.MAX_WAL_BYTES
            or size - self.initial > self.MAX_WAL_GROWTH
            or shutil.disk_usage(self.path.parent).free < self.DISK_RESERVE
        ):
            self.pressure = True
            raise VaultAccessDenied("History transfer paused for storage pressure")
