"""PR 1 regressions use complete synthetic candidates and no model/network calls."""

import hashlib
import json
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_reader_publication as fixtures
from pydantic import HttpUrl
from test_daily_hybrid_routing import FakeClient
from test_daily_hybrid_routing import cards as routing_cards
from test_paper_evidence_refresh import paper_with_search_evidence
from test_production_daily_report import DAY
from test_reader_publication import FIELDS_VALUE, native_review

from sage_vllm_daily.agents.harness import HarnessError, ModelRateLimited, ModelTransportError
from sage_vllm_daily.contracts import paper_screening as contract
from sage_vllm_daily.daily_report.checkpoint_assembly import assemble_from_checkpoint
from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.model_routing import HybridModelGenerator
from sage_vllm_daily.daily_report.reader import (
    FIELDS,
    _paper_reader_sources,
    compress_reader_candidate,
    reader_field_assessment,
)
from sage_vllm_daily.daily_report.reader_delivery import replay_reader_review
from sage_vllm_daily.orchestration.daily_report import run_daily_report

card, pipeline = fixtures.card, fixtures.pipeline
ROOT = Path(__file__).parents[1]


def selection(keep=23, exclude=21, pending=11):
    ids = [f"arxiv:2610.{i:05}@v1" for i in range(keep + exclude + pending)]
    return {
        "mode": "normal",
        "policy_sha256": contract.POLICY_SHA256,
        "eligible_card_ids": ids,
        "selected_card_ids": ids[:keep],
        "excluded_card_ids": ids[keep : keep + exclude],
        "pending_card_ids": ids[keep + exclude :],
        "status": "pending" if pending else "complete",
        "decisions": [
            {"card_id": cid, "status": "pending", "reason": "未读取同版正文", "boundary": "仅摘要"}
            for cid in ids[keep + exclude :]
        ],
    }


