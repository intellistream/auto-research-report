"""Production writer tested through the real OpenAI transport protocol, offline."""

import copy
import json

import httpx
import pytest
import test_card_report_content as content_fixtures

from sage_vllm_daily.agents import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.report.write_content import WriteReportCards, valid_writing_receipt

card = content_fixtures.card


def reference_rows(payload):
    data = json.loads(payload["messages"][1]["content"])
    return data.get("source", data)["prose"]


def readable_request(payload):
    """Legacy fixture assertions inspect resolved input; HTTP remains span-only."""
    rows = reference_rows(payload)
    refs = {
        r["span_id"]: {"source_id": r["source_id"], "quote": r["text"]}
        for r in rows
        if "span_id" in r
    }

    def visit(v):
        if isinstance(v, list):
            return [visit(x) for x in v]
        if isinstance(v, dict):
            if set(v) == {"span_id"}:
                return refs.get(v["span_id"], v)
            return {k: visit(x) for k, x in v.items()}
        return v

    out = copy.deepcopy(payload)
    data = visit(json.loads(payload["messages"][1]["content"]))
    if "required_groups" in data:
        from sage_vllm_daily.editorial.object_review import field_target

        data["required_targets"] = [
            {"target": field_target(g, k), "text": v}
            for g in data["required_groups"]
            for k, v in g["fields"].items()
        ]
        data["mechanisms"] = [
            {
                "unit_id": g["target"].removeprefix("unit:"),
                **{k: v for k, v in g["fields"].items() if k != "unit"},
            }
            for g in data["required_groups"]
            if "subject" in g["fields"]
        ]
    out["messages"][1]["content"] = json.dumps(data)
    return out


def wire_reply(payload, result):
    """Encode fixture intentions in the actual production wire protocol."""
    rows = reference_rows(payload)
    if not any("span_id" in r for r in rows):
        return result

    def visit(v):
        if isinstance(v, list):
            return [visit(x) for x in v]
        if isinstance(v, dict):
            if set(v) == {"source_id", "quote"}:
                found = next(
                    (
                        r["span_id"]
                        for r in rows
                        if r["source_id"] == v["source_id"] and v["quote"] in r["text"]
                    ),
                    "invalid-span",
                )
                return {"span_id": found}
            return {k: visit(x) for k, x in v.items()}
        return v

    result = visit(copy.deepcopy(result))
    data = json.loads(payload["messages"][1]["content"])
    if "checks" in result and "required_groups" in data:
        from sage_vllm_daily.editorial.object_review import field_target

        expected = {field_target(g, k) for g in data["required_groups"] for k in g["fields"]}
        checks = {c["target"]: c for c in result["checks"]}
        if len(result["checks"]) != len(expected) or checks.keys() != expected:
            result.pop("checks")
            result["groups"] = []  # Preserve invalid-coverage fixture intent on the new wire.
            return result
        result["groups"] = [
            {
                "target": g["target"],
                "unsupported_fields": [
                    k for k in g["fields"] if not checks[field_target(g, k)]["supported"]
                ],
                "reason": next(
                    (
                        checks[field_target(g, k)]["reason"]
                        for k in g["fields"]
                        if not checks[field_target(g, k)]["supported"]
                    ),
                    result["checks"][0]["reason"],
                ),
                "source_refs": checks[field_target(g, next(iter(g["fields"])))]["source_refs"],
            }
            for g in data["required_groups"]
        ]
        result.pop("checks")
    if "contexts" in result:
        contexts = {c["context_id"]: c for c in result["contexts"]}
        units = [
            u
            for k in ("qualitative_findings", "comparisons", "numeric_measurements", "mechanisms")
            for u in result.get(k, [])
        ]
        if {u["context_id"] for u in units} != contexts.keys():
            return result
        for unit in units:
            ctx = contexts[unit.pop("context_id")]
            if ctx.get("conditions"):
                unit["conditions"] = [*ctx["conditions"], *unit.get("conditions", [])]
            unit["version_boundary"] = ctx.get("version_boundary")
        result.pop("contexts")
    if "AtomicBehavior" in payload["messages"][0]["content"] and "qualitative_findings" in result:
        result.setdefault("mechanisms", [])
        for m in result["mechanisms"]:
            m["action"] = m.pop("after", None) or m.get("outcome") or m.get("before")
            m.pop("before", None)
            m.pop("outcome", None)
        if '"title": "QualitativeExtraction"' in payload["messages"][0]["content"]:
            for u in result.pop("qualitative_findings", []):

                def fact(text):
                    return {"text": text, "source_refs": u["source_refs"]}

                result["mechanisms"].append(
                    {
                        "unit_id": u["unit_id"],
                        "version_boundary": u.get("version_boundary"),
                        "behavior_role": "proposal",
                        "subject": fact(u["subject"]),
                        "action": fact(u["predicate"]),
                        "triggers": [fact(t) for t in u.get("conditions", [])],
                        "boundaries": [fact(t) for t in u.get("caveats", [])],
                    }
                )
            result["qualitative_findings"] = []
    return result


