"""Synthetic offline auth/prose separation and strictly source-bound legacy replay."""

import copy
import json
import runpy
from pathlib import Path

import httpx
import pytest

from sage_vllm_daily.agents.harness import LLMClient, Trace
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts import paper_screening as contract
from sage_vllm_daily.contracts._auth_redaction import legacy_redact_auth
from sage_vllm_daily.operators.search import paper_high_value as operator

CID = "arxiv:2612.00001@v1"
KEY = "synthetic-offline-private-key"
PROSE = "The method uses basic concepts and basic properties as a bearer of evidence."


def candidate(quote=PROSE):
    return {
        "title": "Synthetic LLM inference study",
        "version": "v1",
        "sources": {"body": "Prefix. " + quote + " Suffix."},
        "source_order": ["body"],
        "source_kinds": {"body": "section"},
        "source_sha256": contract.source_digest({"body": "Prefix. " + quote + " Suffix."}),
        "substantive_sources": True,
        "omitted_source_ids": [],
    }


def answer(quote=PROSE, reason="仅讨论 basic properties 与 bearer of evidence，属于局部方法。"):
    return {
        "domain_relevant": True,
        "domain_reason": "涉及大模型推理机制。",
        "status": "exclude",
        "impact": "local",
        "support": "partial",
        "novelty": "unclear",
        "reason": reason,
        "mechanism": "仅复用已有方法。",
        "boundary": "仅依据合成离线材料。",
        "citations": [{"source_ref": "s1", "quote": quote}],
    }


def seal(tmp_path, journal):
    path = tmp_path / "attempt-0001.json"
    raw = contract.canonical(journal)
    path.write_bytes(raw)
    return {"path": str(path), "sha256": contract.sha(raw)}


def legacy(tmp_path, *, quote=PROSE, reason="仅复用已有机制。", count=1):
    context = candidate(quote)
    reply = answer(quote, reason)
    reply["citations"] *= count
    raw = json.dumps(reply, ensure_ascii=False, indent=2)
    decision = contract.decision_from_reply(raw, CID, context)
    trace = [
        {
            "kind": "llm",
            "tokens": 30,
            "elapsed_seconds": 0.25,
            "reply_sha256": contract.sha(raw.encode()),
            "go_allowance_usd": 0.001,
        }
    ]
    billing = contract.billing_from_trace(trace)
    usage = {"tokens": 30, "requests": 1, "seconds": 0.25}
    journal = {
        "fingerprint": contract.digest("synthetic-offline-fingerprint"),
        "policy_sha256": contract.POLICY_SHA256,
        "reply_context": {
            key: context[key]
            for key in (
                "title",
                "sources",
                "source_order",
                "source_kinds",
                "substantive_sources",
                "omitted_source_ids",
            )
        },
        "decision": decision,
        "calls": [
            {
                "attempt": 1,
                "reply": legacy_redact_auth(raw),
                "error_code": None,
                "trace": trace,
                "usage": usage,
                "billing": billing,
            }
        ],
        "usage": usage,
        "billing": billing,
    }
    return context, journal, raw, seal(tmp_path, journal)


@pytest.mark.parametrize(
    "text",
    [
        "Authorization: Basic dXNlcjpwYXNz",
        "authorization: basic ajpk",
        "Proxy-Authorization=Bearer lowercasesecret",
        "Authorization: Bearer eyJ...",
        "Bearer sk-synthetic-123",
        "bearer sk-synthetic-123",
        "basic dXNlcjpwYXNz",
        "basic ajpk",
        "basic ajpk，后接中文也不能放出凭据",
        "Basic private",
        "Bearer PRIVATE",
        "Bearer private",
        "bearer eyJhbGciOiJIUzI1NiJ9.e30.signature",
        "basic a" + "b" * 40,
        "Bearer unregistered-private-value",
    ],
)
def test_real_authentication_remains_redacted(text):
    assert Trace().clean(text) == "[redacted]"


