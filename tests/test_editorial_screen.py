"""Selection v1 through the planner and collection/replay handoff."""

import hashlib
import json

import httpx
import pytest
from test_screen_wiring import DAY, NOW, REPO, detail, item

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.daily_report.production import report_diagnostics
from sage_vllm_daily.operators.search import editorial, focus, planning, shortlist
from sage_vllm_daily.retrieval.contracts import GitHubSource, RetrievalRequest, Window
from sage_vllm_daily.retrieval.github import collect_github
from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

RUNTIME = "## What this PR does\n\nFuse two device kernels to remove a synchronization."
BACKPORT = "## What this PR does\n\nBackport of #3. Fuse two kernels to remove a synchronization."


def record(number):
    return f"github:pull:{REPO}:{number}"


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
    assert shortlist._validate_assessment(row, reply).status == "selected"


@pytest.mark.parametrize(
    "invalid_focus",
    ["missing_pr", "unselected_duplicate_target", "both_qualify", "confirmed_reserve"],
)
def test_high_value_shortlist_controls_full_fetch_and_survives_replay(
    tmp_path, monkeypatch, invalid_focus
):
    seen = []
    shortlist_phases = []
    items = [item(i, RUNTIME) for i in (1, 2, 3, 4, 5)]
    blocker = "The server exited at startup with token-ID-only serving enabled. Fix startup."
    items.append(item(6, blocker))

    def github(request):
        path = request.url.path
        seen.append(path)
        if path == "/search/issues":
            return httpx.Response(
                200, json={"total_count": len(items), "incomplete_results": False, "items": items}
            )
        if path in {f"/repos/{REPO}/pulls/1", f"/repos/{REPO}/pulls/6"}:
            number = int(path.rsplit("/", 1)[-1])
            return httpx.Response(200, json=detail(number, blocker if number == 6 else RUNTIME))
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
        assert set(by_record) == ({record(6)} if correction else {record(1), record(6)})
        assert "confirmed_priority" in by_record[record(6)]
        focus_attempts.append(correction)
        entries = [{"id": row["id"], "reason": "留在候补"} for row in candidates]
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
        )
        assert seen == ["/search/issues"]
        assert set(plan["high_value_shortlist"]["relevance_retained"]) == {
            record(i) for i in (1, 2, 3, 5, 6)
        }
        if invalid_focus != "unselected_duplicate_target":
            assert focus_attempts == [""]
        else:
            assert len(focus_attempts) == 2 and focus_attempts[1]
        assert plan["high_value_shortlist"]["before_focus"] == [record(1), record(6)]
        assert shortlist_phases == [
            ("shortlist", [record(i) for i in (1, 2, 3, 5, 6)]),
            ("shortlist", [record(5)]),
            ("shortlist-blocker", [record(6)]),
        ]
        assert selected.sources[0].selected_records == expected
        staging = tmp_path / "staging"
        bundle = collect_github(selected, staging, client=client, reuse_roots=[root])
    assert {path for path in seen if "/pulls/" in path and path.rsplit("/", 1)[-1].isdigit()} == {
        f"/repos/{REPO}/pulls/{rid.rsplit(':', 1)[-1]}" for rid in expected
    }
    saved = save_collection(bundle, staging, tmp_path / "saved")
    archived = replay_collection(saved)
    assert {r.record_id for r in archived.records} == set(expected)
    receipts = {r.record_id: r for r in archived.request.sources[0].screening_receipts}
    assert receipts[record(1)].shortlist.status == (
        "selected" if record(1) in expected else "reserve"
    )
    assert receipts[record(2)].verdict == "relevant"
    assert receipts[record(2)].shortlist.status == "deferred"
    assert receipts[record(3)].shortlist.status == "reserve"
    assert receipts[record(4)].shortlist is None
    assert receipts[record(5)].shortlist.outcome == "failed"
    diagnostics = report_diagnostics(archived, saved, plan["verdicts"])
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
    assert "往期重复" in next(r.reason for r in diagnostics if r.record_id == record(2))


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


def test_v2_recovers_available_search_text_without_claiming_complete_source(tmp_path, monkeypatch):
    body = "Update examples only. " + "Example output. " * 230 + "No runtime file was edited."

    def github(request):
        assert request.url.path == "/search/issues"
        return httpx.Response(
            200, json={"total_count": 1, "incomplete_results": False, "items": [item(1, body)]}
        )

    def call(self, batch, phase, prompt):
        assert phase == "initial"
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
    assert receipt.excludes
    assert receipt.material_state == "source_unknown"
    citation = receipt.citations[0]
    assert citation.quote == body[citation.start : citation.end]
    assert plan["editorial"]["review_responses"] == 0
