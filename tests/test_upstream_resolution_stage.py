"""Upstream-only reviews reuse verified prose and its exact native checks."""

import copy
import hashlib
import html
import json

import pytest
import test_reader_publication as publication_fixtures
from test_daily_hybrid_routing import FakeClient
from test_production_daily_report import DAY
from test_reader_publication import (
    FIELDS_VALUE,
    SOURCES,
    native_review,
    old_card,
    resolutions,
)

from sage_vllm_daily.agents.harness import LLMResponse, Trace
from sage_vllm_daily.daily_report.generation import ModelGenerator, ReplayGenerator
from sage_vllm_daily.daily_report.model_routing import HybridModelGenerator
from sage_vllm_daily.daily_report.publication import (
    decide_publication,
    map_diagnostic,
    receipt_from_native,
    upstream_history_hash,
)
from sage_vllm_daily.daily_report.reader import reader_source_hash
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report
from sage_vllm_daily.schemas import ReviewIssue, ReviewVerdict

card = publication_fixtures.card
pipeline = publication_fixtures.pipeline


def reply_for(card, fields=FIELDS_VALUE, sources=SOURCES):
    return {
        "source_hash": reader_source_hash(sources),
        "fields_hash": reader_source_hash(fields),
        "upstream_history_hash": upstream_history_hash(card),
        "upstream_resolutions": resolutions(card),
    }


class ResolutionClient(FakeClient):
    def __init__(self, reply):
        super().__init__()
        self.reply = reply
        self.budgets = []
        self.trace = Trace()

    def complete(self, role, messages, budget, **kwargs):
        self.calls.append({"role": role, "messages": copy.deepcopy(messages), **kwargs})
        self.budgets.append(budget)
        return LLMResponse({"role": "assistant", "content": json.dumps(self.reply)}, 0)


def generator(reply):
    flash, deep = ResolutionClient(reply), FakeClient(deep=True)
    return HybridModelGenerator(flash, deep), flash, deep


@pytest.mark.parametrize("reason", ["node_error: old INITIAL failed", "number_mismatch"])
def test_upstream_only_review_binds_history_and_reuses_valid_receipt_without_calls(reason):
    card = old_card(reason)
    native = native_review()
    before = copy.deepcopy(native)
    model, flash, deep = generator(reply_for(card))
    model._priority_ids = {"pr"}  # Even a priority PR must use Flash for this stage.
    resolved = model.resolve_upstream_alerts(
        "pr", native, FIELDS_VALUE, SOURCES, upstream_card=card
    )
    assert native == before
    assert {key: value for key, value in resolved.items() if key in before} == before
    decision = decide_publication(
        "pr",
        receipt_from_native(resolved, FIELDS_VALUE, SOURCES, upstream_card=card),
        FIELDS_VALUE,
        SOURCES,
        upstream_card=card,
    )
    assert decision.status == "ready"
    assert len(flash.calls) == 1 and flash.calls[0]["role"] == "review"
    assert flash.budgets[0].max_tokens == 65536 and flash.budgets[0].max_seconds <= 120
    assert flash.budgets[0].max_tool_calls == 0
    assert flash.calls[0]["retry_rate_limit"] is False
    assert not deep.calls and model._deep_calls == 0
    assert map_diagnostic("node_error").category == "runtime_budget"
    assert (
        model.resolve_upstream_alerts(
            "pr",
            resolved,
            FIELDS_VALUE,
            SOURCES,
            upstream_card=card,
        )
        == resolved
    )
    assert len(flash.calls) == 1


@pytest.mark.parametrize(
    "fault", ["source", "fields", "history", "missing", "unknown_id", "anchor", "conflict"]
)
def test_bad_or_unresolved_resolution_never_grants_publication(fault):
    card = old_card("number_mismatch")
    native, reply = native_review(), reply_for(card)
    if fault in {"source", "fields", "history"}:
        reply[
            {"source": "source_hash", "fields": "fields_hash", "history": "upstream_history_hash"}[
                fault
            ]
        ] = "0" * 64
    elif fault == "missing":
        reply["upstream_resolutions"] = []
    elif fault == "unknown_id":
        reply["upstream_resolutions"][0]["claim_check_ids"] = ["fact:999"]
    elif fault == "anchor":
        native["fields"]["problem"]["citations"][0]["start"] += 1
    else:
        reply["upstream_resolutions"][0]["status"] = "still_applicable"
    model, flash, deep = generator(reply)
    resolved = model.resolve_upstream_alerts(
        "pr", native, FIELDS_VALUE, SOURCES, upstream_card=card
    )
    assert decide_publication(
        "pr",
        receipt_from_native(resolved, FIELDS_VALUE, SOURCES, upstream_card=card),
        FIELDS_VALUE,
        SOURCES,
        upstream_card=card,
    ).status in {"expert_required", "blocked"}
    assert not deep.calls and len(flash.calls) <= 1


