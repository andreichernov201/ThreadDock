# Encrypted storage adapter: synthetic integration only

The optional SQLCipher driver is installed via the existing crypto-lab group on
Linux/Python 3.13. No environment flag, production key loader, deployment or
automatic migration is supplied. Existing entry points still select standard SQLite.
The new encrypted path requires an explicit SqlCipher instance and a populated,
previously migrated database in a private directory. It does not provision a file,
upgrade plaintext, guess keys or retry as SQLite. The key format is identical to
the signed offline drill. The same instance can be injected into health.inspect
for read-only probes. Do not log key material or use a user PIN as this key.

The archive adapter implements StreamingBlobStore only. Preserve the existing v1
domain separator until a separately reviewed format upgrade. BlobRef, revision
and key version must come from trusted owner-scoped metadata. A successful range
read only authenticates the header and accessed blocks, not the entire object.

Run against synthetic data, with FFmpeg and its WebP encoder available:

    uv run --locked --python 3.13 --group crypto-lab python -m unittest -v prototypes.crypto_lab.test_crypto tests.test_architecture tests.test_database tests.test_blob_store

The signed restore test verifies the quiescent snapshot, then opens a separate
working copy via Database, verifies one attachment range and preserves the
uncertain delivery state. Other tests cover FTS isolation, data and WAL markers,
read-only health, and missing, empty, unrelated, plaintext and wrong-key inputs.
The tests neither start Telegram nor use an existing volume.

## Release gate: NO-GO

Do not expose the adapters as a production switch yet. Require an external,
authenticated storage-mode and generation policy, key version metadata and
recovery, successful non-destructive rotation, and actual encrypted builds.
Wire the driver into every process, including ingestion exception handling,
health CLI, backup, restore and maintenance. Switch permanent-file consumers
off local plaintext paths, including pending promotions, previews and exports;
check encrypted temporary storage and crash cleanup. Verify the complete volume
under load and independently rehearse rollback before any live migration.
