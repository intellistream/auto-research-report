"""Synthetic #48 fixtures through the main-branch handoff boundaries."""

import hashlib
import json
from shutil import copyfile

import httpx
import pytest
from test_github_retrieval import NOW, REPO, pr, request
from test_production_daily_report import DAY, Generator, passed, writer_fixtures

from sage_vllm_daily.agents import HarnessError
from sage_vllm_daily.contracts.daily_report import DailyReport, DailyReportInput, PROutcome
from sage_vllm_daily.contracts.stages import PreparedInput, ReviewedBatch
from sage_vllm_daily.daily_report.adapter import adapt_cards
from sage_vllm_daily.daily_report.production import (
    merged_pr_inventory,
    report_candidates,
    report_diagnostics,
)
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
from sage_vllm_daily.operators.report.write_content import WriteReportCards, valid_writing_receipt
from sage_vllm_daily.operators.search.events import SearchEvents
from sage_vllm_daily.orchestration import daily
from sage_vllm_daily.orchestration.daily_report import (
    DailyReportFailed,
    run_daily_report,
    write_json,
)
from sage_vllm_daily.retrieval.github import collect_github
from sage_vllm_daily.retrieval.storage import replay_collection, save_collection, snapshot_v1
from sage_vllm_daily.schemas import Analysis, EvidenceCard, LoopGuardConfig

writing_client = writer_fixtures.writing_client
ASCEND = "vllm-project/vllm-ascend"


def record_id(number):
    return f"github:pull:{REPO}:{number}"


def archive(root, rows, *, details=None, screen=None, incomplete=False):
    request_value = request()
    source = request_value.sources[0]
    source.discovery_scope = "merged"
    source.repositories = [REPO, ASCEND]
    details = {row["number"]: row for row in rows} if details is None else details

    def respond(req):
        path = req.url.path
        if path == "/search/issues":
            is_ascend = f"repo:{ASCEND}" in req.url.params["q"].split()
            items = [] if is_ascend else rows
            return httpx.Response(
                200,
                json=dict(
                    total_count=len(items), incomplete_results=incomplete and is_ascend, items=items
                ),
            )
        if path.rsplit("/", 1)[0].endswith("/pulls"):
            detail = details.get(int(path.rsplit("/", 1)[1]))
            return httpx.Response(200, json=detail) if detail else httpx.Response(404, json={})
        return httpx.Response(200, json=[])

    plan, reuse = None, ()
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        if screen:
            plan_dir = root / "plan"
            request_value, plan = SearchEvents.prepare_collection(
                request_value, plan_dir, screen=screen, client=client, now=lambda: NOW
            )
            reuse = (plan_dir,)
        staging = root / "staging"
        bundle = collect_github(
            request_value,
            staging,
            client=client,
            now=lambda: NOW,
            sleep=lambda _: None,
            reuse_roots=reuse,
        )
    path = save_collection(bundle, staging, root / "collection")
    return path, replay_collection(path), plan


def write_report_input(root, path, bundle, candidates, *, cards=(), failures=(), audit=()):
    source = root / "cards.jsonl"
    source.write_text("".join(card.model_dump_json() + "\n" for card in cards), encoding="utf-8")
    write_json(root / "writing-audit.json", list(audit))
    write_json(
        root / "pr-inventory.json",
        {
            "day": DAY.isoformat(),
            "cards_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "collection_manifest_sha256": hashlib.sha256(
                (path / "manifest.json").read_bytes()
            ).hexdigest(),
            "collection_complete": bundle.status == "complete",
            "collection_notes": ["合成交接样例。", *snapshot_v1(bundle).collection_notes],
            "analysis_failures": [failure.model_dump(mode="json") for failure in failures],
            "candidates": [candidate.model_dump(mode="json") for candidate in candidates],
        },
    )
    return source


