"""Offline positive/negative coverage of every rule, including T1 acceptance cards."""

import hashlib
import json
import socket
from decimal import Decimal

import pytest

from sage_vllm_daily.eval.seeds import generate_cases, load_gold
from sage_vllm_daily.review import ReportProfile, extract_numbers, rule_review, rules
from sage_vllm_daily.review.loop import CompositeReviewer
from sage_vllm_daily.review.rules import (
    _CONDITIONS,
    _metric,
    _negated,
    condition_absence_confirmed,
    condition_is_undisclosed,
)
from sage_vllm_daily.schemas import (
    Analysis,
    EvidenceCard,
    EvidenceCardV2,
    EvidenceItem,
    ReviewIssue,
    ReviewVerdict,
)


def missing_condition(card, name, *, full=True):
    parts = {
        "hardware": "Hardware: synthetic accelerator.",
        "model": "Model: synthetic model.",
        "workload": "Workload: 1024 elements.",
        "baseline": "Baseline: fixture-before.",
    }
    evidence(
        card, "Latency from 100 us to 80 us. " + " ".join(v for k, v in parts.items() if k != name)
    )
    setattr(
        card.measurements[0].conditions, "baseline_revision" if name == "baseline" else name, None
    )
    card.sources[0].scope = "full_text" if full else "selected_excerpt"
    return card


@pytest.mark.parametrize("name", list(_CONDITIONS))
@pytest.mark.parametrize("disclosed", [True, False])
@pytest.mark.parametrize("full", [True, False])
def test_complete_text_or_card_disclaimer_does_not_prove_absence(card, name, disclosed, full):
    missing_condition(card, name, full=full)
    if disclosed:
        card.limitations.append(f"来源未说明 {name}")
    found = issues_of(card, "condition_missing")
    assert len(found) == 1
    assert found[0].severity == "major"
    assert found[0].target == "search"
    assert found[0].search_hint


@pytest.mark.parametrize("name", list(_CONDITIONS))
def test_measurement_limitation_can_disclose_only_its_own_gap(card, name):
    missing_condition(card, name)
    card.measurements.append(
        card.measurements[0].model_copy(update={"measurement_id": "second"}, deep=True)
    )
    evidence(card, card.evidence_items[0].text + f" {name} is undisclosed.")
    card.measurements[0].limitations.append(f"来源未说明 {name}")
    found = issues_of(card, "condition_missing")
    assert [i.severity for i in found] == ["minor", "major"]


@pytest.mark.parametrize("name", list(_CONDITIONS))
@pytest.mark.parametrize("disclosed", [True, False])
def test_uncited_evidence_prevents_absence_waiver(card, name, disclosed):
    missing_condition(card, name)
    other = card.evidence_items[0].model_copy(
        update={"item_id": "uncited", "text": f"{name}: disclosed value."}
    )
    card.evidence_items.append(other)
    if disclosed:
        card.limitations.append(f"来源未说明 {name}")
    found = issues_of(card, "condition_missing")
    assert len(found) == 1
    assert (found[0].severity, found[0].target) == ("major", "research")
    assert "缺少实验条件" in found[0].claim


@pytest.mark.parametrize(
    "kind", ["previous", "current", "wrong_name", "wrong_type", "wrong_target", "wrong_field"]
)
@pytest.mark.parametrize("disclosed", [True, False])
def test_search_request_history_never_proves_absence(card, kind, disclosed):
    missing_condition(card, "model", full=False)
    card.round = 2
    prior = ReviewIssue(
        issue_id="prior",
        card_id=card.card_id,
        field="performance" if kind == "wrong_field" else "conditions",
        claim="缺少实验条件 " + ("hardware" if kind == "wrong_name" else "model"),
        issue_type="unsupported" if kind == "wrong_type" else "condition_missing",
        target="research" if kind == "wrong_target" else "search",
        search_hint="Look up settings",
        severity="major",
        source="rule",
    )
    card.review_history = [
        ReviewVerdict(
            card_id=card.card_id,
            round=2 if kind == "current" else 1,
            decision="revise",
            issues=[prior],
            claim_checks=[],
        )
    ]
    if disclosed:
        card.limitations.append("模型未披露")
    found = issues_of(card, "condition_missing")[0]
    assert found.target == "search"
    assert found.severity == "major"


@pytest.mark.parametrize(
    "text,name,expected",
    [
        ("来源未说明 model / 模型", "model", True),
        ("PR 未给出硬件型号", "hardware", True),
        ("workload not stated", "workload", True),
        ("基线未披露", "baseline", True),
        ("The model was not provided in the PR.", "model", True),
        ("Model: unspecified", "model", True),
        ("模型没有明确说明", "model", True),
        ("未报告负载", "workload", True),
        ("ＨＡＲＤＷＡＲＥ is undisclosed", "hardware", True),
        ("来源没有披露模型名称", "model", True),
        ("来源未说明 hardware", "model", False),
        ("更多模型测试尚待开展", "model", False),
        ("model stated, hardware not stated", "model", False),
        ("模型已说明，但硬件未披露", "model", False),
        ("模型已说明；负载未说明", "model", False),
        ("并非模型未披露", "model", False),
        ("来源未说明任何条件", "model", False),
        ("Model was not tested", "model", False),
        ("Model not only stated but tested", "model", False),
        ("The workload improved; latency not stated", "workload", False),
        ("来源未说明 precision", "precision", False),
    ],
)
def test_undisclosed_condition_pure_recognizer(text, name, expected):
    assert condition_is_undisclosed(text, name) is expected


def test_full_text_must_cover_all_source_snapshots(card):
    missing_condition(card, "model")
    other = card.sources[0].model_copy(
        update={
            "source_id": "other",
            "url": "https://example.invalid/other",
            "scope": "selected_excerpt",
        },
        deep=True,
    )
    card.sources.append(other)
    assert not condition_absence_confirmed(card, "model")
    other.url = card.sources[0].url
    assert not condition_absence_confirmed(card, "model")
    other.content = "An excerpt absent from the full snapshot."
    assert not condition_absence_confirmed(card, "model")


def test_snapshot_cannot_hide_condition_absent_from_item(card):
    missing_condition(card, "model")
    card.sources[0].content += " Model: Qwen."
    assert not condition_absence_confirmed(card, "model")


@pytest.mark.parametrize("source_type", ["arxiv_section", "pr_body", "arxiv_abstract"])
def test_item_type_alone_does_not_prove_completeness(card, source_type):
    missing_condition(card, "model", full=False)
    card.evidence_items[0].source_type = source_type
    assert not condition_absence_confirmed(card, "model")


def test_model_free_exception_checks_uncited_evidence(card):
    missing_condition(card, "model")
    card.measurements[0].conditions.model = "不适用：无模型微基准"
    assert not issues_of(card, "condition_missing")
    card.evidence_items.append(
        card.evidence_items[0].model_copy(update={"item_id": "extra", "text": "Model: Qwen."})
    )
    assert issues_of(card, "condition_missing")[0].target == "research"


@pytest.fixture
def card(examples):
    return EvidenceCardV2.model_validate_json((examples / "review/correct.json").read_text("utf-8"))


def review(card, **profile):
    return rule_review(card, profile=ReportProfile(**profile))


def issues_of(card, kind):
    return [issue for issue in review(card) if issue.issue_type == kind]


def evidence(card, text):
    """Change raw evidence consistently; never use card numbers as the oracle."""
    card.evidence_items[0].text = text
    card.evidence[0].quote = text
    card.sources[0].content = text
    card.sources[0].sha256 = hashlib.sha256(text.encode()).hexdigest()


def effect(card, text):
    card.effects[0].text = text


