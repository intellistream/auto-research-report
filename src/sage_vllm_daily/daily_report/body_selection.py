"""Decide what goes into today's PR正文 after evidence review."""

import hashlib
import json
from collections import Counter
from decimal import Decimal
from typing import Literal

from pydantic import Field

from sage_vllm_daily.agents.harness import HarnessError
from sage_vllm_daily.contracts.base import Contract, NonEmptyText
from sage_vllm_daily.daily_report.prose import _STANDALONE_NUMBER, _numeric_literals
from sage_vllm_daily.operators.search.editorial import POLICY_V2, historical_matches
from sage_vllm_daily.operators.search.screen_input import prepare

Action = Literal["include", "merge", "supplement", "ledger"]


class EvidenceDecision(Contract):
    id: NonEmptyText
    action: Literal["consider", "supplement", "ledger"]
    reason: NonEmptyText = Field(max_length=220)
    claim: str = Field(default="", max_length=520)
    evidence: list[str] = Field(default_factory=list, max_length=4)
    boundary: str = Field(default="", max_length=400)


class DayDecision(Contract):
    id: NonEmptyText
    action: Action
    reason: NonEmptyText = Field(max_length=220)
    target: str = ""


class BodyDecision(DayDecision):
    claim: str = ""
    evidence: list[dict] = Field(default_factory=list)
    prior_record_ids: list[str] = Field(default_factory=list)
    boundary: str = ""


class BodyPlan(Contract):
    policy: Literal["body-selection-v1"] = "body-selection-v1"
    input_sha256: NonEmptyText
    decisions: list[BodyDecision]


def make_row(card_id, repository, number, title, sources, history):
    """Project only locatable primary evidence; retain exact offsets for the receipt."""
    record_id = f"github:pull:{repository}:{number}"
    body = "\n".join(source["text"] for source in sources if source["kind"] == "pr_body")
    matches = historical_matches({"record_id": record_id}, body, history, POLICY_V2)
    body_sha = hashlib.sha256(body.encode()).hexdigest()
    evidence = []
    room = {"pr_body": 5200, "diff": 2200}
    partial = False
    for source in sources:
        kind, raw = source["kind"], source["text"]
        if kind not in room or not raw.strip():
            continue
        screen = prepare(
            raw, repository, budget=room[kind], source_complete=not source["truncated"]
        )
        room[kind] -= screen.selected_chars
        partial |= screen.truncated or source["truncated"]
        evidence.extend(
            {
                "id": f"{source['source_id']}:{s.segment_id}",
                "source_id": source["source_id"],
                "kind": kind,
                "text": s.text,
                "start": s.start,
                "end": s.end,
                "sha256": s.sha256,
            }
            for s in screen.segments
        )
    return {
        "id": card_id,
        "record_id": record_id,
        "title": title,
        "partial": partial,
        "same_reported_body": any(
            p.record_id == record_id and p.body_sha256 == body_sha for p in matches
        ),
        "prior_incomplete": len(matches) > 6 or any(len(p.summary) > 1400 for p in matches),
        "prior": [
            {"record_id": p.record_id, "day": p.day.isoformat(), "summary": p.summary[:1400]}
            for p in matches[:6]
        ],
        "evidence": evidence,
    }


