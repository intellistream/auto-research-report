"""Offline regressions for the Item 73 reader failures and their strict boundaries."""

import copy
import json
from contextlib import ExitStack
from types import SimpleNamespace

import pytest
import test_reader_publication as publication_fixtures
from test_daily_hybrid_routing import FakeClient
from test_paper_relation_audit import example
from test_production_daily_report import DAY

from sage_vllm_daily.agents.harness import Trace, _OutputTruncated
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.daily_report import model_setup
from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.model_routing import HybridModelGenerator
from sage_vllm_daily.daily_report.prose import unexplained_english
from sage_vllm_daily.daily_report.reader import reader_field_issue
from sage_vllm_daily.daily_report.reader_delivery import (
    ReaderReviewProtocol,
    _display_numbers_anchored,
    _display_quantity_text,
    _unanchored_fact_numbers,
    bind_reader_evidence,
    bind_reader_review,
    replay_reader_review,
    review_passages,
    validate_reader_evidence,
)
from sage_vllm_daily.daily_report.relation_audit import (
    RelationAuditError,
    bind_relation_audit,
    validate_relation_audit,
)
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report

card = publication_fixtures.card
pipeline = publication_fixtures.pipeline


def test_report_deep_client_uses_high_without_changing_initial_config(monkeypatch):
    created = []

    class Client:
        def __init__(self, config, **kwargs):
            self.config = config
            self.trace = kwargs["trace"]
            created.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(model_setup, "LLMClient", Client)
    config = ModelConfig.for_report("opencode-go")
    before = copy.deepcopy(config)
    with ExitStack() as stack:
        generator = model_setup.report_generator(stack, config)
        assert generator.deep_client.config.reasoning_effort == "high"
        assert generator.deep_client.config.thinking is True
        assert generator.deep_client.config.max_tokens == 16384
        assert generator.deep_client.config.timeout_seconds == 240
        assert generator.client.config.max_tokens == 8192
    assert config == before
    assert len(created) == 2


@pytest.mark.parametrize(
    ("fact", "source"),
    [
        ("40 万最大长度", "400000 tokens"),
        ("约500万", "5,000,000"),
        ("约500万", "5M"),
        ("1.5万条样本", "15K samples"),
        ("1.5 亿词元", "150M tokens"),
        ("10亿样本", "1B samples"),
        ("0.001", "1e-3"),
        ("LMSYS-Chat-1M", "LMSYS-Chat-1M"),
        ("Llama-3", "Llama-3"),
        ("DeepSeek-V3", "DeepSeek-V3"),
        ("Qwen2.5-72B", "Qwen2.5-72B"),
        ("RTX-4090", "RTX-4090"),
    ],
)
def test_quantity_equivalence_in_both_plan_and_display(fact, source):
    assert not _unanchored_fact_numbers(fact, source)
    assert _display_numbers_anchored(fact, source)
    sources = {"paper": source}
    _, catalog = review_passages(sources)
    plan = bind_reader_evidence(
        {"result": {"scope": "serving", "fact": fact, "citations": ["p1"]}, "boundary": None},
        sources,
        catalog=catalog,
    )
    assert validate_reader_evidence(plan, sources) == plan


@pytest.mark.parametrize(
    ("fact", "source"),
    [
        ("40 万最大长度", "300000 tokens"),
        ("约500万", "4000000 samples"),
        ("-1.5%", "+1.5%"),
        ("-3.2 ms", "+3.2 ms"),
        ("变化 -1", "变化 +1"),
        ("(-1)", "(+1)"),
        ("-1e-3%", "+1e-3%"),
    ],
)
def test_wrong_quantities_and_negative_readings_still_fail(fact, source):
    assert _unanchored_fact_numbers(fact, source)
    assert not _display_numbers_anchored(fact, source)
    sources = {"paper": source}
    _, catalog = review_passages(sources)
    with pytest.raises(ReaderReviewProtocol, match="reader_evidence_unanchored_number"):
        bind_reader_evidence(
            {"result": {"scope": "serving", "fact": fact, "citations": ["p1"]}, "boundary": None},
            sources,
            catalog=catalog,
        )


