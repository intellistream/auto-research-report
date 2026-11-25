"""Choose the display lane, then apply only separately verified short prose."""

import re
from typing import Literal
from unicodedata import east_asian_width

from pydantic import Field

from sage_vllm_daily.contracts.base import Contract, NonEmptyText
from sage_vllm_daily.daily_report.adapter import adapt_cards
from sage_vllm_daily.daily_report.body_selection import _batches, _receive, fingerprint

FIELDS = ("problem", "optimization", "effects_and_limits")
BRIEF_HAN_TARGET = 220
_METHOD_CLAUSE = re.compile(r"[^。！？；;\n]+")
_METHOD_GATE = re.compile(
    r"(?:需|须)(?:要)?(?:显式|手动)(?:启用|开启)|默认仍走"
    r"|(?:关闭|启用|未提供|未设置|未配置|未启用|若|如果)[^，。；]{0,44}时"
    r"[^。；]{0,44}(?:拒绝|回退|仍走|仍用|不拆分)"
    r"|启用[^，。；]{1,40}时[^。；]{0,34}(?:改走|改用)"
    r"|^(?:非|其余|其他|否则)[^，。；]{0,28}(?:仍走|继续|回退)"
    r"|(?:及以上|及以下)[^，。；]{0,40}(?:不拆分|才|拆分到)"
    r"|暂留|保留为回退"
)
_SWITCH_DEFAULT = re.compile(r"开关[，,]\s*默认(?:开启|启用|关闭|禁用)")
_PROBLEM_CONTEXT = re.compile(r"(?:采用|使用|启用|关闭)[^，。；]{2,28}(?:布局|格式|开关)(?=的)")


class LayoutDecision(Contract):
    id: NonEmptyText
    lane: Literal["main", "brief"]
    reason: NonEmptyText = Field(max_length=160)
    status: Literal["judged", "unresolved"] = "judged"
    brief_outcome: Literal["compressed", "source_unverified", "compression_unverified"] | None = (
        Field(
            default=None,
            exclude_if=lambda value: value is None,
        )
    )


class LayoutPlan(Contract):
    input_sha256: NonEmptyText
    decisions: list[LayoutDecision]


def layout_rows(batch):
    return [
        {
            "id": card.card_id,
            "chapter": card.content.chapter,
            "title": card.content.title_zh,
            "problem": card.content.problem,
            "optimization": card.content.optimization,
            "effects_and_limits": card.content.effects_and_limits,
        }
        for card in adapt_cards(batch)
        if card.source_type != "paper"
        and card.content.body is None
        and (not card.needs_review or card.content.reader_checked)
    ]


def display_columns(text):
    return sum(2 if east_asian_width(char) in {"W", "F"} else 1 for char in text)


def brief_columns(row):
    """Approximate the line space of the three fields in half-width columns."""
    return sum(display_columns(row[field]) for field in FIELDS)


def fits_brief(row):
    return brief_columns(row) <= 2 * BRIEF_HAN_TARGET


def brief_scope_clauses(field, text):
    """Preserve explicit scope in the corresponding field of the checked draft."""
    if field == "problem":
        return list(dict.fromkeys(_PROBLEM_CONTEXT.findall(text)))
    clauses = []
    for match in _METHOD_CLAUSE.finditer(text):
        clause = match[0].strip()
        if _METHOD_GATE.search(clause):
            clauses.append(clause)
        else:
            clauses.extend(_SWITCH_DEFAULT.findall(clause))
    return list(dict.fromkeys(clauses))


def missing_brief_conditions(draft, conditions):
    """Allow line-spacing changes while keeping the action and its condition together."""
    missing = {}
    for field, clauses in conditions.items():
        text = "".join(draft[field].split())
        if absent := [clause for clause in clauses if "".join(clause.split()) not in text]:
            missing[field] = absent
    return missing


def _decision(row, answer, *, allow_compression):
    result = LayoutDecision.model_validate(answer)
    if result.status != "judged" or result.brief_outcome is not None:
        raise ValueError("Only the program can record an unresolved layout")
    if result.lane == "brief" and not allow_compression and not fits_brief(row):
        raise ValueError("The checked prose is too long for a brief paragraph")
    return result


def plan_layout(rows, ask, *, shorten=None, verified_ids=None):
    """Resolve editorial intent before attempting the size-constrained rewrite."""
    decisions = {}
    phase = "report_layout_editorial" if shorten is not None else "report_layout"
    by_request_id = {f"r{index}": row["id"] for index, row in enumerate(rows, 1)}
    request_rows = (
        [{**row, "id": request_id} for request_id, row in zip(by_request_id, rows, strict=True)]
        if shorten is not None
        else rows
    )
    for batch in _batches(request_rows, 8, 16_000):
        decisions.update(
            _receive(
                ask,
                phase,
                batch,
                lambda row, answer: _decision(row, answer, allow_compression=shorten is not None),
            )
        )
    if shorten is not None:
        decisions = {
            by_request_id[request_id]: decision.model_copy(update={"id": by_request_id[request_id]})
            for request_id, decision in decisions.items()
        }
    for row in rows:
        card_id = row["id"]
        decision = decisions.get(card_id)
        if decision is None or decision.lane != "brief":
            continue
        if verified_ids is not None and card_id not in verified_ids:
            decisions[card_id] = decision.model_copy(
                update={"lane": "main", "brief_outcome": "source_unverified"}
            )
        elif not fits_brief(row) and shorten is not None:
            update = (
                {"brief_outcome": "compressed"}
                if shorten(row)
                else {
                    "lane": "main",
                    "brief_outcome": "compression_unverified",
                }
            )
            decisions[card_id] = decision.model_copy(update=update)
    return LayoutPlan(
        input_sha256=fingerprint(rows),
        decisions=[
            decisions[row["id"]]
            if row["id"] in decisions
            else LayoutDecision(
                id=row["id"],
                lane="main",
                reason="分栏回执未通过，沿用三栏展示。",
                status="unresolved",
            )
            for row in rows
        ],
    )


def apply_layout(batch, rows, plan, *, shortened=None):
    shortened = shortened or {}
    by_id = {item.id: item for item in plan.decisions}
    if (
        plan.input_sha256 != fingerprint(rows)
        or len(by_id) != len(plan.decisions)
        or by_id.keys() != {row["id"] for row in rows}
        or shortened.keys()
        != {item.id for item in plan.decisions if item.brief_outcome == "compressed"}
        or any(
            by_id[card_id].lane != "brief"
            or set(fields) != set(FIELDS)
            or any(not isinstance(value, str) or not value.strip() for value in fields.values())
            for card_id, fields in shortened.items()
        )
        or any(
            by_id[row["id"]].status != "judged" or not fits_brief(shortened.get(row["id"], row))
            for row in rows
            if by_id[row["id"]].lane == "brief"
        )
    ):
        raise ValueError("Report layout does not match the checked display entries")
    for raw in batch.cards:
        card_id = raw["card_id"] if "card_id" in raw else raw["event"]["event_id"]
        if card_id in by_id:
            raw["display_content"].update(
                shortened.get(card_id, {}), presentation=by_id[card_id].lane
            )
    for card in batch.pending_cards:
        if card.card_id in by_id:
            card.content = card.content.model_copy(
                update={
                    **shortened.get(card.card_id, {}),
                    "presentation": by_id[card.card_id].lane,
                }
            )