def mixed(pipeline, monkeypatch, *, keep=23, exclude=21, pending=11, engineering=33):
    source, archive, prs, generator = pipeline(engineering)
    for pr in prs:
        pr.event.provenance = "github"
        pr.event.url = HttpUrl(
            f"https://github.com/{pr.event.repository}/pull/{pr.event.pr_number}"
        )
    audit = selection(keep, exclude, pending)
    papers = []
    for cid in audit["selected_card_ids"]:
        paper, _ = paper_with_search_evidence()
        identifier = cid.removeprefix("arxiv:").removesuffix("@v1")
        paper.event.subject_id, paper.event.arxiv_id = cid, identifier
        paper.event.provenance = "arxiv"
        paper.event.url = HttpUrl(f"https://arxiv.org/abs/{identifier}v1")
        for activity in paper.event.activity_events:
            activity.provenance = "arxiv"
            activity.arxiv_id = identifier
            activity.url = paper.event.url
        paper.final_status, paper.review_status = "passed", "auto_passed"
        for evidence in paper.evidence_items:
            evidence.locator = f"https://arxiv.org/html/{identifier}v1"
        for review in paper.review_history:
            review.card_id = cid
        papers.append(paper)
    source.write_text(
        "".join(row.model_dump_json() + "\n" for row in prs + papers), encoding="utf8"
    )
    inventory = json.loads(source.with_name("pr-inventory.json").read_bytes())
    inventory["cards_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    source.with_name("pr-inventory.json").write_text(json.dumps(inventory), encoding="utf8")
    # Keep the normal pipeline archive; add only the version-pinned paper inventory.
    from sage_vllm_daily.retrieval.storage import replay_collection

    collection = replay_collection(archive)
    for source_spec in collection.request.sources:
        source_spec.screening_receipts = []
    collection.records.extend(
        SimpleNamespace(
            source_type="arxiv",
            record_id=cid.removesuffix("@v1"),
            metadata=SimpleNamespace(
                identifier=cid.removeprefix("arxiv:").removesuffix("@v1"), version="v1"
            ),
            title="合成推理研究",
        )
        for cid in audit["eligible_card_ids"]
    )
    monkeypatch.setattr("sage_vllm_daily.retrieval.storage.replay_collection", lambda _: collection)
    monkeypatch.setattr(contract, "validate_selection", lambda *a, **k: audit)
    path = source.with_name("paper-selection.json")
    path.write_text(json.dumps(audit), encoding="utf8")

    class Writer(generator):
        def audit_reader_entry(self, card_id, fields, sources):
            return fields, native_review(fields, sources)

    return source, archive, prs, papers, path, audit, Writer


def test_44_of_55_writes_every_qualified_item_and_seals_internal_partial(
    pipeline, monkeypatch, tmp_path
):
    source, archive, prs, papers, path, audit, writer = mixed(pipeline, monkeypatch)
    output = run_daily_report(
        source,
        tmp_path / "partial",
        writer(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
        paper_selection_checkpoint=path,
    )
    manifest = json.loads((output / "manifest.json").read_bytes())
    report = json.loads((output / "report.json").read_bytes())
    written = {
        entry["card"]["card_id"]
        for chapter in report["chapters"]
        for group in chapter["groups"]
        for entry in group["entries"]
    }
    assert written == {row.card_id for row in prs + papers}
    assert not written & set(audit["pending_card_ids"])
    assert {row["card_id"] for row in manifest["review_checklist"][:11]} == set(
        audit["pending_card_ids"]
    )
    assert manifest["status"] == "internal_partial"
    assert manifest["delivery_result"]["state"] == "partial_draft"
    assert manifest["screen_coverage"]["ratio"] == 44 / 55
    assert manifest["written_coverage"]["decided_ratio"] == 1
    assert manifest["artifact_valid"] and not manifest["publication_ready"]
    assert "内部部分稿" in report["coverage_notice"]
    assert all(
        (output / name).is_file()
        for name in (
            "report.json",
            "report.md",
            "report.docx",
            "numbers.json",
            "flow.svg",
            "flow.png",
            "reader-candidates.json",
        )
    )
    gate = runpy.run_path(str(ROOT / "deploy/daily-report/coverage_gate.py"))
    assert not gate["reviewable_draft"](manifest)
    from test_daily_report_deployment import scheduler
    from test_reader_projection_nonblocking import IMPORTER

    monkeypatch.setattr(scheduler, "candidate_paths", lambda *args: {"report_dir": str(output)})
    with pytest.raises(scheduler.GateError, match="Internal partial"):
        scheduler.check_program_output(output, DAY.isoformat(), tmp_path)
    if IMPORTER.is_file():
        imported = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-B",
                "-c",
                "import runpy,sys; from pathlib import Path; sys.path.insert(0,str(Path(sys.argv[1]).parent)); runpy.run_path(sys.argv[1])['read_run'](Path(sys.argv[2]))",
                str(IMPORTER),
                str(output),
            ],
            capture_output=True,
            text=True,
            encoding="utf8",
        )
        assert imported.returncode != 0 and "运行尚未交付可预览日报" in imported.stderr
    resumed = assemble_from_checkpoint(output, tmp_path / "resumed", day=DAY)
    second = json.loads((resumed / "manifest.json").read_bytes())
    assert second["disposition_table"] == manifest["disposition_table"]
    assert second["delivery_result"] == manifest["delivery_result"]