@pytest.mark.parametrize(
    "text", [PROSE, "basic concepts", "basic properties.", "bearer of responsibility", "bearer of"]
)
def test_lowercase_prose_is_not_an_auth_scheme(text):
    assert Trace().clean(text) == text


def test_registered_secret_and_sensitive_fields_still_override_prose():
    trace = Trace(secrets=("basic concepts", "of"))
    assert "basic concepts" not in trace.clean("basic concepts")
    assert trace.clean({"Authorization": "basic concepts", "api_key": "ordinary"}) == {
        "Authorization": "[redacted]",
        "api_key": "[redacted]",
    }


@pytest.mark.parametrize("mode", ["reply-context", "candidate", "historical-inputs", "portable"])
def test_legacy_redaction_replays_only_in_memory_with_original_hash(tmp_path, mode):
    context, journal, original, ref = legacy(tmp_path)
    assert journal["calls"][0]["reply"] != original
    supplied = None
    if mode in {"candidate", "historical-inputs"}:
        journal.pop("reply_context")
        supplied = context
        if mode == "historical-inputs":
            inputs = {
                "candidates": {CID: context},
                "history_sha256": contract.digest({}),
                "model_fingerprint": contract.digest("synthetic-model"),
            }
            path = tmp_path / "inputs.json"
            path.write_bytes(contract.canonical(inputs))
            ref["candidate_inputs_ref"] = {
                "path": str(path),
                "sha256": contract.sha(path.read_bytes()),
            }
            ref["candidate_policy_sha256"] = contract.POLICY_SHA256
            journal["fingerprint"] = contract.candidate_fingerprint(
                CID, context, inputs["history_sha256"], inputs["model_fingerprint"]
            )
            supplied = None
        ref = seal(tmp_path, journal) | {
            key: value for key, value in ref.items() if key.startswith("candidate_")
        }
    before = {path: path.read_bytes() for path in tmp_path.glob("*.json")}
    context_before = copy.deepcopy(context)
    validate = contract._validate_journal
    if mode == "portable":
        validate = runpy.run_path(contract.__file__)["_validate_journal"]
    assert validate(ref, journal["fingerprint"], None, candidate=supplied) == journal
    assert context == context_before
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize(
    "change",
    [
        "one-byte",
        "trace-hash",
        "missing-hash",
        "masked-hash",
        "multiple-hashes",
        "source-text",
        "source-ref",
        "source-offset",
        "quote-hash",
        "decision",
        "non-source-marker",
        "unbound-word",
        "duplicate-key",
        "quote-alias",
        "marker-removed",
        "one-of-many-unknown",
    ],
)
def test_legacy_redaction_rejects_every_unproved_reconstruction(tmp_path, change):
    context, journal, original, _ = legacy(tmp_path)
    call = journal["calls"][0]
    if change == "one-byte":
        call["reply"] += " "
    elif change == "missing-hash":
        del call["trace"][0]["reply_sha256"]
    elif change == "masked-hash":
        call["trace"][0]["reply_sha256"] = contract.sha(call["reply"].encode())
    elif change == "trace-hash":
        call["trace"][0]["reply_sha256"] = "0" * 64
    elif change == "multiple-hashes":
        call["trace"].append({"reply_sha256": call["trace"][0]["reply_sha256"]})
    elif change == "source-text":
        journal["reply_context"]["sources"]["body"] = "A different immutable source."
    elif change == "source-ref":
        journal["decision"]["citations"][0]["source_id"] = "other"
    elif change == "source-offset":
        journal["decision"]["citations"][0]["start"] += 1
    elif change == "quote-hash":
        journal["decision"]["citations"][0]["sha256"] = "0" * 64
    elif change == "decision":
        journal["decision"]["reason"] += "篡改"
    elif change in {"non-source-marker", "one-of-many-unknown"}:
        call["reply"] = call["reply"].replace("仅复用已有机制。", "[redacted]")
    elif change == "unbound-word":
        call["reply"] = call["reply"].replace("[redacted]", "other words", 1)
    elif change == "duplicate-key":
        call["reply"] = '{"status":"keep",' + call["reply"][1:]
    elif change == "quote-alias":
        call["reply"] = call["reply"].replace('"s1"', '"s2"')
    else:
        call["reply"] = original + " "
    ref = seal(tmp_path, journal)
    before = Path(ref["path"]).read_bytes()
    with pytest.raises(ValueError, match="^paper_selection_journal_reply_trace$"):
        contract._validate_journal(ref, None, None)
    assert Path(ref["path"]).read_bytes() == before


