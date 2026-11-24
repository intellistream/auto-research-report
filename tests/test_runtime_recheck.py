import hashlib
import json

import httpx
import pytest
from test_screen_wiring import DAY, NOW, REPO, detail, item

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.search import editorial, focus, planning
from sage_vllm_daily.operators.search.reportability import recheck_reportability
from sage_vllm_daily.operators.search.shortlist import _validate, apply_shortlist
from sage_vllm_daily.retrieval.contracts import (
    GitHubSource,
    RetrievalRequest,
    ScreenCitation,
    ShortlistDecision,
    Window,
)


def test_archive_recheck_cites_original_measured_change_without_rejudging_selected():
    body = (
        "## Changes\n\nSkip a repeated profiling pass in the fallback path.\n\n"
        "## Validation\n\nOn the fallback path, startup fell from 260.8 s to 171.0 s on GB300."
    )
    loc = ("github:response:1", "/body")
    rows = [
        {
            "record_id": f"github:pull:{REPO}:{number}",
            "title": "Skip duplicate profiling",
            "body_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "segments": [],
            "body_source": {"response_id": loc[0], "source_field": loc[1]},
        }
        for number, text in enumerate((body, body, body + " different revision"), 1)
    ]
    reserve = ShortlistDecision(status="reserve", reason="暂缓", input_sha256="0" * 64)
    kept = _validate(
        {
            **rows[1],
            "segments": [
                {
                    "id": "s1",
                    "text": body,
                    "start": 0,
                    "end": len(body),
                }
            ],
        },
        {"id": "p1", "status": "selected", "reason": "已取得对照", "evidence": ["s1"]},
    )
    decisions = dict(zip((r["record_id"] for r in rows), (reserve, kept, reserve), strict=True))

    class Model:
        def run(self, batch, phase, *, rules):
            assert phase == "shortlist-reportability"
            assert [row["record_id"] for row in batch] == [rows[0]["record_id"]]
            row = batch[0]
            _, validate = rules
            return {
                row["record_id"]: validate(
                    row,
                    {
                        "id": "p1",
                        "status": "selected",
                        "reason": "回退配置下跳过重复剖析，启动等待缩短。",
                        "evidence": ["comparison-1"],
                    },
                )
            }

    added, audit = recheck_reportability(Model(), rows, decisions, lambda *_: body, _validate)
    citation = added[rows[0]["record_id"]].citations[0]
    assert "260.8 s to 171.0 s" in citation.quote
    assert body[citation.start : citation.end] == citation.quote
    assert (citation.response_id, citation.source_field) == loc
    assert not audit["unresolved"]
    assert decisions[rows[1]["record_id"]] is kept


def test_archive_recheck_locates_end_to_end_recovery_without_speed_measurements():
    from sage_vllm_daily.operators.search.reportability import _comparison_segments

    text = (
        "## Validation\r\n\r\n"
        "- Cache key unit check compares main and this PR.\r\n"
        "- End-to-end requests resume a streaming session after offloading its prefix.\r\n"
        "  - main: outputs differ from recomputation.\r\n"
        "  - this PR: all output tokens match.\r\n\r\n"
        "The unit test on main fails a mocked allocation. After the patch all tests pass.\r\n"
    )
    segments = [{"kind": "verification", "text": text, "start": 0, "end": len(text)}]
    comparisons = _comparison_segments(text, segments)
    assert len(comparisons) == 1
    serving, outcome, citation = comparisons[0]
    assert serving and outcome["kind"] == "runtime"
    assert "streaming session" in outcome["text"] and "tokens match" in outcome["text"]
    assert "mocked allocation" not in outcome["text"]
    assert text[citation["start"] : citation["end"]] == citation["text"]
    earlier = text.replace(
        "all output tokens match.",
        "all output tokens match. Measured before the implementation fixes from review.",
    )
    assert not _comparison_segments(
        earlier, [{**segments[0], "text": earlier, "end": len(earlier)}]
    )


