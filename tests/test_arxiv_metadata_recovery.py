"""Frozen mixed-source metadata recovery; synthetic bytes, zero live requests."""

import copy
import hashlib
import json
import shutil
from datetime import date, datetime, timedelta, timezone
from html import escape

import httpx
import pytest
from test_arxiv_announcements import abstract, item, listing
from test_github_retrieval import handler as github_handler

from sage_vllm_daily.collectors.arxiv_abs import display_text, parse_arxiv_abs
from sage_vllm_daily.retrieval import recovery
from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
from sage_vllm_daily.retrieval.budget import BudgetLedger
from sage_vllm_daily.retrieval.contracts import (
    ArxivSource,
    Budget,
    CollectionBundle,
    GitHubSource,
    RetrievalRequest,
    ScreeningReceipt,
    Window,
)
from sage_vllm_daily.retrieval.dispatch import collect_sources
from sage_vllm_daily.retrieval.github import make_github_adapter
from sage_vllm_daily.retrieval.raw_store import read_blob, write_blob
from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

DAY = date(2026, 11, 30)
NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
FAILED = {"2611.00002", "2611.00003"}


def snapshot(root):
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file()
    }


@pytest.fixture
def mixed_parent(tmp_path, monkeypatch):
    rows = [
        item(),
        item("2611.00002", title=r"$\mu$ LLM serving", categories=("cs.DC", "cs.LG")),
        item("2611.00003", categories=("cs.PF",)),
    ]
    rows[2]["abstract"] = r"LLM H\"{o}lder kernels improve inference."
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
                        reason="Synthetic original selection",
                        input_sha256="0" * 64,
                        policy_version="custom-offline-fixture",
                    )
                ],
            ),
            ArxivSource(
                date_basis="announcement",
                categories=["cs.DC", "cs.LG", "cs.PF"],
                queries=["all:LLM"],
            ),
        ],
        budget=Budget(max_requests=200, max_pages=200),
    )

    def responder(req):
        if req.url.host == "arxiv.org":
            if req.url.path.startswith("/catchup/"):
                category = req.url.path.split("/")[2]
                selected = [
                    dict(row, section="cross" if category == "cs.LG" else "new")
                    for row in rows
                    if category in row["categories"]
                ]
                return httpx.Response(200, content=listing(selected, day=DAY, category=category))
            row = next(row for row in rows if req.url.path == f"/abs/{row['identifier']}v1")
            body = abstract(row).decode()
            body = body.replace(
                '<h1 class="title">Title: ' + escape(row["title"]),
                '<h1 class="title">Title: ' + escape(display_text(row["title"])),
            ).replace(
                '<blockquote class="abstract">Abstract: ' + escape(row["abstract"]),
                '<blockquote class="abstract">Abstract: ' + escape(display_text(row["abstract"])),
            )
            return httpx.Response(200, content=body.encode())
        response = github_handler(req)
        text = (
            response.content.decode()
            .replace("2026-10-24", "2026-11-30")
            .replace("2026-10-23", "2026-11-29")
            .replace("2026-10-25", "2026-12-01")
        )
        return httpx.Response(response.status_code, content=text.encode())

    def former_parser(body, identifier, version, **kwargs):
        if identifier in FAILED:
            raise ValueError("Synthetic predecessor display comparison failure")
        return parse_arxiv_abs(body, identifier, version, **kwargs)

    staging = tmp_path / "parent-staging"
    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        with monkeypatch.context() as patch:
            patch.setattr(
                "sage_vllm_daily.retrieval.arxiv_announcements.parse_arxiv_abs", former_parser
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
                ledger=BudgetLedger(request.budget, clock=lambda: 0.0, sleep=lambda _: None),
            )
    assert bundle.status == "partial" and len(bundle.failures) == 2
    assert len(bundle.records) == 2
    return save_collection(bundle, staging, tmp_path / "parent")