def no_measurements(card):
    card.measurements = []
    card.no_measurement_reason = "原文未提供测量。"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("中英混排 latency下降30%，speedup 1.3x", [("30", "%"), ("1.3", "x")]),
        ("从 12.5ms 到 9.8ms", [("12.5", "ms"), ("9.8", "ms")]),
        ("从12.5ms到9.8ms", [("12.5", "ms"), ("9.8", "ms")]),
        ("1.3x / 30% / 1.3倍 / 1.3×", [("1.3", "x"), ("30", "%"), ("1.3", "x"), ("1.3", "x")]),
        (
            "1,200 tok/s; 8 GB; 2 GiB; 50 requests/s",
            [("1200", "tok/s"), ("8", "gb"), ("2", "gib"), ("50", "req/s")],
        ),
        ("100μs 80µs 5毫秒 2秒", [("100", "us"), ("80", "us"), ("5", "ms"), ("2", "s")]),
        ("1.2e3 tokens / s; -3.5%; +2.0x", [("1.2e3", "tok/s"), ("-3.5", "%"), ("2.0", "x")]),
        ("带宽 5 GB/s，内存 5 GB", [("5", "gb/s"), ("5", "gb")]),
        ("100→80", [("100", ""), ("80", "")]),
        ("A100 H100 FP16 Qwen3 TTFT TPOT v2", []),
        ("没有数字", []),
    ],
)
def test_extract_numbers_table(text, expected):
    found = extract_numbers(text)
    assert [(n.value, n.unit) for n in found] == [(Decimal(v), u) for v, u in expected]
    assert all(text[n.start : n.end].strip() == n.raw for n in found)
    assert extract_numbers(text) == found


@pytest.mark.parametrize(
    ("filename", "kind", "severity"),
    [
        ("correct", None, None),
        ("overclaim", "overclaim", "major"),
        ("number_mismatch", "number_mismatch", "blocker"),
    ],
)
def test_t1_acceptance(examples, filename, kind, severity):
    card = EvidenceCardV2.model_validate_json(
        (examples / "review" / f"{filename}.json").read_text("utf-8")
    )
    result = review(card)
    if kind is None:
        assert result == []
    else:
        assert any(
            i.issue_type == kind and i.field == "performance" and i.severity == severity
            for i in result
        )
    assert all(i.source == "rule" and i.target == "research" for i in result)


@pytest.mark.parametrize("valid", [True, False])
def test_verbatim_quote(card, valid):
    if not valid:
        card.evidence[0].quote = "A fabricated quote."
    found = issues_of(card, "unsupported")
    assert bool(found) is not valid
    assert all(i.target == "research" and i.severity == "blocker" for i in found)


def test_quote_cannot_borrow_unreferenced_item(card):
    card.evidence_items.append(card.evidence_items[0].model_copy(update={"item_id": "other"}))
    card.evidence_items[0].text = "Unrelated text."
    assert issues_of(card, "unsupported")


def test_missing_item_never_falls_back_to_snapshot(card):
    card.evidence_items = []
    assert issues_of(card, "unsupported")


@pytest.mark.parametrize(
    ("claim", "supported"),
    [
        ("时延从 100 us 到 80 us，降低 20%。", True),
        ("时延从 100 us 到 70 us，降低 30%。", False),
        ("时延从 0.1 ms 到 0.08 ms，降低 20%。", True),
        ("时延从 100 ms 到 80 ms，降低 20%。", False),
        ("时延加速 1.25x。", True),
        ("时延加速 1.3x。", True),
        ("时延加速 1.4x。", False),
        ("时延降低 20%，重复 99 次。", False),
    ],
)
def test_numbers_and_units(card, claim, supported):
    effect(card, claim)
    assert bool(issues_of(card, "number_mismatch")) is not supported


def test_cache_counter_does_not_inherit_latency_from_another_clause(card):
    evidence(
        card,
        "Hardware: GB200. Model: DeepSeek-V4. Workload: replay. "
        "CPU tier: 32 GiB. Load counter: 1.31 GB. p50 latency: 0.490 s.",
    )
    no_measurements(card)
    claim = (
        "DeepSeek-V4 重放负载，默认（逐出）时 CPU 缓存为 32 GiB，加载量 1.31 GB，p50 延迟 0.490 s。"
    )
    effect(card, claim)
    assert not issues_of(card, "number_mismatch")
    assert not issues_of(card, "condition_missing")

    effect(card, claim.replace("1.31 GB", "1.30 GB"))
    assert any("1.30 GB" in issue.claim for issue in issues_of(card, "number_mismatch"))
    effect(card, claim.replace("默认（逐出）时", "默认"))
    assert any("baseline" in issue.claim for issue in issues_of(card, "condition_missing"))


def test_zero_byte_counter_is_bound_to_its_own_table_row(card):
    evidence(
        card,
        "| replay | default | retained |\n|---|---|---|\n"
        "| `kv_offload_load_bytes_total` | 0 | **1.31 GB** |\n"
        "| `kv_offload_store_bytes_total` | 2 GB | 3 GB |",
    )
    no_measurements(card)
    claim = "`kv_offload_load_bytes_total` 为 0 → 1.31 GB。"
    effect(card, claim)
    assert not issues_of(card, "number_mismatch")
    effect(card, claim.replace("_load_", "_store_"))
    assert any("[0]" in issue.claim for issue in issues_of(card, "number_mismatch"))


@pytest.mark.parametrize(
    ("raw", "claim", "supported"),
    [
        ("Latency: baseline 100 ms, optimized 80 ms.", "时延降低20%。", True),
        ("Latency from 12.5ms to 9.8ms.", "时延降低21.6%。", True),
        ("Latency from 12.5ms to 9.8ms.", "时延降低22%。", True),
        ("Latency from 12.5ms to 9.8ms.", "时延降低22.0%。", False),
        ("时延从100到80ms。", "时延降低20%。", True),
        ("时延100ms→80ms。", "时延降低20%。", True),
        ("吞吐从100tok/s到130tok/s。", "吞吐提升30%。", True),
        ("吞吐从100tok/s到130tok/s。", "吞吐提升1.3x。", True),
        ("Throughput: baseline 0 tok/s, optimized 80 tok/s.", "吞吐提升20%。", False),
        ("batch 100; latency 80ms", "时延降低20%。", False),
        ("Baseline latency 100ms. Unrelated optimized memory 80 GB.", "时延降低20%。", False),
    ],
)
def test_derived_numbers_only_from_ordered_evidence_pair(card, raw, claim, supported):
    evidence(card, raw)
    no_measurements(card)
    effect(card, claim)
    assert bool(issues_of(card, "number_mismatch")) is not supported


def test_no_arithmetic_across_items(card):
    evidence(card, "Baseline latency 100ms.")
    card.evidence_items.append(
        card.evidence_items[0].model_copy(
            update={"item_id": "new", "text": "Optimized latency 80ms."}
        )
    )
    card.effects[0].evidence_ids.append("new")
    no_measurements(card)
    effect(card, "时延降低20%。")
    assert issues_of(card, "number_mismatch")


def test_numbers_cannot_borrow_unreferenced_item(card):
    card.evidence_items.append(
        card.evidence_items[0].model_copy(
            update={"item_id": "other", "text": "Latency reduced by 99%."}
        )
    )
    effect(card, "时延降低99%。")
    assert issues_of(card, "number_mismatch")


@pytest.mark.parametrize(
    ("claim", "bad"),
    [
        ("时延降低20%。", False),
        ("时延增加20%。", True),
        ("Latency is 20% lower.", False),
        ("Latency is 20% higher.", True),
    ],
)
def test_direction(card, claim, bad):
    effect(card, claim)
    assert bool(issues_of(card, "number_mismatch")) == bad


@pytest.mark.parametrize(
    ("direction", "unit", "bad"),
    [
        ("lower", "us", False),
        ("higher", "us", True),
        ("lower", "tok/s", True),
        ("lower", "GB", True),
    ],
)
def test_structured_direction_unit(card, direction, unit, bad):
    card.measurements[0].direction = direction
    card.measurements[0].unit = unit
    assert bool(issues_of(card, "number_mismatch")) == bad


