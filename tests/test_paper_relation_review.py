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
