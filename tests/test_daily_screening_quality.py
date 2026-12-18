"""Sanitized regressions for the Dec 15/17 editorial rejection patterns, offline."""

import runpy
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_focus_independent_evidence import CONDITIONS, prepared, trial

from sage_vllm_daily.agents.pr_policy import PR_PERFORMANCE_POLICY
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts import paper_screening as papers
from sage_vllm_daily.daily_report import production
from sage_vllm_daily.operators.search import editorial, focus, planning, shortlist
from sage_vllm_daily.operators.search.focus_evidence import compile_decision
from sage_vllm_daily.retrieval.candidate_ledger import CandidateEntry
from sage_vllm_daily.retrieval.contracts import (
    GitHubSource,
    ScreeningReceipt,
    ShortlistDecision,
    Window,
)


def paper(title, abstract):
    return {
        "title": title,
        "version": "v1",
        "sources": {"a": abstract},
        "source_order": ["a"],
        "source_kinds": {"a": "abstract"},
        "substantive_sources": False,
        "omitted_source_ids": [],
    }


@pytest.mark.parametrize(
    "title",
    [
        "Automatic speech recognition with a speech model",
        "Watermark verification for LLM outputs",
        "Prompt safety for vision-language models",
        "Desktop agents for GUI automation",
        "Agent workflow orchestration across devices",
        "Carbon accounting of agent tasks",
        "Laptop power routing for language models",
        "Fixed-weight custom circuits for LLMs",
        "Length generalization in looped transformers",
        "Backward gradients for model training",
        "Financial fraud detection with transformers",
        "Medical imaging for clinical prediction",
        "Video diffusion generation",
        "Vision-language-action robotic control",
        "Zero-knowledge language model certification",
    ],
)
def test_off_topic_papers_do_not_reach_the_model_even_when_vllm_is_a_tool(title):
    candidate = paper(title, "We evaluate the application with vLLM and report inference latency.")
    decision = papers.domain_exclusion("arxiv:2612.99999@v1", candidate)
    # Older topic families conservatively defer conflicts to model Gate 0.
    if any(
        term in title
        for term in ("Financial", "Medical", "Video", "Vision-language-action", "Zero-knowledge")
    ):
        assert papers.domain_assessment(candidate)["domain_relevant"] is not True
    else:
        assert decision is not None and decision["status"] == "exclude"
        assert decision["citations"][0]["quote"] == candidate["sources"]["a"]


@pytest.mark.parametrize(
    "mechanism",
    [
        "KV cache compression",
        "speculative decoding",
        "inference quantization",
        "prefill scheduling",
        "attention kernel fusion",
        "expert parallelism",
        "distributed serving",
        "visual token compression",
    ],
)
def test_core_papers_survive_the_domain_prefilter_but_abstract_is_not_a_keep(mechanism):
    candidate = paper(f"LLM {mechanism}", f"We optimize {mechanism} for LLM inference.")
    assert papers.domain_exclusion("paper", candidate) is None
    assert papers.domain_assessment(candidate)["domain_relevant"] is True


def test_topic_conflict_with_a_concrete_inference_mechanism_requires_gate_zero():
    candidate = paper(
        "Watermark-aware LLM serving", "We introduce KV cache compression for LLM inference."
    )
    assert papers.domain_assessment(candidate)["domain_relevant"] is None
    assert papers.domain_exclusion("paper", candidate) is None


@pytest.mark.parametrize(
    "title,abstract",
    [
        (
            "Accelerating LLM Speech Synthesis on GPUs",
            "We optimize the autoregressive LLM serving runtime using CUDA kernel fusion and eliminating host-device synchronization; latency is reduced without changing model quality.",
        ),
        (
            "Efficient LLM Serving for Desktop Agents",
            "Our serving engine removes redundant host-device copies and fuses GPU kernels for multimodal VLM inference. This is an inference runtime optimization, not a change in the agent workflow.",
        ),
        (
            "Carbon Footprint Reduction for Large Language Model Inference",
            "We present compiler optimizations for LLM serving that eliminate redundant GPU memory transfers and fuse CUDA kernels, reducing inference latency and energy consumption.",
        ),
    ],
)
def test_execution_mechanisms_with_application_titles_reach_gate_zero(tmp_path, title, abstract):
    from sage_vllm_daily.operators.search.paper_high_value import screen_one_candidate

    candidate = paper(title, abstract)
    candidate["source_sha256"] = papers.source_digest(
        candidate["sources"], candidate["source_order"]
    )
    assert papers.domain_assessment(candidate)["domain_relevant"] is None
    assert papers.domain_exclusion("paper", candidate) is None
    decision = screen_one_candidate(
        "paper", candidate, fingerprint="a" * 64, directory=tmp_path, config=None, history={}
    )
    assert decision["status"] == "pending" and decision["domain_relevant"] is None