def fingerprint(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def validate_plan(plan, rows):
    if plan.input_sha256 != fingerprint(rows):
        raise ValueError("Body selection does not match the eligible cards and evidence")
    decisions = {d.id: d for d in plan.decisions}
    if len(decisions) != len(plan.decisions) or decisions.keys() != {row["id"] for row in rows}:
        raise ValueError("Body selection must account for each eligible PR once")
    for row in rows:
        decision = decisions[row["id"]]
        if any(citation not in row["evidence"] for citation in decision.evidence):
            raise ValueError("Body selection cites missing or changed evidence")
        if decision.action in {"include", "merge"} and not (
            decision.claim.strip() and decision.evidence
        ):
            raise ValueError("Body contribution is missing its claim or evidence")
        if decision.action in {"include", "merge"} and _prior_gap(row, decision.evidence):
            raise ValueError("Body contribution is missing novelty evidence")
        if decision.action in {"include", "merge"}:
            _check_claim(decision.claim, decision.evidence)
        if decision.action == "merge":
            target = decisions.get(decision.target)
            if target is None or target.action != "include":
                raise ValueError("Body merge target was not admitted")
        elif decision.target:
            raise ValueError("Only a merge may carry a target")
    return decisions


def _batches(rows, max_rows, max_bytes):
    batch, size = [], 0
    for row in rows:
        weight = len(json.dumps(row, ensure_ascii=False).encode())
        if batch and (len(batch) >= max_rows or size + weight > max_bytes):
            yield batch
            batch, size = [], 0
        batch.append(row)
        size += weight
    if batch:
        yield batch


def _receive(ask, phase, batch, validate):
    results = {}
    pending = batch
    for attempt in range(2):
        if not pending:
            break
        try:
            reply = ask(phase, [{**row, "retry": True} for row in pending] if attempt else pending)
            answers = reply["decisions"]
            if not isinstance(answers, list):
                raise ValueError("Expected decisions")
        except (HarnessError, KeyError, TypeError, ValueError):
            answers = []
        ids = Counter(
            answer["id"]
            for answer in answers
            if isinstance(answer, dict) and isinstance(answer.get("id"), str)
        )
        by_id = {
            a["id"]: a
            for a in answers
            if isinstance(a, dict) and isinstance(a.get("id"), str) and ids[a["id"]] == 1
        }
        for row in pending:
            card_id = row["id"]
            if card_id not in by_id:
                continue
            try:
                results[card_id] = validate(row, by_id[card_id])
            except ValueError:
                continue
        pending = [row for row in pending if row["id"] not in results]
    return results


def _prior_gap(row, evidence):
    if row["prior_incomplete"]:
        return "往期证据未完整覆盖，需要核对是否已报道。"
    if row["same_reported_body"] and all(item["kind"] == "pr_body" for item in evidence):
        return "当前正文与往期取材相同，需要另找版本或新增证据。"
    return ""


def _numbers(text):
    # Wording may move a minus sign into “下降” or repeat a unit on both ends of a range.
    # The second pass checks the sign, unit, and conditions against the cited excerpt.
    return {
        abs(Decimal(token.rstrip("%"))) for token in _numeric_literals(text, _STANDALONE_NUMBER)
    }


def _check_claim(claim, cited):
    if not _numbers(claim) <= _numbers("\n".join(item["text"] for item in cited)):
        raise ValueError("Claim includes a number absent from its primary evidence")


def _evidence_decision(row, raw):
    reply = EvidenceDecision.model_validate(raw)
    by_id = {s["id"]: s for s in row["evidence"]}
    if len(set(reply.evidence)) != len(reply.evidence) or set(reply.evidence) - by_id.keys():
        raise ValueError("Invalid evidence IDs")
    cited = [by_id[key] for key in reply.evidence]
    if reply.action == "consider" and not (reply.claim.strip() and cited):
        raise ValueError("A contribution needs a claim and primary evidence")
    if reply.action == "consider":
        _check_claim(reply.claim, cited)
    action, reason = reply.action, reply.reason
    if action == "consider" and (gap := _prior_gap(row, cited)):
        action, reason = "supplement", gap
    return BodyDecision(
        id=reply.id,
        action="include" if action == "consider" else action,
        reason=reason,
        claim=reply.claim,
        evidence=cited,
        boundary=reply.boundary,
        prior_record_ids=list(dict.fromkeys(p["record_id"] for p in row["prior"])),
    )


def _day_decision(row, raw):
    reply = DayDecision.model_validate(raw)
    if (reply.action == "merge") != bool(reply.target) or reply.target == row["id"]:
        raise ValueError("Merge needs a distinct target")
    return reply


def select_body(rows, ask):
    evidence_decisions = {}
    visible = [row for row in rows if row["evidence"]]
    for batch in _batches(visible, 6, 32_000):
        evidence_decisions.update(_receive(ask, "body-evidence", batch, _evidence_decision))
    candidates = []
    for row in rows:
        decision = evidence_decisions.get(row["id"])
        if decision is None:
            decision = BodyDecision(
                id=row["id"],
                action="supplement",
                reason="正文证据回执缺失或未通过校验。"
                if row["evidence"]
                else "缺少可定位的 PR 正文或 diff。",
            )
            evidence_decisions[decision.id] = decision
        if decision.action == "include":
            candidates.append(
                {
                    "id": decision.id,
                    "record_id": row["record_id"],
                    "title": row["title"],
                    "claim": decision.claim,
                    "reason": decision.reason,
                    "boundary": decision.boundary,
                    "prior_record_ids": decision.prior_record_ids,
                }
            )
    # Each model call sees every proposed contribution, including possible merge targets.
    day_decisions = {}
    if candidates:
        # Small answer batches keep response size bounded while preserving whole-day context.
        def judge_day(phase, batch):
            return ask(
                phase,
                {
                    "catalog": candidates,
                    "decide_ids": [row["id"] for row in batch],
                    "cited_evidence": {row["id"]: row["cited_evidence"] for row in batch},
                    "retry": bool(batch[0].get("retry")),
                },
            )

        reviewed = [
            {
                **row,
                "cited_evidence": [
                    {"kind": s["kind"], "text": s["text"]}
                    for s in evidence_decisions[row["id"]].evidence
                ],
            }
            for row in candidates
        ]
        for batch in _batches(reviewed, 8, 28_000):
            day_decisions.update(_receive(judge_day, "body-day", batch, _day_decision))
    for row in candidates:
        decision = evidence_decisions[row["id"]]
        final = day_decisions.get(decision.id)
        target = day_decisions.get(final.target) if final and final.action == "merge" else None
        if final is None or (
            final.action == "merge" and (not target or target.action != "include")
        ):
            decision.action = "supplement"
            decision.reason = "同日正文回执缺失，或合并目标未入选。"
        else:
            decision.action, decision.reason, decision.target = (
                final.action,
                final.reason,
                final.target,
            )
    return BodyPlan(
        input_sha256=fingerprint(rows),
        decisions=[evidence_decisions[row["id"]] for row in rows],
    )
