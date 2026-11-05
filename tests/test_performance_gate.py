"""The performance gate in front of deep retrieval.

Two things are asserted here, and they are different claims:

* the classifier's boundary — what counts as a performance change, what counts as a
  declared non-runtime scope, and what has to stay `uncertain` because nothing decides;
* the collector's behaviour — that a skipped candidate costs no request and no budget,
  is recorded as a deliberate skip rather than a fetch failure, and that turning the
  profile off reproduces the original wide collection byte for byte.
"""

import json
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest

from sage_vllm_daily.retrieval.contracts import Budget, GitHubSource, RetrievalRequest, Window
from sage_vllm_daily.retrieval.relevance import classify

REPO = "vllm-project/vllm"
NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)
FIXTURE = Path(__file__).parent / "fixtures" / "github" / "candidates-20261103.json"
FIXTURE_ASCEND = Path(__file__).parent / "fixtures" / "github" / "candidates-20261103-ascend.json"


@pytest.fixture(scope="module")
def frozen():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def frozen_ascend():
    """The same day in the other repository, so the rules are not tuned to one voice."""
    return json.loads(FIXTURE_ASCEND.read_text(encoding="utf-8"))


def item(title, body="", labels=(), number=1):
    return {"number": number, "title": title, "body": body, "labels": list(labels)}


# --- classifier boundary ----------------------------------------------------


