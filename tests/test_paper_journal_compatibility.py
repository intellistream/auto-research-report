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


def retry(tmp_path, audit, inputs, *, output="retry", **kwargs):
    return operator._screen(
        inputs["parent_cards_ref"]["path"],
        day=audit["day"],
        collection_path=inputs["collection"]["path"],
        reader_checkpoint=None,
        state_dir=tmp_path / "state",
        output_dir=tmp_path / output,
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
        "Bearer of evidence in the model.",
        "Time-to-first-token: 42 ms.",
        "Time-per-output-token: 15 ms.",
        *[
            f"Time-per-output-token: 15 {unit}."
            for unit in ("us", "μs", "s", "tok/s", "%", "x", "KB", "MB", "GB")
        ],
        "Baseline | Basic attention\nOurs | Flash attention",
        "Basic attention.\nWe report results.",
        "μs query/key [redacted] Basic attention\nOurs | Flash attention",
        "Basic attention.\nWe report 5 μs for query/key [redacted].",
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
        "forged Basic attention\nOurs | Flash attention",
        "Basic attention.\nAuthorization: Bearer synthetic",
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


@pytest.mark.parametrize(
    "text",
    [resolver.TEXT, "Time to first token: 42 ms.", "Names become [redacted] before encoding."],
)
@pytest.mark.parametrize(
    "field,value",
    [
        ("domain_reason", None),
        ("domain_relevant", None),
        ("domain_category", "LLM"),
        ("impact", "high"),
        ("reason", "中" * 601),
        ("mechanism", None),
        ("domain_relevant", 1),
        ("domain_reason", "   "),
    ],
)
def test_schema_failure_is_usage_only_on_write_and_legacy_resume(
    tmp_path, monkeypatch, text, field, value
):
    monkeypatch.setattr(resolver, "TEXT", text)
    replies = []

    def encode(answer):
        if not replies:
            if value is None:
                del answer[field]
            else:
                answer[field] = value
        replies.append(escaped(answer))
        return replies[-1]

    path = resolver.original(tmp_path, monkeypatch, count=2, pending={1: "quote"}, encode=encode)
    audit, inputs = resolver.validate(path)
    row = audit["decisions"][0]
    assert row["status"] == "keep" and audit["usage"]["cumulative"]["requests"] == 4
    ref = row["attempt_journal_refs"][0]
    journal = contract._validate_journal(ref, None, None)
    failed, success = journal["calls"]
    assert [failed["error_code"], success["error_code"]] == ["ValidationError", None]
    assert [failed["reply"], success["reply"]] == replies[:2]
    del journal["attempt_id"]
    attempt = Path(ref["path"])
    index = attempt.parent.parent / "journal-index" / (contract.digest(str(attempt)) + ".json")
    before = contract.canonical(journal)
    attempt.write_bytes(before)
    index.write_bytes(contract.canonical(dict(ref, sha256=contract.sha(before))))
    calls = resolver.model(monkeypatch, encode=escaped)
    resumed, _ = resolver.validate(retry(tmp_path, audit, inputs))
    assert resumed["decisions"][0]["cache_hit"] and len(calls) == 1
    assert resumed["usage"]["cumulative"]["tokens"] == 150
    assert attempt.read_bytes() == before
    for forged in (dict(success, error_code="ValidationError"), dict(failed, trace=[])):
        with pytest.raises(ValueError, match="journal_reply_trace"):
            contract._journal_reply(
                forged, journal["decision"], journal["reply_context"], contract.POLICY_SHA256
            )


def test_repeated_missing_field_stays_pending_on_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr(resolver, "TEXT", "Time to first token: 42 ms.")

    def missing(answer):
        del answer["domain_reason"]
        return escaped(answer)

    path = resolver.original(tmp_path, monkeypatch, pending={}, encode=missing)
    audit, _ = resolver.validate(path)
    assert audit["status"] == "pending" and audit["usage"]["cumulative"]["requests"] == 2
    calls = resolver.model(monkeypatch, encode=missing)
    pending = resolver.resolve(path, tmp_path)
    again, _ = resolver.validate(pending)
    assert len(calls) == 1 and again["status"] == "pending"
    assert again["usage"]["cumulative"]["requests"] == 3


@pytest.mark.parametrize("damage", ["hash", "source", "credential"])
def test_cross_line_legacy_mask_needs_safe_source_and_digest(tmp_path, monkeypatch, damage):
    text = "Basic attention\nOurs | Flash attention"
    if damage == "credential":
        text = "Basic dXNlcjpwYXNz\nOurs | Flash attention"
    monkeypatch.setattr(resolver, "TEXT", text)
    replies = []

    def encode(answer):
        replies.append(escaped(answer))
        return replies[-1]

    audit, inputs = resolver.validate(
        resolver.original(tmp_path, monkeypatch, pending={}, encode=encode)
    )
    cid = audit["decisions"][0]["card_id"]
    context = inputs["candidates"][cid]
    raw = replies[0]
    decision = contract.decision_from_reply(raw, cid, context)
    stored = contract._AUTH_REDACTION["legacy_redact_auth"](raw)
    assert "[redacted] | Flash attention" in stored
    if damage == "source":
        context["sources"][decision["citations"][0]["source_id"]] = text.replace("Ours", "Other")
    digest = "0" * 64 if damage == "hash" else contract.sha(raw.encode())
    with pytest.raises(ValueError, match="journal_reply_trace"):
        contract._journal_reply(
            {"reply": stored, "trace": [{"reply_sha256": digest}]},
            decision,
            context,
            contract.POLICY_SHA256,
        )


def test_pre_domain_schema_does_not_require_domain_fields(tmp_path, monkeypatch):
    path = resolver.original(tmp_path, monkeypatch, pending={})
    audit, _ = resolver.validate(path)
    ref = audit["decisions"][0]["attempt_journal_refs"][0]
    journal = contract._validate_journal(ref, None, None)
    call = journal["calls"][0]
    answer = json.loads(call["reply"])
    for key in ("domain_reason", "domain_relevant"):
        del answer[key], journal["decision"][key]
    call["reply"] = escaped(answer)
    for record in call["trace"]:
        if "reply_sha256" in record:
            record["reply_sha256"] = contract.sha(call["reply"].encode())
    attempt = Path(ref["path"])

    def replay():
        attempt.write_bytes(contract.canonical(journal))
        contract._validate_journal(dict(ref, sha256=contract.sha(attempt.read_bytes())), None, None)

    with pytest.raises(ValueError, match="journal_reply_invalid"):
        replay()
    journal["policy_sha256"] = contract.PRE_DOMAIN_POLICY_SHA256
    replay()
    call["error_code"] = "ValidationError"
    with pytest.raises(ValueError, match="journal_reply_trace"):
        replay()


_QUOTE_SOURCE = "Basic a " + (resolver.TEXT + " ") * 15


@pytest.mark.parametrize(
    "quote",
    [_QUOTE_SOURCE[:1200], _QUOTE_SOURCE[:1201], "", "   ", None, "Basic a", 42, [], {"bad": True}],
    ids=["limit", "long", "empty", "spaces", "null", "short", "int", "list", "object"],
)
def test_quote_format_retry_and_legacy_replay(tmp_path, monkeypatch, quote):
    monkeypatch.setattr(resolver, "TEXT", _QUOTE_SOURCE)
    replies = []

    def encode(answer):
        if not replies:
            answer["citations"][0]["quote"] = quote
        replies.append(json.dumps(answer))
        return replies[-1]

    path = resolver.original(tmp_path, monkeypatch, count=2, pending={1: "quote"}, encode=encode)
    audit, inputs = resolver.validate(path)
    row = audit["decisions"][0]
    first_pass = quote == _QUOTE_SOURCE[:1200]
    count = 3 if first_pass else 4
    assert row["status"] == "keep" and audit["usage"]["cumulative"]["requests"] == count
    assert row["citations"][0]["quote"] == _QUOTE_SOURCE[: 1200 if first_pass else 300]
    ref = row["attempt_journal_refs"][0]
    journal = contract._validate_journal(ref, None, None)
    error = "paper_selection_reply_schema" if quote == "Basic a" else "ValidationError"
    assert [c["error_code"] for c in journal["calls"]] == ([None] if first_pass else [error, None])
    assert [c["reply"] for c in journal["calls"]] == replies[: count - 2]
    calls = resolver.model(monkeypatch)
    recovered, _ = resolver.validate(resolver.resolve(path, tmp_path))
    assert len(calls) == 1 and recovered["usage"]["cumulative"]["requests"] == count + 1

    del journal["attempt_id"]
    for call in journal["calls"]:
        call["reply"] = contract._AUTH_REDACTION["legacy_redact_auth"](call["reply"])
    attempt = Path(ref["path"])
    index = attempt.parent.parent / "journal-index" / (contract.digest(str(attempt)) + ".json")
    before = contract.canonical(journal)
    attempt.write_bytes(before)
    index.write_bytes(contract.canonical(dict(ref, sha256=contract.sha(before))))
    calls = resolver.model(monkeypatch)
    resumed, _ = resolver.validate(retry(tmp_path, audit, inputs))
    assert resumed["decisions"][0]["cache_hit"] and len(calls) == 1
    assert resumed["usage"]["cumulative"]["tokens"] == 30 * (count + 1)
    assert attempt.read_bytes() == before


@pytest.mark.parametrize("quote", ["", "   ", None, "Basic a", _QUOTE_SOURCE[:1201]])
def test_invalid_quote_never_decides_or_loses_usage(tmp_path, monkeypatch, quote):
    monkeypatch.setattr(resolver, "TEXT", _QUOTE_SOURCE)

    def encode(answer):
        del answer["domain_reason"]
        item = answer["citations"][0]
        item["quote"] = quote
        if not quote or not quote.strip():
            del item["source_ref"]
        return json.dumps(answer)

    path = resolver.original(tmp_path, monkeypatch, pending={}, encode=encode)
    audit, _ = resolver.validate(path)
    row = audit["decisions"][0]
    assert row["status"] == "pending" and not row["citations"]
    assert audit["usage"]["cumulative"]["tokens"] == 60
    assert audit["billing"]["cumulative"]["reported_go_allowance_usd"] == pytest.approx(0.002)
    receipt = contract._validate_journal(row["attempt_journal_refs"][0], None, None)
    assert [c["error_code"] for c in receipt["calls"]] == ["ValidationError"] * 2
    calls = resolver.model(monkeypatch, encode=encode)
    pending = resolver.resolve(path, tmp_path)
    again, _ = resolver.validate(pending)
    assert len(calls) == 1 and again["status"] == "pending"
    calls = resolver.model(monkeypatch)
    fixed, _ = resolver.validate(resolver.resolve(pending, tmp_path, output="corrected"))
    assert len(calls) == 1 and fixed["decisions"][0]["status"] == "keep"
    assert fixed["usage"]["cumulative"]["tokens"] == 120


def test_failed_quote_requires_own_source_digest_and_real_schema_error(tmp_path, monkeypatch):
    monkeypatch.setattr(resolver, "TEXT", _QUOTE_SOURCE)
    path = resolver.original(tmp_path, monkeypatch, pending={})
    audit, _ = resolver.validate(path)
    row = audit["decisions"][0]
    journal = contract._validate_journal(row["attempt_journal_refs"][0], None, None)
    success = journal["calls"][0]
    context = journal["reply_context"]

    def replay(answer, hashes=None, *, masked=False):
        raw = json.dumps(answer)
        if hashes is None:
            hashes = [contract.sha(raw.encode())]
        call = dict(
            success,
            error_code="ValidationError",
            trace=[{"reply_sha256": h} for h in hashes],
            reply=contract._AUTH_REDACTION["legacy_redact_auth"](raw) if masked else raw,
        )
        return contract._journal_reply(call, journal["decision"], context, contract.POLICY_SHA256)

    valid = json.loads(success["reply"])
    for quote in ["Basic a", _QUOTE_SOURCE[:1201]]:
        item = {"source_ref": "s2", "quote": quote}
        answer = dict(valid, citations=[item])
        if quote == "Basic a":
            operator.Judgment.model_validate(answer)
            with pytest.raises(ValueError, match="journal_reply_trace"):
                replay(answer)
        del answer["domain_reason"]
        assert replay(answer, masked=True) == json.dumps(answer)
        digest = contract.sha(json.dumps(answer).encode())
        for hashes in ([], ["0" * 64], [digest, digest]):
            with pytest.raises(ValueError, match="journal_reply_trace"):
                replay(answer, hashes)
        for bad in [
            {"quote": quote},
            dict(item, quote=quote[:-1] + "!"),
            *(dict(item, source_ref=ref) for ref in ("s1", "s99", "", None, 2, [])),
        ]:
            with pytest.raises(ValueError, match="journal_reply_trace"):
                replay(dict(answer, citations=[bad]))
        for other in ([], [None], [{}], [{"quote": None}, item], [item] * 4):
            mixed = dict(answer, citations=other)
            assert replay(mixed, masked=True) == json.dumps(mixed)
    with pytest.raises(ValueError, match="journal_reply_trace"):
        replay(valid)


@pytest.mark.parametrize("quote", ["", "   ", None, "Basic a", _QUOTE_SOURCE[:1201]])
@pytest.mark.parametrize("field", ["reason", "quote", "nested"])
def test_failed_quote_credentials_are_redacted(tmp_path, monkeypatch, quote, field):
    secret = "Bearer synthetic-test-value"
    if field == "quote":
        quote = (quote or "") + " " + secret
    monkeypatch.setattr(resolver, "TEXT", (quote or "") + " " + _QUOTE_SOURCE)

    def encode(answer):
        del answer["domain_reason"]
        answer["citations"][0]["quote"] = [{"value": secret}] if field == "nested" else quote
        if field == "reason":
            answer[field] = secret
        return json.dumps(answer)

    path = resolver.original(tmp_path, monkeypatch, pending={}, encode=encode)
    audit, _ = resolver.validate(path)
    row = audit["decisions"][0]
    assert row["status"] == "pending" and row["final_ref"] is None
    receipt = contract._validate_journal(row["attempt_journal_refs"][0], None, None)
    assert "reply_context" not in receipt and secret not in json.dumps(receipt)
    assert len(receipt["calls"]) == 1
    assert receipt["calls"][0]["error_code"] == "paper_selection_reply_redacted"


@pytest.mark.parametrize("quote", ["Basic a", _QUOTE_SOURCE[:1201]])
@pytest.mark.parametrize("damage", ["last_char", "wrong_source", "missing_source", "out_of_range"])
def test_failed_quote_cannot_borrow_a_later_reply(tmp_path, monkeypatch, quote, damage):
    monkeypatch.setattr(resolver, "TEXT", _QUOTE_SOURCE)
    replies = []

    def encode(answer):
        if not replies:
            del answer["domain_reason"]
            item = answer["citations"][0]
            item["quote"] = quote
            if damage == "last_char":
                item["quote"] = quote[:-1] + "!"
            elif damage == "missing_source":
                del item["source_ref"]
            else:
                item["source_ref"] = "s1" if damage == "wrong_source" else "s99"
        replies.append(json.dumps(answer))
        return replies[-1]

    path = resolver.original(tmp_path, monkeypatch, pending={}, encode=encode)
    audit, _ = resolver.validate(path)
    row = audit["decisions"][0]
    assert len(replies) == 1 and row["status"] == "pending" and not row["citations"]
    receipt = contract._validate_journal(row["attempt_journal_refs"][0], None, None)
    assert receipt["calls"][0]["reply"] is None
    assert receipt["calls"][0]["error_code"] == "paper_selection_reply_redacted"


_SENSITIVE_KEYS = (
    "api_token",
    "API-Token",
    "access_token",
    "AuthToken",
    "refresh-token",
    "ID_TOKEN",
    "token",
    "Authorization",
    "Proxy-Authorization",
    "api_key",
    "X-API-Key",
    "secret",
    "client_secret",
    "Password",
    "cookie",
    "Set-Cookie",
    "headers",
    "credentials",
    "session_token",
    "bearer_token",
    "github_token",
    "oauth_token",
    "secret_token",
)


@pytest.mark.parametrize("key", _SENSITIVE_KEYS)
def test_nested_credentials_never_survive_screen_or_replay(tmp_path, monkeypatch, key):
    from sage_vllm_daily.agents.harness import Trace

    value = "synthetic-review"
    nested = [{"note": [{key: value}]}]
    assert value not in json.dumps(Trace().clean(nested))
    assert value not in Trace().clean(f"{key}={value}")
    for location in ("quote", "top", "deep"):

        def encode(answer):
            if location == "quote":
                answer["citations"][0]["quote"] = {key: value}
            elif location == "top":
                answer[key] = value
            else:
                answer["reason"] = nested
            return json.dumps(answer)

        directory = tmp_path / location
        directory.mkdir()
        _check_rejected(directory, monkeypatch, encode)


def _check_rejected(directory, monkeypatch, encode):
    replies = []

    def capture(answer):
        replies.append(encode(answer))
        return replies[-1]

    path = resolver.original(directory, monkeypatch, pending={}, encode=capture)
    audit, inputs = resolver.validate(path)
    resolver.model(monkeypatch, encode=capture)
    recovered, _ = resolver.validate(resolver.resolve(path, directory))
    for count, result in enumerate((audit, recovered), 1):
        row = result["decisions"][0]
        assert row["status"] == "pending" and row["final_ref"] is None
        assert result["usage"]["cumulative"]["tokens"] == 30 * count
        receipt = contract._validate_journal(row["attempt_journal_refs"][-1], None, None)
        assert "reply_context" not in receipt and "synthetic-review" not in json.dumps(receipt)
        (call,) = receipt["calls"]
        assert call["reply"] is None and call["error_code"] == "paper_selection_reply_redacted"
        assert call["trace"][0]["go_allowance_usd"] == 0.001
        raw = replies[count - 1]
        with pytest.raises(ValueError, match="journal_reply_trace"):
            contract._journal_reply(
                dict(
                    call,
                    reply=raw,
                    error_code="ValidationError",
                    trace=[{"reply_sha256": contract.sha(raw.encode())}],
                ),
                receipt["decision"],
                inputs["candidates"][row["card_id"]],
                contract.POLICY_SHA256,
            )


@pytest.mark.parametrize(
    "bad",
    [
        {"source_ref": "s1", "quote": "Not in source."},
        [[{"quote": "not in the source"}]],
        [{"quote": {"note": [{"quote": resolver.TEXT}]}}],
        [{"note": {"quote": "missing"}, "api_token": "synthetic-review"}],
    ],
)
def test_misplaced_quotes_are_not_evidence(tmp_path, monkeypatch, bad):
    _check_rejected(tmp_path, monkeypatch, lambda answer: json.dumps(dict(answer, citations=bad)))


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        42,
        "",
        {"note": "retry"},
        [[{"quote": None}]],
        {
            key: 42
            for key in (
                "input_tokens",
                "output_tokens",
                "total_tokens",
                "cached_tokens",
                "reasoning_tokens",
            )
        },
    ],
)
def test_ordinary_bad_containers_can_retry(tmp_path, monkeypatch, bad):
    replies = []

    def encode(answer):
        if not replies:
            answer["citations"] = bad
        replies.append(json.dumps(answer))
        return replies[-1]

    path = resolver.original(tmp_path, monkeypatch, pending={}, encode=encode)
    audit, _ = resolver.validate(path)
    row = audit["decisions"][0]
    assert row["status"] == "keep"
    journal = contract._validate_journal(row["attempt_journal_refs"][0], None, None)
    assert len(replies) == 2 and [call["reply"] for call in journal["calls"]] == replies


