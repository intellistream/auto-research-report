"""Offline controls; no assertions about unobserved online model quality."""

import importlib.util
from pathlib import Path

import pytest


@pytest.fixture
def evaluator():
    spec = importlib.util.spec_from_file_location(
        "repair_eval", Path(__file__).parents[1] / "scripts/evaluate_section_repair.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pacer_covers_consecutive_requests_and_worker_restarts(evaluator, tmp_path):
    now = [100.0]

    def sleep(seconds):
        now[0] += seconds

    state = tmp_path / "pace.txt"
    first = evaluator.Pacer(state, clock=lambda: now[0], sleep=sleep)
    first(None)
    first(None)
    assert now[0] == 106
    evaluator.Pacer(state, clock=lambda: now[0], sleep=sleep)(None)
    assert now[0] == 112
    with pytest.raises(ValueError):
        evaluator.Pacer(state, interval=5)


def test_restore_charges_initial_usage(evaluator):
    budget = evaluator.restore_budget("card", {"tokens": 1234, "tool_calls": 2, "seconds": 23})
    assert budget.used["tokens"] == 1234
    assert budget.used["tool_calls"] == 2
    assert 23 <= budget.used["seconds"] < 24
    assert (budget.max_tokens, budget.max_tool_calls, budget.max_seconds) == (16384, 16, 120)


def test_preservation_detects_every_non_section_field(evaluator):
    card = {
        "analysis": {"text": "body"},
        "report_content": {"body": "publishable"},
        "evidence_items": [1],
        "round": 0,
        "report_section": {"section_id": "decode"},
    }
    revised = dict(card, report_section={"section_id": "prefill"})
    assert all(v["preserved"] for v in evaluator.preservation(card, revised).values())
    revised["round"] = 1
    assert not evaluator.preservation(card, revised)["non_section"]["preserved"]
    assert evaluator.preservation(card, revised)["prose"]["preserved"]


def test_metrics_failures_nulls_and_receipts(evaluator):
    def card(section):
        return {
            "report_section": {"section_id": section, "status": "confirmed"},
            "review_status": "pending",
        }

    rows = [
        dict(
            case_id="a",
            initial=card("decode"),
            final=card("prefill"),
            valid_section_verification=True,
        ),
        dict(
            case_id="b",
            initial=card("prefill"),
            final=card("decode"),
            valid_section_verification=False,
        ),
        dict(case_id="c", initial=card(None), final=None, error={"type": "BudgetExceeded"}),
    ]
    score = evaluator.metrics(rows, dict(a="prefill", b="prefill", c="prefill"))
    assert score["planned"] == 3
    assert score["accuracy"] == 1 / 3
    assert score["confirmed_correct"] == 1
    assert score["wrong_to_correct"] == score["correct_to_wrong"] == 1
    assert score["null"] == score["failures"] == 1


def test_confirmed_status_without_receipt_is_not_valid(evaluator):
    assert not evaluator.receipt_valid({"report_section": {"status": "confirmed"}})


def test_selection_uses_only_declared_effective_attempt(evaluator, tmp_path):
    cases = [{"id": f"case-{i}", "day": "2026-11-01"} for i in range(28)]
    evaluator.write_json(tmp_path / "production/inputs/manifest.json", {"cases": cases})
    evaluator.write_json(
        tmp_path / "effective-assessment.json",
        {"attempt_selection": [{"case_id": "case-0", "effective": "recovery"}]},
    )
    for case in cases:
        attempt = "recovery" if case["id"] == "case-0" else "production"
        evaluator.write_json(
            tmp_path / attempt / "cases" / case["id"] / "result.json",
            {
                "initial": {"id": case["id"]},
                "initial_usage": {"tokens": 1, "tool_calls": 0, "seconds": 2},
            },
        )
    for attempt in ("production", "recovery"):
        root = tmp_path / attempt
        evaluator.write_json(
            root / "manifest.json",
            {
                "artifacts_sha256": {
                    p.relative_to(root).as_posix(): evaluator.digest(p.read_bytes())
                    for p in (root / "cases").rglob("result.json")
                }
            },
        )
    rows = evaluator.select_initials(tmp_path)
    assert len(rows) == 28
    assert rows[0]["attempt"] == "recovery"
    assert "expected_section" not in str(rows)


@pytest.mark.parametrize("completion_tokens,content", [(20000, "{}"), (1, "not-json")])
def test_worker_archives_http200_before_rejection_without_retry(
    evaluator, tmp_path, monkeypatch, completion_tokens, content, snapshot, annotation
):
    import httpx

    import sage_vllm_daily.config as configuration
    from sage_vllm_daily.schemas import Analysis, EvidenceCard, EvidenceItem

    event = snapshot.events[0]
    card = EvidenceCard(
        event=event,
        analysis=Analysis.model_validate(annotation),
        analysis_source="fixture",
        evidence_items=[
            EvidenceItem(
                item_id="body",
                source_type="pr_body",
                locator=str(event.url),
                text=event.body,
                retrieved_at=event.observed_at,
                retrieved_round=0,
            )
        ],
    )
    case = tmp_path / "cases/card"
    evaluator.write_json(
        case / "input.json",
        dict(
            case_id=card.card_id,
            initial=card.model_dump(mode="json"),
            initial_usage=dict(tokens=100, tool_calls=1, seconds=3),
        ),
    )
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": completion_tokens,
                    "total_tokens": completion_tokens + 1,
                },
            },
        )

    original = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(respond))
    )
    monkeypatch.setattr(configuration, "personal_api_key", lambda config=None: "offline-secret")
    monkeypatch.setattr(
        configuration.ModelConfig,
        "from_env",
        lambda backend: configuration.ModelConfig(
            base_url="https://offline.invalid/v1", model="offline"
        ),
    )
    evaluator.worker(tmp_path, case, "new", "a6000")
    result = evaluator.read_json(case / "new/result.json")
    assert len(calls) == result["model_responses"] == 1
    assert result["error"] is not None
    archive = evaluator.read_json(case / "new/model-http/0001.json")
    assert archive["status_code"] == 200
    assert content in archive["wire_text"]
    assert "request_body" in archive


def test_invalid_usage_and_path_escape_rejected(evaluator, tmp_path):
    for usage in (
        dict(tokens=-1, tool_calls=0, seconds=0),
        dict(tokens=0, tool_calls=0, seconds=float("nan")),
    ):
        with pytest.raises(ValueError):
            evaluator.restore_budget("card", usage)
    with pytest.raises(ValueError):
        evaluator.confined(tmp_path, "../escape.json")
    exhausted = evaluator.restore_budget("card", dict(tokens=20000, tool_calls=20, seconds=130))
    assert exhausted.tokens == 20000
    assert exhausted.remaining_seconds == 0


def test_paced_client_survives_fresh_agent_import_and_preserves_hooks(evaluator):
    import subprocess
    import sys

    script = """
import sys
sys.path.insert(0, 'scripts')
import httpx
from evaluate_section_repair import paced_client_class
events = []
original = httpx.Client
httpx.Client = paced_client_class(original, lambda request: events.append('pace'))
# Production run_case imports this only after installing the client wrapper.
from sage_vllm_daily.agents.harness import LLMClient
assert httpx.Client | None
assert issubclass(httpx.Client, original)
hooks = {'request': [lambda request: events.append('original')]}
with httpx.Client(event_hooks=hooks, transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={'ok': True}))) as client:
    assert client.get('https://offline.invalid/').status_code == 200
assert events == ['original', 'pace']
assert len(hooks['request']) == 1
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
