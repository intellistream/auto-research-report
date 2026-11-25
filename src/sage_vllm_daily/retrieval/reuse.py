"""Explicit immutable response reuse, including interrupted collection archives."""

import json
from collections import defaultdict
from pathlib import Path

import httpx

from sage_vllm_daily.retrieval.contracts import RawResponse
from sage_vllm_daily.retrieval.raw_store import read_blob


class ResponseArchive:
    def __init__(self, roots=()):
        self.responses = {}
        self.by_id = defaultdict(list)
        for root in roots:
            root = Path(root)
            lines = (root / "raw/index.jsonl").read_text(encoding="utf-8").splitlines()
            for line in lines:
                # Never silently ignore a broken index or corrupted blob.
                raw = RawResponse.model_validate_json(line)
                if raw.source_type != "github" or raw.status_code != 200 or raw.error:
                    continue
                self.by_id[raw.response_id].append((root, raw))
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

    def rebind_screening(self, http, source):
        """Carry cited immutable sources into this archive and bind its new response IDs.

        Response IDs are local to a collection. Reusing a URL can assign another ID,
        and an excluded PR's bounded-review evidence is otherwise never fetched here.
        Resolve the old ID against the source archive before considering current IDs.
        """
        rebound = []
        for receipt in source.screening_receipts:
            citations = list(receipt.citations)
            if receipt.report_selection is not None and receipt.report_selection.evidence:
                citations.append(receipt.report_selection.evidence)
            if receipt.shortlist is not None:
                citations.extend(receipt.shortlist.citations)
            for citation in citations:
                if citation.response_id is None and citation.source_field is None:
                    continue
                originals = self.by_id.get(citation.response_id)
                if originals is None:
                    originals = [
                        (http.root, raw)
                        for raw in http.responses
                        if raw.response_id == citation.response_id
                    ]
                matches = {}
                for root, raw in originals:
                    body = read_blob(root, raw)
                    if _cites_candidate(receipt.record_id, citation, raw, json.loads(body)):
                        matches[(str(raw.url), raw.body_sha256)] = (raw, body)
                if len(matches) != 1:
                    raise ValueError(
                        f"Screening citation has no unambiguous source: {receipt.record_id}"
                    )
                ((identity, (original, body)),) = matches.items()
                local = next(
                    (
                        raw
                        for raw in http.responses
                        if (str(raw.url), raw.body_sha256) == identity
                        and raw.status_code == 200
                        and not raw.error
                    ),
                    None,
                )
                if local is None:
                    http.ledger.consume_bytes(len(body))
                    local = http.recorder.record(
                        source_type="github",
                        url=str(original.url),
                        status=200,
                        headers=original.headers,
                        body=body,
                        page_offset=original.page_offset,
                        origin="cache",
                        reused_at=http.now(),
                        captured_at=original.captured_at,
                        token=http.token,
                    )
                rebound.append((citation, local.response_id))
        for citation, response_id in rebound:
            citation.response_id = response_id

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


def _cites_candidate(record_id, citation, raw, payload):
    """An old local ID is useful only when its locator names this PR's exact text."""
    if not citation.source_field or not citation.source_field.startswith("/"):
        return False
    _, _, repository, number = record_id.split(":")
    url = httpx.URL(str(raw.url))
    path = f"/repos/{repository}/pulls/{number}"
    if url.path == "/search/issues":
        if f"repo:{repository}" not in url.params.get("q", "").split():
            return False
        parts = citation.source_field.split("/")
        try:
            if len(parts) != 4 or parts[1] != "items" or parts[3] != "body":
                return False
            if payload["items"][int(parts[2])]["number"] != int(number):
                return False
        except (KeyError, IndexError, TypeError, ValueError):
            return False
    elif url.path not in (path, path + "/files"):
        return False
    value = payload
    try:
        for part in citation.source_field.split("/")[1:]:
            key = part.replace("~1", "/").replace("~0", "~")
            value = value[int(key)] if isinstance(value, list) else value[key]
    except (KeyError, IndexError, TypeError, ValueError):
        return False
    return isinstance(value, str) and value[citation.start : citation.end] == citation.quote
