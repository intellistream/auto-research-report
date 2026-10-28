"""Stateless, evidence-only review using T3's structured harness.

Model decomposition is intentional: one sentence can assert both a mechanism
and a performance gain under different conditions. Sentence splitting cannot
make those atomic. Private wire annotations bind the model's atoms to every
input unit; the public result remains T1's ReviewVerdict. Coverage validation
detects omitted units, not semantic omissions within an atom (T11 evaluates
that quality). No card mutation, source fetching, or Research explanations.
"""

import json
import re
from copy import copy
from pathlib import Path

from pydantic import Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from sage_vllm_daily.agents import AgentHarness, Budget, HarnessError, LLMClient
from sage_vllm_daily.review.profile import ReportProfile
from sage_vllm_daily.schemas import (
    ClaimCheck,
    EvidenceCard,
    EvidenceCardV2,
    NonEmptyText,
    ReviewIssue,
    ReviewVerdict,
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


class _AnchoredCheck(ClaimCheck):
    """Transient grounding metadata; never added to shared card contracts."""

    source_ids: list[NonEmptyText] = Field(min_length=1)
    limitation_quotes: list[NonEmptyText] = Field(default_factory=list)


class _ModelIssue(ReviewIssue):
    """Issue as the model writes it; the fingerprint is always derived by code."""

    fingerprint: SkipJsonSchema[str] = Field(default="", pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="before")
    @classmethod
    def drop_derived_fingerprint(cls, data):
        if isinstance(data, dict):
            data = {key: value for key, value in data.items() if key != "fingerprint"}
        return data


def _input(card: Card) -> tuple[dict, dict[str, str], set[str]]:
    units = []
    fields = {}

    def add(source_id, field, content):
        units.append({"source_id": source_id, "field": field, "content": content})
        fields[source_id] = field

    if isinstance(card, EvidenceCard):
        analysis = card.analysis.model_dump(mode="json", exclude={"evidence_quotes"})
        for name, field in (
            ("problem", "problem"),
            ("mechanism", "mechanism"),
            ("performance_summary", "performance"),
        ):
            if analysis[name] and analysis[name].strip():
                add(name, field, analysis[name])
        context = {
            "title": card.event.title,
            "origin": str(card.event.url),
            "analysis": analysis,
        }
        limitations = set(card.analysis.limitations)
    else:
        context = card.model_dump(
            mode="json",
            include={
                "title",
                "origin",
                "category",
                "relevant",
                "relevance_reason",
                "problem",
                "mechanism",
                "effects",
                "measurements",
                "no_measurement_reason",
                "limitations",
                "unknowns",
            },
        )
        add("problem", "problem", context["problem"])
        for name, field in (("mechanism", "mechanism"), ("effects", "performance")):
            for index, claim in enumerate(context[name]):
                add(f"{name}.{index}", field, claim)
        limitations = set(card.limitations)
        for index, measurement in enumerate(context["measurements"]):
            add(
                f"measurements.{index}",
                "performance",
                {k: v for k, v in measurement.items() if k not in {"conditions", "limitations"}},
            )
            # Null is an explicit unknown, not an asserted experimental setting.
            for name, value in measurement["conditions"].items():
                if value is not None:
                    add(f"measurements.{index}.conditions.{name}", "conditions", {name: value})
            limitations.update(measurement["limitations"])
        if card.no_measurement_reason:
            add("no_measurement_reason", "performance", card.no_measurement_reason)

    # v1 may express conditions only in prose/limitations; allow condition atoms
    # from those units too. Check limitations instead of treating them as proof.
    for index, text in enumerate(sorted(limitations)):
        add(f"limitations.{index}", "limitations", text)
    if not units:
        raise ValueError("Card has no reviewable content")
    return (
        {
            "card_id": card.card_id,
            "round": card.round,
            "card": context,
            "units": units,
            "evidence_items": [item.model_dump(mode="json") for item in card.evidence_items],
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


def _merge_repeated_checks(data):
    # Live models repeat one atom for several source units; retain every anchor
    # and citation. Conflicting verdicts remain separate for validation to reject.
    if not isinstance(data, dict) or not isinstance(data.get("claim_checks"), list):
        return data
    merged: dict[tuple, dict] = {}
    for check in data["claim_checks"]:
        if not isinstance(check, dict):
            return data
        key = (check.get("field"), check.get("claim"), check.get("verdict"))
        if key not in merged:
            merged[key] = dict(check)
            continue
        for name in ("evidence_item_ids", "source_ids", "limitation_quotes"):
            values = list(merged[key].get(name) or []) + list(check.get(name) or [])
            merged[key][name] = list(dict.fromkeys(values))
    return {**data, "claim_checks": list(merged.values())}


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


def _scope_to_group(data: dict, fields: dict[str, str]) -> dict:
    """Drop checks of units outside this group, with the issues that only they support.

    The model sees the whole card as context and live models also check units that
    belong to other groups, or re-check another group's claim (e.g. a performance
    claim anchored to condition units). Those are reviewed in their own group, so
    such checks are out of scope here, never coverage. In-group coverage stays
    mandatory.
    """
    checks = data.get("claim_checks")
    if not isinstance(checks, list) or not all(isinstance(c, dict) for c in checks):
        return data
    kept, dropped = [], set()
    for check in checks:
        source_ids = check.get("source_ids")
        if not isinstance(source_ids, list):
            kept.append(check)
            continue
        in_group = [
            source_id
            for source_id in source_ids
            if source_id in fields and check.get("field") in {fields[source_id], "conditions"}
        ]
        if in_group:
            kept.append({**check, "source_ids": in_group})
        elif source_ids:
            dropped.add((check.get("field"), check.get("claim")))
        else:
            kept.append(check)
    kept_keys = {(c.get("field"), c.get("claim")) for c in kept}
    issues = data.get("issues")
    if isinstance(issues, list):
        issues = [
            issue
            for issue in issues
            if not isinstance(issue, dict)
            or (issue.get("field"), issue.get("claim")) not in dropped - kept_keys
        ]
    return {**data, "claim_checks": kept, "issues": issues}


def _response_schema(
    card: Card,
    fields: dict[str, str],
    limitations: set[str],
    previous_checks: list[_AnchoredCheck],
):
    evidence_ids = {item.item_id for item in card.evidence_items}
    previous = {(check.field, check.claim): check.verdict for check in previous_checks}

    class GroundedReview(ReviewVerdict):
        decision: SkipJsonSchema[str] = "revise"
        issues: list[_ModelIssue]
        claim_checks: list[_AnchoredCheck] = Field(min_length=1)

        @model_validator(mode="before")
        @classmethod
        def merge_repeated_checks(cls, data):
            if isinstance(data, dict):
                # Ignore even malformed model decisions before inherited validation.
                # Use revise provisionally; routing below derives the actual value.
                data = {**data, "decision": "revise"}
                issues = data.get("issues")
                data = _scope_to_group(data, fields)
                issues = data.get("issues")
                if isinstance(issues, list) and not any(
                    isinstance(issue, dict) and issue.get("target") == "human" for issue in issues
                ):
                    data["escalate_reason"] = None
            return _merge_repeated_checks(data)

        @model_validator(mode="after")
        def check_grounding(self):
            if (self.card_id, self.round) != (card.card_id, card.round):
                raise ValueError("Review must match current card and round")
            checks = {(c.field, c.claim): c for c in self.claim_checks}
            if len(checks) != len(self.claim_checks):
                raise ValueError("The same claim was given conflicting verdicts")
            covered = set()
            for check in self.claim_checks:
                earlier = previous.get((check.field, check.claim))
                if earlier is not None and earlier != check.verdict:
                    raise ValueError("The same claim conflicts with a previously checked group")
                if not set(check.evidence_item_ids) <= evidence_ids:
                    raise ValueError("Unknown evidence_item_ids")
                if len(set(check.evidence_item_ids)) != len(check.evidence_item_ids):
                    raise ValueError("Duplicate evidence_item_ids")
                for source_id in check.source_ids:
                    if source_id not in fields:
                        raise ValueError("Unknown source unit")
                    if check.field not in {fields[source_id], "conditions"}:
                        raise ValueError("Claim field does not match source unit")
                    covered.add(source_id)
                if not set(check.limitation_quotes) <= limitations:
                    raise ValueError("Limitation must quote an existing card limitation exactly")
                if check.verdict != "partial" and check.limitation_quotes:
                    raise ValueError("Only partial claims use limitation_quotes")
            if covered != fields.keys():
                missing = sorted(fields.keys() - covered)
                raise ValueError(f"Every source unit must be checked; unchecked: {missing}")

            linked = set()
            for issue in self.issues:
                key = (issue.field, issue.claim)
                if issue.source != "llm":
                    raise ValueError("LLM issues must have source=llm")
                if issue.field != "format":
                    if key not in checks or checks[key].verdict == "supported":
                        raise ValueError("Issue must match a non-supported claim exactly")
                    linked.add(key)
                    if checks[key].verdict == "unsupported" and issue.severity == "minor":
                        raise ValueError("Unsupported claims require major or blocker issues")
                    if (
                        checks[key].verdict == "partial"
                        and not checks[key].limitation_quotes
                        and issue.severity == "minor"
                    ):
                        raise ValueError(
                            "Unqualified partial claims require major or blocker issues"
                        )
                if issue.target == "search":
                    if issue.issue_type != "evidence_gap":
                        raise ValueError("Search targets must be evidence gaps")
                    if not _SEARCH_HINT.fullmatch(issue.search_hint or ""):
                        raise ValueError(
                            "Search hints require source: <type>; find: <specific query>"
                        )
                    if issue.severity == "minor":
                        raise ValueError("Unresolved search requires major or blocker severity")
                elif issue.target == "human":
                    if issue.issue_type != "evidence_gap" or issue.severity == "minor":
                        raise ValueError("Human targets must be blocking evidence gaps")
                elif issue.issue_type == "evidence_gap":
                    raise ValueError("Evidence gaps require search or human")
            expected = {key for key, check in checks.items() if check.verdict != "supported"}
            if linked != expected:
                raise ValueError("Every partial/unsupported claim requires a matching issue")
            self.decision = _decision(self.issues)
            if self.decision == "escalate" and self.escalate_reason is None:
                raise ValueError(
                    "Human issues require an escalate_reason explaining the evidence gap"
                )
            return self

    return GroundedReview


class LLMReviewer:
    """Caller owns client and cumulative Budget; each call starts fresh context.

    Only bounded output-validation retries are allowed, including malformed JSON
    rejected by T3 before its schema validator. Transport/auth/budget failures
    propagate. No retries reset token or wall-clock usage. This is the LLM layer;
    its pass must still be combined with T2's rule result by the loop owner.
    """

    def __init__(
        self,
        client: LLMClient,
        *,
        profile: ReportProfile | None = None,
        max_retries: int = 1,
        max_units_per_group: int = 6,
    ):
        if type(max_retries) is not int or max_retries < 0:
            raise ValueError("max_retries must be a nonnegative integer")
        if type(max_units_per_group) is not int or max_units_per_group < 1:
            raise ValueError("max_units_per_group must be a positive integer")
        self.client = client
        self.profile = profile if profile is not None else ReportProfile()
        self.max_retries = max_retries
        self.max_units_per_group = max_units_per_group

    def review(self, card: Card, *, budget: Budget) -> ReviewVerdict:
        if not isinstance(card, (EvidenceCard, EvidenceCardV2)):
            raise TypeError("Use the T1 loop card from sage_vllm_daily.schemas")
        card.check_review_references(card.card_id)
        if (budget.card_id, budget.round) != (card.card_id, card.round):
            raise ValueError("Budget must match card_id and current round")
        if self.client.roles["review"].temperature != 0:
            raise ValueError("Review temperature must be zero")
        payload, fields, limitations = _input(card)
        system = (
            _PROMPT.read_text(encoding="utf-8")
            + "\nReportProfile (trusted application policy):\n"
            + self.profile.model_dump_json()
        )
        checks = []
        issues = []
        reasons = []
        for group, units in _groups(payload["units"], self.max_units_per_group):
            group_fields = {unit["source_id"]: fields[unit["source_id"]] for unit in units}
            schema = _response_schema(card, group_fields, limitations, checks)
            group_payload = {**payload, "group": group, "units": units}
            group_system = system + f"\nReview group {group}: cover only the supplied units."
            # A shallow client view shares transport, roles and the caller's trace,
            # without mutating its trace or closing its HTTP connection.
            group_client = copy(self.client)
            group_client.trace = _GroupTrace(self.client.trace, group)
            # One retry owner, including malformed JSON rejected before validation.
            harness = AgentHarness(group_client, max_retries=0)
            for attempt in range(self.max_retries + 1):
                try:
                    result = harness.run_structured(
                        "review",
                        group_system,
                        json.dumps(group_payload, ensure_ascii=False),
                        schema,
                        budget,
                    )
                    break
                except HarnessError as error:
                    if str(error) not in _RETRYABLE or attempt >= self.max_retries:
                        raise
                    group_system += (
                        "\nThe previous response failed output validation. Produce strict JSON; "
                        "check every unit in this group, evidence IDs, issue links and routing."
                    )
                    if error.details:
                        group_system += "\nValidation errors (location, type, rule): " + json.dumps(
                            error.details, ensure_ascii=False
                        )
            # Commit only a fully valid group. Failed attempts cannot leak checks,
            # issues or reasons into later groups or the final verdict.
            checks.extend(result.claim_checks)
            issues.extend(
                ReviewIssue.model_validate(
                    {**issue.model_dump(), "issue_id": f"{group}:{issue.issue_id}"}
                )
                for issue in result.issues
            )
            if result.decision == "escalate":
                reasons.append(result.escalate_reason)
        merged = _merge_repeated_checks({"claim_checks": [check.model_dump() for check in checks]})
        return ReviewVerdict(
            card_id=card.card_id,
            round=card.round,
            decision=_decision(issues),
            issues=issues,
            claim_checks=[
                ClaimCheck.model_validate(
                    {k: v for k, v in check.items() if k not in {"source_ids", "limitation_quotes"}}
                )
                for check in merged["claim_checks"]
            ],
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
