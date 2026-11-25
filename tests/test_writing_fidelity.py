"""Fidelity regressions: actual producer, only HTTP is simulated."""

import copy
import json
from pathlib import Path

import pytest
import test_production_writer as fixtures

from sage_vllm_daily.operators.report import write_content as writer

card = fixtures.card
writing_client = fixtures.writing_client


def mechanism():
    def fact(text, quote):
        return {"text": text, "source_refs": [{"source_id": "s1", "quote": quote}]}

    return {
        "unit_id": "dense",
        "context_id": "model",
        "behavior_role": "unchanged",
        "subject": fact("dense 模型", "Dense models still request eager init."),
        "triggers": [],
        "before": fact("请求立即初始化", "Dense models still request eager init."),
        "after": fact("仍请求立即初始化", "Dense models still request eager init."),
        "outcome": None,
        "boundaries": [fact("没有性能测量", "No performance measurement.")],
    }


def test_mechanism_fields_render_and_bind_separately():
    assert hasattr(writer, "MechanismUnit"), "Mechanism relations need a typed contract"
    frame = writer.MechanismUnit.model_validate(mechanism())
    unit = frame.result_unit()
    assert "原行为" in unit.predicate and "保持不变" in unit.predicate
    assert "仍请求立即初始化" in unit.predicate
    assert unit.caveats == ["没有性能测量"]
    assert unit.subject == "dense 模型"


def test_local_repair_preserves_good_units_and_rechecks(card, writing_client, monkeypatch):
    real = fixtures.protocol_response
    reviews = []

    def respond(payload):
        data = json.loads(payload["messages"][1]["content"])
        if "局部修复" in payload["messages"][0]["content"]:
            assert data["failed_targets"] == ["intro"]
            return {
                "intro": "此项修改提出复用缓冲区以减少重复拷贝。",
                "units": [],
                "mechanisms": [],
            }
        result = real(payload)
        if "checks" in result:
            reviews.append(copy.deepcopy(data))
            if len(reviews) == 1:
                result["checks"][0]["supported"] = False
                result["checks"][0]["reason"] = "引言需修正，源文已经完整给出答案。"
        return result

    monkeypatch.setattr(fixtures, "protocol_response", respond)
    batch = writer.WriteReportCards(client=writing_client).execute(
        {"cards": [fixtures.passed(card)]}
    )
    receipt = batch["writing_audit"][0]
    assert receipt["status"] == "written", receipt
    assert receipt["calls"] == 6
    assert len(reviews) == 2
    assert [g["target"] for g in reviews[1]["required_groups"]] == ["intro"]
    assert "unit:latency" in receipt["review_reuse"][0]["targets"]
    assert receipt["repairs"][0]["before"]["packet"] == receipt["repairs"][0]["after"]["packet"]
    assert receipt["repairs"][0]["frozen_preserved"] is True
    assert writer.valid_writing_receipt(batch["cards"][0], receipt)


@pytest.mark.parametrize("fault", ["extra_unit", "drop_condition", "second_rejection"])
def test_local_repair_cannot_bypass_scope_or_review(card, writing_client, monkeypatch, fault):
    real = fixtures.protocol_response
    extraction = None

    def respond(payload):
        nonlocal extraction
        data = json.loads(payload["messages"][1]["content"])
        if "局部修复" in payload["messages"][0]["content"]:
            unit = copy.deepcopy(extraction["packet"]["units"][0])
            if fault == "extra_unit":
                unit["unit_id"] = "foreign"
            elif fault == "drop_condition":
                unit["caveats"] = []
            return {"intro": None, "units": [unit], "mechanisms": []}
        result = real(payload)
        if "checks" in result:
            extraction = data
            result["checks"][1]["supported"] = False
        return result

    monkeypatch.setattr(fixtures, "protocol_response", respond)
    batch = writer.WriteReportCards(client=writing_client).execute(
        {"cards": [fixtures.passed(card)]}
    )
    receipt = batch["writing_audit"][0]
    assert receipt["status"] == "failed"
    assert receipt["calls"] >= 4, "Must exercise bounded local repair"
    assert receipt["calls"] <= 5
    assert batch["cards"][0].report_content is None
    assert batch["cards"][0].review_status == "auto_passed"


@pytest.mark.parametrize(
    "failure,expected", [("truncated", "search"), ("format", "protocol"), ("semantic", "research")]
)
def test_recovery_routes_do_not_search_for_model_failures(
    card, writing_client, monkeypatch, failure, expected
):
    real = fixtures.protocol_response

    def respond(payload):
        result = real(payload)
        if failure == "format":
            return {"not_the_schema": True}
        if "checks" in result:
            result["omissions"] = ["源材料已有内容，提取时遗漏"]
            result["coverage_complete"] = False
        return result

    monkeypatch.setattr(fixtures, "protocol_response", respond)
    if failure == "truncated":
        card.evidence_items[0].truncated = True
    batch = writer.WriteReportCards(client=writing_client).execute(
        {"cards": [fixtures.passed(card)]}
    )
    recovery = batch["writing_audit"][0].get("recovery")
    assert recovery and recovery["route"] == expected
    assert bool(recovery["search_issues"]) == (expected == "search")