def protocol_response(payload):
    data = json.loads(payload["messages"][1]["content"])
    system = payload["messages"][0]["content"]
    if "只写简短中文引言" in system:
        return {
            "text": "此项修改提出复用缓冲区以减少重复拷贝。"
            if "latency" in str(data)
            else "此项提案针对重复的 KV 传输。"
        }
    source = data.get("source", data)
    source_id = source["prose"][0]["source_id"]
    quote = source["prose"][0]["text"]
    refs = [{"source_id": source_id, "quote": quote}]
    if "反向覆盖审查" in system:
        return {
            "source_checks": [
                {
                    "target": t["target"],
                    "covered": True,
                    "unit_ids": [
                        u["unit_id"]
                        for u in data["packet"]["units"]
                        if any(
                            r["source_id"] == t["source_id"]
                            and (
                                t.get("table") or r["quote"] in t["text"] or t["text"] in r["quote"]
                            )
                            for r in u["source_refs"]
                        )
                    ],
                    "reason": "此段事实对应单元完整保留。",
                }
                for t in data["source_targets"]
            ]
        }
    if "独立语义审查" in system:
        targets = [t["target"] for t in data["required_targets"]]
        return {
            "checks": [
                {
                    "target": t,
                    "supported": True,
                    "reason": "源文明确记载，保留测量范围及限制。",
                    "source_refs": refs,
                }
                for t in targets
            ],
            "coverage_complete": True,
            "coverage_reason": "覆盖所提供的结果和全部限制。",
            "omissions": [],
        }
    if "latency changed" in quote:
        extra_conditions = []
        for row in source["prose"]:
            if row["text"].startswith("SYNTHETIC supplementary fixture"):
                refs.append({"source_id": row["source_id"], "quote": row["text"]})
                extra_conditions.append(
                    "合成补充材料：synthetic GPU、synthetic model、synthetic workload；基线fixture-before，并非真实基准"
                )
        return {
            "contexts": [
                {
                    "context_id": "micro",
                    "conditions": ["孤立微基准", *extra_conditions],
                    "version_boundary": "PR仍处于打开状态。",
                }
            ],
            "qualitative_findings": [],
            "numeric_measurements": [],
            "comparisons": [
                {
                    "unit_id": "latency",
                    "context_id": "micro",
                    "subject": "内核",
                    "metric": "耗时",
                    "baseline": {
                        "label": "原方案",
                        "value": {"value": "100", "unit": "us", "origin": "observed"},
                    },
                    "candidate": {
                        "label": "复用缓冲区",
                        "value": {"value": "80", "unit": "us", "origin": "observed"},
                    },
                    "caveats": ["未提供端到端吞吐、真实模型负载或Ascend结果。"],
                    "source_refs": refs,
                }
            ],
        }
    return {
        "contexts": [{"context_id": "proposal", "conditions": [], "version_boundary": None}],
        "comparisons": [],
        "numeric_measurements": [],
        "qualitative_findings": [
            {
                "unit_id": "proposal",
                "context_id": "proposal",
                "subject": "KV传输去重",
                "metric": "结果",
                "predicate": "提议在传输前去除完全包含的范围",
                "caveats": ["无计时测量或硬件验证"],
                "source_refs": refs,
            }
        ],
    }


@pytest.fixture
def writing_client():
    requests = []

    def handle(request):
        payload = json.loads(request.content)
        requests.append(payload)
        result = wire_reply(payload, protocol_response(readable_request(payload)))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(result)}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 30},
            },
        )

    with LLMClient(
        ModelConfig("https://offline.invalid/v1", "fake-qwen", max_tokens=6000),
        transport=httpx.MockTransport(handle),
        api_key="test-key",
    ) as client:
        client.requests = requests
        yield client


def passed(card):
    card.final_status, card.review_status = "passed", "auto_passed"
    return card


def test_producer_creates_bound_body_and_reuses_receipt(card, writing_client):
    assert card.report_content is None
    original = passed(card).model_dump(mode="json")
    batch = WriteReportCards(client=writing_client).execute({"cards": [card]})
    result = batch["cards"][0]
    receipt = batch["writing_audit"][0]
    assert receipt["status"] == "written", receipt
    assert len(writing_client.requests) == 4
    assert "100 us" in result.report_content.text and "80 us" in result.report_content.text
    assert "孤立微基准" in result.report_content.text
    assert "未提供端到端吞吐、真实模型负载或Ascend结果。" in result.report_content.text
    assert result.analysis.model_dump(mode="json") == original["analysis"]
    assert result.final_status == "passed"
    assert valid_writing_receipt(result, receipt)
    WriteReportCards(client=writing_client).execute(batch)
    assert batch["writing_audit"][0]["status"] == "reused"
    assert len(writing_client.requests) == 4
    receipt["body_digest"] = "0" * 64
    assert not valid_writing_receipt(result, receipt)


@pytest.mark.parametrize("invalid", ["基线", "50% 至 525%", "约 100", "8P+8D"])
def test_writer_retries_malformed_extraction_with_same_evidence(
    card, writing_client, monkeypatch, invalid
):
    real = protocol_response

    def respond(payload):
        result = real(payload)
        if len(writing_client.requests) == 1:
            result["comparisons"][0]["baseline"]["value"]["value"] = invalid
        return result

    monkeypatch.setattr("test_production_writer.protocol_response", respond)
    result = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    receipt = result["writing_audit"][0]
    first, second = writing_client.requests[:2]
    assert first["messages"][1] == second["messages"][1]
    assert "单个十进制数" in second["messages"][0]["content"]
    assert "comparisons.0.baseline.value.value" in second["messages"][0]["content"]
    assert receipt["attempts"][0]["error_type"] == "ValidationError"
    assert receipt["attempts"][0]["validation_errors"][0]["type"] == "decimal_parsing"
    assert "input" not in receipt["attempts"][0]["validation_errors"][0]
    assert receipt["calls"] == 5
    assert valid_writing_receipt(result["cards"][0], receipt)