@pytest.mark.parametrize(
    "pairs,code",
    [
        ([("s2", "missing")], "literal"),
        ([("s9", resolver.TEXT[:7])], "source"),
        ([("s2", resolver.TEXT), ("s2", "missing")], "literal"),
        ([("s2", resolver.TEXT[:7]), ("s2", "missing longer")], "literal"),
    ],
)
def test_all_sources_checked_before_short_quote(tmp_path, monkeypatch, pairs, code):
    replies = []

    def encode(answer):
        if not replies:
            answer["citations"] = [dict(source_ref=s, quote=q) for s, q in pairs]
        replies.append(json.dumps(answer))
        return replies[-1]

    path = resolver.original(tmp_path, monkeypatch, pending={}, encode=encode)
    audit, _ = resolver.validate(path)
    row = audit["decisions"][0]
    assert row["status"] == "keep"
    ref = row["attempt_journal_refs"][0]
    journal = contract._validate_journal(ref, None, None)
    assert [c["error_code"] for c in journal["calls"]] == ["paper_selection_citation_" + code, None]
    failed = journal["calls"][0]
    failed["error_code"] = "paper_selection_reply_schema"
    _reject_copy(tmp_path, journal)
    failed["error_code"] = "paper_selection_citation_" + code
    malformed = json.loads(failed["reply"])
    del malformed["domain_reason"]
    failed["reply"] = json.dumps(malformed)
    failed["trace"][0]["reply_sha256"] = contract.sha(failed["reply"].encode())
    _reject_copy(tmp_path, journal)