def test_53_of_55_and_51_of_60_header_uses_conserved_id_sets(pipeline, monkeypatch, tmp_path):
    source, archive, prs, papers, path, _, writer = mixed(
        pipeline, monkeypatch, keep=27, exclude=26, pending=2
    )
    omitted = {prs[-1].card_id, *(paper.card_id for paper in papers[19:])}

    class Partial(writer):
        def write_reader_entry(self, card_id, sources):
            return {} if card_id in omitted else dict(FIELDS_VALUE)

    output = run_daily_report(
        source,
        tmp_path / "conserved",
        Partial(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
        paper_selection_checkpoint=path,
    )
    manifest = json.loads((output / "manifest.json").read_bytes())
    counts = manifest["disposition_table"]["counts"]
    assert (counts["candidates"], counts["kept"], counts["excluded"], counts["screen_pending"]) == (
        55,
        27,
        26,
        2,
    )
    assert (counts["total"], counts["expected"], counts["engineering"], counts["papers"]) == (
        51,
        60,
        32,
        19,
    )
    assert (counts["engineering_pending"], counts["paper_writing_pending"]) == (1, 8)
    assert manifest["delivery_result"]["state"] == "reviewable"
    assert manifest["status"] == "complete_with_pending" and not manifest["publication_ready"]
    notice = json.loads((output / "report.json").read_bytes())["coverage_notice"]
    assert all(
        text in notice
        for text in (
            "已写 51",
            "工程 32",
            "论文 19",
            "候选 55",
            "保留 27",
            "排除 26",
            "待筛 2",
            "待写 8",
        )
    )


@pytest.mark.parametrize(
    "keep,exclude,pending", [(0, 0, 20), (1, 0, 19), (17, 0, 3), (20, 0, 0), (0, 0, 0)]
)
@pytest.mark.parametrize("written", [0, 1, 17, 20])
def test_native_deployment_coverage_matrix(keep, exclude, pending, written, monkeypatch):
    monkeypatch.delenv("SAGE_DAILY_MIN_COMPLETION_RATIO", raising=False)
    audit = selection(keep, exclude, pending)
    ids = [f"pr:{i}" for i in range(20)]
    table = contract.disposition_table(ids, audit, ids[:written])
    gate = runpy.run_path(str(ROOT / "deploy/daily-report/coverage_gate.py"))
    assert gate["delivery_result"](table) == contract.delivery_result(table)
    result = contract.delivery_result(table)
    assert result["screen_coverage"]["ratio"] == (
        (keep + exclude) / (keep + exclude + pending) if keep + exclude + pending else None
    )
    assert not result["publication_ready"]
    if written == 0:
        assert result["state"] == "failed"


def test_independent_config_and_mutated_ledger_fail_closed(monkeypatch):
    monkeypatch.setenv("SAGE_DAILY_MIN_COMPLETION_RATIO", "0.5")
    assert contract.completion_readiness(1, 2)["can_continue"]
    assert not contract.selection_readiness(selection(keep=1, exclude=0, pending=1))["can_continue"]
    monkeypatch.setenv("SAGE_DAILY_MIN_SCREEN_RATIO", "0.5")
    assert contract.selection_readiness(selection(keep=1, exclude=0, pending=1))["can_continue"]
    monkeypatch.setenv("SAGE_DAILY_MIN_WRITTEN_RATIO", "0.9")
    assert not contract.completion_readiness(1, 2)["can_continue"]
    table = contract.disposition_table(["pr"], selection(0, 0, 0), ["pr"])
    table["counts"]["total"] = 55
    with pytest.raises(ValueError, match="disposition_table_changed"):
        contract.delivery_result(table)
    with pytest.raises(ValueError, match="not_conserved"):
        contract.disposition_table([], {**selection(), "pending_card_ids": []}, [])


STYLE_CASES = [
    (
        "vllm#72928",
        "Hopper Humming MXFP8 Marlin",
        "在 8×H200、TP8/EP、并发 32/128 下有收益，并发 1 约退化 8%。",
    ),
    (
        "Edro",
        "Azure Conversation Edro Harli",
        "适用于 H100/A100，紧 SLO 下只有 0.62 倍，仍需离线剖析。",
    ),
    ("BraidKV", "BraidKV", "在 8×H20 和两类编码负载下改善首字等待，不能泛化为整体吞吐。"),
    (
        "DualCol TP",
        "4-token Blackwell token tokens",
        "在 8 卡 Blackwell 下每 GPU 从 3876 到 4262，约 1.10 倍，仅对应层级读数。",
    ),
]


@pytest.mark.parametrize("name,terms,effect", STYLE_CASES)
def test_complete_raw_style_candidates_survive_both_writers(name, terms, effect, tmp_path):
    fields = {
        **FIELDS_VALUE,
        "problem": "请求处理仍然存在等待和重复搬运，" * 9,
        "optimization": "本次让" + terms + "按已有条件协调执行，保留原有回退路径。",
        "effects_and_limits": effect,
    }
    fields["problem"] = (fields["problem"] + "等待")[:135]
    sources = {"body": terms + " " + " ".join(fields.values())}
    sink = tmp_path / "raw.json"

    class Offline(ModelGenerator):
        def __init__(self):
            self.fallbacks = []
            self.reader_candidate_sink = lambda rows: sink.write_text(
                json.dumps(rows), encoding="utf8"
            )

        def _generate(self, *a, **k):
            return json.dumps(fields)

        def _fact_check(self, identity, claims, *a, **k):
            return set(claims)

    for method in ("draft_reader_entry", "write_reader_entry"):
        writer = Offline()
        result = getattr(writer, method)(name, sources)
        assert set(result) == set(FIELDS)
        assert result["problem"] == fields["problem"]
        assert all(
            term in result["optimization"]
            for term in terms.split()
            if term not in {"token", "tokens", "4-token"}
        )
        if "4-token" in terms:
            assert "4" in result["optimization"] and "词元" in result["optimization"]
        assert json.loads(sink.read_bytes())[name][0] == fields
        assessments = {
            key: reader_field_assessment(key, text, sources.values())
            for key, text in result.items()
        }
        assert all(row["content_usable"] and not row["fact_risks"] for row in assessments.values())
        assert assessments["problem"]["style_notes"]
    assert (
        compress_reader_candidate(
            fields, sources, lambda value: {**value, "effects_and_limits": "整体吞吐显著提高。"}
        )
        == fields
    )
    assert compress_reader_candidate(fields, sources, lambda value: value) == fields


def test_paper_budget_omits_whole_blocks_and_rejects_wrong_version():
    paper, _ = paper_with_search_evidence()
    huge = paper.evidence_items[1].model_copy(deep=True)
    huge.item_id, huge.source_type, huge.text = (
        "huge-table",
        "arxiv_table",
        "Table 1\n" + "A | 100 | 200\n" * 3000,
    )
    paper.evidence_items.insert(1, huge)
    sources = _paper_reader_sources(paper)
    assert huge.text not in sources.values()
    assert paper.evidence_items[-1].text in sources.values()
    assert sources.omitted_blocks[0]["source_id"].startswith("huge-table")
    assert sum(len(key) + len(text) for key, text in sources.items()) <= 32000
    huge.locator = "https://arxiv.org/html/2610.00001v2"
    with pytest.raises(ValueError, match="version_mismatch"):
        _paper_reader_sources(paper)


@pytest.mark.parametrize(
    "error",
    [
        ModelTransportError(
            retry_safe=True,
            delivery_state={"stage": "not_sent", "usage": "none", "retry_safe": True},
        ),
        ModelRateLimited(
            delivery_state={
                "stage": "server_rejected",
                "usage": "known",
                "retry_safe": True,
                "http_status": 429,
                "billing_source": "go",
                "amount_usd": 0,
            }
        ),
    ],
)
def test_transient_priority_failure_uses_authorized_ordinary_model_without_retry(error, tmp_path):
    flash, deep = FakeClient(), FakeClient(deep=True)
    flash.error = error
    generator = HybridModelGenerator(flash, deep, state_dir=tmp_path)
    plan = generator.prepare(routing_cards())
    assert plan["priority_selection_skipped"] and not plan["selected"]
    flash.error = None
    restored = HybridModelGenerator(flash, deep, state_dir=tmp_path)
    assert restored.prepare(routing_cards()) == plan
    route = restored._request_client(
        "reader_entry",
        {},
        "reader-entry:" + routing_cards()[0]["event"]["subject_id"] + ":draft",
        "research",
    )
    assert route.client is flash and len(flash.calls) == 1 and not deep.calls


@pytest.mark.parametrize(
    "error",
    [
        HarnessError("Model request failed with HTTP 401"),
        HarnessError("Model request failed with HTTP 403"),
        HarnessError("Request contains a credential; request was discarded"),
        ModelTransportError(),
        ModelTransportError(retry_safe=True),
        ModelRateLimited(),
        HarnessError("Model request failed with HTTP 503"),
    ],
)
def test_priority_authorization_failure_remains_hard(error):
    flash = FakeClient()
    flash.error = error
    with pytest.raises(HarnessError, match="selection_failed"):
        HybridModelGenerator(flash, FakeClient(deep=True)).prepare(routing_cards())


def test_revision_invalidates_old_fact_receipt_and_style_does_not_hide_hard_risks():
    receipt = native_review()
    changed = {**FIELDS_VALUE, "effects_and_limits": "接收端在 999 毫秒内复用缓存块。"}
    with pytest.raises(ValueError, match="different evidence or final prose"):
        replay_reader_review(receipt, changed, fixtures.SOURCES)
    assert reader_field_assessment(
        "optimization", "使用 H999 加速处理。", fixtures.SOURCES.values()
    )["fact_risks"]


def test_source_bound_commands_are_advisory_but_internal_diagnostics_stay_hard():
    text = "发送端保留 --enable_expert_parallel 的启用条件，再执行原有的缓存搬运。"
    sources = ("Set --enable_expert_parallel for expert sharding.",)
    result = reader_field_assessment("optimization", text, sources)
    assert result["content_usable"] and not result["fact_risks"] and result["style_notes"]
    assert reader_field_assessment("optimization", text, ())["fact_risks"]
    for diagnostic in ("reader_model_unavailable", "budget: tokens limit reached"):
        assert reader_field_assessment("optimization", diagnostic, (diagnostic,))["fact_risks"]
    assert (
        reader_field_assessment("problem", "需要人工核查。", fixtures.SOURCES.values())[
            "content_usable"
        ]
        is False
    )
    assert reader_field_assessment(
        "optimization", "使用 internal_debug_error_code 工作。", fixtures.SOURCES.values()
    )["fact_risks"]


@pytest.mark.parametrize("fault", ["source", "budget", "placement"])
def test_single_item_source_and_placement_faults_do_not_abort_other_entries(
    pipeline, monkeypatch, tmp_path, fault
):
    source, archive, originals, generator = pipeline(3)
    cid = originals[0].card_id
    if fault in {"source", "budget"}:
        from sage_vllm_daily.daily_report import reader

        original_sources = reader.reader_sources

        def material(card, archived):
            if card.card_id == cid:
                if fault == "budget":
                    raise reader._ReaderSourceBudgetError(
                        [
                            {
                                "source_id": "whole-table",
                                "characters": 40000,
                                "reason": "evidence_budget",
                            }
                        ]
                    )
                raise ValueError("reader_source_evidence_unavailable")
            return original_sources(card, archived)

        monkeypatch.setattr(reader, "reader_sources", material)
    else:
        originals[0].report_section = None
        source.write_text(
            "".join(row.model_dump_json() + "\n" for row in originals), encoding="utf8"
        )
        inventory = json.loads(source.with_name("pr-inventory.json").read_bytes())
        inventory["cards_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
        source.with_name("pr-inventory.json").write_text(json.dumps(inventory), encoding="utf8")

    class Fault(generator):
        def confirm_reader_section(self, *a, **k):
            raise ModelRateLimited()

    output = run_daily_report(
        source,
        tmp_path / fault,
        Fault(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
    )
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["status"] != "failed"
    assert manifest["written_cards"] == (2 if fault in {"source", "budget"} else 3)
    assert any(row["card_id"] == cid for row in manifest["review_checklist"])
    assert not manifest["publication_ready"]
    if fault == "budget":
        diagnostics = json.loads((output / "diagnostics.json").read_bytes())
        assert (
            diagnostics["reader_blockers"][cid]["omitted_source_blocks"][0]["source_id"]
            == "whole-table"
        )
