"""Selection v1 through the planner and collection/replay handoff."""

import hashlib
import json

import httpx
import pytest
from test_screen_wiring import DAY, NOW, REPO, detail, item

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.daily_report.production import merged_pr_inventory, report_diagnostics
from sage_vllm_daily.operators.search import editorial, focus, planning, shortlist
from sage_vllm_daily.retrieval.contracts import (
    GitHubSource,
    RetrievalRequest,
    ScreenCitation,
    ShortlistDecision,
    Window,
)
from sage_vllm_daily.retrieval.github import collect_github
from sage_vllm_daily.retrieval.storage import replay_collection, save_collection, snapshot_v1

RUNTIME = "## What this PR does\n\nFuse two device kernels to remove a synchronization."
BACKPORT = "## What this PR does\n\nBackport of #3. Fuse two kernels to remove a synchronization."


def record(number):
    return f"github:pull:{REPO}:{number}"


@pytest.mark.parametrize(
    ("device", "result", "dated", "selected"),
    [
        ("target GPUs", "With the fix, the request finished.", True, True),
        ("target GPUs", "With the fix, the request finished.", False, False),
        ("simulated GPUs", "With the fix, the request finished.", True, False),
        ("target GPUs", "With the fix on a different host, the request finished.", True, False),
        ("target GPUs", "With the fix, the unit test finished.", True, False),
        ("target GPUs", "With the fix, the request still failed.", True, False),
        ("target GPUs", "With the fix, the request should complete.", True, False),
    ],
)
def test_focus_keeps_same_request_hardware_recovery_without_benchmark(
    tmp_path, monkeypatch, device, result, dated, selected
):
    from sage_vllm_daily.operators.search.reportability import reverted_hardware_recovery

    body = f"On {device}, reverting only the production change caused a timeout. {result}"
    rid = record(1)
    row = {
        "record_id": rid,
        "title": "Fix a deadlock in the request path",
        **editorial.make_segments(
            body,
            REPO,
            2_000,
            source_complete=True,
            response_id="github:response:000001",
            source_field="/items/0/body",
        ),
    }
    original = ShortlistDecision(
        status="selected",
        reason="原来请求超时，修复后请求完成。",
        input_sha256="0" * 64,
        citations=[editorial._citation(row, segment["id"]) for segment in row["segments"]],
    )
    calls = []

    def ask(*args):
        calls.append(args)
        return focus.FocusReply(
            focus=[],
            reserve=[
                focus.Reserve(
                    id="p1",
                    reason="基线挂起，修复后请求完成，但缺少量化吞吐。",
                )
            ],
        )

    monkeypatch.setattr(focus, "_ask", ask)
    result, _ = focus.focus_shortlist(
        [row],
        {rid: original},
        ModelConfig("https://example.com", "test"),
        tmp_path,
        read_source=lambda *_: body,
        recovery_proof=lambda cite: dated and reverted_hardware_recovery(cite.quote),
    )
    assert len(calls) == 1
    assert result[rid].status == ("selected" if selected else "reserve")
    audit = json.loads((tmp_path / "shortlist-focus.json").read_bytes())
    assert (rid in audit.get("confirmed_hardware_recoveries", {})) == selected


@pytest.mark.parametrize(
    ("source", "current", "selected"),
    [
        (
            "The loader skips redundant copies when its iterator owns the returned buffer.",
            True,
            True,
        ),
        (
            "Eligible model runners skip the repeated host synchronization and keep the counter on the device.",
            True,
            True,
        ),
        (
            "The mock loader skips redundant copies when its iterator owns the returned buffer.",
            True,
            False,
        ),
        (
            "The loader will skip redundant copies when its iterator owns the returned buffer.",
            True,
            False,
        ),
        ("The loader skips redundant copies in the weight path.", True, False),
        (
            "The loader skips redundant copies when its iterator owns the returned buffer.",
            False,
            False,
        ),
        (
            "The loader adds an optional device kernel when the checkpoint declares a new quantization format.",
            True,
            False,
        ),
        (
            "Backport of #2. The loader skips redundant copies when its iterator owns the returned buffer.",
            True,
            False,
        ),
    ],
)
def test_focus_keeps_dated_runtime_work_without_requiring_measurements(
    tmp_path, monkeypatch, source, current, selected
):
    rid = record(1)
    row = {
        "record_id": rid,
        "title": "Change runtime path",
        **editorial.make_segments(
            source,
            REPO,
            1000,
            source_complete=True,
            response_id="github:response:000001",
            source_field="/items/0/body",
        ),
    }
    decision = ShortlistDecision(
        status="selected",
        reason="符合条件的运行路径跳过重复拷贝，原生设备验证尚未完成。",
        citations=[editorial._citation(row, row["segments"][0]["id"])],
        input_sha256="0" * 64,
    )
    calls = []

    def ask(*args):
        calls.append(args)
        return focus.FocusReply(
            focus=[],
            reserve=[
                focus.Reserve(
                    id="p1",
                    reason="运行路径省去重复拷贝，但未测量端到端性能。",
                )
            ],
        )

    monkeypatch.setattr(focus, "_ask", ask)
    result, _ = focus.focus_shortlist(
        [row],
        {rid: decision},
        ModelConfig("https://example.com", "test"),
        tmp_path,
        read_source=lambda *_: source,
        current_body=lambda cite: current and cite.source_field == "/items/0/body",
    )
    assert len(calls) == 1
    assert result[rid].status == ("selected" if selected else "reserve")
    audit = json.loads((tmp_path / "shortlist-focus.json").read_bytes())
    assert (rid in audit.get("confirmed_runtime_removals", {})) == selected
    if selected:
        assert result[rid].reason == decision.reason
        assert result[rid].citations[0].quote == source


