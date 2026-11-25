"""Stateless unit judgments; code owns claims, issue identities and routing.

One source unit becomes one ClaimCheck. Structured measurements/conditions use
canonical JSON as their claim text; prose keeps its exact original wording.
Coverage is structural, not a guarantee of the model's semantic accuracy.
"""

import json
import re
from copy import copy
from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError, model_validator
from pydantic_core import PydanticCustomError

from sage_vllm_daily.agents import AgentHarness, Budget, HarnessError, LLMClient
from sage_vllm_daily.agents.paper_policy import PAPER_RELEVANCE_POLICY
from sage_vllm_daily.review.profile import ReportProfile
from sage_vllm_daily.schemas import (
    ClaimCheck,
    Contract,
    EvidenceCard,
    EvidenceCardV2,
    NonEmptyText,
    ReviewIssue,
    ReviewVerdict,
    is_paper_source,
)

Card = EvidenceCard | EvidenceCardV2
_PROMPT = Path(__file__).with_name("prompts") / "review_system.md"
_SEARCH_HINT = re.compile(
    r"source:\s*(pr_body|review_comment|issue_comment|diff|arxiv_abstract|"
    r"arxiv_section|arxiv_table)\s*;\s*find:\s*\S.*",
    re.DOTALL,
)
_RETRYABLE = {
    "Model output failed JSON or protocol validation",
    "Model output failed schema validation after bounded retries",
}
_SEVERITY = {"minor": 0, "major": 1, "blocker": 2}


class _Problem(Contract):
    issue_type: Literal[
        "unsupported", "overclaim", "number_mismatch", "condition_missing", "evidence_gap"
    ]
    target: Literal["research", "search", "human"]
    severity: Literal["blocker", "major", "minor"]
    search_hint: str | None
    reason: NonEmptyText


class _UnitJudgment(Contract):
    unit_id: NonEmptyText
    verdict: Literal["supported", "partial", "unsupported"]
    evidence_item_ids: list[NonEmptyText]
    problem: _Problem | None
    limitation_quote: str | None


def _claim_text(content) -> str:
    if isinstance(content, str):
        return content
    if "text" in content:
        return content["text"]
    return json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


_ALIAS_OVER = 24


def _evidence_aliases(card: Card) -> dict[str, str]:
    """Short, stable model-facing IDs for long evidence IDs.

    SearchAgent items are named "github:<64 hex>"; live models copied those with a
    character missing, so valid citations were rejected as unknown. The model sees
    and cites "ev1", "ev2", ...; code maps them back before any check.
    """
    used = {item.item_id for item in card.evidence_items}
    aliases, index = {}, 0
    for item in card.evidence_items:
        if len(item.item_id) > _ALIAS_OVER:
            index += 1
            while f"ev{index}" in used:
                index += 1
            aliases[item.item_id] = f"ev{index}"
    return aliases


def _input(card: Card) -> tuple[dict, dict[str, str], set[str]]:
    units = []
    fields = {}

    def add(unit_id, field, content):
        units.append({"unit_id": unit_id, "field": field, "content": content})
        fields[unit_id] = field

    if isinstance(card, EvidenceCard):
        analysis = card.analysis.model_dump(mode="json", exclude={"evidence_quotes"})
        for name, field in (
            ("problem", "problem"),
            ("mechanism", "mechanism"),
            ("performance_summary", "performance"),
        ):
            if analysis[name] and analysis[name].strip():
                add(name, field, analysis[name])
        context = {"title": card.event.title, "origin": str(card.event.url)}
        limitations = set(card.analysis.limitations)
    else:
        context = card.model_dump(mode="json", include={"title", "origin", "category"})
        add("problem", "problem", card.problem.model_dump(mode="json"))
        for name, field in (("mechanism", "mechanism"), ("effects", "performance")):
            for index, claim in enumerate(getattr(card, name)):
                add(f"{name}.{index}", field, claim.model_dump(mode="json"))
        limitations = set(card.limitations)
        seen_conditions = set()
        for index, item in enumerate(card.measurements):
            measurement = item.model_dump(mode="json")
            add(
                f"measurements.{index}",
                "performance",
                {k: v for k, v in measurement.items() if k not in {"conditions", "limitations"}},
            )
            # Null denotes an unknown, not an asserted experimental setting. One unit per
            # measurement, and identical condition sets once: live models skipped
            # units when shown one near-duplicate unit per condition per measurement.
            conditions = {k: v for k, v in measurement["conditions"].items() if v is not None}
            key = _claim_text(conditions) if conditions else None
            if key is not None and key not in seen_conditions:
                seen_conditions.add(key)
                add(f"measurements.{index}.conditions", "conditions", conditions)
            limitations.update(measurement["limitations"])
        if card.no_measurement_reason:
            add("no_measurement_reason", "performance", card.no_measurement_reason)
    for index, text in enumerate(sorted(limitations)):
        add(f"limitations.{index}", "limitations", text)
    content = card.analysis if isinstance(card, EvidenceCard) else card
    # Placement has its own source-bound, short-input verification. Never put its
    # enums or long policy into every prose/measurement review group.
    if not content.relevant:
        units, fields, limitations = [], {}, set()
        add(
            "relevance",
            "relevance",
            {"relevant": False, "relevance_reason": content.relevance_reason},
        )
    if not units:
        raise ValueError("Card has no reviewable content")
    aliases = _evidence_aliases(card)
    return (
        {
            "card": context,
            "units": units,
            "evidence_items": [
                {**item.model_dump(mode="json"), "item_id": aliases.get(item.item_id, item.item_id)}
                for item in card.evidence_items
            ],
        },
        fields,
        limitations,
    )


