import json
from datetime import timedelta

import pytest
from test_screen_wiring import DAY, NOW, REPO

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.search import editorial
from sage_vllm_daily.operators.search.mechanism_benchmarks import local_comparison
from sage_vllm_daily.operators.search.mechanism_patches import read_archived_patch
from sage_vllm_daily.operators.search.mechanism_recheck import (
    PHASE,
    _scope_options,
    recheck_mechanisms,
)
from sage_vllm_daily.operators.search.shortlist import _validate
from sage_vllm_daily.retrieval.budget import BudgetLedger
from sage_vllm_daily.retrieval.contracts import Budget, ReportSelection, ScreeningReceipt, Window
from sage_vllm_daily.retrieval.reuse import ResponseArchive
from sage_vllm_daily.retrieval.transport import RawRecorder

BODY = (
    "## Overview\n\nSkip the repeated scan of the cached prefix on every scheduler update. "
    "The existing offload path reads only newly selected hashes.\n\n"
    "## Validation\n\nThe CPU regression rejects iteration and passes on the new indexed path.\n\n"
    "### Microbenchmark\n\n"
    "| Context tokens | Before (µs) | After (µs) |\n"
    "| --- | --- | --- |\n"
    "| 1024 | 13.2 | 8.1 |\n"
    "| 2048 | 24.1 | 11.1 |\n"
)


def _row(number, title, *, status="reserve"):
    rid = f"github:pull:{REPO}:{number}"
    row = {
        "record_id": rid,
        "title": title,
        **editorial.make_segments(BODY, REPO, 3000, source_complete=True, response_id=f"r{number}"),
    }
    decision = _validate(
        row,
        {
            "id": "p1",
            "status": status,
            "reason": "候补机制",
            "evidence": [row["segments"][0]["id"]],
        },
    )
    receipt = ScreeningReceipt(
        record_id=rid,
        verdict="relevant",
        reason="推理缓存调度",
        input_sha256="a" * 64,
        policy_version="editorial-v2",
        outcome="judged",
        report_selection=ReportSelection(status="new", reason="独立改动"),
    )
    return row, decision, receipt


def test_mechanism_recheck_uses_current_inference_evidence_and_does_not_retry(
    tmp_path, monkeypatch
):
    rows, decisions, receipts = zip(
        _row(1, "Skip repeated scheduler work"),
        _row(2, "[ROCm][CI] Prebuild the test image"),
        _row(3, "Late body"),
        _row(4, "Backport runtime mechanism"),
        _row(5, "Already selected", status="selected"),
        _row(6, "Incorrect response scope"),
        _row(7, "[ROCm] ci(images): Prebuild the test image"),
        strict=True,
    )
    ids = [r["record_id"] for r in rows]
    calls = []

    def call(self, batch, phase, prompt):
        assert phase == PHASE
        calls.append([r["record_id"] for r in batch])
        return {
            r["record_id"]: {
                "id": f"p{index}",
                "status": "selected",
                "path": "scheduling" if r["record_id"] == ids[0] else "non_runtime",
                "scope": "isolated_measurement",
                "reason": "跳过调度时对既有前缀的重复扫描，局部对照支持",
                "evidence": [r["mechanism_spans"][0], "local-table"],
            }
            for index, r in enumerate(batch, 1)
        }

    monkeypatch.setattr(editorial.CompactScreen, "_call", call)

    def source(response, field):
        if field == "/updated_at":
            return (NOW if response == "r3" else NOW - timedelta(hours=1)).isoformat()
        assert field == "/body"
        return BODY

    model = editorial.CompactScreen(ModelConfig("https://example.com", "test"), tmp_path)
    added, audit = recheck_mechanisms(
        model,
        rows,
        dict(zip(ids, decisions, strict=True)),
        dict(zip(ids, receipts, strict=True)),
        source,
        _validate,
        cutoff=NOW,
    )
    assert calls == [[ids[0], ids[5]]]
    assert set(added) == {ids[0]}
    assert audit["excluded"] == {
        ids[1]: "non_runtime",
        ids[2]: "no_current_bound_body",
        ids[3]: "duplicate_or_release",
        ids[4]: "already_selected",
        ids[6]: "non_runtime",
    }
    assert audit["unresolved"] == [ids[5]]
    assert audit["decisions"][ids[0]]["scope"] == "isolated_measurement"
    assert audit["decisions"][ids[0]]["path"] == "scheduling"
    assert audit["decisions"][ids[0]]["scope_citation"]["quote"] == "### Microbenchmark\n"
    assert all(BODY[c.start : c.end] == c.quote for c in added[ids[0]].citations)
    assert "2048" in added[ids[0]].citations[-1].quote