def test_archive_rechecks_running_results_separately_from_measured_speedups():
    bodies = {
        "measured": "## Validation\n\nServing latency fell from 40 ms to 30 ms.",
        "recovery": "## Validation\n\nIn end-to-end requests, main fails to resume the session. "
        "With this patch the same requests complete.",
    }
    rows = [
        {
            "record_id": f"github:pull:{REPO}:{number}",
            "title": "Change cache reuse",
            "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
            "segments": [],
            "body_source": {"response_id": response, "source_field": "/body"},
        }
        for number, (response, body) in enumerate(bodies.items(), 1)
    ]
    decisions = {
        row["record_id"]: ShortlistDecision(
            status="reserve",
            reason="暂缓",
            input_sha256="0" * 64,
        )
        for row in rows
    }
    calls = []

    class Model:
        def run(self, batch, phase, *, rules):
            calls.append((phase, [row["record_id"] for row in batch]))
            _, validate = rules
            return {
                row["record_id"]: validate(
                    row,
                    {
                        "id": "p1",
                        "status": "selected",
                        "reason": "实际运行结果已验证。",
                        "evidence": ["comparison-1"],
                    },
                )
                for row in batch
            }

    added, audit = recheck_reportability(
        Model(), rows, decisions, lambda rid, _: bodies[rid], _validate
    )
    measured, recovery = (row["record_id"] for row in rows)
    assert calls == [
        ("shortlist-reportability", [measured]),
        ("shortlist-runtime-reportability", [recovery]),
    ]
    assert set(added) == {measured, recovery}
    assert audit["runtime_reviewed"] == [recovery]


@pytest.mark.parametrize(
    ("body", "expected"),
    (
        (
            "## Validation\r\n\r\nLaunch a vision server with non-default patch limit and send a request.\r\n\r\n"
            "```sh\r\n# Set an explicit limit\r\nengine serve --limit 8\r\n```\r\n\r\n"
            "On main:\r\n\r\n```log\r\nRuntimeError: image tensor sizes differ\r\n```\r\n\r\n"
            "This PR:\r\n\r\nNo crash\r\n",
            "No crash",
        ),
        (
            "## Validation\n\n**GPU, MI355X:**\n\n"
            "| Case (dummy-weight P/D) | Result |\n|---|---|\n"
            "| Reuse remote blocks | pass, exact external hits. The same path crashed on main. |\n",
            "dummy-weight P/D",
        ),
        (
            "## Testing\n\nStart the inference server and send a request.\n\n"
            "Baseline:\n\nThe engine crashed.\n\n"
            "### Different test\n\nThis PR:\n\nStarted successfully.",
            None,
        ),
        (
            "## Validation\n\nStart the inference server and send a request.\n\n"
            "Baseline:\n\nThe engine crashed.\n\nThis PR:\n\nExpected to pass, not yet tested.",
            None,
        ),
    ),
)
def test_archive_recovery_joins_versions_only_with_scoped_run_evidence(body, expected):
    from sage_vllm_daily.operators.search.reportability import _packet

    row = {
        "record_id": f"github:pull:{REPO}:1",
        **editorial.make_segments(
            body,
            REPO,
            len(body),
            source_complete=True,
            response_id="response",
            source_field="/body",
        ),
    }
    packet = _packet(row, lambda *_: body)
    if expected is None:
        assert packet is None
    else:
        assert packet[-1] == "runtime-scoped"
        excerpt = packet[1]["segments"][0]
        assert expected in excerpt["text"]
        assert body[excerpt["start"] : excerpt["end"]] == excerpt["text"]
        assert (excerpt["response_id"], excerpt["source_field"]) == ("response", "/body")


@pytest.mark.parametrize(
    ("validation", "matched"),
    (
        (
            "The model crashed at startup before the fix and reached `Application startup complete.` with it.",
            True,
        ),
        ("The server failed at startup before this patch, but started with the patch.", True),
        (
            "The server crashed at startup. Before the fix we changed the model and ran a different test with it.",
            False,
        ),
        ("The server crashed at startup before the fix and remained hung with it.", False),
    ),
)
def test_archive_recovery_accepts_trailing_version_markers_in_the_same_observation(
    validation, matched
):
    from sage_vllm_daily.operators.search.reportability import _runtime_comparisons

    text = "## Validation\r\n\r\n" + validation
    cues = list(_runtime_comparisons(text, 0))
    assert bool(cues) == matched
    if matched:
        (cue,) = cues
        assert text[cue["start"] : cue["end"]] == validation


