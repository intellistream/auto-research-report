"""Explicit immutable response reuse, including interrupted collection archives."""

import json
from pathlib import Path

from sage_vllm_daily.retrieval.contracts import RawResponse
from sage_vllm_daily.retrieval.raw_store import read_blob


class ResponseArchive:
    def __init__(self, roots=()):
        self.responses = {}
        for root in roots:
            root = Path(root)
            lines = (root / "raw/index.jsonl").read_text(encoding="utf-8").splitlines()
            for line in lines:
                # Never silently ignore a broken index or corrupted blob.
                raw = RawResponse.model_validate_json(line)
                if raw.source_type != "github" or raw.status_code != 200 or raw.error:
                    continue
                key = str(raw.url)
                old = self.responses.get(key)
                if old is None or raw.captured_at > old[1].captured_at:
                    self.responses[key] = (root, raw)

    def read(self, url):
        entry = self.responses.get(str(url))
        if entry is None:
            return None
        root, raw = entry
        body = read_blob(root, raw)
        return raw, body, json.loads(body)

    def cutoff(self, window, repositories):
        from sage_vllm_daily.retrieval.replay_github import _query_of

        queries = [
            q
            for _, raw in self.responses.values()
            if (q := _query_of(raw)) and q[0] in repositories and q[1] == "updated"
        ]
        if not queries or min(q[2] for q in queries) != window.start:
            return None
        return max(q[3] for q in queries)

    def supplement_discovery(self, http, source):
        """Retain earlier observations even when GitHub's mutable index moved on."""
        if source.discovery_scope == "merged":
            return  # Complete merge query trees, including exact cache hits, define the cohort.
        from sage_vllm_daily.retrieval.replay_github import _query_of

        seen = {str(r.url) for r in http.responses}
        window = http.request.window
        for url, (_, old) in self.responses.items():
            query = _query_of(old)
            if url in seen or query is None:
                continue
            repo, qualifier, start, end = query
            upper = source.discovery_cutoff if qualifier == "updated" else window.end_exclusive
            if (
                repo not in source.repositories
                or upper is None
                or not window.start <= start <= end <= upper
            ):
                continue
            original, body, payload = self.read(url)
            if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
                continue
            http.ledger.consume_bytes(len(body))
            http.recorder.record(
                source_type="github",
                url=url,
                status=200,
                headers=original.headers,
                body=body,
                origin="cache",
                reused_at=http.now(),
                captured_at=original.captured_at,
                token=http.token,
            )