def test_paper_extraction_requires_separate_problem_and_method_roles():
    from pydantic import ValidationError

    from sage_vllm_daily.operators.report.write_content import PaperExtraction

    data = {
        "contexts": [{"context_id": "paper"}],
        "qualitative_findings": [
            {
                "unit_id": "background",
                "context_id": "paper",
                "subject": "系统架构",
                "metric": "机制",
                "predicate": "研究拆分预填充与解码。",
                "source_refs": [{"source_id": "paper", "quote": "disaggregated architecture"}],
            }
        ],
        "comparisons": [],
        "numeric_measurements": [],
        "mechanisms": [],
    }
    # Missing source support is not a reason to invent a problem or method.
    assert PaperExtraction.model_validate(data).mechanisms == []
    with pytest.raises(ValidationError, match="paper_three_paragraph_roles_missing"):
        PaperExtraction.model_validate(
            data, context={"paper_required_fields": ["problem", "method"]}
        )


def test_paper_writer_retries_missing_reviewed_roles_without_publishing(card, writing_client):
    from sage_vllm_daily.schemas import ClaimCheck, PaperEvent, ReviewVerdict

    original = card.event
    card.event = PaperEvent(
        event_id="arxiv:2407.00079@v1",
        arxiv_id="2407.00079",
        version="v1",
        title="Synthetic paper protocol fixture",
        url="https://arxiv.org/abs/2407.00079v1",
        event_type="first_submission",
        occurred_at=original.occurred_at,
        observed_at=original.observed_at,
        abstract=original.body,
        provenance="synthetic",
    )
    card.analysis.problem = "重复拷贝增加推理计算开销。"
    card.analysis.mechanism = "Key idea：复用缓冲区。\nDesign：\n1. 复用已分配的缓冲区。"
    card.analysis.performance_summary = None
    card.evidence_items[0].source_type = "arxiv_abstract"
    card.evidence_items[0].locator = str(card.event.url)
    card.review_history = [
        ReviewVerdict(
            card_id=card.card_id,
            round=1,
            decision="pass",
            issues=[],
            claim_checks=[
                ClaimCheck(
                    field=field,
                    claim=claim,
                    verdict="supported",
                    evidence_item_ids=["body"],
                )
                for field, claim in (
                    ("problem", card.analysis.problem),
                    ("mechanism", card.analysis.mechanism),
                )
            ],
        )
    ]
    card.round = 1
    # The fixture responds with a valid numeric result but omits the reviewed
    # problem/method roles. A numeric card alone is not a three-paragraph draft.
    type(card).model_validate(card.model_dump(mode="json"))
    result = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    receipt = result["writing_audit"][0]
    assert receipt["status"] == "failed" and receipt["error_code"] == "ValidationError"
    assert result["cards"][0].report_content is None
    assert len(writing_client.requests) == 2
    first, second = writing_client.requests
    material = json.loads(first["messages"][1]["content"])
    assert material["writing_focus"]["required_fields"] == ["problem", "method"]
    assert "当前输入是论文" in first["messages"][0]["content"]
    assert "不要求本项目有代码修改" in first["messages"][0]["content"]
    assert "paper_three_paragraph_roles_missing" in second["messages"][0]["content"]


def test_paper_required_roles_only_follow_current_source_bound_supported_claims(card):
    from sage_vllm_daily.operators.report.write_content import _paper_required_fields
    from sage_vllm_daily.schemas import ClaimCheck, ReviewVerdict

    assert _paper_required_fields(card) == []
    check = ClaimCheck(
        field="problem",
        claim=card.analysis.problem,
        verdict="supported",
        evidence_item_ids=["body"],
    )
    card.review_history = [
        ReviewVerdict(
            card_id=card.card_id, round=1, decision="pass", claim_checks=[check], issues=[]
        )
    ]
    assert _paper_required_fields(card) == ["problem"]
    check.claim += "过期描述"
    assert _paper_required_fields(card) == []
    check.claim = card.analysis.problem
    check.verdict = "partial"
    assert _paper_required_fields(card) == []
    check.verdict = "supported"
    check.evidence_item_ids = ["unavailable"]
    assert _paper_required_fields(card) == []


@pytest.mark.parametrize("mode", ["irrelevant", "escalated", "missing", "bot", "truncated"])
def test_skip_or_close_without_model_calls(card, writing_client, mode):
    passed(card)
    if mode == "irrelevant":
        card.analysis.relevant = False
    elif mode == "escalated":
        card.final_status, card.review_status = "escalated", "escalated"
    elif mode == "missing":
        card.evidence_items = []
    elif mode == "bot":
        card.evidence_items[0].text += "\nGemini Code Assist generated summary"
    else:
        card.evidence_items[0].truncated = True
    batch = WriteReportCards(client=writing_client).execute({"cards": [card]})
    assert batch["writing_audit"][0]["status"] == (
        "skipped" if mode in {"irrelevant", "escalated"} else "failed"
    )
    assert not writing_client.requests
    assert batch["cards"][0].report_content is None


@pytest.mark.parametrize(
    "mode", ["unsupported", "missing_check", "bad_quote", "omission", "bad_alias"]
)
def test_semantic_failures_close_per_card(card, writing_client, monkeypatch, mode):
    real = protocol_response

    def respond(payload):
        result = real(payload)
        if "checks" in result:
            if mode == "unsupported":
                result["checks"][0]["supported"] = False
            elif mode == "missing_check":
                result["checks"].pop()
            elif mode == "bad_quote":
                result["checks"][0]["source_refs"][0]["quote"] = "invented quotation"
            elif mode == "bad_alias":
                result["checks"][0]["source_refs"][0]["source_id"] = "foreign"
            else:
                result["omissions"] = ["hardware restriction omitted"]
        return result

    monkeypatch.setattr("test_production_writer.protocol_response", respond)
    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    assert batch["writing_audit"][0]["status"] == "failed"
    assert batch["cards"][0].report_content is None
    assert batch["cards"][0].final_status == "passed"
    assert len(batch["writing_audit"][0]["attempts"]) == (4 if mode == "unsupported" else 3)


