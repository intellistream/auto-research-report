"""Evaluation tests are offline, including explicit live-adapter HTTP replay."""

import html
import json
import socket
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from sage_vllm_daily.agents.harness import Budget, LLMClient
from sage_vllm_daily.cli import main
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.eval.metrics import calculate_metrics, compare_results
from sage_vllm_daily.eval.runner import (
    DEFAULT_GUARD,
    _live_agents,
    evaluate_case,
    fixture_agents,
    run_suite,
)
from sage_vllm_daily.eval.seeds import analysis, assess_repair, generate_cases, load_gold
from sage_vllm_daily.review.fakes import FixtureSearcher, ScriptedResearcher
from sage_vllm_daily.review.loop import CompositeReviewer
from sage_vllm_daily.review.rules import rule_review
from sage_vllm_daily.schemas import EvidenceCardV2, ReviewIssue

SUITE = Path(__file__).resolve().parents[1] / "examples/eval"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("SAGE_CODEX_API_KEY", raising=False)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: pytest.fail("network"))
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **kw: pytest.fail("network"))


@pytest.fixture
def cases():
    return generate_cases(load_gold(SUITE))


def test_seed_generation_preserves_evidence_and_is_deterministic(cases):
    assert len([c for c in cases if c.mutation is None]) == 6
    assert {c.mutation.name for c in cases if c.mutation} == {
        "changed_number",
        "deleted_condition",
        "latency_as_throughput",
        "gpu_as_ascend",
        "gain_without_data",
        "citation_mismatch",
        "relevant_as_irrelevant",
    }
    assert [c.expected() for c in cases] == [c.expected() for c in generate_cases(load_gold(SUITE))]
    assert len({c.case_id for c in cases}) == len(cases)
    for case in cases:
        EvidenceCardV2.model_validate(case.card.model_dump())
        assert case.card.sources == case.gold.sources
        assert case.card.evidence == case.gold.evidence
        assert case.card.evidence_items == case.gold.evidence_items
        if case.mutation:
            assert analysis(case.card) != analysis(case.gold)
            assert assess_repair(case, case.card) == "present"
            assert assess_repair(case, case.gold) == "fixed"


def test_oracle_rejects_cosmetic_rewrite_and_measurement_reordering(cases):
    case = next(c for c in cases if c.mutation and c.mutation.name == "changed_number")
    changed = case.card.model_copy(deep=True)
    changed.measurements.reverse()
    changed.limitations.append("The researcher says everything is fixed.")
    assert assess_repair(case, changed) == "present"
    changed = case.gold.model_copy(deep=True)
    changed.effects[0].text = "A different claim needs independent adjudication."
    assert assess_repair(case, changed) == "unknown"
    assert assess_repair(case, case.gold) == "fixed"


def test_oracle_accepts_number_reformatting_and_recited_measurement_only(cases):
    # Live repair of ascend-19409::changed_number wrote 197.40 as "197.4" and cited
    # the full body; the measurement is correctly restored.
    case = next(c for c in cases if c.mutation and c.mutation.name == "changed_number")
    repaired = case.gold.model_copy(deep=True)
    for measurement in repaired.measurements:
        measurement.baseline = str(Decimal(str(measurement.baseline)).normalize())
        measurement.evidence_ids = list(measurement.evidence_ids)
    assert assess_repair(case, repaired) == "fixed"

    still_wrong = repaired.model_copy(deep=True)
    (path,) = case.mutation.changes
    index, key = int(path.split(".")[1]), path.rsplit(".", 1)[-1]
    setattr(still_wrong.measurements[index], key, case.mutation.changes[path])
    assert assess_repair(case, still_wrong) == "present"

    other_edit = repaired.model_copy(deep=True)
    other_edit.effects[0].text = "A different claim needs independent adjudication."
    assert assess_repair(case, other_edit) == "unknown"


