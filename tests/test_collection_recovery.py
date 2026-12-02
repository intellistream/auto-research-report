"""Source-stage continuation with native adapters and mock HTTP, never a model."""

import hashlib
import importlib.util
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_arxiv_announcements import abstract, item, listing
from test_github_retrieval import handler as github_handler

from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
from sage_vllm_daily.retrieval.contracts import (
    ArxivSource,
    Budget,
    GitHubSource,
    RetrievalRequest,
    ScreeningReceipt,
    Window,
)
from sage_vllm_daily.retrieval.dispatch import collect_sources
from sage_vllm_daily.retrieval.github import make_github_adapter
from sage_vllm_daily.retrieval.recovery import (
    PARENT,
    RECEIPT,
    recover_collection,
    validate_recovery_parent,
)
from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

DAY = date(2026, 11, 30)
NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
CATEGORIES = ("cs.DC", "cs.LG", "cs.PF")
ROOT = Path(__file__).resolve().parents[1]


def snapshot(root):
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file()
    }


@pytest.fixture
def parent(tmp_path, monkeypatch):
    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[
            GitHubSource(
                repositories=["vllm-project/vllm"],
                discovery_scope="merged",
                candidate_policy="selected-v1",
                selected_records=["github:pull:vllm-project/vllm:1"],
                screening_receipts=[
                    ScreeningReceipt(
                        record_id="github:pull:vllm-project/vllm:1",
                        verdict="relevant",
                        reason="Synthetic fixture selection",
                        input_sha256="0" * 64,
                        policy_version="custom-offline-fixture",
                    )
                ],
            ),
            ArxivSource(
                date_basis="announcement", categories=list(CATEGORIES), queries=["all:LLM"]
            ),
        ],
        budget=Budget(max_requests=200, max_pages=200),
    )
    rows = {c: [] for c in CATEGORIES}

    def responder(req):
        if req.url.host == "arxiv.org":
            category = req.url.path.split("/")[2]
            return httpx.Response(200, content=listing(rows[category], day=DAY, category=category))
        response = github_handler(req)
        text = (
            response.content.decode()
            .replace("2026-10-24", "2026-11-30")
            .replace("2026-10-23", "2026-11-29")
            .replace("2026-10-25", "2026-12-01")
        )
        return httpx.Response(response.status_code, content=text.encode())

    def old_parser(*args, **kwargs):
        raise ValueError("Explicit mock of the former date parser failure")

    def create(*, nonempty=False):
        if nonempty:
            rows["cs.DC"] = [item(categories=("cs.DC",))]
        staging = tmp_path / ("nonempty-staging" if nonempty else "staging")
        with httpx.Client(transport=httpx.MockTransport(responder)) as client:
            with monkeypatch.context() as patch:
                patch.setattr(
                    "sage_vllm_daily.retrieval.arxiv_announcements.parse_daily_list", old_parser
                )
                bundle = collect_sources(
                    request,
                    staging,
                    now=lambda: NOW,
                    adapters={
                        "github": make_github_adapter(
                            client=client, now=lambda: NOW, sleep=lambda _: None
                        ),
                        "arxiv": make_arxiv_adapter(
                            client=client, now=lambda: NOW, sleep=lambda _: None
                        ),
                    },
                )
        destination = tmp_path / ("nonempty-parent" if nonempty else "parent")
        return save_collection(bundle, staging, destination)

    return create


def recover(parent, output, handler):
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return recover_collection(
            parent,
            output,
            day=DAY,
            client=client,
            now=lambda: NOW + timedelta(minutes=1),
            sleep=lambda _: None,
        )


def forbidden(req):
    pytest.fail("Unexpected HTTP during source recovery: " + str(req.url))


def test_zero_recovery_reuses_three_real_http200_pages_and_keeps_all_parent_bytes(parent, tmp_path):
    source = parent()
    before = snapshot(source)
    original, _, _ = validate_recovery_parent(source, day=DAY)
    destination = recover(source, tmp_path / "output", forbidden)
    result = replay_collection(destination)
    assert result.status == "complete" and result.failures == []
    assert result.request == original.request
    for field in ("records", "events", "materials", "discoveries"):
        assert getattr(result, field) == getattr(original, field)
    assert result.source_outcomes[0] == original.source_outcomes[0]
    assert result.source_outcomes[1].requests == 0
    assert snapshot(source) == before == snapshot(destination / PARENT)
    manifest = json.loads((destination / "manifest.json").read_bytes())
    assert manifest["files"][PARENT + "/manifest.json"] == before["manifest.json"]
    assert manifest["source_recovery"]["parent_manifest_sha256"] == before["manifest.json"]
    raw = [r for r in result.raw_responses if r.source_type == "arxiv"]
    assert len(raw) == 3 and all(r.origin == "cache" for r in raw)
    assert all(r.captured_at == NOW and r.reused_at > NOW for r in raw)
    receipt = json.loads((destination / RECEIPT).read_bytes())
    assert len(receipt["validated_parent_listings"]) == 3
    assert receipt["attempt_statistics"]["requests"] == 0
    assert result.statistics["requests"] == original.statistics["requests"]