def test_stale_body_stripped_and_receipt_cannot_be_reused(card, writing_client):
    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    prior = batch["writing_audit"][0]
    modified = batch["cards"][0]
    modified.evidence_items[0].text += "\nGemini Code Assist"
    assert not valid_writing_receipt(modified, prior)
    result = WriteReportCards(client=writing_client).execute(batch)
    assert result["writing_audit"][0]["status"] == "failed"
    assert result["cards"][0].report_content is None
    assert len(writing_client.requests) == 4


def test_failure_does_not_suppress_other_card(card, writing_client):
    good = passed(card)
    missing = good.model_copy(deep=True)
    missing.event.event_id = "missing-card"
    missing.evidence_items = []
    result = WriteReportCards(client=writing_client).execute({"cards": [missing, good]})
    assert [r["status"] for r in result["writing_audit"]] == ["failed", "written"]
    assert result["cards"][1].report_content is not None


def test_compiler_structured_tables_and_unsupported_close(card):
    from sage_vllm_daily.operators.report.write_content import (
        WritingFailure,
        WritingLimits,
        primary_material,
    )

    card.evidence_items[
        0
    ].text = "Microbenchmark only.\n\n| model | latency (ms) |\n| --- | --- |\n| A | 10 |\n"
    sources, material = primary_material(card, WritingLimits())
    assert sources["body"] == card.evidence_items[0].text
    assert len(material["tables"]["tables"]) == 1
    assert material["tables"]["observations"][0]["values"][0]["value"] == "10"
    assert all("| model |" not in row["text"] for row in material["prose"])
    card.evidence_items[0].text = "| model | latency (ms) |\n| --- | --- |\n| A | 10 | extra |\n"
    with pytest.raises(WritingFailure, match="unsupported_table"):
        primary_material(card, WritingLimits())


def test_rectangular_unknown_table_keeps_literal_rows_without_numeric_projection(card):
    from sage_vllm_daily.operators.report.write_content import WritingLimits, primary_material

    card.evidence_items[0].text = (
        "| Check | Before | After |\n"
        "| --- | --- | --- |\n"
        "| 8 padded cases | fail with NaN | 8 pass |\n"
    )
    _, material = primary_material(card, WritingLimits())
    tables = material["tables"]
    (table,) = tables["tables"]
    assert tables["literal_table_ids"] == [table["table_id"]]
    assert tables["observations"] == []
    assert [cell["raw_cell"] for cell in table["rows"][0]["cells"]] == [
        "8 padded cases",
        "fail with NaN",
        "8 pass",
    ]


def test_bounded_diff_does_not_block_when_full_body_supports_reviewed_claims(card):
    from sage_vllm_daily.operators.report.write_content import (
        BOUNDED_DIFF_EXCLUSION,
        WritingFailure,
        WritingLimits,
        primary_material,
    )
    from sage_vllm_daily.schemas import ClaimCheck, ReviewVerdict

    card = passed(card)
    body = card.evidence_items[0]
    body.locator = str(card.event.url)
    body.text += "\n\n```python\ncache.allocate()\n...\n```"
    card.event.body = body.text
    card.evidence_items.append(
        body.model_copy(
            update={
                "item_id": "bounded",
                "source_type": "diff",
                "text": "+...",
                "truncated": True,
            }
        )
    )
    checks = [
        ClaimCheck(field=field, claim=claim, verdict="supported", evidence_item_ids=[body.item_id])
        for field, claim in (
            ("problem", card.analysis.problem),
            ("mechanism", card.analysis.mechanism),
            ("performance", card.analysis.performance_summary),
        )
        if claim
    ]
    card.review_history = [
        ReviewVerdict(
            card_id=card.card_id, round=1, decision="pass", claim_checks=checks, issues=[]
        )
    ]
    sources, material = primary_material(card, WritingLimits())
    assert set(sources) == {body.item_id}
    assert [row["reason"] for row in material["source_exclusions"]] == [BOUNDED_DIFF_EXCLUSION]
    assert [row["text"] for row in material["prose"] if row.get("fenced")] == [
        "```python\ncache.allocate()\n...\n```"
    ]
    card.review_history[-1].claim_checks = [
        check for check in card.review_history[-1].claim_checks if check.field != "mechanism"
    ]
    with pytest.raises(WritingFailure, match="incomplete_evidence"):
        primary_material(card, WritingLimits())


def test_importtime_table_keeps_each_arm_and_shared_unit(card):
    from sage_vllm_daily.operators.report.write_content import WritingLimits, primary_material

    card.evidence_items[0].text = (
        "| `-X importtime`, CPU, ms (3 runs) | main | this PR |\n"
        "|---|---|---|\n"
        "| `vllm.config.reasoning` cumulative | 439 / 408 / 310 | 5.6 / 6.5 / 9.2 |\n"
    )
    _, material = primary_material(card, WritingLimits())
    observations = material["tables"]["observations"]
    assert [(o["label"], o["kind"], o["unit"]) for o in observations] == [
        ("main", "sequence", "ms"),
        ("this PR", "sequence", "ms"),
    ]
    assert [[v["value"] for v in o["values"]] for o in observations] == [
        ["439", "408", "310"],
        ["5.6", "6.5", "9.2"],
    ]