def test_search_refuses_format_issue_before_network(card):
    from sage_vllm_daily.agents import Budget
    from sage_vllm_daily.agents.search import SearchAgent
    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.schemas import ReviewIssue

    issue = ReviewIssue(
        issue_id="format",
        card_id=card.card_id,
        field="format",
        claim="JSON解析失败",
        issue_type="format",
        target="search",
        search_hint="pr_body",
        severity="blocker",
        source="rule",
    )
    agent = SearchAgent(
        ModelConfig("https://offline.invalid/v1", "fake"),
        budget=Budget(card.card_id, max_tokens=100, max_tool_calls=1, max_seconds=5),
    )
    with pytest.raises(ValueError, match="evidence_gap"):
        agent.search(card, [issue], card.round)


def test_mechanism_end_to_end_repairs_only_wrong_object(card, writing_client, monkeypatch):
    real = fixtures.protocol_response
    source = "Dense models still request eager init.\nSparse models request lazy init.\nNo performance measurement."
    card.evidence_items[0].text = source
    review_packets = []

    def respond(payload):
        data = json.loads(payload["messages"][1]["content"])
        system = payload["messages"][0]["content"]
        if "局部修复" in system:
            assert set(data["failed_targets"]) == {"unit:dense", "mechanism:dense:after"}
            fixed = mechanism()
            fixed["context_id"] = "unit:dense"
            fixed["before"] = None
            fixed["outcome"] = None
            return {"intro": None, "units": [], "mechanisms": [fixed]}
        if "只写简短中文引言" in system:
            return {"text": "此项修改涉及不同模型的初始化行为。"}
        if "反向覆盖审查" in system:
            return real(payload)
        if "独立语义审查" in system:
            result = real(payload)
            review_packets.append(data)
            if len(review_packets) == 1:
                for check in result["checks"]:
                    if check["target"] in {"unit:dense", "mechanism:dense:after"}:
                        check["supported"] = False
            return result
        dense = mechanism()
        dense["after"]["text"] = "请求惰性初始化"  # Real eager/lazy failure reproduced.
        sparse = mechanism()
        sparse["unit_id"] = "sparse"
        sparse["subject"] = {
            "text": "sparse 模型",
            "source_refs": [{"source_id": "s1", "quote": "Sparse models request lazy init."}],
        }
        sparse["before"] = None
        sparse["after"] = {
            "text": "请求惰性初始化",
            "source_refs": sparse["subject"]["source_refs"],
        }
        return {
            "contexts": [{"context_id": "model"}],
            "qualitative_findings": [],
            "comparisons": [],
            "numeric_measurements": [],
            "mechanisms": [dense, sparse],
        }

    monkeypatch.setattr(fixtures, "protocol_response", respond)
    batch = writer.WriteReportCards(client=writing_client).execute(
        {"cards": [fixtures.passed(card)]}
    )
    receipt = batch["writing_audit"][0]
    assert receipt["status"] == "written", receipt
    result = batch["cards"][0]
    assert "保持不变：仍请求立即初始化" in result.report_content.text
    assert "保持不变：请求惰性初始化" in result.report_content.text
    assert [g["target"] for g in review_packets[1]["required_groups"]] == ["unit:dense"]
    assert "unit:sparse" in receipt["review_reuse"][0]["targets"]
    assert (
        receipt["repairs"][0]["before"]["packet"]["units"][1]
        == receipt["repairs"][0]["after"]["packet"]["units"][1]
    )
    assert writer.valid_writing_receipt(result, receipt)
    receipt["mechanisms"][0]["after"]["text"] = "请求惰性初始化"
    assert not writer.valid_writing_receipt(result, receipt)


@pytest.mark.parametrize("fault", ["context", "omission", "bad_quote", "duplicate_target"])
def test_unsafe_review_does_not_trigger_rewrite_or_search(card, writing_client, monkeypatch, fault):
    real = fixtures.protocol_response

    def respond(payload):
        result = real(payload)
        if "checks" in result:
            if fault == "context":
                result["checks"][-1]["supported"] = False
            elif fault == "omission":
                result["omissions"] = ["缺少源文条件"]
                result["coverage_complete"] = False
            elif fault == "bad_quote":
                result["checks"][0]["supported"] = False
                result["checks"][0]["source_refs"][0]["quote"] = "invented"
            else:
                result["checks"][1]["target"] = "intro"
        return result

    monkeypatch.setattr(fixtures, "protocol_response", respond)
    batch = writer.WriteReportCards(client=writing_client).execute(
        {"cards": [fixtures.passed(card)]}
    )
    receipt = batch["writing_audit"][0]
    assert receipt["calls"] == 3
    assert receipt["status"] == "failed"
    assert not receipt["recovery"]["search_issues"]


