"""Internal execution v1; identical canonical digest to the website contract."""

import hashlib
import json

FORMATS = {
    "html": "text/html; charset=utf-8",
    "json": "application/json",
    "pdf": "application/pdf",
}
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_REQUEST_TTL = 7 * 86400


def request_digest(payload):
    value = {
        key: payload[key]
        for key in ("protocolVersion", "query", "days", "generationConfig", "expiresAt")
    }
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()