def test_writer_renders_importtime_reads_without_model_numeric_slots(card, writing_client):
    from decimal import Decimal

    from sage_vllm_daily.daily_report.prose import three_field_prose
    from sage_vllm_daily.editorial.card_output import assemble_report_card
    from sage_vllm_daily.editorial.mechanisms import MechanismUnit
    from sage_vllm_daily.operators.report.write_content import content_digest

    card.evidence_items[0].text = (
        "The existing import check covers the startup path.\n\n"
        "```bash\npython3 tests/standalone_tests/lazy_imports.py\npytest tests/reasoning\n```\n\n"
        "| `-X importtime`, CPU, ms (3 runs) | main | this PR |\n"
        "|---|---|---|\n"
        "| `vllm.config.reasoning` cumulative | 439 / 408 / 310 | 5.6 / 6.5 / 9.2 |\n"
        "| `import vllm.config` total | 4987 / 4705 / 4395 | 4364 / 4071 / 3864 |\n"
    )
    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    (result,) = batch["cards"]
    (receipt,) = batch["writing_audit"]
    assert receipt["status"] == "written", (
        receipt["error_code"],
        [(a["stage"], a["status"]) for a in receipt["attempts"]],
    )
    assert valid_writing_receipt(result, receipt)
    units = [u for u in result.report_content.packet.units if u.kind == "repeated_comparison"]
    assert [u.repeated.unit for u in units] == ["ms", "ms"]
    assert [str(v) for v in units[0].repeated.baseline.values] == ["439", "408", "310"]
    assert [str(v) for v in units[0].repeated.candidate.values] == ["5.6", "6.5", "9.2"]
    assert [str(v) for v in units[1].repeated.baseline.values] == ["4987", "4705", "4395"]
    assert [str(v) for v in units[1].repeated.candidate.values] == ["4364", "4071", "3864"]
    frames = [MechanismUnit.model_validate(frame) for frame in receipt["mechanisms"]]
    fields, mapping = three_field_prose(result.report_content, frames)
    assert [u.unit_id for u in units] == [
        i for i in mapping["effects_and_limits"] if i in {u.unit_id for u in units}
    ]
    assert "main 439 / 408 / 310 ms" in fields["effects_and_limits"]
    assert "this PR 5.6 / 6.5 / 9.2 ms" in fields["effects_and_limits"]
    assert "`python3 tests/standalone_tests/lazy_imports.py`" in fields["effects_and_limits"]
    assert "`pytest tests/reasoning`" in fields["effects_and_limits"]

    packet = result.report_content.packet.model_copy(deep=True)
    unit = next(u for u in packet.units if u.kind == "repeated_comparison")
    unit.repeated.candidate.values[0] = Decimal("5.60")
    changed = assemble_report_card(result, intro=result.report_content.intro, packet=packet)
    assert not valid_writing_receipt(
        changed, {**receipt, "body_digest": content_digest(changed.report_content)}
    )


def test_importtime_count_mismatch_does_not_emit_partial_measurement(card):
    from sage_vllm_daily.operators.report.write_content import (
        WritingFailure,
        WritingLimits,
        primary_material,
    )

    card.evidence_items[0].text = (
        "| `-X importtime`, CPU, ms (3 runs) | main | this PR |\n"
        "|---|---|---|\n"
        "| import target | 9 / 8 / 7 | 5 / 4 |\n"
    )
    with pytest.raises(WritingFailure, match="unsupported_table"):
        primary_material(card, WritingLimits())


def test_writer_does_not_invalidate_original_section_receipt(card, writing_client):
    from sage_vllm_daily.contracts.report_sections import (
        SECTION_POLICY_REVISION,
        ReportSectionAssignment,
        SectionVerification,
        section_input_digest,
        valid_section_verification,
    )

    assignment = ReportSectionAssignment(
        section_id="decode", reason="kernel", status="confirmed", evidence_item_ids=["body"]
    )
    card.report_section = assignment
    assignment.verification = SectionVerification(
        policy_revision=SECTION_POLICY_REVISION,
        model="test",
        input_digest=section_input_digest(card, assignment),
    )
    assert valid_section_verification(card)
    result = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})["cards"][0]
    assert result.report_content is not None
    assert valid_section_verification(result)


@pytest.mark.parametrize("mode", ["invalid_json", "timeout", "http_error", "budget", "credential"])
def test_failed_transport_attempt_persists_safe_metadata(card, monkeypatch, mode):
    from sage_vllm_daily.operators.report import write_content

    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        if mode == "timeout":
            raise httpx.ReadTimeout("Bearer private-error-data", request=request)
        if mode == "http_error":
            return httpx.Response(503, text="Bearer private-error-data")
        content = (
            "not JSON private-error-data"
            if mode == "invalid_json"
            else json.dumps({"text": "private-test-key"})
            if mode == "credential"
            else json.dumps(protocol_response(requests[-1]))
        )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 40001 if mode == "budget" else 30},
            },
        )

    def factory(config, **kwargs):
        return LLMClient(
            config, transport=httpx.MockTransport(handle), api_key="private-test-key", **kwargs
        )

    monkeypatch.setattr(write_content, "LLMClient", factory)
    node = WriteReportCards(config=ModelConfig("https://offline.invalid/v1", "fake-qwen"))
    try:
        result = node.execute({"cards": [passed(card)]})
    finally:
        node.close()
    receipt = result["writing_audit"][0]
    assert receipt["status"] == "failed" and receipt["calls"] == 1
    assert len(receipt["attempts"]) == 1
    attempt = receipt["attempts"][0]
    assert attempt["stage"] == "WireExtraction" and attempt["status"] == "failed"
    assert attempt["error_type"]
    assert attempt["transport"] and attempt["transport"][0]["status"] != "ok"
    assert "response" not in attempt
    assert "private-error-data" not in json.dumps(receipt)
    assert "private-test-key" not in json.dumps(receipt)
    assert requests[0]["response_format"] == {"type": "json_object"}
    assert requests[0]["temperature"] == 0.1