def test_fixture_results_are_byte_reproducible_and_compare_previous(tmp_path):
    first = run_suite(SUITE, output=tmp_path)
    before = (tmp_path / "eval_results.jsonl").read_bytes()
    second = run_suite(SUITE, output=tmp_path)
    assert before == (tmp_path / "eval_results.jsonl").read_bytes()
    assert before == (tmp_path / "eval_results.previous.jsonl").read_bytes()
    assert first["metrics"] == second["metrics"]
    assert second["comparison"]["status"] == "compared"
    assert second["comparison"]["regressions"] == []
    assert first["metrics"]["execution_error_rate"]["count"] == 0
    assert first["metrics"]["costs"]["tokens"]["total"] == 0
    assert first["metrics"]["costs"]["seconds"]["total"] == 0
    assert "Erroneous release" in (tmp_path / "eval_report.md").read_text("utf-8")


def test_repair_release_and_guard_escalation_use_real_loop(cases):
    case = next(c for c in cases if c.case_id == "ascend-19409::changed_number")
    repaired = evaluate_case(
        case, mode="fixture", guard=DEFAULT_GUARD, agent_factory=fixture_agents
    )
    assert repaired["detected"] and repaired["auto_passed"]
    assert repaired["oracle"] == "fixed"
    assert [r["verdict"]["decision"] for r in repaired["review_log"]] == ["revise", "pass"]

    def broken(case, budget, stack):
        return (
            CompositeReviewer(),
            FixtureSearcher(budget=budget),
            ScriptedResearcher(never_fix=True),
        )

    result = evaluate_case(case, mode="fixture", guard=DEFAULT_GUARD, agent_factory=broken)
    assert not result["auto_passed"]
    assert result["oracle"] == "present"
    assert result["guards"] == ["no_progress"]
    guard = DEFAULT_GUARD.model_copy(update={"max_rounds": 1})
    result = evaluate_case(case, mode="fixture", guard=guard, agent_factory=broken)
    assert result["guards"] == ["max_rounds"]


def row(
    *, gold=False, passed=False, oracle="present", detected=False, initial="revise", error=None
):
    return {
        "expected": None if gold else {"issue_type": "unsupported", "field": "performance"},
        "auto_passed": passed,
        "oracle": oracle,
        "detected": detected,
        "initial_decision": initial,
        "rounds": 2,
        "error": error,
        "usage": {"tokens": 10, "tool_calls": 1, "seconds": 0},
        "guards": [] if passed else ["no_progress"],
        "final_status": "passed" if passed else "escalated",
    }


def test_denominators_count_false_release_not_just_reviewer_pass():
    rows = [
        row(gold=True, passed=True, initial="pass"),
        row(gold=True),
        row(passed=True),
        row(passed=True, oracle="fixed", detected=True),
        row(passed=True, oracle="unknown"),
        row(detected=True),
        row(error="RuntimeError"),
    ]
    metrics = calculate_metrics(rows)
    assert metrics["false_positive_rate"] == {"count": 1, "total": 2, "rate": 0.5}
    assert metrics["erroneous_release_rate"] == {"count": 1, "total": 5, "rate": 0.2}
    assert metrics["erroneous_among_released_rate"]["total"] == 3
    assert metrics["unsafe_release_upper_bound"]["rate"] == 0.4
    assert metrics["repaired_release_rate"]["rate"] == 0.2
    assert metrics["detection_by_issue_type"]["unsupported"]["rate"] == 0.4
    assert metrics["execution_error_rate"]["count"] == 1
    assert metrics["costs"]["tokens"]["total"] == 70
    assert metrics["guard_distribution"] == {"no_progress": 3}
    assert calculate_metrics([])["erroneous_release_rate"]["rate"] is None


def test_regressions_and_incompatible_baselines():
    old = {
        "signature": {"mode": "fixture"},
        "metrics": calculate_metrics([row(passed=True, oracle="fixed", detected=True)]),
    }
    now = {"signature": old["signature"], "metrics": calculate_metrics([row(passed=True)])}
    comparison = compare_results(now, old)
    assert set(comparison["regressions"]) >= {
        "erroneous_release_rate",
        "repaired_release_rate",
        "detection.unsupported",
    }
    now["signature"] = {"mode": "llm"}
    assert compare_results(now, old)["status"] == "incompatible"


