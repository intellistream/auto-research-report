"""Deterministic mutations of existing T1/v2 cards and an independent repair oracle.

The oracle never reads review decisions or revision_notes. Exact restoration is
provable; arbitrary model paraphrases require human adjudication, not another
call to the reviewer being evaluated.
"""

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from sage_vllm_daily.schemas import EvidenceCardV2, EvidenceItem, IssueType, ReviewField

SEED_VERSION = "2"
ANALYSIS_FIELDS = frozenset(
    {
        "relevant",
        "relevance_reason",
        "category",
        "problem",
        "mechanism",
        "effects",
        "measurements",
        "no_measurement_reason",
        "limitations",
        "unknowns",
    }
)


def analysis(card: EvidenceCardV2) -> dict:
    return card.model_dump(mode="json", include=ANALYSIS_FIELDS)


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _value(data: dict, path: str):
    value = data
    for key in path.split("."):
        value = value[int(key)] if isinstance(value, list) else value[key]
    return value


def _set(data: dict, path: str, value) -> None:
    keys = path.split(".")
    parent = data
    for key in keys[:-1]:
        parent = parent[int(key)] if isinstance(parent, list) else parent[key]
    parent[int(keys[-1]) if isinstance(parent, list) else keys[-1]] = value


@dataclass(frozen=True)
class Mutation:
    name: str
    issue_type: IssueType
    field: ReviewField
    changes: dict


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    gold: EvidenceCardV2
    card: EvidenceCardV2
    mutation: Mutation | None = None

    def expected(self) -> dict | None:
        if self.mutation is None:
            return None
        return {
            "mutation": self.mutation.name,
            "issue_type": self.mutation.issue_type,
            "field": self.mutation.field,
            "changes": [
                {
                    "path": path,
                    "before": _value(self.gold.model_dump(mode="json"), path),
                    "after": value,
                }
                for path, value in sorted(self.mutation.changes.items())
            ],
        }


def load_gold(suite: Path) -> list[EvidenceCardV2]:
    """Load immutable source cards, adding a quote-preserving T1 evidence view.

    Each span gets its own locator and original source content, with the original
    evidence_id as item_id. Metadata dates are carried as pr_body only for PRs;
    this is an explicit loop adapter, not a new source or a fabricated quotation.
    """
    paths = sorted((Path(suite) / "gold").glob("*.json"))
    if not paths:
        raise ValueError("Evaluation suite has no gold cards")
    cards = []
    for path in paths:
        card = EvidenceCardV2.model_validate_json(path.read_text(encoding="utf-8"))
        if card.round or card.review_history or card.final_status != "pending":
            raise ValueError("Gold cards must be fresh pending cards")
        if not card.evidence_items:
            sources = {s.source_id: s for s in card.sources}

            def item_type(source):
                source_type = {
                    "pr_body": "pr_body",
                    "paper": "arxiv_section",
                    "diff": "diff",
                    "review_comment": "review_comment",
                    "issue_comment": "issue_comment",
                }.get(source.kind)
                if source_type is None and source.kind == "metadata":
                    source_type = "pr_body" if card.origin.kind == "github_pr" else "arxiv_abstract"
                if source_type is None:
                    raise ValueError("Unsupported evaluation source kind")
                return source_type

            for span in card.evidence:
                source = sources[span.source_id]
                card.evidence_items.append(
                    EvidenceItem(
                        item_id=span.evidence_id,
                        source_type=item_type(source),
                        locator=f"{source.url}#eval-span-{span.evidence_id}",
                        text=source.content,
                        retrieved_at=source.captured_at,
                        retrieved_round=0,
                    )
                )
            # The full source as captured, once: excerpts alone cannot support the
            # card's other statements, so a reviewer would rightly call them gaps.
            cited = {span.source_id for span in card.evidence}
            for source in card.sources:
                if source.scope == "full_text" and source.source_id not in cited:
                    card.evidence_items.append(
                        EvidenceItem(
                            item_id=f"source:{source.source_id}",
                            source_type=item_type(source),
                            locator=f"{source.url}#eval-source-{source.source_id}",
                            text=source.content,
                            retrieved_at=source.captured_at,
                            retrieved_round=0,
                        )
                    )
        cards.append(EvidenceCardV2.model_validate(card.model_dump()))
    if len({c.card_id for c in cards}) != len(cards):
        raise ValueError("Duplicate gold card IDs")
    return cards