def _groups(units: list[dict], max_units: int) -> list[tuple[str, list[dict]]]:
    """Partition in stable field order; empty groups never consume a call."""
    buckets: dict[str, list[dict]] = {name: [] for name in "ABCD"}
    for unit in units:
        field = unit["field"]
        group = (
            "A"
            if field in {"problem", "mechanism"}
            else "B"
            if field == "performance"
            else "C"
            if field == "conditions"
            else "D"
        )
        buckets[group].append(unit)
    return [
        (f"{name}{offset // max_units + 1}", items[offset : offset + max_units])
        for name, items in buckets.items()
        for offset in range(0, len(items), max_units)
    ]


def _group_payload(payload: dict, group: str, units: list[dict]) -> dict:
    ids = {unit["unit_id"] for unit in units}
    return {
        **payload,
        "group": group,
        "units": units,
        # Exact qualifications must remain visible to every group: the response
        # validator requires a verbatim limitation_quote, not a truncated summary.
        # These are card assertions to verify, never independent evidence.
        "read_only_limitations": [
            {"unit_id": unit["unit_id"], "text": _claim_text(unit["content"])}
            for unit in payload["units"]
            if unit["field"] == "limitations" and unit["unit_id"] not in ids
        ],
        "read_only_context": [
            {
                "unit_id": unit["unit_id"],
                "field": unit["field"],
                "summary": (text[:160] + "...") if len(text) > 160 else text,
            }
            for unit in payload["units"]
            if unit["unit_id"] not in ids
            for text in [_claim_text(unit["content"])]
        ],
    }


def _normalize(unit: _UnitJudgment, evidence_ids: set[str], limitations: set[str]) -> None:
    if not set(unit.evidence_item_ids) <= evidence_ids:
        raise ValueError("Unknown evidence_item_ids")
    unit.evidence_item_ids = list(dict.fromkeys(unit.evidence_item_ids))
    if unit.verdict != "unsupported" and not unit.evidence_item_ids:
        raise ValueError("Supported/partial units require evidence_item_ids")
    if unit.limitation_quote is not None and (
        unit.verdict != "partial" or unit.limitation_quote not in limitations
    ):
        raise ValueError("Only partial units may quote an exact existing limitation")
    if unit.verdict == "supported":
        unit.problem = None
        return
    problem = unit.problem
    if problem is None:
        raise ValueError("Non-supported units require a problem")
    if problem.target == "search":
        usable_hint = bool(_SEARCH_HINT.fullmatch(problem.search_hint or ""))
        if problem.issue_type != "evidence_gap" or not usable_hint:
            if not usable_hint:
                raise ValueError("Search requires source: <type>; find: <specific query>")
            problem.target, problem.issue_type = "research", "unsupported"
    elif problem.target == "human":
        if problem.issue_type != "evidence_gap" or problem.severity == "minor":
            raise ValueError("Human targets must be blocking evidence gaps")
    elif problem.issue_type == "evidence_gap":
        raise ValueError("Evidence gaps require search or human")
    if (
        unit.verdict == "unsupported" or problem.issue_type == "unsupported"
    ) and problem.severity == "minor":
        problem.severity = "major"
    if problem.severity == "minor" and (
        unit.limitation_quote is None or problem.target != "research"
    ):
        raise ValueError("Minor partial issues require an exact limitation and research target")
    if problem.target != "search":
        # Hints do not request retrieval unless the validated route is search.
        problem.search_hint = None