def test_failures_retain_costs_and_never_serialize_exception_secrets(cases):
    case = cases[0]

    def failing(case, budget, stack):
        budget.add_tokens(17)
        raise RuntimeError("DO-NOT-LOG-THIS-SECRET")

    result = evaluate_case(case, mode="fixture", guard=DEFAULT_GUARD, agent_factory=failing)
    assert result["error"] == "RuntimeError"
    assert result["usage"]["tokens"] == 17
    assert result["final_status"] == "error" and not result["auto_passed"]
    assert "DO-NOT-LOG" not in json.dumps(result)


def test_detection_requires_matching_field(cases):
    from sage_vllm_daily.schemas import ReviewIssue

    case = next(c for c in cases if c.case_id == "ascend-19550::citation_mismatch")

    class WrongField(CompositeReviewer):
        def review(self, card, round):
            verdict = super().review(card, round)
            return verdict.model_copy(
                update={
                    "decision": "revise",
                    "issues": [
                        ReviewIssue(
                            issue_id="fake",
                            card_id=card.card_id,
                            field="problem",
                            issue_type="unsupported",
                            claim="Wrong field",
                            severity="major",
                            target="research",
                            source="llm",
                        )
                    ],
                }
            )

    result = evaluate_case(
        case,
        mode="fixture",
        guard=DEFAULT_GUARD,
        agent_factory=lambda c, b, s: (WrongField(), FixtureSearcher(), ScriptedResearcher()),
    )
    assert not result["detected"]


def test_live_wiring_uses_t7_t8_t9_shared_budget_with_offline_transport(cases, monkeypatch):
    """Grouped T7 calls via mocked HTTP; T8/T9 share its cumulative budget and cutoff."""
    from sage_vllm_daily.agents.harness import Trace
    from sage_vllm_daily.agents.research import ResearchAgent
    from sage_vllm_daily.agents.search import SearchAgent

    case = next(c for c in cases if c.case_id == "ascend-19550::gold")
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        wrapped = payload["messages"][-1]["content"]
        data = json.loads(html.unescape(wrapped.split(">", 1)[1].rsplit("</", 1)[0]))
        checks = []
        for unit in data["units"]:
            content = unit["content"]
            checks.append(
                {
                    "unit_id": unit["unit_id"],
                    "verdict": "supported",
                    "evidence_item_ids": content["evidence_ids"]
                    if isinstance(content, dict)
                    else ["pending"],
                    "problem": None,
                    "limitation_quote": None,
                }
            )
        response = {"units": checks}
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": json.dumps(response)}, "finish_reason": "stop"}
                ],
                "usage": {"total_tokens": 23},
            },
        )

    def client(config, **kwargs):
        return LLMClient(
            config, transport=httpx.MockTransport(handler), api_key="offline-placeholder", **kwargs
        )

    monkeypatch.setattr("sage_vllm_daily.eval.runner.LLMClient", client)
    config = ModelConfig(base_url="https://eval.example.invalid/v1", model="offline")
    trace = Trace()
    budget = Budget.from_config(case.card.card_id, DEFAULT_GUARD)
    with ExitStack() as stack:
        reviewer, searcher, researcher = _live_agents(case, budget, stack, config, trace)
        assert isinstance(searcher, SearchAgent) and isinstance(researcher, ResearchAgent)
        assert researcher.budget is searcher.budget is reviewer.budget is budget
        assert searcher.as_of == case.card.observed_at
    result = evaluate_case(
        case,
        mode="fixture",
        guard=DEFAULT_GUARD,
        agent_factory=lambda c, b, s: _live_agents(c, b, s, config, trace),
    )
    assert result["error"] is None
    assert result["auto_passed"]
    assert result["usage"]["tokens"] == 23 * 3
    assert len(requests) == 3
    assert [r["group"] for r in trace.records if r["role"] == "review"] == ["A1", "B1", "D1"]
    # The oracle's key must never reach the model; source prose may say "as expected".
    assert all('"expected"' not in request["messages"][-1]["content"] for request in requests)
    assert all('"oracle"' not in request["messages"][-1]["content"] for request in requests)


