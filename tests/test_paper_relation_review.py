import json
from pathlib import Path

import pytest

from sage_vllm_daily.daily_report.paper_relations import paper_relation_issues
from sage_vllm_daily.daily_report.reader_delivery import (
    bind_reader_review,
    replay_reader_review,
    review_passages,
)

CASES = json.loads(Path("tests/fixtures/arxiv/relation-errors.json").read_text("utf-8"))


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
@pytest.mark.parametrize("correct", [False, True])
def test_paper_relationships_override_a_false_model_pass(case, correct):
    fields = dict(
        title_zh="论文方法和实验",
        problem="现有路径存在开销。",
        optimization=case["correct_method" if correct else "wrong_method"],
        effects_and_limits=case["correct_effect" if correct else "wrong_effect"],
    )
    sources = {"paper": case["source"]}
    _, catalog = review_passages(sources)
    raw = {
        "fields": {key: {"ok": True, "citations": list(catalog)} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": fields["effects_and_limits"],
                "citations": list(catalog),
                "display_quote": fields["effects_and_limits"],
            }
        ],
    }
    receipt = bind_reader_review(raw, fields, sources, catalog=catalog)
    if correct:
        assert paper_relation_issues(fields, sources) == {}
        assert receipt["fields"][case["field"]]["ok"]
    else:
        assert receipt["status"] == "needs_revision"
        assert not receipt["fields"][case["field"]]["ok"]
        receipt["status"] = "verified"
        with pytest.raises(ValueError, match="source relationships"):
            replay_reader_review(receipt, fields, sources)


def test_missing_source_does_not_trigger_a_relationship_rule():
    fields = dict(optimization=CASES[0]["wrong_method"], effects_and_limits="75%")
    assert paper_relation_issues(fields, {"paper": "Unrelated experiment."}) == {}


def test_inference_model_table_rejects_cache_attribution_and_false_monotonic_claim():
    table = (
        "Table 6\nTable 6: Training throughput and inference speed comparison between Alpha and Beta.\n"
        "Size | Alpha | Beta\n"
        "2.8B | 151 | 133 ×87.9%\n6.9B | 83.2 | 78.6 ×94.5%\n"
        "13B | 45.5 | 43.3 ×95.1%\n33B | 19.9 | 18.9 ×94.8%"
    )
    fields = {
        "title_zh": "复用缓存以降低动态注意力推理开销",
        "optimization": "把键侧计算结果放到缓存中，生成时复用。",
        "effects_and_limits": "复用后相对对照为 87.9% 到 95.1%，规模越大差距越小。",
    }
    from sage_vllm_daily.daily_report.paper_relations import paper_relation_findings

    assert set(paper_relation_findings(fields, {"table": table})) == {"attribution", "comparison"}
    fields["title_zh"] = "动态组合多个注意力头"
    fields["effects_and_limits"] = "整套模型与对照在 6.9B 的吞吐为 78.6 与 83.2 个词元每秒。"
    assert paper_relation_findings(fields, {"table": table}) == {}


@pytest.mark.parametrize(
    ("effect", "valid"),
    [
        ("单节点提速9.3%，双节点提速17.5%。", False),
        ("单节点（H200）提速9.3%，双节点（H100）提速17.5%。", False),
        ("单节点8×H100提速9.3%，双节点16×H200提速17.5%。", True),
        ("单节点 8xH100 提速9.3%，双节点 16xH200 提速17.5%。", True),
    ],
)
def test_distinct_node_configurations_are_kept_with_their_results(effect, valid):
    sources = {
        "experiment": (
            "Due to resource availability, single-node experiments were conducted using "
            "NVIDIA H100 GPUs while multi-node experiments were performed on NVIDIA H200 GPUs."
        )
    }
    fields = {"optimization": "按设备负载重新放置专家。", "effects_and_limits": effect}
    assert ("effects_and_limits" not in paper_relation_issues(fields, sources)) == valid