@pytest.mark.parametrize(
    "other_revision",
    (
        "The tested operator version is not used by this PR.",
        "The tested optimization package is **not the operator version used by this PR**.",
        "These measurements were collected on the deployment branch before porting to main.",
        "These timings were recorded on the vendor branch before rebasing the change.",
        "Measured before the implementation fixes from review.",
    ),
)
def test_archive_comparisons_keep_local_setup_and_exclude_another_revision(other_revision):
    from sage_vllm_daily.operators.search.reportability import _comparison_segments

    text = (
        "## Validation\n\n"
        + "Other archived validation detail.\n" * 78
        + "\n**Current build:** Serving with H100 and the same concurrency.\n\n"
        "| Phase | Latency before | Latency after |\n| --- | --- | --- |\n| Decode | 64 ms | 51 ms |\n\n"
        "**Separate optimization:** " + other_revision + "\n\n"
        "Standalone operator latency with matching case shapes.\n\n"
        "| Phase | Latency before | Latency after |\n| --- | --- | --- |\n| Decode | 32 ms | 12 ms |\n"
    )
    candidates = _comparison_segments(
        text, [{"kind": "validation", "text": text, "start": 0, "end": len(text)}]
    )
    assert candidates
    assert all("32 ms" not in scope["text"] for _, _, scope in candidates)
    assert any(
        "same concurrency" in scope["text"] and "64 ms" in scope["text"]
        for _, _, scope in candidates
    )
    assert all(text[scope["start"] : scope["end"]] == scope["text"] for _, _, scope in candidates)


@pytest.mark.parametrize(
    "instrumentation",
    (
        "The benchmark scripts are not part of this PR.",
        "We used a debug print (not part of this PR) to confirm the effect.",
    ),
)
def test_archive_comparison_accepts_external_measurement_instrumentation(instrumentation):
    from sage_vllm_daily.operators.search.reportability import _comparison_segments

    text = (
        "## Validation\n\n" + instrumentation + "\n\n"
        "| Phase | Latency before | Latency after |\n| --- | --- | --- |\n| Decode | 64 ms | 51 ms |\n"
    )
    candidates = _comparison_segments(
        text, [{"kind": "validation", "text": text, "start": 0, "end": len(text)}]
    )
    assert len(candidates) == 1 and "64 ms" in candidates[0][2]["text"]


@pytest.mark.parametrize(
    ("evidence", "observed"),
    (
        ("Readiness timeout raised from 1200s to 3600s (1h) to cover slow leader launch.", False),
        (
            "The abort-ack timeout drops from 10s to 5s, and the lookup no-progress timeout drops from 30s to 8s.",
            False,
        ),
        (
            "The client probes `/health` every 0.5 s with a 10 s timeout and samples CPU time.",
            False,
        ),
        (
            "A liveness probe with a 30 s period and 5 s timeout would restart the container by about 380 s.",
            False,
        ),
        (
            "The engine waits in reset (with `reset_connector`) for the full load timeout plus the abort-ack window "
            "(~35 s for PD, ~15 s symmetric) whenever a load waits on a silent peer.",
            False,
        ),
        (
            "With `--shutdown-timeout 2`, the baseline gave in-flight RPCs 2 s, so the stream was cut at +2.0 s (170/4000).",
            True,
        ),
        (
            "With this PR the server logged `start timeout=64.6s`: EngineCore was signalled 0.4 s after SIGTERM.",
            True,
        ),
        (
            "With the timeout lowered from 10 s to 5 s, we measured p95 latency falling from 60 ms to 52 ms.",
            True,
        ),
        (
            "| Producer | main | this PR |\n| --- | --- | --- |\n"
            "| `SIGSTOP` | no event in 11 s | reported after 6.00 s |",
            True,
        ),
    ),
)
def test_archive_comparison_distinguishes_timer_settings_from_observed_results(evidence, observed):
    from sage_vllm_daily.operators.search.reportability import _comparison_segments
    from sage_vllm_daily.operators.search.screen_input import measurement_comparisons

    assert measurement_comparisons(evidence, 0, include_relative=True)
    comparisons = _comparison_segments(
        evidence, [{"kind": "verification", "text": evidence, "start": 0}]
    )
    assert bool(comparisons) is observed
    assert all(evidence[item["start"] : item["end"]] == item["text"] for _, item, _ in comparisons)