@pytest.mark.parametrize("text", ["版本5MB", "5MiB", "5Mbps", "40万一失败", "40万岁", "1亿万种"])
def test_count_scales_do_not_consume_identifiers_bytes_or_nonquantity_words(text):
    assert _display_quantity_text(text) == text


def test_identifier_hyphen_does_not_invent_negative_anchor():
    assert _unanchored_fact_numbers("使用LMSYS-Chat-1M数据集", "LMSYS Chat 1M") == set()
    assert _unanchored_fact_numbers("采用Llama-3和RTX-4090", "Llama 3; RTX 4090") == set()


def no_sequence_example():
    fields, _, _, reply = example()
    fields["optimization"] = "方法通过分组缓存和请求合并减少重复计算。"
    sources = {
        "paper": "The method groups cached states and merges requests to reduce repeated work."
    }
    _, catalog = review_passages(sources)
    for check in reply.values():
        check.update(source_quote=sources["paper"], citations=["p1"])
    reply["sequence"].update(
        verdict="not_applicable",
        reason="原文与稿件均没有声称具体执行顺序；方法动作均有原文支持。结论=not_applicable",
    )
    return fields, sources, catalog, reply


def test_relation_with_explicit_no_sequence_claim_is_applicable_and_replayable(monkeypatch):
    fields, sources, catalog, reply = no_sequence_example()
    receipt = bind_relation_audit(reply, fields, sources, catalog)
    assert receipt["status"] == "verified"
    assert receipt["checks"]["sequence"]["verdict"] == "not_applicable"
    assert validate_relation_audit(receipt, fields, sources) == receipt
    generator = ModelGenerator(None)
    monkeypatch.setattr(generator, "_generate", lambda *a, **k: json.dumps(reply))
    assert (
        generator.audit_paper_relations("arxiv:2612.06712", fields, sources)["status"] == "verified"
    )


def test_belief_memory_incident_current_status_is_not_an_execution_sequence():
    fields, _, _, reply = no_sequence_example()
    fields["optimization"] = (
        "本研究提出演化信念记忆框架，把面向任务的命题提议与基于证据的验证同持久信念状态结合起来。"
        "每条信念由环境级命题、当前状态及相关交互证据共同表示，未解决的命题可跨任务边界保留，供后续任务使用。"
    )
    sources = {
        "paper": (
            "We introduce Evolving Belief Memory (EBM), a non-parametric continual-learning framework "
            "that couples task-directed proposition proposal and evidence-based validation with a persistent belief state. "
            "EBM represents each belief as an environment-level proposition together with its current status "
            "and associated interaction evidence."
        )
    }
    _, catalog = review_passages(sources)
    for check in reply.values():
        check["source_quote"] = sources["paper"]
    receipt = bind_relation_audit(reply, fields, sources, catalog)
    assert receipt["status"] == "verified"
    validate_relation_audit(receipt, fields, sources)


@pytest.mark.parametrize(
    "method",
    [
        "先搬运缓存，再合并请求。",
        "在执行之前搬运缓存。",
        "执行之后合并请求。",
        "请求完成后搬运缓存。",
        "先搬运缓存。",
        "同时搬运缓存并执行请求。",
        "当前迭代与下一迭代重叠执行。",
        "Preload KV before execution.",
        "First group cached states, then merge requests.",
    ],
)
def test_no_sequence_verdict_cannot_waive_an_actual_order_claim(method):
    fields, sources, catalog, reply = no_sequence_example()
    fields["optimization"] = method
    with pytest.raises(RelationAuditError, match="paper_relation_sequence_claimed"):
        bind_relation_audit(reply, fields, sources, catalog)
    reply["sequence"].update(
        verdict="not_established", reason="原文未支持该执行顺序。结论=not_established"
    )
    assert bind_relation_audit(reply, fields, sources, catalog)["status"] == "needs_revision"


