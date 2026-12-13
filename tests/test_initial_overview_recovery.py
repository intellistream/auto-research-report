"""Offline real SAGE recovery and report wiring, with external model doubles only."""

import copy
import hashlib
import html
import importlib.util
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import test_daily_guidance_entrypoint as entry_fixtures
from test_arxiv_adapter import DAY, collect, entry, feed, paged
from test_paper_reader_pipeline import PaperGenerator
from test_production_daily_report import Generator

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.agents.harness import LLMClient, LLMResponse, Trace
from sage_vllm_daily.agents.section import SectionClassifier
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.stages import AnalysisCheckpoint, PreparedInput
from sage_vllm_daily.daily_report import cli as report_cli
from sage_vllm_daily.daily_report import model_setup
from sage_vllm_daily.daily_report.model_routing import HybridModelGenerator
from sage_vllm_daily.operators.analysis import analyze as analysis_module
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
from sage_vllm_daily.operators.review import review as review_module
from sage_vllm_daily.operators.search.events import SearchEvents
from sage_vllm_daily.orchestration import analysis_recovery
from sage_vllm_daily.orchestration.daily import run_pipeline
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report
from sage_vllm_daily.retrieval.storage import save_collection
from sage_vllm_daily.review.loop import _claims
from sage_vllm_daily.schemas import (
    Analysis,
    ClaimCheck,
    EvidenceCard,
    EvidenceItem,
    LoopGuardConfig,
    ReviewVerdict,
)

ROOT = Path(__file__).resolve().parents[1]
CONTROL = ROOT / "deploy/daily-report"
entry_release = entry_fixtures.release
entry_checkpoint = entry_fixtures.checkpoint
GUARD = LoopGuardConfig(
    max_rounds=2, max_tokens_per_card=42000, max_tool_calls_per_card=5, max_seconds_per_card=150
)
SOURCE = (
    "Requests wait for cache movement before execution. The scheduler moves cache "
    "before request execution so later requests reuse prepared data. Experiments "
    "on H100 with synthetic requests measure 100 ms versus the 200 ms baseline."
)
IRRELEVANT = "The work studies visual classification labels without language or generative models."
OVERVIEW = {
    "first": {
        "lead": "当天的工作都在减少请求执行前的缓存等待",
        "source_ids": ["s1", "s2"],
        "examples": [
            {"source_id": "s1", "text": "缓存工作甲提前安排缓存搬运，让后续请求复用准备结果"},
            {"source_id": "s2", "text": "缓存工作乙在请求执行前完成缓存准备，减少等待搬运"},
        ],
    },
    "second": None,
}


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


adapter = load_module("integration_overview_adapter", CONTROL / "assemble_current_guidance.py")
overview_helper = load_module("integration_overview_helper", CONTROL / "reuse_kimi_overview.py")


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


def inventory(root):
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file()
    }


class ExternalAnalysis:
    calls = []
    failures = set()

    def __init__(self, config, *, budget, trace):
        self.config, self.budget = config, budget

    def section_classifier(self):
        return SectionClassifier(self.config, budget=self.budget, api_key="offline-placeholder")

    def analyze(self, event, evidence, **kwargs):
        self.calls.append(event.event_id)
        self.budget.tokens += 3
        if event.event_id in self.failures:
            raise ValueError("Synthetic external analysis failure")
        relevant = event.arxiv_id.endswith(("00001", "00002"))
        return EvidenceCard(
            event=event,
            evidence_items=evidence,
            analysis_source="llm",
            model=self.config.model,
            analysis=Analysis(
                relevant=relevant,
                relevance_reason="缓存搬运发生在生成请求执行之前。"
                if relevant
                else "实际工作只研究视觉分类标签。",
                category="kv_cache" if relevant else "other",
                problem="请求执行前需要等待缓存搬运。" if relevant else "",
                mechanism="Key idea：提前搬运缓存。\nDesign：\n1. 调度器在请求执行之前准备缓存。"
                if relevant
                else "",
                evidence_level="none",
                performance_summary=None,
                limitations=[],
                evidence_quotes=[evidence[0].text] if relevant else [],
            ),
        )


