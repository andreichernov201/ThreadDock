"""Extract the pinned Linux Deno executable from a verified offline OCI directory."""

import hashlib
import io
import json
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
from pathlib import Path

MAX_JSON = 1024**2
MAX_LAYER = 128 * 1024**2
MAX_BINARY = 256 * 1024**2
INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"
LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"


def verified_blob(root, digest, maximum, size=None):
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("Invalid OCI digest")
    path = root / "blobs" / "sha256" / digest[7:]
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as blob:
        info = os.fstat(blob.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= maximum:
            raise ValueError("Invalid OCI blob size")
        if size is not None and (type(size) is not int or size != info.st_size):
            raise ValueError("OCI descriptor size mismatch")
        payload = blob.read(maximum + 1)
    if len(payload) != info.st_size or hashlib.sha256(payload).hexdigest() != digest[7:]:
        raise ValueError("OCI digest mismatch")
    return payload


def descriptor_blob(root, descriptor, media_type, maximum):
    if descriptor.get("mediaType") != media_type or type(descriptor.get("size")) is not int:
        raise ValueError("Invalid OCI descriptor")
    return verified_blob(root, descriptor["digest"], maximum, descriptor["size"])


def extract_deno(root: Path, digest: str, destination: Path):
    # The signed release pins the original image index, not the rewritten index.json
    # of an OCI export. Only the digest chain from Dockerfile is trusted.
    index = json.loads(verified_blob(root, digest, MAX_JSON))
    if index.get("schemaVersion") != 2 or index.get("mediaType") != INDEX:
        raise ValueError("Expected an OCI image index")
    platform = [
        descriptor
        for descriptor in index["manifests"]
        if descriptor.get("platform", {}).get("os") == "linux"
        and descriptor.get("platform", {}).get("architecture") == "amd64"
    ]
    if len(platform) != 1:
        raise ValueError("Expected one Linux amd64 image")
    manifest = json.loads(descriptor_blob(root, platform[0], MANIFEST, MAX_JSON))
    if manifest.get("schemaVersion") != 2 or manifest.get("mediaType") != MANIFEST:
        raise ValueError("Expected an OCI image manifest")
    config = json.loads(descriptor_blob(root, manifest["config"], CONFIG, MAX_JSON))
    if config.get("os") != "linux" or config.get("architecture") != "amd64":
        raise ValueError("OCI image platform mismatch")
    layers = manifest["layers"]
    if len(layers) != 1:
        raise ValueError("Expected the single-file Deno image")
    layer = descriptor_blob(root, layers[0], LAYER, MAX_LAYER)

    # denoland/deno:bin contains exactly /deno in one layer. Do not unpack paths,
    # directories, links, or any other file, even inside a digest-verified blob.
    pending = None
    try:
        with tarfile.open(fileobj=io.BytesIO(layer), mode="r:gz") as archive:
            member = archive.next()
            if (
                member is None
                or member.name not in ("deno", "./deno")
                or not member.isfile()
                or member.issparse()
                or not 0 < member.size <= MAX_BINARY
            ):
                raise ValueError("Invalid Deno executable in OCI layer")
            with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as output:
                pending = Path(output.name)
                with archive.extractfile(member) as binary:
                    shutil.copyfileobj(binary, output, length=1024**2)
                if output.tell() != member.size or archive.next() is not None:
                    raise ValueError("Invalid or duplicated Deno executable")
                os.fchmod(output.fileno(), 0o755)
            os.replace(pending, destination)
            pending = None
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit("Usage: deno_oci.py OCI_DIRECTORY PINNED_SHA256 DESTINATION")
    try:
        extract_deno(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError) as error:
        raise SystemExit(f"Deno OCI verification failed: {error}") from None
    print("Deno OCI digest chain verified")