def _reject_copy(tmp_path, journal):
    path = tmp_path / "changed.json"
    raw = contract.canonical(journal)
    path.write_bytes(raw)
    with pytest.raises(ValueError, match="journal_reply"):
        contract._validate_journal(dict(path=str(path), sha256=contract.sha(raw)), None, None)


@pytest.mark.parametrize("damage", ["missing", "changed", "duplicate"])
def test_modern_success_requires_one_wire_digest(tmp_path, monkeypatch, damage):
    path = resolver.original(tmp_path, monkeypatch, pending={})
    audit, _ = resolver.validate(path)
    ref = audit["decisions"][0]["attempt_journal_refs"][0]
    journal = contract._validate_journal(ref, None, None)
    call = journal["calls"][0]
    trace = call["trace"]
    if damage == "missing":
        del trace[0]["reply_sha256"]
    elif damage == "changed":
        call["reply"] += " "
    else:
        trace.append({"reply_sha256": trace[0]["reply_sha256"]})
    _reject_copy(tmp_path, journal)


@pytest.mark.parametrize(
    "text", ["Time to first token: 42 ms.", "Names become [redacted] before encoding."]
)
@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("alias", ["s2", "s9"])
def test_mixed_citations_retry_and_replay(tmp_path, monkeypatch, text, index, alias):
    monkeypatch.setattr(resolver, "TEXT", text)
    replies = []

    def encode(answer):
        if not replies:
            answer["citations"].insert(index, {"source_ref": alias, "quote": "missing"})
        replies.append(escaped(answer))
        return replies[-1]

    path = resolver.original(tmp_path, monkeypatch, count=2, pending={1: "quote"}, encode=encode)
    audit, inputs = resolver.validate(path)
    first = audit["decisions"][0]
    assert first["status"] == "keep" and len(replies) == 4
    ref = first["attempt_journal_refs"][0]
    before = Path(ref["path"]).read_bytes()
    failed, success = json.loads(before)["calls"]
    expected = "literal" if alias == "s2" else "source"
    assert failed["error_code"] == "paper_selection_citation_" + expected
    assert success["error_code"] is None and failed["reply"] == replies[0]
    replies.clear()
    calls = resolver.model(monkeypatch, encode=encode)
    pending, _ = resolver.validate(resolver.resolve(path, tmp_path))
    assert len(calls) == 1 and pending["decisions"][1]["status"] == "pending"
    assert pending["usage"]["cumulative"]["tokens"] == 150
    resumed, _ = resolver.validate(retry(tmp_path, audit, inputs))
    assert len(calls) == 2 and resumed["decisions"][0]["cache_hit"]
    assert resumed["usage"]["cumulative"]["tokens"] == 150
    assert Path(ref["path"]).read_bytes() == before


