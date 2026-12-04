"""Keep safe post-extraction validation locations without logging model outputs."""

import json

from pydantic import BaseModel, field_validator

from sage_vllm_daily.contracts.stages import PreparedInput
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
from sage_vllm_daily.schemas import LoopGuardConfig


def run_failed_analysis(snapshot, failure, tmp_path):
    class Agent:
        def __init__(self, *args, **kwargs):
            self.trace = kwargs["trace"]
            self.trace.add_secret("synthetic-credential")

        def analyze(self, *args, **kwargs):
            raise failure

    prepared = PreparedInput(snapshot=snapshot, events=snapshot.events[:1])
    return AnalyzeEvents(
        None,
        None,
        LoopGuardConfig(
            max_tokens_per_card=1000, max_tool_calls_per_card=1, max_seconds_per_card=10
        ),
        agent_factory=Agent,
        continue_analysis_failures=True,
        checkpoint_path=tmp_path / "failed/analysis.json",
    ).execute(prepared.apply_to({}))


def test_post_extraction_validation_keeps_static_message_without_input(snapshot, tmp_path):
    class PolicyResult(BaseModel):
        result: str

        @field_validator("result")
        @classmethod
        def reject(cls, value):
            raise ValueError("Synthetic policy check failed for synthetic-credential")

    try:
        PolicyResult(result="synthetic-model-output-do-not-log")
    except ValueError as error:
        batch = run_failed_analysis(snapshot, error, tmp_path)
    record = next(row for row in batch["trace"].records if row.get("status") == "failed")
    assert record["validation_model"] == "PolicyResult"
    assert record["validation_details"] == [
        {
            "loc": ["result"],
            "type": "value_error",
            "msg": "Synthetic policy check failed for [redacted]",
        }
    ]
    wire = batch["trace"].to_jsonl()
    assert "synthetic-model-output-do-not-log" not in wire
    assert "synthetic-credential" not in wire
    assert len(batch["analysis_failures"]) == 1
    assert batch["analysis_receipts"][0].status == "failed"
    assert not batch["cards"]


def test_builtin_validation_does_not_echo_input_in_messages(snapshot, tmp_path):
    class Result(BaseModel):
        result: int

    try:
        Result(result="synthetic-model-output-do-not-log")
    except ValueError as error:
        batch = run_failed_analysis(snapshot, error, tmp_path)
    record = next(row for row in batch["trace"].records if row.get("status") == "failed")
    assert record["validation_details"] == [{"loc": ["result"], "type": "int_parsing"}]
    assert "synthetic-model-output-do-not-log" not in json.dumps(record)


def test_ordinary_exceptions_do_not_log_their_message(snapshot, tmp_path):
    batch = run_failed_analysis(snapshot, ValueError("synthetic-model-output-do-not-log"), tmp_path)
    record = next(row for row in batch["trace"].records if row.get("status") == "failed")
    assert record["error_type"] == "ValueError"
    assert "validation_details" not in record
    assert "synthetic-model-output-do-not-log" not in json.dumps(record)