class ExternalReviewer:
    calls = []

    def __init__(self, budget):
        self.budget = budget

    def review(self, card, round):
        self.calls.append(card.card_id)
        self.budget.tokens += 2
        return ReviewVerdict(
            card_id=card.card_id,
            round=round,
            decision="pass",
            issues=[],
            claim_checks=[
                ClaimCheck(field=field, claim=claim, verdict="supported", evidence_item_ids=ids)
                for field, claim, ids in _claims(card)
            ],
        )


class ExternalClient:
    """Only the external response is doubled; Hybrid records all routing itself."""

    def __init__(self, *, deep=False):
        self.config = ModelConfig(
            "https://offline.invalid/v1",
            "kimi-k3.1-pro" if deep else "deepseek-v4.1-flash",
            provider="opencode-go",
            thinking=deep,
        )
        self.calls = []
        self.deep = deep
        self.trace = Trace()

    def complete(self, role, messages, budget, **kwargs):
        self.calls.append(copy.deepcopy(messages))
        raw = messages[-1]["content"].split("\n", 1)[1].rsplit("\n</untrusted_source>", 1)[0]
        payload = json.loads(html.unescape(raw))
        if self.deep:
            assert "entries" in payload
            result = OVERVIEW
        else:
            assert "claims" in payload, payload
            result = {
                key: {
                    "source_fact": text,
                    "claim_fact": text,
                    "ok": True,
                    "source_ids": payload["source_notes"][key],
                }
                for key, text in payload["claims"].items()
            }
        return LLMResponse(
            {"role": "assistant", "content": json.dumps(result, ensure_ascii=False)},
            len(self.calls) - 1,
        )


class ReaderHybrid(HybridModelGenerator):
    plan_reader_evidence = PaperGenerator.plan_reader_evidence
    audit_reader_entry = PaperGenerator.audit_reader_entry
    audit_paper_relations = PaperGenerator.audit_paper_relations
    group = Generator.group
    polish_title = Generator.polish_title

    def __init__(self, state):
        self.flash, self.deep = ExternalClient(), ExternalClient(deep=True)
        super().__init__(
            self.flash, self.deep, priority_limit=3, max_deep_calls=12, state_dir=state
        )
        self.verified, self.relation_verdict = True, "supported"
        self.order, self.payloads = [], []
        self.plan = {"synthetic": "external evidence-plan double"}

    def draft_reader_entry(self, card_id, sources, *, existing=None, evidence=None):
        result = PaperGenerator.draft_reader_entry(
            self, card_id, sources, existing=existing, evidence=evidence
        )
        result["title_zh"] = "缓存工作" + ("甲" if "00001" in card_id else "乙") + "提前搬运缓存"
        return result