@pytest.mark.parametrize(
    "title",
    [
        "Watermark verification for LLM outputs",
        "Backward gradients for LLM training",
        "Desktop agents for GUI automation",
        "Automatic speech recognition",
    ],
)
def test_gpu_words_in_application_or_training_experiments_are_not_a_runtime_contribution(title):
    candidate = paper(
        title, "We use vLLM for evaluation and GPU kernels in the experimental setup."
    )
    assert papers.domain_exclusion("paper", candidate)["status"] == "exclude"


def test_old_paper_policy_remains_replayable_but_cannot_authorize_a_new_cache():
    candidate = paper(
        "Watermark verification for LLM outputs", "We evaluate inference latency with vLLM."
    )
    assert papers.domain_assessment(candidate)["domain_relevant"] is False
    assert (
        papers.domain_assessment(candidate, policy_sha256=papers.V4_POLICY_SHA256)[
            "domain_relevant"
        ]
        is True
    )
    assert papers.candidate_fingerprint("p", candidate, "h", "m") != papers.candidate_fingerprint(
        "p", candidate, "h", "m", policy_sha256=papers.V4_POLICY_SHA256
    )


@pytest.mark.parametrize(
    "before,after",
    [
        (
            "Engine startup crashed with a new configuration.",
            "Engine startup now completes with that configuration.",
        ),
        (
            "The image request hung during input parsing.",
            "The image request now completes after parsing.",
        ),
        ("A new topology failed to load the model.", "A new topology now loads the model."),
        ("The API rejected a tool-call request.", "The API now accepts a tool-call request."),
    ],
)
def test_fixing_correctness_or_compatibility_alone_is_not_performance(before, after):
    _, candidate, sources = prepared([("e1", f"{CONDITIONS}\n{before}\n{after}")])
    route, _, audit = compile_decision(
        {"id": "p1", "mechanism": None, "trial": trial("workload_recovery", "e1", before, after)},
        candidate,
        sources,
        focus.check_reason,
    )
    assert route == "reserve" and audit["trial"]["status"] == "limited"


@pytest.mark.parametrize(
    "old,new,path",
    [
        (
            "Every decode step reads a GPU scalar back to the CPU.",
            "Keep the scalar on device and remove the host synchronization.",
            "compute",
        ),
        (
            "Each LoRA request scans all active requests.",
            "Index active requests to eliminate repeated scanning.",
            "scheduling",
        ),
        (
            "Each restart copies all processed weights again.",
            "Attach the processed shared weights without copying again.",
            "startup",
        ),
        (
            "Each layer launches a separate quantization kernel.",
            "Fuse quantization into the consumer to remove an extra kernel launch.",
            "compute",
        ),
    ],
)
def test_mixed_fixes_keep_a_real_performance_mechanism_without_benchmark(old, new, path):
    _, candidate, sources = prepared([("e1", f"{old}\n{new}")])
    route, item, _ = compile_decision(
        {
            "id": "p1",
            "mechanism": {
                "path": path,
                "reason": "在原有推理路径省去重复工作，未报告服务跑分。",
                "old_work": {"id": "e1", "quote": old},
                "changed_path": {"id": "e1", "quote": new},
            },
            "trial": None,
        },
        candidate,
        sources,
        focus.check_reason,
    )
    assert route == "focus" and item["category"] == "resource"