@pytest.mark.parametrize(
    "bad", ["Time to first token: 42 ms.", "[redacted]", "Bearer synthetic-review"]
)
@pytest.mark.parametrize("index", [0, 1])
def test_bad_source_cannot_hide_other_unbound_text(tmp_path, monkeypatch, bad, index):
    def encode(answer):
        answer["citations"] = [{"source_ref": "s2", "quote": "missing"}]
        answer["citations"].insert(index, {"source_ref": "s9", "quote": bad})
        return escaped(answer)

    _check_rejected(tmp_path, monkeypatch, encode)


@pytest.mark.parametrize("value", ["", None, [], {}])
def test_empty_sensitive_key_is_still_sensitive(tmp_path, monkeypatch, value):
    from sage_vllm_daily.agents.harness import Trace

    def encode(answer):
        answer["citations"][0]["quote"] = {"api_token": value}
        return json.dumps(answer)

    assert Trace().clean({"api_token": value}) == {"api_token": "[redacted]"}
    _check_rejected(tmp_path, monkeypatch, encode)


@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.parametrize("shape", ["missing", "short", "secret", "object", "nested"])
def test_error_code_alone_cannot_bypass_protocol(tmp_path, monkeypatch, count, shape):
    replies = []

    def encode(answer):
        if not replies:
            if shape == "missing":
                del answer["mechanism"]
            else:
                answer["citations"][0]["quote"] = "missing"
        replies.append(json.dumps(answer))
        return replies[-1]

    path = resolver.original(
        tmp_path, monkeypatch, count=count, pending={1: "quote"}, encode=encode
    )
    audit, inputs = resolver.validate(path)
    ref = audit["decisions"][0]["attempt_journal_refs"][0]
    attempt = Path(ref["path"])
    index = attempt.parent.parent / "journal-index" / (contract.digest(str(attempt)) + ".json")
    journal = json.loads(attempt.read_bytes())
    call = journal["calls"][0]
    # Recreate the wire/trace pair of a pre-redaction writer once. From here
    # on only the error code and outer file checksums may change.
    if shape in {"secret", "object", "nested"}:
        answer = json.loads(call["reply"])
        citations = answer["citations"]
        if shape == "secret":
            citations[0]["quote"] = {"api_token": "synthetic-review"}
        else:
            answer["citations"] = citations[0] if shape == "object" else [citations]
        call["reply"] = json.dumps(answer)
        call["trace"][0]["reply_sha256"] = contract.sha(call["reply"].encode())
        call["error_code"] = "ValidationError"
    original_code = call["error_code"]
    original_bytes = contract.canonical(journal)
    calls = resolver.model(monkeypatch)
    for code in (
        "HarnessError",
        "ValueError",
        "Other",
        "paper_selection_reply_schema",
        "paper_selection_citation_source",
        "ValidationError",
        "",
        None,
    ):
        if code == original_code and shape in {"missing", "short"}:
            continue
        call["error_code"] = code
        raw = contract.canonical(journal)
        call["error_code"] = original_code
        assert contract.canonical(journal) == original_bytes
        attempt.write_bytes(raw)
        ref["sha256"] = audit["files_sha256"][str(attempt)] = contract.sha(raw)
        for entry in audit["journal_refs"]:
            if entry["path"] == str(attempt):
                entry.update(ref)
        index.write_bytes(contract.canonical(ref))
        path.write_bytes(contract.canonical(audit))
        with pytest.raises(ValueError, match="journal_reply"):
            resolver.validate(path)
        if count == 2:
            with pytest.raises(ValueError, match="journal_reply"):
                resolver.resolve(path, tmp_path, output=f"resolve-{code}")
        with pytest.raises(ValueError, match="journal_reply"):
            retry(tmp_path, audit, inputs, output=f"retry-{code}")
        assert not calls