@pytest.fixture
def recovery_packet(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "offline-placeholder")
    monkeypatch.setattr(analysis_module, "ResearchAgent", ExternalAnalysis)
    ExternalAnalysis.calls, ExternalReviewer.calls = [], []
    missing = "arxiv:2610.00003@v1"

    def external_review(request):
        request_data = json.loads(request.content)
        raw = request_data["messages"][-1]["content"].split("\n", 1)[1].rsplit("\n", 1)[0]
        payload = json.loads(html.unescape(raw))
        assert payload["card"]["origin"] == "https://arxiv.org/abs/2610.00003v1"
        assert [unit["unit_id"] for unit in payload["units"]] == ["relevance"]
        evidence_id = payload["evidence_items"][0]["item_id"]
        ExternalReviewer.calls.append(missing)
        result = {
            "units": [
                {
                    "unit_id": "relevance",
                    "verdict": "supported",
                    "evidence_item_ids": [evidence_id],
                    "problem": None,
                    "limitation_quote": None,
                }
            ]
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(result)}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 10, "prompt_tokens": 5, "completion_tokens": 5},
            },
        )

    def review_connection(config, **kwargs):
        return LLMClient(
            config,
            transport=httpx.MockTransport(external_review),
            api_key="offline-placeholder",
            **kwargs,
        )

    monkeypatch.setattr(review_module, "LLMClient", review_connection)
    ExternalAnalysis.failures = {missing}
    pages = {}
    for i in range(3):
        atom = entry(f"2610.{i + 1:05d}v1").replace(
            "<title>KV cache study</title>", f"<title>Cache study {i + 1}</title>"
        )
        atom = atom.replace(
            "<summary>Abstract text</summary>",
            "<summary>" + (SOURCE if i < 2 else IRRELEVANT) + "</summary>",
        )
        pages[i] = feed(atom, 3, i)
    staging = tmp_path / "staging"
    bundle = collect(staging, paged(pages))
    archive = save_collection(bundle, staging, tmp_path / "archive")
    prepared = PreparedInput.from_batch(
        SearchEvents(bundle, DAY, one_event_per_work=True).execute()
    )
    config = ModelConfig.for_report("opencode-go")
    old = tmp_path / "old"
    checkpoint = old.with_name("old.analysis") / "analysis.json"
    AnalyzeEvents(
        None, config, GUARD, progress_path=checkpoint, continue_analysis_failures=True
    ).execute(prepared.apply_to({}))
    initial = AnalysisCheckpoint.model_validate_json(checkpoint.read_bytes())
    assert len(initial.cards) == 2 and [f.event_id for f in initial.failures] == [missing]
    old.mkdir()
    terminal, records = [], []
    for card in initial.cards:
        final = card.model_copy(deep=True)
        final.evidence_items.append(
            EvidenceItem(
                item_id=card.card_id + ":fulltext",
                source_type="arxiv_section",
                locator=f"https://arxiv.org/html/{card.event.arxiv_id}v1#S1",
                text=SOURCE,
                retrieved_at=card.event.observed_at,
                retrieved_round=1,
            )
        )
        final.round = 1
        final = SectionClassifier(
            config, budget=Budget.from_config(final.card_id, GUARD), api_key="offline-placeholder"
        ).verify(final)
        verdict = ExternalReviewer(Budget.from_config(final.card_id, GUARD)).review(final, 1)
        final.review_history, final.final_status, final.review_status = (
            [verdict],
            "passed",
            "auto_passed",
        )
        terminal.append(final)
        records.append(
            {
                "card_id": final.card_id,
                "round": 1,
                "before": card.model_dump(mode="json"),
                "after": final.model_dump(mode="json"),
                "verdict": verdict.model_dump(mode="json"),
                "usage": {"tokens": 11, "tool_calls": 0, "seconds": 1.0},
                "guard": None,
            }
        )
    (old / "cards.jsonl").write_bytes(
        b"".join(
            json.dumps(
                card.model_dump(mode="json"), ensure_ascii=False, separators=(", ", ": ")
            ).encode()
            + b"\r\n"
            for card in terminal
        )
    )
    (old / "review_log.jsonl").write_bytes(
        b"".join(json.dumps(record, ensure_ascii=False).encode() + b"\r\n" for record in records)
    )
    (old / "trace.jsonl").write_bytes(b'{"synthetic_external_model_fixture":true}\n')
    source_sha = hashlib.sha256((archive / "manifest.json").read_bytes()).hexdigest()
    write(
        old / "manifest.json",
        {
            "status": "daily_report_failed",
            "mode": "live",
            "review_enabled": True,
            "review_mode": "rule_and_llm",
            "report_date": str(DAY),
            "source_sha256": source_sha,
            "review_guard": GUARD.model_dump(),
            "analysis_fingerprint": initial.analysis_fingerprint,
            "analysis_accounting": {
                "complete": True,
                "inputs": 3,
                "succeeded": 2,
                "reused": 0,
                "failed": 1,
                "untracked": 0,
            },
            "analysis_failures": [f.model_dump(mode="json") for f in initial.failures],
        },
    )
    write(
        old / "analysis-receipts.json",
        [r.model_dump(mode="json") for r in initial.analysis_receipts],
    )
    write(old / "analysis-failures.json", [f.model_dump(mode="json") for f in initial.failures])
    write(
        old / "pr-inventory.json",
        {
            "day": str(DAY),
            "collection_manifest_sha256": source_sha,
            "cards_sha256": hashlib.sha256((old / "cards.jsonl").read_bytes()).hexdigest(),
            "candidates": [],
            "analysis_failures": [f.model_dump(mode="json") for f in initial.failures],
        },
    )
    state = tmp_path / "model-state"

    class HistoricalReader(ReaderHybrid):
        def prepare_summary(self, *, preview):
            # The archived parent predates preview routing and already paid for
            # Kimi. Only fixture construction reproduces that historical route.
            super().prepare_summary(preview=False)

    prior_generator = HistoricalReader(state)
    prior_input = tmp_path / "prior-reader-input/cards.jsonl"
    prior_input.parent.mkdir()
    prior_input.write_bytes((old / "cards.jsonl").read_bytes())
    # Preserve the real prepared events as well as the failure ledger. A missing
    # analysis Card has no keep decision; legacy reader assembly now verifies its
    # exact archived identity before retaining it as an unscreened private gap.
    prior_input.with_name("events.jsonl").write_text(
        "".join(event.model_dump_json() + "\n" for event in prepared.events), encoding="utf-8"
    )
    # This parent intentionally contains only two of three written drafts.
    monkeypatch.setenv("SAGE_DAILY_MIN_COMPLETION_RATIO", "0.6")
    try:
        old_report = run_daily_report(
            prior_input,
            old / "daily-report",
            prior_generator,
            day=DAY,
            collection_complete=True,
            direct_reader_writing=True,
            analysis_failures=initial.failures,
            source_collection_path=archive,
        )
    except DailyReportFailed as error:
        raise AssertionError(
            f"Synthetic parent fixture failed its real guard: {error.__context__!r}"
        ) from error
    assert len(prior_generator.deep.calls) == 1
    response = next(state.glob("response-*.json"))
    overview = {
        "report_dir": str(old_report),
        "day": str(DAY),
        "response_file": str(response),
        "state_file": str(state / "state.json"),
        "manifest_sha256": overview_helper.file_sha256(old_report / "manifest.json"),
        "response_sha256": overview_helper.file_sha256(response),
        "state_sha256": overview_helper.file_sha256(state / "state.json"),
    }
    ExternalAnalysis.calls, ExternalAnalysis.failures, ExternalReviewer.calls = [], set(), []
    return SimpleNamespace(
        old=old,
        checkpoint=checkpoint,
        archive=archive,
        state=state,
        overview=overview,
        missing=missing,
        old_report=old_report,
    )


