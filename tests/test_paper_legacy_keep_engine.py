"""Real SAGE cache compatibility; all model responses and archive inputs are synthetic."""

import copy
import dataclasses
import json
from pathlib import Path

import pytest
import test_paper_validation_policy as policy_fixtures
from test_paper_citation_retry_hints import answer, candidate, replay

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.paper_screening import (
    LEGACY_KEEP_POLICY_SHA256,
    POLICY_SHA256,
    candidate_fingerprint,
    canonical,
    validate_selection,
)
from sage_vllm_daily.operators.search import paper_high_value as operator
from sage_vllm_daily.orchestration.paper_screening import screen_cards

legacy_cache = policy_fixtures.legacy_cache


def state_copy(tmp_path, fixture):
    """Copy the actual old-prompt fixture bytes without changing its original files."""
    day, cards, archive, audit, inputs, originals = fixture
    row = audit["decisions"][0]
    state_dir = tmp_path / "recovery-state"
    state = state_dir / "paper-screening" / str(day)
    directory = state / row["input_fingerprint"]
    directory.mkdir(parents=True)
    for path, raw in originals.items():
        (directory / path.name).write_bytes(raw)
    return state_dir, state, directory


def no_model(*args, **kwargs):
    pytest.fail("An eligible legacy keep must not call the external model again")


def run_recovery(tmp_path, fixture, state_dir):
    day, cards, archive, _, inputs, _ = fixture
    config = ModelConfig(
        **{
            key: value
            for key, value in inputs["model"].items()
            if key in {f.name for f in dataclasses.fields(ModelConfig)}
        }
    )
    output = screen_cards(
        cards,
        day=day,
        collection_path=archive,
        reader_checkpoint=Path(inputs["reader_checkpoint_ref"]["path"]),
        state_dir=state_dir,
        output_dir=tmp_path / "v2-recovery",
        config=config,
    )
    return validate_selection(output, cards, day=day, collection_path=archive)


def test_real_sage_rescreens_legacy_keep_and_retains_its_exact_journal_cost(
    tmp_path, monkeypatch, legacy_cache
):
    state_dir, _, directory = state_copy(tmp_path, legacy_cache)
    before = {path: path.read_bytes() for path in directory.iterdir()}
    from test_paper_high_value_screen import external_model

    calls = external_model(monkeypatch)
    audit = run_recovery(tmp_path, legacy_cache, state_dir)
    row = audit["decisions"][0]
    assert audit["policy_sha256"] == POLICY_SHA256 != LEGACY_KEEP_POLICY_SHA256
    assert row["cache_hit"] is False and row["status"] == "keep"
    assert row["decision_policy_sha256"] == POLICY_SHA256
    assert Path(row["final_ref"]["path"]).parent != directory
    assert row["input_fingerprint"] != directory.name
    assert row["usage"]["attempt"]["requests"] == len(calls) == 1
    assert row["usage"]["prior"]["requests"] == 1
    assert row["usage"]["cumulative"]["requests"] == 2
    assert len(row["attempt_journal_refs"]) == 1
    assert all(path.read_bytes() == raw for path, raw in before.items())
    assert all(path.read_bytes() == raw for path, raw in legacy_cache[-1].items())


@pytest.mark.parametrize("status", ["pending", "exclude"])
def test_legacy_nonkeep_final_is_not_a_reuse_authorization(tmp_path, status):
    source = candidate()
    old = candidate_fingerprint(
        "test-paper", source, "history", "model", policy_sha256=LEGACY_KEEP_POLICY_SHA256
    )
    path = tmp_path / old
    path.mkdir()
    (path / "final.json").write_bytes(
        canonical({"fingerprint": old, "decision": {"status": status}})
    )
    fp, directory, policy = operator._cache_location(
        tmp_path, "test-paper", source, "history", "model"
    )
    assert fp == candidate_fingerprint("test-paper", source, "history", "model")
    assert directory == tmp_path / fp and directory != path and policy == POLICY_SHA256


