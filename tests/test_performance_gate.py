"""The performance gate in front of deep retrieval.

Four different claims live here, and they fail differently:

* the classifier's boundary — what counts as *changing* a performance mechanism, what
  counts as a declared non-runtime scope, what a template echo must not be allowed to
  decide, and what has to stay `uncertain`;
* the gold set — 23 real pull requests from both repositories, hand-labelled after
  reading their changed files, measured for false skips and false relevance;
* the collector's behaviour — a skipped candidate costs no request and no record budget,
  is recorded as a decision rather than a failure, and `off` reproduces the wide run;
* the replay harness itself — per-qualifier result sets and `Link` pagination, because a
  cost comparison over a server that returns everything to everyone measures nothing.
"""

import json
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest
from github_day import FrozenDay

from sage_vllm_daily.retrieval.contracts import Budget, GitHubSource, RetrievalRequest, Window
from sage_vllm_daily.retrieval.relevance import RULE_VERSION, classify, label_names

REPO = "vllm-project/vllm"
NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)
HERE = Path(__file__).parent / "fixtures" / "github"
FIXTURE = HERE / "candidates-20261103.json"
FIXTURE_ASCEND = HERE / "candidates-20261103-ascend.json"
GOLD = HERE / "gold-20261105.json"
ROOMY = Budget(max_requests=20000, max_pages=20000, max_records=5000)


