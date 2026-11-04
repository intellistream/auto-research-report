"""Offline controls for the real-source sample-report experiment."""

import base64
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from sage_vllm_daily.agents import Trace
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.stages import PreparedInput
from sage_vllm_daily.schemas import LoopGuardConfig, ReviewVerdict

KEY = "offline-report-pair-credential"
BODY = "This change only corrects documentation spelling."
CONFIG = ModelConfig(base_url="https://model.example.invalid/v1", model="offline-model")


@pytest.fixture
def experiment():
    spec = importlib.util.spec_from_file_location(
        "report_pair_experiment", Path(__file__).parents[1] / "scripts/evaluate_report_pair.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def archives(tmp_path, experiment):
    root = tmp_path / "research"
    for day in experiment.DAYS:
        selected, candidates, history = [], [], []
        for repo in experiment.REPOSITORIES:
            for number in (30, 10, 20):
                common = {
                    "repo": repo,
                    "number": number,
                    "title": "Correct documentation spelling",
                    "url": f"https://github.com/vllm-project/{repo}/pull/{number}",
                    "body": BODY,
                }
                timestamp = day + "T01:00:00Z"
                selected.append(
                    {**common, "body_asof": timestamp, "body_origin": "current-before-cutoff"}
                )
                candidates.append(
                    {
                        **common,
                        "events": ["created"],
                        "created_at": timestamp,
                        "updated_at": timestamp,
                    }
                )
                history.append(
                    {
                        **common,
                        "state": "OPEN",
                        "createdAt": timestamp,
                        "updatedAt": timestamp,
                        "lastEditedAt": timestamp,
                        "mergedAt": None,
                        "closedAt": None,
                        "userContentEdits": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                    }
                )
        for name, data in (
            (f"selected-asof-{day.replace('-', '')}.json", selected),
            ("candidates.json", candidates),
            ("history-raw.json", history),
        ):
            experiment.write_json(root / day / name, data)
        (root / day / "report-content.json").write_text(
            "DO NOT READ: not even JSON", encoding="utf-8"
        )
    return root


@pytest.fixture
def prepared(tmp_path, experiment, archives):
    path = tmp_path / "prepared"
    manifest = experiment.prepare(archives, path)
    return path, manifest


def guard():
    return LoopGuardConfig(
        max_rounds=2, max_tokens_per_card=10000, max_tool_calls_per_card=4, max_seconds_per_card=30
    )


def analysis():
    return {
        "relevant": False,
        "relevance_reason": "只修正文档拼写",
        "category": "other",
        "problem": "拼写有误",
        "mechanism": "修正文档拼写",
        "evidence_level": "none",
        "performance_summary": None,
        "limitations": ["没有性能测量"],
        "evidence_quotes": [BODY],
    }


def response(content=None, status=200):
    return httpx.Response(
        status,
        json={
            "choices": [
                {
                    "message": {
                        "content": json.dumps(analysis(), ensure_ascii=False)
                        if content is None
                        else content
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        },
    )


def test_selection_is_fixed_before_analysis_and_body_bytes_are_preserved(experiment, prepared):
    path, manifest = prepared
    assert [
        (c["day"], c["repository"].split("/")[-1], c["pr_number"]) for c in manifest["cases"]
    ] == [
        (day, repo, number)
        for day in experiment.DAYS
        for repo in experiment.REPOSITORIES
        for number in (10, 20)
    ]
    assert not any("report-content" in name for name in manifest["files"])
    for day in experiment.DAYS:
        packet = PreparedInput.model_validate_json((path / f"prepared/{day}.json").read_bytes())
        assert len(packet.events) == len(packet.evidence) == 4
        assert all(a.item.text == BODY and not a.truncated for a in packet.evidence)
        assert all(a.sha256 == experiment.digest(BODY.encode()) for a in packet.evidence)
        assert all(a.response_id is None for a in packet.evidence)
        assert all(e.provenance == "github" for e in packet.events)
    assert "local reread" in manifest["observation_time_basis"]
    assert experiment.verify_prepared(path) == manifest


@pytest.mark.parametrize("change", ["body", "timestamp", "identity", "event"])
def test_prepare_rejects_unverified_material_without_replacement(
    experiment, archives, tmp_path, change
):
    day = experiment.DAYS[0]
    name = "history-raw.json" if change != "event" else "candidates.json"
    path = archives / day / name
    rows = experiment.read_json(path)
    row = next(r for r in rows if r["repo"] == "vllm" and r["number"] == 10)
    if change == "body":
        row["body"] = "Different source"
    elif change == "timestamp":
        row["lastEditedAt"] = "2026-11-03T00:00:00Z"
    elif change == "identity":
        row["url"] = "https://github.com/vllm-project/vllm/pull/999"
    else:
        row["events"] = ["merged"]
    experiment.write_json(path, rows)
    output = tmp_path / "rejected"
    with pytest.raises(ValueError):
        experiment.prepare(archives, output)
    assert not output.exists()


def test_historical_body_must_match_latest_complete_edit_before_cutoff(experiment):
    common = {
        "repo": "vllm",
        "number": 1,
        "title": "Title",
        "url": "https://github.com/vllm-project/vllm/pull/1",
    }
    selected = {
        **common,
        "body": BODY,
        "body_asof": "2026-10-28T01:00:00Z",
        "body_origin": "historical-edit",
    }
    candidate = {**common, "events": ["created"]}
    history = {
        **common,
        "body": "Future body",
        "state": "OPEN",
        "createdAt": "2026-10-28T00:00:00Z",
        "userContentEdits": {
            "nodes": [
                {"editedAt": "2026-10-29T00:00:00Z", "diff": "Future body"},
                {"editedAt": selected["body_asof"], "diff": BODY},
            ],
            "pageInfo": {"hasNextPage": False},
        },
    }
    event, _, _ = experiment.adapt_case(
        "2026-10-28", selected, candidate, history, datetime(2026, 11, 3, tzinfo=timezone.utc)
    )
    assert event.body == BODY
    history["userContentEdits"]["pageInfo"]["hasNextPage"] = True
    with pytest.raises(ValueError, match="incomplete"):
        experiment.adapt_case(
            "2026-10-28", selected, candidate, history, datetime(2026, 11, 3, tzinfo=timezone.utc)
        )


def test_http_archive_keeps_wire_before_rejection_and_redacts_secrets(experiment, tmp_path):
    archive = experiment.HTTPArchive(tmp_path, Trace(secrets=(KEY,)))
    wire = '{"choices":[{"message":{"content":"invalid JSON reason uses \\"quotes\\""}}]}'
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(400, text=wire)),
        event_hooks={"response": [archive]},
    ) as client:
        client.post("https://model.example.invalid/v1/chat/completions", json={"messages": []})
    first = experiment.read_json(tmp_path / "0001.json")
    assert first["wire_text"] == wire
    assert first["response_sha256"] == experiment.digest(wire.encode())
    assert base64.b64decode(first["wire_base64"]) == wire.encode()
    assert first["status_code"] == 400
    encoded = "".join(f"\\u{ord(c):04x}" for c in KEY)
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, text='{"content":"' + encoded + '"}')
        ),
        event_hooks={"response": [archive]},
    ) as client:
        client.post(
            "https://model.example.invalid", headers={"Authorization": "Bearer " + KEY}, json={}
        )
    second = (tmp_path / "0002.json").read_text(encoding="utf-8")
    assert KEY not in second and encoded not in second and "Authorization" not in second
    assert "[redacted]" in second
    assert KEY.encode() not in base64.b64decode(json.loads(second)["wire_base64"])


