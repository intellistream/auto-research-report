"""Short, independently verified editorial placement; never writes report prose."""

import json
import re
from pathlib import Path
from typing import Literal, get_args

import httpx

from sage_vllm_daily.agents import AgentHarness, Budget, HarnessError, LLMClient, RoleConfig, Trace
from sage_vllm_daily.contracts.base import Contract, NonEmptyText
from sage_vllm_daily.contracts.report_sections import (
    SECTION_POLICY_REVISION,
    ReportSectionAssignment,
    SectionId,
    SectionVerification,
    classification_rules,
    section_input_digest,
)

PRSectionId = Literal[tuple(section for section in get_args(SectionId) if section != "papers")]


class _Proposal(Contract):
    section_id: PRSectionId | None
    reason: NonEmptyText
    evidence_span_ids: list[NonEmptyText]


class _Verification(_Proposal):
    decision: Literal["supported", "reclassify", "insufficient"]


# Papers are entity types; this separate schema cannot let a PR become a paper.
class _PaperProposal(Contract):
    section_id: Literal["papers"] | None
    reason: NonEmptyText
    evidence_span_ids: list[NonEmptyText]


class _PaperVerification(_PaperProposal):
    decision: Literal["supported", "reclassify", "insufficient"]


def compact_section_input(event_or_card, evidence=None):
    """Select whole verbatim prose spans; omit tables/code, never truncate a claim.

    Existing evidence is authoritative (event.body may be a flattened snapshot).
    Aliases belong only to selected spans and resolve to original EvidenceItem IDs.
    """
    card = event_or_card if hasattr(event_or_card, "evidence_items") else None
    event = getattr(card, "event", None) if card is not None else event_or_card
    items = list(card.evidence_items if card is not None else evidence or ())
    origin = getattr(card, "origin", None)
    kind = "paper" if getattr(origin, "kind", None) == "paper" else "pr"
    title = getattr(card, "title", None) or getattr(event, "title", "")
    candidates, omitted, truncated = [], False, len(items) > 12
    for item_index, item in enumerate(items[:12]):
        # Splitting around excluded code/table lines keeps every output span contiguous.
        fenced = False
        lines = []
        blocks = []
        for line in item.text.splitlines(keepends=True):
            fence = bool(re.match(r"^\s*(```|~~~)", line))
            excluded = fenced or fence or bool(re.match(r"^\s*\|", line))
            if excluded:
                omitted = True
                if lines:
                    blocks.append("".join(lines))
                    lines = []
            else:
                lines.append(line)
            if fence:
                fenced = not fenced
        blocks.append("".join(lines))
        for block in blocks:
            for para in re.split(r"(?:\r?\n[ \t]*){2,}", block):
                para = para.strip()
                if not para:
                    continue
                if re.fullmatch(
                    r"(?:#+\s*(?:Summary|Checklist|Description|Testing)|<!--.*?-->|- \[[ xX]\].*)",
                    para,
                    re.S | re.I,
                ):
                    omitted = True
                    continue
                if len(para) > 5000:
                    omitted = truncated = True
                    continue
                priority = int(
                    bool(
                        re.search(
                            r"prefill|decode|shared|common|current|previous|histor|not |only |"
                            r"implement|introduc|improv|change|fix|purpose|\w+/\w+",
                            para,
                            re.I,
                        )
                    )
                )
                candidates.append((-priority, item_index, len(candidates), item.item_id, para))
    selected, size = [], 0
    for entry in sorted(candidates):
        if len(selected) >= 24 or size + len(entry[-1]) > 5000:
            omitted = truncated = True
            continue
        selected.append(entry)
        size += len(entry[-1])
    selected.sort(key=lambda entry: entry[2])
    spans = [dict(span_id=f"s{i}", text=entry[-1]) for i, entry in enumerate(selected, 1)]
    owners = {f"s{i}": entry[-2] for i, entry in enumerate(selected, 1)}
    return dict(
        source_kind=kind,
        title=title[:500],
        source_spans=spans,
        omitted=omitted or len(items) > 12,
        truncated=truncated or len(title) > 500,
    ), owners


