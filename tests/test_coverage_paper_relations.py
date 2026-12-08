"""Generation, replay and the stdlib deployment gate share the relation contract."""

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest
from test_coverage_arxiv_announcements import check, gate, paper_fixture
from test_reader_publication import native_review

from sage_vllm_daily.daily_report import relation_audit
from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.publication import decide_publication, receipt_from_native
from sage_vllm_daily.daily_report.reader_delivery import replay_reader_review, review_passages
from sage_vllm_daily.daily_report.relation_audit import bind_relation_audit, validate_relation_audit

ROOT = Path(__file__).resolve().parents[1]
BELIEF_METHOD = (
    "本研究提出演化信念记忆框架，把面向任务的命题提议与基于证据的验证同持久信念状态结合起来。"
    "每条信念由环境级命题、当前状态及相关交互证据共同表示，未解决的命题可跨任务边界保留，供后续任务使用。"
)


def relation_fixture(tmp_path, case="cache"):
    values = paper_fixture(tmp_path)
    _, collection, cards, report, deliveries = values
    identity, delivery = next(iter(deliveries.items()))
    method, source = (
        (
            BELIEF_METHOD,
            "We introduce Evolving Belief Memory (EBM), a non-parametric continual-learning framework "
            "that couples task-directed proposition proposal and evidence-based validation with a persistent belief state. "
            "EBM represents each belief as an environment-level proposition together with its current status "
            "and associated interaction evidence. Unresolved propositions persist across task boundaries for later tasks.",
        )
        if case == "belief_memory"
        else (
            "方法通过分组缓存和请求合并减少重复计算。",
            "The method groups cached states and merges requests to reduce repeated work.",
        )
    )
    cards[0]["evidence_items"].append(
        {
            "item_id": "method",
            "source_type": "arxiv_section",
            "locator": "https://arxiv.org/html/2611.00001v1#method",
            "text": source,
        }
    )
    sources = gate._paper_sources(
        cards[0], collection["records"][0], abstract_locator=cards[0]["event"]["url"]
    )
    entries = {
        identity: {
            "fields": {**delivery["final"], "optimization": method},
            "source_sha256": gate._reader_hash(sources),
        }
    }
    # Read the exact displayed entry, rather than auditing a separate method snippet.
    entry_path = tmp_path / "reader-entries.json"
    entry_path.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    fields = json.loads(entry_path.read_bytes())[identity]["fields"]
    delivery["final"] = fields
    report[identity]["content"].update(fields)
    _, catalog = review_passages(sources)
    method_refs = [ref for ref, row in catalog.items() if row["source_id"].startswith("method | ")]
    reply = {
        key: {
            "verdict": "not_applicable" if key == "sequence" else "supported",
            "display_field": field,
            "source_quote": source,
            "citations": method_refs,
            "reason": "原文与稿件均无顺序主张；方法动作有原文支持。结论=not_applicable"
            if key == "sequence"
            else "稿件的归因及对照与引文一致。结论=supported",
        }
        for key, field in relation_audit.DIMENSIONS.items()
    }
    delivery["receipt"] = native_review(fields, sources)
    delivery["receipt"]["paper_relations"] = bind_relation_audit(reply, fields, sources, catalog)
    return values, fields, sources, reply


def assert_rejected(values, fields, sources):
    receipt = next(iter(values[4].values()))["receipt"]
    before = copy.deepcopy(values)
    with pytest.raises((ValueError, KeyError)):
        replay_reader_review(receipt, fields, sources)
    normalized = receipt_from_native(receipt, fields, sources)
    assert decide_publication("paper", normalized, fields, sources).status != "ready"
    with pytest.raises(gate.CoverageError, match="Paper relationship receipt"):
        check(values)
    assert values == before


@pytest.mark.parametrize("case", ["cache", "belief_memory"])
def test_bound_not_applicable_passes_generation_replay_publication_and_deployment(
    tmp_path, monkeypatch, case
):
    values, fields, sources, reply = relation_fixture(tmp_path, case)
    receipt = next(iter(values[4].values()))["receipt"]
    before = copy.deepcopy(values)
    generator = ModelGenerator(None)
    monkeypatch.setattr(generator, "_generate", lambda *a, **k: json.dumps(reply))
    assert (
        generator.audit_paper_relations("arxiv:2612.06712", fields, sources)
        == receipt["paper_relations"]
    )
    validate_relation_audit(receipt["paper_relations"], fields, sources)
    replay_reader_review(receipt, fields, sources)
    normalized = receipt_from_native(receipt, fields, sources)
    assert decide_publication("paper", normalized, fields, sources).status == "ready"
    assert check(values)["paper_counts"]["included"] == 1
    assert values == before