def test_all_initials_freeze_before_loop_with_explicit_budget_restart_and_no_search(
    experiment, prepared, tmp_path, monkeypatch
):
    from sage_vllm_daily.review.fakes import FixtureSearcher
    from sage_vllm_daily.review.llm_reviewer import LLMReviewer

    requests, reviewed = [], []

    def handler(request):
        requests.append(request)
        assert "response_format" not in json.loads(request.content)
        if '"source_spans"' in json.loads(request.content)["messages"][1]["content"]:
            payload = json.loads(request.content)["messages"][1]["content"]
            result = {"section_id": None, "reason": "仅修改文档拼写。", "evidence_span_ids": []}
            if "candidate" in payload:
                result["decision"] = "insufficient"
            return response(json.dumps(result))
        return response()

    def review(self, card, *, budget):
        # Stage separation is an explicit fresh experiment budget, not live resume.
        assert budget.tokens == 5
        assert len(requests) == 17 + len(reviewed)
        reviewed.append(card.model_dump(mode="json"))
        budget.add_tokens(7)
        return ReviewVerdict(
            card_id=card.card_id, round=budget.round, decision="pass", issues=[], claim_checks=[]
        )

    def unwanted_search(*args, **kwargs):
        raise AssertionError("Search must not run without a source-gap issue")

    monkeypatch.setattr(LLMReviewer, "review", review)
    monkeypatch.setattr(FixtureSearcher, "search", unwanted_search)
    path, manifest = prepared
    initial_output = tmp_path / "initial"
    completed = experiment.run(
        path, initial_output, CONFIG, guard(), KEY, transport=httpx.MockTransport(handler)
    )
    assert completed["status"] == "completed"
    assert len(requests) == 16 and reviewed == []
    output = tmp_path / "loop"
    completed = experiment.run(
        initial_output,
        output,
        CONFIG,
        guard(),
        KEY,
        phase="loop",
        transport=httpx.MockTransport(handler),
    )
    assert completed["status"] == "completed"
    assert len(requests) == 24 and len(reviewed) == 8
    for case in manifest["cases"]:
        row = experiment.read_json(output / "cases" / case["id"] / "result.json")
        assert row["initial_card"] == row["no_loop"]
        assert row["initial_card_sha256"] == row["loop_input_sha256"]
        assert row["no_loop"]["review_status"] == "needs_review"
        assert row["current_loop"]["review_status"] == "auto_passed"
        assert row["usage"]["tokens"] == 12 and row["initial_usage"]["tokens"] == 10
        assert row["combined_usage"]["tokens"] == 22 and row["budget_restarted_after_initial"]
        assert row["search_calls"] == 0 and row["http_responses"] == 1
        assert (output / "initial-snapshot/cases" / case["id"] / "raw-http/0001.json").exists()
        assert row["no_loop"]["analysis"] == row["current_loop"]["analysis"]
        assert any(r.get("node") == "ReviewAgentNode" for r in row["trace"])
    reports = tmp_path / "reports"
    experiment.render(output, reports)
    for day in experiment.DAYS:
        baseline = (reports / day / "no_loop.md").read_text(encoding="utf-8")
        current = (reports / day / "current_loop.md").read_text(encoding="utf-8")
        assert "needs_review" in baseline and "auto_passed" in current
        for field in ("拼写有误", "修正文档拼写", "没有性能测量", BODY):
            assert field in baseline and field in current
        assert baseline.count("### #") == current.count("### #") == 4
        assert "write-entry" in baseline and "不代表全日覆盖" in current