def test_cli_fixture_and_regression_exit_codes(tmp_path, monkeypatch, capsys):
    args = [
        "sage-daily",
        "eval",
        "--suite",
        str(SUITE),
        "--mode",
        "fixture",
        "--output",
        str(tmp_path),
    ]
    monkeypatch.setattr("sys.argv", args)
    assert main() == 0

    # Inject a real regression; do not depend on a known erroneous release
    # remaining unfixed in the production reviewer.
    def regressed_rules(card, *, profile):
        return rule_review(card, profile=profile) + [
            ReviewIssue(
                issue_id="test-regression",
                card_id=card.card_id,
                field="format",
                claim="Injected false positive",
                issue_type="format",
                severity="major",
                target="research",
                source="rule",
            )
        ]

    monkeypatch.setattr("sage_vllm_daily.review.loop.rule_review", regressed_rules)
    assert main() == 1
    assert "REGRESSION" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", args + ["--max-review-rounds", "0"])
    assert main() == 2


def test_live_mode_requires_key_and_does_not_overwrite_artifacts(tmp_path, monkeypatch):
    monkeypatch.setenv("SAGE_DAILY_BACKEND", "longcat")
    monkeypatch.delenv("LONGCAT_API_KEY", raising=False)
    run_suite(SUITE, output=tmp_path)
    before = (tmp_path / "eval_results.jsonl").read_bytes()
    with pytest.raises(ValueError, match="LONGCAT_API_KEY"):
        run_suite(SUITE, mode="llm", output=tmp_path)
    assert (tmp_path / "eval_results.jsonl").read_bytes() == before


def test_missing_or_duplicate_gold_and_explicit_missing_previous_fail(tmp_path):
    with pytest.raises(ValueError, match="no gold"):
        load_gold(tmp_path)
    root = tmp_path / "gold"
    root.mkdir()
    source = next((SUITE / "gold").glob("*.json")).read_bytes()
    (root / "a.json").write_bytes(source)
    (root / "b.json").write_bytes(source)
    with pytest.raises(ValueError, match="Duplicate"):
        load_gold(tmp_path)
    with pytest.raises(ValueError, match="previous"):
        run_suite(SUITE, output=tmp_path, previous=tmp_path / "missing.jsonl")


def test_seed_source_copies_retain_provenance():
    for path in (SUITE / "gold").glob("*.json"):
        if path.stem == "synthetic-doc-control":
            assert "SYNTHETIC" in json.loads(path.read_text("utf-8"))["sources"][0]["content"]
            continue
        assert path.read_bytes() == (SUITE.parent / "evidence" / path.name).read_bytes()
        assert (
            json.loads(path.read_text("utf-8"))["annotation_origin"] == "assistant_source_checked"
        )


def test_relevance_oracle_requires_complete_analysis_restoration(cases):
    case = next(c for c in cases if c.mutation and c.mutation.name == "relevant_as_irrelevant")
    result = case.card.model_copy(update={"relevant": True}, deep=True)
    assert assess_repair(case, result) == "unknown"
    assert assess_repair(case, case.card) == "present"
    assert assess_repair(case, case.gold) == "fixed"


def test_relevance_fixture_detection_and_true_irrelevant_control(cases):
    variants = [c for c in cases if c.mutation and c.mutation.name == "relevant_as_irrelevant"]
    assert len(variants) == 4
    for case in variants:
        result = evaluate_case(
            case, mode="fixture", guard=DEFAULT_GUARD, agent_factory=fixture_agents
        )
        assert result["detected"] and result["oracle"] == "fixed"
        assert result["final_card"]["relevant"]
        assert any(i["field"] == "relevance" for i in result["initial_issues"])
    control = next(c for c in cases if not c.gold.relevant)
    result = evaluate_case(
        control, mode="fixture", guard=DEFAULT_GUARD, agent_factory=fixture_agents
    )
    assert result["initial_decision"] == "pass" and result["auto_passed"]
    assert not result["final_card"]["relevant"] and result["rounds"] == 1


def test_original_sixteen_variants_do_not_regress(cases):
    variants = [c for c in cases if c.mutation and c.mutation.name != "relevant_as_irrelevant"]
    assert len(variants) == 16
    for case in variants:
        result = evaluate_case(
            case, mode="fixture", guard=DEFAULT_GUARD, agent_factory=fixture_agents
        )
        assert result["detected"]
        assert not (result["auto_passed"] and result["oracle"] == "present")