@pytest.mark.parametrize(
    "fault",
    [
        "attribution",
        "comparison",
        "not_established",
        "missing_reason",
        "empty_reason",
        "no_declaration",
        "negated_declaration",
        "no_conclusion",
        "conflicting_conclusion",
        "nonfinal_conclusion",
        "empty_quote",
        "invented_quote",
        "no_citations",
        "wrong_source",
        "wrong_offset",
        "wrong_anchor_quote",
        "partial_display",
        "missing_dimension",
        "stale_sources",
        "stale_fields",
    ],
)
def test_forged_not_applicable_is_rejected_by_replay_publication_and_deployment(tmp_path, fault):
    values, fields, sources, _ = relation_fixture(tmp_path)
    relation = next(iter(values[4].values()))["receipt"]["paper_relations"]
    sequence = relation["checks"]["sequence"]
    if fault in {"attribution", "comparison"}:
        relation["checks"][fault].update(verdict="not_applicable", reason=sequence["reason"])
    elif fault == "not_established":
        sequence.update(verdict="not_established", reason="原文缺少顺序证据。结论=not_established")
    elif fault == "missing_reason":
        del sequence["reason"]
    elif fault == "empty_reason":
        sequence["reason"] = ""
    elif fault == "no_declaration":
        sequence["reason"] = "没有找到证据。结论=not_applicable"
    elif fault == "negated_declaration":
        sequence["reason"] = "并非原文与稿件均无顺序主张。结论=not_applicable"
    elif fault == "no_conclusion":
        sequence["reason"] = "原文与稿件均无顺序主张。"
    elif fault == "conflicting_conclusion":
        sequence["reason"] = "原文与稿件均无顺序主张。结论=contradicted"
    elif fault == "nonfinal_conclusion":
        sequence["reason"] += " 仍需核对。"
    elif fault == "empty_quote":
        sequence["source_quote"] = ""
    elif fault == "invented_quote":
        sequence["source_quote"] = "Not an excerpt of any cited source."
    elif fault == "no_citations":
        sequence["citations"] = []
    elif fault == "wrong_source":
        sequence["citations"][0]["source_id"] = "unknown source"
    elif fault == "wrong_offset":
        sequence["citations"][0]["start"] += 1
    elif fault == "wrong_anchor_quote":
        sequence["citations"][0]["quote"] += " changed"
    elif fault == "partial_display":
        sequence["display_quote"] = fields["optimization"][:5]
    elif fault == "missing_dimension":
        del relation["checks"]["comparison"]
    else:
        relation["source_sha256" if fault == "stale_sources" else "fields_sha256"] = "0" * 64
    assert_rejected(values, fields, sources)


@pytest.mark.parametrize("field", ["title_zh", "problem", "optimization", "effects_and_limits"])
@pytest.mark.parametrize(
    "claim",
    [
        "先搬运缓存，再合并请求。",
        "执行前搬运缓存。",
        "执行后合并请求。",
        "在执行之前搬运缓存。",
        "执行之后合并请求。",
        "请求完成后搬运缓存。",
        "随后合并请求。",
        "然后合并请求。",
        "同时搬运缓存并执行请求。",
        "并行搬运缓存。",
        "重叠执行请求。",
        "当前迭代为下一迭代准备缓存。",
        "下一迭代复用本轮缓存。",
        "第一阶段搬运缓存。",
        "Preload KV before execution.",
        "Merge requests after execution.",
        "First group cached states, then merge requests.",
        "The next iteration reuses cached states.",
        "Overlap transfers with concurrent execution.",
        "Parallel requests follow sequential phases.",
    ],
)
def test_not_applicable_checks_every_displayed_field_even_with_fresh_hashes(tmp_path, field, claim):
    values, fields, sources, reply = relation_fixture(tmp_path)
    fields[field] = claim
    # Re-seal all hashes and display quotes so a stale binding cannot mask the rule.
    identity, delivery = next(iter(values[4].items()))
    (tmp_path / "reader-entries.json").write_text(
        json.dumps({identity: {"fields": fields}}, ensure_ascii=False), encoding="utf-8"
    )
    values[3][identity]["content"].update(fields)
    receipt = delivery["receipt"]
    relation = receipt["paper_relations"]
    receipt["fields_sha256"] = relation["fields_sha256"] = gate._reader_hash(fields)
    for key, display_field in relation_audit.DIMENSIONS.items():
        relation["checks"][key]["display_quote"] = fields[display_field]
    _, catalog = review_passages(sources)
    with pytest.raises(ValueError, match="paper_relation_sequence_claimed"):
        bind_relation_audit(reply, fields, sources, catalog)
    assert_rejected(values, fields, sources)


@pytest.mark.parametrize("pattern", ["_FINAL_VERDICT", "_NO_SEQUENCE_REVIEW", "_SEQUENCE_CLAIM"])
def test_standalone_gate_patterns_cannot_drift_from_relation_audit(pattern):
    native, deployment = getattr(relation_audit, pattern), getattr(gate, pattern)
    assert (deployment.pattern, deployment.flags) == (native.pattern, native.flags)
    assert gate.PAPER_RELATIONS == relation_audit.DIMENSIONS


def test_coverage_gate_loads_and_accepts_bound_receipt_without_site_packages(tmp_path):
    values, _, _, _ = relation_fixture(tmp_path, "belief_memory")
    _, collection, cards, report, deliveries = values
    payload = tmp_path / "gate-input.json"
    payload.write_text(
        json.dumps(
            dict(
                collection=collection,
                cards=cards,
                report=report,
                deliveries=deliveries,
                manifest={},
            ),
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    code = (
        "import json,runpy,sys; from pathlib import Path; "
        "gate=runpy.run_path(sys.argv[1]); "
        "assert 'pydantic' not in sys.modules and 'sage_vllm_daily' not in sys.modules; "
        "print(json.dumps(gate['_paper_coverage'](**json.loads(Path(sys.argv[2]).read_bytes()))))"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            code,
            str(ROOT / "deploy/daily-report/coverage_gate.py"),
            str(payload),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["paper_counts"]["included"] == 1