def test_disabled_repair_preserves_original_three_call_limit(card, writing_client, monkeypatch):
    real = fixtures.protocol_response

    def respond(payload):
        result = real(payload)
        if "checks" in result:
            result["checks"][0]["supported"] = False
        return result

    monkeypatch.setattr(fixtures, "protocol_response", respond)
    batch = writer.WriteReportCards(
        client=writing_client, limits=writer.WritingLimits(max_repairs=0)
    ).execute({"cards": [fixtures.passed(card)]})
    assert batch["writing_audit"][0]["calls"] == 3
    assert batch["writing_audit"][0]["status"] == "failed"


def test_source_coverage_can_veto_semantic_pass(card, writing_client, monkeypatch):
    real = fixtures.protocol_response

    def respond(payload):
        result = real(payload)
        if "source_checks" in result:
            result["source_checks"][0]["covered"] = False
            result["source_checks"][0]["reason"] = "漏掉原文的负面结果。"
        return result

    monkeypatch.setattr(fixtures, "protocol_response", respond)
    batch = writer.WriteReportCards(client=writing_client).execute(
        {"cards": [fixtures.passed(card)]}
    )
    receipt = batch["writing_audit"][0]
    assert receipt["semantic_review"]["coverage_complete"] is True
    assert receipt["error_code"] == "source_coverage_rejected"
    assert receipt["calls"] == 4
    assert batch["cards"][0].report_content is None
    assert receipt["recovery"]["route"] == "research"


def test_reader_rejects_removed_source_coverage(card, writing_client):
    batch = writer.WriteReportCards(client=writing_client).execute(
        {"cards": [fixtures.passed(card)]}
    )
    receipt = batch["writing_audit"][0]
    assert writer.valid_writing_receipt(batch["cards"][0], receipt)
    receipt["source_coverage"] = None
    assert not writer.valid_writing_receipt(batch["cards"][0], receipt)


def test_reader_rejects_experimental_policy_that_false_passed(card, writing_client):
    batch = writer.WriteReportCards(client=writing_client).execute(
        {"cards": [fixtures.passed(card)]}
    )
    receipt = batch["writing_audit"][0]
    receipt["policy"] = "relation-protected-v2"
    assert not writer.valid_writing_receipt(batch["cards"][0], receipt)


def test_exact_field_patch_freezes_accepted_before_state():
    from sage_vllm_daily.editorial.local_repair import LocalRevision, apply_local_revision
    from sage_vllm_daily.editorial.protected_results import UnitPacket

    frame = writer.MechanismUnit.model_validate(mechanism())
    packet = UnitPacket(
        sources={"s1": "Dense models still request eager init. No performance measurement."},
        contexts=[{"context_id": "model"}],
        units=[frame.result_unit()],
    )
    changed = frame.model_copy(deep=True)
    changed.before.text = "请求惰性初始化"
    revision = LocalRevision(intro=None, units=[], mechanisms=[changed])
    with pytest.raises(ValueError, match="accepted_fact"):
        apply_local_revision(
            "引言",
            packet,
            [frame],
            ["mechanism:dense:after"],
            revision,
            frozen_targets=["mechanism:dense:before"],
        )


def test_qualitative_schema_does_not_offer_numeric_shapes():
    assert hasattr(writer, "extraction_schema")
    schema = writer.extraction_schema(
        {
            "prose": [
                {
                    "text": "Sparse models request lazy init; dense models request eager init. #9771 v0.26"
                }
            ],
            "tables": {"tables": []},
        }
    )
    assert "WireValue" not in json.dumps(schema.model_json_schema())
    assert schema.model_json_schema()["properties"]["comparisons"]["maxItems"] == 0
    numeric = writer.extraction_schema(
        {"prose": [{"text": "Latency 100 us to 80 us"}], "tables": {"tables": []}}
    )
    assert numeric is writer.WireExtraction