@pytest.mark.parametrize("missing", [False, True])
def test_paid_v1_plaintext_replays_without_hash(tmp_path, monkeypatch, missing):
    from test_cross_day_closeout import _historical_exclude_journal, _rewrite_journal

    monkeypatch.setattr(resolver, "TEXT", "Time to first token: 42 ms.")
    _, candidate, ref, journal = _historical_exclude_journal(tmp_path, reply_hash=False)
    calls = journal["calls"]
    answer = json.loads(calls[-1]["reply"])
    answer["novelty"] = "independent"
    calls[-1].update(reply=json.dumps(answer), error_code=None)
    journal["decision"] = contract.decision_from_reply(
        calls[-1]["reply"],
        journal["decision"]["card_id"],
        candidate,
        policy_sha256=contract.LEGACY_KEEP_POLICY_SHA256,
    )
    if missing:
        del answer["mechanism"]
        calls[0].update(reply=json.dumps(answer), error_code="ValidationError")
    else:
        calls.pop(0)
        calls[0]["attempt"] = 1
        journal["usage"] = calls[0]["usage"]
        journal["billing"] = contract.billing_sum([calls[0]["billing"]])
    _rewrite_journal(ref, journal)
    before = Path(ref["path"]).read_bytes()
    assert contract._validate_journal(ref, None, None) == journal
    assert Path(ref["path"]).read_bytes() == before
    for key, value in (
        ("attempt_id", "0" * 32),
        ("policy_sha256", contract.LEGACY_KEEP_POLICY_SHA256),
    ):
        _rewrite_journal(ref, dict(journal, **{key: value}))
        with pytest.raises(ValueError, match="journal_reply_trace"):
            contract._validate_journal(ref, None, None)


