"""Format-aware raw blob paths, also compatible with GitHub protocol 1.0."""

import hashlib
from pathlib import Path

EXTENSIONS = {"json": ".json", "atom": ".atom.xml", "binary": ".bin"}


def blob_path(root: Path, raw) -> Path:
    if not raw.body_sha256:
        raise ValueError("Raw response has no body")
    path = root / "raw/sha256" / (raw.body_sha256 + EXTENSIONS[raw.body_format])
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError("Raw blob escapes archive root")
    return resolved


def read_blob(root: Path, raw) -> bytes:
    if raw.body_sha256 is None:
        if raw.body_bytes:
            raise ValueError("Body bytes without a hash")
        return b""
    body = blob_path(root, raw).read_bytes()
    if hashlib.sha256(body).hexdigest() != raw.body_sha256 or len(body) != raw.body_bytes:
        raise ValueError("Raw response SHA-256/size mismatch")
    return body


def write_blob(root: Path, raw, body: bytes):
    if hashlib.sha256(body).hexdigest() != raw.body_sha256 or len(body) != raw.body_bytes:
        raise ValueError("Raw response metadata differs from bytes")
    path = blob_path(root, raw)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != body:
            raise ValueError("Content addressed blob conflict")
    else:
        path.write_bytes(body)