@pytest.mark.parametrize(
    "additional_observation",
    [
        "",
        "We served the same model on an A3 with this fix. All requests completed.",
    ],
)
def test_focus_unrun_target_recovery_holds_without_retry(
    tmp_path, monkeypatch, additional_observation
):
    pending_validation = (
        "The unit tests themselves were **not** executed on the authoring machine.\n"
        "Manual end-to-end reproduction of the original report still needs NPU hardware "
        "and is left to the maintainers."
    )
    excerpts = {"e1": (0, pending_validation)}
    if additional_observation:
        excerpts["e2"] = (len(pending_validation) + 2, additional_observation)
    sources = {
        key: ScreenCitation(
            segment_id=key,
            quote=quote,
            start=offset,
            end=offset + len(quote),
            sha256=hashlib.sha256(quote.encode()).hexdigest(),
            response_id="github:response:000001",
            source_field="/items/0/body",
        )
        for key, (offset, quote) in excerpts.items()
    }
    lead = focus.Lead(
        id="p1",
        category="workload",
        evidence=["e1"],
        reason="同步缓存加载修复了读到空页的问题，但端到端 NPU 复现仍待夜间验证。",
    )
    raw = focus.FocusReply(focus=[lead], reserve=[])
    attempts = []

    def ask(*args):
        attempts.append(args)
        return raw

    monkeypatch.setattr(focus, "_ask", ask)
    config = ModelConfig("https://example.com", "test")
    payload = {"candidates": [{"id": "p1"}]}
    records, by_id = {"p1": record(1)}, {"p1": sources}
    actual, key, errors, checks = focus._focus_batch(config, tmp_path, payload, records, by_id, [])
    assert len(attempts) == 1
    assert not errors and not checks
    if additional_observation:
        assert actual == raw
    else:
        assert not actual.focus
        assert [(item.id, item.reason, item.evidence) for item in actual.reserve] == [
            (lead.id, lead.reason, lead.evidence)
        ]
        assert actual.evidence_audit["unverified_workloads"] == ["p1"]

    # Receipts saved before this check must be normalized using the same sources.
    (tmp_path / f"shortlist-focus-{key}.json").write_text(raw.model_dump_json(), encoding="utf-8")
    replayed, _, _, _ = focus._focus_batch(config, tmp_path, payload, records, by_id, [])
    assert replayed == actual
    assert len(attempts) == 1


@pytest.mark.parametrize("inherited_heading", [True, False])
def test_reportability_excludes_inherited_metrics_but_keeps_current_measurements(inherited_heading):
    from sage_vllm_daily.operators.search.reportability import _comparison_segments

    heading = "### Benchmark (from #1234)" if inherited_heading else "### Prior motivation"
    credit = "" if inherited_heading else "\nThe results are copied below.\n"
    body = (
        f"{heading}\n\n| Service latency | baseline | patch |\n| --- | --- | --- |\n"
        f"| Original workload | 140 ms | 90 ms |\n{credit}\n"
        "### Current service retest\n\n"
        "| Service latency | baseline | patch |\n| --- | --- | --- |\n"
        "| New workload | 130 ms | 105 ms |\n"
    )
    split = body.index("| Service latency") if inherited_heading else 0
    comparisons = _comparison_segments(
        body, [{"kind": "verification", "text": body[split:], "start": split}]
    )
    assert len(comparisons) == 1
    assert "105 ms" in comparisons[0][2]["text"]
    assert "90 ms" not in comparisons[0][2]["text"]


@pytest.mark.parametrize(
    "prior_scope", ["earlier_heading", "older_bullet", "backreference", "equivalent"]
)
def test_archive_excludes_explicitly_superseded_run_without_losing_current_scope(prior_scope):
    from sage_vllm_daily.operators.search.reportability import _comparison_segments

    old = "| Latency | Baseline | PR |\n| --- | --- | --- |\n| Service | 600 ms | 500 ms |\n"
    current = "| Latency | Baseline | PR |\n| --- | --- | --- |\n| Service | 400 ms | 300 ms |\n"
    if prior_scope == "earlier_heading":
        historical = (
            "### Earlier device runs\n\nRuns used a prior build before the rebase and without the second commit.\n\n"
            + old
        )
    elif prior_scope == "older_bullet":
        historical = (
            "- **End to end on an earlier revision; current c10d path still needs an e2e run.**\n\n"
            f"{old}\n  A later summary of the same run lists 500 ms.\n"
        )
    elif prior_scope == "backreference":
        historical = (
            "### Device validation\n\n"
            + old
            + "\nThe serving comparison predates the rebase. Post-rebase service has not been benchmarked.\n"
        )
    else:
        historical = (
            "### Earlier device runs\n\nMeasured before the rebase, same kernel code.\n\n" + old
        )
    body = f"## Validation\n\n{historical}\n### Current local comparison\n\n{current}"
    matches = _comparison_segments(body, [{"kind": "verification", "text": body, "start": 0}])
    quotes = [comparison["text"] for _, _, comparison in matches]
    assert any("300 ms" in text for text in quotes)
    assert any("500 ms" in text for text in quotes) == (prior_scope == "equivalent")