@pytest.fixture(scope="module")
def frozen():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def frozen_ascend():
    """The same day in the other repository, so the rules are not tuned to one voice."""
    return json.loads(FIXTURE_ASCEND.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def gold():
    return json.loads(GOLD.read_text(encoding="utf-8"))


def item(title, body="", labels=(), number=1):
    return {"number": number, "title": title, "body": body, "labels": list(labels)}


# --- classifier boundary ----------------------------------------------------


@pytest.mark.parametrize(
    "candidate, verdict, reason_prefix",
    [
        # The author declares the type of change. In vLLM `[Perf]` is a type tag.
        (
            item("[Perf][Kernel] Skip custom-op dispatch for FlashInfer GEMMs"),
            "relevant",
            "performance-intent",
        ),
        (item("perf: cut decode overhead"), "relevant", "performance-intent"),
        (
            item("Gemma4 KV-projection optimization: drop redundant V projection"),
            "relevant",
            "performance-intent",
        ),
        # A mechanism named in the title, without any performance word. These are the
        # optimizations that a keyword filter for "perf" would miss.
        (item("[Kernel] Overlap shared experts with send/recv"), "relevant", "mechanism:kernel"),
        (
            item("[Core] Priority scheduling: preempt running requests for KV cache space"),
            "relevant",
            "mechanism:",
        ),
        (item("Use cumem allocator for the KV cache by default"), "relevant", "mechanism:memory"),
        (
            item("[Bugfix][Kernel] Fill K-padded output in silu_and_mul_nvfp4_quant"),
            "relevant",
            "mechanism:kernel",
        ),
        # Model intake mentions a mechanism because the model has one.
        (
            item("[Model] Add OmniASR (Meta Omnilingual ASR) model support"),
            "uncertain",
            "intake",
        ),
        (
            item("[Feature][Model] Support DeepSeek V4 on Ascend 310P attention path"),
            "uncertain",
            "intake",
        ),
        # A declared non-runtime scope decides, unless something claims a gain.
        (item("docs: add TurboQuant KV cache presets"), "irrelevant", "scope:docs"),
        (item("[Doc][KV Cache] Rewrite the layerwise feature guides"), "irrelevant", "scope:docs"),
        (
            item("[CI] Pin existing dependency hashes and enforce immutable references"),
            "irrelevant",
            "scope:ci",
        ),
        (
            item("[Test] Add parallel sampling tests for all output_kinds"),
            "irrelevant",
            "scope:tests",
        ),
        (item("[Docker] Rename build stages for clarity"), "irrelevant", "scope:docker"),
        # Scope and a performance claim contradict each other: keep, do not guess.
        (
            item(
                "[CI] Benchmark decode throughput", body="Nightly job; 12% faster than last week."
            ),
            "uncertain",
            "scope-conflict",
        ),
        # A peripheral subsystem with nothing performance-related said.
        (
            item("[Rust Frontend] Coerce replayed tool-call arguments that are not an object"),
            "irrelevant",
            "peripheral:",
        ),
        (item("[Frontend] use BAD_REQUEST for VLLMValidationError"), "irrelevant", "peripheral:"),
        # ... but a peripheral change that does talk about speed is kept.
        (
            item("[Frontend] Trim request parsing overhead", body="Removes a copy per request."),
            "uncertain",
            "peripheral:",
        ),
        # Nothing decides.
        (item("Patch 4"), "uncertain", "no-signal"),
        (
            item("[Bugfix] Honor override_generation_config for special tokens"),
            "uncertain",
            "no-signal",
        ),
        # A weak word in the body is not a performance change.
        (item("[Bugfix] Fix dispatch for pooled embedding models"), "uncertain", "weak:"),
    ],
)
def test_the_classifier_boundary(candidate, verdict, reason_prefix):
    result = classify(candidate)
    assert result.verdict == verdict
    assert result.reasons[0].startswith(reason_prefix), result.reasons


def test_a_documentation_label_never_decides_that_a_kernel_change_is_out_of_scope():
    """The regression that made the first version wrong.

    In this repository `documentation` is applied to kernel work as a catch-all, so
    trusting labels silently dropped real optimizations like this one.
    """
    candidate = item(
        "[Kernel] Enable Step5 SwiGLU in TRTLLM MoE", labels=["documentation", "ready"]
    )
    result = classify(candidate)
    assert result.verdict == "relevant"
    assert result.skip is False


def test_the_performance_label_is_a_hint_not_a_verdict():
    """vLLM applies `performance` by changed path, so a benchmark deletion has it too."""
    candidate = item("[Bugfix] Remove a dead benchmark script", labels=[{"name": "performance"}])
    assert classify(candidate).verdict != "relevant"


def test_labels_are_read_from_the_api_object_shape():
    """The search API returns objects; a fixture-shaped list of strings also works."""
    assert label_names({"labels": [{"name": "Performance"}]}) == {"performance"}
    assert label_names({"labels": ["Performance"]}) == {"performance"}
    assert label_names({"labels": [{"name": "performance"}, "bug"]}) == {"performance", "bug"}
    assert label_names({"labels": None}) == set()
    assert label_names({}) == set()
    # ... and a label never turns a documentation pull request into a performance one.
    assert classify({"title": "docs: x", "body": "", "labels": [{"name": "performance"}]}).skip


# --- template noise --------------------------------------------------------


ASCEND_TEMPLATE_BODY = """### What this PR does / why we need it?

### Does this PR introduce _any_ user-facing change?

### How was this patch tested?

---

### Checklist

#### Testing

- [ ] **Boundary / edge-case coverage**: I reviewed whether this change involves
  boundary conditions (e.g. empty input, single/zero element, min/max values).
- [ ] **Regression test**: If this PR fixes a bug, I added a regression test
  that would fail without the fix.
- [ ] **Performance impact**: If this PR touches a performance-sensitive path,
  I attached benchmark results and added performance regression tests.
"""

VLLM_TEMPLATE_BODY = """<!-- markdownlint-disable -->

## Overview

<!-- Summarize the change in 1-2 lines. Link relevant issues and PRs. -->

## Claims

<!-- State the accomplishments in a few concrete bullets: speedups, feature support. -->

---

<details>
<summary> Pull Request Checklist </summary>

- [ ] I used vLLM's `/pr-checklist` skill.
- [ ] **Design Fit:** Minimizes impact on core components.
</details>

**BEFORE SUBMITTING, PLEASE READ <https://docs.vllm.ai/en/latest/contributing>**
"""


def test_the_ascend_template_does_not_claim_performance():
    """`vllm-ascend` ships a literal "Performance impact" checklist item."""
    result = classify(item("[BugFix] Fix the accuracy issue in dsv4.1", body=ASCEND_TEMPLATE_BODY))
    assert result.verdict == "uncertain", result.reasons
    assert "benchmark" not in result.reasons[0]


def test_the_vllm_template_does_not_inject_a_claim():
    """The comment prompts and the `<details>` checklist are not the description."""
    result = classify(item("[Bugfix] Fix a config typo", body=VLLM_TEMPLATE_BODY))
    assert result.verdict == "uncertain"
    assert result.reasons[0] in {"no-signal", "weak:compile"}, result.reasons


def test_only_the_author_text_survives_cleaning():
    from sage_vllm_daily.retrieval.relevance import clean_body

    cleaned = clean_body(VLLM_TEMPLATE_BODY)
    assert "speedups" not in cleaned, "an HTML comment quoted the word"
    assert "Design Fit" not in cleaned, "an unchecked checklist item survived"
    assert "BEFORE SUBMITTING" not in cleaned

    cleaned_ascend = clean_body(ASCEND_TEMPLATE_BODY)
    assert "Performance impact" not in cleaned_ascend
    assert "Regression test" not in cleaned_ascend


def test_an_author_claim_survives_cleaning():
    body = ASCEND_TEMPLATE_BODY + "\nDecode latency drops by 18% on A3 at batch 64.\n"
    assert classify(item("[BugFix] Fix the accuracy issue", body=body)).verdict == "relevant"


def test_generic_words_in_the_body_do_not_make_a_change_relevant():
    """`regression`, `router`, `expert` appear in ordinary descriptions."""
    for body in (
        "Adds a regression test for the tokenizer.",
        "Moves the router config into the model class.",
        "Documents the expert parallelism layout.",
        "Clarifies the benchmark instructions.",
    ):
        result = classify(item("[Refactor] Reorganise config loading", body=body))
        assert result.verdict != "relevant", (body, result.reasons)


def test_a_mechanism_mentioned_in_the_body_is_kept_but_not_called_relevant():
    candidate = item(
        "[Bugfix] Fix merge error from #42647",
        body="Also renames the kernel argument; behaviour is unchanged apart from a typo.",
    )
    result = classify(candidate)
    assert result.verdict == "uncertain"
    assert result.skip is False


def test_a_declared_scope_beats_a_mechanism_in_the_prose():
    """`[Test]` over a body full of kernel words is still a test change."""
    candidate = item(
        "[Test][KV Offload] Update stale partial-tail scheduler expectations",
        body="Exercises the scheduler and kv cache paths through the kernel fixtures.",
    )
    assert classify(candidate).skip is True


def test_the_rule_version_is_recorded_with_the_decision():
    assert RULE_VERSION.startswith("relevance/")


# --- gold set --------------------------------------------------------------


def gold_metrics(cases):
    """Confusion matrix over hand labels; only the first two counts are errors."""
    false_skip = [c for c in cases if c["gold"].startswith("perf") and classify(c).skip]
    false_relevant = [
        c for c in cases if c["gold"] == "non_perf" and classify(c).verdict == "relevant"
    ]
    perf = [c for c in cases if c["gold"].startswith("perf")]
    found = [c for c in perf if classify(c).verdict == "relevant"]
    kept = [c for c in cases if c["gold"] == "non_perf" and not classify(c).skip]
    return {
        "false_skip": false_skip,
        "false_relevant": false_relevant,
        "recall": len(found) / len(perf),
        "precision": len(found) / max(1, len(found) + len(false_relevant)),
        "kept_non_perf": kept,
        "uncertain": [c for c in cases if classify(c).verdict == "uncertain"],
    }


def test_the_gold_set_has_no_false_skip(gold):
    """A performance pull request must never be skipped, whatever its title style."""
    metrics = gold_metrics(gold["cases"])
    assert not metrics["false_skip"], [c["number"] for c in metrics["false_skip"]]


def test_the_gold_set_has_no_false_relevance(gold):
    """`relevant` has to mean something: none of the non-performance cases may claim it."""
    metrics = gold_metrics(gold["cases"])
    assert not metrics["false_relevant"], [c["number"] for c in metrics["false_relevant"]]


def test_the_gold_set_recall_is_complete(gold):
    metrics = gold_metrics(gold["cases"])
    assert metrics["recall"] == 1.0, metrics


def test_the_gold_set_keeps_a_minority_of_non_performance_cases(gold):
    """Keeping some of them is the price of the rule; it must stay a minority.

    Every kept case is `uncertain` — the gate never calls one of them relevant — so the
    cost is measured requests, not a wrong claim in the report.
    """
    metrics = gold_metrics(gold["cases"])
    non_perf = [c for c in gold["cases"] if c["gold"] == "non_perf"]
    assert len(metrics["kept_non_perf"]) <= len(non_perf) / 2
    assert all(not c["gold"].startswith("perf") for c in metrics["uncertain"] if classify(c).skip)


@pytest.mark.parametrize(
    "repository, number, expected",
    [
        # Tool-parser regression test: a streaming-parser boundary fix, not a speedup.
        ("vllm-project/vllm", 45310, "irrelevant"),
        # Model support that mentions attention because the model has attention.
        ("vllm-project/vllm", 36864, "uncertain"),
        # Body is nothing but the vllm-ascend template, "Performance impact" included.
        ("vllm-project/vllm-ascend", 20729, "uncertain"),
        # A real optimization declared with the type tag.
        ("vllm-project/vllm-ascend", 15626, "relevant"),
        # An optimization with no performance word beyond "optimization" itself.
        ("vllm-project/vllm", 41944, "relevant"),
        # Communication strategy change: WIP title, no perf word, still must be kept.
        ("vllm-project/vllm-ascend", 14165, "relevant"),
        # Documentation that names a mechanism in its scope tag.
        ("vllm-project/vllm-ascend", 20719, "irrelevant"),
    ],
)
def test_gold_cases_the_review_asked_for(gold, repository, number, expected):
    case = next(c for c in gold["cases"] if c["repository"] == repository and c["number"] == number)
    assert classify(case).verdict == expected, classify(case).reasons


def test_the_gold_set_keeps_the_api_label_shape(gold):
    assert all(isinstance(case["labels"], list) for case in gold["cases"])
    assert any(isinstance(label, dict) for case in gold["cases"] for label in case["labels"])


# --- collector behaviour ---------------------------------------------------

TRIO = [
    {
        "number": 1,
        "title": "[Kernel] Fuse the attention epilogue",
        "body": "One launch.",
        "labels": ["documentation"],
    },
    {
        "number": 2,
        "title": "docs: document the KV cache flags",
        "body": "",
        "labels": ["documentation"],
    },
    {"number": 3, "title": "Patch 4", "body": "", "labels": []},
]


def collected(tmp_path, mode, *, payload=None, rows=None, budget=None, per_page=100):
    """Drive the real collector over archived bytes, per-qualifier and paginated.

    The byte counts are simulated: nothing leaves the machine.
    """
    from sage_vllm_daily.retrieval.github import collect_github

    if payload is None:
        payload = {
            "items": rows or TRIO,
            # These rows stand in for one candidate seen by every qualifier, which is what
            # the synthetic cases need; the frozen fixtures carry their own lists.
            "queries": {
                q: [r["number"] for r in (rows or TRIO)]
                for q in ("created", "merged", "closed", "updated")
            },
        }
    # The observation time is the fixture's own capture time. Using a later constant
    # would make events that happened in between "follow" the observation, and the
    # archive would fail for a reason that has nothing to do with the gate.
    captured = datetime.fromisoformat(
        payload.get("provenance", {})
        .get("fetched_at", "2026-11-05T00:00:00Z")
        .replace("Z", "+00:00")
    )
    day = FrozenDay(payload, per_page=per_page)
    request = RetrievalRequest(
        window=Window.for_day(date(2026, 11, 3)),
        sources=[GitHubSource(repositories=[REPO], performance_profile=mode)],
        budget=budget or Budget(),
    )
    with httpx.Client(transport=httpx.MockTransport(day)) as client:
        bundle = collect_github(
            request, tmp_path / mode, client=client, now=lambda: captured, sleep=lambda _: None
        )
    return bundle, day


def resolutions(bundle):
    return {discovery.record_id: discovery.resolution for discovery in bundle.discoveries}


def test_a_skipped_candidate_costs_its_detail_and_nothing_else(tmp_path):
    """The merge proof needs the detail, so a skip saves the fan-out, not the first request."""
    bundle, day = collected(tmp_path, "performance")

    assert bundle.status == "complete"
    assert not bundle.failures, [failure.code for failure in bundle.failures]
    assert len(bundle.records) == 2, "the documented-scope pull request is not recorded"
    assert bundle.statistics["unique_records"] == 2, "a skip reserves no record budget"
    assert resolutions(bundle)[f"github:pull:{REPO}:2"] == "skipped_by_profile"
    assert day.calls["pull"] == 3, "every candidate is detailed once, to read merged_at"
    assert day.calls["list"] == 2 * 5, "only the two kept candidates fan out"


def test_the_skip_is_a_decision_not_a_failure(tmp_path):
    bundle, _ = collected(tmp_path, "performance")
    assert all(failure.code != "fetch_failed" for failure in bundle.failures)
    assert any("Performance profile skipped 1 of 3" in note for note in bundle.coverage_limitations)
    assert any(RULE_VERSION in note for note in bundle.coverage_limitations), (
        "the archive must say which rule produced the decision"
    )


def test_the_default_profile_keeps_the_wide_collection(tmp_path):
    bundle, day = collected(tmp_path, "off")

    assert bundle.status == "complete"
    assert len(bundle.records) == 3, "off means every candidate is fetched"
    assert set(resolutions(bundle).values()) == {"supported_events_found"}
    assert day.calls["pull"] == 3
    assert not any("Performance profile" in note for note in bundle.coverage_limitations)


def test_an_uncertain_candidate_is_never_skipped(tmp_path):
    bundle, _ = collected(tmp_path, "performance")
    assert f"github:pull:{REPO}:3" in {record.record_id for record in bundle.records}


def test_a_gated_archive_replays_to_the_same_decisions(tmp_path):
    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

    bundle, _ = collected(tmp_path, "performance")
    # The blobs were recorded into the collector root, so that is the staging directory.
    saved = save_collection(bundle, tmp_path / "performance", tmp_path / "archive")
    replayed = replay_collection(saved)

    assert resolutions(replayed) == resolutions(bundle)
    assert [record.record_id for record in replayed.records] == [
        record.record_id for record in bundle.records
    ]
    assert replayed.status == bundle.status


def test_the_merged_query_only_sees_merged_candidates(tmp_path, frozen):
    """One qualifier, its own result set: a shared answer would inflate every count."""
    bundle, _ = collected(tmp_path, "off", payload=frozen, budget=ROOMY)
    assert [query.qualifier for query in bundle.queries] == ["merged"]
    (query,) = bundle.queries
    assert query.fetched == len(frozen["queries"]["merged"])
    assert query.end_exclusive is not None and query.end_inclusive is None


def test_search_pages_follow_the_link_header(tmp_path, frozen):
    """`per_page=25` over one 100-item query is four search requests, not one."""
    wide, wide_day = collected(tmp_path / "wide", "off", payload=frozen, budget=ROOMY, per_page=100)
    paged, paged_day = collected(
        tmp_path / "paged", "off", payload=frozen, budget=ROOMY, per_page=25
    )

    assert wide_day.calls["search"] == 1
    assert paged_day.calls["search"] == 4
    assert [r.record_id for r in paged.records] == [r.record_id for r in wide.records]
    assert paged.statistics["pages_reserved"] > wide.statistics["pages_reserved"]


def test_the_gate_costs_fewer_requests_on_a_real_candidate_slice(tmp_path, frozen):
    """A/B on archived real candidates: same bytes, same budget, only the profile differs."""
    wide, wide_day = collected(tmp_path / "a", "off", payload=frozen, budget=ROOMY)
    gated, gated_day = collected(tmp_path / "b", "performance", payload=frozen, budget=ROOMY)

    skipped = {
        discovery.record_id
        for discovery in gated.discoveries
        if discovery.resolution == "skipped_by_profile"
    }
    assert skipped, "the frozen merged slice must contain gateable candidates"
    # Both runs detail every merged candidate, because merged_at is the admission check.
    assert gated_day.calls["pull"] == wide_day.calls["pull"]
    # What the gate saves is the five-endpoint fan-out per skipped candidate.
    assert gated_day.calls["list"] == wide_day.calls["list"] - 5 * len(skipped)
    fetched = {record.record_id for record in wide.records}
    kept = {record.record_id for record in gated.records}
    assert fetched - kept == skipped
    assert sum(gated_day.calls.values()) < sum(wide_day.calls.values())
    assert gated.statistics["pages_reserved"] < wide.statistics["pages_reserved"]
    assert gated.status == "complete" and not gated.failures


def events_by_record(bundle):
    grouped = {}
    for event in bundle.events:
        grouped.setdefault(event.record_id, []).append(event.event_id)
    return grouped


def test_a_skip_removes_only_events_from_out_of_scope_pull_requests(tmp_path, frozen):
    """The honest cost of the gate: it changes the day's corpus, not just the fetch plan.

    A skipped pull request can still have an in-window event — a docs change opened that
    day is an event like any other. So the gap between the two runs is measured event by
    event, and every lost event must belong to a candidate the classifier called out of
    scope. If a runtime change ever loses an event here, the gate is wrong.
    """
    wide, _ = collected(tmp_path / "w", "off", payload=frozen, budget=ROOMY)
    gated, _ = collected(tmp_path / "g", "performance", payload=frozen, budget=ROOMY)

    skipped = {row["number"] for row in frozen["items"] if classify(row).skip}
    wide_events, gated_events = events_by_record(wide), events_by_record(gated)
    lost = {record for record in wide_events if record not in gated_events}

    assert lost, "the fixture must exercise at least one skipped pull request with events"
    assert {int(record.rsplit(":", 1)[-1]) for record in lost} <= skipped
    for record_id, ids in gated_events.items():
        assert wide_events[record_id] == ids


# --- the frozen days -------------------------------------------------------


def test_no_performance_pull_request_is_skipped_on_the_frozen_day(frozen):
    """Hand-picked from the titles before the gate existed; see the PR body."""
    labelled = {
        41446,
        41944,
        43134,
        45561,
        56307,
        56450,
        56996,
        57474,
        58868,
        60418,
        61435,
        62565,
        62633,
        63076,
        64317,
        64417,
        64442,
        64609,
        65351,
        65354,
    }
    skipped = {row["number"] for row in frozen["items"] if classify(row).skip}
    assert not labelled & skipped, sorted(labelled & skipped)


def test_no_performance_pull_request_is_skipped_in_the_second_repository(frozen_ascend):
    labelled = {
        14858,
        15626,
        19926,
        20433,
        20797,
        11469,
        14449,
        16465,
        18546,
        20724,
        20793,
        14165,
        5435,
    }
    skipped = {row["number"] for row in frozen_ascend["items"] if classify(row).skip}
    assert not labelled & skipped, sorted(labelled & skipped)


def test_the_two_frozen_days_skip_only_declared_scopes_and_peripherals(frozen, frozen_ascend):
    """The skip set is small and every member says why."""
    families = {}
    for name, payload in (("vllm", frozen), ("ascend", frozen_ascend)):
        reasons = {
            row["number"]: classify(row).reasons[0].split(":", 1)[0]
            for row in payload["items"]
            if classify(row).skip
        }
        families[name] = reasons
        assert set(reasons.values()) <= {"scope", "peripheral"}
    assert len(families["vllm"]) == 41, len(families["vllm"])
    assert len(families["ascend"]) == 76, len(families["ascend"])


def test_both_frozen_days_reach_the_same_verdicts_every_time(frozen, frozen_ascend):
    for payload in (frozen, frozen_ascend):
        first = {row["number"]: classify(row) for row in payload["items"]}
        second = {row["number"]: classify(dict(row)) for row in reversed(payload["items"])}
        assert first == second


# --- the daily entry -------------------------------------------------------


def run_args(**overrides):
    from types import SimpleNamespace

    base = dict(
        collect=True,
        date=date(2026, 11, 3),
        repository=None,
        keyword=None,
        category=None,
        performance_profile="off",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_the_daily_entry_can_ask_for_the_gate():
    """`run --collect` is the path the daily report actually uses."""
    from sage_vllm_daily.cli import collection_request_for_run

    request = collection_request_for_run(
        run_args(repository=[REPO], performance_profile="performance")
    )
    assert request.sources[0].performance_profile == "performance"


def test_the_daily_entry_still_collects_everything_by_default():
    from sage_vllm_daily.cli import collection_request_for_run

    assert (
        collection_request_for_run(run_args(repository=[REPO])).sources[0].performance_profile
        == "off"
    )


def test_the_daily_entry_rejects_a_profile_it_cannot_apply():
    """A gate that silently does nothing is worse than an error."""
    from sage_vllm_daily.cli import collection_request_for_run

    with pytest.raises(ValueError, match="requires --collect"):
        collection_request_for_run(run_args(collect=False, performance_profile="performance"))
    with pytest.raises(ValueError, match="requires --repository"):
        collection_request_for_run(
            run_args(keyword=["KV cache"], performance_profile="performance")
        )


def test_a_gated_archive_still_feeds_search_events(tmp_path, frozen):
    """The gate removes candidates from the archive; it must not break the next stage.

    `SearchEvents` refuses an incomplete collection and exports a snapshot from whatever
    records exist, so the check is that a gated archive stays complete, still yields a
    report-day corpus, and that no event survives for a record the gate declined.
    """
    from sage_vllm_daily.operators.search.events import SearchEvents

    bundle, _ = collected(tmp_path, "performance", payload=frozen, budget=ROOMY)
    assert bundle.status == "complete"
    batch = SearchEvents(bundle, date(2026, 11, 3), max_events=250).execute()

    events = batch["events"]
    assert events, "the gated archive still yields a report-day corpus"
    numbers = {event.pr_number for event in events}
    fetched = {int(record.record_id.rsplit(":", 1)[-1]) for record in bundle.records}
    skipped = {
        int(discovery.record_id.rsplit(":", 1)[-1])
        for discovery in bundle.discoveries
        if discovery.resolution == "skipped_by_profile"
    }
    assert numbers <= fetched
    assert not numbers & skipped
    assert batch["search"]["events"] == len(events)