class SectionClassifier:
    def __init__(
        self, config, *, budget: Budget, trace=None, client=None, transport=None, api_key=None
    ):
        if budget is None:
            raise ValueError("SectionClassifier requires the shared card Budget")
        self.config, self.budget = config, budget
        self.trace = trace if trace is not None else Trace()
        self.client, self.transport, self.api_key = client, transport, api_key

    def _run(self, payload, *, verify=False):
        paper = payload["source_kind"] == "paper"
        schema = (
            (_PaperVerification if paper else _Verification)
            if verify
            else (_PaperProposal if paper else _Proposal)
        )
        prompt_file = "section_verify.md" if verify else "section_classify.md"
        system = (Path(__file__).with_name("prompts") / prompt_file).read_text("utf-8")
        with LLMClient(
            self.config,
            client=self.client,
            transport=self.transport,
            api_key=self.api_key,
            trace=self.trace,
            roles={"research": RoleConfig(temperature=0, max_tokens=512)},
        ) as connection:
            return AgentHarness(connection, max_retries=0).run_structured(
                "research",
                system + "\n" + classification_rules(),
                json.dumps(payload, ensure_ascii=False),
                schema,
                self.budget,
            )

    def _assignment(self, raw, owners):
        if any(ref not in owners for ref in raw.evidence_span_ids):
            raise ValueError("Unknown classification span")
        refs = list(dict.fromkeys(owners[ref] for ref in raw.evidence_span_ids))
        if raw.section_id is not None and not refs:
            raise ValueError("Classification needs actual source spans")
        return ReportSectionAssignment(
            section_id=raw.section_id,
            reason=raw.reason,
            evidence_item_ids=refs,
            status="proposed" if raw.section_id else "needs_review",
        )

    def propose(self, event, evidence, round=0):
        if self.budget.card_id != event.event_id:
            raise ValueError("Section budget belongs to another card")
        self.budget.round = round
        payload, owners = compact_section_input(event, evidence)
        raw = self._run(payload)
        if not owners:
            return ReportSectionAssignment(
                section_id=None,
                reason="No usable source spans to support placement",
                status="needs_review",
            )
        return self._assignment(raw, owners)

    def verify(self, card):
        if self.budget.card_id != card.card_id:
            raise ValueError("Section budget belongs to another card")
        self.budget.round = card.round
        result = card.model_copy(deep=True)
        payload, owners = compact_section_input(card)
        candidate = result.report_section
        if candidate is None:
            result.report_section = ReportSectionAssignment(
                section_id=None,
                reason="No independently supported placement yet",
                status="needs_review",
            )
        if candidate is not None:
            candidate.verification = None
            candidate.status = "proposed" if candidate.section_id else "needs_review"
        for attempt in range(2):
            payload["candidate"] = (
                candidate.model_dump(exclude={"status", "verification"}) if candidate else None
            )
            try:
                raw = self._run(payload, verify=True)
                reviewed = self._assignment(raw, owners)
            except (HarnessError, httpx.HTTPError, ValueError) as error:
                if not attempt and not isinstance(error, ValueError):
                    raise
                self.trace.record(
                    kind="section_verification",
                    card_id=card.card_id,
                    status="unconfirmed",
                    reason=type(error).__name__,
                )
                break
            if raw.decision == "supported":
                if (
                    candidate is not None
                    and reviewed.section_id is not None
                    and candidate.section_id == reviewed.section_id
                ):
                    # Confirm the independently audited rationale, not an old unsupported claim.
                    candidate.reason = reviewed.reason
                    candidate.evidence_item_ids = reviewed.evidence_item_ids
                    candidate.status = "confirmed"
                    candidate.verification = SectionVerification(
                        policy_revision=SECTION_POLICY_REVISION,
                        model=self.config.model,
                        input_digest=section_input_digest(result, candidate),
                    )
                break
            if raw.decision == "insufficient" or reviewed.section_id is None:
                result.report_section = ReportSectionAssignment(
                    section_id=None, reason=raw.reason, status="needs_review"
                )
                break
            candidate = reviewed
            result.report_section = candidate
            # A correction is never confirmation, including the final allowed call.
        return result