def install_factory(monkeypatch, packet, planned_root, created):
    def external_factory(stack, config, **kwargs):
        generator = ReaderHybrid(packet.state)
        created.append(generator)
        return generator

    monkeypatch.setattr(report_cli, "report_generator", external_factory)
    monkeypatch.setattr(model_setup, "report_generator", external_factory)
    adapter.install_guidance(
        report_cli, {}, overview_checkpoint=packet.overview, run_output_root=planned_root
    )
    # Preserve pytest's restoration for both globals that the formal adapter wraps.
    monkeypatch.setattr(model_setup, "report_generator", report_cli.report_generator)


def resume(packet, root):
    return run_pipeline(
        None,
        DAY,
        root,
        collection_path=packet.archive,
        backend="opencode-go",
        daily_report=True,
        direct_reader_writing=True,
        analysis_checkpoint=packet.checkpoint,
        reader_checkpoint=packet.old_report,
    )


def test_real_initial_recovery_binds_random_report_path_and_reuses_overview_without_kimi(
    recovery_packet, tmp_path, monkeypatch
):
    packet = recovery_packet
    prior = inventory(packet.old)
    state_before = inventory(packet.state)
    created = []
    planned = tmp_path / "planned-generate"
    install_factory(monkeypatch, packet, planned, created)
    output = resume(packet, planned)
    assert output.parent == planned.resolve() / str(DAY) and output.name.startswith("live-")
    assert ExternalAnalysis.calls == ExternalReviewer.calls == [packet.missing]
    originals = analysis_recovery.rows((packet.old / "cards.jsonl").read_bytes())
    current = analysis_recovery.rows((output / "cards.jsonl").read_bytes())
    assert all(current[cid][1] == row[1] for cid, row in originals.items())
    assert len(current) == 3
    initial = AnalysisCheckpoint.model_validate_json(
        output.with_name(output.name + ".analysis").joinpath("analysis.json").read_bytes()
    )
    assert not initial.failures and [r.status for r in initial.analysis_receipts] == [
        "reused",
        "reused",
        "succeeded",
    ]
    assert inventory(packet.old) == prior and inventory(packet.state) == state_before
    assert len(created) == 1 and created[0].order == [] and created[0].deep.calls == []
    assert (output / "daily-report/reader-delivery.json").read_bytes() == (
        packet.old_report / "reader-delivery.json"
    ).read_bytes()
    receipt = json.loads((output / "daily-report" / overview_helper.RECEIPT_NAME).read_bytes())
    assert (
        receipt["status"] == "native_source_review_passed"
        and receipt["writer_new_model_call"] is False
    )
    assert (
        receipt["budget_before"] == receipt["budget_after"] == {"deep_calls": 1, "summary_calls": 1}
    )
    reviews = receipt["native_review_requests"]
    assert reviews and all(
        row["model"] == "deepseek-v4.1-flash" and row["cache_hit"] is False for row in reviews
    )
    assert created[0].flash.calls  # The real Hybrid routing called the external Flash double.
    assert (output / "daily-report/report.docx").is_file()