def test_local_comparison_keeps_complete_scope_and_rejects_ambiguous_or_service_tables():
    table = BODY[BODY.index("| Context tokens") :]
    excerpts = local_comparison(BODY, "r1", "/body")
    assert [row["text"] for row in excerpts] == ["### Microbenchmark\n", table]
    assert not local_comparison(BODY + "\n" + table, "r1", "/body")
    assert not local_comparison(BODY.replace("Microbenchmark", "Serving benchmark"), "r1", "/body")
    assert not local_comparison(BODY.replace("Context tokens", "TTFT"), "r1", "/body")
    assert not local_comparison(BODY + "| Broken | 12.1 |\n", "r1", "/body")


def test_mechanism_scope_requires_named_outcomes_and_keeps_local_measurement_separate():
    segments = [
        (
            "s01",
            "NIAH ran at 4096 and GPQA at roughly 1k prompts; the engine fault occurs at 8192.",
        ),
        (
            "s02",
            "All runs used a single GB200.\n\n"
            "| Test | V1 | V2 |\n| --- | --- | --- |\n"
            "| `test_decode_matches_baseline` | pass | pass |\n"
            "| `test_prefix_caching_matches_baseline` | n/a | pass |",
        ),
        ("s03", "All 21 cases passed using the existing local runtime stand-ins."),
        ("s04", "Released wheel with this patch applied, on CPU and an H200 pod."),
        (
            "s05",
            "| Streamer | Result | Note |\n| --- | --- | --- |\n"
            "| 0.17.1 | 13 passed (including `test_runai_model_loader`) | no clone |",
        ),
        ("s06", "```sh\npytest -k 'test_assert_that_checks_passed'\n```"),
        ("s07", "Unit tests should pass after installing the proposed extension."),
        (
            "s08",
            "| Test | Commands | Notes |\n| --- | --- | --- |\n"
            "| `test_runai` | pytest | pass this argument |",
        ),
        (
            "s09",
            "Existing UTs under `tests/ut/distributed/ascend_store/`; four of them passed a bare "
            "`MagicMock` as the `KVCacheBlocks` argument of `update_state_after_alloc`.",
        ),
        ("s10", "The regression test checks how the stub was passed as the first argument."),
        ("s11", "The regression tests passed on CPU and the helper passed a stub as the input."),
        ("s12", "The regression tests passed as the timeout argument was increased."),
        (
            "s13",
            "| Test | Result |\n| --- | --- |\n"
            "| `test_runai` | passed a tensor as the first input |",
        ),
    ]
    row = {
        "material_state": "source_unknown",
        "segments": [
            *({"id": sid, "kind": "verification", "text": text} for sid, text in segments),
            {"id": "local-table", "kind": "isolated_benchmark_table", "text": "Paired local table"},
        ],
    }
    assert _scope_options(row) == {
        "source_path": [],
        "native_functional": ["s02", "s05", "s12"],
        "mock": ["s03", "s11"],
        "isolated_measurement": ["local-table"],
    }
    assert _scope_options({**row, "material_state": "archived_patch"}) == {"source_path": []}


def test_mechanism_scope_packet_reuses_validated_reply_and_rejects_wrong_proof(
    tmp_path, monkeypatch
):
    rows, decisions, receipts = zip(
        *(_row(i, "Remove the redundant scan") for i in (1, 2)), strict=True
    )
    ids = [row["record_id"] for row in rows]
    config = ModelConfig("https://example.com", "test")
    calls = []

    def call(self, batch, phase, prompt):
        calls.extend(row["record_id"] for row in batch)
        outcomes = {}
        for index, row in enumerate(batch, 1):
            rid = row["record_id"]
            proof = row["scope_options"]["native_functional"]
            assert len(proof) == 1
            outcomes[rid] = {
                "id": f"p{index}",
                "status": "selected",
                "path": "scheduling",
                "scope": "native_functional",
                "reason": "省去每轮扫描，CPU 回归验证通过",
                "evidence": [
                    *row["mechanism_spans"],
                    *(proof if rid == ids[0] else ["local-table"]),
                ],
            }
        return outcomes

    monkeypatch.setattr(editorial.CompactScreen, "_call", call)

    def replay():
        model = editorial.CompactScreen(config, tmp_path)
        added, audit = recheck_mechanisms(
            model,
            rows,
            dict(zip(ids, decisions, strict=True)),
            dict(zip(ids, receipts, strict=True)),
            lambda _, field: BODY if field == "/body" else (NOW - timedelta(hours=1)).isoformat(),
            _validate,
            cutoff=NOW,
        )
        assert set(added) == {ids[0]}
        assert audit["unresolved"] == [ids[1]]
        return model.cache_hits

    assert replay() == 0
    assert calls == ids
    assert replay() == 1
    assert calls == [*ids, ids[1]]