def test_initial_failure_is_retained_and_never_retried_as_new_attempt(
    experiment, prepared, tmp_path
):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(503, text="Unavailable")

    path, manifest = prepared
    output = tmp_path / "failed-run"
    result = experiment.run(
        path, output, CONFIG, guard(), KEY, transport=httpx.MockTransport(handler)
    )
    assert result["status"] == "completed_with_failures"
    assert len(requests) == 16 and len(result["failures"]) == 8
    for case in manifest["cases"]:
        folder = output / "cases" / case["id"]
        row = experiment.read_json(folder / "result.json")
        assert row["initial_card"] is row["no_loop"] is row["current_loop"] is None
        assert row["error"] == {"stage": "initial", "type": "InitialAnalysisFailed"}
        assert (folder / "analysis-failure.json").exists()
        assert experiment.read_json(folder / "raw-http/0001.json")["status_code"] == 503
    reports = tmp_path / "failure-reports"
    experiment.render(output, reports)
    assert (reports / experiment.DAYS[0] / "no_loop.md").read_text(encoding="utf-8").count(
        "未产生有效分析"
    ) == 4
    with pytest.raises(ValueError, match="already exists"):
        experiment.run(path, output, CONFIG, guard(), KEY, transport=httpx.MockTransport(handler))
    assert len(requests) == 16
    loop_output = tmp_path / "failed-loop"
    result = experiment.run(
        output,
        loop_output,
        CONFIG,
        guard(),
        KEY,
        phase="loop",
        transport=httpx.MockTransport(handler),
    )
    assert result["status"] == "completed_with_failures" and len(requests) == 16