@pytest.mark.parametrize(
    "code",
    [
        "HarnessError",
        "ValueError",
        "_InvalidFinalJSON",
        "BudgetExceeded",
        "ModelRateLimited",
        "ModelTransportError",
        "_OutputTruncated",
    ],
)
@pytest.mark.parametrize("raw", [None, "", "{invalid"])
def test_only_no_reply_errors_without_an_object(code, raw):
    trace = [{"reply_sha256": contract.sha(raw.encode())}] if raw else []
    call = dict(reply=raw, trace=trace, error_code=code)

    def replay():
        return contract._journal_reply(call, {}, {}, contract.POLICY_SHA256)

    assert replay() == raw
    for invalid in (None, "Other", "ValidationError", "paper_selection_citation_literal"):
        call["error_code"] = invalid
        with pytest.raises(ValueError, match="journal_reply"):
            replay()
    if raw:
        call["error_code"] = code
        call["reply"] += " "
        with pytest.raises(ValueError, match="journal_reply_trace"):
            replay()


@pytest.mark.parametrize(
    "raw",
    [
        '{"api_token":"synthetic-review",',
        r'{"api\u005ftoken":null,',
        r'"\u005bredacted\u005d" trailing',
        "Bearer synthetic-review",
    ],
)
def test_invalid_json_still_checks_raw_and_decoded_text(raw):
    call = dict(
        reply=raw,
        trace=[{"reply_sha256": contract.sha(raw.encode())}],
        error_code="_InvalidFinalJSON",
    )
    with pytest.raises(ValueError, match="journal_reply_trace"):
        contract._journal_reply(call, {}, {}, contract.POLICY_SHA256)