@pytest.mark.parametrize("change", ["source", "model", "history"])
def test_changed_material_model_or_history_cannot_match_legacy_keep(tmp_path, legacy_cache, change):
    _, state, directory = state_copy(tmp_path, legacy_cache)
    _, _, _, audit, inputs, _ = legacy_cache
    cid = audit["decisions"][0]["card_id"]
    source = copy.deepcopy(inputs["candidates"][cid])
    history, model = inputs["history_sha256"], inputs["model_fingerprint"]
    if change == "source":
        source["sources"][source["source_order"][0]] += " changed source"
    elif change == "model":
        model += " changed model"
    else:
        history += " changed history"
    fp, selected, policy = operator._cache_location(state, cid, source, history, model)
    assert selected != directory and policy == POLICY_SHA256
    assert fp == candidate_fingerprint(cid, source, history, model)


def test_current_final_has_priority_without_reading_a_legacy_final(tmp_path):
    source = candidate()
    current = candidate_fingerprint("test-paper", source, "history", "model")
    old = candidate_fingerprint(
        "test-paper", source, "history", "model", policy_sha256=LEGACY_KEEP_POLICY_SHA256
    )
    for key, raw in [(current, b"{}"), (old, b"not a readable JSON document")]:
        directory = tmp_path / key
        directory.mkdir()
        (directory / "final.json").write_bytes(raw)
    assert operator._cache_location(tmp_path, "test-paper", source, "history", "model") == (
        current,
        tmp_path / current,
        POLICY_SHA256,
    )


def test_new_policy_never_reads_a_corrupted_legacy_keep_final(tmp_path, legacy_cache):
    _, state, directory = state_copy(tmp_path, legacy_cache)
    _, _, _, audit, inputs, _ = legacy_cache
    cid = audit["decisions"][0]["card_id"]
    final = json.loads((directory / "final.json").read_bytes())
    final["fingerprint"] = "0" * 64
    (directory / "final.json").write_bytes(canonical(final))
    fp, selected, policy = operator._cache_location(
        state,
        cid,
        inputs["candidates"][cid],
        inputs["history_sha256"],
        inputs["model_fingerprint"],
    )
    assert selected != directory and fp != directory.name and policy == POLICY_SHA256


def test_legacy_final_drift_cannot_replace_the_original_model_journal(
    tmp_path, monkeypatch, legacy_cache
):
    state_dir, _, directory = state_copy(tmp_path, legacy_cache)
    final = json.loads((directory / "final.json").read_bytes())
    final["decision"]["reason"] = "篡改后的中文结论，不能冒充原模型回执。"
    (directory / "final.json").write_bytes(canonical(final))
    from test_paper_high_value_screen import external_model

    calls = external_model(monkeypatch)
    audit = run_recovery(tmp_path, legacy_cache, state_dir)
    assert len(calls) == 1 and audit["decisions"][0]["cache_hit"] is False
    assert audit["decisions"][0]["reason"] != final["decision"]["reason"]


def test_operator_accepts_insufficient_exclusion_but_not_partial_as_its_substitute(
    monkeypatch, tmp_path
):
    row = answer(source_ref="s7")
    row.update(
        status="exclude",
        support="insufficient",
        novelty="unclear",
        reason="同版材料完整，但声称的调度收益缺少同预算对照和归因验证，按高价值不足排除。",
        boundary="这是合成协议测试，说明缺少主张所需的验证，不指称真实论文结论。",
    )
    result, calls, _ = replay(monkeypatch, tmp_path, [row])
    assert result["status"] == "exclude" and result["support"] == "insufficient"
    assert len(calls) == 1 and calls[0]["error_code"] is None
    partial = dict(row, status="pending", support="partial")
    result, calls, _ = replay(monkeypatch, tmp_path, [partial])
    assert result["status"] == "pending" and len(calls) == 1
    invalid = dict(row, support="partial", impact="unclear")
    result, calls, _ = replay(monkeypatch, tmp_path, [invalid, invalid])
    assert result["status"] == "pending" and len(calls) == 2
    assert all(call["error_code"] == "paper_selection_exclude_axes" for call in calls)
