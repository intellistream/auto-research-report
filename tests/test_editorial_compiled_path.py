"""The real entrypoint must consume compiled observations instead of raw tables."""

import json
from pathlib import Path

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.agents.editorial import EditorialAgent
from sage_vllm_daily.editorial.cli import read_packet


class Writer:
    def __init__(self):
        self.calls = []

    def run_structured(self, role, system, user, schema, budget):
        data = json.loads(user)
        self.calls.append(data)
        if data["task"] == "extract":
            raise AssertionError("A table must not be extracted by the writer")
        if data["task"] == "claim_review":
            return schema.model_validate(
                {
                    "reviews": [
                        dict(
                            claim_id=c["claim_id"],
                            comparisons=[
                                dict(
                                    segment_id=segment["segment_id"],
                                    source_object=c["subject"],
                                    text_object=segment["text"],
                                    object_relation="same",
                                    scope="retained",
                                    result="supported",
                                )
                                for segment in c["segments"]
                            ],
                            verdict="supported",
                            issue_code="none",
                            reason="scripted structural test",
                        )
                        for c in data["claims"]
                    ]
                }
            )
        sid = next(iter(data["sources"]))
        raw = data["sources"][sid]
        field = {
            "text": "仅根据给定证据说明变化。",
            "source_id": sid,
            "subject": raw.split()[0],
            "action": raw.split()[-1],
            "outcome": None,
        }
        return schema.model_validate({key: [field] for key in data["fields"]})


def test_real_multimodel_tables_reach_draft_without_table_extraction_calls():
    source = Path("docs/quality-cases/editorial-contracts-20261102/transfer-input.json")
    packet = read_packet(json.loads(source.read_text(encoding="utf-8")))
    harness = Writer()
    result = EditorialAgent(
        harness, Budget(packet.case_id, max_tokens=36000, max_tool_calls=0)
    ).write(packet.case_id, packet.title, packet.evidence_items)
    assert "measurement" in result.document.fields, (
        "Compiled tables must reach the actual drafting path"
    )
    assert len(result.tables.tables) == 3
    assert len(result.tables.observations) == 45
    assert all(c["task"] != "extract" for c in harness.calls)
    prompts = json.dumps(harness.calls, ensure_ascii=False)
    assert "| images per call |" not in prompts
    assert "342 / 334 → 263" not in prompts
    assert "did not compare generated text" in prompts
    assert "Not tested" in prompts
    requested = {name for c in harness.calls for name in c.get("fields", [])}
    assert not requested.intersection({"scope", "validation", "measurement"})
    assert "validation" in result.document.fields and "scope" in result.document.fields
    assert result.review_status == "needs_review"


def test_reviewer_tables_are_retained_but_never_sent_raw_or_selected_as_author_measurements():
    from test_editorial_contracts import source_item

    author = source_item("## Measurements\n| Case | Latency ms |\n|---|---|\n| a |12 -> 9|")
    review = source_item("| Case | Latency ms |\n|---|---|\n| b |999 -> 888|", item_id="review")
    review.source_type = "review_comment"
    harness = Writer()
    result = EditorialAgent(
        harness, Budget("review-tables", max_tokens=36000, max_tool_calls=0)
    ).write("review-tables", "Source", [review, author])
    assert "999" not in json.dumps(harness.calls)
    assert "999" not in result.document.fields["measurement"].text
    assert len(result.tables.tables) == 2


def test_unselected_truncated_review_table_stays_diagnostic_not_author_blocker():
    from test_editorial_contracts import source_item

    author = source_item("## Measurements\n| Case | Latency ms |\n|---|---|\n| a |12 -> 9|")
    review = source_item("| Arbitrary | Value |\n|---|---|\n| b |99|", item_id="review")
    review.source_type, review.truncated = "review_comment", True
    result = EditorialAgent(
        Writer(), Budget("review-diagnostic", max_tokens=36000, max_tool_calls=0)
    ).write("review-diagnostic", "Source", [review, author])
    assert result.tables.issues
    assert result.structural_pass


def test_compiled_result_survives_actual_cli_trace_clean_serialization():
    from test_editorial_contracts import source_item

    from sage_vllm_daily.agents import Trace
    from sage_vllm_daily.agents.editorial import EditorialResult

    item = source_item("## Measurements\n| Case | Latency ms |\n|---|---|\n| a |12 -> 9|")
    result = EditorialAgent(Writer(), Budget("archive", max_tokens=36000, max_tool_calls=0)).write(
        "archive", "Source", [item]
    )
    saved = Trace().clean(result.model_dump(mode="json"))
    assert EditorialResult.model_validate(saved) == result