@pytest.mark.parametrize(
    "quote",
    [
        "The source contains Bearer sk-synthetic-123 for the example.",
        "The source contains Authorization: Basic dXNlcjpwYXNz",
        "The source contains basic ajpk in the example.",
        "The source contains bearer sk-synthetic-123 for the example.",
    ],
)
def test_source_anchoring_and_matching_hash_never_unmask_real_auth(tmp_path, quote):
    _, _, _, ref = legacy(tmp_path, quote=quote)
    with pytest.raises(ValueError, match="^paper_selection_journal_reply_trace$"):
        contract._validate_journal(ref, None, None)


@pytest.mark.parametrize("count", [2, 3])
def test_multiple_exact_bound_citation_values_have_deterministic_replay(tmp_path, count):
    _, journal, _, ref = legacy(tmp_path, count=count)
    assert contract._validate_journal(ref, None, None) == journal


def test_legacy_non_source_prose_is_never_guessed_even_with_genuine_hash(tmp_path):
    _, _, _, ref = legacy(tmp_path, reason="仅讨论 basic properties，没有执行机制。")
    with pytest.raises(ValueError, match="^paper_selection_journal_reply_trace$"):
        contract._validate_journal(ref, None, None)


def test_legacy_reconstruction_rechecks_json_duplicates_after_a_matching_hash(tmp_path):
    _, journal, original, _ = legacy(tmp_path)
    original = '{"status":"exclude",' + original[1:]
    call = journal["calls"][0]
    call["reply"] = legacy_redact_auth(original)
    call["trace"][0]["reply_sha256"] = contract.sha(original.encode())
    ref = seal(tmp_path, journal)
    with pytest.raises(ValueError, match="^paper_selection_journal_reply_trace$"):
        contract._validate_journal(ref, None, None)