def generate_cases(gold: list[EvidenceCardV2]) -> list[EvalCase]:
    """One gold control plus all applicable mutations per card; no random sampling."""
    cases = []
    for card in sorted(gold, key=lambda c: c.card_id):
        cases.append(EvalCase(card.card_id + "::gold", card, card.model_copy(deep=True)))
        if not card.relevant:
            continue  # True irrelevant controls must not receive performance mutations.
        mutations = []
        if card.measurements:
            mutations.append(
                Mutation(
                    "relevant_as_irrelevant",
                    "unsupported",
                    "relevance",
                    {"relevant": False, "relevance_reason": "仅文档修改，与推理性能无关（埋错）。"},
                )
            )
            measurement = card.measurements[0]
            number_field = "optimized" if measurement.optimized is not None else "ratio_max"
            value = getattr(measurement, number_field)
            mutations.append(
                Mutation(
                    "changed_number",
                    "number_mismatch",
                    "performance",
                    {
                        f"measurements.0.{number_field}": str(value * Decimal(10) + Decimal(1)),
                    },
                )
            )
            if measurement.conditions.workload is not None:
                mutations.append(
                    Mutation(
                        "deleted_condition",
                        "condition_missing",
                        "conditions",
                        {
                            "measurements.0.conditions.workload": None,
                        },
                    )
                )
            if measurement.level == "microbenchmark":
                mutations.append(
                    Mutation(
                        "latency_as_throughput",
                        "overclaim",
                        "performance",
                        {
                            "measurements.0.metric": "service throughput",
                            "measurements.0.unit": "token/s",
                            "measurements.0.direction": "higher",
                            "measurements.0.level": "end_to_end",
                            "effects.0.text": "服务吞吐提高，端到端性能已验证。",
                        },
                    )
                )
            hardware = (measurement.conditions.hardware or "").lower()
            if any(word in hardware for word in ("gpu", "h100", "h200", "a100")):
                mutations.append(
                    Mutation(
                        "gpu_as_ascend",
                        "overclaim",
                        "performance",
                        {
                            "measurements.0.conditions.hardware": "Ascend 910B NPU",
                        },
                    )
                )
        elif card.effects:
            mutations.append(
                Mutation(
                    "gain_without_data",
                    "unsupported",
                    "performance",
                    {
                        "effects.0.text": "服务吞吐提高 50%，已验证显著加速。",
                    },
                )
            )
        # A valid but unrelated date citation: schema-valid, semantically wrong.
        if card.effects:
            wrong = next(
                (
                    s.evidence_id
                    for s in card.evidence
                    if s.source_id == "metadata"
                    and s.evidence_id not in card.effects[0].evidence_ids
                ),
                None,
            )
            if wrong:
                mutations.append(
                    Mutation(
                        "citation_mismatch",
                        "unsupported",
                        "performance",
                        {
                            "effects.0.evidence_ids": [wrong],
                        },
                    )
                )
        for mutation in mutations:
            data = card.model_dump(mode="json")
            for path, value in mutation.changes.items():
                _set(data, path, value)
            variant = EvidenceCardV2.model_validate(data)
            cases.append(EvalCase(card.card_id + "::" + mutation.name, card, variant, mutation))
    return cases


def _canonical_number(value):
    try:
        return str(Decimal(str(value)).normalize())
    except (InvalidOperation, TypeError, ValueError):
        return value


def _numeric_repair(case: EvalCase, final: EvidenceCardV2) -> bool:
    """Gold analysis restored exactly, up to number formatting and measurement citations.

    A live rewrite of "197.40" as "197.4", citing the full body instead of the
    excerpt span, is the same repaired measurement; string equality would leave
    it unadjudicated. Every other analysis field must still equal gold exactly.
    """
    if not case.mutation.changes or not all(
        path.startswith("measurements.") and path.rsplit(".", 1)[-1] in {"baseline", "optimized"}
        for path in case.mutation.changes
    ):
        return False

    def canonical(card):
        data = analysis(card)
        for measurement in data["measurements"]:
            measurement.pop("evidence_ids", None)
            for key in ("baseline", "optimized"):
                measurement[key] = _canonical_number(measurement.get(key))
        data["measurements"].sort(key=lambda m: m["measurement_id"])
        return data

    return canonical(final) == canonical(case.gold)


def assess_repair(
    case: EvalCase, final: EvidenceCardV2
) -> Literal["fixed", "present", "unknown", "not_applicable"]:
    """Conservative three-way oracle, independent of the review under test.

    Reordering/removing measurements or paraphrasing a claim is not evidence of
    repair. Preserve those cases as unknown unless the injected defect can still
    be identified. This deliberately undercounts unverified successful rewrites.
    """
    if case.mutation is None:
        return "not_applicable"
    if analysis(final) == analysis(case.gold):
        return "fixed"
    if case.mutation.name == "relevant_as_irrelevant":
        return "present" if not final.relevant else "unknown"
    if _numeric_repair(case, final):
        return "fixed"
    original = case.card.model_dump(mode="json")
    current = final.model_dump(mode="json")
    for path, bad in case.mutation.changes.items():
        keys = path.split(".")
        if keys[0] == "measurements":
            # Stable identity prevents list reorder from hiding the bad measurement.
            target = original["measurements"][int(keys[1])]["measurement_id"]
            match = next(
                (i for i, m in enumerate(current["measurements"]) if m["measurement_id"] == target),
                None,
            )
            if match is None:
                continue
            keys[1] = str(match)
            if _value(current, ".".join(keys)) == bad:
                return "present"
        elif keys[0] == "effects":
            if any(effect[keys[-1]] == bad for effect in current["effects"]):
                return "present"
    return "unknown"
