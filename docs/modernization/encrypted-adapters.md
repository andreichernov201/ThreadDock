# Encrypted storage adapter and opt-in read-only health probe

The optional SQLCipher driver is installed via the existing crypto-lab group on
Linux/Python 3.13. Only the health CLI can select the file-backed provider.
The bot, downloader, and default container healthcheck still use standard SQLite.
The new encrypted path requires an explicit SqlCipher instance and a populated,
previously migrated database in a private directory. It does not provision a file,
upgrade plaintext, guess keys or retry as SQLite. The key format is identical to
the signed offline drill. The same instance can be injected into health.inspect
for read-only probes. Do not log key material or use a user PIN as this key.

The archive adapter implements StreamingBlobStore only. Preserve the existing v1
domain separator until a separately reviewed format upgrade. BlobRef, revision
and key version must come from trusted owner-scoped metadata. A successful range
read only authenticates the header and accessed blocks, not the entire object.

## Health CLI

For an already migrated **working copy** of a synthetic fixture, explicitly pin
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
discovery or fallback versions. Mount only the selected database key, not
attachment, signing or backup keys. Keep key material out of argv and the
environment. The operator must also prevent mount aliases into the data tree.

Without storage options the existing SQLite probe is unchanged. Key options
without SQLCipher mode, absent native bindings, invalid or missing key files,
wrong keys and plaintext input in SQLCipher mode all fail closed (exit 1;
`--metrics` prints only `threaddock_ready 0` for these failures). A version
selects a trusted file; this does not authenticate the generation of a volume.

Run against synthetic data, with FFmpeg and its WebP encoder available:

    uv run --locked --python 3.13 --group crypto-lab python -m unittest -v prototypes.crypto_lab.test_crypto tests.test_storage_keys tests.test_health_metrics tests.test_architecture tests.test_database tests.test_blob_store

The signed restore test verifies the quiescent snapshot, then opens a separate
working copy via Database, verifies one attachment range and preserves the
uncertain delivery state. Other tests cover FTS isolation, data and WAL markers,
read-only health, and missing, empty, unrelated, plaintext and wrong-key inputs.
The tests neither start Telegram nor use an existing volume.

## Release gate: NO-GO

Do not expose the adapters as a production switch yet. Require an external,
authenticated storage-mode and generation policy, key version metadata and
recovery, successful non-destructive rotation, and actual encrypted builds.
Wire the driver into remaining processes, including ingestion exception handling,
backup, restore and maintenance. Switch permanent-file consumers
off local plaintext paths, including pending promotions, previews and exports;
check encrypted temporary storage and crash cleanup. Verify the complete volume
under load and independently rehearse rollback before any live migration.