@pytest.mark.parametrize("index", [0, 1])
def test_first_source_error_wins_when_both_fail(tmp_path, monkeypatch, index):
    replies = []

    def encode(answer):
        if not replies:
            answer["citations"] = [{"source_ref": "s2", "quote": "missing"}]
            answer["citations"].insert(index, {"source_ref": "s9", "quote": "missing"})
        replies.append(json.dumps(answer))
        return replies[-1]

    path = resolver.original(tmp_path, monkeypatch, pending={}, encode=encode)
    audit, _ = resolver.validate(path)
    ref = audit["decisions"][0]["attempt_journal_refs"][0]
    journal = contract._validate_journal(ref, None, None)
    codes = ["paper_selection_citation_source", "paper_selection_citation_literal"]
    assert [c["error_code"] for c in journal["calls"]] == [codes[index], None]
    journal["calls"][0]["error_code"] = codes[1 - index]
    _reject_copy(tmp_path, journal)


def test_hashless_failure_requires_its_own_paid_request(tmp_path):
    from test_cross_day_closeout import _historical_exclude_journal, _rewrite_journal

    _, _, ref, journal = _historical_exclude_journal(tmp_path, reply_hash=False)
    first, second = journal["calls"]
    first.update(trace=[], usage=contract._usage_sum([]), billing=contract.billing_from_trace([]))
    journal.update(
        usage=second["usage"], billing=contract.billing_sum([first["billing"], second["billing"]])
    )
    _rewrite_journal(ref, journal)
    with pytest.raises(ValueError, match="journal_reply_trace"):
        contract._validate_journal(ref, None, None)