def test_runtime_recheck_rescues_evidenced_change_before_collection(tmp_path, monkeypatch):
    bodies = {
        1: "## Claims\n\nReuse processed weights and scales across engine restarts.",
        2: "## Changes\n\nAdd a token-count field to the response.",
        3: "## Changes\n\nAvoid temporary allocations in the benchmark fixture.",
    }
    phases, paths = [], []

    def github(request):
        paths.append(request.url.path)
        if request.url.path.startswith(f"/repos/{REPO}/pulls/"):
            number = int(request.url.path.rsplit("/", 1)[-1])
            return httpx.Response(200, json=detail(number, bodies[number]))
        assert request.url.path == "/search/issues"
        return httpx.Response(
            200,
            json={
                "total_count": len(bodies),
                "incomplete_results": False,
                "items": [item(number, body) for number, body in bodies.items()],
            },
        )

    def call(self, batch, phase, prompt, *, context=None):
        phases.append((phase, [row["number"] for row in batch]))
        if phase == "shortlist":
            return {
                row["record_id"]: {
                    "id": f"p{index}",
                    "impact": "local",
                    "support": "direct",
                    "novelty": "independent",
                    "reason": "功能支持",
                    "evidence": [row["segments"][0]["id"]],
                }
                for index, row in enumerate(batch, 1)
            }
        return {
            row["record_id"]: {
                "id": f"p{index}",
                "verdict": "relevant"
                if phase == "runtime-recheck" and row["number"] == 1
                else "irrelevant",
                "reason": "支持权重重新挂载" if row["number"] == 1 else "仅修改测试或统计",
                "object": "权重缓存",
                "action": "复用处理后的权重",
                "evidence": row["segments"][0]["id"],
            }
            for index, row in enumerate(batch, 1)
        }

    monkeypatch.setattr(editorial.CompactScreen, "_call", call)
    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=[REPO], discovery_scope="merged")],
    )
    with httpx.Client(transport=httpx.MockTransport(github)) as client:
        selected, plan = planning.prepare_daily_collection(
            request,
            tmp_path,
            config=ModelConfig("https://example.com", "test"),
            client=client,
            now=lambda: NOW,
            input_policy=editorial.POLICY_V2,
        )
    rid = f"github:pull:{REPO}:1"
    assert paths == ["/search/issues", *[f"/repos/{REPO}/pulls/{i}" for i in bodies]]
    assert phases == [
        ("initial", [1, 2, 3]),
        ("bounded_review", [1, 2, 3]),
        ("runtime-recheck", [1, 3]),
    ]
    assert selected.sources[0].selected_records == [rid]
    assert plan["editorial"]["runtime_recheck"]["recovered"] == [rid]
    receipt = selected.sources[0].screening_receipts[0]
    assert (receipt.verdict, receipt.stage, receipt.attempt) == ("relevant", "bounded_review", 3)
    assert "Reuse processed weights" in receipt.citations[0].quote
    shortlisted, _ = apply_shortlist(
        selected.sources[0].screening_receipts,
        plan["inventory"],
        plan["editorial"],
        ModelConfig("https://example.com", "test"),
        tmp_path,
    )
    assert shortlisted[0].shortlist.status == "reserve"
    assert shortlisted[0].shortlist.citations == receipt.citations