def test_real_frozen_false_pass_cannot_hide_uncovered_dense_test():
    from sage_vllm_daily.contracts.card_content import CardReportContent
    from sage_vllm_daily.editorial.writing_validation import (
        SourceCoverage,
        source_targets,
        validate_chinese_narrative,
        validate_source_coverage,
    )

    content = CardReportContent.model_validate_json(
        (Path(__file__).parent / "fixtures/writing-fidelity/frozen-false-pass.json").read_text(
            encoding="utf-8"
        )
    )
    material = {
        "tables": {"tables": []},
        "prose": [
            {"source_id": key, "line": n, "text": line}
            for key, text in content.packet.sources.items()
            for n, line in enumerate(text.splitlines(), 1)
            if line.strip()
        ],
    }
    targets = source_targets(material)
    test_target = next(t for t in targets if "dense models request eager init" in t["text"])
    assert not any(
        r.quote in test_target["text"] or test_target["text"] in r.quote
        for u in content.packet.units
        for r in u.source_refs
    )
    forged_pass = SourceCoverage(
        source_checks=[
            {
                "target": t["target"],
                "covered": True,
                "unit_ids": [u.unit_id for u in content.packet.units],
                "reason": "不可信的整体通过意见",
            }
            for t in targets
        ]
    )
    with pytest.raises(ValueError, match="source_coverage_unbound"):
        validate_source_coverage(forged_pass, targets, content.packet)
    with pytest.raises(ValueError, match="untranslated_narrative"):
        validate_chinese_narrative(content)


def test_source_bound_command_labels_do_not_count_as_untranslated_prose():
    from types import SimpleNamespace

    from sage_vllm_daily.editorial.writing_validation import validate_chinese_narrative

    commands = "ruff check、ruff format --check、pre-commit run --files"
    content = SimpleNamespace(
        intro=commands,
        packet=SimpleNamespace(
            units=[],
            contexts=[],
            sources={
                "body": "`ruff check`, `ruff format --check` and `pre-commit run --files` pass."
            },
        ),
    )
    validate_chinese_narrative(content)
    content.intro = "pytest tests/reasoning（main）"
    content.packet.sources["test"] = "```bash\npytest tests/reasoning\n```"
    validate_chinese_narrative(content)
    content.intro = '`tests/quantization/test_quark.py -k "moe or fp8"`、--data-parallel-size 4 --enable-expert-parallel'
    content.packet.sources["script"] = content.intro.replace("、", "\n  vllm serve example/model ")
    validate_chinese_narrative(content)
    content.intro = content.intro.replace("size 4", "size 8")
    with pytest.raises(ValueError, match="untranslated_narrative"):
        validate_chinese_narrative(content)
    content.intro = commands.replace("--files", "--all-files")
    with pytest.raises(ValueError, match="untranslated_narrative"):
        validate_chinese_narrative(content)


def test_table_coverage_cannot_cite_unrelated_prose_from_same_source():
    from sage_vllm_daily.editorial.protected_results import UnitPacket
    from sage_vllm_daily.editorial.writing_validation import (
        SourceCoverage,
        validate_source_coverage,
    )

    packet = UnitPacket(
        sources={"s1": "A proposal.\n| metric | 10 ms |"},
        contexts=[{"context_id": "c"}],
        units=[
            {
                "unit_id": "q",
                "context_id": "c",
                "kind": "statement",
                "subject": "提案",
                "metric": "结果",
                "predicate": "提出改进",
                "source_refs": [{"source_id": "s1", "quote": "A proposal."}],
            }
        ],
    )
    targets = [
        {
            "target": "source:1",
            "source_id": "s1",
            "text": "compiled table",
            "table": True,
            "source_quotes": ["| metric | 10 ms |"],
        }
    ]
    review = SourceCoverage(
        source_checks=[
            {"target": "source:1", "covered": True, "unit_ids": ["q"], "reason": "table covered"}
        ]
    )
    with pytest.raises(ValueError, match="source_coverage_unbound"):
        validate_source_coverage(review, targets, packet)


def test_source_coverage_does_not_require_a_fact_for_review_preamble():
    from sage_vllm_daily.editorial.writing_validation import source_targets

    targets = source_targets(
        {
            "prose": [
                {"source_id": "comment", "text": "Feedback on the implementation:"},
                {"source_id": "comment", "text": "The launch step leaks file descriptors."},
                {"source_id": "body", "text": "---"},
                {"source_id": "body", "text": "### Checklist"},
                {"source_id": "body", "text": "#### Testing"},
                {"source_id": "body", "text": "- [ ] I added performance tests"},
                {"source_id": "body", "text": "  on real hardware."},
                {"source_id": "body", "text": "- [x] Existing CI passed."},
                {"source_id": "body", "text": "### Limits"},
                {"source_id": "body", "text": "Only one device was tested."},
            ],
            "tables": {"tables": []},
        }
    )
    assert [row["text"] for row in targets] == [
        "The launch step leaks file descriptors.",
        "- [x] Existing CI passed.",
        "Only one device was tested.",
    ]
