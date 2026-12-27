"""GitHub-hosted CI fixture only. Evaluate an offline selection, never mount, restore or route a service."""

import hashlib
import json
import os
import re
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

SHA = re.compile("[0-9a-f]{64}")


def require(ok) -> None:
    if not ok:
        raise ValueError("Synthetic rollback evidence incomplete")


@dataclass(frozen=True)
class Pins:
    previous: str
    selected: str

    def __post_init__(self):
        require(SHA.fullmatch(self.previous) and SHA.fullmatch(self.selected) and self.previous != self.selected)

    def rollback_target(self, observed: "Pins", writer_fence: str) -> str | None:
        # Only the host controller can establish that no writer has been admitted.
        # Unchanged bytes alone are insufficient, e.g. after a whole-tree rewind.
        if writer_fence != "closed" or self != observed:
            return None
        return self.previous


def observe(root: Path, generation: int, *, expect_delta: bool) -> str:
    """Check both stopped trees under read-only mounts, including generation binding and the actual queue."""
    import sqlcipher3

    from archive.blobs import BLOCK_BYTES, BlobRef
    from archive.categories import RETAINED_MESSAGE
    from archive.encrypted_blobs import EncryptedBlobs
    from scripts import protected_backup as vault
    from storage.keys import CoreKeys, FileKeyProvider

    tree = root / "attempt" / "candidate"
    before, after = {}, {}
    files = vault._inventory(tree, working_metadata=before)
    require(len(files) == 2 and vault.DATABASE in files)
    database_version, attachment_version = {16: (4, 2), 17: (5, 3)}[generation]
    keys = CoreKeys.load(
        FileKeyProvider(root / "pins", tree),
        database_version=database_version,
        attachment_version=attachment_version,
        expected_generation=generation,
    )
    # The canonical inventory rejected all sidecars first. Do not initialize a
    # writable WAL index, recover jobs or run application migrations to observe.
    uri = (tree / vault.DATABASE).as_uri() + "?mode=ro&immutable=1"
    with closing(sqlcipher3.connect(uri, uri=True)) as db:
        db.set_key(keys.cipher.key.hex())
        db.execute("PRAGMA cipher_log_level=NONE")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA query_only=ON")
        require(db.execute("PRAGMA cipher_version").fetchone()[0])
        keys.verify(db)
        require(not db.execute("PRAGMA cipher_integrity_check").fetchone())
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)])
        require(not db.execute("PRAGMA foreign_key_check").fetchone())
        require(
            db.execute("SELECT owner_id FROM archive_owners WHERE enabled=1 ORDER BY owner_id").fetchall()
            == [(10,), (20,)]
        )
        require(db.execute("SELECT count(*) FROM archive_versions").fetchone() == (6,))
        require(db.execute("SELECT count(*) FROM archive_search").fetchone() == (6,))
        for owner in (10, 20):
            for label in ("original", "edited", "hidden"):
                query = f"synthetic{label}{owner}"
                rows = db.execute(
                    f"""SELECT s.owner_id, v.body, m.body, {RETAINED_MESSAGE}
                        FROM archive_search s
                        JOIN archive_versions v ON v.id=s.rowid AND v.owner_id=s.owner_id AND v.message_id=s.message_id
                        JOIN archive_messages m ON m.id=v.message_id AND m.owner_id=v.owner_id
                        WHERE archive_search MATCH ?""",
                    (query,),
                ).fetchall()
                visible = label != "hidden"
                current = f"syntheticedited{owner}" if visible else query
                require(rows == [(owner, query, current, int(visible))])
        media = db.execute(
            """SELECT a.owner_id,a.id,a.size,a.local_path,a.status,m.body
               FROM archive_media a JOIN archive_messages m ON m.id=a.message_id AND m.owner_id=a.owner_id"""
        ).fetchall()
        require(len(media) == 1)
        owner, identifier, size, relative, status, body = media[0]
        ref = BlobRef(owner, identifier, size)
        require(owner == 10 and relative == ref.relative and status == "ready" and body == "syntheticedited10")
        name = "archive/" + ref.relative
        require(set(files) == {vault.DATABASE, name})
        require(set(before) == {".", vault.DATABASE, "archive", "archive/blobs", "archive/blobs/10", name})
        store = EncryptedBlobs(tree / "archive", keys.attachment_version, keys.attachment_key)
        expected = b"R" * BLOCK_BYTES + b"\x00synthetic tail"
        require(size == len(expected) and files[name][0] == store.stored_size(size))
        require(store.verify_existing(db) == 1 and b"".join(store.read_range(ref)) == expected)
        require(not db.execute("SELECT 1 FROM archive_media_cache").fetchone())
        original = "sha256:" + hashlib.sha256(b"job").hexdigest()
        jobs = [(original, "uncertain")]
        if expect_delta:
            jobs.append(("sha256:" + hashlib.sha256(b"synthetic-after-cutover").hexdigest(), "queued"))
        require(db.execute("SELECT request_key,status FROM jobs ORDER BY id").fetchall() == jobs)
        receipts = db.execute(
            "SELECT j.request_key,d.piece,j.progress,d.message_ids FROM deliveries d JOIN jobs j ON j.id=d.job_id"
        ).fetchall()
        require(len(receipts) == 1 and receipts[0][:3] == (original, 0, 1) and json.loads(receipts[0][3]) == [])
    require(files == vault._inventory(tree, working_metadata=after) and before == after)
    return vault.fingerprint(files)


def rehearse(phase: str, writer_fence: str, pins: Pins) -> dict:
    require(phase in ("before", "fenced", "after"))
    require(writer_fence == ("closed" if phase == "before" else "issued"))
    observed = Pins(
        observe(Path("/previous"), 16, expect_delta=False),
        observe(Path("/selected"), 17, expect_delta=phase == "after"),
    )
    require(observed.previous == pins.previous)
    changed = observed.selected != pins.selected
    require(changed == (phase == "after"))
    choice = pins.rollback_target(observed, writer_fence)
    require(choice == (pins.previous if phase == "before" else None))
    return {
        "synthetic_only": True,
        "phase": phase,
        "prior_preserved": True,
        "delta_confirmed": changed,
        "verified_versions_per_tree": 6,
        "verified_attachment_blocks_per_tree": 2,
        "result": "eligible_before_write" if choice else "refused",
    }


if __name__ == "__main__":
    require(len(sys.argv) == 5 and os.geteuid() == 10001)
    print(json.dumps(rehearse(sys.argv[1], sys.argv[2], Pins(*sys.argv[3:])), sort_keys=True))