@pytest.mark.parametrize(
    "fault",
    [
        "stale_history",
        "malformed",
        "missing_alert",
        "unknown_check",
        "unresolved",
        "still_applicable",
        "failed",
    ],
)
def test_stale_resolution_is_refreshed_without_rewriting_body(fault):
    card = old_card("node_error")
    native = native_review()
    native.update(
        upstream_history_hash=upstream_history_hash(card), upstream_resolutions=resolutions(card)
    )
    if fault == "stale_history":
        native["upstream_history_hash"] = "0" * 64
    elif fault == "malformed":
        native["upstream_resolutions"] = [{"unexpected": True}]
    elif fault == "missing_alert":
        native["upstream_resolutions"] = []
    elif fault in {"unresolved", "still_applicable"}:
        native["upstream_resolutions"][0]["status"] = fault
    elif fault == "failed":
        native.pop("upstream_resolutions")
        native.pop("upstream_history_hash")
        native["upstream_resolution_failure"] = "reader_upstream_resolution_failed"
    else:
        native["upstream_resolutions"][0]["claim_check_ids"] = ["unknown"]
    before = copy.deepcopy(native)
    model, flash, _ = generator(reply_for(card))
    refreshed = model.resolve_upstream_alerts(
        "pr", native, FIELDS_VALUE, SOURCES, upstream_card=card
    )
    assert native == before and len(flash.calls) == 1
    assert {key: refreshed[key] for key in native_review()} == native_review()
    assert (
        decide_publication(
            "pr",
            receipt_from_native(refreshed, FIELDS_VALUE, SOURCES, upstream_card=card),
            FIELDS_VALUE,
            SOURCES,
            upstream_card=card,
        ).status
        == "ready"
    )


@pytest.mark.parametrize("status", ["unverified", "needs_revision"])
def test_unverified_body_never_enters_upstream_resolution(status):
    native = {**native_review(), "status": status}
    model, flash, deep = generator(reply_for(old_card()))
    assert (
        model.resolve_upstream_alerts("pr", native, FIELDS_VALUE, SOURCES, upstream_card=old_card())
        is native
    )
    assert not flash.calls and not deep.calls


def test_missing_model_client_keeps_all_upstream_alerts_unresolved():
    card = old_card("node_error")
    native = native_review()
    model = ModelGenerator(None)
    assert (
        model.resolve_upstream_alerts("pr", native, FIELDS_VALUE, SOURCES, upstream_card=card)
        is native
    )
    assert (
        decide_publication(
            "pr",
            receipt_from_native(native, FIELDS_VALUE, SOURCES, upstream_card=card),
            FIELDS_VALUE,
            SOURCES,
            upstream_card=card,
        ).status
        != "ready"
    )


