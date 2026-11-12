"""Shared attempt recording: one ledger, one content-addressed blob store, one index.

Both source transports write through this recorder so that response ids stay
unique across sources, `raw/index.jsonl` is appended (never re-counted from
`a000001`) and every archived body is addressed by its SHA-256.
"""

import hashlib
from datetime import datetime, timezone
from pathlib import Path

from sage_vllm_daily.retrieval.contracts import RawResponse
from sage_vllm_daily.retrieval.raw_store import write_blob


class RawRecorder:
    def __init__(self, root: Path, ledger, now=None):
        self.root = Path(root)
        self.ledger = ledger
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.responses: list[RawResponse] = []
        (self.root / "raw/sha256").mkdir(parents=True, exist_ok=True)
        index = self.root / "raw/index.jsonl"
        if index.exists():
            with index.open(encoding="utf-8") as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    archived = RawResponse.model_validate_json(line)
                    ledger.continue_ids(archived.response_id)
                    if archived.query_id:
                        ledger.continue_ids(archived.query_id)

    def record(
        self,
        *,
        source_type: str,
        url: str,
        status: int | None,
        headers: dict[str, str],
        body: bytes,
        error: str | None = None,
        body_format: str = "json",
        query_id: str | None = None,
        page_offset: int | None = None,
        retry_index: int = 0,
        origin: str = "network",
        reused_at=None,
        captured_at=None,
        token: str = "",
    ) -> RawResponse:
        """Archive one attempt. Credentials are never persisted, even if echoed."""
        if token and token.encode() in body:
            body, error = b"", "credential_echo"
        raw = RawResponse(
            response_id=self.ledger.next_id(source_type, "response"),
            source_type=source_type,
            origin=origin,
            reused_at=reused_at,
            body_format=body_format,
            query_id=query_id,
            page_offset=page_offset,
            retry_index=retry_index,
            url=url,
            captured_at=captured_at or self.now(),
            status_code=status,
            headers={
                key: value for key, value in headers.items() if not token or token not in value
            },
            body_sha256=hashlib.sha256(body).hexdigest() if body else None,
            body_bytes=len(body),
            error=error,
        )
        if body:
            write_blob(self.root, raw, body)
        with (self.root / "raw/index.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(raw.model_dump_json() + "\n")
        self.responses.append(raw)
        return raw