@pytest.mark.parametrize(
    "mutation", ["reason", "source", "dimension", "conclusion", "negated", "missing_conclusion"]
)
def test_not_applicable_requires_explicit_review_and_literal_method_evidence(mutation):
    fields, sources, catalog, reply = no_sequence_example()
    if mutation == "reason":
        reply["sequence"]["reason"] = "未找到证据。结论=not_applicable"
    elif mutation == "source":
        reply["sequence"].update(source_quote="", citations=[])
    elif mutation == "dimension":
        reply["comparison"] = {**reply["sequence"], "display_field": "effects_and_limits"}
    elif mutation == "negated":
        reply["sequence"]["reason"] = "并非原文与稿件均无顺序主张。结论=not_applicable"
    elif mutation == "missing_conclusion":
        reply["sequence"]["reason"] = "原文与稿件均无顺序主张。"
    else:
        reply["sequence"]["reason"] = "原文与稿件均无顺序主张。结论=contradicted"
    with pytest.raises(RelationAuditError):
        bind_relation_audit(reply, fields, sources, catalog)


@pytest.mark.parametrize(
    "term",
    "GPTQ JIT AWQ CT FP8 BF16 FP16 INT4 INT8 NVFP4 MXFP4 KV MoE MLA MTP DCP FA3 ROCm CUDA XPU NPU SLO TTFT TPOT ITL QPS LRU AITER Triton FlashAttention".split(),
)
def test_standard_inference_terms_are_allowed_in_chinese_prose(term):
    text = f"通过{term}减少模型加载期间的重复计算，保留原有执行条件。"
    assert unexplained_english(text) == []
    assert reader_field_issue("optimization", text, ()) is None


def test_standard_terms_do_not_waive_untranslated_english_sentences():
    text = "通过 GPTQ 和 JIT 优化 CT 加载路径，减少同一模型的重复编译。"
    assert reader_field_issue("optimization", text, ()) is None
    assert reader_field_issue("optimization", text + " This greatly improves everything.", ())


@pytest.mark.parametrize("length", [256, 320, 321])
def test_effect_length_keeps_counterexamples_and_still_has_a_hard_cap(length):
    core = "但对照中存在退化：命中率从0.3499降至0.3242；另一组从0.2720降至0.1540，拒绝率为55.54%。"
    text = core + "仅适用该组请求回放条件。" * 30
    text = text[: length - 1] + "。"
    assert len(text) == length
    issue = reader_field_issue("effects_and_limits", text, ())
    assert (issue is None) == (length <= 320)
    if issue:
        assert "320" in issue


def test_long_counterexample_has_room_in_source_bound_review_and_checkpoint():
    effect = (
        "回放结果存在退化：命中率从0.3499降至0.3242，拒绝率为55.54%。"
        + "该结果只适用于此组回放请求。" * 20
    )
    effect = effect[:255] + "。"
    assert len(effect) == 256
    fields = {**publication_fixtures.FIELDS_VALUE, "effects_and_limits": effect}
    sources = {"paper": effect}
    _, catalog = review_passages(sources)
    receipt = bind_reader_review(
        {
            "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
            "key_facts": [
                {
                    "kind": "result",
                    "present": True,
                    "fact": "请求回放出现命中率退化。",
                    "citations": ["p1"],
                    "display_quote": effect,
                }
            ],
        },
        fields,
        sources,
        catalog=catalog,
    )
    assert receipt["status"] == "verified"
    replay_reader_review(receipt, fields, sources)


def test_local_draft_rejection_retains_the_specific_reason(pipeline, tmp_path):
    source, archive, _, reader_generator = pipeline()

    class Rejected(reader_generator, ModelGenerator):
        def __init__(self):
            ModelGenerator.__init__(self, SimpleNamespace(trace=Trace()))
            self.payloads = []

        def _generate(self, *args, **kwargs):
            fields = dict(publication_fixtures.FIELDS_VALUE)
            fields["effects_and_limits"] = "同组请求回放存在退化边界。" * 30
            return json.dumps(fields)

        def write_reader_entry(self, card_id, sources, **kwargs):
            return self.draft_reader_entry(card_id, sources)

    target = tmp_path / "local-rejection"
    with pytest.raises(DailyReportFailed, match="reader_projection"):
        run_daily_report(
            source,
            target,
            Rejected(),
            day=DAY,
            source_collection_path=archive,
            direct_reader_writing=True,
        )
    [diagnostic] = target.rglob("reader-draft-failures.json")
    [failure] = json.loads(diagnostic.read_bytes())
    assert "320" in failure["unresolved"]["effects_and_limits"]
    assert "同组请求回放存在退化边界。" not in json.dumps(failure, ensure_ascii=False)


