"""December 8 regressions, offline only; source abstracts are preserved verbatim."""

import json
from pathlib import Path

import pytest
import test_reader_publication as publication_fixtures
from test_production_daily_report import DAY

from sage_vllm_daily.contracts import paper_screening as contract
from sage_vllm_daily.operators.search import paper_high_value as operator
from sage_vllm_daily.orchestration.daily_report import run_daily_report

card = publication_fixtures.card
pipeline = publication_fixtures.pipeline

SAMPLES = json.loads(
    (Path(__file__).parent / "fixtures/paper-domain-20261208.json").read_text(encoding="utf8")
)


def candidate(sample):
    return {
        "title": sample["title"],
        "version": "v1",
        "sources": {"abstract": sample["abstract"]},
        "source_order": ["abstract"],
        "source_kinds": {"abstract": "abstract"},
        "substantive_sources": False,
        "omitted_source_ids": [],
        "source_sha256": "b" * 64,
    }


@pytest.mark.parametrize("sample", SAMPLES, ids=lambda s: s["arxiv_id"])
def test_real_domain_examples(sample):
    result = contract.domain_assessment(candidate(sample))
    assert result["domain_relevant"] is sample["domain_relevant"]


@pytest.mark.parametrize(
    "title,abstract",
    [
        (
            "Energy-efficient LLM inference for robotic agents",
            "We introduce a KV cache compression kernel for large language model inference.",
        ),
        ("Low-latency KV cache serving for clinical LLM deployment", "A deployment study."),
        ("Speculative decoding kernel for electric-grid LLM copilots", "A deployment study."),
        (
            "Efficient deployment for robotic agents",
            "We introduce MoE offloading for VLM serving.",
        ),
        ("Clinical VLM deployment", "We introduce quantization kernels."),
    ],
)
def test_domain_conflict_requires_review(tmp_path, monkeypatch, title, abstract):
    c = candidate({"title": title, "abstract": abstract})
    assert contract.domain_assessment(c)["domain_relevant"] is None
    assert contract.domain_exclusion("paper", c) is None
    row = operator.screen_one_candidate(
        "paper", c, fingerprint="a" * 64, directory=tmp_path, config=None, history={}
    )
    assert row["status"] == "pending" and row["domain_relevant"] is None
    contract._validate_journal(row["attempt_journal_refs"][0], "a" * 64, None, candidate=c)

    def review(*args, **kwargs):
        raise RuntimeError("model_gate_reached")

    monkeypatch.setattr(operator, "_judge", review)
    c["substantive_sources"] = True
    with pytest.raises(RuntimeError, match="model_gate_reached"):
        operator.screen_one_candidate(
            "paper",
            c,
            fingerprint="b" * 64,
            directory=tmp_path / "fulltext",
            config=None,
            history={},
        )


@pytest.mark.parametrize(
    "title,abstract",
    [
        ("Robotic motion control", "Our kernel accelerates physical control on a GPU."),
        ("Clinical LLM evaluation", "We evaluate inference latency, memory and compute."),
        ("Electric power forecasting", "A Transformer improves forecasting accuracy."),
    ],
)
def test_domain_exclusion_requires_both_target_and_system_mechanism(title, abstract):
    c = candidate({"title": title, "abstract": abstract})
    assert contract.domain_assessment(c)["domain_relevant"] is False


@pytest.mark.parametrize(
    "sample", [s for s in SAMPLES if not s["domain_relevant"]], ids=lambda s: s["arxiv_id"]
)
def test_abstract_only_irrelevant_is_excluded_without_model(tmp_path, monkeypatch, sample):
    monkeypatch.setattr(operator, "_judge", lambda *a, **k: pytest.fail("model must not run"))
    c = candidate(sample)
    row = operator.screen_one_candidate(
        "arxiv:" + sample["arxiv_id"] + "@v1",
        c,
        fingerprint="a" * 64,
        directory=tmp_path,
        config=None,
        history={},
    )
    assert row["status"] == "exclude" and row["domain_relevant"] is False
    assert row["usage"]["attempt"]["requests"] == 0
    contract._validate_journal(row["attempt_journal_refs"][0], "a" * 64, None, candidate=c)


@pytest.mark.parametrize(
    "sample", [s for s in SAMPLES if s["arxiv_id"] in {"2612.08874", "2612.11346"}]
)
def test_relevant_abstract_only_stays_pending(tmp_path, sample):
    c = candidate(sample)
    row = operator.screen_one_candidate(
        "paper", c, fingerprint="a" * 64, directory=tmp_path, config=None, history={}
    )
    assert row["status"] == "pending" and row["domain_relevant"] is True
    assert "摘要" in row["boundary"]