@pytest.mark.parametrize(
    "variant", ["matched", "different_load", "repeated", "late", "earlier_revision"]
)
def test_archive_serving_log_requires_exact_current_pair(variant):
    from sage_vllm_daily.operators.search import reportability
    from sage_vllm_daily.retrieval.contracts import ShortlistDecision

    def log(rate, tokens):
        return (
            "```text\n============ Serving Benchmark Result ============\n"
            "Successful requests: 32\nFailed requests: 0\nMaximum request concurrency: 1\n"
            f"Total input tokens: {tokens}\nTotal generated tokens: 32768\n"
            f"Output token throughput (tok/s): {rate}\n```\n"
        )

    body = (
        "## Overview\n\nReuse the decoded buffer on each request.\n\n## Validation\n\n"
        "```bash\nvllm bench serve --model example/Example-8B --max-concurrency 1 --num-prompts 32\n```\n\n"
        f"Main:\n{log('85.55', 8192)}\nPR:\n{log('91.51', 8193 if variant == 'different_load' else 8192)}"
    )
    if variant == "repeated":
        body += f"\nUnlabeled rerun:\n{log('92.12', 8192)}"
    if variant == "earlier_revision":
        body += "\nThese measurements were not from this PR.\n"
    rid = record(1)
    row = {
        "record_id": rid,
        "title": "Reuse the decoded buffer",
        **editorial.make_segments(
            body,
            REPO,
            3000,
            source_complete=True,
            response_id="github:response:000001",
            source_field="/body",
        ),
    }

    def read_source(response, field):
        if field == "/body":
            return body
        assert field == "/updated_at"
        return "2026-11-05T01:00:00Z" if variant == "late" else "2026-11-04T23:00:00Z"

    class SavedAnswer:
        def run(self, inputs, phase, *, rules):
            assert variant == "matched" and phase == "shortlist-reportability"
            [packet] = inputs
            prompt, check = rules
            assert reportability.SERVING_LOG_RULES in prompt
            segments = {segment["id"]: segment for segment in packet["segments"]}
            for name, label in (
                ("setup", "vllm bench serve"),
                ("before", "85.55"),
                ("after", "91.51"),
            ):
                excerpt = segments[f"comparison-{name}"]
                assert label in excerpt["text"] == body[excerpt["start"] : excerpt["end"]]
                assert len(excerpt["text"]) <= reportability.MAX_EXCERPT_CHARS
            answer = {"id": "p1", "status": "selected", "reason": "同负载下输出吞吐上升。"}
            with pytest.raises(ValueError, match="Both sides"):
                check(packet, {**answer, "evidence": ["comparison-after"]})
            return {
                rid: check(
                    packet, {**answer, "evidence": ["comparison-before", "comparison-after"]}
                )
            }

    prior = ShortlistDecision(
        status="reserve", reason="暂无实测对照。", input_sha256=editorial.digest(row)
    )
    added, audit = reportability.recheck_reportability(
        SavedAnswer(),
        [row],
        {rid: prior},
        read_source,
        shortlist._validate,
        cutoff=NOW,
    )
    assert list(added) == ([rid] if variant == "matched" else [])
    assert audit.get("serving_log_reviewed", []) == list(added)


@pytest.mark.parametrize("late_service", [False, True])
def test_archive_budget_prefers_observed_workload_and_audits_body_date(monkeypatch, late_service):
    from types import SimpleNamespace

    from sage_vllm_daily.operators.search import reportability

    bodies = {
        "a": "## Validation\n\nServing throughput rose from 20 tok/s to 25 tok/s.",
        "b": "## Validation\n\nServing throughput rose from 20 tok/s to 25 tok/s at concurrency 16.",
    }
    rows = [
        {
            "record_id": record(index),
            "title": "Change the request path",
            "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
            "body_source": {"response_id": name, "source_field": "/body"},
        }
        for index, (name, body) in enumerate(bodies.items(), 1)
    ]
    decisions = {
        row["record_id"]: SimpleNamespace(status="reserve", outcome="judged", reason="")
        for row in rows
    }

    def read_source(response, field):
        if field == "/updated_at":
            return (
                "2026-11-05T01:00:00Z"
                if late_service and response == "b"
                else "2026-11-04T23:00:00Z"
            )
        return bodies[response]

    def run(items, phase, *, rules):
        assert phase == "shortlist-reportability"
        assert [row["record_id"] for row in items] == [record(2)]
        assert "concurrency 16" in items[0]["segments"][0]["text"]
        return {}

    monkeypatch.setattr(reportability, "MAX_RECHECK", 1)
    accepted, audit = reportability.recheck_reportability(
        SimpleNamespace(run=run),
        rows,
        decisions,
        read_source,
        None,
        cutoff=NOW,
    )
    assert accepted == {}
    assert audit["reviewed"] == [record(2)]
    assert audit["budget_stopped"] == [record(1)]
    assert audit["updated_after_cutoff"] == ([record(2)] if late_service else [])


def test_partial_batch_preserves_valid_decision_and_retries_only_missing(tmp_path, monkeypatch):
    model = editorial.CompactScreen(ModelConfig("https://example.com", "test"), tmp_path)
    rows = [
        {
            "record_id": record(i),
            "title": f"PR {i}",
            **editorial.make_segments(RUNTIME, REPO, 1000, source_complete=True),
        }
        for i in (1, 2)
    ]
    attempts = []

    def call(batch, phase, prompt):
        attempts.append([row["record_id"] for row in batch])
        if len(attempts) == 2:
            assert "每个候选 ID 在 decisions 数组中恰好出现一次" in prompt
            assert '"p1": "回执缺失或 ID 重复"' in prompt
        row = rows[0]
        return {
            record(1): {
                "id": "p1",
                "verdict": "relevant",
                "reason": "去掉同步",
                "evidence": row["segments"][0]["id"],
                "object": "内核",
                "action": "融合",
            }
        }

    monkeypatch.setattr(model, "_call", call)
    result = model.run(rows, "initial")
    assert attempts == [[record(1), record(2)], [record(2)]]
    assert set(result) == {record(1)}
    cited = result[record(1)]["citations"][0]
    assert RUNTIME[cited["start"] : cited["end"]] == cited["quote"]
    assert hashlib.sha256(cited["quote"].encode()).hexdigest() == cited["sha256"]
    attempts.clear()
    assert model.run(rows, "initial") == result
    assert attempts == [[record(2)], [record(2)]]