@pytest.mark.parametrize("outcome", ["judged", "failed", "budget_stopped"])
def test_uncertain_prs_are_audited_without_shortlist_or_analysis_calls(
    tmp_path, monkeypatch, outcome
):
    rid = "github:pull:vllm-project/vllm:1"
    row = {
        "record_id": rid,
        "title": "Incomplete change",
        **editorial.make_segments(
            "Partial material about a possible optimization.",
            "vllm-project/vllm",
            2000,
            source_complete=True,
        ),
    }
    receipt = ScreeningReceipt(
        record_id=rid,
        verdict="uncertain",
        reason="具体性能机制待核",
        gap="缺少实际 diff",
        outcome=outcome,
        input_sha256="a" * 64,
        policy_version="editorial-v2",
    )

    def no_model(self, rows, *args, **kwargs):
        assert not list(rows), "uncertain evidence must not trigger a paid shortlist call"
        return {}

    monkeypatch.setattr(editorial.CompactScreen, "run", no_model)
    receipts, audit = shortlist.apply_shortlist(
        [receipt],
        [row],
        {},
        ModelConfig("https://model.invalid", "test"),
        tmp_path,
    )
    assert receipts[0].shortlist.status == "reserve" and receipts[0].excludes
    assert receipts[0].shortlist.outcome == "failed" and receipts[0].screening_pending
    assert receipts[0].verdict == "uncertain" and receipts[0].gap == "缺少实际 diff"
    assert audit["decisions"][rid]["status"] == "reserve"

    # Exercise the actual inventory -> native outcome -> standalone controller gate,
    # rather than claiming a fetch exclusion is a verified editorial exclusion.
    entry = CandidateEntry(
        record_id=rid,
        repository="vllm-project/vllm",
        number=1,
        url="https://github.com/vllm-project/vllm/pull/1",
        index_date="in",
        detail_date="in",
        detail_merged_at="2026-12-19T02:00:00Z",
        date_state="confirmed_in",
        disposition="screened_out",
        policy="excluded",
        screening="uncertain",
    )
    source = GitHubSource(
        repositories=["vllm-project/vllm"],
        discovery_scope="merged",
        candidate_policy="selected-v1",
        selected_records=[],
        screening_receipts=receipts,
    )
    monkeypatch.setattr(production, "audit_inventory", lambda *a: SimpleNamespace(entries=[entry]))
    candidates = production.merged_pr_inventory(
        SimpleNamespace(request=SimpleNamespace(sources=[source])),
        tmp_path,
        SimpleNamespace(events=[]),
    )
    assert candidates[0].exclusion_reason is None and candidates[0].source_issue
    outcomes = production._pr_outcomes(
        candidates,
        [],
        SimpleNamespace(pending_entries=[]),
        [],
        [],
        None,
    )
    assert outcomes[0].status == "pending"
    ready_papers = [{"item_id": f"arxiv:2612.{i:05}@v1"} for i in range(6)]
    manifest = {
        "candidate_coverage": {"total": 1, "included": 0, "pending": 1, "excluded": 0},
        "pending_cards": 1,
        "publication_ready": False,
        "review_status": "needs_review",
        "automation_readiness": {"decided": 6, "total": 7},
        "publication_decision": {
            "ready_items": ready_papers,
            "expert_required_items": [{"item_id": rid}],
        },
        "review_checklist": [
            {"card_id": rid, "status": "needs_review", "reason": outcomes[0].reason}
        ],
    }
    collection = {
        "status": "complete",
        "failures": [],
        "records": [],
        "raw_responses": [],
        "request": {
            "window": Window.for_day(date(2026, 12, 19)).model_dump(mode="json"),
            "sources": [source.model_dump(mode="json")],
        },
    }
    ledger = {
        "discovery_complete": True,
        "budget_truncated": False,
        "unreadable_responses": [],
        "entries": [entry.model_dump(mode="json")],
    }
    gate = runpy.run_path(str(Path(__file__).parents[1] / "deploy/daily-report/coverage_gate.py"))
    result = gate["validate_candidate_coverage"](
        manifest,
        [],
        [row.model_dump(mode="json") for row in outcomes],
        collection,
        ledger,
        audit,
    )
    assert result["coverage"] == manifest["candidate_coverage"]
    assert result["excluded_ids"] == [] and result["exclusion_bases"] == {}
    with pytest.raises(ValueError, match="retained ledger differ"):
        gate["validate_candidate_coverage"](
            manifest,
            [rid],
            [row.model_dump(mode="json") for row in outcomes],
            collection,
            ledger,
            audit,
        )
    saved_shortlist = collection["request"]["sources"][0]["screening_receipts"][0]["shortlist"]
    saved_shortlist["outcome"] = audit["decisions"][rid]["outcome"] = "judged"
    with pytest.raises(ValueError, match="unresolved screening receipt"):
        gate["validate_candidate_coverage"](
            manifest,
            [],
            [row.model_dump(mode="json") for row in outcomes],
            collection,
            ledger,
            audit,
        )
    saved_shortlist["outcome"] = audit["decisions"][rid]["outcome"] = "failed"
    manifest["review_checklist"] = []
    with pytest.raises(ValueError, match="reviewable draft|review checklist"):
        gate["validate_candidate_coverage"](
            manifest,
            [],
            [row.model_dump(mode="json") for row in outcomes],
            collection,
            ledger,
            audit,
        )