def test_post_transport_budget_failure_keeps_guarded_response(card, writing_client, monkeypatch):
    complete = writing_client.complete

    def over_budget(*args, **kwargs):
        response = complete(*args, **kwargs)
        budget = args[2]
        budget.tokens = budget.max_tokens + 1
        return response

    monkeypatch.setattr(writing_client, "complete", over_budget)
    result = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    attempt = result["writing_audit"][0]["attempts"][0]
    assert attempt["status"] == "failed" and attempt["error_type"] == "BudgetExceeded"
    assert attempt["response"]["comparisons"][0]["unit_id"] == "latency"
    assert result["cards"][0].report_content is None


def test_reuse_retains_original_generation_accounting(card, writing_client):
    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    receipt = json.loads(json.dumps(batch["writing_audit"][0]))
    assert receipt["usage"]["tokens"] == 120 and receipt["calls"] == 4
    WriteReportCards(client=writing_client).execute(batch)
    reused = batch["writing_audit"][0]
    assert reused["status"] == "reused"
    assert reused["usage"] == receipt["usage"]
    assert reused["calls"] == receipt["calls"]
    assert reused["attempts"] == receipt["attempts"]
    assert len(writing_client.requests) == 4


def test_extraction_wire_schema_exposes_separate_shapes():
    from sage_vllm_daily.operators.report.write_content import Extraction

    schema = Extraction.model_json_schema()
    assert set(schema["properties"]) == {
        "contexts",
        "qualitative_findings",
        "comparisons",
        "numeric_measurements",
        "mechanisms",
    }
    expected = {
        "ComparisonUnit": {"baseline", "candidate"},
        "ObservationUnit": {"value"},
        "StatementUnit": {"predicate"},
    }
    for name, fields in expected.items():
        variant = schema["$defs"][name]
        assert variant["additionalProperties"] is False
        assert "kind" not in variant["properties"]
        assert {"baseline", "candidate", "value", "predicate"} & variant[
            "properties"
        ].keys() == fields
        assert fields <= set(variant["required"])


def test_qualitative_finding_is_explicit_and_numeric_text_is_rejected():
    from pydantic import ValidationError

    from sage_vllm_daily.operators.report.write_content import Extraction

    data = {
        "contexts": [{"context_id": "c1", "conditions": ["H100", "TP=4"]}],
        "qualitative_findings": [],
        "comparisons": [],
        "numeric_measurements": [
            {
                "unit_id": "u1",
                "context_id": "c1",
                "subject": "KV Pool初始化",
                "metric": "状态",
                "source_refs": [{"source_id": "s1", "quote": "hangs/fails"}],
                "value": {"value": "hangs/fails", "unit": "status", "origin": "observed"},
            }
        ],
    }
    with pytest.raises(ValidationError):
        Extraction.model_validate(data)
    # No repair: the model/caller must explicitly put qualitative claims in their array.
    finding = data["numeric_measurements"].pop()
    finding.pop("value")
    finding["predicate"] = "测试挂起或失败"
    data["qualitative_findings"].append(finding)
    extracted = Extraction.model_validate(data)
    assert extracted.packet_data()["units"][0]["kind"] == "statement"
    assert extracted.contexts[0].conditions == ["H100", "TP=4"]


def test_orphan_context_rejected_before_intro(card, writing_client, monkeypatch):
    real = protocol_response

    def respond(payload):
        result = real(payload)
        if "contexts" in result:
            result["contexts"].append(
                {
                    "context_id": "orphan",
                    "conditions": ["仅适用于H100"],
                    "version_boundary": "尚未合并",
                }
            )
        return result

    monkeypatch.setattr("test_production_writer.protocol_response", respond)
    result = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    receipt = result["writing_audit"][0]
    assert receipt["status"] == "failed" and receipt["error_code"] == "global_context_forbidden"
    assert receipt["calls"] == 1
    assert result["cards"][0].report_content is None


def test_reader_rejects_orphan_context_even_with_complete_semantic_checks(card, writing_client):
    from sage_vllm_daily.editorial.card_output import assemble_report_card
    from sage_vllm_daily.editorial.protected_results import ResultContext
    from sage_vllm_daily.operators.report.write_content import content_digest

    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    valid = batch["cards"][0]
    packet = valid.report_content.packet.model_copy(deep=True)
    packet.contexts.append(
        ResultContext(context_id="orphan", conditions=["仅适用于H100"], version_boundary="尚未合并")
    )
    modified = assemble_report_card(valid, intro=valid.report_content.intro, packet=packet)
    assert "仅适用于H100" not in modified.report_content.text
    receipt = batch["writing_audit"][0]
    receipt["body_digest"] = content_digest(modified.report_content)
    receipt["semantic_review"]["checks"].append(
        {
            **receipt["semantic_review"]["checks"][0],
            "target": "context:orphan",
        }
    )
    assert receipt["semantic_review"]["coverage_complete"]
    assert not valid_writing_receipt(modified, receipt)


@pytest.mark.parametrize("number", ["1e1000000000", "1e-1000000000", "9" * 129])
def test_extreme_numeric_wire_rejected_before_intro(card, writing_client, monkeypatch, number):
    real = protocol_response

    def respond(payload):
        result = real(payload)
        if "comparisons" in result:
            result["comparisons"][0]["baseline"]["value"]["value"] = number
        return result

    monkeypatch.setattr("test_production_writer.protocol_response", respond)
    result = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    assert result["writing_audit"][0]["status"] == "failed"
    assert result["writing_audit"][0]["calls"] == 2
    assert result["cards"][0].report_content is None