@pytest.mark.parametrize(
    "candidate, verdict, reason_prefix",
    [
        # An explicit performance claim wins over everything else.
        (
            item("[Perf][Kernel] Skip custom-op dispatch for FlashInfer GEMMs"),
            "relevant",
            "performance-intent",
        ),
        (
            item("perf: cut decode overhead", labels=["performance"]),
            "relevant",
            "performance-intent",
        ),
        # A mechanism, without any performance word. These are the optimizations that a
        # keyword filter for "perf" would miss.
        (item("[Kernel] Overlap shared experts with send/recv"), "relevant", "mechanism:kernel"),
        (
            item("[Core] Priority scheduling: preempt running requests for KV cache space"),
            "relevant",
            "mechanism:",
        ),
        (
            item("[Quantization] Support CSF-compressed NVFP4 block scales in ModelOpt"),
            "relevant",
            "mechanism:quantization",
        ),
        (item("Use cumem allocator for the KV cache by default"), "relevant", "mechanism:memory"),
        (
            item("[Spec Decode] Add FlashInfer metadata grouping for DFlash SWA"),
            "relevant",
            "mechanism:",
        ),
        # A low-level fix that is performance work in substance.
        (
            item("[Bugfix][Kernel] Fill K-padded output in silu_and_mul_nvfp4_quant"),
            "relevant",
            "mechanism:kernel",
        ),
        # A declared non-runtime scope. The docs title still names a mechanism; the
        # author's scope decides, because documentation changes no runtime behaviour.
        (item("docs: add TurboQuant KV cache presets"), "irrelevant", "scope:docs"),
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
        # A peripheral subsystem with no mechanism anywhere.
        (
            item("[Rust Frontend] Coerce replayed tool-call arguments that are not an object"),
            "irrelevant",
            "peripheral:",
        ),
        (item("[Frontend] use BAD_REQUEST for VLLMValidationError"), "irrelevant", "peripheral:"),
        # Nothing decides.
        (item("Patch 4"), "uncertain", "no-signal"),
        (
            item("[Bugfix] Honor override_generation_config for special tokens"),
            "uncertain",
            "no-signal",
        ),
        (
            item("[Feature] Support batch invariance for ShortConv (LFM2) models"),
            "uncertain",
            "no-signal",
        ),
        # A weak mechanism word alone is not enough to call it performance work.
        (item("[Bugfix] Fix dispatch for pooled embedding models"), "uncertain", "mechanism:weak"),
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
        "[Kernel] Enable Step5 SwiGLU in TRTLLM MoE",
        labels=["documentation", "ready"],
    )
    result = classify(candidate)
    assert result.verdict == "relevant"
    assert result.skip is False


def test_a_title_and_body_that_disagree_do_not_drop_the_candidate():
    """A neutral title with a mechanism only in the body is kept, not skipped."""
    candidate = item(
        "[Bugfix] Fix merge error from #42647",
        body="Also renames the kernel argument; behaviour is unchanged apart from a typo.",
    )
    assert classify(candidate).verdict == "relevant"


def test_a_declared_scope_beats_a_mechanism_in_the_prose():
    """`[Test]` over a body full of kernel words is still a test change."""
    candidate = item(
        "[Test][KV Offload] Update stale partial-tail scheduler expectations",
        body="Exercises the scheduler and kv cache paths through the kernel fixtures.",
    )
    assert classify(candidate).skip is True


def test_the_classifier_never_raises_on_a_malformed_item():
    for broken in ({}, {"title": None, "body": 5, "labels": ["x", 3, None]}, {"number": "1"}):
        assert classify(broken).verdict in {"relevant", "irrelevant", "uncertain"}


# --- frozen real day --------------------------------------------------------


# Pull requests from the frozen day that a performance report must not lose. Chosen
# by hand from the titles, before the gate existed.
PERFORMANCE_PRACTICAL_LABELS = {
    41446,  # [Kernel][AMD] Optimize GatedDeltaNet FLA prefill kernels on MI300X
    41944,  # Gemma4 KV-projection optimization
    43134,  # Use cumem allocator for the KV cache by default
    45561,  # [Core] Priority scheduling: preempt running requests
    56307,  # [ROCm][Kernel] New "hip" GDN backend
    56450,  # [ROCm][Perf] Encoder prefill attention on gfx1151
    56996,  # [Perf][Attention] Source Triton metadata builder geometry
    57474,  # [Perf][KV Offload] Publish async lookup results
    58868,  # [Perf][Model Loader] Fault in mmap'd weight pages
    60418,  # [ROCm][RDNA][Perf] Add tuned configs for TRITON_ATTN kernel
    61435,  # [ROCm][Perf][Kimi-K3] Specialized decode on MI355X
    62565,  # [ROCm][Perf] Fix Kimi-K2.6 int4 MoE prefill regression
    62633,  # [Perf][Kernel][DSv4.1] Swap-AB CuTe DSL decode attention
    63076,  # [ROCm][Perf] Triton sigmoid+bias top-k
    64317,  # [ROCm][Perf] Keep 32-bit buffer addressing for KV
    64417,  # [Perf] Skip custom-op dispatch for FlashInfer GEMMs
    64442,  # [Perf][DSpark] Fuse the Markov sampling loop
    64609,  # [Perf][DSv4.1] Fuse the SWA KV insert
    65351,  # [Multimodal][CG] Share encoder CUDA graph capture buffers
    65354,  # [Quantization] OSCAR KV cache presets for the TurboQuant backend
}


def test_no_performance_pull_request_is_skipped_on_the_frozen_day(frozen):
    skipped = {row["number"] for row in frozen["items"] if classify(row).skip}
    lost = PERFORMANCE_PRACTICAL_LABELS & skipped
    assert not lost, f"the gate dropped performance work: {sorted(lost)}"


def test_the_frozen_day_yields_the_same_verdicts_every_time(frozen):
    first = {row["number"]: classify(row) for row in frozen["items"]}
    second = {row["number"]: classify(dict(row)) for row in reversed(frozen["items"])}
    assert first == second


# The same day in `vllm-ascend`, hand-picked before the gate ran: explicit tags,
# implicit mechanism-only titles, and correctness fixes on the hot path. This repository
# writes far more documentation, which is why its skip rate is much higher.
PERFORMANCE_ASCEND = {
    14858,  # [Performance] Cache cos/sin in native MRoPE path
    15626,  # [Performance] Fuse build_dspark_swa_indices into a single AscendC kernel
    19926,  # [Performance][DSv4.1][no piecewise] Trim the last KV-source layer
    20433,  # [Performance] Shard KPool indexer prefill query rows across TP ranks
    20797,  # [Performance][Spec Decode] split-vocabulary Triton argmax
    11469,  # [DSv4][A3] Static host-backed C128 KV tiering
    14449,  # feat(moe): add A5 MegaMoE fused backend
    16465,  # [BugFix][Attention] Avoid DSpark length synchronization and padded FIA copies
    18546,  # [Refactor][Ops] Replace custom MoeGatingTopK with CANN native operator
    20724,  # [Refactor] Reuse upstream pool bookkeeping in CaMemAllocator
    20793,  # [BugFix][Attention] Skip redundant attn mask in FIA decode paths
    14165,  # [WIP]Switch commtype from all2all to allgather for a5  -> uncertain, kept
    5435,  # [bugfix] fix typo of _skip_all_reduce_across_dp_group     -> uncertain, kept
}


def test_no_performance_pull_request_is_skipped_in_the_second_repository(frozen_ascend):
    skipped = {row["number"] for row in frozen_ascend["items"] if classify(row).skip}
    lost = PERFORMANCE_ASCEND & skipped
    assert not lost, f"the gate dropped performance work: {sorted(lost)}"
    # The two weakest cases are kept for the right reason, not by luck.
    for number in (14165, 5435):
        row = next(r for r in frozen_ascend["items"] if r["number"] == number)
        assert classify(row).verdict == "uncertain"


def test_the_second_repository_skips_only_declared_scopes(frozen_ascend):
    reasons = {
        row["number"]: classify(row).reasons[0].split(":", 1)[0]
        for row in frozen_ascend["items"]
        if classify(row).skip
    }
    assert len(reasons) == 76, len(reasons)
    assert set(reasons.values()) <= {"scope", "peripheral"}
    # `vllm-ascend` is documentation-heavy: 75 of the 76 are declared scopes.
    assert list(reasons.values()).count("scope") == 75


def test_both_repositories_reach_the_same_verdicts_every_time(frozen, frozen_ascend):
    for fixture in (frozen, frozen_ascend):
        first = {row["number"]: classify(row) for row in fixture["items"]}
        second = {row["number"]: classify(dict(row)) for row in reversed(fixture["items"])}
        assert first == second


def test_the_skip_set_on_the_frozen_day_is_declared_scopes_and_peripherals(frozen):
    """Every skipped candidate names why, and the reasons are the expected families."""
    reasons = {}
    for row in frozen["items"]:
        result = classify(row)
        if result.skip:
            reasons[row["number"]] = result.reasons[0].split(":", 1)[0]
    assert len(reasons) == 31, len(reasons)
    assert set(reasons.values()) <= {"scope", "peripheral"}


# --- collector behaviour ----------------------------------------------------

TRIO = [
    {
        "number": 1,
        "title": "[Kernel] Fuse the attention epilogue",
        "body": "One launch instead of two.",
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


def pr_payload(row):
    return {
        "number": row["number"],
        "node_id": f"PR_{row['number']}",
        "title": row["title"],
        "body": row["body"],
        "html_url": f"https://github.com/{REPO}/pull/{row['number']}",
        "user": {"login": "dev"},
        "draft": False,
        "state": "closed",
        # Real timestamps when the candidate came from the frozen day, so the events a
        # skip can cost are the ones a real run would have produced.
        "merged_at": row.get("merged_at", "2026-11-03T08:00:00Z"),
        "closed_at": row.get("closed_at", "2026-11-03T08:00:00Z"),
        "created_at": row.get("created_at", "2026-11-03T01:00:00Z"),
        "updated_at": row.get("updated_at", "2026-11-03T09:00:00Z"),
        "labels": [{"name": name} for name in row["labels"]],
        "head": {"sha": "a" * 40},
        "base": {"sha": "b" * 40},
    }


def collected(tmp_path, mode, *, rows=TRIO, budget=None):
    """Run the real adapter over a fixed candidate set and count detail requests."""
    from sage_vllm_daily.retrieval.github import collect_github

    by_number = {row["number"]: row for row in rows}
    seen = {"detail": 0}

    def handler(req):
        path = req.url.path
        if path == "/search/issues":
            return httpx.Response(
                200,
                json={"total_count": len(rows), "incomplete_results": False, "items": rows},
            )
        if path.startswith("/repos/") and "/pulls/" in path:
            tail = path.rsplit("/", 1)[-1]
            if tail.isdigit():
                seen["detail"] += 1
                return httpx.Response(200, json=pr_payload(by_number[int(tail)]))
        return httpx.Response(200, json=[])

    request = RetrievalRequest(
        window=Window.for_day(date(2026, 11, 3)),
        sources=[GitHubSource(repositories=[REPO], performance_profile=mode)],
        budget=budget or Budget(),
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bundle = collect_github(
            request, tmp_path / mode, client=client, now=lambda: NOW, sleep=lambda _: None
        )
    return bundle, seen["detail"]


def resolutions(bundle):
    return {discovery.record_id: discovery.resolution for discovery in bundle.discoveries}


def test_the_gate_spends_nothing_on_a_skipped_candidate(tmp_path):
    bundle, detail_requests = collected(tmp_path, "performance")

    assert bundle.status == "complete"
    assert not bundle.failures, [failure.code for failure in bundle.failures]
    assert len(bundle.records) == 2, "the documented-scope pull request is not fetched"
    assert bundle.statistics["unique_records"] == 2, "a skip reserves no record budget"
    assert resolutions(bundle)[f"github:pull:{REPO}:2"] == "skipped_by_profile"
    assert resolutions(bundle)[f"github:pull:{REPO}:1"] == "supported_events_found"
    assert resolutions(bundle)[f"github:pull:{REPO}:3"] == "supported_events_found"
    # One detail request per retrieved pull request, and none for the skipped one.
    assert detail_requests == 2, "two fetched pull requests, one detail request each"


def test_the_skip_is_a_decision_not_a_failure(tmp_path):
    bundle, _ = collected(tmp_path, "performance")
    assert all(failure.code != "fetch_failed" for failure in bundle.failures)
    assert any(
        "Performance profile skipped 1 of 3" in note for note in bundle.coverage_limitations
    ), bundle.coverage_limitations


def test_the_default_profile_keeps_the_wide_collection(tmp_path):
    bundle, _ = collected(tmp_path, "off")

    assert bundle.status == "complete"
    assert len(bundle.records) == 3, "off means every candidate is fetched"
    assert set(resolutions(bundle).values()) == {"supported_events_found"}
    assert not any("Performance profile" in note for note in bundle.coverage_limitations)


def test_an_uncertain_candidate_is_never_skipped(tmp_path):
    """The third candidate has no usable signal; the gate must keep it."""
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


def test_the_gate_costs_fewer_requests_on_a_real_candidate_slice(tmp_path, frozen):
    """A/B on archived real candidates: same bytes, same budget, only the profile differs."""
    rows = frozen["items"][:60]
    roomy = Budget(max_requests=5000, max_pages=5000, max_records=2000)

    wide, wide_requests = collected(tmp_path, "off", rows=rows, budget=roomy)
    gated, gated_requests = collected(tmp_path, "performance", rows=rows, budget=roomy)

    skipped = {row["number"] for row in rows if classify(row).skip}
    assert skipped, "the slice must contain at least one declared-scope candidate"
    assert len(wide.records) - len(gated.records) == len(skipped)
    assert gated_requests < wide_requests
    assert gated.statistics["requests"] < wide.statistics["requests"]
    assert gated.statistics["pages_reserved"] < wide.statistics["pages_reserved"]
    assert gated.status == "complete" and not gated.failures
    # Nothing that looks like performance work was dropped from this slice.
    fetched = {record.record_id.rsplit(":", 1)[-1] for record in gated.records}
    assert {"41446", "41944"} <= fetched, "kernel optimizations in the slice stay fetched"


# --- the daily entry --------------------------------------------------------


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
    """`run --collect` is the path the daily report actually uses.

    Without this the profile would only be reachable from the standalone `collect`
    command, which is not what a normal daily run executes.
    """
    from sage_vllm_daily.cli import collection_request_for_run

    request = collection_request_for_run(
        run_args(repository=[REPO], performance_profile="performance")
    )
    assert request.sources[0].performance_profile == "performance"


def test_the_daily_entry_still_collects_everything_by_default():
    from sage_vllm_daily.cli import collection_request_for_run

    request = collection_request_for_run(run_args(repository=[REPO]))
    assert request.sources[0].performance_profile == "off"


def test_the_daily_entry_rejects_a_profile_it_cannot_apply():
    """A gate that silently does nothing is worse than an error."""
    from sage_vllm_daily.cli import collection_request_for_run

    with pytest.raises(ValueError, match="requires --collect"):
        collection_request_for_run(run_args(collect=False, performance_profile="performance"))
    with pytest.raises(ValueError, match="requires --repository"):
        collection_request_for_run(
            run_args(keyword=["KV cache"], performance_profile="performance")
        )


# --- what the skip costs the report day -------------------------------------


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
    rows = frozen["items"]
    roomy = Budget(max_requests=20000, max_pages=20000, max_records=5000)

    wide, _ = collected(tmp_path, "off", rows=rows, budget=roomy)
    gated, _ = collected(tmp_path, "performance", rows=rows, budget=roomy)

    skipped = {row["number"] for row in rows if classify(row).skip}
    wide_events, gated_events = events_by_record(wide), events_by_record(gated)
    lost = {
        record_id: ids for record_id, ids in wide_events.items() if record_id not in gated_events
    }

    assert lost, "the fixture must exercise at least one skipped pull request with events"
    assert all(ids for ids in lost.values()), "a lost record must have had events"
    lost_numbers = {int(record_id.rsplit(":", 1)[-1]) for record_id in lost}
    assert lost_numbers <= skipped, (
        "an event was lost from a pull request the gate did not skip: "
        f"{sorted(lost_numbers - skipped)}"
    )
    # Everything the gate kept is unchanged: same events, same count.
    for record_id, ids in gated_events.items():
        assert wide_events[record_id] == ids