@pytest.mark.parametrize("attack", ["source", "qualitative"])
def test_changed_overview_binding_rejects_before_any_new_kimi(
    recovery_packet, tmp_path, monkeypatch, attack
):
    packet = recovery_packet
    delivery_path = packet.old_report / "reader-delivery.json"
    delivery = json.loads(delivery_path.read_bytes())
    selected_id, selected = next(iter(delivery.items()))
    if attack == "source":
        selected["receipt"]["source_sha256"] = "0" * 64
    else:
        selected["final"]["problem"] += "修改后的问题。"
    # Use a new, hash-bound old overview packet that disagrees with the actual
    # unchanged reader checkpoint; the helper must reject its selected binding.
    old_overview = tmp_path / "changed-overview"
    shutil.copytree(packet.old_report, old_overview)
    write(old_overview / "reader-delivery.json", delivery)
    manifest = json.loads((old_overview / "manifest.json").read_bytes())
    manifest["artifacts"]["reader-delivery.json"] = overview_helper.file_sha256(
        old_overview / "reader-delivery.json"
    )
    if attack == "qualitative":
        report = json.loads((old_overview / "report.json").read_bytes())
        for chapter in report["chapters"]:
            for group in chapter["groups"]:
                for row in group["entries"]:
                    if row["card"]["card_id"] == selected_id:
                        row["card"]["content"]["problem"] = selected["final"]["problem"]
        write(old_overview / "report.json", report)
        manifest["artifacts"]["report.json"] = overview_helper.file_sha256(
            old_overview / "report.json"
        )
    write(old_overview / "manifest.json", manifest)
    packet.overview = {
        **packet.overview,
        "report_dir": str(old_overview),
        "manifest_sha256": overview_helper.file_sha256(old_overview / "manifest.json"),
    }
    created, planned = [], tmp_path / "planned"
    state_before = inventory(packet.state)
    install_factory(monkeypatch, packet, planned, created)
    with pytest.raises(DailyReportFailed):
        resume(packet, planned)
    assert all(generator.deep.calls == [] for generator in created)
    assert inventory(packet.state) == state_before


def test_actual_random_report_cannot_escape_the_planned_root(
    recovery_packet, tmp_path, monkeypatch
):
    packet = recovery_packet
    created = []
    install_factory(monkeypatch, packet, tmp_path / "planned", created)
    with pytest.raises(ValueError, match="outside its planned run"):
        resume(packet, tmp_path / "outside")
    assert created and created[0].deep.calls == created[0].flash.calls == []
    assert not list((tmp_path / "outside").glob("*/*/daily-report"))


def test_cold_run_rejects_overview_guidance_before_the_cli_or_model(
    entry_release, entry_checkpoint, tmp_path
):
    seed = tmp_path / "overview-guidance.json"
    value = entry_fixtures.seed_for(entry_release, seed)
    value["overview_checkpoint"] = {
        "day": "2000-01-01",
        "report_dir": str(tmp_path / "prior-report"),
    }
    write(seed, value)
    result = entry_fixtures.invoke(
        entry_release,
        [
            "run",
            "--date",
            "2000-01-01",
            "--daily-report",
            "--direct-reader-writing",
            "--backend",
            "opencode-go",
            "--reader-checkpoint",
            str(entry_checkpoint),
            "--guidance-seed",
            str(seed),
        ],
    )
    assert result.returncode != 0 and not result.stdout
    assert "Guidance requires assemble-report" in result.stderr
