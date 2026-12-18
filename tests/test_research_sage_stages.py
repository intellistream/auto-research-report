"""Offline public fixtures through real isage; paid Host traffic is mocked."""

import importlib.metadata
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import test_topic_research_synthesis as fixture
from research_agent_core.contracts import Checkpoint
from test_deep_research_quality_bugs import sources as reading_sources

from sage_vllm_daily.agents.harness import Budget, LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.research.stages import (
    DeepStageOptions,
    PublicResearchStages,
    ResumeRejected,
    fingerprint,
    staged_workflow,
)
from sage_vllm_daily.topics import evidence_reading as reader
from sage_vllm_daily.topics import query
from sage_vllm_daily.topics.model_budget import CountedModel
from sage_vllm_daily.topics.query_plan import build_query_plan
from sage_vllm_daily.topics.verification import Deadline, ResearchDeadline


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for name in (
        "SAGE_DEEP_STAGE_BACKEND",
        "SAGE_RESEARCH_CONTEXT_MODE",
        "OPENCODE_GO_API_KEY",
        "GENNOVA_9470_API_KEY",
        "LONGCAT_API_KEY",
        "SAGE_CODEX_API_KEY",
        "GITHUB_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0)


def public_sources():
    recent = {
        "id": "paper-1",
        "workId": "paper-1",
        "title": "Prefill Decode KV cache inference",
        "summary": fixture.SUMMARY,
        "url": "https://arxiv.org/abs/2611.00001v1",
        "publishedAt": "2026-11-21T17:00:00Z",
        "track": "recent",
        "readDepth": "abstract_only",
    }
    baseline = {
        **recent,
        "id": "baseline",
        "workId": "baseline",
        "track": "background",
        "publishedAt": "2017-06-01T00:00:00Z",
        "url": "https://arxiv.org/abs/1706.00001v1",
    }
    pr = {
        **recent,
        "id": "pr-1",
        "workId": "pr-1",
        "repository": "vllm-project/vllm",
        "eventAt": "2026-11-21T17:00:00Z",
        "url": "https://github.com/vllm-project/vllm/pull/701",
        "readDepth": "metadata_excerpt",
    }
    return [recent, baseline, pr]


def run_three(backend, directory, bad, unknown):
    from sage.runtime.job_manager import JobManager

    manager = JobManager()
    jobs_before, deleted_before = set(manager.jobs), set(manager.deleted_jobs)
    session = PublicResearchStages(backend, {"fixture": "kv-methods"}, DeepStageOptions(directory))
    try:
        sources = public_sources()
        retrieved = session.stage(
            "retrieve", [*sources, None] if bad else sources, lambda row: row if row["id"] else None
        )
        candidates = [row["value"] for row in retrieved if row["status"] == "ok"]
        if bad:
            candidates.append({"id": "bad-screen"})
        selected = session.screen(
            candidates,
            build_query_plan("compare KV cache methods and implementations"),
            ["KV cache"],
            query.REPOSITORIES,
        )
        readings = [fixture.reading(row) for row in selected]
        if bad:
            readings.append({"sourceId": "bad-read", "readStatus": "read", "excerpts": []})
        outcomes = session.read_shards(readings, selected, unknown_ids={"pr-1"} if unknown else ())
        result = {
            "selected": [row["id"] for row in selected],
            "pools": {row["id"]: "pr" if row.get("repository") else "paper" for row in selected},
            "readings": [row["value"] for row in outcomes if row["status"] == "ok"],
            "hashes": [
                (row["kind"], row["input_hash"], row["output_hash"]) for row in session.records
            ],
            "statuses": [[item["status"] for item in row["items"]] for row in session.records],
            "settlement": session.summary()["settlement_state"],
        }
        for record in session.records:
            checkpoint = Checkpoint.from_dict(record["checkpoint"])
            assert all(
                len(item) <= 96
                for item in (*checkpoint.completed_steps, checkpoint.input_hash, checkpoint.run_id)
            )
        if backend == "sage":
            assert importlib.metadata.version("isage") == "0.3.2.4"
            assert all(
                m.reaped and m.child_exitcode == 0 and m.jobs_remaining == 0
                for m in session.metrics
            )
            assert all(m.threads_after <= m.threads_before for m in session.metrics)
            (directory / "resources.json").write_text(
                json.dumps([asdict(m) for m in session.metrics]), encoding="utf-8", newline="\n"
            )
        return result
    finally:
        session.close()
        jobs_after, deleted_after = set(manager.jobs), set(manager.deleted_jobs)
        (directory / "host-jobmanager.json").write_text(
            json.dumps(
                {
                    "before": {"jobs": sorted(jobs_before), "deleted_jobs": sorted(deleted_before)},
                    "after": {"jobs": sorted(jobs_after), "deleted_jobs": sorted(deleted_after)},
                }
            ),
            encoding="utf-8",
            newline="\n",
        )
        assert jobs_after == jobs_before
        assert deleted_after == deleted_before


@pytest.mark.parametrize(
    "bad,unknown",
    [(False, False), (True, False), (True, True)],
    ids=["healthy", "isolated", "unknown"],
)
def test_three_stages_have_identical_semantics_and_hashes(tmp_path, bad, unknown):
    direct = run_three("python", tmp_path / "python", bad, unknown)
    sage = run_three("sage", tmp_path / "sage", bad, unknown)
    assert direct == sage and fingerprint(direct) == fingerprint(sage)
    assert set(direct["selected"]) == {"paper-1", "baseline", "pr-1"}
    if bad:
        assert [row.count("failed") for row in direct["statuses"]] == [1, 1, 1]
    if unknown:
        assert direct["settlement"] == "pending" and direct["statuses"][2].count("pending") == 1
        assert {row["sourceId"] for row in direct["readings"]} == {"paper-1", "baseline"}
    (tmp_path / "equivalence.json").write_text(
        json.dumps(sage, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n"
    )


def test_three_stages_preserve_unrelated_host_jobs_and_tombstones(tmp_path):
    from sage.runtime.job_manager import JobManager, JobRecord

    manager = JobManager()
    jobs_before, deleted_before = set(manager.jobs), set(manager.deleted_jobs)
    job_id, deleted_id = str(uuid4()), str(uuid4())
    record = JobRecord(
        uuid=job_id,
        env_name="unrelated-prior-test",
        pipeline_size=0,
        autostop=False,
        compiled_graph=None,
    )
    record.mark_stopped()
    tombstone = {**record.get_status(), "uuid": deleted_id}
    manager.jobs[job_id] = record
    manager.deleted_jobs[deleted_id] = tombstone
    try:
        for name, bad, unknown in (
            ("healthy", False, False),
            ("isolated", True, False),
            ("unknown", True, True),
        ):
            test_three_stages_have_identical_semantics_and_hashes(tmp_path / name, bad, unknown)
            assert manager.jobs[job_id] is record
            assert manager.deleted_jobs[deleted_id] is tombstone
    finally:
        manager.jobs.pop(job_id, None)
        manager.deleted_jobs.pop(deleted_id, None)
    assert set(manager.jobs) == jobs_before
    assert set(manager.deleted_jobs) == deleted_before


@pytest.mark.parametrize("backend", ["python", "sage"])
@pytest.mark.parametrize("completed", [1, 2], ids=["retrieve", "screen"])
def test_checkpoint_resume_skips_completed_work_and_rejects_mismatches(
    tmp_path, backend, completed
):
    sources, calls = public_sources(), []

    def execute(value):
        calls.append(value["id"])
        return value

    session = PublicResearchStages(backend, {"fixture": 1}, DeepStageOptions(tmp_path))
    for name in ("retrieve", "screen")[:completed]:
        session.stage(name, sources, execute)
    session.close()
    calls.clear()
    resumed = PublicResearchStages(backend, {"fixture": 1}, DeepStageOptions(tmp_path, resume=True))
    try:
        for name in ("retrieve", "screen", "read_shard"):
            resumed.stage(name, sources, execute)
        assert len(calls) == (3 - completed) * 3 and len(resumed.records) == 3
        resumed.cursor = 0
        with pytest.raises(ResumeRejected):
            resumed.stage("retrieve", [{"id": "changed"}], execute)
    finally:
        resumed.close()
    with pytest.raises(ResumeRejected):
        PublicResearchStages(backend, {"fixture": 2}, DeepStageOptions(tmp_path, resume=True))


@pytest.mark.parametrize("backend", ["python", "sage"])
def test_unknown_checkpoint_never_replays(tmp_path, backend):
    session = PublicResearchStages(backend, {"fixture": 1}, DeepStageOptions(tmp_path))
    session.read_shards(
        [fixture.reading(public_sources()[0])], public_sources(), unknown_ids={"paper-1"}
    )
    before = (tmp_path / "checkpoint.json").read_bytes()
    session.close()
    with pytest.raises(ResumeRejected, match="unsettled"):
        PublicResearchStages(backend, {"fixture": 1}, DeepStageOptions(tmp_path, resume=True))
    assert (tmp_path / "checkpoint.json").read_bytes() == before


def test_checkpoint_is_machine_only(tmp_path):
    session = PublicResearchStages(
        "sage", {"query": "public synthetic goal"}, DeepStageOptions(tmp_path)
    )
    try:
        session.stage("retrieve", [{"text": "PUBLIC BODY NOT IN CHECKPOINT"}], lambda row: row)
        text = (tmp_path / "checkpoint.json").read_text(encoding="utf-8")
        assert "PUBLIC BODY" not in text and "synthetic goal" not in text
        Checkpoint.from_dict(json.loads(text)["stages"][0]["checkpoint"])
    finally:
        session.close()


def test_cancel_reaps_real_child_and_stops_new_dispatches(tmp_path):
    cancelled, entered = threading.Event(), threading.Event()

    class Cancellation:
        def is_cancelled(self):
            return cancelled.is_set()

    session = PublicResearchStages(
        "sage",
        {"fixture": 1},
        DeepStageOptions(tmp_path, cancellation=Cancellation(), grace_seconds=0.05),
    )
    sends = []

    def slow(value):
        sends.append(1)
        entered.set()
        while not cancelled.wait(0.01):
            pass
        session.check()

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(session.stage, "retrieve", [1, 2], slow)
            assert entered.wait(10)
            started = time.monotonic()
            cancelled.set()
            with pytest.raises(ResearchDeadline):
                future.result(timeout=5)
        assert len(sends) == 1
        assert session.metrics[-1].reaped and session.metrics[-1].child_exitcode is not None
        assert time.monotonic() - started < 2
        paid_sends = []

        class HostModel:
            trace = SimpleNamespace(records=[])

            def complete(self):
                paid_sends.append(1)

        with pytest.raises(ResearchDeadline):
            session.fence_model(HostModel()).complete()
        assert paid_sends == [] and session.host_model_intent is False
        (tmp_path / "cancel.json").write_text(
            json.dumps(
                {
                    "metrics": asdict(session.metrics[-1]),
                    "reap_ms": (time.monotonic() - started) * 1000,
                    "new_sends_after_cancel": len(sends) - 1,
                    "paid_sends_after_cancel": len(paid_sends),
                }
            ),
            encoding="utf-8",
            newline="\n",
        )
    finally:
        session.close()


@pytest.mark.parametrize("failure", ["unknown", "valueerror", "unavailable"])
@pytest.mark.parametrize("backend", ["python", "sage"])
def test_host_reading_preserves_native_half_pool_and_unknown_isolation(
    tmp_path, monkeypatch, failure, backend
):
    papers, prs = reading_sources()
    budget = Budget("topic-evidence-reading", max_tokens=180000, max_seconds=120)
    deadline = Deadline(600)
    monkeypatch.setattr(deadline, "budget", lambda *args: budget)
    monkeypatch.setattr(reader, "READING_STAGE_TOKENS", 180000)
    allocations = []
    original_init = reader._ReadingBudget.__init__

    def observe_pool(self, parent, token_share):
        if parent is budget:
            allocations.append(token_share)
        original_init(self, parent, token_share)

    monkeypatch.setattr(reader._ReadingBudget, "__init__", observe_pool)
    sent = []

    def respond(request):
        _, data = fixture.unpack(request)
        ids = [source["sourceId"] for source in data["sources"]]
        sent.extend(ids)
        if "pr0" in ids:
            if failure == "unknown":
                raise httpx.RemoteProtocolError("synthetic unknown", request=request)
            if failure == "valueerror":
                raise ValueError("synthetic ambiguous send")
            return httpx.Response(503)
        response = fixture.response(
            {"readings": [fixture.reading(source) for source in data["sources"]]}
        ).json()
        response["usage"] = {
            "prompt_tokens": 9000,
            "completion_tokens": 1000,
            "total_tokens": 10000,
        }
        return httpx.Response(200, json=response)

    session = PublicResearchStages(backend, {"fixture": "host-reading"}, DeepStageOptions(tmp_path))
    try:
        with LLMClient(
            ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
            api_key="offline-key",
            transport=httpx.MockTransport(respond),
        ) as model:
            with httpx.Client(
                transport=httpx.MockTransport(lambda _: httpx.Response(404))
            ) as client:
                workflow = staged_workflow(query._ResearchWorkflow, session)(
                    "compare cache methods and implementations",
                    CountedModel(model, deadline, max_attempts=20),
                    client,
                    start=datetime(2026, 11, 1, tzinfo=timezone.utc),
                    end=fixture.NOW,
                    repositories=query.REPOSITORIES,
                    token="",
                    deadline=deadline,
                    progress=None,
                )
                workflow.papers, workflow.pull_requests = papers, prs
                workflow.pr_decisions = [
                    {"sourceId": row["id"], "relevance": "direct"} for row in prs
                ]
                workflow.plan = SimpleNamespace(
                    model_dump=lambda: {
                        "originalQuery": "compare cache methods and implementations"
                    }
                )
                rows = workflow._read_evidence()
                assert "pr0" not in {row["sourceId"] for row in rows}
                assert all(f"pr{i}" in {row["sourceId"] for row in rows} for i in range(1, 6))
                assert all(sent.count(f"pr{i}") == 1 for i in range(6))
                assert session.summary()["settlement_state"] == "pending"
                assert any(row["status"] == "pending" for row in session.records[-1]["items"])
                assert allocations[0] == 90000
                assert 0 < budget.tokens <= 180000
                (tmp_path / "host-reading.json").write_text(
                    json.dumps(
                        {
                            "pr_pool": allocations[0],
                            "total_pool": budget.max_tokens,
                            "used_or_reserved": budget.tokens,
                            "sends": sent,
                            "pending": sum(
                                row["status"] == "pending" for row in session.records[-1]["items"]
                            ),
                        }
                    ),
                    encoding="utf-8",
                    newline="\n",
                )
        before = len(sent)
    finally:
        session.close()
    with pytest.raises(ResumeRejected):
        PublicResearchStages(
            backend, {"fixture": "host-reading"}, DeepStageOptions(tmp_path, resume=True)
        )
    assert len(sent) == before


@pytest.mark.parametrize("backend", ["python", "sage"])
def test_query_route_preserves_native_search(tmp_path, backend):
    calls = []

    def respond(request):
        calls.append(str(request.url))
        return fixture.frozen_sources(request)

    baseline = query.run_query(
        fixture.PUBLIC_QUERY,
        now=fixture.NOW,
        github_token="",
        transport=httpx.MockTransport(respond),
    )
    calls.clear()
    result = query.run_query(
        fixture.PUBLIC_QUERY,
        now=fixture.NOW,
        github_token="",
        transport=httpx.MockTransport(respond),
        deep_stage_backend=backend,
        deep_stage_options=DeepStageOptions(tmp_path),
    )
    assert result["papers"] and result["pullRequests"]
    for key in ("papers", "pullRequests", "coverage", "review", "synthesisStatus"):
        assert result[key] == baseline[key]
    assert {row["kind"] for row in result["deepStages"]["stages"]} >= {"retrieve", "screen"}
    assert len(calls) <= 20


@pytest.mark.parametrize(
    "body",
    [None, "", " \r\n\t ", "<!-- 作者未填写技术说明 -->"],
    ids=["null", "empty", "whitespace", "comment"],
)
@pytest.mark.parametrize("bad_peer", [False, True], ids=["clean", "malformed"])
def test_metadata_only_pr_matches_native_query(tmp_path, body, bad_peer):
    def respond(request):
        response = fixture.frozen_sources(request)
        if request.url.host != "api.github.com":
            return response
        data = response.json()
        healthy = deepcopy(data["items"][0])
        healthy["number"] = 702
        healthy["pull_request"]["html_url"] = "https://github.com/vllm-project/vllm/pull/702"
        malformed = deepcopy(healthy)
        malformed["number"], malformed["title"] = 703, None
        malformed["pull_request"]["html_url"] = "https://github.com/vllm-project/vllm/pull/703"
        data["items"][0]["body"] = body
        data["items"].append(healthy)
        if bad_peer:
            data["items"].append(malformed)
        data["total_count"] = len(data["items"])
        return httpx.Response(200, json=data)

    args = dict(
        now=fixture.NOW,
        github_token="",
        repositories=("vllm-project/vllm",),
        transport=httpx.MockTransport(respond),
    )
    native = query.run_query(fixture.PUBLIC_QUERY, **args)
    expected = {fixture.PR_ID, "pr-vllm-702"}
    assert {row["id"] for row in native["pullRequests"]} == expected
    metadata = next(row for row in native["pullRequests"] if row["id"] == fixture.PR_ID)
    assert metadata["summary"] == ""
    if body is None or not body.strip():
        assert metadata["evidenceLevel"] == "GitHub PR 元数据"
    github = next(row for row in native["coverage"]["sources"] if row["source"] == "GitHub")
    assert github["returned"] == 2
    assert github["status"] == ("limited" if bad_peer else "complete")
    assert github["queries"] and all(
        row["identityRejected"] == int(bad_peer) for row in github["queries"]
    )
    assert native["papers"] and native["researchProcess"]["model_attempts"] == 0
    results = {
        "native": {
            "ids": [row["id"] for row in native["pullRequests"]],
            "coverage": native["coverage"],
        }
    }
    for backend in ("python", "sage"):
        staged = query.run_query(
            fixture.PUBLIC_QUERY,
            **args,
            deep_stage_backend=backend,
            deep_stage_options=DeepStageOptions(tmp_path / backend),
        )
        for key in ("papers", "pullRequests", "coverage", "review", "synthesisStatus"):
            assert staged[key] == native[key]
        for key in ("searchReceipts", "evidenceCoverage", "retrievalBudget"):
            assert staged["researchProcess"][key] == native["researchProcess"][key]
        assert staged["researchProcess"]["model_attempts"] == 0
        results[backend] = {
            "ids": [row["id"] for row in staged["pullRequests"]],
            "coverage": staged["coverage"],
        }
    (tmp_path / "metadata-only.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n"
    )


@pytest.mark.parametrize("backend", ["python", "sage"])
def test_empty_summary_keeps_metadata_and_malformed_candidates_stay_isolated(tmp_path, backend):
    valid = public_sources()
    valid[2]["summary"] = ""
    valid.append({**valid[0], "id": "paper-empty", "workId": "paper-empty", "summary": ""})
    malformed = [None]
    for key in ("id", "title", "summary"):
        missing = deepcopy(valid[2])
        missing.pop(key)
        malformed.append(missing)
    for key, value in (
        ("id", ""),
        ("id", " \t"),
        ("id", None),
        ("title", ""),
        ("title", " \t"),
        ("title", None),
        ("summary", None),
        ("summary", 42),
        ("summary", []),
    ):
        malformed.append({**valid[2], key: value})
    plan = build_query_plan("compare KV cache methods and implementations")
    expected = query._rank_papers([valid[0], valid[1], valid[3]], plan) + query._prefer_title(
        [valid[2]], ["KV cache"], "eventAt", query.PR_LIMIT, query_plan=plan
    )
    session = PublicResearchStages(
        backend, {"fixture": "empty-summary"}, DeepStageOptions(tmp_path)
    )
    try:
        assert (
            session.screen([*valid, *malformed], plan, ["KV cache"], query.REPOSITORIES) == expected
        )
        items = session.records[-1]["items"]
        assert [row["status"] for row in items[:4]] == ["ok"] * 4
        assert len(items[4:]) == len(malformed) == 13
        assert all(
            row["status"] == "failed" and row["diagnostic"]["error_code"] == "public_item_failed"
            for row in items[4:]
        )
    finally:
        session.close()


@pytest.mark.parametrize("mode", ["SAGE", "", "invalid"])
def test_invalid_backend_fails_before_io(mode):
    with pytest.raises(ValueError, match="deep_stage_backend"):
        query.run_query("KV cache", deep_stage_backend=mode)


@pytest.mark.parametrize("backend", ["python", "sage"])
def test_screen_deduplicates_and_retains_native_baseline_slot(tmp_path, backend):
    session = PublicResearchStages(backend, {"fixture": "dedup"}, DeepStageOptions(tmp_path))
    try:
        sources = public_sources()
        result = session.screen(
            [*sources, *sources],
            build_query_plan("compare KV cache methods and implementations"),
            ["KV cache"],
            query.REPOSITORIES,
        )
        assert len(result) == len({row["id"] for row in result}) == 3
        assert "baseline" in {row["id"] for row in result}
        assert session.records[-1]["selection_hash"] == fingerprint(result)
    finally:
        session.close()


@pytest.mark.parametrize("backend", ["python", "sage"])
def test_real_query_readonly_resume_sends_no_new_http(tmp_path, backend):
    requests = []

    def respond(request):
        requests.append(str(request.url))
        return fixture.frozen_sources(request)

    args = dict(
        now=fixture.NOW,
        github_token="",
        transport=httpx.MockTransport(respond),
        deep_stage_backend=backend,
    )
    first = query.run_query(
        fixture.PUBLIC_QUERY, **args, deep_stage_options=DeepStageOptions(tmp_path)
    )
    requests.clear()
    resumed = query.run_query(
        fixture.PUBLIC_QUERY, **args, deep_stage_options=DeepStageOptions(tmp_path, resume=True)
    )
    assert requests == []
    for key in ("papers", "pullRequests", "coverage", "review", "synthesisStatus"):
        assert first[key] == resumed[key]


def test_frozen_host_intent_does_not_authorize_automatic_paid_resume(tmp_path):
    session = PublicResearchStages("python", {"fixture": "intent"}, DeepStageOptions(tmp_path))
    sends = []

    class Model:
        trace = SimpleNamespace(records=[])

        def complete(self):
            assert (
                json.loads((tmp_path / "checkpoint.json").read_text(encoding="utf-8"))[
                    "host_model_intent"
                ]
                is True
            )
            sends.append(1)
            return None

    session.fence_model(Model()).complete()
    session.close()
    with pytest.raises(ResumeRejected):
        PublicResearchStages(
            "python", {"fixture": "intent"}, DeepStageOptions(tmp_path, resume=True)
        )
    assert sends == [1]


def test_completed_checkpoint_survives_actual_host_process_exit(tmp_path):
    script = tmp_path / "crash.py"
    run_dir = tmp_path / "run"
    script.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "from sage_vllm_daily.operators.research.stages import PublicResearchStages, DeepStageOptions\n"
        "session = PublicResearchStages('python', {'fixture': 'crash'}, DeepStageOptions(Path(sys.argv[1])))\n"
        "session.stage('retrieve', [{'id': 'public'}], lambda value: value)\n"
        "os._exit(0)\n",
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run([sys.executable, "-B", str(script), str(run_dir)], check=True, timeout=30)
    resumed = PublicResearchStages(
        "python", {"fixture": "crash"}, DeepStageOptions(run_dir, resume=True)
    )
    try:
        resumed.stage(
            "retrieve", [{"id": "public"}], lambda _: pytest.fail("completed item replayed")
        )
        with pytest.raises(OSError):
            PublicResearchStages(
                "python", {"fixture": "crash"}, DeepStageOptions(run_dir, resume=True)
            )
    finally:
        resumed.close()


@pytest.mark.parametrize("backend", ["python", "sage"])
@pytest.mark.parametrize("context_mode", ["legacy", "core"])
def test_full_query_all_stages_and_native_synthesis_are_equivalent(
    tmp_path, monkeypatch, backend, context_mode
):
    monkeypatch.setenv("SAGE_RESEARCH_CONTEXT_MODE", context_mode)

    def execute(staged):
        calls = []
        with LLMClient(
            ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
            api_key="public-fixture-key",
            transport=httpx.MockTransport(fixture.model_responder(calls)),
        ) as model:
            result = query.run_query(
                fixture.PUBLIC_QUERY,
                days=7,
                repositories=("vllm-project/vllm",),
                now=fixture.NOW,
                github_token="",
                model=model,
                transport=httpx.MockTransport(fixture.frozen_sources),
                deep_stage_backend=backend if staged else "python",
                deep_stage_options=DeepStageOptions(tmp_path) if staged else None,
            )
        return result, calls

    baseline, normal_calls = execute(False)
    result, staged_calls = execute(True)
    # Native HTTP receipt clocks are operational data, not source publication
    # dates. Keep their real values in production and compare scientific fields.
    for report in (baseline, result):
        for paper in report["papers"]:
            for receipt in paper.get("fullTextAcquisition", {}).get("requests", []):
                for key in ("started_at_utc", "finished_at_utc"):
                    assert datetime.fromisoformat(receipt[key]).tzinfo is not None
                    receipt.pop(key)
    for key in (
        "papers",
        "pullRequests",
        "coverage",
        "review",
        "synthesisStatus",
        "abstract",
        "sections",
    ):
        assert result[key] == baseline[key]
    assert [kind for kind, _ in staged_calls] == [kind for kind, _ in normal_calls]
    assert {row["kind"] for row in result["deepStages"]["stages"]} == {
        "retrieve",
        "screen",
        "read_shard",
    }


def test_default_import_and_query_without_optional_dependencies(tmp_path):
    script = tmp_path / "no_optional.py"
    script.write_text(
        "import builtins, httpx\n"
        "original = builtins.__import__\n"
        "def blocked(name, *args, **kwargs):\n"
        "    if name == 'sage' or name.startswith(('sage.', 'research_agent_core')):\n"
        "        raise ImportError('offline missing optional dependency')\n"
        "    return original(name, *args, **kwargs)\n"
        "builtins.__import__ = blocked\n"
        "from sage_vllm_daily.topics.query import run_query\n"
        "import sage_vllm_daily.topics.query as query\n"
        "query.MINIMUM_INTERVAL_SECONDS = 0\n"
        "query._last_arxiv_request = 0\n"
        "def respond(request):\n"
        "    if request.url.host == 'export.arxiv.org':\n"
        "        return httpx.Response(200, text='<feed xmlns=\"http://www.w3.org/2005/Atom\"/>')\n"
        "    return httpx.Response(200, json={'items': [], 'total_count': 0, 'incomplete_results': False})\n"
        "result = run_query('KV cache', github_token='', transport=httpx.MockTransport(respond), max_seconds=10)\n"
        "assert 'deepStages' not in result\n"
        "try:\n"
        "    run_query('KV cache', deep_stage_backend='sage', transport=httpx.MockTransport(respond))\n"
        "except (RuntimeError, ImportError):\n"
        "    pass\n"
        "else:\n"
        "    raise AssertionError('missing optional dependencies silently ignored')\n",
        encoding="utf-8",
        newline="\n",
    )
    result = subprocess.run(
        [sys.executable, "-B", str(script)],
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
        env={**os.environ, "PYTHONUTF8": "0"},
    )
    assert result.returncode == 0, result.stderr