def test_only_missing_fixed_v1_metadata_is_requested_and_new_paper_replays(parent, tmp_path):
    source = parent(nonempty=True)
    calls = []

    def metadata(req):
        calls.append(str(req.url))
        assert req.url.path == "/abs/2611.00001v1"
        return httpx.Response(200, content=abstract(item(categories=("cs.DC",))))

    destination = recover(source, tmp_path / "out", metadata)
    result = replay_collection(destination)
    assert len(calls) == 1
    assert len(result.records) == 2 and result.records[-1].source_type == "arxiv"
    assert result.source_outcomes[1].requests == 1


def test_missing_metadata_failure_remains_partial_not_zero_or_approved(parent, tmp_path):
    source = parent(nonempty=True)
    destination = recover(source, tmp_path / "out", lambda req: httpx.Response(404))
    result = replay_collection(destination)
    assert result.status == "partial"
    assert result.failures and result.source_outcomes[1].status != "complete"
    assert result.records == validate_recovery_parent(source)[0].records


@pytest.mark.parametrize(
    "path", ["raw/index.jsonl", "failures.jsonl", "candidate-ledger.json", "request.json"]
)
def test_changed_parent_bytes_fail_before_any_http(parent, tmp_path, path):
    source = parent()
    target = source / path
    target.write_bytes(target.read_bytes() + b" ")
    with pytest.raises(ValueError, match="hash/path"):
        recover(source, tmp_path / "out", forbidden)
    assert not (tmp_path / "out").exists()


def test_wrong_day_is_rejected_without_source_request(parent, tmp_path):
    with pytest.raises(ValueError, match="different report day"):
        recover_collection(parent(), tmp_path / "out", day=DAY + timedelta(days=1))
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "change",
    [
        "accepted_page",
        "complete_query",
        "github_incomplete",
        "wrong_url",
        "last_response",
        "ledger_reset",
        "positive_ledger_reset",
    ],
)
def test_structural_unsupported_or_unbound_parent_rejected(parent, tmp_path, change):
    source = parent()
    bundle = json.loads((source / "collection.json").read_bytes())
    if change == "accepted_page":
        bundle["queries"][-1]["pages"] = 1
    elif change == "complete_query":
        bundle["queries"][-1]["status"] = "complete"
    elif change == "github_incomplete":
        bundle["source_outcomes"][0]["status"] = "partial"
    elif change == "wrong_url":
        bundle["raw_responses"][-1]["url"] += "&different=1"
    elif change == "last_response":
        bundle["failures"][-1]["response_id"] = bundle["raw_responses"][-2]["response_id"]
    elif change == "ledger_reset":
        bundle["statistics"]["requests"] = -1
    else:
        bundle["statistics"]["requests"] -= 1
    # Seal changed fixtures honestly; the semantic validation, not a stale hash,
    # must reject them. This is never a production archive modification.
    from sage_vllm_daily.retrieval.contracts import CollectionBundle

    try:
        changed = CollectionBundle.model_validate(bundle)
    except ValueError:
        return
    modified = tmp_path / "changed"
    import shutil

    shutil.copytree(source, modified)
    (modified / "manifest.json").unlink()
    destination = tmp_path / "changed-parent"
    save_collection(changed, modified, destination)
    with pytest.raises(ValueError):
        recover(destination, tmp_path / "out", forbidden)


@pytest.mark.parametrize(
    "attack", ["parent_manifest", "request", "retained_timestamp", "receipt_budget", "drop_binding"]
)
def test_child_replay_requires_parent_and_original_selection_proof(parent, tmp_path, attack):
    destination = recover(parent(), tmp_path / "out", forbidden)
    if attack == "parent_manifest":
        p = destination / PARENT / "manifest.json"
        p.write_bytes(p.read_bytes() + b" ")
    elif attack == "receipt_budget":
        p = destination / RECEIPT
        value = json.loads(p.read_bytes())
        value["prior_statistics"]["requests"] = 0
        p.write_text(json.dumps(value), encoding="utf-8")
    elif attack == "drop_binding":
        p = destination / "manifest.json"
        value = json.loads(p.read_bytes())
        value.pop("source_recovery")
        p.write_text(json.dumps(value), encoding="utf-8")
    else:
        p = destination / "collection.json"
        value = json.loads(p.read_bytes())
        if attack == "request":
            value["request"]["sources"][0]["screening_receipts"][0]["reason"] = "changed selection"
        else:
            value["raw_responses"][0]["captured_at"] = "2026-12-02T11:00:00Z"
        p.write_text(json.dumps(value), encoding="utf-8")
    manifest = json.loads((destination / "manifest.json").read_bytes())
    relative = p.relative_to(destination).as_posix()
    if relative != "manifest.json":
        manifest["files"][relative] = hashlib.sha256(p.read_bytes()).hexdigest()
        (destination / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError):
        replay_collection(destination)