@pytest.mark.parametrize("decided,expected", [(99, True), (80, False), (0, False), (108, True)])
def test_completion_ratio(decided, expected):
    audit = {"eligible_card_ids": list(range(108)), "pending_card_ids": list(range(108 - decided))}
    assert contract.selection_readiness(audit)["can_continue"] is expected


@pytest.mark.parametrize("value", [0, -1, 1.1, "nan", "inf", "garbage", True])
def test_invalid_threshold_rejected(value):
    with pytest.raises(ValueError):
        contract.completion_readiness(99, 108, minimum=value)


@pytest.mark.parametrize(
    "old_policy",
    [
        contract.LEGACY_KEEP_POLICY_SHA256,
        contract.PRE_DOMAIN_POLICY_SHA256,
        contract.PRE_CONFLICT_POLICY_SHA256,
        contract.V3_POLICY_SHA256,
    ],
)
def test_policy_invalidates_old_keep(tmp_path, old_policy):
    assert (
        contract.POLICY_SHA256 != "0de7542741888d956a5f508b47fabf0cb2c8295718f33faa1b5040bb317227b6"
    )
    c = candidate(SAMPLES[0])
    old = contract.candidate_fingerprint("paper", c, "history", "model", policy_sha256=old_policy)
    directory = tmp_path / old
    directory.mkdir()
    (directory / "final.json").write_text(
        json.dumps({"fingerprint": old, "decision": {"status": "keep"}}), encoding="utf-8"
    )
    fp, _, policy = operator._cache_location(tmp_path, "paper", c, "history", "model")
    assert fp != old and policy == contract.POLICY_SHA256


def test_old_reply_without_domain_fields_is_readable():
    c = candidate(SAMPLES[0])
    reply = {
        "status": "pending",
        "impact": "unclear",
        "support": "partial",
        "novelty": "unclear",
        "reason": "旧记录待核",
        "mechanism": "缺全文",
        "boundary": "仅摘要",
        "citations": [],
    }
    row = contract.decision_from_reply(
        json.dumps(reply), "paper", c, policy_sha256=contract.PRE_DOMAIN_POLICY_SHA256
    )
    assert row["status"] == "pending" and "domain_relevant" not in row


def test_minimum_is_configurable_and_forwarded_to_worker(monkeypatch):
    from test_daily_report_deployment import scheduler

    monkeypatch.setenv("SAGE_DAILY_MIN_COMPLETION_RATIO", "0.95")
    assert not contract.completion_readiness(99, 108)["can_continue"]
    assert scheduler.generator_environment({})["SAGE_DAILY_MIN_COMPLETION_RATIO"] == "0.95"