def test_screen_resume_keeps_unique_archive_ids_and_rebinds_cached_receipt(tmp_path, monkeypatch):
    def github(_request):
        return httpx.Response(
            200, json={"total_count": 1, "incomplete_results": False, "items": [item(1, RUNTIME)]}
        )

    attempts = []

    def call(self, batch, phase, _prompt):
        attempts.append(phase)
        return {
            record(1): {
                "id": "p1",
                "verdict": "relevant",
                "reason": "去掉同步",
                "evidence": batch[0]["segments"][0]["id"],
                "object": "内核",
                "action": "融合",
            }
        }

    monkeypatch.setattr(editorial.CompactScreen, "_call", call)
    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=[REPO], discovery_scope="merged")],
    )
    config = ModelConfig("https://example.com", "test")
    with httpx.Client(transport=httpx.MockTransport(github)) as client:
        plans = [
            planning.prepare_daily_collection(
                request,
                tmp_path,
                input_policy=editorial.POLICY_V2,
                config=config,
                client=client,
                now=lambda: NOW,
            )[1]
            for _ in range(2)
        ]
    assert attempts == ["initial"]
    old, new = (plan["receipts"][0]["citations"][0] for plan in plans)
    assert old["quote"] == new["quote"]
    assert old["response_id"] != new["response_id"]
    index = [json.loads(line) for line in (tmp_path / "raw/index.jsonl").read_text().splitlines()]
    assert {row["response_id"] for row in index} == {old["response_id"], new["response_id"]}
    assert len({row["query_id"] for row in index}) == len(index) == 2


@pytest.mark.parametrize("policy", editorial.EDITORIAL_POLICIES)
@pytest.mark.parametrize("invalid_cache", ["citation", "json", "utf8"])
def test_invalid_editorial_cache_is_quarantined_and_recovers_with_bounded_retry(
    tmp_path, monkeypatch, policy, invalid_cache
):
    row = {
        "record_id": record(1),
        "title": "Fuse two kernels",
        **editorial.make_segments(RUNTIME, REPO, 1000, source_complete=True),
    }
    config = ModelConfig("https://example.com", "test")
    attempts, fabricated = [], False

    def call(self, batch, phase, prompt):
        attempts.append(phase)
        return {
            record(1): {
                "id": "p1",
                "verdict": "relevant",
                "reason": "去掉同步",
                "evidence": "s999" if fabricated else row["segments"][0]["id"],
                "object": "内核",
                "action": "融合",
            }
        }

    monkeypatch.setattr(editorial.CompactScreen, "_call", call)
    expected = editorial.CompactScreen(config, tmp_path, policy).run([row], "initial")
    (path,) = tmp_path.glob("initial-item-*.json")
    raw = json.loads(path.read_bytes())
    raw["evidence"] = "s999"
    bad_bytes = {
        "citation": json.dumps(raw, ensure_ascii=False, indent=3).encode(),
        "json": b'{"broken":',
        "utf8": b"\xff\xfe{",
    }[invalid_cache]
    path.write_bytes(bad_bytes)
    fabricated = True
    attempts.clear()
    model = editorial.CompactScreen(config, tmp_path, policy)
    assert model.run([row], "initial") == {}
    assert attempts == ["initial", "initial"]
    assert model.cache_hits == 0
    assert not path.exists()
    quarantine = path.with_name(f"{path.stem}.invalid-{hashlib.sha256(bad_bytes).hexdigest()}.json")
    assert quarantine.read_bytes() == bad_bytes
    failure = json.loads(path.with_suffix(".failed.json").read_bytes())
    assert failure["kind"] == "invalid_cached_reply"
    assert failure["quarantined_checkpoint"] == quarantine.name
    assert model.validation_failures[0] == failure

    fabricated = False
    attempts.clear()
    recovered = editorial.CompactScreen(config, tmp_path, policy)
    assert recovered.run([row], "initial") == expected
    assert attempts == ["initial"]
    attempts.clear()
    reused = editorial.CompactScreen(config, tmp_path, policy)
    assert reused.run([row], "initial") == expected
    assert not attempts
    assert reused.cache_hits == 1
    assert quarantine.read_bytes() == bad_bytes


def test_shortlist_retry_records_the_model_judgment_separately_from_validation(
    tmp_path, monkeypatch
):
    body = "## Overview\n\n" + RUNTIME + "\n\n## Validation\n\nCompared on the same load."
    row = {
        "record_id": record(1),
        "title": "Fuse two kernels",
        **editorial.make_segments(body, REPO, 1000, source_complete=True),
    }

    def call(self, batch, phase, prompt):
        evidence = row["segments"][0]["id"]
        corrected = "上一轮问题" in prompt
        return {
            record(1): {
                "id": "p1",
                "impact": "material",
                "support": "direct",
                "novelty": "independent",
                "reason": "融合内核去掉同步",
                "evidence": [evidence] if corrected else [evidence, "s02", "s03", "s04"],
            }
        }

    model = editorial.CompactScreen(ModelConfig("https://example.com", "test"), tmp_path)
    monkeypatch.setattr(editorial.CompactScreen, "_call", call)
    result = model.run([row], "shortlist", rules=(shortlist.PROMPT, shortlist._validate_assessment))
    (failure,) = model.validation_failures
    assert failure["kind"] == "invalid_reply"
    assert "evidence" in failure["detail"]
    assert failure["model_reply"]["impact"] == "material"
    assert result[record(1)].status == "selected"


def test_shortlist_retry_moves_measurement_readings_to_the_citation(tmp_path, monkeypatch):
    from sage_vllm_daily.operators.search.reportability import PROMPT

    row = {
        "record_id": record(1),
        "title": "Skip redundant requests",
        **editorial.make_segments(
            "In the high-concurrency benchmark, latency fell by 5%.",
            REPO,
            1000,
            source_complete=True,
        ),
    }
    calls = []

    def call(self, batch, phase, prompt):
        calls.append(prompt)
        reason = "高并发下请求延迟下降 5%" if len(calls) == 1 else "高并发下请求延迟下降"
        return {
            record(1): {
                "id": "p1",
                "status": "selected",
                "reason": reason,
                "evidence": [row["segments"][0]["id"]],
            }
        }

    monkeypatch.setattr(editorial.CompactScreen, "_call", call)
    model = editorial.CompactScreen(ModelConfig("https://example.com", "test"), tmp_path)
    result = model.run([row], "shortlist-reportability", rules=(PROMPT, shortlist._validate))
    assert len(calls) == 2
    assert "把百分比、耗时和前后计数留在引文中" in calls[-1]
    assert result[record(1)].reason == "高并发下请求延迟下降"
    assert "5%" in result[record(1)].citations[0].quote


