"""Linux only. Run each mode in a fresh process. Synthetic, warm-cache, no external paths."""

import argparse
import resource
import secrets
import statistics
import tempfile
import time
from pathlib import Path

from archive.blobs import BLOCK_BYTES, BlobRef, LocalBlobStore

from .blobs import EncryptedBlobs


def measure(encrypted: bool):
    block = secrets.token_bytes(BLOCK_BYTES)
    writes, reads = [], []
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        store = EncryptedBlobs(root, 1, secrets.token_bytes(32)) if encrypted else LocalBlobStore(root)
        for n in range(5):
            ref = BlobRef(10, f"{n:032x}", BLOCK_BYTES * 256)
            started = time.perf_counter()
            store.write_stream(ref, (block for _ in range(256)))
            written = time.perf_counter()
            if sum(len(chunk) for chunk in store.read_range(ref)) != ref.size:
                raise ValueError("Incomplete read")
            reads.append(time.perf_counter() - written)
            writes.append(written - started)
            (root / ref.relative).unlink()
        print(
            "median write/read ms and peak RSS KiB",
            round(statistics.median(writes) * 1000, 2),
            round(statistics.median(reads) * 1000, 2),
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--encrypted", action="store_true")
    measure(parser.parse_args().encrypted)
