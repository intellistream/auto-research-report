"""A caller-supplied GitHub body observation with body-specific edit time.

This is source metadata, not permission to trust a claim. The caller archives the
GraphQL response and capture time. No network or history reconstruction occurs.
"""

import hashlib
import json
import re
from datetime import datetime

from pydantic import AwareDatetime, ConfigDict, model_validator

from sage_vllm_daily.schemas import Contract, EvidenceItem


class PRBodyObservation(Contract):
    model_config = ConfigDict(extra="forbid", frozen=True)
    url: str
    body: str
    created_at: AwareDatetime
    last_edited_at: AwareDatetime | None
    captured_at: AwareDatetime

    @model_validator(mode="after")
    def consistent(self):
        if not re.fullmatch(
            r"https://github\.com/vllm-project/(?:vllm|vllm-ascend)/pull/[1-9]\d*", self.url
        ):
            raise ValueError("Invalid PR body identity")
        edited = self.last_edited_at or self.created_at
        if not self.created_at <= edited <= self.captured_at:
            raise ValueError("Invalid body version timestamps")
        return self

    @classmethod
    def from_graphql(cls, payload, *, captured_at: datetime):
        try:
            if not isinstance(payload, dict) or payload.get("errors"):
                raise ValueError
            node = payload["data"]["repository"]["pullRequest"]
            # Absence is not the same as an explicit null (never edited).
            return cls(
                url=node["url"],
                body=node["body"],
                created_at=node["createdAt"],
                last_edited_at=node["lastEditedAt"],
                captured_at=captured_at,
            )
        except (KeyError, TypeError, ValueError):
            raise ValueError("Invalid or missing GitHub body version observation") from None

    @property
    def fingerprint(self):
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()

    def item_for(self, repo, number, *, as_of, retrieved_round):
        if self.url != f"https://github.com/{repo}/pull/{number}":
            raise ValueError("Body observation identity does not match the fixed PR")
        if as_of is not None:
            if as_of.tzinfo is None or as_of.utcoffset() is None:
                raise ValueError("Body cutoff must be timezone-aware")
            if (self.last_edited_at or self.created_at) > as_of or self.captured_at < as_of:
                return None
        if not self.body.strip():
            return None
        identity = json.dumps(
            ["pr_body", self.url, self.body], ensure_ascii=False, separators=(",", ":")
        )
        return EvidenceItem(
            item_id="github:" + hashlib.sha256(identity.encode()).hexdigest(),
            source_type="pr_body",
            locator=self.url,
            text=self.body,
            retrieved_at=self.captured_at,
            retrieved_round=retrieved_round,
        )