@pytest.fixture
def cpu_collection_graph(monkeypatch):
    """Use the canonical collector/persistence contract without starting SAGE."""

    def persist(request, output, *, collector):
        staging = output / "synthetic-staging"
        staging.mkdir(parents=True)
        return save_collection(collector(request, staging), staging, output / "child")

    monkeypatch.setattr(recovery, "run_collection", persist)
    monkeypatch.setattr(recovery, "make_arxiv_adapter", lambda **kw: pytest.fail("No live adapter"))
    monkeypatch.setattr(
        httpx, "Client", lambda *a, **kw: pytest.fail("No HTTP client during reparse")
    )


def recover(source, output):
    return recovery.recover_collection(
        source, output, day=DAY, now=lambda: NOW + timedelta(minutes=1)
    )


def reseal_parent(source, output, change):
    staging = output / "staging"
    shutil.copytree(source, staging)
    (staging / "manifest.json").unlink()
    values = json.loads((source / "collection.json").read_bytes())
    change(values, staging)
    bundle = CollectionBundle.model_validate(values)
    (staging / "raw/index.jsonl").write_text(
        "".join(raw.model_dump_json() + "\n" for raw in bundle.raw_responses), encoding="utf-8"
    )
    return save_collection(bundle, staging, output / "parent")


def test_two_metadata_admissions_replay_without_network_screening_or_double_charge(
    mixed_parent, tmp_path, cpu_collection_graph
):
    original, _, _ = recovery.validate_recovery_parent(mixed_parent, day=DAY)
    before = snapshot(mixed_parent)
    child = recover(mixed_parent, tmp_path / "output")
    actual = replay_collection(child)
    assert actual.status == "complete" and actual.failures == []
    assert len(actual.records) == len(original.records) + 2
    assert snapshot(mixed_parent) == before == snapshot(child / recovery.PARENT)
    assert actual.request == original.request and actual.raw_responses == original.raw_responses
    assert (child / "raw/index.jsonl").read_bytes() == (
        mixed_parent / "raw/index.jsonl"
    ).read_bytes()
    for field, key in (
        ("records", "record_id"),
        ("events", "event_id"),
        ("materials", "material_id"),
    ):
        current = {getattr(row, key): row for row in getattr(actual, field)}
        assert all(current[getattr(row, key)] == row for row in getattr(original, field))
    assert actual.source_outcomes[0] == original.source_outcomes[0]
    assert actual.source_outcomes[1].completed_scopes == actual.source_outcomes[1].planned_scopes
    assert actual.statistics == original.statistics | {
        "unique_records": original.statistics["unique_records"] + 2
    }
    receipt = json.loads((child / recovery.RECEIPT).read_bytes())
    assert receipt["schema_version"] == recovery.METADATA_PROTOCOL
    assert (
        receipt["new_http_requests"]
        == receipt["new_discoveries"]
        == receipt["new_screening_requests"]
        == 0
    )
    assert receipt["historical_failures"] == [f.model_dump(mode="json") for f in original.failures]
    assert receipt["attempt_statistics"] == {
        name: 2 if name == "unique_records" else 0 for name in recovery.STATISTICS
    }
    assert {r["record_id"] for r in receipt["targets"]} == {
        "arxiv:" + identifier for identifier in FAILED
    }
    assert all(r["captured_at"] == NOW.isoformat() for r in receipt["targets"])
    assert [d for d in actual.discoveries if d.record_id == "arxiv:2611.00002"][0].query_ids == [
        d for d in original.discoveries if d.record_id == "arxiv:2611.00002"
    ][0].query_ids