def test_strict_scope_reaches_all_pr_prompt_variants_and_their_cache_identity():
    assert PR_PERFORMANCE_POLICY in planning.SCREEN_PROMPT
    for policy in editorial.EDITORIAL_POLICIES:
        assert PR_PERFORMANCE_POLICY in editorial.relevance_prompt(policy)
    for policy in (None, focus.SCOPE_HINT_POLICY, focus.SPLIT_EVIDENCE_POLICY):
        assert PR_PERFORMANCE_POLICY in focus._prompt({"evidence_scope_policy": policy})


def test_compact_archive_recheck_does_not_reuse_a_permissive_prompt_cache(tmp_path, monkeypatch):
    row = {
        "record_id": "github:pull:vllm-project/vllm:1",
        "title": "Synthetic change",
        **editorial.make_segments(
            "Remove repeated device synchronization.",
            "vllm-project/vllm",
            2000,
            source_complete=True,
        ),
    }
    model = editorial.CompactScreen(
        ModelConfig("https://model.invalid", "test"), tmp_path, editorial.POLICY_V2
    )
    old_prompt, phase = "Legacy archive recovery scope", "shortlist-reportability"
    key = editorial.digest(
        [model.policy, phase, old_prompt, model.inference, row["record_id"], editorial._wire(row)]
    )
    (tmp_path / f"{phase}-item-{key}.json").write_text('{"status":"selected"}', encoding="utf-8")
    calls = []

    def call(batch, phase, prompt):
        calls.append(prompt)
        assert PR_PERFORMANCE_POLICY in prompt
        return {row["record_id"]: {"status": "reserve"}}

    monkeypatch.setattr(model, "_call", call)
    result = model.run([row], phase, rules=(old_prompt, lambda row, raw: raw))
    assert result[row["record_id"]]["status"] == "reserve" and len(calls) == 1
    assert model.cache_hits == 0


def test_all_qualifying_prs_survive_across_focus_batches_without_a_quota(tmp_path, monkeypatch):
    rows, decisions = [], {}
    for index in range(65):
        rid = f"github:pull:vllm-project/vllm:{index + 1}"
        row = {
            "record_id": rid,
            "title": "Synthetic independent optimization",
            **editorial.make_segments(
                "Remove repeated device synchronization.",
                "vllm-project/vllm",
                2000,
                source_complete=True,
            ),
        }
        rows.append(row)
        decisions[rid] = ShortlistDecision(
            status="selected",
            reason="消除推理路径的重复同步。",
            input_sha256="b" * 64,
            citations=[editorial._citation(row, row["segments"][0]["id"])],
        )

    def ask(config, payload, correction, calls):
        return focus.FocusReply(
            focus=[
                focus.Lead(
                    id=row["id"],
                    category="resource",
                    reason="消除推理路径的重复同步。",
                    evidence=["e1"],
                )
                for row in payload["candidates"]
            ],
            reserve=[],
        )

    monkeypatch.setattr(focus, "_ask", ask)
    result, _ = focus.focus_shortlist(
        rows, decisions, ModelConfig("https://model.invalid", "test"), tmp_path
    )
    assert len(result) == 65 and all(row.status == "selected" for row in result.values())
