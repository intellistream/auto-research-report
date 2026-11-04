"""Versioned report payload carried inside a legacy EvidenceCard."""

import hashlib
import json
from typing import Literal

from pydantic import Field, model_validator

from sage_vllm_daily.contracts.base import NonEmptyText
from sage_vllm_daily.editorial.protected_results import (
    ResultAssembly,
    UnitPacket,
    verify_assembly,
)


def report_input_digest(data: dict) -> str:
    """Bind prose to the event, analysis, and evidence; review bookkeeping may change."""
    payload = {name: data[name] for name in ("event", "analysis", "evidence_items")}
    # `source_type` is a compatibility tag on RawEvent: constant for the type, absent
    # from every card published before the analysis-subject work, and carrying no
    # fact the digest is meant to protect. Hashing it would invalidate the prose of
    # every archived card, so it stays out of the canonical form.
    payload["event"] = {
        key: value for key, value in payload["event"].items() if key != "source_type"
    }
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class CardReportContent(ResultAssembly):
    schema_version: Literal["1.0"] = "1.0"
    card_id: NonEmptyText
    input_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    packet: UnitPacket

    @model_validator(mode="after")
    def intact(self):
        assembly = ResultAssembly.model_validate(
            self.model_dump(mode="json", include=set(ResultAssembly.model_fields))
        )
        if not verify_assembly(assembly, self.packet):
            raise ValueError("report_content differs from its protected assembly")
        return self