def test_shortlist_passes_verified_increment_to_focus_when_mechanism_was_reported():
    row = {
        "record_id": record(1),
        **editorial.make_segments(RUNTIME, REPO, 1000, source_complete=True),
    }
    reply = {
        "id": "p1",
        "impact": "material",
        "support": "direct",
        "novelty": "repeated",
        "reason": "旧机制已有报道，本次补充运行验证",
        "evidence": [row["segments"][0]["id"]],
    }
    assert shortlist._validate_assessment(row, reply).status == "deferred"
    row["shortlist_context"] = {"prior": {"status": "increment"}}
    original = shortlist._validate_assessment(row, reply)
    assert original.status == "selected"
    numeric = {**reply, "reason": "可用显存按 2 MB 取整，修复后扩大缓存容量"}
    recovered = shortlist._validate_assessment(row, numeric)
    assert recovered.status == "selected"
    assert recovered.citations == original.citations
    focus.check_reason(recovered.reason)
    with pytest.raises(ValueError, match="Unknown or repeated"):
        shortlist._validate_assessment(row, {**numeric, "evidence": ["unavailable"]})
    local = {**reply, "impact": "local", "novelty": "independent"}
    assert shortlist._validate_assessment(row, local).status == "deferred"
    row["shortlist_context"]["prior"]["evidence"] = original.citations[0].model_dump()
    assert shortlist._validate_assessment(row, local).status == "selected"
    assert (
        shortlist._validate_assessment(row, {**local, "novelty": "repeated"}).status == "selected"
    )
    row["shortlist_context"]["prior"]["status"] = "review"
    assert shortlist._validate_assessment(row, local).status == "deferred"


def test_shortlist_sends_cited_material_change_with_partial_support_to_final_review():
    row = {
        "record_id": record(1),
        **editorial.make_segments(RUNTIME, REPO, 1000, source_complete=True),
    }
    evidence = row["segments"][0]["id"]
    draft = {
        "id": "p1",
        "impact": "material",
        "support": "partial",
        "novelty": "independent",
        "reason": "跑分使用了联合版本，无法归因",
        "evidence": [evidence],
    }
    decision = shortlist._validate_assessment(row, draft)
    assert decision.status == "selected"
    assert decision.reason == draft["reason"]
    assert decision.citations[0].quote == row["segments"][0]["text"]
    assert (
        shortlist._validate_assessment(row, {**draft, "novelty": "repeated"}).status == "deferred"
    )
    assert shortlist._validate_assessment(row, {**draft, "impact": "local"}).status == "reserve"
    assert shortlist._validate_assessment(row, {**draft, "evidence": []}).status == "reserve"
    with pytest.raises(ValueError, match="Unknown or repeated"):
        shortlist._validate_assessment(row, {**draft, "evidence": ["unknown"]})


