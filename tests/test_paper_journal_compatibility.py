"""Legacy receipt compatibility must not relax modern pre-spend index checks."""

import json
from pathlib import Path

import pytest
import test_resolve_paper_screen_once as resolver

from sage_vllm_daily.contracts import paper_screening as contract
from sage_vllm_daily.operators.search import paper_high_value as operator


@pytest.mark.parametrize("contextless", [False, True])
@pytest.mark.parametrize("missing", ["index", "started", "both"])
def test_modern_missing_sidecars_fail_before_first_paper_request(
    tmp_path, monkeypatch, contextless, missing
):
    original = resolver.original(tmp_path, monkeypatch, count=2)
    audit, inputs = resolver.validate(original)
    ref = audit["decisions"][1]["attempt_journal_refs"][0]
    path = Path(ref["path"])
    index = path.parent.parent / "journal-index" / (contract.digest(str(path)) + ".json")
    started = index.with_suffix(".started.json")
    if contextless:
        journal = json.loads(path.read_bytes())
        del journal["reply_context"]
        path.write_bytes(contract.canonical(journal))
        index.write_bytes(contract.canonical(dict(ref, sha256=contract.sha(path.read_bytes()))))
    if missing in {"index", "both"}:
        index.unlink()
    if missing in {"started", "both"}:
        started.unlink()
    state = tmp_path / "state"
    before = {p: p.read_bytes() for p in state.rglob("*") if p.is_file()}
    calls = resolver.model(monkeypatch)
    with pytest.raises(ValueError, match="^paper_screen_rejection_index$"):
        operator._screen(
            inputs["parent_cards_ref"]["path"],
            day=audit["day"],
            collection_path=inputs["collection"]["path"],
            reader_checkpoint=None,
            state_dir=state,
            output_dir=tmp_path / "retry",
            config=resolver.CONFIG,
        )
    assert not calls
    assert {p: p.read_bytes() for p in state.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("shape", ["index", "started", "rejected", "changed-history"])
def test_contextless_legacy_shape_still_requires_intact_binding(tmp_path, monkeypatch, shape):
    original = resolver.original(
        tmp_path, monkeypatch, pending={0: "redacted" if shape == "rejected" else "quote"}
    )
    audit, inputs = resolver.validate(original)
    row = audit["decisions"][0]
    cid = row["card_id"]
    fingerprint = contract.candidate_fingerprint(
        cid,
        inputs["candidates"][cid],
        inputs["history_sha256"],
        inputs["model_fingerprint"],
        policy_sha256=contract.LEGACY_KEEP_POLICY_SHA256,
    )
    state = tmp_path / "legacy-state"
    directory = state / "paper-screening" / audit["day"] / fingerprint
    directory.mkdir(parents=True)
    path = directory / "attempt-0001.json"
    journal = json.loads(Path(row["attempt_journal_refs"][0]["path"]).read_bytes())
    journal["fingerprint"] = fingerprint
    journal.pop("reply_context", None)
    path.write_bytes(contract.canonical(journal))
    if shape in {"index", "started"}:
        index = directory.parent / "journal-index" / (contract.digest(str(path)) + ".json")
        index.parent.mkdir()
        target, value = (
            (index, {"path": str(path), "sha256": contract.sha(path.read_bytes())})
            if shape == "index"
            else (
                index.with_suffix(".started.json"),
                {"path": str(path), "fingerprint": fingerprint},
            )
        )
        target.write_bytes(contract.canonical(value))
    before = {p: p.read_bytes() for p in state.rglob("*") if p.is_file()}
    calls = resolver.model(monkeypatch)
    with pytest.raises(ValueError, match="^paper_screen_rejection_index$"):
        operator._screen(
            inputs["parent_cards_ref"]["path"],
            day=audit["day"],
            collection_path=inputs["collection"]["path"],
            reader_checkpoint=None,
            state_dir=state,
            output_dir=tmp_path / "retry",
            config=resolver.CONFIG,
            history={"changed": True} if shape == "changed-history" else {},
        )
    assert not calls
    assert {p: p.read_bytes() for p in state.rglob("*") if p.is_file()} == before
