"""Failed binding diagnostics retain evidence without changing the original gates."""

import copy
import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from test_paper_evidence_refresh import paper_with_search_evidence
from test_paper_reader_pipeline import PaperGenerator

from sage_vllm_daily.agents.harness import HarnessError, LLMClient, Trace
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.daily_report.binding_diagnostics import (
    MAX_FAILURES,
    binding_failure_artifact,
    record_binding_failure,
)
from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader import reader_source_hash
from sage_vllm_daily.daily_report.reader_delivery import ReaderReviewProtocol, review_passages
from sage_vllm_daily.daily_report.relation_audit import DIMENSIONS, RelationAuditError
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report
from sage_vllm_daily.retrieval.contracts import ArxivSource, Window


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def response(content):
    return httpx.Response(
        200,
        json={
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
    )


def relation_reply(quote):
    return {
        key: {
            "verdict": "supported",
            "display_field": field,
            "source_quote": quote,
            "citations": ["p1"],
            "reason": "Synthetic full-field review. 结论=supported",
        }
        for key, field in DIMENSIONS.items()
    }


@pytest.mark.parametrize("quote", ["Preload  KV", "Preload ... waiting.", "Different passage."])
def test_real_relation_binding_keeps_literal_rejection_and_metadata_only_trace(quote):
    sources = {"paper": "Preload KV before execution. Reduce waiting."}
    fields = {"optimization": "Preload KV.", "effects_and_limits": "Reduce waiting."}
    raw = json.dumps(relation_reply(quote))
    calls = []

    def network(request):
        calls.append(json.loads(request.content))
        return response(raw)

    with LLMClient(
        ModelConfig("https://model.invalid/v1", "fake"),
        api_key="synthetic-credential",
        transport=httpx.MockTransport(network),
    ) as client:
        generator = ModelGenerator(client)
        with pytest.raises(RelationAuditError, match="^paper_relation_unknown_source_quote$"):
            generator.audit_paper_relations("paper", fields, sources)
        [failure] = binding_failure_artifact(generator)["failures"]
        assert failure["reply_sha256"] == sha(raw)
        assert failure["reply_chars"] == len(raw)
        assert failure["fields_sha256"] == reader_source_hash(fields)
        check = failure["failed_reply"]["sequence"]
        assert check["source_quote"]["text"] == quote
        assert check["source_quote"]["sha256"] == sha(quote)
        [selected] = check["selected_sources"]
        assert selected["passage"] == "p1"
        assert selected["quote_sha256"] == sha(sources["paper"])
        assert selected["start"] == 0 and selected["end"] == len(sources["paper"])
        assert quote not in client.trace.to_jsonl()
        assert sources["paper"] not in json.dumps(failure)
        assert "reason" not in json.dumps(failure)
    assert len(calls) == 1
    assert calls[0]["max_tokens"] == 1536
    assert "tools" not in calls[0]


def test_successful_relation_and_evidence_have_no_diagnostic_output():
    sources = {"paper": "Preload KV. The latency is 10 ms."}
    fields = {"optimization": "Preload KV.", "effects_and_limits": "Latency is 10 ms."}
    replies = iter(
        [
            relation_reply("Preload KV."),
            {
                "result": {"scope": "serving", "fact": "Latency is 10 ms.", "citations": ["p1"]},
                "boundary": None,
            },
        ]
    )
    with LLMClient(
        ModelConfig("https://model.invalid/v1", "fake"),
        api_key="synthetic-credential",
        transport=httpx.MockTransport(lambda _: response(json.dumps(next(replies)))),
    ) as client:
        generator = ModelGenerator(client)
        assert generator.audit_paper_relations("paper", fields, sources)["status"] == "verified"
        assert generator.plan_reader_evidence("paper", sources)["key_facts"]
        assert binding_failure_artifact(generator) is None
        assert len(client.trace.records) == 2


def test_real_numeric_repair_records_each_actual_candidate_and_keeps_two_attempt_limit():
    sources = {"paper": "Latency is 10 ms.\n\nThe device count is 8 GPUs.\n\nBatch size is 32."}
    plan = {
        "result": {
            "scope": "serving",
            "fact": "Latency is 10 ms on 8 GPUs at batch 32.",
            "citations": ["p1"],
        },
        "boundary": None,
    }
    original = copy.deepcopy(plan)
    replies = iter([plan, {"repairs": [{"kind": "result", "citations": ["p2"]}]}])
    calls = []

    def network(request):
        calls.append(json.loads(request.content))
        return response(json.dumps(next(replies)))

    with LLMClient(
        ModelConfig("https://model.invalid/v1", "fake"),
        api_key="synthetic-credential",
        transport=httpx.MockTransport(network),
    ) as client:
        generator = ModelGenerator(client)
        with pytest.raises(ReaderReviewProtocol, match="^reader_evidence_unanchored_number$"):
            generator.plan_reader_evidence("paper", sources)
        first, second = binding_failure_artifact(generator)["failures"]
        assert set(first["number_gaps"][0]["missing_numbers"]) == {"8", "32"}
        assert second["number_gaps"][0]["missing_numbers"] == ["32"]
        candidate = second["failed_plan"]["result"]
        assert candidate["fact"]["text"] == plan["result"]["fact"]
        assert [ref["text"] for ref in candidate["citations"]["items"]] == ["p1", "p2"]
        assert second["input_plan"]["result"]["citations"]["count"] == 1
        assert second["citation_patches"][0]["kind"] == "result"
        assert second["attempt"] == 2
        assert plan == original
        assert plan["result"]["fact"] not in client.trace.to_jsonl()
    assert len(calls) == 2
    assert all(call["max_tokens"] == 1536 and "tools" not in call for call in calls)


def test_original_response_credential_gate_precedes_failure_capture():
    sources = {"paper": "A public source."}
    with LLMClient(
        ModelConfig("https://model.invalid/v1", "fake"),
        api_key="synthetic-private-value",
        transport=httpx.MockTransport(
            lambda _: response(json.dumps(relation_reply("synthetic-private-value")))
        ),
    ) as client:
        generator = ModelGenerator(client)
        with pytest.raises(HarnessError, match="contains a credential"):
            generator.audit_paper_relations(
                "paper", {"optimization": "a", "effects_and_limits": "b"}, sources
            )
        assert binding_failure_artifact(generator) is None
        assert "synthetic-private-value" not in client.trace.to_jsonl()


def capture(generator, reply, *, candidate=None):
    sources = {"paper": "A public source with 10 ms."}
    _, catalog = review_passages(sources)
    record_binding_failure(
        generator,
        stage="paper_relations" if candidate is None else "reader_evidence_plan",
        card_id="paper",
        error_code="paper_relation_unknown_source_quote",
        raw=json.dumps(reply),
        sources=sources,
        catalog=catalog,
        reply=reply,
        candidate=candidate,
        fields={"optimization": "a", "effects_and_limits": "b"},
    )


@pytest.mark.parametrize("secret", ["private-secret", "12345"])
def test_known_credentials_are_discarded_before_truncation_or_numeric_canonicalization(secret):
    generator = SimpleNamespace(client=SimpleNamespace(trace=Trace(secrets=(secret,))))
    plan = {
        "result": {"scope": "serving", "fact": "x" * 295 + secret, "citations": ["p1"]},
        "boundary": None,
    }
    capture(generator, plan, candidate=plan)
    [failure] = binding_failure_artifact(generator)["failures"]
    assert failure["discarded_credentials"]
    assert "failed_plan" not in failure and "number_gaps" not in failure
    assert secret not in json.dumps(failure)


def test_projection_bounds_omit_reasons_unknown_keys_and_source_bodies():
    generator = SimpleNamespace(client=SimpleNamespace(trace=Trace()))
    quote = "x" * 10000
    reply = relation_reply(quote)
    reply["sequence"]["citations"] = ["p1"] * 100
    reply["sequence"]["reason"] = "PRIVATE REASON DO NOT RETAIN"
    reply["unknown"] = {"private": "PRIVATE UNKNOWN DO NOT RETAIN"}
    capture(generator, reply)
    [failure] = binding_failure_artifact(generator)["failures"]
    check = failure["failed_reply"]["sequence"]
    assert check["source_quote"]["text"] == "x" * 2048
    assert check["source_quote"]["chars"] == 10000 and check["source_quote"]["truncated"]
    assert check["source_quote"]["sha256"] == sha(quote)
    assert check["citations"]["count"] == 100 and len(check["citations"]["items"]) == 8
    assert len(check["selected_sources"]) == 8
    assert "PRIVATE" not in json.dumps(failure)
    for _ in range(MAX_FAILURES + 2):
        capture(generator, reply)
    artifact = binding_failure_artifact(generator)
    assert len(artifact["failures"]) == MAX_FAILURES and artifact["omitted_failures"] == 3
    assert artifact["recorded_failures"] == MAX_FAILURES
    assert artifact["total_failures"] == MAX_FAILURES + 3
    assert len(generator.client.trace.records) == MAX_FAILURES + 3
    assert generator.client.trace.records[-1]["diagnostic_omitted"]
    assert generator.client.trace.records[-1]["reply_sha256"] == sha(json.dumps(reply))


def test_long_canonical_number_is_omitted_whole_and_still_rejected():
    huge = "1234567890" * 6
    sources = {"paper": "Latency is 10 ms."}
    plan = {
        "result": {"scope": "serving", "fact": f"Latency is {huge} ms.", "citations": ["p1"]},
        "boundary": None,
    }
    generator = SimpleNamespace(client=SimpleNamespace(trace=Trace()))
    capture(generator, plan, candidate=plan)
    [gap] = binding_failure_artifact(generator)["failures"][0]["number_gaps"]
    assert gap["missing_number_count"] == 1 and gap["numbers_omitted"] == 1
    assert gap["missing_numbers"] == [] and len(gap["missing_numbers_sha256"]) == 64
    from sage_vllm_daily.daily_report.reader_delivery import bind_reader_evidence

    _, catalog = review_passages(sources)
    with pytest.raises(ReaderReviewProtocol, match="reader_evidence_unanchored_number"):
        bind_reader_evidence(plan, sources, catalog=catalog)


def test_authorization_text_is_cleaned_before_bounded_quote_projection():
    generator = SimpleNamespace(client=SimpleNamespace(trace=Trace()))
    quote = "x" * 2040 + " Bearer unregistered-private-value"
    capture(generator, relation_reply(quote))
    check = binding_failure_artifact(generator)["failures"][0]["failed_reply"]["sequence"]
    assert "unregistered-private-value" not in json.dumps(check)
    assert check["source_quote"]["sha256"] == sha(quote)
    assert check["source_quote"]["chars"] == len(quote)


@pytest.mark.parametrize("quote", [None, ["invalid"], "bad\ud800quote"])
def test_invalid_projection_tokens_cannot_break_safe_json_serialization(quote):
    generator = SimpleNamespace(client=SimpleNamespace(trace=Trace()))
    reply = relation_reply(quote)
    reply["sequence"]["verdict"] = []
    capture(generator, reply)
    json.dumps(binding_failure_artifact(generator), ensure_ascii=False).encode("utf-8")


def test_real_report_failure_persists_bounded_artifact_and_manifest_sha(tmp_path, monkeypatch):
    paper, _ = paper_with_search_evidence()
    paper.final_status, paper.review_status = "passed", "auto_passed"
    paper.report_section = ReportSectionAssignment(
        section_id="papers", reason="论文来源", evidence_item_ids=["abstract"], status="confirmed"
    )
    day = paper.event.occurred_at.date()
    input_path = tmp_path / "cards.jsonl"
    input_path.write_text(paper.model_dump_json() + "\n", encoding="utf-8")
    original_input = input_path.read_bytes()
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "manifest.json").write_text("{}", encoding="utf-8")
    collection = SimpleNamespace(
        request=SimpleNamespace(
            window=Window.for_day(day), sources=[ArxivSource(queries=['all:"KV cache"'])]
        ),
        status="complete",
        records=[
            SimpleNamespace(
                source_type="arxiv",
                metadata=SimpleNamespace(
                    identifier=paper.event.arxiv_id, version=paper.event.version
                ),
                record_id=f"arxiv:{paper.event.arxiv_id}",
            )
        ],
        materials=[],
    )
    monkeypatch.setattr("sage_vllm_daily.retrieval.storage.replay_collection", lambda _: collection)

    class DiagnosedPaperGenerator(PaperGenerator):
        audit_paper_relations = ModelGenerator.audit_paper_relations

    calls = []

    def network(request):
        calls.append(json.loads(request.content))
        return response(json.dumps(relation_reply("Synthetic nonexistent source quote.")))

    with LLMClient(
        ModelConfig("https://model.invalid/v1", "fake"),
        api_key="synthetic-credential",
        transport=httpx.MockTransport(network),
    ) as client:
        generator = DiagnosedPaperGenerator()
        generator.client = client
        output = tmp_path / "report"
        with pytest.raises(DailyReportFailed):
            run_daily_report(
                input_path,
                output,
                generator,
                day=day,
                source_collection_path=archive,
                collection_complete=True,
                direct_reader_writing=True,
            )
    artifact_path = output / "reader-binding-failures.json"
    artifact = json.loads(artifact_path.read_bytes())
    [failure] = artifact["failures"]
    assert failure["error_code"] == "paper_relation_unknown_source_quote"
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["status"] == "failed" and manifest["next_action"] == "review_paper_relations"
    assert (
        manifest["artifacts"][artifact_path.name]
        == hashlib.sha256(artifact_path.read_bytes()).hexdigest()
    )
    assert "Synthetic nonexistent source quote." not in (output / "model.trace.jsonl").read_text()
    assert input_path.read_bytes() == original_input
    assert not (output / "report.docx").exists()
    assert len(calls) == 1