def test_candidate_to_report(tmp_path, writing_client):
    body = (
        "Duplicate KV ranges may cause redundant transfers. "
        "The proposed design removes fully contained ranges before transfer."
    )
    rows = [
        dict(
            pr(number),
            title=f"合成交接样例 {number}",
            body={
                4: body + "\n\n" + "Additional fixture text. " * 500,
                5: "This change corrects a spelling error in the documentation.",
            }.get(number, body),
            updated_at="2026-10-24T08:00:00Z",
        )
        for number in range(1, 7)
    ]

    def screen(inputs):
        return [
            {
                "record_id": row["record_id"],
                "verdict": {2: "uncertain", 5: "irrelevant"}.get(row["number"], "relevant"),
                "reason": {2: "材料不足，需核查", 5: "合成文档变更"}.get(row["number"], "合成保留"),
            }
            for row in inputs
        ]

    details = {row["number"]: row for row in rows if row["number"] != 6}
    path, bundle, plan = archive(tmp_path, rows, details=details, screen=screen)
    assert bundle.status == "partial" and bundle.complete_merge_discovery
    assert [row["record_id"] for row in plan["inventory"]] == [record_id(n) for n in range(1, 7)]
    assert set(plan["selected_records"]) == {record_id(n) for n in (1, 2, 3, 4, 6)}
    # #63 listed every search candidate in the merged inventory. #32 fixed that list to the
    # merges a detail confirmed; the rest are carried by the diagnostics list the report runs
    # beside it, and the report's own candidate list is the union of the two.
    assert [
        candidate.pr_number for candidate in merged_pr_inventory(bundle, path, snapshot_v1(bundle))
    ] == [1, 2, 3, 4]
    pending = {row.pr_number: row for row in report_diagnostics(bundle, path, plan["verdicts"])}
    assert set(pending) == {5, 6}
    assert pending[5].disposition == "screened_out"
    assert "相关性排除" in pending[5].reason, "an exclusion must explain itself"
    assert pending[6].disposition == "failed"
    assert "详情采集失败" in pending[6].reason
    candidates = report_candidates(bundle, path, snapshot_v1(bundle), plan["verdicts"])
    assert [candidate.pr_number for candidate in candidates] == [1, 2, 3, 4, 5, 6]

    batch = SearchEvents(bundle, DAY).execute()
    prepared = PreparedInput.from_batch(batch)
    evidence = next(item for item in prepared.evidence if item.event_id == record_id(1))
    assert evidence.event_id == evidence.record_id == record_id(1)
    assert evidence.item.text == rows[0]["body"]
    assert prepared.analysis_ids() == {record_id(n) for n in (1, 2, 3, 4)}
    assert prepared.body_semantics == "flattened_summary"
    (tmp_path / "prepared-input.json").write_text(
        prepared.model_dump_json(indent=2), encoding="utf-8"
    )

    class FixtureAnalysis:
        def __init__(self, *_args, **_kwargs):
            pass

        def analyze(self, event, evidence_items, *, body_fallback, screening=None):
            # `screening` is routing context that #58 passes to the analysis agent. This
            # fixture predates that kwarg and failed with TypeError on every unit; it must
            # accept the argument, and it must not let the reason become evidence.
            assert not body_fallback
            if screening is not None:
                assert screening["verdict"] in {"relevant", "uncertain", "irrelevant"}
                quoted = " ".join(
                    quote for item in evidence_items for quote in getattr(item, "quotes", [])
                )
                assert screening["reason"] not in quoted
            if event.pr_number == 3:
                raise HarnessError("synthetic provider failure")
            return EvidenceCard(
                event=event,
                analysis=Analysis(
                    relevant=True,
                    category="scheduling",
                    problem="KV 传输可能重复。",
                    mechanism="提议移除被完全包含的区间。",
                    evidence_level="proposal",
                    performance_summary=None,
                    limitations=["缺少端到端测量"],
                    evidence_quotes=["Duplicate KV ranges may cause redundant transfers."],
                ),
                analysis_source="fixture",
                evidence_items=evidence_items,
            )

    batch = AnalyzeEvents(
        None,
        None,
        LoopGuardConfig(
            max_tokens_per_card=1000, max_tool_calls_per_card=2, max_seconds_per_card=10
        ),
        agent_factory=FixtureAnalysis,
        continue_analysis_failures=True,
        checkpoint_path=tmp_path / "failed-analysis/analysis.json",
    ).execute(batch)
    (failure,) = batch["analysis_failures"]
    assert failure.event_id == record_id(3) and failure.error_type == "HarnessError"

    # Frozen review responses exercise the real ReviewedBatch and writer contracts.
    cards = {card.event.pr_number: passed(card) for card in batch["cards"]}
    for card in cards.values():
        card.report_section.evidence_item_ids = [card.evidence_items[0].item_id]
    cards[2].report_section.status = "proposed"
    ReviewedBatch.from_batch(batch)
    batch = WriteReportCards(client=writing_client).execute(batch)
    written = {receipt["card_id"]: receipt for receipt in batch["writing_audit"]}
    assert valid_writing_receipt(batch["cards"][0], written[record_id(1)])
    assert written[record_id(4)]["status"] == "failed"
    source = write_report_input(
        tmp_path,
        path,
        bundle,
        candidates,
        cards=batch["cards"],
        failures=batch["analysis_failures"],
        audit=batch["writing_audit"],
    )
    inventory_path = source.with_name("pr-inventory.json")
    inventory_sha256 = hashlib.sha256(inventory_path.read_bytes()).hexdigest()
    output = run_daily_report(
        source,
        tmp_path / "daily-report",
        Generator(),
        day=DAY,
        synthetic=True,
        expected_pr_inventory_sha256=inventory_sha256,
    )
    report = DailyReport.model_validate_json((output / "report.json").read_bytes())
    manifest = json.loads((output / "manifest.json").read_bytes())
    outcomes = [
        PROutcome.model_validate(row)
        for row in json.loads((output / "candidate-outcomes.json").read_bytes())
    ]
    assert {r.candidate.pr_number: r.status for r in outcomes} == {
        1: "included",
        2: "pending",
        3: "pending",
        4: "pending",
        5: "excluded",
        6: "pending",
    }
    assert "初步分析失败" in outcomes[2].reason
    assert "正文生成失败" in outcomes[3].reason
    assert "详情采集失败" in outcomes[5].reason
    assert outcomes[1].candidate.screening == "uncertain"
    assert cards[2].report_section.status == "proposed"
    assert report.synthetic and manifest["semantic_quality"] == "not_assessed"
    assert manifest["status"] == "complete_with_pending"
    assert manifest["pr_inventory_status"] == "bound"
    assert manifest["pr_inventory_sha256"] == inventory_sha256
    for name in ("report.json", "pr-inventory.json", "candidate-outcomes.json", "report.docx"):
        assert (
            manifest["artifacts"][name] == hashlib.sha256((output / name).read_bytes()).hexdigest()
        )
    display = next(
        entry.card
        for chapter in report.chapters
        for group in chapter.groups
        for entry in group.entries
        if entry.card.card_id == record_id(1)
    )
    assert display.work_id == f"github:{REPO}#1" and not display.needs_review
    card = batch["cards"][0]
    projected = DailyReportInput.model_validate_json((output / "input.json").read_bytes())
    (delivered,) = projected.cards
    assert delivered["card_id"] == display.card_id
    assert delivered["display_content"]["optimization"] == display.content.optimization
    unit_ids = delivered["display_provenance"]["unit_ids"]["optimization"]
    assert unit_ids
    assert set(unit_ids) <= {unit.unit_id for unit in card.report_content.packet.units}
    for span in card.report_content.spans:
        for ref in span.source_refs:
            assert ref.source_id == evidence.item.item_id and ref.quote in evidence.item.text

    rejected = tmp_path / "rejected-input"
    rejected.mkdir()
    rejected_source = rejected / source.name
    rejected_source.write_bytes(source.read_bytes())
    rejected_inventory = rejected / inventory_path.name
    copyfile(source.with_name("writing-audit.json"), rejected / "writing-audit.json")
    with pytest.raises(DailyReportFailed, match="at input"):
        run_daily_report(
            rejected_source,
            tmp_path / "missing-inventory",
            Generator(),
            day=DAY,
            expected_pr_inventory_sha256=inventory_sha256,
        )
    missing = json.loads((tmp_path / "missing-inventory/manifest.json").read_bytes())
    assert missing["error_code"] == "required_pr_inventory_missing"

    wrong = json.loads(inventory_path.read_bytes())
    wrong["collection_manifest_sha256"] = "0" * 64
    write_json(rejected_inventory, wrong)
    with pytest.raises(DailyReportFailed, match="at input"):
        run_daily_report(
            rejected_source,
            tmp_path / "mismatched-inventory",
            Generator(),
            day=DAY,
            expected_pr_inventory_sha256=inventory_sha256,
        )
    mismatch = json.loads((tmp_path / "mismatched-inventory/manifest.json").read_bytes())
    assert mismatch["error_code"] == "pr_inventory_hash_mismatch"

    copyfile(inventory_path, rejected_inventory)
    (rejected / "writing-audit.json").unlink()
    with pytest.raises(DailyReportFailed, match="at input"):
        run_daily_report(rejected_source, tmp_path / "missing-audit", Generator(), day=DAY)
    missing_audit = json.loads((tmp_path / "missing-audit/manifest.json").read_bytes())
    assert missing_audit["error_code"] == "missing_writing_receipt"

    rejected_source.write_bytes(source.read_bytes() + b"\n")
    with pytest.raises(DailyReportFailed, match="at input"):
        run_daily_report(rejected_source, tmp_path / "stale-report", Generator(), day=DAY)