def test_scheduler_routes_partial_to_recovery_not_editorial_or_shortlist(parent, tmp_path):
    spec = importlib.util.spec_from_file_location(
        "collection_recovery_scheduler", ROOT / "deploy/daily-report/scheduler.py"
    )
    scheduler = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = scheduler
    spec.loader.exec_module(scheduler)
    day_root = tmp_path / "days" / DAY.isoformat()
    collections = day_root / "collections" / DAY.isoformat()
    collections.mkdir(parents=True)
    import shutil

    shutil.copytree(parent(), collections / "collect-original")
    config = SimpleNamespace(
        generator_command=["python", "entrypoint.py"], font_file=Path("font"), arxiv_inference=True
    )
    instance = object.__new__(scheduler.Scheduler)
    instance.config = config
    instance.root = tmp_path
    command, _, phase = instance._plan(
        DAY.isoformat(), {"resume": {}}, day_root / "attempts/attempt-0002", None
    )
    assert phase == "generate" and "--resume-collection" in command
    assert not {
        "--collect",
        "--shortlist-high-value",
        "--recheck-archived-evidence",
        "--search-plan-directory",
    }.intersection(command)


@pytest.mark.parametrize("attack", ["cached_capture", "promotion_removed", "cache_as_network"])
def test_resealed_cache_proof_cannot_change_original_observation(parent, tmp_path, attack):
    destination = recover(parent(), tmp_path / "out", forbidden)
    collection = json.loads((destination / "collection.json").read_bytes())
    receipt = json.loads((destination / RECEIPT).read_bytes())
    raw = next(r for r in collection["raw_responses"] if r["source_type"] == "arxiv")
    if attack == "cached_capture":
        raw["captured_at"] = "2026-12-02T11:00:00Z"
    elif attack == "promotion_removed":
        receipt["validated_parent_listings"].pop()
    else:
        raw["origin"] = "network"
        collection["source_outcomes"][1]["requests"] += 1
        collection["statistics"]["requests"] += 1
        receipt["attempt_statistics"]["requests"] += 1
        receipt["cumulative_statistics"]["requests"] += 1
    for path, value in (
        (destination / "collection.json", collection),
        (destination / RECEIPT, receipt),
    ):
        path.write_text(json.dumps(value), encoding="utf-8")
    (destination / "raw/index.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in collection["raw_responses"]), encoding="utf-8"
    )
    manifest_path = destination / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    for name in ("collection.json", RECEIPT, "raw/index.jsonl"):
        manifest["files"][name] = hashlib.sha256((destination / name).read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="cached listing|listing cache|cache observation"):
        replay_collection(destination)


def test_new_source_failure_diagnostic_keeps_exact_scope_without_changing_old_attempt(
    parent, tmp_path
):
    import copy
    import shutil

    spec = importlib.util.spec_from_file_location(
        "collection_failure_scheduler", ROOT / "deploy/daily-report/scheduler.py"
    )
    scheduler = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = scheduler
    spec.loader.exec_module(scheduler)
    day_root = tmp_path / "days" / DAY.isoformat()
    archived = day_root / "collections" / DAY.isoformat() / "collect-original"
    shutil.copytree(parent(), archived)
    attempt = day_root / "attempts/attempt-0002"
    attempt.mkdir(parents=True)
    (attempt / "result.json").write_text(
        json.dumps(
            {
                "job_id": "fixture",
                "day": DAY.isoformat(),
                "returncode": 2,
                "finished_at": NOW.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    instance = object.__new__(scheduler.Scheduler)
    instance.root = tmp_path
    instance.config = SimpleNamespace(retry_delay_seconds=900)
    old = {"job_id": "original", "returncode": 2}
    record = {
        "status": "running",
        "job_id": "fixture",
        "attempt_dir": str(attempt),
        "output_root": str(attempt / "generate"),
        "started_at": (NOW - timedelta(seconds=1)).isoformat(),
        "attempts": [copy.deepcopy(old), {"job_id": "fixture"}],
    }
    instance.reconcile(record, DAY.isoformat(), NOW)
    assert record["status"] == "failed" and record["last_exit_code"] == 2
    assert "Source collection incomplete" in record["last_error"]
    assert "invalid_arxiv_announcement_page" in record["last_error"]
    assert record["collection_failure"]["collection"] == str(archived.resolve())
    assert len(record["collection_failure"]["source_errors"]) == 3
    assert record["attempts"][0] == old