def mock_model(monkeypatch, raw):
    original = LLMClient.__init__

    def init(self, config, **kwargs):
        def network(_):
            return httpx.Response(
                200,
                json={
                    "choices": [{"finish_reason": "stop", "message": {"content": raw}}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                },
            )

        original(self, config, **kwargs, api_key=KEY, transport=httpx.MockTransport(network))

    monkeypatch.setattr(LLMClient, "__init__", init)


def screen(tmp_path, context):
    return operator.screen_one_candidate(
        CID,
        context,
        fingerprint=contract.digest("synthetic-offline-fingerprint"),
        directory=tmp_path,
        config=ModelConfig("https://model.invalid/v1", "offline"),
        history={},
        max_attempts=1,
    )


def test_new_reply_hash_mismatch_is_rejected_before_cache_seal(tmp_path, monkeypatch):
    raw = json.dumps(answer(), ensure_ascii=False)
    mock_model(monkeypatch, raw)
    complete = LLMClient.complete

    def mismatched(self, *args, **kwargs):
        result = complete(self, *args, **kwargs)
        self.trace._records[result.trace_index]["reply_sha256"] = "0" * 64
        return result

    monkeypatch.setattr(LLMClient, "complete", mismatched)
    row = screen(tmp_path, candidate())
    assert row["status"] == "pending" and row["final_ref"] is None
    receipt = contract._validate_journal(row["attempt_journal_refs"][0], None, None)
    assert receipt["calls"][0]["trace"][0]["reply_sha256"] == "0" * 64


@pytest.mark.parametrize(
    "reason",
    [
        "仅讨论 basic concepts，没有新的执行机制。",
        "仅讨论 basic properties。",
        "仅讨论 bearer of evidence，没有实际机制。",
    ],
)
def test_new_prose_in_quote_and_reason_seals_a_self_consistent_journal(
    tmp_path, monkeypatch, reason
):
    raw = json.dumps(answer(reason=reason), ensure_ascii=False)
    mock_model(monkeypatch, raw)
    context = candidate()
    row = screen(tmp_path, context)
    ref = row["attempt_journal_refs"][0]
    journal = contract._validate_journal(ref, row["input_fingerprint"], None, candidate=context)
    assert journal["calls"][0]["reply"] == raw
    assert journal["calls"][0]["trace"][0]["reply_sha256"] == contract.sha(raw.encode())
    assert journal["decision"]["status"] == "exclude"


@pytest.mark.parametrize(
    "unsafe",
    [
        "Bearer sk-synthetic-123",
        "Authorization: Basic dXNlcjpwYXNz",
        KEY,
        "basic " + KEY,
        "bearer " + KEY,
        "encoded-secret",
        "encoded-auth",
    ],
)
@pytest.mark.parametrize("field", ["reason", "quote"])
def test_new_auth_cannot_seal_dead_journal_or_leak_decision(tmp_path, monkeypatch, unsafe, field):
    text = (
        KEY
        if unsafe == "encoded-secret"
        else "Bearer sk-synthetic-123"
        if unsafe == "encoded-auth"
        else unsafe
    )
    quote = "The method uses " + text + " in this example." if field == "quote" else PROSE
    raw = json.dumps(answer(quote, "仅用于离线测试：" + text), ensure_ascii=False)
    if unsafe in {"encoded-secret", "encoded-auth"}:
        raw = raw.replace(text, "".join(f"\\u{ord(char):04x}" for char in text))
    mock_model(monkeypatch, raw)
    if KEY in text and field == "reason":
        # The harness already discards registered secrets, including JSON escapes,
        # before returning any raw response to the operator. Keep its safe failure
        # and paid usage in the normal pending journal, with no reply digest.
        row = screen(tmp_path, candidate(quote))
        assert row["status"] == "pending"
        journal = contract._validate_journal(row["attempt_journal_refs"][0], None, None)
        assert journal["calls"][0]["reply"] is None
        assert journal["calls"][0]["error_code"] == "HarnessError"
        assert journal["usage"]["tokens"] == 30
        assert all(text not in path.read_text(encoding="utf-8") for path in tmp_path.glob("*.json"))
        return
    row = screen(tmp_path, candidate(quote))
    assert row["status"] == "pending" and not (tmp_path / "final.json").exists()
    ref = row["attempt_journal_refs"][0]
    receipt = contract._validate_journal(ref, row["input_fingerprint"], None)
    assert receipt["calls"][0]["reply"] is None
    assert receipt["calls"][0]["error_code"] == "paper_selection_reply_redacted"
    assert "reply_context" not in receipt
    if KEY in text:
        # A source containing a registered secret is rejected before model I/O.
        assert receipt["calls"][0]["usage"]["tokens"] == 0
    else:
        assert receipt["calls"][0]["trace"][0]["reply_sha256"] == contract.sha(raw.encode())
        assert receipt["calls"][0]["usage"]["tokens"] == 30
        assert receipt["calls"][0]["usage"]["requests"] == 1
    assert text not in Path(ref["path"]).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "phrase",
    [
        "Basic attention",
        "basic self-attention",
        "basic KV-cache",
        "Basic attention and basic concepts",
        "Bearer of evidence",
        "Bearer of information",
        "basic cross-attention",
        "Basic multi-head attention",
        "Basic multi-query decoding",
        "Basic attention with [redacted] identifiers",
    ],
)
def test_bound_technical_terms_replay_both_masks(tmp_path, monkeypatch, phrase):
    quote = phrase + " improves performance."
    context, old, _, ref = legacy(tmp_path, quote=quote)
    before = Path(ref["path"]).read_bytes()
    assert contract._validate_journal(ref, None, None, candidate=context) == old
    assert Path(ref["path"]).read_bytes() == before
    raw = json.dumps(answer(quote), ensure_ascii=False)
    assert Trace().clean(raw) != raw
    mock_model(monkeypatch, raw)
    row = screen(tmp_path / "new", context)
    assert row["status"] == "exclude"
    journal = contract._validate_journal(
        row["attempt_journal_refs"][0], None, None, candidate=context
    )
    assert journal["calls"][0]["reply"] == Trace().clean(raw)
    assert journal["calls"][0]["trace"][0]["reply_sha256"] == contract.sha(raw.encode())