def test_nine_screen_pending_reach_real_manifest_and_exports(pipeline, tmp_path, monkeypatch):
    source, archive, _, generator = pipeline(20)
    pending_ids = [f"arxiv:2612.{index:05}@v1" for index in range(9)]
    audit = {
        "policy_sha256": contract.POLICY_SHA256,
        "mode": "normal",
        "status": "pending",
        "eligible_card_ids": pending_ids + [f"excluded-{index}" for index in range(99)],
        "selected_card_ids": [],
        "excluded_card_ids": [f"excluded-{index}" for index in range(99)],
        "pending_card_ids": pending_ids,
        "decisions": [
            {"card_id": cid, "status": "pending", "reason": "仅摘要待核", "boundary": "未读取全文"}
            for cid in pending_ids
        ],
    }
    selection = tmp_path / "mock-contract-selection.json"
    selection.write_text(json.dumps(audit), encoding="utf8")
    # Only the validated contract response is mocked here; the independent native
    # selection engine and its journal sealing have separate offline regressions.
    monkeypatch.setattr(contract, "validate_selection", lambda *a, **k: audit)
    output = run_daily_report(
        source,
        tmp_path / "screen-pending-export",
        generator(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
        paper_selection_checkpoint=selection,
    )
    manifest = json.loads((output / "manifest.json").read_bytes())
    report = json.loads((output / "report.json").read_bytes())
    assert manifest["paper_selection"]["pending"] == manifest["paper_screen_pending"] == 9
    assert manifest["pending_cards"] == 9 and manifest["status"] == "complete_with_pending"
    assert len(manifest["review_checklist"]) == 9
    assert all(cid not in (report["coverage_notice"] or "") for cid in pending_ids)
    assert "部分条目仍待复核。" in "".join(report["reader_notes"])
    checklist = json.loads((output / "review-checklist.json").read_bytes())
    assert set(pending_ids) <= {row["card_id"] for row in checklist}
    assert (
        json.loads((output / "paper-selection.json").read_bytes())["pending_card_ids"]
        == pending_ids
    )
    assert all(
        (output / name).is_file()
        for name in ("report.md", "report.docx", "flow.png", "manifest.json", "report.json")
    )


def test_summary_triage_avoids_fulltext_acquisition(tmp_path, monkeypatch):
    from sage_vllm_daily.operators.search import _paper_screen_sources as sources

    sample = next(s for s in SAMPLES if s["arxiv_id"] == "2612.09139")
    event = {
        "arxiv_id": sample["arxiv_id"],
        "version": "v1",
        "title": sample["title"],
        "url": "https://arxiv.org/abs/2612.09139v1",
        "subject_id": "arxiv:2612.09139@v1",
    }
    archive = {
        "bundle": {
            "materials": [
                {
                    "record_id": "arxiv:2612.09139",
                    "kind": "paper_abstract",
                    "object_id": "abstract:v1",
                    "material_id": "abstract",
                    "locator": event["url"],
                    "content": sample["abstract"],
                }
            ]
        }
    }
    monkeypatch.setattr(
        sources, "_lookup", lambda *a: pytest.fail("off-domain must not acquire fulltext")
    )
    results, _ = sources.candidates(
        [event], mode="normal", archive=archive, directory=tmp_path, state_root=tmp_path
    )
    assert results[event["subject_id"]]["substantive_sources"] is False


@pytest.mark.parametrize("decided,expected", [(99, True), (80, False)])
def test_map_gate_continues_into_analysis_with_pending(
    tmp_path, monkeypatch, snapshot, decided, expected
):
    from sage_vllm_daily.contracts.stages import PreparedInput

    day = snapshot.events[0].occurred_at.date()
    prepared = PreparedInput(
        snapshot=snapshot, events=[e for e in snapshot.events if e.occurred_at.date() == day]
    )
    path = tmp_path / "selection.json"
    audit = {
        "status": "pending",
        "eligible_card_ids": list(range(108)),
        "selected_card_ids": [],
        "pending_card_ids": list(range(108 - decided)),
    }
    path.write_text(json.dumps(audit), encoding="utf8")
    monkeypatch.setattr(operator, "_screen", lambda *a, **k: path)
    screen = operator.PaperHighValueScreen(
        None, day=day, collection_path=tmp_path, output_dir=tmp_path
    )
    batch = prepared.apply_to()
    if expected:
        result = screen.execute(batch)
        assert result["_paper_screen_selection"]["path"] == str(path)
        assert len(result["subjects"]) == len(prepared.subjects)
    else:
        with pytest.raises(operator.PaperScreenPending):
            screen.execute(batch)


@pytest.mark.parametrize("pending", [2, 3, 4])
def test_real_export_retains_warnings_and_review_contract(pipeline, tmp_path, pending):
    source, archive, cards, generator = pipeline(20)
    flagged = {c.card_id for c in cards[-pending:]}

    class ReviewWarnings(generator):
        def audit_reader_entry(self, card_id, fields, sources):
            final, native = super().audit_reader_entry(card_id, fields, sources)
            if card_id in flagged:
                native["status"] = "needs_revision"
                native["fields"]["effects_and_limits"].update(
                    ok=False, diagnostic_code="condition_missing", note="前提条件待审"
                )
            return final, native

    output = tmp_path / "exports"
    kwargs = dict(day=DAY, source_collection_path=archive, direct_reader_writing=True)
    run_daily_report(source, output, ReviewWarnings(), **kwargs)
    assert all(
        (output / name).is_file()
        for name in ("report.md", "report.docx", "flow.png", "manifest.json", "report.json")
    )
    manifest = json.loads((output / "manifest.json").read_bytes())
    report = json.loads((output / "report.json").read_bytes())
    assert manifest["status"] == "complete_with_pending"
    assert manifest["review_status"] == "needs_review" and manifest["publication_ready"] is False
    assert {r["card_id"] for r in manifest["review_checklist"]} >= flagged
    assert flagged <= report["numbers"].keys()
    assert manifest["completion_ratio"] == 1
    from sage_vllm_daily.daily_report.render import escape

    markdown = (output / "report.md").read_text(encoding="utf8")
    assert all(escape(cid) not in markdown for cid in flagged)
    assert "部分条目仍待复核。" in markdown and "需要人工核查。" in markdown
    checklist = json.loads((output / "review-checklist.json").read_bytes())
    assert flagged <= {row["card_id"] for row in checklist}
    receipts = json.loads((output / "reader-delivery.json").read_bytes())
    assert all(receipts[cid]["receipt"]["status"] != "verified" for cid in flagged)
    from test_daily_report_deployment import scheduler

    assert scheduler.paper_selection_ready(
        {"eligible_card_ids": list(range(108)), "pending_card_ids": list(range(9))}
    )
    import runpy

    gate = runpy.run_path(str(Path(__file__).parents[1] / "deploy/daily-report/coverage_gate.py"))
    assert gate["reviewable_draft"](manifest)