@pytest.mark.parametrize(
    "invalid_focus",
    [
        "missing_pr",
        "unselected_duplicate_target",
        "both_qualify",
        "confirmed_reserve",
        "archived_recheck",
    ],
)
def test_high_value_shortlist_controls_full_fetch_and_survives_replay(
    tmp_path, monkeypatch, invalid_focus
):
    seen = []
    shortlist_phases = []
    items = [item(i, RUNTIME) for i in (1, 2, 3, 4, 5)]
    docs = "Update examples only. No runtime file was edited."
    items[3] = item(4, docs)
    recheck = invalid_focus == "archived_recheck"
    measured = (
        RUNTIME + "\n\n## Validation\n\nOn the fallback path, startup fell from 260.8 s to 171.0 s."
    )
    if recheck:
        items[1] = item(2, measured)
    blocker = "The server exited at startup with token-ID-only serving enabled. Fix startup."
    items.append(item(6, blocker))

    def github(request):
        path = request.url.path
        seen.append(path)
        if path == "/search/issues":
            return httpx.Response(
                200, json={"total_count": len(items), "incomplete_results": False, "items": items}
            )
        if path in {f"/repos/{REPO}/pulls/{number}" for number in (1, 2, 4, 6)}:
            number = int(path.rsplit("/", 1)[-1])
            return httpx.Response(
                200, json=detail(number, {2: measured, 4: docs, 6: blocker}.get(number, RUNTIME))
            )
        return httpx.Response(200, json=[])

    def call(self, batch, phase, prompt, *, context=None):
        answers = {}
        if phase.startswith("shortlist"):
            shortlist_phases.append((phase, [row["record_id"] for row in batch]))
        for index, row in enumerate(batch, 1):
            rid = row["record_id"]
            evidence = row["segments"][-1]["id"]
            if phase == "shortlist":
                if rid == record(5):
                    continue
                answers[rid] = {
                    "id": f"p{index}",
                    "impact": {record(1): "material", record(3): "unclear"}.get(rid, "local"),
                    "support": "partial" if rid == record(3) else "direct",
                    "novelty": "independent",
                    "reason": "有证据的同日取舍",
                    "evidence": [evidence],
                }
            elif phase == "shortlist-blocker":
                assert rid == record(6)
                answers[rid] = {
                    "id": f"p{index}",
                    "reason": "有证据的取材判断",
                    "evidence": [evidence],
                    "status": "selected",
                }
            elif phase == "shortlist-reportability":
                assert rid == record(2)
                answers[rid] = {
                    "id": f"p{index}",
                    "reason": "回退配置的实际启动时间减少。",
                    "evidence": ["comparison-1"],
                    "status": "selected",
                }
            else:
                answers[rid] = {
                    "id": f"p{index}",
                    "verdict": "irrelevant" if rid == record(4) else "relevant",
                    "reason": "相关性判断",
                    "evidence": evidence,
                    "object": "内核",
                    "action": "融合",
                }
        return answers

    focus_attempts = []

    def ask_focus(config, payload, correction, calls):
        assert "max_full_fetch" not in payload
        candidates = payload["candidates"]
        by_record = {row["record_id"]: row for row in candidates}
        retry_id = record(1) if invalid_focus == "missing_pr" else record(6)
        assert set(by_record) == ({retry_id} if correction else {record(1), record(6)})
        if record(6) in by_record:
            assert "confirmed_priority" in by_record[record(6)]
        focus_attempts.append(correction)
        entries = [{"id": row["id"], "reason": "留在候补"} for row in candidates]
        if correction and invalid_focus == "missing_pr":
            assert "缺少有效候选回执" in correction
            return focus.FocusReply.model_validate({"focus": [], "reserve": entries})
        if not correction and invalid_focus == "unselected_duplicate_target":
            # A duplicate cannot rely on a PR that is also held in reserve.
            entries[1]["covered_by"] = entries[0]["id"]
            return focus.FocusReply.model_validate({"focus": [], "reserve": entries})
        picks = (
            entries
            if correction
            else {
                "both_qualify": entries,
                "confirmed_reserve": entries[:1],
            }.get(invalid_focus, entries[1:])
        )
        return focus.FocusReply.model_validate(
            {
                "focus": [{**entry, "category": "resource", "evidence": ["e1"]} for entry in picks],
                "reserve": [
                    entry
                    for entry in entries
                    if entry not in picks and invalid_focus != "missing_pr"
                ],
            }
        )

    monkeypatch.setattr(editorial.CompactScreen, "_call", call)
    monkeypatch.setattr(focus, "_ask", ask_focus)
    req = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=[REPO], discovery_scope="merged")],
    )
    root = tmp_path / "plan"
    expected = {
        "both_qualify": [record(1), record(6)],
        "confirmed_reserve": [record(1)],
        "archived_recheck": [record(2), record(6)],
    }.get(invalid_focus, [record(6)])
    with httpx.Client(transport=httpx.MockTransport(github)) as client:
        selected, plan = planning.prepare_daily_collection(
            req,
            root,
            config=ModelConfig("https://example.com", "test"),
            client=client,
            now=lambda: NOW,
            input_policy=editorial.POLICY_V2,
            shortlist_high_value=True,
            recheck_archived=recheck,
        )
        # Unknown search completeness needs a bounded detail check before excluding PR 4.
        assert seen == ["/search/issues", f"/repos/{REPO}/pulls/4"]
        assert set(plan["high_value_shortlist"]["relevance_retained"]) == {
            record(i) for i in (1, 2, 3, 5, 6)
        }
        if invalid_focus in {"unselected_duplicate_target", "missing_pr"}:
            assert len(focus_attempts) == 2 and focus_attempts[1]
        else:
            assert focus_attempts == [""]
        assert plan["high_value_shortlist"]["before_focus"] == [record(1), record(6)]
        assert shortlist_phases == [
            ("shortlist", [record(i) for i in (1, 2, 3, 5, 6)]),
            ("shortlist", [record(5)]),
            ("shortlist-blocker", [record(6)]),
            *([("shortlist-reportability", [record(2)])] if recheck else []),
        ]
        assert selected.sources[0].selected_records == expected
        if recheck:
            assert plan["high_value_shortlist"]["reportability_recheck"]["added"] == [record(2)]
        staging = tmp_path / "staging"
        bundle = collect_github(selected, staging, client=client, reuse_roots=[root])
    assert {path for path in seen if "/pulls/" in path and path.rsplit("/", 1)[-1].isdigit()} == {
        f"/repos/{REPO}/pulls/{rid.rsplit(':', 1)[-1]}" for rid in [*expected, record(4)]
    }
    saved = save_collection(bundle, staging, tmp_path / "saved")
    archived = replay_collection(saved)
    assert {r.record_id for r in archived.records} == set(expected)
    receipts = {r.record_id: r for r in archived.request.sources[0].screening_receipts}
    assert receipts[record(1)].shortlist.status == (
        "selected" if record(1) in expected else "reserve"
    )
    assert receipts[record(2)].verdict == "relevant"
    assert receipts[record(2)].shortlist.status == ("selected" if recheck else "deferred")
    assert receipts[record(3)].shortlist.status == "reserve"
    assert receipts[record(4)].shortlist is None
    assert receipts[record(5)].shortlist.outcome == "failed"
    diagnostics = report_diagnostics(archived, saved, plan["verdicts"])
    if not recheck:
        assert "高价值初选" in next(r.reason for r in diagnostics if r.record_id == record(2))