def test_reuse_checks_numeric_bound_before_card_revalidation(card, writing_client):
    from decimal import Decimal

    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    candidate = batch["cards"][0]
    candidate.report_content.packet.units[0].baseline.value.value = Decimal("1e1000000000")
    assert not valid_writing_receipt(candidate, batch["writing_audit"][0])


def test_unsupported_v2_receipt_has_real_binding_and_strictly_excludes(examples, writing_client):
    from datetime import date

    from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
    from sage_vllm_daily.daily_report.production import WritingHandoffError, production_input
    from sage_vllm_daily.operators.report.write_content import writing_input_digest
    from sage_vllm_daily.schemas import EvidenceCardV2

    paper = EvidenceCardV2.model_validate_json(
        (examples / "review/correct.json").read_text("utf-8")
    )
    paper.final_status, paper.review_status = "passed", "auto_passed"
    paper.report_section = ReportSectionAssignment(
        section_id="papers", reason="论文实体", evidence_item_ids=["excerpt"], status="confirmed"
    )
    result = WriteReportCards(client=writing_client).execute({"cards": [paper]})
    receipt = result["writing_audit"][0]
    assert receipt["error_code"] == "unsupported_card_version"
    assert (
        receipt["input_digest"] == writing_input_digest(paper)
        and len(receipt["input_digest"]) == 64
    )
    assert not writing_client.requests
    output, selected = production_input(
        [paper], date(2026, 10, 24), writing_audit=result["writing_audit"]
    )
    assert not output.cards and selected.pending_entries
    paper.title += " changed"
    with pytest.raises(WritingHandoffError, match="stale_writing_receipt"):
        production_input([paper], date(2026, 10, 24), writing_audit=result["writing_audit"])


def test_v1_writing_digest_is_unchanged(card):
    from sage_vllm_daily.contracts.card_content import report_input_digest
    from sage_vllm_daily.operators.report.write_content import writing_input_digest

    assert writing_input_digest(card) == report_input_digest(card.model_dump(mode="json"))


def test_review_wire_uses_exact_targets_and_count(card, writing_client):
    from sage_vllm_daily.operators.report.write_content import (
        REVIEW_PROMPT,
        semantic_review_schema,
        semantic_targets,
    )

    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    content = batch["cards"][0].report_content
    targets = semantic_targets(content)
    assert [target["target"] for target in targets] == [
        "intro",
        "unit:latency",
        "context:unit:latency",
    ]
    assert targets[0]["text"] == content.intro
    assert "100 us" in targets[1]["text"]
    assert "孤立微基准" in targets[1]["text"] and "PR仍处于打开状态" in targets[2]["text"]
    schema = semantic_review_schema(content).model_json_schema()
    assert schema["properties"]["checks"]["minItems"] == 3
    assert schema["properties"]["checks"]["maxItems"] == 3
    assert schema["$defs"]["BoundAssertionCheck"]["properties"]["target"]["enum"] == [
        t["target"] for t in targets
    ]
    review_payload = writing_client.requests[2]
    from sage_vllm_daily.editorial.object_review import (
        OBJECT_REVIEW_PROMPT,
        object_groups,
        object_schema,
    )

    groups = object_groups(content, [])
    sent = json.loads(review_payload["messages"][1]["content"])["required_groups"]
    assert [(g["target"], g["fields"]) for g in sent] == [
        (g["target"], g["fields"]) for g in groups
    ]
    assert all(set(ref) == {"span_id"} for g in sent for ref in g.get("source_refs", []))
    wire_schema = object_schema(groups).model_json_schema()
    assert wire_schema["properties"]["groups"]["minItems"] == len(groups)
    assert [
        wire_schema["$defs"][f"ObjectCheck{i}"]["properties"]["target"]["const"]
        for i in range(len(groups))
    ] == [t["target"] for t in targets]
    assert review_payload["messages"][0]["content"].startswith(OBJECT_REVIEW_PROMPT)
    assert "intro/unit:<id>/context:<id>" not in REVIEW_PROMPT


@pytest.mark.parametrize("mode", ["missing", "duplicate", "placeholder"])
def test_review_target_failures_never_publish(card, writing_client, monkeypatch, mode):
    real = protocol_response

    def respond(payload):
        result = real(payload)
        if "checks" in result:
            if mode == "missing":
                result["checks"].pop()
            elif mode == "duplicate":
                result["checks"][-1]["target"] = result["checks"][0]["target"]
            else:
                result["checks"][0]["target"] = "intro/unit:<id>/context:<id>"
        return result

    monkeypatch.setattr("test_production_writer.protocol_response", respond)
    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    receipt = batch["writing_audit"][0]
    assert receipt["status"] == "failed"
    assert receipt["error_code"] == "object_review_coverage"
    assert batch["cards"][0].report_content is None


def test_correct_targets_preserve_substantive_semantic_rejection(card, writing_client, monkeypatch):
    real = protocol_response

    def respond(payload):
        result = real(payload)
        if "checks" in result:
            result["checks"][1]["supported"] = False
            result["checks"][1]["reason"] = "候选正文把eager错误翻译为lazy，源文不支持。"
        return result

    monkeypatch.setattr("test_production_writer.protocol_response", respond)
    from sage_vllm_daily.operators.report.write_content import WritingLimits

    batch = WriteReportCards(client=writing_client, limits=WritingLimits(max_repairs=0)).execute(
        {"cards": [passed(card)]}
    )
    receipt = batch["writing_audit"][0]
    assert receipt["status"] == "failed" and receipt["error_code"] == "semantic_rejected"
    assert "eager" in receipt["semantic_review"]["checks"][1]["reason"]
    assert batch["cards"][0].report_content is None