def test_regression_is_allowed(card):
    evidence(card, "Kernel latency: baseline 100 us, optimized 120 us (20% increase).")
    card.measurements[0].optimized = Decimal(120)
    effect(card, "Kernel latency increased by 20%.")
    assert not issues_of(card, "number_mismatch")


def test_swapped_baseline_and_optimized(card):
    card.measurements[0].baseline = Decimal(80)
    card.measurements[0].optimized = Decimal(100)
    assert len(issues_of(card, "number_mismatch")) >= 2


@pytest.mark.parametrize(
    ("claim", "bad"),
    [
        ("端到端吞吐提升20%。", True),
        ("服务吞吐提升20%。", True),
        ("TTFT降低20%。", True),
        ("TPOT提升20%。", True),
        ("Kernel latency reduced by 20%.", False),
        ("未测量端到端吞吐。", False),
        ("End-to-end throughput was not measured.", False),
        ("未验证NPU收益。", False),
    ],
)
def test_scope_overclaim(card, claim, bad):
    effect(card, claim)
    found = issues_of(card, "overclaim")
    assert bool(found) == bad
    assert all(i.severity == "major" and i.target == "research" for i in found)


def test_end_to_end_evidence_permits_end_to_end_claim(card):
    evidence(
        card, "End-to-end throughput: baseline 100 tok/s, optimized 120 tok/s, improvement 20%."
    )
    no_measurements(card)
    effect(card, "End-to-end throughput improved by 20%.")
    assert not issues_of(card, "overclaim")


def test_raw_microbenchmark_cannot_be_relabelled(card):
    card.measurements[0].level = "end_to_end"
    effect(card, "端到端吞吐提升20%。")
    assert issues_of(card, "overclaim")


@pytest.mark.parametrize(
    ("hardware", "bad"),
    [
        ("Ascend 910B benchmark latency: baseline 100 us, optimized 80 us.", False),
        ("NPU benchmark latency: baseline 100 us, optimized 80 us.", False),
        ("GPU benchmark latency: baseline 100 us, optimized 80 us.", True),
        ("NPU was not measured. GPU latency: baseline 100 us, optimized 80 us.", True),
        ("Ascend support is planned. GPU latency: baseline 100 us, optimized 80 us.", True),
    ],
)
def test_hardware_boundary(card, hardware, bad):
    evidence(card, hardware)
    effect(card, "Ascend NPU时延降低20%。")
    found = issues_of(card, "overclaim")
    assert bool(found) == bad
    assert all(i.severity == "blocker" and i.target == "research" for i in found)


@pytest.mark.parametrize("name", ["hardware", "model", "workload", "baseline_revision"])
@pytest.mark.parametrize("evidence_has_condition", [True, False])
def test_missing_condition_routing(card, name, evidence_has_condition):
    setattr(card.measurements[0].conditions, name, None)
    if not evidence_has_condition:
        # Preserve the raw measurement but omit metadata for the tested condition.
        raw = "Kernel latency from 100 us to 80 us."
        metadata = {
            "hardware": "Hardware: A100.",
            "model": "Model: Qwen.",
            "workload": "Workload: batch=1.",
            "baseline_revision": "Baseline revision: before.",
        }
        evidence(card, raw + " ".join(v for k, v in metadata.items() if k != name))
    found = issues_of(card, "condition_missing")
    assert len(found) == 1
    assert found[0].severity == "major"
    assert found[0].target == ("research" if evidence_has_condition else "search")
    assert bool(found[0].search_hint) is not evidence_has_condition
    if not evidence_has_condition:
        assert "benchmark" in found[0].search_hint


def test_complete_conditions(card):
    assert not issues_of(card, "condition_missing")


def test_unknown_condition_is_missing(card):
    card.measurements[0].conditions.hardware = "未提供"
    assert issues_of(card, "condition_missing")[0].target == "research"


@pytest.mark.parametrize(
    ("claim", "bad"),
    [
        ("显著降低时延。", True),
        ("吞吐显著提升。", True),
        ("Improved throughput.", True),
        ("实现路径可用，未提供性能测量。", False),
        ("Latency improvement was not measured.", False),
    ],
)
def test_gain_without_data(card, claim, bad):
    evidence(card, "The implementation fixes an error. No benchmark data was provided.")
    no_measurements(card)
    effect(card, claim)
    found = issues_of(card, "unsupported")
    assert bool(found) == bad
    assert all(i.severity == "blocker" for i in found)


def test_mechanism_gain_without_data(card):
    evidence(card, "The implementation removes copies. No measurement was provided.")
    no_measurements(card)
    effect(card, "未提供性能测量。")
    card.mechanism[0].text = "减少拷贝，显著降低时延。"
    assert any(i.field == "mechanism" for i in issues_of(card, "unsupported"))


@pytest.mark.parametrize(
    "field", ["problem", "mechanism", "performance", "limitations", "evidence", "category"]
)
def test_required_fields(card, field):
    # Structural schema rejects several of these at ingress. The reviewer also
    # checks drafts/model_copy results without requiring a second contract.
    if field == "problem":
        card.problem.text = " "
    elif field == "performance":
        card.effects = []
        card.measurements = []
        card.no_measurement_reason = None
    elif field == "category":
        card.category = ""
    else:
        setattr(card, field, [])
    assert any(field in i.claim for i in issues_of(card, "format"))


def test_profile_changes_required_fields_categories_and_glossary(card):
    card.category = "custom"
    card.limitations = []
    result = review(card, allowed_categories={"custom"}, required_fields=("problem", "mechanism"))
    assert not any(i.issue_type == "format" for i in result)
    assert issues_of(card, "format")
    effect(card, "响应耗费增加20%。")
    profile = ReportProfile()
    profile.glossary["latency"] += ("响应耗费",)
    assert any(i.issue_type == "number_mismatch" for i in rule_review(card, profile=profile))


def test_explicit_no_measurement_reason_satisfies_template(card):
    no_measurements(card)
    card.effects = []
    assert not issues_of(card, "format")