def _merge_unit(first: _UnitJudgment, other: _UnitJudgment) -> _UnitJudgment:
    """Agreeing verdicts union citations and retain the most conservative route."""
    first.evidence_item_ids = list(dict.fromkeys(first.evidence_item_ids + other.evidence_item_ids))
    if first.problem is not None and other.problem is not None:
        route_rank = {"research": 0, "search": 1, "human": 2}
        selected = max((first.problem, other.problem), key=lambda p: route_rank[p.target])
        severity = max((first.problem.severity, other.problem.severity), key=_SEVERITY.get)
        reason = "; ".join(dict.fromkeys((first.problem.reason, other.problem.reason)))
        first.problem = selected.model_copy(update={"severity": severity, "reason": reason})
    first.limitation_quote = first.limitation_quote or other.limitation_quote
    return first


def _response_schema(card, units, limitations, previous, trace, budget):
    scope = {unit["unit_id"]: unit for unit in units}
    evidence_ids = {item.item_id for item in card.evidence_items}
    real_ids = {alias: real for real, alias in _evidence_aliases(card).items()}

    class ScopedUnit(_UnitJudgment):
        unit_id: NonEmptyText = Field(json_schema_extra={"enum": list(scope)})

    class UnitReview(Contract):
        units: list[ScopedUnit]

        @model_validator(mode="before")
        @classmethod
        def normalize_units(cls, data):
            if not isinstance(data, dict) or not isinstance(data.get("units"), list):
                return data
            merged = {}
            seen_verdicts = {}
            invalid = set()
            for raw in data["units"]:
                if not isinstance(raw, dict):
                    continue  # Cannot cover any unit; coverage repair handles this.
                unit_id = raw.get("unit_id")
                if not isinstance(unit_id, str) or unit_id not in scope:
                    # Do not log arbitrary IDs or any rejected model text.
                    trace.record(
                        kind="review",
                        role="review",
                        status="out_of_scope_unit",
                        card_id=budget.card_id,
                        round=budget.round,
                    )
                    continue
                verdict = raw.get("verdict")
                if isinstance(verdict, str) and verdict in {"supported", "partial", "unsupported"}:
                    if unit_id in seen_verdicts and seen_verdicts[unit_id] != verdict:
                        raise PydanticCustomError(
                            "unit_conflict", "Repeated unit_id has conflicting verdicts"
                        )
                    seen_verdicts[unit_id] = verdict
                if isinstance(raw.get("evidence_item_ids"), list):
                    raw = {
                        **raw,
                        "evidence_item_ids": [
                            real_ids.get(i, i) if isinstance(i, str) else i
                            for i in raw["evidence_item_ids"]
                        ],
                    }
                if verdict == "supported":
                    raw = {**raw, "problem": None}  # Even malformed problems are irrelevant.
                try:
                    unit = _UnitJudgment.model_validate(raw)
                    if scope[unit_id]["field"] == "report_section" and unit.problem is not None:
                        if unit.problem.issue_type != "evidence_gap":
                            unit.problem.target = "research"
                            unit.problem.search_hint = None
                    if scope[unit_id]["field"] == "relevance":
                        if unit.verdict == "partial":
                            raise ValueError("Relevance requires a binary judgment")
                        if unit.verdict == "unsupported" and unit.problem is not None:
                            # The model judges one unit; code owns the repair route.
                            unit.problem.target = "research"
                            unit.problem.issue_type = "unsupported"
                            unit.problem.severity = "blocker"
                            unit.problem.search_hint = None
                    _normalize(unit, evidence_ids, limitations)
                except (ValidationError, ValueError):
                    invalid.add(unit_id)
                    continue
                content = scope[unit_id]
                key = (content["field"], _claim_text(content["content"]))
                if key in previous and previous[key].verdict != unit.verdict:
                    raise PydanticCustomError(
                        "unit_conflict", "Unit conflicts with a previously checked group"
                    )
                merged[unit_id] = _merge_unit(merged[unit_id], unit) if unit_id in merged else unit
            # A valid duplicate must not conceal an invalid citation/route.
            return {
                **data,
                "units": [unit.model_dump() for key, unit in merged.items() if key not in invalid],
            }

    return UnitReview