def test_failed_and_budget_stopped_runtime_rechecks_keep_prior_exclusions(monkeypatch):
    from types import SimpleNamespace

    source = "This change removes a synchronization from the hot path and increases throughput."
    rows = [
        {
            "record_id": f"github:pull:{REPO}:{number}",
            **editorial.make_segments(source, REPO, len(source), source_complete=True),
        }
        for number in (1, 2)
    ]
    record_ids = [row["record_id"] for row in rows]
    decisions = {rid: {"verdict": "irrelevant", "outcome": "judged"} for rid in record_ids}
    monkeypatch.setattr(editorial, "MAX_REVIEW_ITEMS", 1)

    def run(batch, phase, *, rules):
        assert phase == "runtime-recheck"
        assert batch == rows[:1]
        return {}

    result = editorial.recheck_runtime_exclusions(SimpleNamespace(run=run), rows, decisions, {})
    assert result["unresolved"] == record_ids[:1]
    assert list(result["stopped"]) == record_ids[1:]
    assert all(
        decision == {"verdict": "irrelevant", "outcome": "judged"}
        for decision in decisions.values()
    )


def test_focus_retries_invalid_evidence_and_keeps_only_the_cited_source(tmp_path, monkeypatch):
    rid = f"github:pull:{REPO}:1"
    verified = "Share one RoPE cache across all layers. " + "Tested on H200. " * 75
    citations = [
        ScreenCitation(
            segment_id=f"s{i}",
            quote=quote,
            start=0,
            end=len(quote),
            sha256=hashlib.sha256(quote.encode()).hexdigest(),
            response_id="response" if i == 2 else None,
            source_field="/items/0/body" if i == 2 else None,
        )
        for i, quote in enumerate(("Enable a new buffer path.", verified), 1)
    ]
    prior = ShortlistDecision(
        status="selected", reason="需要细读", citations=citations, input_sha256="0" * 64
    )
    attempts, locations = [], []

    def read(response_id, field):
        locations.append((response_id, field))
        return verified + " Unrelated text."

    def ask(config, payload, correction, calls):
        candidate = payload["candidates"][0]
        attempts.append(correction)
        assert candidate["source_excerpts"][1]["text"] == citations[1].quote
        return focus.FocusReply.model_validate(
            {
                "focus": [
                    {
                        "id": candidate["id"],
                        "category": "resource",
                        "reason": "跨层共享缓存",
                        "evidence": ["e2" if correction else "e3"],
                    }
                ],
                "reserve": [],
            }
        )

    monkeypatch.setattr(focus, "_ask", ask)
    decisions, _ = focus.focus_shortlist(
        [{"record_id": rid, "title": "Share the cache"}],
        {rid: prior},
        ModelConfig("https://example.com", "test"),
        tmp_path,
        read_source=read,
    )
    assert len(attempts) == 2
    assert decisions[rid].citations == [citations[1]]
    assert locations == [("response", "/items/0/body")]


def test_focus_retries_only_the_candidate_with_a_malformed_decision(tmp_path, monkeypatch):
    rows = [
        {"id": key, "record_id": f"github:pull:{REPO}:{index}", "title": "Cache update"}
        for index, key in enumerate(("p1", "p2"), 1)
    ]
    source = ScreenCitation(
        segment_id="s1",
        quote="The fix removes one synchronization.",
        start=0,
        end=36,
        sha256=hashlib.sha256(b"The fix removes one synchronization.").hexdigest(),
    )
    record_ids = {row["id"]: row["record_id"] for row in rows}
    calls = []

    def ask(config, payload, correction, traces):
        keys = [row["id"] for row in payload["candidates"]]
        calls.append(keys)
        answers = [
            {"id": key, "category": "resource", "reason": "去掉同步", "evidence": ["e1"]}
            for key in keys
        ]
        if not correction:
            answers[1]["category"] = "unexpected"
        return focus._RawFocusReply(focus=answers, reserve=[])

    monkeypatch.setattr(focus, "_ask", ask)
    reply, _, failures, attempts = focus._focus_batch(
        ModelConfig("https://example.com", "test"),
        tmp_path,
        {"candidates": rows},
        record_ids,
        {key: {"e1": source} for key in record_ids},
        [],
    )
    assert calls == [["p1", "p2"], ["p2"]]
    assert not failures
    assert {item.id for item in reply.focus} == {"p1", "p2"}
    assert set(attempts[0]["failures"]) == {"p2"}


