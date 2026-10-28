"""Evidence extraction and transactional, issue-scoped research revisions.

ReviewLoop owns evidence ingestion, round/status changes and review history. It
must attach supplied evidence before revise(); this agent never edits that state.
The wire-only patch models reuse T1 RevisionNote, not AnalysisRevision: the latter
addresses workflow claim IDs/revisions rather than loop issues/fields.
"""

import json
import re
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from typing import TypeVar

import httpx
from pydantic import Field, JsonValue, ValidationError

from sage_vllm_daily.agents import AgentHarness, Budget, LLMClient, RoleConfig, Trace
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.schemas import (
    Analysis,
    Contract,
    EvidenceCard,
    EvidenceCardV2,
    EvidenceItem,
    NonEmptyText,
    RawEvent,
    ReviewIssue,
    RevisionNote,
)

Card = TypeVar("Card", EvidenceCard, EvidenceCardV2)
_PROMPTS = Path(__file__).with_name("prompts")
SYSTEM_PROMPT = (_PROMPTS / "research_system.md").read_text(encoding="utf-8")
REVISE_PROMPT = (_PROMPTS / "research_revise.md").read_text(encoding="utf-8")
_NUMBER = re.compile(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?")
# A lone 一 before a classifier is usually the article "a" (一个问题), not a quantity.
_CHINESE_QUANTITY = re.compile(
    r"(?!一(?:个|次|台|卡))[零〇一二两三四五六七八九十百千万亿点]+(?=\s*(?:倍|%|％|秒|次|个|台|卡))"
)


class _Change(Contract):
    path: NonEmptyText
    value: JsonValue
    evidence_item_ids: list[NonEmptyText] = Field(min_length=1)


class _Revision(RevisionNote):
    issue_id: NonEmptyText
    changes: list[_Change]
    limitation: NonEmptyText | None = None


class _Proposal(Contract):
    revisions: list[_Revision]


class _Rejected(ValueError):
    """Static, safe rejection reason; never include model/source content."""


def _numbers(value: JsonValue) -> set[str]:
    if isinstance(value, dict):
        return set().union(
            *(
                _numbers(item)
                for key, item in value.items()
                if key not in {"evidence_ids", "measurement_id"}
            )
        )
    if isinstance(value, list):
        return set().union(*(_numbers(item) for item in value))
    if value is None or isinstance(value, bool):
        return set()
    text = unicodedata.normalize("NFKC", str(value))
    return set(_NUMBER.findall(text)) | set(_CHINESE_QUANTITY.findall(text))


def _evidence(items: Sequence[EvidenceItem], round: int) -> dict[str, EvidenceItem]:
    result = {}
    for item in items:
        if item.retrieved_round > round:
            raise ValueError("Evidence is from a future round")
        if item.item_id in result and result[item.item_id] != item:
            raise ValueError("Conflicting evidence item IDs")
        result[item.item_id] = item
    return result


def _paths(card: EvidenceCard | EvidenceCardV2, issue: ReviewIssue) -> set[str]:
    if issue.target == "human":
        return set()
    if isinstance(card, EvidenceCard):
        return {
            "problem": {"problem"},
            "mechanism": {"mechanism"},
            "performance": {"performance_summary", "evidence_level"},
            "conditions": {"limitations"},
            "limitations": {"limitations"},
            "format": set(),
        }[issue.field]
    if issue.field == "conditions":
        return {f"measurements.{i}.conditions" for i in range(len(card.measurements))}
    return {
        "problem": {"problem"},
        "mechanism": {"mechanism"},
        "performance": {"effects", "measurements", "no_measurement_reason"},
        "limitations": {"limitations"},
        "format": set(),
    }[issue.field]


def _get(content: dict, path: str):
    if path.startswith("measurements."):
        return content["measurements"][int(path.split(".")[1])]["conditions"]
    return content[path]


def _set(content: dict, path: str, value: JsonValue) -> None:
    if path.startswith("measurements."):
        content["measurements"][int(path.split(".")[1])]["conditions"] = value
    else:
        content[path] = value


def _claim_references(value: JsonValue) -> set[str]:
    if isinstance(value, dict):
        references = value.get("evidence_ids", [])
        if not isinstance(references, list) or any(not isinstance(x, str) for x in references):
            raise _Rejected("Invalid claim evidence references")
        return set(references).union(*(_claim_references(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_claim_references(v) for v in value))
    return set()


class ResearchAgent:
    """T6 Researcher; inject one cumulative Budget per card for loop accounting.

    Temperature applies only to research and defaults to 0.1. Inject api_key and
    MockTransport for offline use. An injected httpx.Client remains caller-owned.
    """

    def __init__(
        self,
        config: ModelConfig,
        *,
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        api_key: str | None = None,
        temperature: float = 0.1,
        budget: Budget | None = None,
        trace: Trace | None = None,
        max_retries: int = 1,
    ):
        self.config = config
        self.client = client
        self.transport = transport
        self.api_key = api_key
        self.role = RoleConfig(temperature=temperature)
        self.budget = budget
        self.trace = trace if trace is not None else Trace()
        self.max_retries = max_retries

    def _run(self, card_id, round, system, payload, schema):
        budget = self.budget or Budget(card_id, max_seconds=self.config.timeout_seconds)
        if budget.card_id != card_id:
            raise ValueError("Research budget belongs to another card")
        budget.round = round
        with LLMClient(
            self.config,
            client=self.client,
            transport=self.transport,
            api_key=self.api_key,
            roles={"research": self.role},
            trace=self.trace,
        ) as connection:
            return AgentHarness(connection, max_retries=self.max_retries).run_structured(
                "research", system, json.dumps(payload, ensure_ascii=False), schema, budget
            )

    def analyze(self, event: RawEvent, evidence: Sequence[EvidenceItem] = ()) -> EvidenceCard:
        """Extract a v1 Analysis, retaining event identity and initial evidence."""
        body = EvidenceItem(
            item_id=event.event_id + ":body",
            source_type="pr_body",
            locator=str(event.url),
            text=event.body,
            retrieved_at=event.observed_at,
            retrieved_round=0,
        )
        items = _evidence([body, *evidence], 0)
        analysis = self._run(
            event.event_id,
            0,
            SYSTEM_PROMPT,
            {
                "event": event.model_dump(mode="json"),
                "evidence": [item.model_dump(mode="json") for item in items.values()],
            },
            Analysis,
        )
        # Event metadata (title, PR number, timestamps) is also source material the
        # model may restate; performance numbers can still only come from evidence.
        metadata = [event.title, str(event.pr_number), event.repository]
        metadata += [event.occurred_at.isoformat(), event.observed_at.isoformat()]
        metadata += [
            moment.strftime("%Y-%m-%dT%H:%M:%SZ")
            for moment in (event.occurred_at, event.observed_at)
        ]
        if not _numbers(analysis.model_dump(mode="json")) <= _numbers(
            [item.text for item in items.values()] + metadata
        ):
            raise ValueError("Analysis introduced numbers absent from evidence")
        return EvidenceCard(
            event=event.model_copy(deep=True),
            analysis=analysis,
            analysis_source="llm",
            model=self.config.model,
            evidence_items=[item.model_copy(deep=True) for item in items.values()],
        )

    def revise(
        self, card: Card, issues: Sequence[ReviewIssue], evidence: Sequence[EvidenceItem]
    ) -> Card:
        """Return a new same-type card; only issue fields and revision_notes change.

        Invalid patches are atomically discarded and recorded as cannot_fix.
        Transport/schema/budget failures propagate (never a pass). New evidence
        must already be attached by ReviewLoop. Missing limitations scope or an
        ambiguous format issue is cannot_fix, not permission to edit.
        """
        if not isinstance(card, (EvidenceCard, EvidenceCardV2)):
            raise TypeError("Research requires a T1 EvidenceCard or EvidenceCardV2")
        if any(issue.card_id != card.card_id for issue in issues):
            raise ValueError("Research issues belong to another card")
        if len({issue.issue_id for issue in issues}) != len(issues):
            raise ValueError("Duplicate research issue IDs")
        if not issues:
            return card.model_copy(deep=True)
        items = _evidence(evidence, card.round)
        attached = _evidence(card.evidence_items, card.round)
        if any(attached.get(key) != item for key, item in items.items()):
            raise ValueError("ReviewLoop must attach evidence before research revision")
        proposal = self._run(
            card.card_id,
            card.round,
            SYSTEM_PROMPT + "\n" + REVISE_PROMPT,
            {
                "card": card.model_dump(mode="json", exclude={"revision_notes", "review_history"}),
                "issues": [issue.model_dump(mode="json") for issue in issues],
                "allowed_paths": {issue.issue_id: sorted(_paths(card, issue)) for issue in issues},
                "evidence": [item.model_dump(mode="json") for item in items.values()],
            },
            _Proposal,
        )
        try:
            result, references = self._apply(card, issues, items, proposal)
        except _Rejected as error:
            result = card.model_copy(deep=True)
            references = {}
            for issue in issues:
                result.revision_notes[issue.issue_id] = RevisionNote(
                    status="cannot_fix", explanation=f"Revision batch rejected: {error}."
                )
        for issue in issues:
            changes = [
                {"path": change.path, "evidence_item_ids": change.evidence_item_ids}
                for revision in proposal.revisions
                if revision.issue_id == issue.issue_id and references.get(issue.issue_id)
                for change in revision.changes
            ]
            self.trace.record(
                kind="research_revision",
                role="research",
                card_id=card.card_id,
                round=card.round,
                issue_id=issue.issue_id,
                status=result.revision_notes[issue.issue_id].status,
                evidence_item_ids=references.get(issue.issue_id, []),
                changes=changes,
            )
        return result

    @staticmethod
    def _apply(card, issues, items, proposal):
        by_id = {revision.issue_id: revision for revision in proposal.revisions}
        if len(by_id) != len(proposal.revisions) or set(by_id) != {i.issue_id for i in issues}:
            raise _Rejected("Response must address every issue exactly once")
        original = card.model_dump(mode="json")
        updated = card.model_dump(mode="json")
        content = updated["analysis"] if isinstance(card, EvidenceCard) else updated
        original_content = original["analysis"] if isinstance(card, EvidenceCard) else original
        written = {}
        references = {}
        for issue in issues:
            revision = by_id[issue.issue_id]
            if revision.status == "cannot_fix":
                if revision.changes or revision.limitation is not None:
                    raise _Rejected("cannot_fix must not change content")
            elif not revision.changes:
                raise _Rejected("Resolved issue requires a concrete change")
            cited = set()
            for change in revision.changes:
                path = change.path
                if path not in _paths(card, issue):
                    raise _Rejected("Change is outside the issue field")
                if any(
                    (path == old and change.value != value)
                    or path.startswith(old + ".")
                    or old.startswith(path + ".")
                    for old, value in written.items()
                ):
                    raise _Rejected("Overlapping patches are ambiguous")
                written[path] = change.value
                ids = set(change.evidence_item_ids)
                if len(ids) != len(change.evidence_item_ids) or not ids <= items.keys():
                    raise _Rejected("Unknown or duplicate evidence item IDs")
                if not _claim_references(change.value) <= ids:
                    raise _Rejected("Claim citations differ from patch citations")
                if isinstance(card, EvidenceCardV2):
                    spans = {span.evidence_id: span for span in card.evidence}
                    if any(
                        key not in spans or spans[key].quote not in items[key].text
                        for key in _claim_references(change.value)
                    ):
                        raise _Rejected("Claim citations lack matching source spans")
                    if path == "measurements":
                        old_measurements = {m.measurement_id: m for m in card.measurements}
                        if not isinstance(change.value, list) or any(
                            not isinstance(m, dict)
                            or not isinstance(m.get("measurement_id"), str)
                            or m.get("measurement_id") not in old_measurements
                            or m.get("conditions")
                            != old_measurements[m["measurement_id"]].conditions.model_dump(
                                mode="json"
                            )
                            for m in change.value
                        ):
                            raise _Rejected(
                                "Performance revision cannot introduce or alter conditions"
                            )
                if not _numbers(change.value) <= _numbers([items[key].text for key in ids]):
                    raise _Rejected("Changed field contains numbers absent from cited evidence")
                if _get(original_content, path) == change.value:
                    raise _Rejected("Resolved issue did not change its field")
                _set(content, path, change.value)
                cited.update(ids)
            references[issue.issue_id] = sorted(cited)
            explanation = revision.explanation
            if cited:
                # T1 currently has no RevisionNote.evidence_item_ids field.
                explanation += "\nevidence_item_ids=" + json.dumps(
                    sorted(cited), ensure_ascii=False
                )
                explanation += "\nchanges=" + json.dumps(
                    [
                        {"path": change.path, "evidence_item_ids": change.evidence_item_ids}
                        for change in revision.changes
                    ],
                    ensure_ascii=False,
                )
            updated["revision_notes"][issue.issue_id] = RevisionNote(
                status=revision.status, explanation=explanation
            ).model_dump(mode="json")
        for revision in proposal.revisions:
            if revision.status in {"weakened", "removed"}:
                if not revision.limitation or revision.limitation not in content["limitations"]:
                    raise _Rejected("Weakening/removal requires a recorded limitation within scope")
        try:
            result = type(card).model_validate(updated)
        except ValidationError:
            raise _Rejected("Revised card failed contract validation") from None
        return result, references
