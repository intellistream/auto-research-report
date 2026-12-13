"""Original publication coverage accepts sealed announcement-day paper sources."""

import copy
import importlib.util
import json
from pathlib import Path

import httpx
import pytest
from test_arxiv_announcements import DAY, NOW, abstract, collect, item, listing

from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
from sage_vllm_daily.retrieval.budget import BudgetLedger
from sage_vllm_daily.retrieval.contracts import GitHubSource
from sage_vllm_daily.retrieval.dispatch import collect_sources
from sage_vllm_daily.retrieval.github import make_github_adapter
from sage_vllm_daily.retrieval.storage import save_collection

SPEC = importlib.util.spec_from_file_location(
    "announcement_coverage_gate", Path(__file__).parents[1] / "deploy/daily-report/coverage_gate.py"
)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)


def paper_fixture(tmp_path):
    row = item()
    bundle = collect(
        tmp_path / "staging",
        lambda req: httpx.Response(
            200, content=listing([row]) if "/catchup/" in req.url.path else abstract(row)
        ),
    )
    assert bundle.status == "complete"
    collection = bundle.model_dump(mode="json")
    record = collection["records"][0]
    identity = "arxiv:2611.00001@v1"
    locator = "https://arxiv.org/abs/2611.00001v1"
    card = {
        "event": {
            "subject_id": identity,
            "subject_type": "arxiv_paper",
            "provenance": "arxiv",
            "arxiv_id": "2611.00001",
            "version": "v1",
            "title": record["title"],
            "url": locator,
        },
        "evidence_items": [
            {
                "item_id": "abstract",
                "source_type": "arxiv_abstract",
                "locator": locator,
                "text": record["content"],
            }
        ],
        "analysis": {"relevant": True, "relevance_reason": "Test fixture relevance decision"},
        "final_status": "passed",
        "review_status": "auto_passed",
        "review_history": [{"decision": "pass"}],
        "report_section": {"status": "confirmed", "section_id": "papers"},
    }
    sources = {"abstract | " + locator: record["content"]}
    citation = {
        "source_id": next(iter(sources)),
        "start": 0,
        "end": len(record["content"]),
        "quote": record["content"],
    }
    final = {
        "title_zh": "测试论文",
        "problem": "测试问题",
        "optimization": "测试方法",
        "effects_and_limits": "测试结果与限制",
    }
    source_sha, fields_sha = gate._reader_hash(sources), gate._reader_hash(final)
    receipt = {
        "status": "verified",
        "source_sha256": source_sha,
        "fields_sha256": fields_sha,
        "fields": {key: {"ok": True, "citations": [citation]} for key in final},
        "key_facts": [{"kind": "result", "present": True, "citations": [citation]}],
        "paper_relations": {
            "policy": "paper-relations/1",
            "status": "verified",
            "source_sha256": source_sha,
            "fields_sha256": fields_sha,
            "checks": {
                key: {
                    "verdict": "supported",
                    "display_quote": final[field],
                    "citations": [citation],
                    "source_quote": record["content"],
                }
                for key, field in gate.PAPER_RELATIONS.items()
            },
        },
    }
    report_card = {
        "card_id": identity,
        "source_type": "paper",
        "work_id": "paper:2611.00001v1",
        "content": {
            **final,
            "chapter": "papers",
            "reader_checked": True,
            "source_links": [{"url": locator}],
        },
    }
    return (
        bundle,
        collection,
        [card],
        {identity: report_card},
        {identity: {"final": final, "receipt": receipt}},
    )


def check(values):
    _, collection, cards, report, deliveries = values
    return gate._paper_coverage(collection, report, cards, deliveries, {})


def test_announcement_accepts_older_submission_and_no_atom_without_mutating_inputs(tmp_path):
    values = paper_fixture(tmp_path)
    metadata = values[1]["records"][0]["metadata"]
    assert metadata["published"].startswith("2026-11-25")
    assert metadata["announcement_date"] == "2026-11-30" and metadata["atom_id"] is None
    before = copy.deepcopy(values[1:])
    assert check(values)["paper_counts"] == {"total": 1, "included": 1, "excluded": 0, "pending": 0}
    assert values[1:] == before