def test_focus_keeps_more_than_thirty_qualifying_prs_across_batches(tmp_path, monkeypatch):
    quote = "The CPU scheduler no longer repeatedly sums parked loads."
    citation = ScreenCitation(
        segment_id="s1",
        quote=quote,
        start=0,
        end=len(quote),
        sha256=hashlib.sha256(quote.encode()).hexdigest(),
    )
    prior = ShortlistDecision(
        status="selected",
        reason="进入比较",
        citations=[citation],
        input_sha256="0" * 64,
    )
    rows = [
        {"record_id": f"github:pull:{REPO}:{number}", "title": f"Change {number}"}
        for number in range(52)
    ]
    batches = []

    def ask(config, payload, correction, calls):
        batches.append(len(payload["candidates"]))
        assert len(payload["day_catalog"]) == 52
        assert "max_full_fetch" not in payload
        return focus.FocusReply.model_validate(
            {
                "focus": [
                    {
                        "id": row["id"],
                        "category": "resource",
                        "evidence": ["e1"],
                        "reason": "移除重复求和",
                    }
                    for row in payload["candidates"]
                ],
                "reserve": [],
            }
        )

    monkeypatch.setattr(focus, "_ask", ask)
    decisions, _ = focus.focus_shortlist(
        rows,
        {row["record_id"]: prior for row in rows},
        ModelConfig("https://example.com", "test"),
        tmp_path,
    )
    assert len(batches) == 2
    assert all(decision.status == "selected" for decision in decisions.values())


@pytest.mark.parametrize("after_archive_recheck", [False, True])
def test_main_pr_can_identify_its_release_duplicate_in_the_archived_body(
    tmp_path,
    monkeypatch,
    after_archive_recheck,
):
    main, release, other = [f"github:pull:{REPO}:{number}" for number in (1, 2, 3)]
    quote = "Use vector loads in place of repeated scalar cache reads."
    body = quote + "\n\n## Related work\n\nRelease-branch PR: #2"
    prior = ShortlistDecision(
        status="selected",
        reason="进入比较",
        input_sha256="0" * 64,
        citations=[
            ScreenCitation(
                segment_id="s1",
                quote=quote,
                start=0,
                end=len(quote),
                sha256=hashlib.sha256(quote.encode()).hexdigest(),
            )
        ],
    )
    rows = [
        {
            "record_id": main,
            "title": "[Perf] Vectorize cache reads",
            "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
            "body_source": {"response_id": "main", "source_field": "/body"},
        },
        {"record_id": release, "title": "[v0.32.0][Perf] Vectorize cache reads"},
        {"record_id": other, "title": "[v0.33.0][Perf] Vectorize cache reads"},
    ]
    decisions = dict.fromkeys((main, release, other), prior)

    def read(response_id, field):
        assert (response_id, field) == ("main", "/body")
        return body

    if after_archive_recheck:
        assert focus.deduplicate_selected(rows, decisions, read) == {release: main}
    else:

        def ask(config, payload, correction, calls):
            return focus.FocusReply.model_validate(
                {
                    "focus": [
                        {
                            "id": row["id"],
                            "category": "resource",
                            "reason": "改为向量读取",
                            "evidence": ["e1"],
                        }
                        for row in payload["candidates"]
                    ],
                    "reserve": [],
                }
            )

        monkeypatch.setattr(focus, "_ask", ask)
        decisions, _ = focus.focus_shortlist(
            rows,
            decisions,
            ModelConfig("https://example.com", "test"),
            tmp_path,
            read_source=read,
        )
    assert decisions[release].status == "reserve" and main in decisions[release].reason
    assert {rid for rid, decision in decisions.items() if decision.status == "selected"} == {
        main,
        other,
    }