def test_date_conflict(tmp_path):
    row = pr(1)
    detail = dict(row, merged_at="2026-10-24T09:00:00Z")
    path, bundle, _ = archive(tmp_path, [row], details={1: detail})
    # #63 wanted this to raise. #32 settled the opposite, and it is already merged: the detail
    # timestamp is the authority and the search page only discovers. The disagreement is not
    # swallowed — it is reported on the row, which is the part that matters to a reader.
    (candidate,) = merged_pr_inventory(bundle, path, snapshot_v1(bundle))
    assert "合入时间不一致" in candidate.source_issue


def test_zero_confirmed_with_discovery_is_not_empty(tmp_path):
    path, bundle, _ = archive(tmp_path, [pr(1)], details={})
    assert bundle.complete_merge_discovery
    assert bundle.status == "partial"
    assert len(bundle.discoveries) == 1
    snapshot = snapshot_v1(bundle)
    assert not snapshot.events
    # Nothing merged, so the merged inventory is empty — and the day is still not reported as
    # empty, because the diagnostic list carries the candidate and why it could not be dated.
    assert merged_pr_inventory(bundle, path, snapshot) == []
    (candidate,) = report_diagnostics(bundle, path)
    assert candidate.pr_number == 1
    assert candidate.date_state == "index_only_in"
    assert candidate.reason.startswith("日期未确认")