def test_stable_nonmutating_offline_review(card, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Rule review must never access network or model services")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.delenv("SAGE_CODEX_API_KEY", raising=False)
    effect(card, "时延降低99%。")
    before = card.model_dump_json()
    first = review(card)
    card.round += 1
    second = review(card)
    card.round -= 1
    assert first == second
    assert card.model_dump_json() == before
    assert len({i.issue_id for i in first}) == len(first)
    assert all(i.source == "rule" and len(i.fingerprint) == 64 for i in first)
    assert json.loads(first[0].model_dump_json())["card_id"] == card.card_id


def test_legacy_card_uses_quotes_to_select_items(card, snapshot):
    raw = card.evidence_items[0].text
    legacy = EvidenceCard(
        event=snapshot.events[0].model_copy(update={"body": raw}),
        analysis=Analysis(
            relevant=True,
            category="kernel",
            problem="冗余拷贝增加开销。",
            mechanism="删除冗余拷贝。",
            evidence_level="microbenchmark",
            performance_summary="时延降低20%。",
            limitations=[
                "Hardware: synthetic accelerator; model: synthetic model; workload: 1024 elements; baseline revision: before; 未测量端到端吞吐。"
            ],
            evidence_quotes=[raw],
        ),
        analysis_source="fixture",
        evidence_items=[EvidenceItem.model_validate(card.evidence_items[0].model_dump())],
    )
    assert review(legacy) == []
    legacy.analysis.performance_summary = "端到端吞吐提升99%。"
    kinds = {i.issue_type for i in review(legacy)}
    assert {"overclaim", "number_mismatch"} <= kinds


@pytest.mark.parametrize(
    ("setup", "claim", "missing_model"),
    (
        ("Microbenchmark, hidden=5120, BF16.", "算子微基准的耗时从 40 降至 30 毫秒。", False),
        ("Microbenchmark, tensor shape: 64x128.", "算子微基准的耗时从 40 降至 30 毫秒。", False),
        (
            "## Changes\nDeepSeek uses this operator.\n\n## Validation\nMicrobenchmark, hidden=5120.",
            "算子微基准的耗时从 40 降至 30 毫秒。",
            False,
        ),
        (
            "Microbenchmark, hidden=5120, BF16.\n\nModel: Qwen3.",
            "算子微基准的耗时从 40 降至 30 毫秒。",
            True,
        ),
        (
            "Microbenchmark, hidden=5120, BF16.",
            "算子微基准的端到端服务时延从 40 降至 30 毫秒。",
            True,
        ),
    ),
)
def test_legacy_review_checks_model_condition_at_the_measured_scope(
    snapshot, setup, claim, missing_model
):
    raw = setup + "\n\nOn H100, baseline operator latency was 40 ms and optimized was 30 ms."
    event = snapshot.events[0].model_copy(update={"body": raw})
    legacy = EvidenceCard(
        event=event,
        analysis=Analysis(
            relevant=True,
            category="kernel",
            problem="旧算子多次读写显存。",
            mechanism="把相邻算子融合成一次读写。",
            evidence_level="microbenchmark",
            performance_summary=claim,
            limitations=["Hardware: H100; workload: fixed shape; baseline: old operator."],
            evidence_quotes=[raw],
        ),
        analysis_source="fixture",
        evidence_items=[
            EvidenceItem(
                item_id="body",
                source_type="pr_body",
                locator=str(event.url),
                text=raw,
                retrieved_at=event.observed_at,
                retrieved_round=0,
            )
        ],
    )
    issues = issues_of(legacy, "condition_missing")
    assert any(issue.claim.endswith("model") for issue in issues) == missing_model


def test_legacy_card_cannot_use_diff_alone_as_performance_evidence(card, snapshot):
    raw = "@@ -1 +1 @@\n-old_path()\n+fast_path()\n# benchmark reports 20%"
    legacy = EvidenceCard(
        event=snapshot.events[0].model_copy(update={"body": raw}),
        analysis=Analysis(
            relevant=True,
            category="kernel",
            problem="旧路径存在额外调用。",
            mechanism="patch替换了调用路径。",
            evidence_level="microbenchmark",
            performance_summary="性能提升20%。",
            limitations=[],
            evidence_quotes=[raw],
        ),
        analysis_source="fixture",
        evidence_items=[
            EvidenceItem(
                item_id="diff-only",
                source_type="diff",
                locator=str(snapshot.events[0].url) + "/files",
                text=raw,
                retrieved_at=snapshot.events[0].observed_at,
                retrieved_round=0,
            )
        ],
    )
    issues = review(legacy)
    assert any(issue.field == "performance" and issue.issue_type == "overclaim" for issue in issues)


def test_rejects_untyped_input():
    with pytest.raises(TypeError):
        review({})


@pytest.mark.parametrize(
    ("raw", "claim", "bad"),
    [
        ("Latency reduced by 20%.", "时延增加20%。", True),
        ("Throughput increased by 20%.", "吞吐降低20%。", True),
        ("Throughput increased by 20%.", "吞吐提升20%。", False),
        ("Latency baseline 100ms to 80ms was not measured.", "时延降低20%。", True),
        ("时延100→80。", "时延降低20%。", False),
        ("Latency from 100ms to 80ms.", "时延从100到80ms。", False),
        ("Latency from 100 to 80ms.", "时延从100ms到80ms。", False),
        ("Memory reduced from 10 GB to 8 GB.", "显存降低20%。", False),
        ("Memory reduced from 10 GB to 8 GB.", "显存降低30%。", True),
        ("Memory uses 1 GB.", "显存占用1000MB。", False),
        ("Memory uses 1 GiB.", "显存占用1000MB。", True),
        ("Latency is 20 tok/s.", "时延20tok/s。", True),
        ("Latency 100 ms, throughput 80 tok/s.", "时延100ms，吞吐80tok/s。", False),
        ("Latency 100 ms, throughput 80 tok/s.", "时延80ms，吞吐100tok/s。", True),
    ],
)
def test_numeric_edge_cases(card, raw, claim, bad):
    evidence(card, raw)
    no_measurements(card)
    effect(card, claim)
    assert bool(issues_of(card, "number_mismatch")) == bad
    if not bad:
        assert not issues_of(card, "unsupported")


def test_negation_does_not_hide_following_affirmative_clause(card):
    effect(card, "未测量端到端吞吐，Ascend时延降低99%。")
    kinds = {i.issue_type for i in review(card)}
    assert {"overclaim", "number_mismatch"} <= kinds


@pytest.mark.parametrize(
    "denial",
    [
        "未核验",
        "均未核验",
        "未实测",
        "未提供",
        "尚未验证",
        "尚未核验",
        "尚未实测",
        "尚未测试",
        "尚未评估",
        "尚未确认",
        "尚未提供",
        "尚未证实",
        "无证据",
        "无可核验",
        "无实测",
        "无法确认",
        "无法判定",
        "本轮无 PR 证据",
        "本轮无合并 PR 证据",
        "本轮无合并证据",
        "无相关证据",
        "无公开证据",
        "无直接证据",
        "无实测证据",
        "无可用证据",
    ],
)
def test_unverified_platform_phrases_are_not_positive_claims(card, denial):
    assert _negated(denial)
    claim = f"Ascend 吞吐提升{denial}。"
    assert _negated(claim)
    effect(card, claim)
    assert not issues_of(card, "overclaim")


@pytest.mark.parametrize(
    "claim",
    [
        "在 Ascend 910B 上实测提速 2×",
        "已在 Ascend 验证吞吐提升 20%",
        "已在 FPGA 验证吞吐提升 20%",
        "FPGA 加速 2×",
        "已核验 Ascend 的吞吐改善",
        "提供了 Ascend 测试结果",
        "合并 PR 证据显示 Ascend 吞吐提升",
    ],
)
def test_verified_platform_assertions_are_never_negated(claim):
    assert not _negated(claim)


@pytest.mark.parametrize("denial", ["尚未核验", "无实测", "本轮无合并 PR 证据"])
def test_unverified_phrase_cannot_hide_an_adjacent_positive_claim(card, denial):
    effect(card, f"Ascend {denial}，Ascend 时延降低 99%。")
    kinds = {issue.issue_type for issue in review(card)}
    assert {"overclaim", "number_mismatch"} <= kinds


def test_hardware_setup_may_be_separate_sentence(card):
    evidence(card, "Hardware: Ascend 910B. Kernel latency from 100us to 80us.")
    effect(card, "NPU时延降低20%。")
    assert not issues_of(card, "overclaim")


def test_structured_hardware_also_needs_experiment(card):
    card.measurements[0].conditions.hardware = "Ascend 910B"
    assert any(i.severity == "blocker" for i in issues_of(card, "overclaim"))


def test_conditions_written_in_prose_are_not_missing(card):
    card.measurements[0].conditions.hardware = None
    effect(card, "Hardware: synthetic accelerator. 时延降低20%。")
    assert not issues_of(card, "condition_missing")


def test_conditions_without_structured_measurement(card):
    no_measurements(card)
    effect(card, "时延降低20%。")
    found = issues_of(card, "condition_missing")
    assert len(found) == 4
    assert all(i.target == "research" for i in found)


def test_cpu_import_comparison_uses_its_command_and_table_context(snapshot, annotation):
    source = (
        'CPU benchmark with python -X importtime -c "import vllm.config".\n\n'
        "| `-X importtime`, CPU, ms (3 runs) | main | this PR |\n"
        "| --- | --- | --- |\n"
        "| config total | 4987 / 4705 / 4395 | 4364 / 4071 / 3864 |"
    )
    event = snapshot.events[0]
    analysis = Analysis.model_validate(
        annotation
        | {
            "evidence_level": "microbenchmark",
            "performance_summary": (
                "CPU 上 import vllm.config 总导入时间，"
                "main 为 4987 / 4705 / 4395 ms，本 PR 为 4364 / 4071 / 3864 ms。"
            ),
            "evidence_quotes": [source],
        }
    )
    card = EvidenceCard(
        event=event,
        analysis=analysis,
        analysis_source="fixture",
        evidence_items=[
            EvidenceItem(
                item_id="source",
                source_type="pr_body",
                locator=str(event.url),
                text=source,
                retrieved_at=event.observed_at,
                retrieved_round=0,
            )
        ],
    )
    assert not issues_of(card, "condition_missing")
    assert not issues_of(card, "number_mismatch")
    card.analysis.performance_summary = card.analysis.performance_summary.replace(
        "3864 ms", "3864 us"
    )
    assert issues_of(card, "number_mismatch")


def test_reported_ratio_does_not_invent_absolute_values(card):
    evidence(
        card,
        "Throughput speedup 1.3x. Hardware: A100. Model: Qwen. Workload: batch=1. Baseline: old.",
    )
    effect(card, "吞吐加速1.3x。")
    m = card.measurements[0]
    m.metric, m.unit, m.direction = "throughput", "x", "higher"
    m.comparison = "reported_ratio"
    m.baseline = m.optimized = None
    m.ratio_min = m.ratio_max = Decimal("1.3")
    assert review(card) == []
    m.ratio_max = Decimal("1.5")
    assert issues_of(card, "number_mismatch")


def test_end_to_end_throughput_does_not_support_ttft(card):
    evidence(card, card.evidence_items[0].text + " End-to-end throughput improved by 20%.")
    effect(card, "TTFT降低20%。")
    assert issues_of(card, "overclaim")


def test_no_data_with_only_hardware_and_model_numbers(card):
    evidence(card, "Hardware: A100. Model: Qwen3. Precision: FP16. Implementation changes only.")
    no_measurements(card)
    effect(card, "时延显著降低。")
    assert issues_of(card, "unsupported")


def test_profile_instances_do_not_share_glossary():
    first = ReportProfile()
    second = ReportProfile()
    assert _metric("custom", first) is None
    first.glossary["latency"] += ("custom",)
    assert "custom" not in second.glossary["latency"]
    assert _metric("custom", first) == "latency"
    assert _metric("custom", second) is None
    first.glossary["latency"] = ("replacement",)
    assert _metric("custom", first) is None
    assert _metric("replacement", first) == "latency"


def test_metric_patterns_preserve_overlapping_custom_aliases_and_word_boundaries():
    profile = ReportProfile(glossary={"latency": ("a a a", "a a"), "memory": ("a",)})
    assert _metric("a a a a", profile) == "latency"
    assert _metric("a_a", profile) is None
    assert _metric("baab", profile) is None


@pytest.mark.parametrize(
    ("context", "quote", "unit", "baseline", "optimized", "bad"),
    [
        ("100 | 80", "100 | 80", "us", "100", "80", False),
        ("Latency (us)\n100 | 80", "100 | 80", "us", "100", "80", False),
        ("Latency (ms)\n100 | 80", "100 | 80", "us", "100", "80", True),
        ("Latency (ms)\n100 | 80", "100 | 80", "us", "100000", "80000", False),
        ("100 | 80", "100 | 80", "us", "100", "81", True),
        ("100 | 80", "100 | 80", "req/s", "100", "80", True),
        ("100 ms | 80 ms", "100 ms | 80 ms", "us", "100", "80", True),
        ("100 ms | 80 ms", "100 ms | 80 ms", "us", "100000", "80000", False),
        ("Latency (us)\n100 | 80\nMemory (GB)\n4", "100 | 80", "us", "100", "80", False),
        ("Latency (ms)\n100 | 80\nMemory (us)\n4", "100 | 80", "us", "100", "80", True),
    ],
)
def test_measurement_cell_units(card, context, quote, unit, baseline, optimized, bad):
    evidence(card, context)
    card.evidence[0].quote = quote
    effect(card, "报告局部测量。")
    m = card.measurements[0]
    m.unit, m.baseline, m.optimized = unit, Decimal(baseline), Decimal(optimized)
    assert bool(issues_of(card, "number_mismatch")) == bad


@pytest.mark.parametrize(("unit", "bad"), [("us", False), ("ms", True)])
def test_table_header_is_column_specific(card, unit, bad):
    evidence(card, "| Latency (us) | Memory (GB) |\n| --- | --- |\n| 80 | 4 |")
    card.evidence[0].quote = "80"
    effect(card, "报告局部测量。")
    m = card.measurements[0]
    m.comparison, m.baseline, m.optimized, m.unit = "absolute", None, Decimal(80), unit
    assert bool(issues_of(card, "number_mismatch")) == bad


@pytest.mark.parametrize(
    ("claim", "supported"),
    [
        ("TTFT 从 1,150 ms 降至 956 ms，p99 从 3,807 ms 降至 3,696 ms。", True),
        ("TPOT 从 34.91 ms 降至 32.66 ms。", True),
        ("输出吞吐从 140.06 tok/s 升至 148.23 tok/s。", True),
        ("TPOT 从 34.91 us 降至 32.66 us。", False),
        ("TTFT 从 34.91 ms 降至 32.66 ms。", False),
        ("输出吞吐从 140.06 req/s 升至 148.23 req/s。", False),
    ],
)
def test_table_values_bind_to_their_metric_row(card, claim, supported):
    evidence(
        card,
        (
            "vllm bench serve.\n\n"
            "| Setup | Metric | Base | This PR |\n"
            "| --- | --- | --- | --- |\n"
            "| short | TTFT mean / p99 (ms) | 1,150 / 3,807 | 956 / 3,696 |\n"
            "| long | Mean TPOT (ms) | 34.91 | 32.66 |\n"
            "| long | Output token throughput (tok/s) | 140.06 | 148.23 (+5.8%) |"
        ),
    )
    no_measurements(card)
    effect(card, claim)
    assert bool(issues_of(card, "number_mismatch")) is not supported


@pytest.mark.parametrize(("unit", "bad"), [("ms", False), ("us", True)])
def test_measurement_quote_keeps_units_from_the_metric_row(card, unit, bad):
    evidence(
        card, "| Metric | Before | After |\n| --- | --- | --- |\n| TPOT (ms) | 34.91 | 32.66 |"
    )
    card.evidence[0].quote = "34.91 | 32.66"
    effect(card, "报告逐词元耗时的局部对照。")
    m = card.measurements[0]
    m.metric, m.unit, m.baseline, m.optimized = "TPOT", unit, Decimal("34.91"), Decimal("32.66")
    assert bool(issues_of(card, "number_mismatch")) == bad


def test_serving_benchmark_does_not_apply_to_a_later_microbenchmark(card):
    source = (
        "Hardware: H100. Model: Qwen3. Workload: fixed batch.\n\n"
        "An earlier test used vllm bench serve.\n\n"
        "## Kernel microbenchmark\n\n"
        "| Metric | Before | After |\n| --- | --- | --- |\n"
        "| TPOT (ms) | 34.91 | 32.66 |"
    )
    evidence(card, source)
    no_measurements(card)
    effect(card, "TPOT 从 34.91 ms 降至 32.66 ms。")
    assert any("服务级结论" in issue.claim for issue in issues_of(card, "overclaim"))
    evidence(card, source.replace("## Kernel microbenchmark", "## Serving results"))
    assert not any("服务级结论" in issue.claim for issue in issues_of(card, "overclaim"))


def test_missing_table_header_cannot_borrow_another_source(card):
    evidence(card, "Latency (ms)\n100 | 80")
    card.evidence[0].quote = "100 | 80"
    effect(card, "报告局部测量。")
    other = card.sources[0].model_copy(deep=True)
    other.source_id, other.content = "other", "Latency (us)\n100 | 80"
    card.sources.append(other)
    assert issues_of(card, "number_mismatch")


def test_numeric_quote_cannot_borrow_values_from_its_source(card):
    evidence(card, "Latency (us)\n100 | 80\nUnrelated result: 99 us")
    card.evidence[0].quote = "100 | 80"
    effect(card, "报告局部测量。")
    card.measurements[0].optimized = Decimal(99)
    assert issues_of(card, "number_mismatch")


def test_bare_cells_do_not_establish_an_ordered_ratio(card):
    evidence(card, "100 | 80")
    effect(card, "时延降低20%。")
    assert issues_of(card, "number_mismatch")


@pytest.mark.parametrize("valid", [True, False])
def test_quote_must_match_both_item_and_declared_source(card, valid):
    original = card.sources[0].model_copy(deep=True)
    original.source_id = "unreferenced"
    card.sources.append(original)
    if not valid:
        # Text still exists in the item and another source: neither rescues it.
        card.sources[0].content = "A different experiment."
    assert bool(issues_of(card, "unsupported")) is not valid


@pytest.mark.parametrize("field", ["problem", "mechanism", "performance"])
def test_metadata_cannot_substantiate_analysis(examples, field):
    # The real loop adapter labels metadata items pr_body; use span provenance.
    seed = next(c for c in load_gold(examples / "eval") if c.card_id == "ascend-19550")
    assert review(seed) == []
    claim = {
        "problem": seed.problem,
        "mechanism": seed.mechanism[0],
        "performance": seed.effects[0],
    }[field]
    claim.evidence_ids = ["date"]
    assert any(i.field == field for i in issues_of(seed, "unsupported"))


@pytest.mark.parametrize(
    ("value", "level", "missing"),
    [
        ("不适用：无模型的数据结构微基准", "microbenchmark", False),
        ("Not applicable: model-free microbenchmark", "microbenchmark", False),
        ("不适用：无模型的数据结构微基准", "end_to_end", True),
        ("不适用", "microbenchmark", True),
        (None, "microbenchmark", True),
        ("未提供", "microbenchmark", True),
    ],
)
def test_explicit_model_applicability(card, value, level, missing):
    evidence(card, "CPU data-structure microbenchmark: baseline 100 us, optimized 80 us.")
    m = card.measurements[0]
    m.level, m.conditions.model = level, value
    assert bool(issues_of(card, "condition_missing")) == missing


def test_not_applicable_cannot_override_a_named_model(card):
    evidence(card, card.evidence_items[0].text + " Model: Qwen3.")
    card.measurements[0].conditions.model = "不适用：无模型微基准"
    assert issues_of(card, "condition_missing")


def test_partial_unknown_workload_is_still_missing(card):
    card.measurements[0].conditions.workload = "未提供，细节待补充"
    assert issues_of(card, "condition_missing")


@pytest.mark.parametrize(
    ("value", "missing"),
    [("CPU，具体型号未提供", False), ("未提供", True), ("不适用：CPU微基准", True)],
)
def test_partial_hardware_disclosure(card, value, missing):
    card.measurements[0].conditions.hardware = value
    assert bool(issues_of(card, "condition_missing")) == missing


@pytest.mark.parametrize(
    ("raw", "bad"),
    [
        ("One kernel launch per request. Request throughput: 100 req/s to 120 req/s.", False),
        ("One kernel launch per request. No measurable throughput change.", False),
        ("Kernel latency: baseline 100 us, optimized 80 us.", True),
        ("CPU microbenchmark: baseline 100 us, optimized 80 us.", True),
        ("I did not do a GPU end-to-end run.", True),
    ],
)
def test_measurement_scope_is_not_mechanism_vocabulary(card, raw, bad):
    evidence(card, raw)
    m = card.measurements[0]
    m.metric, m.unit, m.direction, m.level = "request throughput", "req/s", "higher", "end_to_end"
    effect(card, "服务吞吐提高，端到端性能已验证。")
    assert bool(issues_of(card, "overclaim")) == bad


@pytest.mark.parametrize(
    ("claim", "bad"),
    [("作者明确未测得吞吐改善。", False), ("作者测得吞吐改善。", True)],
)
def test_qualitative_no_gain_is_not_positive_gain(card, claim, bad):
    evidence(card, "No measurable throughput change.")
    no_measurements(card)
    effect(card, claim)
    assert bool(issues_of(card, "unsupported")) == bad


def test_all_fixture_mutations_detected_and_gold_issues_scoped(examples):
    for case in generate_cases(load_gold(examples / "eval")):
        verdict = CompositeReviewer().review(case.card, 1)
        if case.mutation:
            assert any(
                i.issue_type == case.mutation.issue_type and i.field == case.mutation.field
                for i in verdict.issues
            ), case.case_id
        elif case.card.card_id == "vllm-62850":
            assert len(verdict.issues) == 2
            assert all(
                i.issue_type == "condition_missing" and "model" in i.claim for i in verdict.issues
            )
            revised = case.card.model_copy(deep=True)
            for m in revised.measurements:
                m.conditions.model = "不适用：无模型的数据结构微基准"
            assert CompositeReviewer().review(revised, 1).decision == "pass"
        else:
            assert verdict.decision == "pass", (case.case_id, verdict.issues)


def test_table_rows_quote_supports_each_numeric_cell():
    # Live repair quoted two whole table rows; correct cells were judged unsupported.
    from sage_vllm_daily.review.rules import _metric, _table_number_supported

    profile = ReportProfile()
    body = (
        "| | req/s (run 1 / run 2) |\n|---|---:|\n"
        "| main | 1,703 / 1,698 |\n| this PR | 1,688 / 1,710 |\n"
    )
    quote = "| main | 1,703 / 1,698 |\n| this PR | 1,688 / 1,710 |"
    metric = _metric("request throughput", profile)
    for value, expected in (("1703", True), ("1710", True), ("16881", False), ("1700", False)):
        number = extract_numbers(f"request throughput {value} req/s")[-1]
        assert _table_number_supported(number, metric, [(quote, body)], profile) is expected
    wrong_unit = extract_numbers("request throughput 1703 ms")[-1]
    assert not _table_number_supported(wrong_unit, metric, [(quote, body)], profile)


def test_legacy_table_header_supplies_only_its_own_unit():
    from sage_vllm_daily.review.rules import _number_supported

    source = (
        "Prompt | Before ms | After ms | Memory GB\n---|---|---|---\n65536 | 2.9512 | 0.6226 | 8"
    )
    profile = ReportProfile()
    for text, expected in [
        ("Latency 2.9512 ms", True),
        ("Latency 0.6226 ms", True),
        ("Latency 2.9512 s", False),
        ("Latency 8 ms", False),
    ]:
        number = extract_numbers(text)[0]
        assert _number_supported(number, text, [source], profile) is expected


def test_unicode_minus_retains_sign_and_original_offsets():
    text = "Latency change −10.3%"
    n = extract_numbers(text)[0]
    assert n.value == Decimal("-10.3") and text[n.start : n.end].strip() == n.raw


def test_table_caption_unit_does_not_leak_into_compile_counts():
    from sage_vllm_daily.review.rules import _number_supported

    source = "## Serving\nTTFT in seconds; compiles counts compilations.\n**Greedy**\n| arm | requests | p99 | compiles |\n|---|---|---|---|\n|base|20|3.15|2|\n|fix|20|**1.68**|0|"
    for text, expected in [
        ("TTFT 3.15 s", True),
        ("TTFT 1.68 s", True),
        ("TTFT 20 s", False),
        ("TTFT 2 s", False),
    ]:
        assert (
            _number_supported(extract_numbers(text)[0], text, [source], ReportProfile()) is expected
        )


def test_table_caption_is_measurement_data_but_not_an_unrelated_metric():
    from sage_vllm_daily.review.rules import _has_data

    source = "TTFT in seconds.\n\n|arm|p99|compiles|\n|---|---|---|\n|base|3.15|2|\n|fix|1.68|0|"
    assert _has_data(source, ReportProfile(), "ttft")
    assert not _has_data(source, ReportProfile(), "tpot")
    assert not _has_data(source, ReportProfile(), "throughput")


def test_untyped_version_numbers_are_not_measurement_pairs():
    from sage_vllm_daily.review.rules import _pairs

    assert not _pairs("before version 3 to 1.5", ReportProfile())
    assert _pairs("latency from 3 to 1.5 ms", ReportProfile())


def test_latency_label_gap_does_not_become_false_number_mismatch(card):
    evidence(card, "TTFT in seconds.\n\n|arm|p99|\n|---|---|\n|base|3.15|\n|fix|1.68|")
    no_measurements(card)
    effect(card, "p99 latency from 3.15 s to 1.68 s.")
    found = rule_review(card, profile=ReportProfile())
    assert not any(i.issue_type == "number_mismatch" for i in found)
    assert any(i.issue_type == "condition_missing" and "TTFT" in i.claim for i in found)
    effect(card, "p99 latency from 3.15 s to 1.69 s.")
    assert any(
        i.issue_type == "number_mismatch" for i in rule_review(card, profile=ReportProfile())
    )


def test_table_rate_inherits_only_explicit_throughput_label_for_comparison_arms():
    from sage_vllm_daily.review.rules import _number_supported, extract_numbers

    source = (
        "**Prefill-only throughput** (total tokens/s; mean of 3 reps).\n"
        "Measured on one engine after warm-up.\n\n"
        "| Method | main | this PR | step time saved |\n"
        "|---|---|---|---|\n"
        "| EAGLE3 | 33,834 | 34,473 | 0.3 ms |\n\n"
        "| Method | main | this PR |\n"
        "|---|---|---|\n"
        "| Test | 12,345 | 23,456 |\n"
    )
    for literal, expected in (
        ("33,834 tokens/s", True),
        ("34,473 tokens/s", True),
        ("34,473 req/s", False),
        ("0.3 tokens/s", False),
        ("23,456 tokens/s", False),
    ):
        sentence = "吞吐 " + literal
        (number,) = extract_numbers(sentence)
        assert _number_supported(number, sentence, [source], ReportProfile()) is expected


@pytest.mark.parametrize(
    "denial",
    [
        "均未取得",
        "未取得昇腾实测证据",
        "需重写",
        "需补充",
        "在昇腾集群上核验",
        "待验证",
        "未在昇腾上验证",
        "尚无昇腾实测证据",
        "无法确认",
        "无法判定",
        "无法复现",
        "无法在昇腾设备上复现",
    ],
)
def test_round7_unverified_ascend_phrases_keep_positive_clauses_visible(card, denial):
    assert _negated(denial)
    effect(card, f"{denial}，在昇腾上实测吞吐提升 99%。")
    assert issues_of(card, "overclaim")
    assert issues_of(card, "number_mismatch")


@pytest.mark.parametrize(
    "claim",
    [
        "在昇腾 910B 上实测提速 2×",
        "在昇腾 910B 上实测吞吐提升 20%",
        "已在昇腾验证吞吐提升 20%",
        "已在昇腾支持并验证",
        "在 Ascend 910B 上加速 2×",
        "已在昇腾集群上核验",
        "已经在昇腾集群上核验",
        "在昇腾集群上已核验",
        "在昇腾集群上核验通过",
    ],
)
def test_round7_verified_platform_claims_are_not_negated(claim):
    assert not _negated(claim)


@pytest.mark.parametrize("separator", ["，", ",", ";", "；", "。", "！", "？", "\n"])
def test_round7_platform_verification_pattern_stays_sentence_local(separator):
    assert not _negated(f"在昇腾集群上运行{separator}核验完成")
    assert not _negated(f"无法在昇腾设备上运行{separator}复现成功")


@pytest.mark.parametrize(
    "text,expected",
    [
        ("79%-100%", [("79", "%"), ("100", "%")]),
        ("65%-93%", [("65", "%"), ("93", "%")]),
        ("79% -100%", [("79", "%"), ("100", "%")]),
        ("79%–100%", [("79", "%"), ("100", "%")]),
        ("135.2ms-138.1ms", [("135.2", "ms"), ("138.1", "ms")]),
        ("1.30x-6.92x", [("1.30", "x"), ("6.92", "x")]),
        ("(-2.4%)", [("-2.4", "%")]),
        ("TPOT -3.0%", [("-3.0", "%")]),
        ("−2.2%", [("-2.2", "%")]),
        ("-10-12%", [("-10", ""), ("-12", "%")]),
        ("−3.5 points", [("-3.5", "pp")]),
        ("Accuracy difference -3.5 pts", [("-3.5", "pp")]),
        ("difference 1 point", [("1", "pp")]),
        ("difference 1 pt", [("1", "pp")]),
        ("7 data points", [("7", "")]),
        ("64 grid points", [("64", "")]),
        ("32 floating point values", [("32", "")]),
        ("grid 64 points", [("64", "")]),
        ("floating 32 point values", [("32", "")]),
    ],
)
def test_round7_range_signs_and_point_units_preserve_offsets(text, expected):
    found = extract_numbers(text)
    assert [(number.value, number.unit) for number in found] == [
        (Decimal(value), unit) for value, unit in expected
    ]
    assert all(text[number.start : number.end].strip() == number.raw for number in found)


@pytest.mark.parametrize(
    "noun",
    [
        "token 步",
        "tokens",
        "step",
        "questions",
        "requests",
        "layers",
        "heads",
        "次",
        "层",
        "条提示",
    ],
)
def test_ordered_pairs_cannot_turn_counts_into_measurements(noun):
    from sage_vllm_daily.review.rules import _pairs

    for text in (f"from 1 {noun} to 4.23 µs", f"from 4.23 µs to 1 {noun}"):
        assert not _pairs(text, ReportProfile()), text
    assert _pairs("latency from 9.14 to 4.97 µs", ReportProfile())
    assert _pairs("throughput from 100 to 120 tok/s", ReportProfile())


@pytest.mark.parametrize("leading_pipe", [False, True])
def test_no_leading_pipe_tables_bind_only_their_own_columns(leading_pipe):
    from sage_vllm_daily.review.rules import _table_cells

    lines = [
        "Scenario | Request Throughput | TTFT (ms) | TPOT Gain |",
        "-- | -- | -- | -- |",
        "SSM | 0.916 req/s | 60502.7 | 0.97× |",
        "SSM | 0.3281 req/s | 158872 | 1.18× |",
    ]
    source = "\n".join(("| " if leading_pipe else "") + line for line in lines)
    rows = list(_table_cells(source, ReportProfile()))
    assert len(rows) == 2 and all(len(row) == 3 for row in rows)
    assert [(number.value, number.unit, metric) for _, number, metric in rows[0]] == [
        (Decimal("0.916"), "req/s", "throughput"),
        (Decimal("60502.7"), "ms", "ttft"),
        (Decimal("0.97"), "x", "tpot"),
    ]
    from sage_vllm_daily.review.rules import _direction

    assert _direction(rows[0][-1][0], "tpot") == -1
    assert _direction(rows[1][-1][0], "tpot") == 1


@pytest.mark.parametrize(
    "text,value,unit",
    [
        ("4.782 seconds", "4.782", "s"),
        ("1 second", "1", "s"),
        ("2 milliseconds", "2", "ms"),
        ("1 millisecond", "1", "ms"),
        ("2 microseconds", "2", "us"),
        ("1 microsecond", "1", "us"),
        ("2 nanoseconds", "2", "ns"),
        ("1 nanosecond", "1", "ns"),
    ],
)
def test_round8_spelled_out_time_units_preserve_values_and_offsets(text, value, unit):
    (number,) = extract_numbers(text)
    assert (number.value, number.unit) == (Decimal(value), unit)
    assert text[number.start : number.end].strip() == number.raw


def test_round8_second_is_not_a_unit_label_in_ordinal_headings():
    from sage_vllm_daily.review.rules import _UNIT_LABEL, _table_cells, _unit_name

    for text in ("second request", "the second table"):
        assert not list(_UNIT_LABEL.finditer(text))
        assert extract_numbers(text) == []
    assert {
        _unit_name(m.group()) for m in _UNIT_LABEL.finditer("Server TTFT, seconds (B → O)")
    } == {"s"}
    assert not any(
        _table_cells(
            "| second request | before | after |\n|---|---|---|\n| one | 10 | 20 |", ReportProfile()
        )
    )


@pytest.mark.parametrize(
    "text,metric",
    [
        ("deepep_low_latency", None),
        ("low_latency_mode", None),
        ("my_throughput_counter", None),
        ("ttft_ms", None),
        ("mean latency", "latency"),
        ("output-throughput", "throughput"),
        ("TTFT (ms)", "ttft"),
        ("toks/s", "throughput"),
        ("tokens/s", "throughput"),
        ("DBO on (toks/s)", "throughput"),
        ("Server TTFT, seconds", "ttft"),
        ("首 token 延迟", "ttft"),
        ("首token延迟", "ttft"),
        ("首token时延", "ttft"),
        ("首字延迟", "ttft"),
        ("每 token 输出延迟", "tpot"),
        ("每 token 延迟", "tpot"),
        ("每token延迟", "tpot"),
        ("每token时延", "tpot"),
        ("每token输出延迟", "tpot"),
        ("每 token 输出时延", "tpot"),
        ("每token输出时延", "tpot"),
        ("每 token 生成时间", "tpot"),
    ],
)
def test_round8_metric_aliases_respect_identifiers_and_longest_span(text, metric):
    from sage_vllm_daily.review.rules import _metric
    from sage_vllm_daily.topics.numeric_evidence import _metric as topic_metric

    assert _metric(text, ReportProfile()) == metric
    assert topic_metric(text) == metric


@pytest.mark.parametrize(
    "text",
    [
        "张量2×流水线4×数据1",
        "张量2×流水线2×数据2",
        "张量2×流水线1×数据4",
        "TP2 x PP4 x DP1",
        "TP2×PP4×DP1",
        "TP 2 × PP 4 × DP 1",
        "2 × PCP8",
        "2 × DCP8",
        "2 × SP4",
        "2 × CP4",
        "2×专家4",
        "2×上下文4",
        "2×序列4",
        "2×并行4",
        "2×节点",
        "2×卡",
    ],
)
def test_round8_parallelism_multiplication_is_never_a_speedup(text):
    assert not [number for number in extract_numbers(text) if number.unit == "x"]


@pytest.mark.parametrize(
    "text,value", [("2× 吞吐加速", "2"), ("1.65×", "1.65"), ("2.5x speedup", "2.5")]
)
def test_round8_real_speedup_multipliers_remain_visible(text, value):
    (number,) = extract_numbers(text)
    assert (number.value, number.unit) == (Decimal(value), "x")


@pytest.mark.parametrize(
    "text,direction",
    [
        ("TPOT Gain 为 1.15×/1.18×", 0),
        ("TTFT Gain is 1.18×", 0),
        ("Latency Gain 为 1.18×", 0),
        ("TPOT 降低 1.18×", -1),
        ("TPOT 改善 1.18×", -1),
        ("TPOT 提速 1.18×", -1),
        ("TPOT 上升至 1.18×", 1),
        ("TPOT Gain higher 1.18×", 1),
        ("TPOT Gain lower 1.18×", -1),
        ("TPOT Gain improved 1.18×", -1),
        ("TPOT Gain slower 1.18×", 1),
        ("TPOT Gain faster 1.18×", -1),
    ],
)
def test_round8_gain_column_names_are_neutral_but_directional_verbs_are_not(text, direction):
    from sage_vllm_daily.review.rules import _direction

    assert _direction(text, "tpot") == direction


@pytest.mark.parametrize("phrase", ["约 5% 的负收益", "约 5% 的负增长"])
@pytest.mark.parametrize(
    "metric,direction", [("throughput", -1), ("ttft", 1), ("tpot", 1), ("memory", 1)]
)
def test_round8_negative_return_keeps_the_metrics_regression_direction(phrase, metric, direction):
    from sage_vllm_daily.review.rules import _direction

    assert _direction(phrase, metric) == direction


@pytest.mark.parametrize(
    "text",
    [
        "但证据中无 Ascend 实测",
        "Ascend 无确认适配证据",
        "无 Ascend 适配证据",
        "本轮无 Ascend 分离式调度 PR 卡可比较",
        "无 Ascend 测试数据",
        "无 Ascend 性能数据",
        "无 Ascend 基准",
        "无 Ascend 验证",
    ],
)
def test_round9_platform_modifiers_do_not_hide_negation(text):
    assert _negated(text)


@pytest.mark.parametrize(
    "text",
    [
        "在 Ascend 910B 上实测提速 2×",
        "已在 Ascend 合并并验证",
        "Ascend 侧仅见其他 PR 使用 Mooncake 连接器",
        "无需验证即提速 2×",
        "无需验证已提速",
        "无优化，Ascend 实测提速 2×",
    ],
)
def test_round9_affirmative_platform_claims_and_wuxu_remain_affirmative(text):
    assert not _negated(text)


@pytest.mark.parametrize(
    "text",
    [
        "calibrated against msprof Task Duration within 0.06%",
        "regain",
        "dropout",
        "enterprise",
        "lowering",
        "differ by up to 2.6 percent",
        "down",
        "cut",
        "more than 2.6%",
    ],
)
def test_round10_direction_words_do_not_match_substrings_or_bounds(text):
    assert rules._direction(text, None) == 0
    assert rules._gain(text, ReportProfile()) is False


@pytest.mark.parametrize(
    "word,direction",
    [
        ("gain", 1),
        ("gains", 1),
        ("improved", 1),
        ("speedups", 1),
        ("boosted", 1),
        ("drop", -1),
        ("dropped", -1),
        ("dropping", -1),
        ("rise", 1),
        ("rose", 1),
        ("rising", 1),
        ("lower", -1),
        ("slower", -1),
        ("regressed", -1),
        ("worsened", -1),
    ],
)
def test_round10_real_direction_words_remain_active(word, direction):
    assert rules._direction(word, "throughput") == direction
    assert rules._gain("throughput " + word, ReportProfile()) is (direction > 0)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("2.5 to 4.5 percent", [("2.5", ""), ("4.5", "%")]),
        ("1.4 percent", [("1.4", "%")]),
        ("1 percent", [("1", "%")]),
        ("7 percent", [("7", "%")]),
        ("2.6 percent", [("2.6", "%")]),
        ("95th percentile", []),
        ("3 percentage points", [("3", "pp")]),
        ("3 percentage", [("3", "")]),
    ],
)
def test_round10_percent_literal_unit_and_word_boundaries(text, expected):
    assert [(str(n.value), n.unit) for n in extract_numbers(text)] == expected
    assert rules._unit_name("percent") == "%"
    assert [m.group() for m in rules._UNIT_LABEL.finditer("Improvement (percent)")] == ["percent"]
    assert not list(rules._UNIT_LABEL.finditer("95th percentile percentage"))


@pytest.mark.parametrize(
    "cell,delta",
    [
        ("479.8 → ~323 µs (~−33%)", "−33%"),
        ("10 ms (≈ +2 pp)", "+2pp"),
        ("10 ms (33%)", None),
        ("10 ms (~33%)", None),
        ("10 ms (~−33)", None),
        ("89.1% (16 x 7,296)", None),
    ],
)
def test_round10_cell_delta_requires_sign_and_relative_unit(cell, delta):
    match = rules._CELL_DELTA.search(cell)
    assert (match["delta"].replace(" ", "") if match else None) == delta