@pytest.mark.parametrize(
    "fault",
    [
        "announcement_day",
        "event_day",
        "time_basis",
        "event_kind",
        "date_membership",
        "list_day",
        "list_category",
        "list_query_day",
        "list_status",
        "abs_url",
        "version",
        "material_hash",
        "material_content",
        "material_raw",
        "missing_raw",
        "capture",
        "source_basis",
        "reader_source",
        "reader_receipt",
        "native_pending",
        "report_missing",
    ],
)
def test_announcement_tampering_preserves_existing_source_and_reader_requirements(tmp_path, fault):
    values = paper_fixture(tmp_path)
    _, col, cards, report, deliveries = values
    record, event, material = col["records"][0], col["events"][0], col["materials"][0]
    listing_raw = next(raw for raw in col["raw_responses"] if "/catchup/" in raw["url"])
    abs_raw = next(raw for raw in col["raw_responses"] if "/abs/" in raw["url"])
    if fault == "announcement_day":
        record["metadata"]["announcement_date"] = "2026-11-29"
    elif fault == "event_day":
        event["occurred_at"] = "2026-11-28T16:00:00Z"
    elif fault == "time_basis":
        event["time_basis"] = "arxiv.published"
    elif fault == "event_kind":
        event["event_type"] = "submitted"
    elif fault == "date_membership":
        event["date_membership"] = "out_of_window"
    elif fault == "list_day":
        listing_raw["url"] = listing_raw["url"].replace("11-30", "11-29")
    elif fault == "list_category":
        listing_raw["url"] = listing_raw["url"].replace("cs.DC", "cs.LG")
    elif fault == "list_query_day":
        query = next(q for q in col["queries"] if q["query_id"] == listing_raw["query_id"])
        query["expression"] = query["expression"].replace("11-30", "11-29")
    elif fault == "list_status":
        listing_raw["status_code"] = 403
    elif fault == "abs_url":
        abs_raw["url"] = abs_raw["url"].replace("v1", "v2")
    elif fault == "version":
        record["metadata"]["version"] = "v2"
    elif fault == "material_hash":
        material["sha256"] = "0" * 64
    elif fault == "material_content":
        material["content"] += " changed"
    elif fault == "material_raw":
        material["response_id"] = listing_raw["response_id"]
    elif fault == "missing_raw":
        col["raw_responses"].remove(abs_raw)
    elif fault == "capture":
        material["captured_at"] = "2026-12-01T00:00:00Z"
    elif fault == "source_basis":
        col["request"]["sources"][0]["date_basis"] = "first_submission"
    elif fault == "reader_source":
        cards[0]["evidence_items"][0]["locator"] += "?version=v2"
    elif fault == "reader_receipt":
        next(iter(deliveries.values()))["receipt"]["status"] = "needs_revision"
    elif fault == "native_pending":
        cards[0]["final_status"] = "pending"
    elif fault == "report_missing":
        report.clear()
    with pytest.raises(gate.CoverageError):
        check(values)


@pytest.mark.parametrize("explicit", [True, False])
def test_legacy_submission_basis_keeps_atom_and_in_window_publication_requirements(
    tmp_path, explicit
):
    values = paper_fixture(tmp_path)
    col = values[1]
    source, metadata = col["request"]["sources"][0], col["records"][0]["metadata"]
    source.pop("date_basis")
    if explicit:
        source["date_basis"] = "first_submission"
    metadata["atom_id"] = "https://arxiv.org/abs/2611.00001v1"
    with pytest.raises(gate.CoverageError, match="submission date"):
        check(values)
    metadata["published"] = "2026-11-30T05:00:00Z"
    assert check(values)["paper_counts"]["included"] == 1
    metadata["atom_id"] = None
    with pytest.raises(gate.CoverageError, match="Atom identity"):
        check(values)


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(value, ensure_ascii=False).encode()
    path.write_bytes(raw)
    return gate._sha(raw)


