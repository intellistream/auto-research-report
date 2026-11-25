import json

import httpx
import pytest
import test_production_writer as fixtures

card = fixtures.card
passed = fixtures.passed


def test_span_selection_restores_backticks_exactly():
    from sage_vllm_daily.editorial.reference_protocol import ReferenceProtocol

    text = "- Tests in `pool.py` (`Gate`): dense requests eager init."
    material = {"prose": [{"source_id": "s1", "line": 1, "text": text}], "tables": {"tables": []}}
    protocol = ReferenceProtocol({"s1": text}, material)
    span = protocol.material["prose"][0]["span_id"]
    result = protocol.resolve({"source_refs": [{"span_id": span}]})
    assert result["source_refs"] == [{"source_id": "s1", "quote": text}]
    assert protocol.resolve({"source_refs": [span]}) == result
    with pytest.raises(ValueError, match="unknown_span"):
        protocol.resolve({"source_refs": ["unknown"]})
    with pytest.raises(ValueError, match="unknown_span"):
        protocol.resolve({"source_refs": [{"span_id": "unknown"}]})
    with pytest.raises(ValueError, match="span_only"):
        protocol.resolve({"source_refs": [{"span_id": span, "quote": "rewritten"}]})


def test_span_id_cannot_survive_changed_source():
    from sage_vllm_daily.editorial.reference_protocol import ReferenceProtocol

    def catalog(text):
        return ReferenceProtocol(
            {"s1": text},
            {"prose": [{"source_id": "s1", "line": 1, "text": text}], "tables": {"tables": []}},
        )

    before, after = catalog("dense eager"), catalog("dense lazy")
    old_id = before.material["prose"][0]["span_id"]
    with pytest.raises(ValueError, match="unknown_span"):
        after.resolve({"source_refs": [{"span_id": old_id}]})


def test_short_wire_ids_keep_catalog_binding_and_exact_quotes():
    from sage_vllm_daily.editorial.reference_protocol import ReferenceProtocol

    def catalog(text):
        return ReferenceProtocol(
            {"s1": text},
            {"prose": [{"source_id": "s1", "line": 1, "text": text}], "tables": {"tables": []}},
            short_ids=True,
        )

    old, new = catalog("dense `eager`"), catalog("dense `lazy`")
    assert old.material["prose"][0]["span_id"] == "p1"
    assert old.digest() != new.digest(), "Local IDs cannot be used without the bound catalogue"
    assert (
        old.resolve({"source_refs": [{"span_id": "p1"}]})["source_refs"][0]["quote"]
        == "dense `eager`"
    )
    with pytest.raises(ValueError, match="unknown_span"):
        old.resolve({"source_refs": [{"span_id": "p01"}]})


def test_table_cells_are_selectable_without_flattening_markdown(card):
    from sage_vllm_daily.operators.report.write_content import (
        WritingLimits,
        make_reference_protocol,
        primary_material,
    )

    card.evidence_items[
        0
    ].text = "Latency (ms), lower is better.\n\n| config | before | after |\n| --- | --- | --- |\n| H100 | 12 | 9 |"
    sources, material = primary_material(card, WritingLimits())
    protocol = make_reference_protocol(sources, material)
    table = protocol.material["tables"]["tables"][0]
    assert "quote" not in table["evidence"][0]
    ref = protocol.resolve({"source_refs": [table["evidence"][0]]})["source_refs"][0]
    assert ref["quote"] in card.evidence_items[0].text
    assert table["rows"]  # Structured headers and rows remain in the reference catalog.


def test_compact_table_review_retains_whole_matching_grid_and_rejects_unseen_span(card):
    from sage_vllm_daily.operators.report.write_content import (
        WritingLimits,
        _compact_source,
        _review_source,
        _span_ids,
        make_reference_protocol,
        primary_material,
    )

    card.evidence_items[0].text = (
        "Only tested on H100.\n\n| Config | Before | After |\n| --- | --- | --- |\n| H100 | 12 | 9 |"
        "\n\n| Config | Before | After |\n| --- | --- | --- |\n| A100 | 31 | 29 |"
    )
    sources, material = primary_material(card, WritingLimits())
    protocol = make_reference_protocol(sources, material)
    compact = _compact_source(protocol)
    first, second = compact["tables"]["tables"]
    scoped = _review_source(compact, [{"target": "unit:one", "source_refs": [first["grid"][-1]]}])
    assert scoped["prose"] == compact["prose"]
    assert scoped["tables"]["tables"] == [first]
    assert [row["text"] for row in first["grid"]] == [
        "| Config | Before | After |",
        "| --- | --- | --- |",
        "| H100 | 12 | 9 |",
    ]
    with pytest.raises(ValueError, match="unseen_review_span"):
        protocol.resolve(
            {"source_refs": [second["grid"][-1]["span_id"]]}, visible_spans=_span_ids(scoped)
        )


