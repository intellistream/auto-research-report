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


def retry(tmp_path, audit, inputs, **kwargs):
    return operator._screen(
        inputs["parent_cards_ref"]["path"],
        day=audit["day"],
        collection_path=inputs["collection"]["path"],
        reader_checkpoint=None,
        state_dir=tmp_path / "state",
        output_dir=tmp_path / "retry",
        config=resolver.CONFIG,
        **kwargs,
    )


@pytest.mark.parametrize(
    "damage", ["none", "both", "directory", "attempt", "partial", "binding", "decision", "final"]
)
def test_main_without_attempt_id_preflights_entire_batch(tmp_path, monkeypatch, damage):
    import shutil

    path = resolver.original(tmp_path, monkeypatch, count=2, pending={0: "quote", 1: "quote"})
    audit, inputs = resolver.validate(path)
    for row in audit["decisions"]:
        ref = row["attempt_journal_refs"][0]
        attempt = Path(ref["path"])
        index = attempt.parent.parent / "journal-index" / (contract.digest(str(attempt)) + ".json")
        journal = json.loads(attempt.read_bytes())
        del journal["attempt_id"]
        if row == audit["decisions"][1]:
            if damage == "binding":
                journal["reply_context"]["title"] += " altered"
            if damage == "decision":
                journal["decision"]["reason"] += " changed"
            if damage == "final":
                (attempt.parent / "final.json").write_bytes(contract.canonical(journal))
        attempt.write_bytes(contract.canonical(journal))
        index.write_bytes(contract.canonical(dict(ref, sha256=contract.sha(attempt.read_bytes()))))
    if damage == "both":
        index.unlink()
        index.with_suffix(".started.json").unlink()
    if damage in {"directory", "partial"}:
        shutil.rmtree(index.parent)
    if damage in {"attempt", "partial"}:
        attempt.unlink()
    state = tmp_path / "state"
    before = {p: p.read_bytes() for p in state.rglob("*") if p.is_file()}
    calls = resolver.model(monkeypatch)
    if damage == "none":
        new, _ = resolver.validate(retry(tmp_path, audit, inputs))
        assert len(calls) == 2
        assert new["usage"]["cumulative"]["requests"] == 6
        assert new["usage"]["cumulative"]["tokens"] == 180
        assert new["billing"]["cumulative"]["reported_go_allowance_usd"] == pytest.approx(0.006)
        return
    with pytest.raises(ValueError, match="paper_screen_|paper_selection_"):
        retry(tmp_path, audit, inputs)
    assert not calls and not (tmp_path / "retry/selection.json").exists()
    assert {p: p.read_bytes() for p in state.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("with_id", [True, False])
@pytest.mark.parametrize("damage", ["none", "history", "decision"])
def test_second_contextless_receipt_checked_before_first_request(
    tmp_path, monkeypatch, with_id, damage
):
    path = resolver.original(tmp_path, monkeypatch, count=2, pending={0: "quote", 1: "quote"})
    audit, inputs = resolver.validate(path)
    row = audit["decisions"][1]
    cid = row["card_id"]
    fp = contract.candidate_fingerprint(
        cid,
        inputs["candidates"][cid],
        inputs["history_sha256"],
        inputs["model_fingerprint"],
        policy_sha256=contract.LEGACY_KEEP_POLICY_SHA256,
    )
    attempt = Path(row["attempt_journal_refs"][0]["path"])
    index = attempt.parent.parent / "journal-index" / (contract.digest(str(attempt)) + ".json")
    index.unlink()
    index.with_suffix(".started.json").unlink()
    journal = json.loads(attempt.read_bytes())
    attempt.unlink()
    del journal["reply_context"]
    if not with_id:
        del journal["attempt_id"], journal["policy_sha256"]
        for call in journal["calls"]:
            for record in call["trace"]:
                record.pop("reply_sha256", None)
    journal["fingerprint"] = fp
    if damage == "decision":
        journal["decision"]["reason"] += " altered"
    legacy = attempt.parent.parent / fp / attempt.name
    legacy.parent.mkdir()
    legacy.write_bytes(contract.canonical(journal))
    before = legacy.read_bytes()
    calls = resolver.model(monkeypatch)
    if damage == "none":
        new, _ = resolver.validate(retry(tmp_path, audit, inputs))
        assert len(calls) == 2 and new["usage"]["cumulative"]["requests"] == 6
    else:
        with pytest.raises(ValueError, match="rejection_index|journal_reply_decision"):
            retry(tmp_path, audit, inputs, history={"changed": True} if damage == "history" else {})
        assert not calls and not (tmp_path / "retry/selection.json").exists()
    assert legacy.read_bytes() == before


def escaped(answer):
    return json.dumps(answer).replace("[redacted]", r"\u005bredacted\u005d", 1).replace("/", r"\/")


@pytest.mark.parametrize(
    "text",
    [
        "Time to first token: 42 ms.",
        "Time-to-first-token: 42 ms.",
        "Time-per-output-token: 15 ms.",
        *[
            f"Time-per-output-token: 15 {unit}."
            for unit in ("us", "μs", "s", "tok/s", "%", "x", "KB", "MB", "GB")
        ],
        "Basic attention uses [redacted] as the placeholder.",
        "Basic attention replaces [redacted] with [redacted] before encoding.",
        "Basic attention takes 5 μs per step.",
        "Basic attention。 It takes 5 μs per step.",
        "Basic attention uses query/key pairs.",
        "Basic attention uses query/key in 5 μs with [redacted] identifiers.",
        "Latency per output token: 12 ms, measured on one accelerator.",
        "Mean latency per token = 25 ms.",
        "KV cache per token: 128 KiB. Cost per token = $0.0001.",
        "Input token: 34 bytes. Output token: 2 ms.",
        "Names/addresses become [redacted] before encoding.",
        "Names/addresses become [redacted] or [redacted] before encoding.",
    ],
)
def test_source_proof_agrees_on_write_replay_and_recovery(tmp_path, monkeypatch, text):
    monkeypatch.setattr(resolver, "TEXT", text)
    path = resolver.original(tmp_path, monkeypatch, count=2, pending={1: "json"}, encode=escaped)
    audit, _ = resolver.validate(path)
    assert [r["status"] for r in audit["decisions"]] == ["keep", "pending"]
    calls = resolver.model(monkeypatch, encode=escaped)
    new, _ = resolver.validate(resolver.resolve(path, tmp_path))
    assert len(calls) == 1 and new["status"] == "complete"
    for row in (audit["decisions"][0], new["decisions"][1]):
        assert row["status"] == "keep" and row["citations"][0]["quote"] == text
        ref = row["attempt_journal_refs"][0]
        journal = contract._validate_journal(ref, None, None)
        call = journal["calls"][0]
        assert call["reply"] == escaped(json.loads(call["reply"]))
        stored = contract._AUTH_REDACTION["legacy_redact_auth"](call["reply"])
        if "Basic attention" in text:
            assert stored != call["reply"]
        legacy = {**call, "reply": stored}
        assert (
            contract._journal_reply(
                legacy, journal["decision"], journal["reply_context"], contract.POLICY_SHA256
            )
            == call["reply"]
        )
        assert legacy["reply"] == stored
        assert [r["reply_sha256"] for r in call["trace"] if "reply_sha256" in r] == [
            contract.sha(call["reply"].encode())
        ]


@pytest.mark.parametrize(
    "bad",
    [
        "Time-to-first-token: 42 ms. Authorization: Bearer synthetic",
        "Time-per-output-token: 15 ms. access_token: synthetic",
        "Time-to-first-token: 42 ms. api_token=synthetic",
        "Time-to-first-token: 42 ms. A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6",
        "Time-to-first-token: 42 msXYZ",
        "Time-per-output-token: 15",
        "access_token: synthetic",
        "api_token=synthetic",
        *[
            f"{prefix}_token: synthetic"
            for prefix in (
                "auth",
                "refresh",
                "session",
                "bearer",
                "secret",
                "id",
                "github",
                "oauth",
            )
        ],
        "first token: 42abcDEF12345",
        "Time to first token: 42 ms. A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6",
        "Time to first token: 42 ms. api_token=synthetic",
        "Proxy-Authorization: Basic dXNlcjpwYXNz",
        "Authorization: Basic dXNlcjpwYXNz",
        "Bearer synthetic",
        "forged [redacted]",
        "unbound first token: 42 ms",
    ],
)
def test_unproved_replies_rejected_on_write_replay_and_recovery(tmp_path, monkeypatch, bad):
    replies = []

    def encode(answer):
        answer["citations"][0]["quote"] = bad
        replies.append(escaped(answer))
        return replies[-1]

    if not bad.startswith(("forged", "unbound")):
        monkeypatch.setattr(resolver, "TEXT", bad)
    path = resolver.original(tmp_path, monkeypatch, pending={}, encode=encode)
    audit, inputs = resolver.validate(path)
    calls = resolver.model(monkeypatch, encode=encode)
    new, _ = resolver.validate(resolver.resolve(path, tmp_path))
    assert len(calls) == 1
    for result in (audit, new):
        row = result["decisions"][0]
        assert row["status"] == "pending" and row["final_ref"] is None
        receipt = contract._validate_journal(row["attempt_journal_refs"][0], None, None)
        call = receipt["calls"][0]
        assert call["reply"] is None and call["error_code"] == "paper_selection_reply_redacted"
    context = inputs["candidates"][row["card_id"]]
    raw = replies[0]
    if bad.startswith(("forged", "unbound")):
        decision = receipt["decision"]
    else:
        # Even a matching decision, source text and digest cannot authorize credentials.
        decision = contract.decision_from_reply(raw, row["card_id"], context)
    with pytest.raises(ValueError, match="journal_reply_trace"):
        contract._journal_reply(
            {"reply": raw, "trace": [{"reply_sha256": contract.sha(raw.encode())}]},
            decision,
            context,
            contract.POLICY_SHA256,
        )


@pytest.mark.parametrize("day", ["2026-12-15", "2026-12-16"])
@pytest.mark.parametrize(
    "text",
    [
        "Time to first token: 42 ms.",
        "The prompt replaces each personal name with [redacted] before encoding.",
        "Basic attention uses query/key in 5 μs with [redacted] identifiers.",
    ],
)
def test_failed_business_check_has_its_own_quote_proof(tmp_path, monkeypatch, day, text):
    monkeypatch.setattr(resolver, "TEXT", text)
    raw = []

    def encode(answer):
        if not raw:
            answer["impact"] = "local"
        raw.append(escaped(answer))
        return raw[-1]

    path = resolver.original(
        tmp_path, monkeypatch, day=day, count=2, pending={1: "quote"}, encode=encode
    )
    audit, inputs = resolver.validate(path)
    row = audit["decisions"][0]
    assert row["status"] == "keep"
    assert audit["usage"]["cumulative"]["requests"] == 4
    ref = row["attempt_journal_refs"][0]
    journal = contract._validate_journal(ref, None, None)
    failed, success = journal["calls"]
    assert [failed["error_code"], success["error_code"]] == ["paper_selection_keep_axes", None]
    assert [failed["reply"], success["reply"]] == raw[:2]
    calls = resolver.model(monkeypatch, encode=escaped)
    recovered, _ = resolver.validate(resolver.resolve(path, tmp_path))
    assert len(calls) == 1 and recovered["usage"]["cumulative"]["requests"] == 5
    assert recovered["usage"]["cumulative"]["tokens"] == 150
    assert recovered["billing"]["cumulative"]["reported_go_allowance_usd"] == pytest.approx(0.005)
    # Re-seal a pre-fix receipt without an attempt ID and with historical masks.
    del journal["attempt_id"]
    for call in journal["calls"]:
        call["reply"] = contract._AUTH_REDACTION["legacy_redact_auth"](call["reply"])
    old = tmp_path / "old.json"

    def validate_old():
        before = contract.canonical(journal)
        old.write_bytes(before)
        contract._validate_journal(
            {"path": str(old), "sha256": contract.sha(before)},
            None,
            None,
            candidate=inputs["candidates"][row["card_id"]],
        )
        assert old.read_bytes() == before

    validate_old()
    attempt = Path(ref["path"])
    index = attempt.parent.parent / "journal-index" / (contract.digest(str(attempt)) + ".json")
    attempt.write_bytes(old.read_bytes())
    index.write_bytes(contract.canonical(dict(ref, sha256=contract.sha(old.read_bytes()))))
    calls = resolver.model(monkeypatch, encode=escaped)
    resumed, _ = resolver.validate(retry(tmp_path, audit, inputs))
    assert resumed["decisions"][0]["cache_hit"] and len(calls) == 1
    assert resumed["usage"]["cumulative"]["requests"] == 5
    assert attempt.read_bytes() == old.read_bytes()
    failed["error_code"] = "paper_selection_exclude_axes"
    with pytest.raises(ValueError, match="journal_reply_trace"):
        validate_old()
    failed["error_code"] = "paper_selection_keep_axes"
    for replacement in (
        raw[1],
        raw[0]
        .replace("before encoding", "after encoding")
        .replace("42 ms", "43 ms")
        .replace("5 ", "6 "),
        raw[0].replace('"local"', '"api_token=synthetic"'),
    ):
        assert replacement != raw[0]
        failed["reply"] = contract._AUTH_REDACTION["legacy_redact_auth"](replacement)
        for record in failed["trace"]:
            if "reply_sha256" in record:
                record["reply_sha256"] = contract.sha(replacement.encode())
        with pytest.raises(ValueError, match="journal_reply_trace"):
            validate_old()


@pytest.mark.parametrize("field", ["quote", "reason"])
def test_failed_business_check_cannot_retry_credentials(tmp_path, monkeypatch, field):
    text = "Time-to-first-token: 42 ms."
    unsafe = " Authorization: Bearer synthetic"
    monkeypatch.setattr(resolver, "TEXT", text + unsafe if field == "quote" else text)
    replies = []

    def encode(answer):
        answer["impact"] = "local"
        if field == "reason":
            answer["reason"] += unsafe
        replies.append(escaped(answer))
        return replies[-1]

    path = resolver.original(tmp_path, monkeypatch, pending={}, encode=encode)
    audit, _ = resolver.validate(path)
    row = audit["decisions"][0]
    assert len(replies) == 1 and row["status"] == "pending" and row["final_ref"] is None
    receipt = contract._validate_journal(row["attempt_journal_refs"][0], None, None)
    assert "reply_context" not in receipt
    assert receipt["calls"][0]["reply"] is None
    assert receipt["calls"][0]["error_code"] == "paper_selection_reply_redacted"