@pytest.mark.parametrize(
    "attack",
    [
        "failure_code",
        "failed_url",
        "failed_status",
        "failed_response",
        "accepted_target",
        "list_scope",
        "record_budget",
    ],
)
def test_parent_scope_and_budget_fail_closed_before_output(
    mixed_parent, tmp_path, cpu_collection_graph, attack
):
    def mutate(values, staging):
        failure = values["failures"][0]
        raw = next(r for r in values["raw_responses"] if r["response_id"] == failure["response_id"])
        query = next(q for q in values["queries"] if q["query_id"] == failure["scope"])
        if attack == "failure_code":
            failure.update(code="invalid_arxiv_announcement_page", message="Different failure")
        elif attack == "failed_url":
            raw["url"] += "?different=1"
        elif attack == "failed_status":
            raw["status_code"] = 503
        elif attack == "failed_response":
            failure["response_id"] = values["raw_responses"][0]["response_id"]
        elif attack == "accepted_target":
            query.update(pages=1, fetched=1, total_count=1, response_ids=[raw["response_id"]])
        elif attack == "list_scope":
            next(
                q
                for q in values["queries"]
                if q["source_type"] == "arxiv" and json.loads(q["expression"])["kind"] == "list"
            )["status"] = "partial"
        else:
            values["request"]["budget"]["max_records"] = len(values["records"])

    try:
        parent = reseal_parent(mixed_parent, tmp_path / "mutated", mutate)
    except ValueError:
        return  # A typed archive rejecting the malformed state is already closed.
    with pytest.raises(ValueError):
        recover(parent, tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_still_invalid_scientific_text_cannot_be_promoted(
    mixed_parent, tmp_path, cpu_collection_graph
):
    def mutate(values, staging):
        failure = values["failures"][0]
        index = next(
            i
            for i, r in enumerate(values["raw_responses"])
            if r["response_id"] == failure["response_id"]
        )
        raw = recovery.RawResponse.model_validate(values["raw_responses"][index])
        body = read_blob(staging, raw).replace("$μ$".encode(), "$ν$".encode())
        changed = raw.model_copy(
            update={"body_sha256": hashlib.sha256(body).hexdigest(), "body_bytes": len(body)}
        )
        assert changed.body_bytes == raw.body_bytes
        write_blob(staging, changed, body)
        values["raw_responses"][index] = changed.model_dump(mode="json")

    parent = reseal_parent(mixed_parent, tmp_path / "mutated", mutate)
    with pytest.raises(ValueError):
        recover(parent, tmp_path / "output")
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize(
    "attack",
    [
        "target_removed",
        "query_added",
        "discovery_changed",
        "successful_record",
        "capture_changed",
        "http_charge",
        "record_charge",
        "old_failure_lost",
        "boolean_counter",
        "invalid_parser_provenance",
    ],
)
def test_child_replay_rejects_resealed_false_lineage(
    mixed_parent, tmp_path, cpu_collection_graph, attack
):
    child = recover(mixed_parent, tmp_path / "output")
    path = child / recovery.RECEIPT
    receipt = json.loads(path.read_bytes())
    if attack == "target_removed":
        receipt["targets"].pop()
    elif attack == "http_charge":
        receipt["new_http_requests"] = 1
    elif attack == "record_charge":
        receipt["cumulative_statistics"]["unique_records"] -= 1
    elif attack == "old_failure_lost":
        receipt["historical_failures"].pop()
    elif attack == "boolean_counter":
        receipt["new_http_requests"] = False
    elif attack == "invalid_parser_provenance":
        receipt["parser"] = []
    else:
        path = child / "collection.json"
        values = json.loads(path.read_bytes())
        if attack == "query_added":
            values["queries"].append(copy.deepcopy(values["queries"][-1]))
        elif attack == "discovery_changed":
            values["discoveries"][-1]["query_ids"] = []
        elif attack == "successful_record":
            values["records"][0]["title"] = "Resealed unrelated change"
        else:
            values["raw_responses"][-1]["captured_at"] = (NOW + timedelta(seconds=1)).isoformat()
        path.write_text(json.dumps(values), encoding="utf-8")
    if path.name == recovery.RECEIPT:
        path.write_text(json.dumps(receipt), encoding="utf-8")
    manifest_path = child / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["files"][path.relative_to(child).as_posix()] = hashlib.sha256(
        path.read_bytes()
    ).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError):
        replay_collection(child)


def test_metadata_recovery_refuses_parent_output_overlap_or_live_override(
    mixed_parent, cpu_collection_graph
):
    with pytest.raises(ValueError, match="separate"):
        recover(mixed_parent, mixed_parent / "nested-output")
    with pytest.raises(ValueError, match="live source adapters"):
        recovery.recover_collection(mixed_parent, mixed_parent.parent / "output", client=object())