def _decision(issues: list[ReviewIssue]) -> str:
    if any(issue.target == "human" for issue in issues):
        return "escalate"
    return "revise" if any(issue.severity in {"blocker", "major"} for issue in issues) else "pass"


class _GroupTrace:
    """Add group metadata through Trace's public API, retaining its sanitization."""

    def __init__(self, trace, group: str):
        self.trace, self.group = trace, group

    def record(self, **metadata):
        return self.trace.record(**metadata, group=self.group)

    def __getattr__(self, name):
        return getattr(self.trace, name)


class LLMReviewer:
    """Caller owns the client and shared Budget; every request has fresh context.

    Malformed outputs/conflicting duplicates retry the group up to max_retries.
    Missing/invalid units get one additional targeted request per group (also when
    max_retries=0). A second omission fails closed, without restarting that allowance.
    Transport, finish_reason and budget failures propagate without retry.
    """

    def __init__(
        self,
        client: LLMClient,
        *,
        profile: ReportProfile | None = None,
        max_retries: int = 1,
        max_units_per_group: int = 6,
        check_positive_relevance: bool = False,
        compact_legacy_groups: bool = False,
    ):
        if type(max_retries) is not int or max_retries < 0:
            raise ValueError("max_retries must be a nonnegative integer")
        if type(max_units_per_group) is not int or max_units_per_group < 1:
            raise ValueError("max_units_per_group must be a positive integer")
        self.client = client
        self.profile = profile if profile is not None else ReportProfile()
        self.max_retries = max_retries
        self.max_units_per_group = max_units_per_group
        self.check_positive_relevance = check_positive_relevance
        self.compact_legacy_groups = compact_legacy_groups

    def review(self, card: Card, *, budget: Budget) -> ReviewVerdict:
        if not isinstance(card, (EvidenceCard, EvidenceCardV2)):
            raise TypeError("Use the T1 loop card from sage_vllm_daily.schemas")
        card.check_review_references(card.card_id)
        if (budget.card_id, budget.round) != (card.card_id, card.round):
            raise ValueError("Budget must match card_id and current round")
        if self.client.roles["review"].temperature != 0:
            raise ValueError("Review temperature must be zero")
        payload, _, limitations = _input(card)
        system = (
            _PROMPT.read_text(encoding="utf-8")
            + "\nReportProfile (trusted application policy):\n"
            + self.profile.model_dump_json()
        )
        checks = {}
        issues = []
        reasons = []
        groups = _groups(payload["units"], self.max_units_per_group)
        compact_legacy = (
            self.compact_legacy_groups and isinstance(card, EvidenceCard) and card.analysis.relevant
        )
        if compact_legacy:
            # The three legacy prose fields share the same evidence payload. Keep
            # each unit independently checked while avoiding a source resend per field.
            units = payload["units"]
            size = self.max_units_per_group
            groups = [
                (f"F{offset // size + 1}", units[offset : offset + size])
                for offset in range(0, len(units), size)
            ]
        analysis = card.analysis if isinstance(card, EvidenceCard) else card
        if self.check_positive_relevance and analysis.relevant:
            relevance = {
                "unit_id": "relevance",
                "field": "relevance",
                "content": {"relevant": True, "relevance_reason": analysis.relevance_reason},
            }
            if compact_legacy:
                group, first = groups[0]
                groups[0] = (group, [relevance, *first])
            else:
                groups.insert(0, ("R1", [relevance]))
        for group, units in groups:
            group_input = {**payload, "units": units} if group == "R1" else payload
            group_system = system + f"\nReview group {group}: cover only the supplied units."
            if is_paper_source(card) and any(unit["unit_id"] == "relevance" for unit in units):
                group_system += "\nPaper relevance policy (apply to the relevance unit):\n" + (
                    PAPER_RELEVANCE_POLICY
                )
            group_client = copy(self.client)
            group_client.trace = _GroupTrace(self.client.trace, group)
            harness = AgentHarness(group_client, max_retries=0)
            repaired = False
            for attempt in range(self.max_retries + 1):
                try:
                    pending = units
                    accepted = {}
                    repair_call = False
                    while pending:
                        schema = _response_schema(
                            card, pending, limitations, checks, group_client.trace, budget
                        )
                        result = harness.run_structured(
                            "review",
                            group_system,
                            json.dumps(
                                _group_payload(group_input, group, pending), ensure_ascii=False
                            ),
                            schema,
                            budget,
                        )
                        accepted.update((unit.unit_id, unit) for unit in result.units)
                        pending = [unit for unit in units if unit["unit_id"] not in accepted]
                        if not pending:
                            break
                        missing_ids = [unit["unit_id"] for unit in pending]
                        group_client.trace.record(
                            kind="review",
                            role="review",
                            status="missing_units",
                            unit_ids=missing_ids,
                            card_id=card.card_id,
                            round=card.round,
                        )
                        if repaired:
                            raise HarnessError(
                                "Review left unchecked units after one bounded repair",
                                details=[{"type": "missing_units", "unit_ids": missing_ids}],
                            )
                        repaired = True
                        repair_call = True
                        group_system += (
                            "\nSome units were missing or invalid. Review ONLY these units again: "
                            + json.dumps(missing_ids)
                            + ". Supply valid citations, problem, routing and exact limitation quote."
                        )
                    # Also check identical text within this group before committing it.
                    group_verdicts = {}
                    for unit in units:
                        key = (unit["field"], _claim_text(unit["content"]))
                        verdict = accepted[unit["unit_id"]].verdict
                        if key in group_verdicts and group_verdicts[key] != verdict:
                            raise HarnessError(
                                "Model output failed schema validation after bounded retries",
                                details=[{"type": "unit_conflict"}],
                            )
                        group_verdicts[key] = verdict
                    break
                except HarnessError as error:
                    if str(error) not in _RETRYABLE or attempt >= self.max_retries:
                        raise
                    if repair_call and not any(
                        detail.get("type") == "unit_conflict" for detail in error.details
                    ):
                        # Invalid JSON/envelopes on the sole repair also leave
                        # units unchecked. Do not restart the group to hide it.
                        raise
                    # Never echo model output or arbitrary validation values.
                    group_system = system + (
                        f"\nReview group {group} again. Output validation failed. "
                        "Cover all supplied units with consistent verdicts and valid JSON."
                    )
            for unit in units:
                judgment = accepted[unit["unit_id"]]
                claim, field = _claim_text(unit["content"]), unit["field"]
                key = (field, claim)
                ids = judgment.evidence_item_ids
                if key in checks:
                    ids = list(dict.fromkeys(checks[key].evidence_item_ids + ids))
                checks[key] = ClaimCheck(
                    claim=claim, field=field, verdict=judgment.verdict, evidence_item_ids=ids
                )
                if judgment.problem is not None:
                    problem = judgment.problem
                    issues.append(
                        ReviewIssue(
                            issue_id=f"{group}:{unit['unit_id']}",
                            card_id=card.card_id,
                            field=field,
                            claim=claim,
                            reason=problem.reason,
                            issue_type=problem.issue_type,
                            target=problem.target,
                            severity=problem.severity,
                            search_hint=problem.search_hint,
                            source="llm",
                        )
                    )
                    if problem.target == "human":
                        reasons.append(problem.reason)
            if any(issue.field == "relevance" for issue in issues):
                break
        return ReviewVerdict(
            card_id=card.card_id,
            round=card.round,
            decision=_decision(issues),
            issues=issues,
            claim_checks=list(checks.values()),
            escalate_reason="; ".join(dict.fromkeys(reasons)) if reasons else None,
        )


def llm_review(
    card: Card,
    *,
    client: LLMClient,
    budget: Budget,
    profile: ReportProfile | None = None,
    max_retries: int = 1,
    max_units_per_group: int = 6,
) -> ReviewVerdict:
    """Functional entry point for a loop/composite reviewer adapter."""
    return LLMReviewer(
        client, profile=profile, max_retries=max_retries, max_units_per_group=max_units_per_group
    ).review(card, budget=budget)
