import json
from datetime import date
from functools import partial

import httpx
from test_github_retrieval import NOW, handler, request


def local_collect(req, root):
    from sage_vllm_daily.retrieval.github import collect_github

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return collect_github(req, root, client=client, now=lambda: NOW)


def test_source_is_finite_and_checkpoint_runs_inside_real_sage(tmp_path):
    from sage.runtime import StopSignal

    from sage_vllm_daily.retrieval.pipeline import SourceRetrieval, run_collection
    from sage_vllm_daily.retrieval.storage import replay_collection

    source = SourceRetrieval(request(), tmp_path / "source", local_collect)
    assert source.execute().records
    assert isinstance(source.execute(), StopSignal)
    path = run_collection(request(), tmp_path / "outputs", collector=local_collect)
    manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "complete"
    assert replay_collection(path).records
    snapshot = json.loads((path / "snapshot-v1.json").read_text(encoding="utf-8"))
    assert snapshot["collection_complete"] is True


def test_partial_collection_is_saved_before_cli_returns_failure(tmp_path, monkeypatch, capsys):
    from sage_vllm_daily.cli import main
    from sage_vllm_daily.retrieval.pipeline import run_collection

    monkeypatch.setattr(
        "sage_vllm_daily.retrieval.cli.run_collection",
        partial(run_collection, collector=local_collect),
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "sage-daily",
            "collect",
            "--date",
            "2026-10-24",
            "--repository",
            "vllm-project/vllm",
            "--max-requests",
            "5",
            "--output",
            str(tmp_path),
        ],
    )
    assert main() == 2
    manifest_path = next(tmp_path.rglob("manifest.json"))
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["status"] == "partial"
    assert "partial" in capsys.readouterr().out


def test_contract_export_and_replay_cli_need_no_credentials(tmp_path, monkeypatch, capsys):
    from sage_vllm_daily.cli import main
    from sage_vllm_daily.retrieval.pipeline import run_collection

    path = run_collection(request(), tmp_path / "runs", collector=local_collect)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("SAGE_CODEX_API_KEY", raising=False)
    monkeypatch.setattr("sys.argv", ["sage-daily", "replay-collection", "--input", str(path)])
    assert main() == 0
    assert "Replayed" in capsys.readouterr().out
    monkeypatch.setattr(
        "sys.argv",
        ["sage-daily", "export-workflow-contracts", "--output", str(tmp_path / "contracts")],
    )
    assert main() == 0
    assert (tmp_path / "contracts/index.json").is_file()


def test_build_tasks_groups_pr_events_and_excludes_uncertain_commits(tmp_path):
    from sage_vllm_daily.retrieval.tasks import build_tasks

    bundle = local_collect(request(), tmp_path)
    tasks = build_tasks(bundle)
    assert len(tasks.tasks) == 1
    assert len(tasks.tasks[0].event_ids) == 3
    assert tasks == build_tasks(bundle)


def test_complete_gate_rejects_partial_after_checkpoint_exists(tmp_path):
    import hashlib

    import pytest

    from sage_vllm_daily.contracts.research import CollectionCheckpoint
    from sage_vllm_daily.retrieval.pipeline import RequireComplete, run_collection
    from sage_vllm_daily.retrieval.storage import replay_collection

    path = run_collection(request(max_requests=5), tmp_path, collector=local_collect)
    bundle = replay_collection(path)
    checkpoint = CollectionCheckpoint(
        collection=bundle,
        artifact_directory=str(path),
        manifest_sha256=hashlib.sha256((path / "manifest.json").read_bytes()).hexdigest(),
    )
    with pytest.raises(ValueError, match="incomplete"):
        RequireComplete().execute(checkpoint)
    assert (path / "manifest.json").exists()


def test_partial_archive_without_any_attempt_still_replays(tmp_path):
    from sage_vllm_daily.retrieval.contracts import (
        Budget,
        GitHubSource,
        RetrievalRequest,
        Window,
    )
    from sage_vllm_daily.retrieval.pipeline import run_collection
    from sage_vllm_daily.retrieval.storage import replay_collection

    # One page of budget, two repositories: the second scope is planned and never
    # attempted, which is the case this test exists for.
    req = RetrievalRequest(
        window=Window.for_day(date(2026, 10, 24)),
        sources=[GitHubSource(repositories=["vllm-project/vllm", "vllm-project/vllm-ascend"])],
        budget=Budget(max_pages=1),
    )
    path = run_collection(req, tmp_path, collector=local_collect)
    bundle = replay_collection(path)
    assert bundle.status == "partial"
    assert any(query.status == "partial" and not query.response_ids for query in bundle.queries)


def test_retry_then_success_replays_for_github(tmp_path):
    import httpx

    from sage_vllm_daily.retrieval.github import collect_github
    from sage_vllm_daily.retrieval.pipeline import run_collection
    from sage_vllm_daily.retrieval.storage import replay_collection

    calls = []

    def responder(req):
        if req.url.path == "/search/issues":
            calls.append(1)
            if sum(1 for c in calls if c) == 1:
                return httpx.Response(429, headers={"retry-after": "1"}, content=b"slow down")
        return handler(req)

    def collector(request, root):
        with httpx.Client(transport=httpx.MockTransport(responder)) as client:
            return collect_github(
                request, root, client=client, now=lambda: NOW, sleep=lambda _: None
            )

    path = run_collection(request(), tmp_path, collector=collector)
    assert replay_collection(path).status == "complete"