def test_merged_planner_reviews_patch_and_excludes_only_verified_duplicate(tmp_path, monkeypatch):
    query = [item(1, ""), item(2, BACKPORT), item(4, RUNTIME)]
    seen = []

    def github(request):
        path = request.url.path
        seen.append(path)
        if path == "/search/issues":
            return httpx.Response(
                200,
                json={
                    "total_count": len(query),
                    "incomplete_results": False,
                    "items": query,
                },
            )
        if path == f"/repos/{REPO}/pulls/1/files":
            return httpx.Response(
                200,
                json=[{"filename": "vllm/kernel.py", "patch": "+fused_kernel()\n- wait_stream()"}],
            )
        if path == f"/repos/{REPO}/pulls/1":
            return httpx.Response(200, json=detail(1, ""))
        if path == f"/repos/{REPO}/pulls/2":
            return httpx.Response(200, json=detail(2, BACKPORT))
        if path == f"/repos/{REPO}/pulls/4":
            return httpx.Response(200, json=detail(4, RUNTIME))
        return httpx.Response(200, json=[])

    def call(self, batch, phase, prompt):
        result = {}
        for index, row in enumerate(batch, 1):
            rid = row["record_id"]
            segment = row["segments"][-1]
            if phase == "history":
                result[rid] = {
                    "id": f"p{index}",
                    "status": "duplicate",
                    "reason": "同一工作",
                    "prior": "h1",
                    "evidence": segment["id"],
                }
            else:
                result[rid] = {
                    "id": f"p{index}",
                    "verdict": "relevant",
                    "reason": "去掉同步",
                    "object": "内核",
                    "action": "融合",
                    "evidence": segment["id"],
                }
        return result

    monkeypatch.setattr(editorial.CompactScreen, "_call", call)
    history = tmp_path / "history.json"
    history.write_text(
        json.dumps(
            [
                {"record_id": record(3), "day": "2026-11-02", "summary": "融合两个内核"},
                {"record_id": record(4), "day": "2026-11-02", "summary": "融合两个内核"},
                {"record_id": record(1), "day": DAY.isoformat(), "summary": "当日报告不参与对照"},
            ]
        ),
        encoding="utf-8",
    )
    req = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=[REPO], discovery_scope="merged")],
    )
    root = tmp_path / "plan"
    with httpx.Client(transport=httpx.MockTransport(github)) as client:
        selected, plan = planning.prepare_daily_collection(
            req,
            root,
            config=ModelConfig("https://example.com", "test"),
            client=client,
            now=lambda: NOW,
            input_policy=editorial.POLICY,
            history_path=history,
        )
    source = selected.sources[0]
    receipts = {r.record_id: r for r in source.screening_receipts}
    assert source.selected_records == [record(1), record(4)]
    assert receipts[record(1)].stage == "bounded_review"
    assert receipts[record(1)].citations[0].source_field == "/0/patch"
    assert receipts[record(2)].verdict == "relevant"
    assert receipts[record(2)].report_selection.status == "duplicate"
    assert receipts[record(4)].report_selection.status == "review"
    assert len(plan["editorial"]["initial_verdicts"]) == 3
    assert plan["editorial"]["history_count"] == 2

    staging = tmp_path / "staging"
    with httpx.Client(transport=httpx.MockTransport(github)) as client:
        bundle = collect_github(selected, staging, client=client, reuse_roots=[root])
    saved = save_collection(bundle, staging, tmp_path / "saved")
    archived = replay_collection(saved)
    assert {r.record_id for r in archived.records} == {record(1), record(4)}
    diagnostics = report_diagnostics(archived, saved, plan["verdicts"])
    # The retained comparison source also proves the excluded PR's merge date.
    assert record(2) not in {row.record_id for row in diagnostics}
    inventory = merged_pr_inventory(archived, saved, snapshot_v1(archived), plan["verdicts"])
    excluded = next(row for row in inventory if row.pr_number == 2)
    assert excluded.exclusion_reason == receipts[record(2)].report_selection.reason


@pytest.mark.parametrize(
    ("files", "changed_files", "paginated", "excludes"),
    [
        ([{"filename": "docs/guide.md", "status": "modified"}], 1, False, True),
        ([{"filename": "docs/guide.md", "status": "modified"}], 2, False, False),
        ([{"filename": "docs/guide.md", "status": "modified"}], 1, True, False),
        (
            [
                {
                    "filename": "docs/guide.md",
                    "status": "renamed",
                    "previous_filename": "vllm/core.py",
                }
            ],
            1,
            False,
            False,
        ),
        (
            [
                {
                    "filename": "vllm/api.py",
                    "status": "modified",
                    "patch": "@@ -1 +1 @@\n-x\n+y",
                    "additions": 1,
                    "deletions": 1,
                }
            ],
            1,
            False,
            True,
        ),
        (
            [
                {
                    "filename": "vllm/api.py",
                    "status": "modified",
                    "patch": "@@ -1 +1 @@\n-x\n+y",
                    "additions": 2,
                    "deletions": 1,
                }
            ],
            1,
            False,
            False,
        ),
    ],
)
def test_v2_truncated_body_requires_complete_file_scope(
    tmp_path, monkeypatch, files, changed_files, paginated, excludes
):
    body = "Update the API example. " + "Example output. " * 500

    def github(request):
        if request.url.path == "/search/issues":
            return httpx.Response(
                200, json={"total_count": 1, "incomplete_results": False, "items": [item(1, body)]}
            )
        if request.url.path.endswith("/files"):
            headers = {"Link": f'<{request.url}&page=2>; rel="next"'} if paginated else {}
            return httpx.Response(200, json=files, headers=headers)
        return httpx.Response(200, json={**detail(1, body), "changed_files": changed_files})

    def call(self, batch, phase, prompt):
        row = batch[0]
        return {
            record(1): {
                "id": "p1",
                "verdict": "irrelevant",
                "reason": "仅改动示例",
                "evidence": row.get("file_scope", [row["segments"][0]["id"]])[0],
                "scope": "files" if phase == "bounded_review" else "",
            }
        }

    monkeypatch.setattr(editorial.CompactScreen, "_call", call)
    req = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=[REPO], discovery_scope="merged")],
    )
    with httpx.Client(transport=httpx.MockTransport(github)) as client:
        selected, plan = planning.prepare_daily_collection(
            req,
            tmp_path,
            config=ModelConfig("https://example.com", "test"),
            client=client,
            now=lambda: NOW,
            input_policy=editorial.POLICY_V2,
        )
    receipt = selected.sources[0].screening_receipts[0]
    assert receipt.excludes == excludes
    assert receipt.policy_version == editorial.POLICY_V2
    assert plan["editorial"]["initial_verdicts"][0]["verdict"] == "uncertain"
    assert plan["editorial"]["review_responses"] == 2
    if excludes:
        assert receipt.stage == "bounded_review"
        assert receipt.material_state == "complete"
        assert receipt.citations[0].source_field == "/0/filename"
        assert receipt.citations[0].quote == files[0]["filename"]
        if files[0].get("patch"):
            assert receipt.citations[1].quote == files[0]["patch"]