def review_comment(card, *, truncated=False):
    return card.evidence_items[0].model_copy(
        update={
            "item_id": "review-limitation",
            "source_type": "review_comment",
            "locator": "https://example.invalid/review/1",
            "text": "Reviewer: This test path does not exercise multi-stream synchronization.",
            "truncated": truncated,
        }
    )


def test_primary_plus_review_retained_through_every_stage(card, writing_client, monkeypatch):
    real = protocol_response
    card.evidence_items.append(review_comment(card))

    def respond(payload):
        result = real(payload)
        if "comparisons" in result:
            result["comparisons"][0]["caveats"].append("评审评论指出：该测试路径未覆盖多流同步。")
            result["comparisons"][0]["source_refs"].append(
                {
                    "source_id": "s2",
                    "quote": card.evidence_items[1].text,
                }
            )
        return result

    monkeypatch.setattr("test_production_writer.protocol_response", respond)
    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    result = batch["cards"][0]
    assert batch["writing_audit"][0]["status"] == "written"
    assert "评审评论指出：该测试路径未覆盖多流同步。" in result.report_content.text
    assert result.report_content.packet.sources["review-limitation"] == card.evidence_items[1].text
    assert len(writing_client.requests) == 4
    for request in writing_client.requests:
        data = json.loads(request["messages"][1]["content"])
        source = data.get("source", data)
        assert card.evidence_items[1].text in [p["text"] for p in source["prose"]]
        roles = {item["source_id"]: item for item in source["source_roles"]}
        assert roles["s1"]["role"] == "primary"
        assert roles["s2"] == {
            "source_id": "s2",
            "source_type": "review_comment",
            "locator": "https://example.invalid/review/1",
            "role": "secondary",
        }
        assert "secondary不得单独支撑主要机制或已测量收益" in request["messages"][0]["content"]
    assert valid_writing_receipt(result, batch["writing_audit"][0])


def test_secondary_limitation_omission_is_semantically_rejected(card, writing_client, monkeypatch):
    real = protocol_response
    card.evidence_items.append(review_comment(card))

    def respond(payload):
        result = real(payload)
        if "checks" in result:
            source = json.loads(payload["messages"][1]["content"])["source"]
            assert any(p["source_id"] == "s2" for p in source["prose"])
            result["coverage_complete"] = False
            result["omissions"] = ["遗漏评审评论中多流同步测试路径限制。"]
        return result

    monkeypatch.setattr("test_production_writer.protocol_response", respond)
    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    receipt = batch["writing_audit"][0]
    assert receipt["error_code"] == "semantic_rejected"
    assert receipt["semantic_review"]["omissions"]
    assert batch["cards"][0].report_content is None


@pytest.mark.parametrize("mode", ["comment_only", "truncated_secondary"])
def test_secondary_cannot_replace_primary_or_hide_truncation(card, writing_client, mode):
    secondary = review_comment(card, truncated=mode == "truncated_secondary")
    card.evidence_items = (
        [secondary] if mode == "comment_only" else [*card.evidence_items, secondary]
    )
    result = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    receipt = result["writing_audit"][0]
    assert receipt["error_code"] == (
        "missing_primary_evidence" if mode == "comment_only" else "incomplete_evidence"
    )
    assert not writing_client.requests
    assert result["cards"][0].report_content is None


def test_bot_comment_exclusion_recorded_without_discarding_other_comments(card, writing_client):
    card.evidence_items.extend(
        [
            review_comment(card),
            review_comment(card).model_copy(
                update={
                    "item_id": "bot-review",
                    "text": "Gemini Code Assist generated summary",
                }
            ),
        ]
    )
    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    receipt = batch["writing_audit"][0]
    assert receipt["status"] == "failed"
    assert receipt["error_code"] == "source_coverage_rejected"
    assert receipt["source_exclusions"][0]["source_id"] == "bot-review"
    assert receipt["source_exclusions"][0]["reason"] == "known_bot_marker"
    assert batch["cards"][0].report_content is None
    assert set(receipt["candidates"][-1]["packet"]["sources"]) == {"body", "review-limitation"}
    assert len(batch["cards"][0].evidence_items) == 3


def test_independent_contexts_across_finding_types():
    from sage_vllm_daily.editorial.reference_protocol import restore_scopes
    from sage_vllm_daily.operators.report.write_content import WireExtraction

    ref = {"source_id": "body", "quote": "exact source"}
    findings = [
        {
            "unit_id": f"finding-{i}",
            "subject": "对象",
            "metric": "事实",
            "predicate": "观察",
            "source_refs": [ref],
        }
        for i in range(16)
    ]
    comparisons = [
        {
            "unit_id": "comparison",
            "subject": "对象",
            "metric": "耗时",
            "source_refs": [ref],
            "baseline": {
                "label": "基线",
                "value": {"value": "10", "unit": "ms", "origin": "observed"},
            },
            "candidate": {
                "label": "候选",
                "value": {"value": "9", "unit": "ms", "origin": "observed"},
            },
        }
    ]
    packet = (
        WireExtraction.model_validate(
            restore_scopes(
                {
                    "qualitative_findings": findings,
                    "comparisons": comparisons,
                    "numeric_measurements": [],
                }
            )
        )
        .normalized()
        .packet_data()
    )
    assert [c["context_id"] for c in packet["contexts"]] == [
        u["context_id"] for u in packet["units"]
    ]
    assert len(packet["units"]) == 17