def test_tampered_inputs_and_changed_implementation_fail_before_model(
    experiment, prepared, tmp_path, monkeypatch
):
    path, manifest = prepared
    with monkeypatch.context() as patch:
        patch.setattr(experiment, "implementation_fingerprints", lambda: {})
        with pytest.raises(ValueError, match="Implementation changed"):
            experiment.run(path, tmp_path / "invalid-code", CONFIG, guard(), KEY)
    source = path / manifest["cases"][0]["prepared"]
    source.write_text(source.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(ValueError, match="changed"):
        experiment.run(path, tmp_path / "invalid-input", CONFIG, guard(), KEY)
    assert not (tmp_path / "invalid-code").exists()
    assert not (tmp_path / "invalid-input").exists()


def test_loop_transport_failure_preserves_all_initials_and_wire_responses(
    experiment, prepared, tmp_path
):
    path, manifest = prepared
    initial = tmp_path / "initial"
    experiment.run(
        path, initial, CONFIG, guard(), KEY, transport=httpx.MockTransport(lambda _: response())
    )
    calls = []

    def unavailable(request):
        calls.append(request)
        assert "response_format" not in json.loads(request.content)
        return httpx.Response(503, text="Unavailable")

    output = tmp_path / "loop"
    experiment.run(
        initial,
        output,
        CONFIG,
        guard(),
        KEY,
        phase="loop",
        transport=httpx.MockTransport(unavailable),
    )
    assert len(calls) == 8
    for case in manifest["cases"]:
        folder = output / "cases" / case["id"]
        row = experiment.read_json(folder / "result.json")
        assert row["no_loop"] == row["initial_card"]
        assert row["current_loop"]["final_status"] == "escalated"
        assert row["current_loop"]["analysis"] == row["initial_card"]["analysis"]
        assert row["review_log"][0]["guard"]
        assert experiment.read_json(folder / "raw-http/0001.json")["status_code"] == 503


def test_loop_rejects_incomplete_or_changed_initial_stage_before_requests(
    experiment, prepared, tmp_path
):
    path, _ = prepared
    initial = tmp_path / "initial"
    manifest = experiment.run(
        path, initial, CONFIG, guard(), KEY, transport=httpx.MockTransport(lambda _: response())
    )
    manifest["status"] = "running"
    experiment.write_json(initial / "manifest.json", manifest)
    with pytest.raises(ValueError, match="completed"):
        experiment.run(
            initial, tmp_path / "rejected-incomplete", CONFIG, guard(), KEY, phase="loop"
        )
    manifest["status"] = "completed"
    experiment.write_json(initial / "manifest.json", manifest)
    first = initial / "cases" / manifest["cases"][0]["id"] / "initial-card.json"
    first.write_text(first.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(ValueError, match="artifact changed"):
        experiment.run(initial, tmp_path / "rejected-change", CONFIG, guard(), KEY, phase="loop")
    assert not (tmp_path / "rejected-incomplete").exists()
    assert not (tmp_path / "rejected-change").exists()