def test_v2_history_cites_the_exact_delta_and_rejects_already_reported_body():
    body = "New TP8 run: TPOT 7.95 ms."
    row = {
        "record_id": record(1),
        **editorial.make_segments(body, REPO, 1000, source_complete=True),
    }
    prior = editorial.PriorWork(
        record_id=record(1),
        day="2026-10-30",
        summary="双节点计时仍待补充。",
    )
    reply = {
        "id": "p1",
        "status": "increment",
        "reason": "新增测量",
        "claims": [
            {
                "evidence": row["segments"][0]["id"],
                "quote": "TPOT 7.95 ms",
                "prior": "h1",
                "prior_quote": "双节点计时仍待补充",
                "relation": "new",
                "delta": "TP8 的 TPOT 测得 7.95 毫秒",
            }
        ],
    }
    compared = editorial._comparison_row(row, [prior], editorial.POLICY_V2)
    decision = editorial._aligned_comparison(compared, reply)
    assert decision["status"] == "increment"
    quote = decision["evidence"]
    assert quote["quote"] == body[quote["start"] : quote["end"]] == "TPOT 7.95 ms"
    assert decision["reason"] == reply["claims"][0]["delta"]

    prior = prior.model_copy(update={"body_sha256": row["body_sha256"]})
    compared = editorial._comparison_row(row, [prior], editorial.POLICY_V2)
    assert editorial._aligned_comparison(compared, reply)["status"] == "review"

    reply["claims"][0]["prior_quote"] = "无法在往期原文中定位"
    with pytest.raises(ValueError, match="verbatim"):
        editorial._aligned_comparison(compared, reply)


def test_v2_history_includes_older_reports_for_same_pr(tmp_path):
    path = tmp_path / "history.json"
    path.write_text(
        json.dumps(
            [
                {"record_id": record(1), "day": day, "summary": day}
                for day in ("2026-11-01", "2026-11-02", "2026-11-03")
            ]
        ),
        encoding="utf-8",
    )
    history = editorial.read_history(path, DAY, policy=editorial.POLICY_V2)
    matches = editorial.historical_matches(
        {"record_id": record(1)},
        "",
        history,
        editorial.POLICY_V2,
    )
    assert [item.summary for item in matches] == ["2026-11-02", "2026-11-01"]


def test_history_retry_reuses_valid_peer_and_explains_the_quote_error(tmp_path, monkeypatch):
    rows = []
    for number in (1, 2):
        rid = record(number)
        row = {
            "record_id": rid,
            "title": "Add a second device",
            **editorial.make_segments(
                "The new run uses a second device.",
                REPO,
                1000,
                source_complete=True,
            ),
        }
        prior = editorial.PriorWork(
            record_id=rid, day="2026-10-30", summary="Earlier run used one device."
        )
        rows.append(editorial._comparison_row(row, [prior], editorial.POLICY_V2))
    calls = []

    def call(self, batch, phase, prompt):
        calls.append([r["record_id"] for r in batch])
        retry = "上一轮问题" in prompt
        if retry:
            assert "verbatim current and prior excerpts" in prompt
        return {
            row["record_id"]: {
                "id": f"p{i}",
                "status": "increment",
                "reason": "补充双设备验证",
                "claims": [
                    {
                        "evidence": row["segments"][0]["id"],
                        "quote": "a second device",
                        "prior": "h1",
                        "prior_quote": "one device" if retry or i == 1 else "single device",
                        "relation": "new",
                        "delta": "补充双设备验证",
                    }
                ],
            }
            for i, row in enumerate(batch, 1)
        }

    monkeypatch.setattr(editorial.CompactScreen, "_call", call)
    model = editorial.CompactScreen(
        ModelConfig("https://example.com", "test"), tmp_path, editorial.POLICY_V2
    )
    assert {rid: r["status"] for rid, r in model.run(rows, "history").items()} == {
        record(1): "increment",
        record(2): "increment",
    }
    assert calls == [[record(1), record(2)], [record(2)]]


@pytest.mark.parametrize("detail_available", [False, True])
def test_v2_recovers_search_text_but_verifies_completeness_before_excluding(
    tmp_path, monkeypatch, detail_available
):
    body = "Update examples only. " + "Example output. " * 230 + "No runtime file was edited."
    seen, phases = [], []

    def github(request):
        seen.append(request.url.path)
        if request.url.path == "/search/issues":
            return httpx.Response(
                200, json={"total_count": 1, "incomplete_results": False, "items": [item(1, body)]}
            )
        assert request.url.path == f"/repos/{REPO}/pulls/1"
        return (
            httpx.Response(200, json=detail(1, body)) if detail_available else httpx.Response(404)
        )

    def call(self, batch, phase, prompt):
        phases.append(phase)
        row = batch[0]
        evidence = next(
            s["id"] for s in row["segments"] if "No runtime file was edited." in s["text"]
        )
        return {
            record(1): {
                "id": "p1",
                "verdict": "irrelevant",
                "reason": "仅改动示例",
                "evidence": evidence,
            }
        }

    monkeypatch.setattr(editorial.CompactScreen, "_call", call)
    req = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=[REPO], discovery_scope="merged")],
    )
    with httpx.Client(transport=httpx.MockTransport(github)) as client:
        selected, plan = planning.prepare_daily_collection(
            req,
            tmp_path,
            config=ModelConfig("https://example.com", "test"),
            client=client,
            now=lambda: NOW,
            input_policy=editorial.POLICY_V2,
        )
    receipt = selected.sources[0].screening_receipts[0]
    initial = plan["editorial"]["initial_verdicts"][0]
    assert initial["verdict"] == "uncertain"
    assert initial["material_state"] == "source_unknown"
    assert receipt.excludes == detail_available
    assert plan["editorial"]["review_responses"] == 1
    assert seen == ["/search/issues", f"/repos/{REPO}/pulls/1"]
    if detail_available:
        assert phases == ["initial", "bounded_review"]
        assert receipt.material_state in editorial.COMPLETE_STATES
        assert receipt.stage == "bounded_review"
        citation = receipt.citations[0]
        assert citation.quote == body[citation.start : citation.end]
        assert citation.source_field == "/body"
    else:
        assert phases == ["initial"]
        assert receipt.verdict == "uncertain"
        assert receipt.material_state == "source_unknown"
        assert selected.sources[0].selected_records == [record(1)]