def test_scoped_extraction_cannot_spread_conditions():
    from sage_vllm_daily.editorial.reference_protocol import restore_scopes

    result = restore_scopes(
        {
            "qualitative_findings": [
                {"unit_id": "on", "conditions": ["开关开启"], "version_boundary": "v0.26"},
                {"unit_id": "off", "conditions": ["开关关闭"], "version_boundary": None},
            ],
            "comparisons": [],
            "numeric_measurements": [],
            "mechanisms": [],
        }
    )
    assert result["qualitative_findings"][0]["conditions"] == ["开关开启"]
    assert result["qualitative_findings"][1]["conditions"] == ["开关关闭"]
    assert result["contexts"][0]["context_id"] != result["contexts"][1]["context_id"]
    assert all(c["conditions"] == [] for c in result["contexts"])
    with pytest.raises(ValueError, match="global_context"):
        restore_scopes({"contexts": [{"conditions": ["开关开启"]}]})


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "unknown_id",
        "manual_quote",
        "global_context",
        "review_field",
        "review_duplicate",
        "english",
        "translation_drop",
        "translation_identifier",
    ],
)
def test_production_span_only_transport_without_fixture_adapter(card, fault):
    from sage_vllm_daily.agents import LLMClient
    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.operators.report.write_content import (
        WriteReportCards,
        valid_writing_receipt,
    )

    text = "- Test in `pool.py`: dense models request eager init."
    card.evidence_items[0].text = text
    requests = []

    def respond(request):
        payload = json.loads(request.content)
        requests.append(payload)
        data = json.loads(payload["messages"][1]["content"])
        system = payload["messages"][0]["content"]
        source = data.get("source", data)
        ref = {"span_id": source["prose"][0]["span_id"]} if "prose" in source else None
        if "只写简短中文引言" in system or "只做定向中文转换" in system:
            result = {"text": "测试覆盖 dense 模型的初始化行为。"}
            if "translation_targets" in data:
                assert data.keys() == {"translation_targets"}
                result.pop("text")
                translations = {
                    "Dense models": "dense 模型",
                    "Requests eager init in `pool.py`.": "在 `pool.py` 请求立即初始化",
                    "Tests cover dense models": "测试覆盖 dense 模型",
                }
                result["translations"] = [
                    {"target": t["target"], "text": translations[t["original"]]}
                    for t in data["translation_targets"]
                ]
                if fault == "translation_drop":
                    result["translations"].pop()
                if fault == "translation_identifier":
                    next(t for t in result["translations"] if "pool.py" in t["text"])["text"] = (
                        "请求立即初始化"
                    )
        elif "独立语义审查" in system:
            result = {
                "groups": [
                    {
                        "target": t["target"],
                        "unsupported_fields": [],
                        "reason": "源文支持。",
                        "source_refs": [ref],
                    }
                    for t in data["required_groups"]
                ],
                "coverage_complete": True,
                "coverage_reason": "完整。",
                "omissions": [],
            }
            if fault == "review_field":
                result["groups"][0]["unsupported_fields"] = ["invented"]
            if fault == "review_duplicate":
                result["groups"][1] = result["groups"][0]
        elif "反向覆盖审查" in system:
            result = {
                "source_checks": [
                    {
                        "target": t["target"],
                        "covered": True,
                        "unit_ids": ["dense"],
                        "reason": "该段已完整保留。",
                    }
                    for t in data["source_targets"]
                ]
            }
        else:
            if fault == "unknown_id":
                ref = {"span_id": "invented"}
            if fault == "manual_quote":
                ref = {"source_id": "s1", "quote": text.replace("`", "")}
            result = {
                "qualitative_findings": [],
                "mechanisms": [
                    {
                        "unit_id": "dense",
                        "behavior_role": "validation",
                        "subject": {"text": "dense 模型", "source_refs": [ref]},
                        "action": {"text": "请求立即初始化", "source_refs": [ref]},
                        "triggers": [{"text": "测试覆盖 dense 模型", "source_refs": [ref]}],
                        "boundaries": [],
                        "version_boundary": None,
                    }
                ],
                "comparisons": [],
                "numeric_measurements": [],
            }
            if fault == "global_context":
                result["contexts"] = [{"context_id": "all"}]
            if fault == "english" or (fault and fault.startswith("translation_")):
                m = result["mechanisms"][0]
                m["subject"]["text"] = "Dense models"
                m["action"]["text"] = "Requests eager init in `pool.py`."
                m["triggers"][0]["text"] = "Tests cover dense models"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(result)}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 30},
            },
        )

    with LLMClient(
        ModelConfig("https://offline.invalid/v1", "fixture"),
        transport=httpx.MockTransport(respond),
        api_key="test-key",
    ) as client:
        batch = WriteReportCards(client=client).execute({"cards": [passed(card)]})
    result = batch["cards"][0]
    receipt = batch["writing_audit"][0]
    if fault and fault != "english":
        assert result.report_content is None
        assert receipt["status"] == "failed" and receipt["calls"] == (
            3 if fault.startswith("review_") else 2 if fault.startswith("translation_") else 1
        )
        assert receipt["recovery"]["route"] == "protocol"
    else:
        assert receipt["status"] == "written", receipt
        assert result.report_content.packet.units[0].source_refs[0].quote == text
        assert result.report_content.packet.contexts[0].conditions == []
        assert "测试覆盖 dense 模型" in result.report_content.packet.units[0].conditions
        assert valid_writing_receipt(result, receipt)
        from copy import deepcopy

        altered = deepcopy(receipt)
        altered["object_review"]["groups"][0]["unsupported_fields"] = ["text"]
        assert not valid_writing_receipt(result, altered)
        review_input = json.loads(requests[2]["messages"][1]["content"])
        assert not any(t["target"].startswith("context:") for t in review_input["required_groups"])
        receipt["span_catalog_digest"] = "0" * 64
        assert not valid_writing_receipt(result, receipt)