@pytest.mark.parametrize("incomplete", [False, True], ids=["true-empty", "incomplete-search"])
def test_empty_and_incomplete_are_distinct(tmp_path, incomplete):
    path, bundle, _ = archive(tmp_path, [], incomplete=incomplete)
    if incomplete:
        assert bundle.status != "complete" and not bundle.complete_merge_discovery
        with pytest.raises(ValueError, match="Collection is incomplete"):
            SearchEvents(bundle, DAY).execute()
        return

    assert bundle.status == "complete" and bundle.complete_merge_discovery
    assert not PreparedInput.from_batch(SearchEvents(bundle, DAY).execute()).analysis_inputs()
    candidates = merged_pr_inventory(bundle, path, snapshot_v1(bundle))
    source = write_report_input(tmp_path, path, bundle, candidates)
    generator = Generator()
    output = run_daily_report(source, tmp_path / "daily-report", generator, day=DAY, synthetic=True)
    assert not generator.payloads
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["candidate_coverage"] == dict(total=0, included=0, pending=0, excluded=0)
    assert manifest["synthetic"]
    assert manifest["pr_inventory_status"] == "unverified"


def test_merged_run_binds_inventory_and_offline_cli_replay(tmp_path, monkeypatch, capsys):
    from sage_vllm_daily.cli import main

    path, bundle, _ = archive(tmp_path, [])
    assert bundle.complete_merge_discovery
    monkeypatch.setattr(daily, "personal_api_key", lambda _config: "unused-fixture-key")
    run = daily.run_pipeline(
        None,
        DAY,
        tmp_path / "runs",
        collection_path=path,
        synthetic=True,
        daily_report=True,
        daily_report_generator=Generator(),
    )
    parent = json.loads((run / "manifest.json").read_bytes())
    child = json.loads((run / "daily-report/manifest.json").read_bytes())
    expected = parent["expected_pr_inventory_sha256"]
    assert child["pr_inventory_status"] == "bound" and child["pr_inventory_sha256"] == expected
    inventory = json.loads((run / "pr-inventory.json").read_bytes())
    assert inventory["collection_manifest_sha256"] == parent["source_sha256"]
    assert (
        parent["source_sha256"] == hashlib.sha256((path / "manifest.json").read_bytes()).hexdigest()
    )
    assert parent["collection_run_id"] == bundle.run_id
    assert child["candidate_coverage"]["total"] == 0
    assert child["synthetic"]

    def assemble(source, output):
        monkeypatch.setattr(
            "sys.argv",
            [
                "sage-daily",
                "assemble-report",
                "--input",
                str(source),
                "--date",
                DAY.isoformat(),
                "--responses",
                str(run / "daily-report/responses.json"),
                "--expected-pr-inventory-sha256",
                expected,
                "--synthetic",
                "--output",
                str(output),
            ],
        )
        return main()

    assert assemble(run / "cards.jsonl", tmp_path / "replay") == 0
    detached = tmp_path / "detached"
    detached.mkdir()
    copyfile(run / "cards.jsonl", detached / "cards.jsonl")
    assert assemble(detached / "cards.jsonl", tmp_path / "rejected") == 2
    assert "failed at input" in capsys.readouterr().err


def test_paper_placeholder_and_unknown_schema(tmp_path, examples):
    source = examples / "daily-report/pending-input.json"
    batch = DailyReportInput.model_validate_json(source.read_bytes())
    (paper,) = [card for card in adapt_cards(batch) if card.source_type == "paper"]
    assert batch.synthetic and paper.needs_review
    assert paper.work_id.startswith("paper:") and not paper.content.diagram_nodes
    invalid = batch.model_dump(mode="json")
    invalid["schema_version"] = "future/99"
    invalid_path = tmp_path / "unknown.json"
    write_json(invalid_path, invalid)
    with pytest.raises(DailyReportFailed, match="at input"):
        run_daily_report(invalid_path, tmp_path / "unknown-report", Generator(), day=DAY)