def test_unbound_technical_quote_is_only_pending(tmp_path, monkeypatch):
    raw = json.dumps(answer("Basic attention invented by the model."))
    mock_model(monkeypatch, raw)
    row = screen(tmp_path, candidate())
    assert row["status"] == "pending"
    journal = contract._validate_journal(row["attempt_journal_refs"][0], None, None)
    assert journal["usage"]["tokens"] == 30 and journal["calls"][0]["reply"] is None


@pytest.mark.parametrize("quote", ["Basic attention", "basic transformer"])
def test_quote_cannot_strip_header_prefix(tmp_path, monkeypatch, quote):
    context = candidate("Authorization: " + quote)
    mock_model(monkeypatch, json.dumps(answer(quote)))
    row = screen(tmp_path, context)
    assert row["status"] == "pending"
    receipt = contract._validate_journal(row["attempt_journal_refs"][0], None, None)
    assert receipt["calls"][0]["reply"] is None and receipt["usage"]["requests"] == 1


@pytest.mark.parametrize(
    "quote",
    [
        "The prompt replaces each personal name with [redacted] before encoding.",
        "We specify a basic transformer in plain language.",
        "We provide a basic understanding of pretraining.",
    ],
)
def test_bound_plaintext_is_preserved(tmp_path, monkeypatch, quote):
    context, journal, original, ref = legacy(tmp_path, quote=quote)
    assert contract._validate_journal(ref, None, None) == journal
    mock_model(monkeypatch, original)
    row = screen(tmp_path / "new", context)
    assert row["status"] == "exclude"
    saved = contract._validate_journal(row["attempt_journal_refs"][0], None, None)
    assert saved["calls"][0]["reply"] == original


@pytest.mark.parametrize("field", ["quote", "reason"])
@pytest.mark.parametrize(
    "value",
    [
        "Authorization: Basic dXNlcjpwYXNz",
        "Proxy-Authorization: Bearer synthetic",
        "Bearer synthetic",
        "Bearer eyJhbGciOiJIUzI1NiJ9.e30.signature",
        "Basic ajpk",
        "Basic aBcD12345xYz",
        "https://example:synthetic@example.invalid",
        "api_key=synthetic",
        "sk-synthetic-example",
        "[redacted]",
    ],
)
def test_rejected_even_with_matching_digest(tmp_path, monkeypatch, field, value):
    quote = "The paper illustrates " + value if field == "quote" else PROSE
    reason = "合成样例：" + value if field == "reason" else "合成样例。"
    context, journal, raw, ref = legacy(tmp_path, quote=quote, reason=reason)
    if value == "[redacted]" and field == "quote":
        context = candidate()
        journal["reply_context"]["sources"] = context["sources"]
        ref = seal(tmp_path, journal)
    with pytest.raises(ValueError):
        contract._validate_journal(ref, None, None, candidate=context)
    mock_model(monkeypatch, raw)
    row = screen(tmp_path / "new", context)
    assert row["status"] == "pending" and row["final_ref"] is None
    saved = contract._validate_journal(row["attempt_journal_refs"][0], None, None)
    assert saved["usage"]["requests"] == 1
    assert saved["calls"][0]["reply"] is None and "reply_context" not in saved