@pytest.mark.parametrize("isolating", [False, True])
@pytest.mark.parametrize("failure_stage", ["draft", "audit"])
def test_truncated_priority_keeps_budget_and_later_verified_checkpoints(
    pipeline, tmp_path, isolating, failure_stage
):
    source, archive, cards, reader_generator = pipeline(3)
    failed_id = cards[1].card_id
    flash = FakeClient(selected=[{"subject_id": failed_id, "reason": "重点技术改动"}])
    deep = FakeClient(deep=True)
    flash.trace = deep.trace = Trace()
    deep.error = _OutputTruncated("synthetic-private-truncation-detail")
    state_dir = tmp_path / "budget"

    class Truncated(reader_generator, HybridModelGenerator):
        def __init__(self):
            HybridModelGenerator.__init__(self, flash, deep, max_deep_calls=12, state_dir=state_dir)
            self.payloads = []
            self.written = []

        def write_reader_entry(self, card_id, sources, **kwargs):
            self.written.append(card_id)
            if card_id == failed_id and failure_stage == "draft":
                return ModelGenerator.write_reader_entry(self, card_id, sources)
            return reader_generator.write_reader_entry(self, card_id, sources)

        def audit_reader_entry(self, card_id, fields, sources):
            if card_id == failed_id and failure_stage == "audit":
                self._generate(
                    "reader_entry",
                    {"sources": sources},
                    f"reader-entry:{card_id}:draft",
                    require_json=True,
                )
            return reader_generator.audit_reader_entry(self, card_id, fields, sources)

    generator = Truncated()
    target = tmp_path / "isolated-deep"
    if failure_stage == "draft":
        with pytest.raises(DailyReportFailed, match="reader_projection"):
            run_daily_report(
                source,
                target,
                generator,
                day=DAY,
                source_collection_path=archive,
                direct_reader_writing=True,
                isolate_reader_failures=isolating,
            )
    else:
        run_daily_report(
            source,
            target,
            generator,
            day=DAY,
            source_collection_path=archive,
            direct_reader_writing=True,
            isolate_reader_failures=isolating,
        )
    [delivery_path] = target.rglob("reader-delivery.json")
    deliveries = json.loads(delivery_path.read_bytes())
    assert all(
        deliveries[c.card_id]["receipt"]["status"] == "verified" for c in (cards[0], cards[2])
    )
    failed = deliveries[failed_id]["receipt"]
    assert failed["status"] == "unverified"
    assert failed["error_type"] == "HybridDeepFailed"
    assert failed["cause_type"] == "_OutputTruncated"
    assert generator.written == [c.card_id for c in cards]
    state = json.loads((state_dir / "state.json").read_bytes())
    assert state["deep_calls"] == 1 and state["pending"] is None
    assert state["failure_types"][failed_id] == "_OutputTruncated"
    assert len(deep.calls) == 1
    assert len(flash.calls) == (1 if failure_stage == "draft" else 3)
    output = delivery_path.parent
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["status"] == ("failed" if failure_stage == "draft" else "complete_with_pending")
    if failure_stage == "draft":
        assert manifest["error_code"] == "report_completion_below_minimum"
    else:
        assert manifest["completion_ratio"] == 1
    diagnostics = json.loads((output / "diagnostics.json").read_bytes())
    assert diagnostics["reader_blockers"][failed_id]["cause_type"] == "_OutputTruncated"
    assert "synthetic-private-truncation-detail" not in json.dumps(deliveries)
    assert "synthetic-private-truncation-detail" not in json.dumps(diagnostics)
    publication = json.loads((output / "publication-decisions.json").read_bytes())
    assert {r["item_id"] for r in publication["ready_items"]} == {
        cards[0].card_id,
        cards[2].card_id,
    }
    assert failed_id not in {r["item_id"] for r in publication["ready_items"]}