def test_mechanism_recheck_keeps_budget_stopped_and_unproven_items_in_reserve(
    tmp_path, monkeypatch
):
    rows, decisions, receipts = zip(
        *(_row(number, "Skip repeated scheduler work") for number in range(1, 7)),
        strict=True,
    )
    ids = [r["record_id"] for r in rows]
    calls = []

    def call(self, batch, phase, prompt):
        assert phase == PHASE
        calls.append([r["record_id"] for r in batch])
        return {
            r["record_id"]: {
                "id": f"p{index}",
                "status": "selected",
                "path": "scheduling",
                "scope": "isolated_measurement",
                "reason": "只有局部对照",
                "evidence": ["local-table"],
            }
            for index, r in enumerate(batch, 1)
        }

    monkeypatch.setattr(editorial.CompactScreen, "_call", call)
    model = editorial.CompactScreen(ModelConfig("https://example.com", "test"), tmp_path)
    added, audit = recheck_mechanisms(
        model,
        rows,
        dict(zip(ids, decisions, strict=True)),
        dict(zip(ids, receipts, strict=True)),
        lambda _, field: BODY if field == "/body" else (NOW - timedelta(hours=1)).isoformat(),
        _validate,
        cutoff=NOW,
    )
    assert calls == [ids[:4]]
    assert audit["budget_stopped"] == ids[4:]
    assert audit["unresolved"] == ids[:4]
    assert not added


@pytest.mark.parametrize("source_case", ["valid", "late_head", "different_head", "wrong_scope"])
def test_mechanism_recheck_binds_patch_head_and_only_accepts_source_path(
    tmp_path, monkeypatch, source_case
):
    window = Window.for_day(DAY)
    row, decision, receipt = _row(1, "Reload without repeating copies")
    rid = row["record_id"]
    url = f"https://api.github.com/repos/{REPO}/pulls/1"
    head = "b" * 40
    merged_at = window.end_exclusive - timedelta(hours=1)
    commit_at = (
        window.end_exclusive if source_case == "late_head" else merged_at - timedelta(minutes=1)
    )
    if source_case == "different_head":
        row["head_sha"] = "c" * 40
    diff = "@@ -1 +1 @@\n-    copy_all_weights()\n+    reload_from_shared_storage()"
    detail = {
        "number": 1,
        "body": "This later benchmark must not reach the model",
        "merged_at": merged_at.isoformat(),
        "base": {
            "sha": "a" * 40,
            "ref": "main",
            "repo": {"full_name": REPO, "default_branch": "main"},
        },
        "head": {"sha": head},
        "changed_files": 1,
    }
    commit = {
        "sha": head,
        "commit": {
            "author": {"date": commit_at.isoformat()},
            "committer": {"date": commit_at.isoformat()},
        },
    }
    archive = RawRecorder(tmp_path / "old", BudgetLedger(Budget()), lambda: NOW)
    for endpoint, data in (
        ("", detail),
        ("/commits?per_page=100", [commit]),
        ("/files?per_page=100", [{"filename": "vllm/worker.py", "patch": diff}]),
    ):
        archive.record(
            source_type="github",
            url=url + endpoint,
            status=200,
            headers={},
            body=json.dumps(data).encode(),
        )
    plan = RawRecorder(tmp_path / "new", BudgetLedger(Budget()), lambda: NOW)
    cached = ResponseArchive([archive.root])
    calls = []

    def call(self, batch, phase, prompt):
        calls.extend(batch)
        assert phase == PHASE and len(batch) == 1
        assert batch[0]["archived_head"] == head
        assert [s["text"] for s in batch[0]["segments"]] == [diff]
        return {
            rid: {
                "id": "p1",
                "status": "selected",
                "path": "model_update",
                "scope": "native_functional" if source_case == "wrong_scope" else "source_path",
                "reason": "直接复用原有权重存储",
                "evidence": ["patch-0"],
            }
        }

    monkeypatch.setattr(editorial.CompactScreen, "_call", call)
    model = editorial.CompactScreen(ModelConfig("https://example.com", "test"), plan.root)
    added, audit = recheck_mechanisms(
        model,
        iter([row]),
        {rid: decision},
        {rid: receipt},
        lambda _, field: BODY if field == "/body" else NOW.isoformat(),
        _validate,
        cutoff=window.end_exclusive,
        read_patch=lambda item: read_archived_patch(cached, plan, window, item),
    )
    if source_case in {"late_head", "different_head"}:
        assert not calls and not plan.responses and not added
        assert audit["excluded"][rid] == "no_current_bound_body"
        return
    assert len(calls) == 1 and len(plan.responses) == 3
    assert plan.ledger.snapshot()["requests"] == 0
    assert audit["patch_sources"][rid]["head_sha"] == head
    if source_case == "wrong_scope":
        assert not added and audit["unresolved"] == [rid]
        return
    citation = added[rid].citations[0]
    read = editorial.archived_source_reader(plan.root, plan.responses)
    assert read(citation.response_id, citation.source_field)[citation.start : citation.end] == diff
