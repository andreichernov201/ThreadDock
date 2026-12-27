# Opt-in encrypted Core storage and read-only health probe

SQLCipher and cryptography are locked in the crypto-lab group for Linux
CPython 3.13 and 3.15. The isolated Core target includes these bindings and
checks SQLCipher plus FTS5 at build time. There is no automatic conversion:
without storage options the bot, downloader, and healthcheck still use SQLite.
The new encrypted path requires an explicit SqlCipher instance and a populated,
previously migrated database in a private directory. It does not provision a file,
upgrade plaintext, guess keys or retry as SQLite. The key format is identical to
the signed offline drill. The same instance can be injected into health.inspect
for read-only probes. Do not log key material or use a user PIN as this key.

The archive adapter implements ProtectedBlobStore. Preserve the existing v1
domain separator until a separately reviewed format upgrade. BlobRef, revision
and key version must come from trusted owner-scoped metadata. A successful range
read only authenticates the header and accessed blocks, not the entire object.

## Isolated Core candidate (not a deployment recipe)

For a **previously migrated, independently verified working copy only**, the
trusted launcher must set all of the following. Do not mount a signed snapshot
as the writable working copy. These examples are identifiers, not credentials.

| Setting | Example | Meaning |
|---|---|---|
| `MEDIA_MODE` | `isolated` | No local downloader tools in Core |
| `STORAGE_MODE` | `sqlcipher` | Require the encrypted database and attachment adapter together |
| `STORAGE_EXPECTED_GENERATION` | `11` | Independent, accepted storage generation, not a backup sequence |
| `STORAGE_KEY_DIRECTORY` | `/run/core-keys` | Read-only private directory containing only the two pinned Core key files |
| `DATABASE_KEY_VERSION` | `7` | `database-v7.key` |
| `ATTACHMENT_KEY_VERSION` | `2` | `attachments-v2.key` |
| `STORAGE_MEDIA_SCRATCH` | `/run/core-media` | Dedicated private tmpfs for work, cache and transient archive material |

Use distinct random 32-byte keys. The provider also recognizes `backup-vN.key`
for a separate symmetric backup role; Core never requests it. It is not an age
identity, recipient, or signing key. Never mount those credentials in Core.
The trusted launcher must pin a positive decimal generation below 2^63 from
an independent acceptance record, never from the volume or candidate backup.
Keep that record outside both the rollback set and the writer's authority.
Key versions are positive decimals below 2^32. No signs or leading zeroes.

Offline preparation alone writes `state.encrypted_storage_binding_v2` as
`generation:tag`. The HMAC binds the generation, both key versions and the
database key under the distinct attachment key. Startup, the writer before
schema setup, and Core health reject missing, v1, stale, future or relabeled
bindings. No automatic enrollment, counter advancement or fallback is provided.
The storage generation may span multiple separately numbered backup receipts.

**A pin does not detect rewind within one generation.** After a restore, keep
intake and delivery stopped until an independent durable record reconciles
messages, deletes, opt-outs, jobs and delivery acknowledgments since the copy.
Never retry uncertain sends automatically. With missing evidence keep the copy
offline: advancing the expected generation is not a substitute for recovery.

A verified snapshot is not a fresh authorization decision. Keep web access
closed too: invalidate restored sessions and export grants, reconcile PIN
changes, revoked devices, expired requests and owner permissions against
independent evidence before accepting requests. These are recovery steps,
not automatic effects of `verify` or `prepare`. Neither command activates a
volume. User PIN verifiers, short-lived session tokens and Telegram or
worker credentials are not storage keys. Do not copy them into the storage
provider or use them to derive a database, attachment or backup key.

Use a private 0700 mount owned by Core with nosuid, nodev, noexec and noswap.
Provision enough free space for the scratch reserve plus `2 * MAX_DOWNLOAD_MB`
before startup, plus concurrency, cache and archive headroom. An explicit
`MEDIA_SCRATCH_MIN_FREE_MB` applies only to protected scratch and does not
lower `MIN_FREE_DISK_MB` for persisted archive data. The downloader
serializes cache paths relative to this same root. Reconcile nonempty legacy
`work`, `cache`, `archive/exports` and `archive/uploads` under `DATA_DIR`
offline. Protected startup refuses them without deleting their contents.
This does not prohibit the encrypted, receipt-backed `archive/cache`.

`python main.py --check --no-token` checks the mode, scratch, existing
`threaddock.sqlite3`, binding, FTS and referenced attachment headers without
starting Telegram. This is not a full data integrity or restore drill.
`main.py` and `download.py` repeat the binding check on the writer before
schema setup. A SQLCipher ingestion error suspends intake like a SQLite error.

## Health CLI

With the encrypted Core configuration, `health.py` uses that same key pair,
checks its binding, and refuses overrides. It probes database readiness,
not the scratch mount or every attachment. Without the Core configuration,
for an already migrated **working copy** of a synthetic fixture, explicitly pin
the mode and one version from a trusted launcher. Example argument shape:

    python health.py --storage-mode sqlcipher --key-directory /run/threaddock-health --key-version 3 --metrics

This probes `DATA_DIR/threaddock.sqlite3`, not a sealed snapshot. SQLite opens
in read-only, query-only mode and observes committed WAL data. Normal WAL/SHM
sidecars may still be needed. Do not use a signed restore directory in place
of a working copy. A stale heartbeat fails readiness even with the right key.

The Linux provider opens exactly `database-v3.key` for this example. Supply
32 raw bytes (not hex, no newline) in a 0400 or 0600 regular file, in a 0500
or 0700 directory outside the data tree. Use an absolute, symlink-free path.
Directories and file must be owned by root or the effective user. No shared
writable ancestors except trusted sticky directories. No hard links, key
discovery or fallback versions. The standalone probe requires a directory
with only the selected database key. Extra keys, other versions and unrelated
files fail readiness. Keep key material out of argv and the
environment. The operator must also prevent mount aliases into the data tree.

Without storage options the existing SQLite probe is unchanged. Key options
without SQLCipher mode, absent native bindings, invalid or missing key files,
wrong keys and plaintext input in SQLCipher mode all fail closed (exit 1;
`--metrics` prints only `threaddock_ready 0` for these failures). A version
selects a trusted file; this does not authenticate the generation of a volume.

Prepare [the Vault client and age](crypto-lab.md#как-воспроизвести) first. Run the synthetic tests with FFmpeg and its WebP encoder available.

    uv run --locked --python 3.13 --group crypto-lab python -m unittest -v prototypes.crypto_lab.test_crypto tests.test_storage_keys tests.test_health_metrics tests.test_architecture tests.test_database tests.test_blob_store

The signed restore test verifies the quiescent snapshot, then opens a separate
working copy via Database, verifies one attachment range and preserves the
uncertain delivery state. Other tests cover FTS isolation, data and WAL markers,
read-only health, and missing, empty, unrelated, plaintext and wrong-key inputs.
The tests neither start Telegram nor use an existing volume.

## Release gate: NO-GO

Do not enable on production. Require trusted mode and generation policy,
independent key recovery, full migration and rollback drills, signed image
verification, and encrypted backup/restore and maintenance compatibility.
Test all archive consumers, scratch capacity, crash cleanup, worker isolation
and complete-volume recovery under load. The positive synthetic runtime test
uses actual tmpfs with a simulated dedicated-mount gate and mocked Telegram;
it does not certify kernel mount options or live delivery.