def collect_mixed_archive(tmp_path, request, rows, archive):
    request = request.model_copy(
        update={
            "sources": [
                GitHubSource(
                    repositories=["vllm-project/vllm"],
                    discovery_scope="merged",
                    selected_records=[],
                ),
                *request.sources,
            ]
        }
    )
    staging = tmp_path / "mixed-staging"

    def handler(req):
        if req.url.host == "api.github.com":
            return httpx.Response(
                200, json={"total_count": 0, "incomplete_results": False, "items": []}
            )
        if "/catchup/" in req.url.path:
            return httpx.Response(200, content=listing(rows))
        row = next(row for row in rows if row["identifier"] in req.url.path)
        return httpx.Response(200, content=abstract(row))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bundle = collect_sources(
            request,
            staging,
            adapters={
                "github": make_github_adapter(client=client, now=lambda: NOW, sleep=lambda _: None),
                "arxiv": make_arxiv_adapter(client=client, now=lambda: NOW, sleep=lambda _: None),
            },
            now=lambda: NOW,
            ledger=BudgetLedger(request.budget, clock=lambda: 0.0, sleep=lambda _: None),
        )
    assert bundle.status == "complete"
    save_collection(bundle, staging, archive)


def file_fixture(tmp_path):
    bundle, _, cards, report, deliveries = paper_fixture(tmp_path)
    archive = tmp_path / "archive"
    collect_mixed_archive(tmp_path, bundle.request, [item()], archive)
    report_dir, day_root = tmp_path / "report", tmp_path / "day"
    manifest_raw = (archive / "manifest.json").read_bytes()
    ledger = json.loads((archive / "candidate-ledger.json").read_bytes())
    assert ledger["entries"] == []
    inventory = {
        "collection_manifest_sha256": gate._sha(manifest_raw),
        "day": str(DAY),
        "collection_complete": True,
        "candidates": [],
    }
    artifacts = {
        name: put(report_dir / name, value)
        for name, value in (
            (
                "report.json",
                {
                    "day": str(DAY),
                    "chapters": [
                        {
                            "key": "papers",
                            "groups": [{"entries": [{"card": next(iter(report.values()))}]}],
                        }
                    ],
                },
            ),
            ("candidate-outcomes.json", []),
            ("pr-inventory.json", inventory),
            ("reader-delivery.json", deliveries),
        )
    }
    raw_cards = b"".join(json.dumps(card).encode() + b"\n" for card in cards)
    (report_dir / "cards.jsonl").write_bytes(raw_cards)
    artifacts["cards.jsonl"] = gate._sha(raw_cards)
    put(
        report_dir / "manifest.json",
        {
            "artifacts": artifacts,
            "pending_cards": 0,
            "candidate_coverage": {"total": 0, "included": 0, "pending": 0, "excluded": 0},
        },
    )
    put(day_root / "plan/high-value-shortlist.json", {"decisions": {}})
    return report_dir, day_root, archive


def test_sealed_archive_file_api_accepts_original_announcement_shape(tmp_path):
    paths = file_fixture(tmp_path)
    proof = gate.validate_coverage_files(*paths)
    assert proof["paper_counts"]["included"] == 1
    assert proof["coverage"]["total"] == 0


@pytest.mark.parametrize("fault", ["missing", "tamper", "wrong_size", "protocol"])
def test_sealed_announcement_raw_evidence_must_exist_and_match(tmp_path, fault):
    paths = file_fixture(tmp_path)
    archive = paths[2]
    manifest_path = archive / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    if fault == "protocol":
        manifest["source_protocols"]["arxiv"] = "arxiv-atom-v1"
        put(manifest_path, manifest)
    else:
        raw = next((archive / "raw/sha256").glob("*.bin"))
        if fault == "missing":
            raw.unlink()
        elif fault == "tamper":
            raw.write_bytes(raw.read_bytes() + b" ")
        else:
            col_path = archive / "collection.json"
            col = json.loads(col_path.read_bytes())
            next(raw for raw in col["raw_responses"] if raw["source_type"] == "arxiv")[
                "body_bytes"
            ] += 1
            manifest["files"]["collection.json"] = put(col_path, col)
            manifest_bytes = json.dumps(manifest, ensure_ascii=False).encode()
            manifest_path.write_bytes(manifest_bytes)
            inventory_path = paths[0] / "pr-inventory.json"
            inventory = json.loads(inventory_path.read_bytes())
            inventory["collection_manifest_sha256"] = gate._sha(manifest_bytes)
            report_manifest_path = paths[0] / "manifest.json"
            report_manifest = json.loads(report_manifest_path.read_bytes())
            report_manifest["artifacts"]["pr-inventory.json"] = put(inventory_path, inventory)
            put(report_manifest_path, report_manifest)
    with pytest.raises(gate.CoverageError):
        gate.validate_coverage_files(*paths)