@pytest.mark.parametrize("previous", ["missing", "unresolved", "still_applicable", "failed"])
def test_assemble_checkpoint_runs_only_upstream_review_and_then_reuses_it(
    pipeline, tmp_path, previous
):
    source, archive, cards, seed_type = pipeline(escalating=True)
    seed = run_daily_report(
        source,
        tmp_path / "seed",
        seed_type(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
        isolate_reader_failures=True,
    )
    deliveries = json.loads((seed / "reader-delivery.json").read_bytes())
    identity = cards[0].card_id
    native = deliveries[identity]["receipt"]
    if previous == "missing":
        native.pop("upstream_history_hash")
        native.pop("upstream_resolutions")
    elif previous == "failed":
        native.pop("upstream_resolutions")
        native.pop("upstream_history_hash")
        native["upstream_resolution_failure"] = "reader_upstream_resolution_failed"
    else:
        for row in native["upstream_resolutions"]:
            row["status"] = previous
    body = {key: value for key, value in native.items() if not key.startswith("upstream_")}
    (seed / "reader-delivery.json").write_text(json.dumps(deliveries), encoding="utf-8")
    sources = {r["source_id"]: SOURCES["body"] for r in native["fields"]["problem"]["citations"]}
    model, flash, deep = generator(reply_for(cards[0], deliveries[identity]["final"], sources))

    class CachedOnly(seed_type, HybridModelGenerator):
        def summarize_reader(self, entries):
            return self.summarize(entries)

        def write_reader_entry(self, *args, **kwargs):
            pytest.fail("verified prose must never be rewritten")

        def audit_reader_entry(self, *args, **kwargs):
            pytest.fail("verified prose must never be reviewed again")

    cached = CachedOnly.__new__(CachedOnly)
    cached.__dict__.update(model.__dict__)
    cached.payloads = []
    cached.reader_summary_review = seed_type.reader_summary_review
    # Avoid selector/overview requests: only the resolution uses real routing.
    cached.prepare = lambda originals: None
    output = run_daily_report(
        source,
        tmp_path / "resolved",
        cached,
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
        isolate_reader_failures=True,
        reader_checkpoint=seed,
    )
    saved = json.loads((output / "reader-delivery.json").read_bytes())[identity]
    assert saved["final"] == deliveries[identity]["final"]
    assert {key: saved["receipt"][key] for key in body} == body
    assert len(flash.calls) == 1 and not deep.calls
    assert json.loads((output / "publication-decisions.json").read_bytes())["status"] == "ready"
    run_daily_report(
        source,
        tmp_path / "reused",
        cached,
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
        isolate_reader_failures=True,
        reader_checkpoint=output,
    )
    assert len(flash.calls) == 1 and cached._deep_calls == 0
    frozen = json.loads((output / "responses.json").read_bytes())
    for record in frozen["reader_delivery"].values():
        record["receipt"].pop("upstream_resolutions")
        record["receipt"].pop("upstream_history_hash")
    frozen.pop("reader_receipts")
    offline = tmp_path / "offline-unresolved"
    # Withholding the sole displayed item also invalidates the frozen layout;
    # neither that error nor offline mode may manufacture an alert resolution.
    with pytest.raises(DailyReportFailed):
        run_daily_report(
            source,
            offline,
            ReplayGenerator(frozen),
            day=DAY,
            source_collection_path=archive,
            direct_reader_writing=True,
            isolate_reader_failures=True,
        )
    decision = json.loads((offline / "publication-decisions.json").read_bytes())
    assert not decision["ready_items"] and decision["expert_required_items"]
    assert len(flash.calls) == 1 and not deep.calls


@pytest.mark.parametrize(
    ("prompt_tokens", "completion_tokens", "ready"),
    [(29578, 4096, True), (61440, 4096, True), (61441, 4096, False)],
)
def test_upstream_review_total_token_guard(prompt_tokens, completion_tokens, ready):
    card = old_card("unanchored_repair")

    class TokenClient(ResolutionClient):
        def complete(self, role, messages, budget, **kwargs):
            response = super().complete(role, messages, budget, **kwargs)
            budget.add_tokens(prompt_tokens)
            budget.add_tokens(completion_tokens)
            return response

    flash, deep = TokenClient(reply_for(card)), FakeClient(deep=True)
    model = HybridModelGenerator(flash, deep)
    native = native_review()
    before = copy.deepcopy(native)
    resolved = model.resolve_upstream_alerts(
        "pr", native, FIELDS_VALUE, SOURCES, upstream_card=card
    )
    assert native == before
    assert {key: resolved[key] for key in before} == before
    decision = decide_publication(
        "pr",
        receipt_from_native(resolved, FIELDS_VALUE, SOURCES, upstream_card=card),
        FIELDS_VALUE,
        SOURCES,
        upstream_card=card,
    )
    assert (decision.status == "ready") is ready
    assert flash.budgets[0].max_tokens == 65536
    assert len(flash.calls) == 1 and not deep.calls and model._deep_calls == 0
    if not ready:
        assert resolved["upstream_resolution_failure"] == "reader_upstream_resolution_failed"


def test_all48_mixed_verified_bodies_reused_with_one_review_per_alerted_item(tmp_path, monkeypatch):
    from test_paper_failure_resume import DAY as MIXED_DAY
    from test_paper_failure_resume import Reader, fixture_run, write

    run = fixture_run(tmp_path, monkeypatch, count=24, prs=24, failed_count=0)

    class SeedReader(Reader):
        def write_reader_entry(self, card_id, sources):
            return self.draft_reader_entry(card_id, sources, evidence=self.plan)

        def audit_reader_entry(self, card_id, fields, sources, **kwargs):
            return super().audit_reader_entry(card_id, fields, sources, evidence=self.plan)

    seed = run_daily_report(
        run.path,
        tmp_path / "seed48",
        SeedReader(),
        day=MIXED_DAY,
        source_collection_path=run.archive,
        direct_reader_writing=True,
        paper_selection_checkpoint=run.selection,
        paper_selection_sha256=hashlib.sha256(run.selection.read_bytes()).hexdigest(),
    )
    before = {p.name: p.read_bytes() for p in seed.iterdir() if p.is_file()}
    old_delivery = json.loads(before["reader-delivery.json"])
    assert len(old_delivery) == 48
    for card in run.cards:
        card.round = 1
        card.final_status = card.review_status = "escalated"
        card.review_history = [
            ReviewVerdict(
                card_id=card.card_id,
                round=1,
                decision="escalate",
                escalate_reason="node_error: old execution failed",
                issues=[
                    ReviewIssue(
                        issue_id="old-number",
                        card_id=card.card_id,
                        field="performance",
                        claim="旧稿错误读数",
                        issue_type="number_mismatch",
                        target="research",
                        severity="major",
                        source="rule",
                    )
                ],
                claim_checks=[],
            )
        ]
    run.path.write_text(
        "".join(card.model_dump_json() + "\n" for card in run.cards), encoding="utf-8"
    )
    inventory = json.loads((run.root / "pr-inventory.json").read_bytes())
    inventory["cards_sha256"] = hashlib.sha256(run.path.read_bytes()).hexdigest()
    write(run.root / "pr-inventory.json", inventory)
    originals = {card.card_id: card for card in run.cards}

    class MultiClient(ResolutionClient):
        def complete(self, role, messages, budget, **kwargs):
            wire = html.unescape(messages[-1]["content"].split("\n", 1)[1].rsplit("\n", 1)[0])
            payload = json.loads(wire)
            identity = next(
                identity
                for identity, card in originals.items()
                if upstream_history_hash(card) == payload["upstream_history_hash"]
            )
            self.reply = reply_for(originals[identity], payload["fields"], payload["sources"])
            return super().complete(role, messages, budget, **kwargs)

    flash, deep = MultiClient(None), FakeClient(deep=True)

    class CachedReader(Reader, HybridModelGenerator):
        def __init__(self):
            HybridModelGenerator.__init__(self, flash, deep)
            Reader.__init__(self)

        def prepare(self, *args, **kwargs):
            pass

        def draft_reader_entry(self, *args, **kwargs):
            pytest.fail("48 verified drafts must be reused")

        def audit_reader_entry(self, *args, **kwargs):
            pytest.fail("48 verified body reviews must be reused")

        def audit_paper_relations(self, *args, **kwargs):
            pytest.fail("verified paper relations must be reused")

    model = CachedReader()
    result = run_daily_report(
        run.path,
        tmp_path / "resolved48",
        model,
        day=MIXED_DAY,
        source_collection_path=run.archive,
        direct_reader_writing=True,
        reader_checkpoint=seed,
        paper_selection_checkpoint=run.selection,
        paper_selection_sha256=hashlib.sha256(run.selection.read_bytes()).hexdigest(),
    )
    saved = json.loads((result / "reader-delivery.json").read_bytes())
    assert len(saved) == len(flash.calls) == 48 and not deep.calls and model._deep_calls == 0
    for identity, delivery in saved.items():
        previous = old_delivery[identity]
        assert delivery["final"] == previous["final"]
        assert {
            k: v for k, v in delivery["receipt"].items() if k in previous["receipt"]
        } == previous["receipt"]
    manifest = json.loads((result / "manifest.json").read_bytes())
    assert manifest["reader_reused_drafts"] == manifest["reader_reused_reviews"] == 48
    assert len(manifest["publication_decision"]["ready_items"]) == 48
    assert (result / "cards.jsonl").read_bytes() == run.path.read_bytes()
    assert before == {p.name: p.read_bytes() for p in seed.iterdir() if p.is_file()}
    run_daily_report(
        run.path,
        tmp_path / "reused48",
        model,
        day=MIXED_DAY,
        source_collection_path=run.archive,
        direct_reader_writing=True,
        reader_checkpoint=result,
        paper_selection_checkpoint=run.selection,
        paper_selection_sha256=hashlib.sha256(run.selection.read_bytes()).hexdigest(),
    )
    assert len(flash.calls) == 48 and not deep.calls
    frozen = json.loads((result / "responses.json").read_bytes())
    # Replay's existing response schema keeps selection binding in the separate
    # checkpoint argument, rather than accepting this assembly metadata key.
    frozen.pop("paper_selection_sha256")
    run_daily_report(
        run.path,
        tmp_path / "offline48",
        ReplayGenerator(frozen),
        day=MIXED_DAY,
        source_collection_path=run.archive,
        direct_reader_writing=True,
        paper_selection_checkpoint=run.selection,
        paper_selection_sha256=hashlib.sha256(run.selection.read_bytes()).hexdigest(),
    )
    assert len(flash.calls) == 48 and not deep.calls