def test_focus_carries_the_verified_increment_for_a_prior_report(tmp_path, monkeypatch):
    rid = f"github:pull:{REPO}:1"
    body = (
        "## Overview\n\nUse the previously reported shared cache.\n\n"
        "## Validation\n\nThe new comparison confirms reuse after a restart."
    )
    row = {
        "record_id": rid,
        "title": "Reuse the cache after restarting",
        **editorial.make_segments(body, REPO, 1000, source_complete=True),
    }
    overview, validation = (segment["id"] for segment in row["segments"])
    row["shortlist_context"] = {
        "prior": {
            "status": "increment",
            "evidence": editorial._citation(row, validation, "The new comparison confirms reuse"),
        }
    }
    prior = ShortlistDecision(
        status="selected",
        reason="进入比较",
        input_sha256="0" * 64,
        citations=[editorial._citation(row, overview)],
    )
    attempts = []

    def ask(config, payload, correction, calls):
        (candidate,) = payload["candidates"]
        attempts.append(correction)
        assert candidate["prior"]["increment_evidence"] == ["e2"]
        return focus.FocusReply.model_validate(
            {
                "focus": [
                    {
                        "id": candidate["id"],
                        "category": "workload",
                        "evidence": ["e1"],
                        "reason": "新增重启后复用缓存的验证",
                    }
                ],
                "reserve": [],
            }
        )

    monkeypatch.setattr(focus, "_ask", ask)
    decisions, _ = focus.focus_shortlist(
        [row],
        {rid: prior},
        ModelConfig("https://example.com", "test"),
        tmp_path,
    )
    assert attempts == [""]
    assert [citation.segment_id for citation in decisions[rid].citations] == [overview, validation]


def test_focus_keeps_joint_and_reference_comparisons_separate(tmp_path, monkeypatch):
    rid = f"github:pull:{REPO}:1"
    body = (
        "## Overview\n\nUse FP8 MMA without dequantizing KV in full attention.\n\n"
        "## Validation\n\nOn one H200 at TP=1, compare with the base of both PRs.\n\n"
        "On four H200 GPUs at TP4, compare with BF16 KV and BF16 MMA."
    )
    row = {
        "record_id": rid,
        "title": "Use FP8 MMA",
        **editorial.make_segments(body, REPO, 1000, source_complete=True),
    }
    prior = ShortlistDecision(
        status="selected",
        reason="核对全注意力计算路径",
        input_sha256="0" * 64,
        citations=[editorial._citation(row, segment["id"]) for segment in row["segments"]],
    )
    joint = {"kind": "joint", "baseline": "base of both PRs", "conditions": "one H200 at TP=1"}
    reference = {
        "kind": "reference",
        "baseline": "BF16 KV and BF16 MMA",
        "conditions": "four H200 GPUs at TP4",
    }
    corrections = []

    def ask(config, payload, correction, calls):
        (candidate,) = payload["candidates"]
        corrections.append(correction)
        if correction:
            return focus.FocusReply.model_validate(
                {
                    "focus": [],
                    "reserve": [
                        {
                            "id": candidate["id"],
                            "reason": "服务测量来自联合版本",
                            "comparisons": [
                                joint,
                                reference,
                                {**joint, "conditions": "eight H200 GPUs"},
                            ],
                            "verified_resource": {
                                "reason": "全注意力改用 FP8 MMA，省去对 KV 的反量化",
                                "evidence": ["e1", "e2"],
                            },
                        }
                    ],
                }
            )
        return focus.FocusReply.model_validate(
            {
                "focus": [
                    {
                        "id": candidate["id"],
                        "category": "deployment",
                        "evidence": ["e1", "e2"],
                        "reason": "全注意力改用 FP8 MMA，省去对 KV 的反量化",
                        "comparisons": [joint, reference],
                    }
                ],
                "reserve": [],
            }
        )

    monkeypatch.setattr(focus, "_ask", ask)
    decisions, _ = focus.focus_shortlist(
        [row], {rid: prior}, ModelConfig("https://example.com", "test"), tmp_path
    )
    assert "部署结论需要可归因的配对对照" in corrections[1]
    assert len(corrections) == 2
    assert decisions[rid].status == "selected"
    report = json.loads((tmp_path / "shortlist-focus.json").read_bytes())
    assert report["batches"][0]["reply"]["focus"][0]["comparisons"] == [joint, reference]
    assert report["batches"][0]["validation_attempts"][1]["invalid_comparison_scopes"]
