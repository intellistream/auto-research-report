"""Report-only chain regressions. Fixtures are synthetic; no personal key or HTTP."""

import copy
import html
import json
from pathlib import Path

import httpx
import pytest

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.daily_report import DailyReportInput, GroupReply
from sage_vllm_daily.daily_report.adapter import adapt_cards
from sage_vllm_daily.daily_report.assembly import assemble, validate_report
from sage_vllm_daily.daily_report.diagram import fill
from sage_vllm_daily.daily_report.generation import ModelGenerator, ReplayGenerator
from sage_vllm_daily.daily_report.render import blocks, markdown, verify_exports
from sage_vllm_daily.orchestration.daily_report import (
    DailyReportFailed,
    input_hash,
    run_daily_report,
    verify_diagram,
)

ROOT = Path(__file__).resolve().parents[1]
INPUT = ROOT / "examples/daily-report/input.json"
RESPONSES = ROOT / "examples/daily-report/responses.json"
MASTER = ROOT / "src/sage_vllm_daily/daily_report/master.svg"


def fixture():
    batch = DailyReportInput.model_validate_json(INPUT.read_text(encoding="utf-8"))
    replies = json.loads(RESPONSES.read_text(encoding="utf-8"))
    return batch, replies


def test_compact_layout_retries_only_missing_item_and_keeps_summary_coverage():
    from sage_vllm_daily.daily_report.layout import apply_layout, layout_rows, plan_layout

    batch, replies = fixture()
    for raw in batch.cards:
        raw["display_content"] = dict(raw["report_content"])
    rows = layout_rows(batch)
    attempts = []

    def ask(phase, pending):
        assert phase == "report_layout"
        attempts.append([row["id"] for row in pending])
        if len(attempts) == 1:
            return {"decisions": [{"id": pending[0]["id"], "lane": "brief", "reason": "局部变化"}]}
        return {"decisions": []}

    plan = plan_layout(rows, ask)
    assert attempts == [[row["id"] for row in rows], [row["id"] for row in rows[1:]]]
    assert [item.lane for item in plan.decisions] == ["brief", *(["main"] * (len(rows) - 1))]
    assert all(item.status == "unresolved" for item in plan.decisions[1:])
    original_report = assemble(batch, ReplayGenerator(replies))
    apply_layout(batch, rows, plan)
    generator = ReplayGenerator(replies)
    summaries = []
    generator.summarize = lambda entries: (summaries.extend(entries), replies["summary"])[1]
    report = assemble(batch, generator)
    assert report.numbers == original_report.numbers
    assert report.diagram_numbers == original_report.diagram_numbers
    assert len(summaries) == len(batch.cards)
    assert blocks(report) == blocks(original_report)


def test_assembly_uses_the_checked_method_for_summary_without_replacing_display_text():
    batch, replies = fixture()
    first = adapt_cards(batch)[0]
    method = "按每次输入自身的长度判断哪些分块参与处理。"
    original = assemble(batch, ReplayGenerator(replies))
    generator = ReplayGenerator(replies)
    inputs = []
    generator.summarize_reader = lambda entries: (inputs.extend(entries), replies["summary"])[1]
    result = assemble(
        batch,
        generator,
        reader_mode=True,
        summary_methods={
            first.card_id: {"optimization": method, "method_excerpts": ["Exact source excerpt."]}
        },
    )
    assert result == original
    assert len(inputs) == len(adapt_cards(batch))
    selected = next(entry for entry in inputs if entry["title"] == first.content.title_zh)
    assert selected["optimization"] == method
    assert selected["method_excerpts"] == ["Exact source excerpt."]


def test_compact_layout_decides_before_shortening_and_retains_unverified_long_prose():
    from sage_vllm_daily.daily_report.layout import apply_layout, layout_rows, plan_layout

    batch, _ = fixture()
    for raw in batch.cards:
        raw["display_content"] = {
            **raw["report_content"],
            "effects_and_limits": "效果与适用边界。" * 40,
        }
    rows = layout_rows(batch)
    first, second, third, *_ = (row["id"] for row in rows)
    eligible = {first, second, third}
    rows = [row for row in rows if row["id"] in eligible]
    attempts = []
    brief = {
        "problem": "会重复搬运已有的缓存块。",
        "optimization": "改成只传缺失的缓存块。",
        "effects_and_limits": "已有块可直接使用，验证范围为单机。",
    }

    def ask(phase, pending):
        assert phase == "report_layout_editorial"
        assert [row["id"] for row in pending] == ["r1", "r2", "r3"]
        return {
            "decisions": [
                {"id": row["id"], "lane": "brief", "reason": "仅影响局部路径。"} for row in pending
            ]
        }

    def shorten(row):
        attempts.append(row["id"])
        return row["id"] == first

    plan = plan_layout(rows, ask, shorten=shorten, verified_ids={first, second})
    assert attempts == [first, second]
    assert [d.brief_outcome for d in plan.decisions] == [
        "compressed",
        "compression_unverified",
        "source_unverified",
    ]
    with pytest.raises(ValueError, match="does not match"):
        apply_layout(batch, rows, plan)
    apply_layout(batch, rows, plan, shortened={first: brief})
    applied = [row for row in layout_rows(batch) if row["id"] in eligible]
    assert [row["id"] for row in applied] == [first, second, third]
    assert applied[0]["effects_and_limits"] == brief["effects_and_limits"]
    assert applied[1:] == rows[1:]


@pytest.mark.parametrize("wide", [False, True])
def test_reader_brief_uses_display_width_before_its_fact_review(monkeypatch, wide):
    from sage_vllm_daily.daily_report.layout import BRIEF_HAN_TARGET, FIELDS

    generator = ModelGenerator(None)
    fields = {"title_zh": "复用缓存索引", **{key: "缓存结果。" * 25 for key in FIELDS}}
    result = "测试限制为单机，准确率持平。"
    candidate = {
        "problem": "旧路径每轮计算缓存索引。" * 6,
        "optimization": "将可复用索引写入缓存。" * 6,
        "effects_and_limits": (
            "部署采用单机八卡和半精度计算。" * 8
            if wide
            else "测量组为 Qwen3.5-122B-A10B 和 H100 NVL，" * 3
        )
        + result,
    }
    assert sum(map(len, candidate.values())) > BRIEF_HAN_TARGET
    facts = [{"kind": "boundary", "fact": result}]
    calls = []

    def generate(prompt, payload, *_args, **_kwargs):
        calls.append(prompt)
        assert payload["target_han_characters"] == BRIEF_HAN_TARGET
        return json.dumps(candidate)

    def audit(_card_id, draft, _sources, *, required_facts):
        calls.append("audit")
        assert required_facts == [("boundary", result)]
        return draft, {"status": "verified"}

    monkeypatch.setattr(generator, "_generate", generate)
    monkeypatch.setattr(generator, "audit_reader_entry", audit)
    final, receipt = generator.compress_reader_entry(
        "width", fields, {"status": "verified", "key_facts": facts}, {}
    )
    if wide:
        assert final is None and receipt["reason"] == "reader_brief_length"
        assert calls == ["reader_brief"]
    else:
        assert final is not None and final["effects_and_limits"].endswith(result)
        assert calls == ["reader_brief", "audit"]


@pytest.mark.parametrize("omits_boundary", [False, True])
def test_reader_brief_requires_the_same_key_facts_in_the_shorter_text(monkeypatch, omits_boundary):
    generator = ModelGenerator(None)
    source = {"body": "Only missing blocks are copied. The test did not cover multiple hosts."}
    fields = {
        "title_zh": "只传输缺失的缓存块",
        "problem": "旧路径会复制整份缓存。",
        "optimization": "发送端只传接收端缺失的缓存块。",
        "effects_and_limits": "接收端可复用已有块，只验证了单机。",
    }
    facts = [
        {"kind": "result", "fact": "接收端可复用已有缓存块"},
        {"kind": "boundary", "fact": "只验证了单机"},
    ]
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append(prompt)
        assert payload["required_key_facts"] == facts
        if prompt == "reader_brief":
            return json.dumps(
                {
                    "problem": "旧路径每次都复制整份缓存。",
                    "optimization": "发送端只传缺失的块。",
                    "effects_and_limits": "接收端复用已有缓存块，只验证了单机。",
                }
            )
        assert kwargs["role"] == "review"
        return json.dumps(
            {
                "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
                "key_facts": [
                    {
                        **fact,
                        "present": True,
                        "citations": ["p1"],
                        "display_quote": payload["fields"]["effects_and_limits"],
                    }
                    for fact in (facts[:1] if omits_boundary else facts)
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    final, receipt = generator.compress_reader_entry(
        "pr1", fields, {"status": "verified", "key_facts": facts}, source
    )
    if omits_boundary:
        assert final is None and receipt["reason"] == "reader_brief_required_facts_missing"
        assert len(calls) == 3
    else:
        assert final["title_zh"] == fields["title_zh"] and receipt["status"] == "verified"
        assert calls == ["reader_brief", "reader_delivery_review"]


@pytest.mark.parametrize("drops_boundary", [False, True])
def test_reader_brief_keeps_verified_effect_and_rechecks_rewritten_fields(
    monkeypatch, drops_boundary
):
    generator = ModelGenerator(None)
    source = {"body": "Only missing blocks are copied. The test covered a single host."}
    effect = "接收端复用已有缓存块，只验证了单机。"
    boundary = "短讯保留单机验证边界"
    fields = {
        "title_zh": "只传输缺失的缓存块",
        "problem": "旧路径会复制整份缓存，重复传输已经存在的数据。",
        "optimization": "发送端先查接收端已有的缓存块，再只传接收端缺失的缓存块。",
        "effects_and_limits": effect,
    }
    original_fact = {"kind": "boundary", "fact": boundary, "display_quote": "只验证了单机"}
    result_fact = {
        "kind": "result",
        "fact": "接收端复用已有缓存块",
        "display_quote": "接收端复用已有缓存块",
    }
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append(prompt)
        if prompt == "reader_brief_compact":
            assert payload["required_in_rewrite"] == []
            return json.dumps(
                {"problem": "旧路径重复传输已有缓存。", "optimization": "发送端只传缺失的块。"}
            )
        assert prompt == "reader_delivery_review"
        assert kwargs["role"] == "review"
        assert payload["retained_fact_quotes"] == [original_fact]
        assert payload["fields"]["effects_and_limits"] == effect
        return json.dumps(
            {
                "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
                "key_facts": [
                    {**fact, "present": True, "citations": ["p1"]}
                    for fact in ([result_fact] if drops_boundary else [result_fact, original_fact])
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    original = {
        "status": "verified",
        "key_facts": [{**original_fact, "display_field": "effects_and_limits"}],
    }
    final, receipt = generator.compress_reader_entry("missing-blocks", fields, original, source)
    if drops_boundary:
        assert final is None
        assert calls == ["reader_brief_compact", "reader_delivery_review", "reader_delivery_review"]
    else:
        assert final["effects_and_limits"] == effect and receipt["status"] == "verified"
        assert calls == ["reader_brief_compact", "reader_delivery_review"]


@pytest.mark.parametrize("restores_condition", [False, True])
def test_reader_brief_retries_or_keeps_full_method_when_a_scope_clause_is_lost(
    monkeypatch, restores_condition
):
    generator = ModelGenerator(None)
    source = {
        "body": "Use the prepared index when supplied. Without one, use the existing search path."
    }
    condition = "未提供索引时仍走原有查找"
    context = "采用行优先布局"
    effect = "已提供的索引可以直接使用。"
    fields = {
        "title_zh": "直接使用已准备的索引",
        "problem": f"{context}的旧路径即使收到了外部生成的索引，也会在每次运行时从头查找。",
        "optimization": f"收到索引时直接使用准备好的数据，省去逐项比对。{condition}。",
        "effects_and_limits": effect,
    }
    fact = {
        "kind": "result",
        "fact": effect,
        "display_field": "effects_and_limits",
        "display_quote": effect,
    }
    original = {
        "status": "verified",
        "key_facts": [fact],
        "fields": {
            key: {"ok": True, "citations": [{"source_id": "body"}]}
            for key in ("problem", "optimization")
        },
    }
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append(prompt)
        assert prompt == "reader_brief_compact"
        assert payload["keep_scope_clauses"] == {"problem": [context], "optimization": [condition]}
        if identity.endswith(":0"):
            return json.dumps(
                {"problem": "旧路径总是重新查找。", "optimization": "直接使用已准备的索引。"}
            )
        assert payload["missing_scope_clauses"] == {
            "problem": [context],
            "optimization": [condition],
        }
        method = f"直接使用索引；{condition}。" if restores_condition else "直接使用已准备的索引。"
        return json.dumps({"problem": f"{context}的旧路径总是重新查找。", "optimization": method})

    def audit(_card_id, draft, _sources, **_kwargs):
        calls.append("audit")
        assert condition in draft["optimization"]
        assert draft["effects_and_limits"] == effect
        return draft, {"status": "verified"}

    monkeypatch.setattr(generator, "_generate", generate)
    monkeypatch.setattr(generator, "audit_reader_entry", audit)
    final, receipt = generator.compress_reader_entry("scope", fields, original, source)
    if restores_condition:
        assert condition in final["optimization"] and receipt["status"] == "verified"
        assert calls == ["reader_brief_compact", "reader_brief_compact", "audit"]
    else:
        assert final is None and receipt["reason"] == "reader_brief_scope_omitted"
        assert calls == ["reader_brief_compact", "reader_brief_compact"]


def test_reader_draft_repairs_only_missing_fields_before_separate_audit(monkeypatch):
    generator = ModelGenerator(None)
    fields = {
        "title_zh": "只传输缺失的缓存块",
        "problem": "工作进程会重复传输已有缓存块。",
        "optimization": "发送端只传输接收端缺失的缓存块。",
        "effects_and_limits": "接收端已有的缓存块可以直接复用。",
    }
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append(payload)
        if len(calls) == 1:
            assert prompt == "reader_entry"
            return json.dumps({key: value for key, value in fields.items() if key != "problem"})
        assert prompt == "reader_edit"
        assert payload["requested"] == ["problem"]
        assert payload["approved"] == {
            key: value for key, value in fields.items() if key != "problem"
        }
        return json.dumps({"problem": ["问题说明。" * 40, fields["problem"]]})

    monkeypatch.setattr(generator, "_generate", generate)
    result = generator.draft_reader_entry("one", {"body": "Copy only missing blocks."})
    assert result == {**fields, "problem": "问题说明。" * 40}
    assert len(calls) == 2 and not generator.fallbacks


def test_reader_draft_keeps_one_source_bound_evidence_plan_through_local_rewrite(monkeypatch):
    from sage_vllm_daily.daily_report.reader_delivery import bind_reader_evidence, review_passages

    sources = {
        "paper": "Caching reduced latency from 100 us to 80 us. Only a dummy model was tested."
    }
    _, catalog = review_passages(sources)
    evidence = bind_reader_evidence(
        {
            "result": {
                "scope": "serving",
                "fact": "缓存后耗时从100降至80微秒。",
                "citations": ["p1"],
            },
            "boundary": {"scope": "serving", "fact": "仅测试替代模型。", "citations": ["p1"]},
        },
        sources,
        catalog=catalog,
    )
    fields = {
        "title_zh": "复用缓存以减少计算耗时",
        "problem": "旧路径重复执行相同计算。",
        "optimization": "复用缓存以跳过重复计算。",
        "effects_and_limits": "缓存后耗时从100降至80微秒，仅测试替代模型。",
    }
    generator = ModelGenerator(None)
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append(payload)
        assert payload["bound_result"]["fact"] == evidence["key_facts"][0]["fact"]
        assert payload["bound_boundary"]["citations"] == evidence["key_facts"][1]["citations"]
        assert "同一" in kwargs["correction"] and "不能" in kwargs["correction"]
        assert "dummy" in kwargs["correction"] and "替代模型" in kwargs["correction"]
        if len(calls) == 1:
            return json.dumps({key: text for key, text in fields.items() if key != "problem"})
        assert prompt == "reader_edit" and payload["requested"] == ["problem"]
        return json.dumps({"problem": fields["problem"]})

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.draft_reader_entry("paper", sources, evidence=evidence) == fields
    assert len(calls) == 2


@pytest.mark.parametrize("change", ["source_hash", "quote", "offset", "source_id", "number"])
def test_reader_draft_rejects_stale_or_unbound_plan_before_model_call(monkeypatch, change):
    from sage_vllm_daily.daily_report.reader_delivery import bind_reader_evidence, review_passages

    sources = {"paper": "Latency fell from 100 us to 80 us."}
    _, catalog = review_passages(sources)
    evidence = bind_reader_evidence(
        {
            "result": {"scope": "serving", "fact": "耗时从100降至80微秒。", "citations": ["p1"]},
            "boundary": None,
        },
        sources,
        catalog=catalog,
    )
    citation = evidence["key_facts"][0]["citations"][0]
    if change == "source_hash":
        evidence["source_sha256"] = "0" * 64
    elif change == "number":
        evidence["key_facts"][0]["fact"] = "耗时从100降至20微秒。"
    else:
        citation[{"quote": "quote", "offset": "start", "source_id": "source_id"}[change]] = {
            "quote": "Fabricated evidence.",
            "offset": 1,
            "source_id": "other",
        }[change]
    generator = ModelGenerator(None)

    def unexpected_call(*args, **kwargs):
        pytest.fail("Invalid evidence must not reach a model request")

    monkeypatch.setattr(generator, "_generate", unexpected_call)
    with pytest.raises(ValueError):
        generator.draft_reader_entry("paper", sources, evidence=evidence)


@pytest.mark.parametrize("bad_method", ["placeholder", "problem", "title_zh"])
def test_reader_rewrites_invalid_method_from_source(monkeypatch, bad_method):
    source = "The old worker copied the entire cache. The new worker only copies missing blocks."
    valid = {
        "title_zh": "只传输接收端缺失的缓存块",
        "problem": "工作进程每次都复制整份缓存。",
        "optimization": "只复制接收端还没有的缓存块。",
        "effects_and_limits": "接收端已有的缓存块不再重复传输。",
    }
    generator = ModelGenerator(None)
    checked = []

    def generate(prompt, payload, identity, **kwargs):
        if prompt == "reader_evidence":
            assert payload["requested"] == ["optimization"]
            return json.dumps(
                {
                    "optimization": [
                        {"source_id": "s1", "quote": "only copies missing blocks"},
                        {"source_id": "s1", "quote": "fabricated claim about throughput"},
                        {"source_id": "s9", "quote": "only copies missing blocks"},
                    ]
                }
            )
        if prompt in {"reader_entry", "reader_edit"}:
            draft = {key: valid[key] for key in payload["requested"]}
            if not checked:
                draft["optimization"] = valid.get(
                    bad_method, "改动描述未通过自动核对，具体做法见来源。"
                )
            else:
                assert "sources" not in payload
                assert payload["material"]["optimization"]["excerpts"] == [
                    {"source_id": "s1", "quote": "only copies missing blocks"},
                ]
                assert payload["approved"] == {
                    k: v for k, v in valid.items() if k != "optimization"
                }
            return json.dumps(draft)
        assert prompt in {"reader_review", "reader_effect_review"}
        checked.append(set(payload["claims"]))
        return json.dumps(
            {
                key: {"source_fact": text, "claim_fact": text, "ok": True, "source_ids": ["s1"]}
                for key, text in payload["claims"].items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.write_reader_entry("cache", {"body": source}) == valid
    assert checked == [{"title_zh", "problem"}, {"effects_and_limits"}, {"optimization"}]


def test_reader_repairs_measurement_scope_with_original_evidence(monkeypatch):
    generator = ModelGenerator(None)
    source = "The baseline is 20 ms.\n```python\nprint('repro')\n```\nThe new cache helper takes 15 ms. The end-to-end latency was unchanged."
    accepted = {
        "title_zh": "缩短缓存准备的等待时间",
        "problem": "旧缓存准备每次等待共享队列。",
        "optimization": "缓存准备改为复用已有的槽位。",
    }
    bad = "端到端延迟由 20 毫秒降至 15 毫秒。"
    good = "缓存准备耗时从 20 毫秒降至 15 毫秒，端到端延迟没有变化。"

    def generate(prompt, payload, *_args, **_kwargs):
        if prompt == "reader_entry":
            assert "print" not in payload["sources"]["s1"]
            return json.dumps({"effects_and_limits": bad})
        if prompt == "reader_evidence":
            assert "print" in payload["sources"]["s1"]
            return json.dumps(
                {
                    "effects_and_limits": [
                        {"source_id": "s1", "quote": "The new cache helper takes 15 ms."},
                    ]
                }
            )
        if prompt == "reader_edit":
            assert (
                payload["material"]["effects_and_limits"]["issue"]
                == "将端到端改为缓存准备，端到端没有变化。"
            )
            return json.dumps({"effects_and_limits": [bad, good]})
        assert prompt == "reader_effect_review" and payload["sources"]["s1"] == source
        assert payload["source_notes"] == [
            {
                "problem": accepted["problem"],
                "optimization": accepted["optimization"],
            }
        ]
        return json.dumps(
            {
                key: {
                    "source_fact": "缓存准备耗时下降",
                    "claim_fact": claim,
                    "ok": claim == good,
                    "source_ids": ["s1"],
                    "correction": "将端到端改为缓存准备，端到端没有变化。",
                }
                for key, claim in payload["claims"].items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.write_reader_entry("cache", {"body": source}, existing=accepted) == {
        **accepted,
        "effects_and_limits": good,
    }


def test_reader_prefers_the_changed_runtime_path_over_support_files_and_imports():
    from sage_vllm_daily.daily_report.reader import _reader_patch_excerpt, _reader_patch_rank

    setup = {"filename": "CMakeLists.txt", "patch": "-include(v1)\n+include(v2)"}
    new_kernel = {"filename": "csrc/fused/kernel.cu", "patch": "+new()"}
    dispatch = {
        "filename": "vllm/worker/attention.py",
        "patch": "@@ imports\n+from .kernel import new\n"
        + " context\n" * 270
        + "@@ dispatch\n-old()\n+new()",
    }
    assert sorted([setup, new_kernel, dispatch], key=_reader_patch_rank) == [
        dispatch,
        new_kernel,
        setup,
    ]
    assert _reader_patch_excerpt(dispatch["patch"]) == "@@ dispatch\n-old()\n+new()"


def test_reader_keeps_all_hunks_when_the_complete_patch_fits():
    from sage_vllm_daily.daily_report.reader import _reader_patch_excerpt

    old_and_new = (
        "@@ -1 +1 @@\n-from pydantic import Field\n+from pydantic import Field, WrapValidator\n"
    )
    runtime = (
        "@@ -21,0 +22,2 @@\n+    validate = WrapValidator(check_input)\n+    return validate\n"
    )
    patch = old_and_new + runtime
    assert _reader_patch_excerpt(patch) == patch


def test_reader_keeps_a_small_runtime_helper_with_the_setting_that_calls_it():
    from sage_vllm_daily.daily_report.reader import _reader_patch_excerpt

    definition = "@@ -2,1 +2,4 @@\n+def tile_width(group):\n+    return math.gcd(group, 4)\n \n"
    use = "@@ -20,1 +23,2 @@ def launch():\n+    width=tile_width(group),\n \n"
    unrelated = "@@ -25,1 +29,3 @@\n+def description():\n+    return 'new path'\n \n"
    primary = "@@ -35,45 +41,45 @@ def compute():\n" + (
        "-    old_load(index)\n+    new_load(index)\n" * 70
    )
    patch = definition + use + unrelated + primary

    original = _reader_patch_excerpt(patch)
    retained = _reader_patch_excerpt(patch, keep_linked=True)
    assert original.startswith("@@ -35,45")
    assert definition in retained and use in retained and original in retained
    assert unrelated not in retained
    assert len(retained) <= 3502
    assert _reader_patch_excerpt(definition + unrelated + primary, keep_linked=True) == original


def test_reader_rejects_review_comments_as_problem_prose():
    from sage_vllm_daily.daily_report.reader import reader_field_issue

    evidence = ("For FP16 the cache allocates 1024 bytes per slot at head size 256.",)
    assert reader_field_issue("problem", "旧稿把单卡的测量写成了普遍容量上限。", evidence)
    assert reader_field_issue(
        "effects_and_limits", "原稿所称的服务改善只有单卡测量支持。", evidence
    )
    assert reader_field_issue(
        "effects_and_limits", "两组各有一次失败，不能写成“均无失败”。", evidence
    )
    assert (
        reader_field_issue("problem", "采用半精度缓存时，每个位置需要较多显存。", evidence) is None
    )


def test_reader_distinguishes_candidate_scores_from_log_probabilities():
    from sage_vllm_daily.daily_report.reader import paragraph, reader_field_issue

    source = ("The sparse indexer selects the highest scores from dense logits.",)
    assert paragraph("保存 logits。") == "保存未归一化分数。"
    assert paragraph("吞吐升至 400 tok/s。") == "吞吐升至 400 词元/秒。"
    assert reader_field_issue("optimization", "边算密集对数边筛选候选。", source)
    assert reader_field_issue("optimization", "边计算分数边筛选候选。", source) is None
    typed_source = ("The indexer reads paged BF16 logits and selects the top candidates.",)
    assert reader_field_issue("title_zh", "直接用 BF16 对数筛选候选", typed_source)
    assert reader_field_issue("problem", "分页的对数先转成单精度。", typed_source)
    assert reader_field_issue("problem", "每步复制一份单精度对数几率。", typed_source)
    mixed = ("Each worker stores only its shard of draft logits. Logprobs are checked separately.",)
    assert "候选分数" in reader_field_issue("optimization", "为本卡保留草稿对数缓存。", mixed)
    assert reader_field_issue("optimization", "为本卡保留草稿候选分数。", mixed) is None
    assert reader_field_issue("effects_and_limits", "草稿的对数概率另行核对。", mixed) is None
    assert paragraph("为本卡保留草稿对数缓存。", mixed) == "为本卡保留草稿候选分数缓存。"
    assert paragraph("草稿的对数概率另行核对。", mixed) == "草稿的对数概率另行核对。"
    assert (
        paragraph("每步复制一份单精度对数张量。", typed_source)
        == "每步复制一份单精度候选分数张量。"
    )
    assert paragraph("保存对数几率。", ("Compute log odds from logits.",)) == "保存对数几率。"
    assert reader_field_issue("title_zh", "直接用 BF16 分数筛选候选", typed_source) is None
    assert (
        reader_field_issue(
            "optimization", "只计算候选词的对数概率。", ("Compute log probabilities.",)
        )
        is None
    )
    assert paragraph("投机解码沿用已有配置。") == "推测解码沿用已有配置。"


def test_reader_retries_incomplete_review_without_rewriting(monkeypatch):
    generator = ModelGenerator(None)
    draft = {
        "title_zh": "预热时保留已分配缓存",
        "problem": "旧路径在预热后重新申请缓存。",
        "optimization": "将预热申请的缓存交给实际请求使用。",
        "effects_and_limits": "即时执行仍沿用原路径，CUDA 图复用预热缓存。",
    }
    calls = []

    def generate(prompt, payload, identity, **_kwargs):
        calls.append(prompt)
        if prompt == "reader_entry":
            return json.dumps(
                {**draft, "effects_and_limits": "eager仍沿用原路径，CUDA Graph复用预热缓存。"}
            )
        assert prompt in {"reader_review", "reader_effect_review"}
        claims = payload["claims"]
        if identity.endswith(":retry"):
            assert claims == {"effects_and_limits": draft["effects_and_limits"]}
        else:
            claims = {key: value for key, value in claims.items() if key != "effects_and_limits"}
        return json.dumps(
            {
                key: {"source_fact": text, "claim_fact": text, "ok": True, "source_ids": ["s1"]}
                for key, text in claims.items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    assert (
        generator.write_reader_entry("cache", {"body": "The graph uses the warmup cache."}) == draft
    )
    assert calls == [
        "reader_entry",
        "reader_review",
        "reader_effect_review",
        "reader_effect_review",
    ]


def test_reader_recovers_a_missing_comparison_after_behavior_retry(monkeypatch):
    generator = ModelGenerator(None)
    source = "The old release took 120 ms; the immediately preceding release took 90 ms; this PR takes 65 ms."
    accepted = {
        "title_zh": "预热后复用已有缓存",
        "problem": "旧路径每次重新申请缓存。",
        "optimization": "将预热申请的缓存交给后续请求。",
    }
    partial = "测试中加载耗时从 120 毫秒缩短到 65 毫秒。"
    complete = "同一加载测试中，更早版本耗时 120 毫秒，上一版 90 毫秒，本次为 65 毫秒。"

    def generate(prompt, payload, *_args, **_kwargs):
        if prompt == "reader_evidence":
            return json.dumps({"effects_and_limits": [{"source_id": "s1", "quote": source}]})
        if prompt == "reader_single":
            return partial
        if prompt == "reader_result":
            assert "90 毫秒" in payload["correction"]
            return json.dumps({"effects_and_limits": [complete, partial]})
        if prompt == "reader_effect_review":
            return json.dumps(
                {
                    key: {
                        "source_fact": source,
                        "claim_fact": text,
                        "ok": text == complete,
                        "source_ids": ["s1"],
                        "correction": "补上直接上一版的 90 毫秒。",
                    }
                    for key, text in payload["claims"].items()
                }
            )
        return json.dumps({"effects_and_limits": partial})

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.write_reader_entry("cache", {"body": source}, existing=accepted) == {
        **accepted,
        "effects_and_limits": complete,
    }


def test_reader_prefers_a_reviewed_measurement_over_a_behavior_only_draft(monkeypatch):
    generator = ModelGenerator(None)
    source = (
        "On an A100, benchmark latency was 120 ms before the change and 85 ms after the change."
    )
    accepted = {
        "title_zh": "预热后复用已有缓存",
        "problem": "旧路径每次重新申请缓存。",
        "optimization": "将预热申请的缓存交给后续请求。",
    }
    behavior = "后续请求可以复用预热时分配的缓存。"
    measured = "在 A100 的测试中，延迟由 120 毫秒降到 85 毫秒。"
    reviewed = []

    def generate(prompt, payload, *_args, **_kwargs):
        if prompt == "reader_entry":
            return json.dumps({"effects_and_limits": behavior})
        if prompt == "reader_result":
            return json.dumps({"effects_and_limits": ["延迟降到原来的 1.42 倍。", measured]})
        assert prompt == "reader_effect_review"
        reviewed.extend(payload["claims"].values())
        return json.dumps(
            {
                key: {
                    "source_fact": source,
                    "claim_fact": text,
                    "ok": True,
                    "source_ids": ["s1"],
                    "correction": "",
                }
                for key, text in payload["claims"].items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.write_reader_entry("cache", {"body": source}, existing=accepted) == {
        **accepted,
        "effects_and_limits": measured,
    }
    assert reviewed == [behavior, measured]


def test_reader_keeps_the_immediately_preceding_pr_in_the_same_measurement():
    from sage_vllm_daily.daily_report.reader import measurement_passages, reader_field_issue

    source = "A burst takes 4.8 s on main, 75 ms with #12345 and 65 ms with this PR."
    draft = "同一批请求的耗时由主线 4.8 秒降至本次的 65 毫秒。"
    revised = "同一批请求的耗时为主线 4.8 秒、上一版 75 毫秒、本次 65 毫秒。"
    assert "75 ms" in reader_field_issue("effects_and_limits", draft, [source])
    assert reader_field_issue("effects_and_limits", revised, [source]) is None
    assert reader_field_issue("effects_and_limits", draft.replace("65", "60"), [source])
    assert measurement_passages({"s1": "## Burst benchmark\n" + source}) == [
        {"source_id": "s1", "heading": "## Burst benchmark", "text": source},
    ]


def test_reader_keeps_the_profile_cases_when_reporting_their_counts():
    from sage_vllm_daily.daily_report.reader import reader_field_issue

    source = "Exact launch-count reduction (profile window, N=6 and N=18 identical): 250 -> 120 per step."
    broad = "请求数不少于 5 时，每步内核启动从 250 次减到 120 次。"
    scoped = "在 6 和 18 请求的两个批次中，每步内核启动从 250 次减到 120 次。"
    assert "6 和 18" in reader_field_issue("effects_and_limits", broad, [source])
    assert reader_field_issue("effects_and_limits", scoped, [source]) is None


def test_reader_keeps_comparison_columns_and_boundaries_together():
    from sage_vllm_daily.daily_report.reader import measurement_passages

    table = (
        "Requests | Latency (baseline to this PR) | Workload\n"
        "--- | --- | ---\n"
        "8 | 2.33 ms → 2.13 ms | Fixed prompt\n"
        "16 | 2.14 ms → 2.22 ms | Fixed prompt"
    )
    source = (
        "## Component test\n\nDo not apply the next result to the component.\n\n"
        "## Serving\n\nMeasured on one A100 with a fixed prompt.\n\n"
        + table
        + "\n\nHigher concurrency was not tested.\n\n"
        "## Deployment\n\nDefault settings are unchanged."
    )
    hints = measurement_passages({"body": source})
    assert hints[0] == {
        "source_id": "body",
        "heading": "## Serving",
        "text": table,
        "setup": ["Measured on one A100 with a fixed prompt."],
        "scope": ["Higher concurrency was not tested."],
    }
    assert not any(hint["text"] in table.splitlines() for hint in hints)


def test_reader_ranks_current_comparison_before_earlier_branch_numbers():
    from sage_vllm_daily.daily_report.reader import measurement_passages

    previous = "| Baseline latency | This PR latency |\n| --- | --- |\n| 80 ms | 40 ms |"
    current = previous.replace("80 ms | 40 ms", "70 ms | 50 ms")
    source = (
        "## Old experiment\n\nResults were collected before porting to main.\n\n"
        + previous
        + "\n\n## Current patch\n\n"
        + current
    )
    hints = measurement_passages({"body": source})
    assert [hint["text"] for hint in hints] == [current, previous]
    assert "version_note" not in hints[0]
    assert hints[1]["version_note"] == "earlier_measurement"


def test_reader_does_not_attach_a_collapsed_older_experiment_to_the_current_table():
    from sage_vllm_daily.daily_report.reader import measurement_passages

    current = "| Baseline latency | This PR latency |\r\n| --- | --- |\r\n| 70 ms | 50 ms |"
    older = current.replace("70 ms | 50 ms", "80 ms | 40 ms")
    title = "<summary>Earlier measurements on the parent before #12345</summary>"
    source = (
        "**Current deployment**\r\n\r\n"
        + current
        + "\r\n\r\n<details>\r\n"
        + title
        + "\r\n\r\n"
        + older
        + "\r\n\r\n</details>\r\n\r\nThis is a separate note."
    )
    hints = measurement_passages({"body": source})
    assert [(hint["heading"], hint["text"]) for hint in hints] == [
        ("**Current deployment**", current),
        (title, older),
    ]
    assert "scope" not in hints[0] and "scope" not in hints[1]
    assert hints[1]["version_note"] == "earlier_measurement"


def test_reader_keeps_the_full_uncapped_comparison_instead_of_an_existing_shortcut():
    from sage_vllm_daily.daily_report.benchmarks import protected_benchmark

    source = (
        "The capped run took 43 ms. A single uncapped burst of 800 loads takes "
        "4.5 s on main, 110 ms with #12345 and 90 ms with this PR."
    )
    approved = {
        "title_zh": "减少缓存准入的重复计数",
        "problem": "旧调度器反复计算等待加载的缓存需求。",
        "optimization": "让调度器保留等待加载所需的缓存计数。",
        "effects_and_limits": "缓存计数开销下降。",
    }
    result = ModelGenerator(None).write_reader_entry("cache", {"body": source}, existing=approved)
    assert result["effects_and_limits"] == (
        "在 800 个加载的单次不限额突发中，单次调度耗时为主线 4.5 秒、上一版 #12345 110 毫秒、本次 90 毫秒。"
        "这组读数衡量调度开销。"
    )
    assert protected_benchmark({"body": source}).sources[0].quote in source


def test_reader_keeps_profiler_and_service_cases_separate():
    from sage_vllm_daily.daily_report.benchmarks import protected_benchmark

    source = (
        "Exact launch-count reduction (profile window, N=6 and N=18 identical): "
        "`_kernel` (the MXFP8 activation quant) **250 -> 120 per decode step**.\n"
        "Only N=3 (-3.1%) and N=18 (-2.3%) are outside the noise band; the rest is within it. "
        "I therefore do not claim a specific end-to-end gain for this PR;"
    )
    benchmark = protected_benchmark({"body": source})
    assert "请求数为 6 和 18 的两个实测批次" in benchmark.render()
    assert "改动前 250 次、改动后 120 次" in benchmark.render()
    assert "仅请求数为 3 和 18 的批次改善超出波动范围" in benchmark.render()
    assert len(benchmark.sources) == 2


def test_reader_binds_mean_ttft_to_its_hardware_workload_and_parallel_settings():
    from sage_vllm_daily.daily_report.benchmarks import protected_benchmark

    source = (
        "## Performance\r\n- **Model:** `example/gemma-4-test`\r\n"
        "- **Hardware:** TPU v7x-8 (8 cores)\r\n"
        "- **Workload:** 512×512 images, 512 input tokens, 64 output tokens\r\n"
        "| Tensor Parallelism | Mean TTFT (ms) | Median TTFT (ms) |\r\n"
        "| :---: | :---: | :---: |\r\n"
        "| **TP=2** | **39,029.73 ms** | 40,205.52 ms |\r\n"
        "| **TP=8** | **17,705.13 ms** | 18,191.11 ms |\r\n"
    )
    benchmark = protected_benchmark({"body": source})
    assert "TPU v7x-8 上用 Gemma-4 测试 512×512 图像" in benchmark.render()
    assert "在 2 路张量并行时约 39 秒，在 8 路张量并行时约 18 秒" in benchmark.render()
    assert all(ref.quote in source for ref in benchmark.sources)


def test_reader_rejects_unrelated_expert_padding_in_the_encoder_method():
    from sage_vllm_daily.daily_report.reader import reader_field_issue

    text = "改用批次声明的最大查询长度构建注意力元数据。"
    source = ["Encoder-only attention uses the promised maximum query length."]
    assert reader_field_issue("optimization", text, source) is None
    assert "改动对象" in reader_field_issue("optimization", "专家填充区内核" + text, source)


def test_reader_requires_ttft_estimate_to_be_labeled_in_the_claim():
    from sage_vllm_daily.daily_report.reader import paragraph, reader_field_issue

    source = ["Seven tails are skipped, which works out to about 40 ms, or roughly -2.2% TTFT."]
    assert paragraph("平均 TTFT 为 20 毫秒，平均 TPOT 为 3 毫秒。") == (
        "平均首词元等待时间为 20 毫秒，平均每个输出词元耗时为 3 毫秒。"
    )
    claim = paragraph("在该长提示下，TTFT 缩短约 2.2%。")
    assert "推算" in reader_field_issue("effects_and_limits", claim, source)
    for reading in ("2.2%", "百分之二点二"):
        claim = f"在该长提示下，首字等待缩短约{reading}。"
        assert "推算" in reader_field_issue("effects_and_limits", claim, source)
        assert "推算" in reader_field_issue("problem", claim, iter(source))
        assert reader_field_issue("effects_and_limits", "据前向测量推算，" + claim, source) is None
    assert reader_field_issue("effects_and_limits", "实测单个分块约省 5.7 毫秒。", source)


def test_reader_overview_uses_approved_titles_without_rewriting_their_objects():
    entries = [
        {"title": "修正编码器的图回放查询长度", "optimization": "改用批次声明的最大查询长度。"},
        {"title": "为编码器图回放保留输出副本", "optimization": "复制单分片输出。"},
        {"title": "休眠时允许保留外部缓存", "optimization": "增加保留开关。"},
        {"title": "恢复流式请求前重建缓存键", "optimization": "恢复前重建缓存键。"},
    ]
    result = ModelGenerator(None).summarize_reader(entries)
    assert result == (
        "计算图捕获与回放方面，修正编码器的图回放查询长度，改用批次声明的最大查询长度。"
        "相关改动还包括为编码器图回放保留输出副本。\n\n"
        "缓存交接与复用方面，休眠时允许保留外部缓存、恢复流式请求前重建缓存键。"
    )

    class CachedModel(ModelGenerator):
        def summarize(self, entries):
            return "手工归纳缓存。"

    assert CachedModel(None).summarize_reader(entries) == result


def test_reader_summary_writes_from_all_displayed_entries_and_checks_attribution(monkeypatch):
    entries = [
        {
            "title": "减少缓存复制",
            "problem": "已有缓存反复传输。实测耗时为 30 毫秒。",
            "optimization": "只传缺失块。",
        },
        {
            "title": "减少启动等待",
            "problem": "启动时执行重复剖析。",
            "optimization": "跳过多余剖析。",
        },
        {
            "title": "减少解码同步",
            "problem": "每步从设备读回长度。",
            "optimization": "在设备上直接使用长度。仅在超过 24K 时用 GBSA。长度为 1024 个词元时切换路径。",
        },
    ]
    text = "缓存传输只发缺失的块，解码直接使用设备上已有的长度。\n\n启动也跳过了一次重复剖析。"
    generator = ModelGenerator(object())

    drafts = []

    def generate(prompt, payload, *_args, **kwargs):
        if prompt == "summary":
            assert payload["entries"] == [
                {**entries[0], "problem": "已有缓存反复传输。"},
                entries[1],
                {**entries[2], "optimization": "在设备上直接使用长度。"},
            ]
            drafts.append(kwargs["correction"])
            if len(drafts) == 1:
                return json.dumps(
                    {"paragraphs": ["长度为 1024 个词元时切换路径，启动时省去一次剖析。"]}
                )
            assert "精确门槛" in drafts[-1]
            return json.dumps({"paragraphs": [text.replace("\n", "\\n")]})
        assert prompt == "summary_review"
        assert len(payload["sources"]) == len(entries)
        assert list(payload["claims"].values()) == text.split("\n\n")
        return json.dumps(
            {
                key: {
                    "source_fact": "分别减少复制、剖析和读回",
                    "claim_fact": paragraph,
                    "ok": True,
                    "source_ids": ["s1", "s2", "s3"],
                    "correction": "",
                }
                for key, paragraph in payload["claims"].items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.summarize_reader(entries) == text
    assert [row["text"] for row in generator.reader_summary_review] == text.split("\n\n")


def test_reader_overview_replaces_an_overlapping_theme_with_a_distinct_one():
    from sage_vllm_daily.daily_report.overview import select_themes

    entries = [
        {"title": title}
        for title in (
            "修正编码器图回放查询长度",
            "减少计算图回放次数",
            "隔离图回放缓冲区",
            "移除结构化输出模块的启动依赖",
            "暂停时选择保留外部缓存",
            "恢复请求前重建卸载键",
        )
    ]
    assert select_themes(entries, [entries[:2], entries[2:4]]) == [entries[:2], entries[4:]]


@pytest.mark.parametrize("wrap_claims", (False, True))
def test_reader_overview_drafts_from_the_full_day_in_one_source_bound_step(
    monkeypatch, wrap_claims
):
    generator = ModelGenerator(object())
    generator.source_bound_overview = True
    entries = [
        {
            "title": f"第 {index} 类请求复用准备结果",
            "problem": "每轮重复准备相同的数据。",
            "optimization": "缓存不变部分并在后续请求直接复用。",
            "method_excerpts": [f"Exact source {index}."],
        }
        for index in range(9)
    ]
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append(prompt)
        if prompt == "summary_day":
            assert len(payload["entries"]) == len(entries)
            assert all("method_excerpts" not in entry for entry in payload["entries"].values())
            return json.dumps(
                {
                    "first": {
                        "lead": "多项工作都在减少每轮请求中的重复准备",
                        "source_ids": ["s1", "s9"],
                        "examples": [
                            {"source_id": "s9", "text": "后续请求直接复用先前准备好的不变数据"}
                        ],
                    },
                    "second": None,
                }
            )
        assert prompt == "summary_bound_review" and list(payload["sources"]) == ["s1", "s9"]
        assert "method_excerpts" not in payload
        verdict = {
            key: {
                "source_fact": text,
                "claim_fact": text,
                "ok": True,
                "source_ids": payload["source_notes"][key],
            }
            for key, text in payload["claims"].items()
        }
        return json.dumps({"claims": verdict} if wrap_claims else verdict)

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.summarize_reader(entries).startswith("多项工作都在减少每轮请求中的重复准备。")
    assert calls == ["summary_day", "summary_bound_review"]


def test_reader_overview_keeps_exact_transfer_counts_and_tuning_ranges_in_the_body():
    from sage_vllm_daily.daily_report.overview import implementation_detail

    assert implementation_detail("每组传输量从 514 个 BF16 值降到 130 个。")
    assert implementation_detail("扩大预热候选块尺寸至 16 到 256。")
    assert implementation_detail("按队列深度 8 决定是否发起异步搬运。")
    assert not implementation_detail("先做投影再合并，减少每组需要传输的数据。")
    assert not implementation_detail("扩大预热覆盖，避免服务期间临时编译。")


def test_reader_overview_checks_and_displays_the_same_terminology_as_the_body(monkeypatch):
    generator = ModelGenerator(object())
    generator.source_bound_overview = True
    entries = [{"title": "减少推测解码中的重复计算", "optimization": "复用已计算的候选结果。"}]

    def generate(prompt, payload, *_args, **_kwargs):
        if prompt == "summary_day":
            return json.dumps(
                {
                    "first": {
                        "lead": "当天的改动减少了投机解码中的重复计算",
                        "source_ids": ["s1"],
                        "examples": [
                            {"source_id": "s1", "text": "投机解码时直接复用已经算好的候选结果"}
                        ],
                    },
                    "second": None,
                }
            )
        assert "推测解码" in payload["claims"]["theme_1"]
        assert "推测解码" in payload["claims"]["example_1_1"]
        return json.dumps(
            {
                key: {
                    "source_fact": text,
                    "claim_fact": text,
                    "ok": True,
                    "source_ids": payload["source_notes"][key],
                }
                for key, text in payload["claims"].items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    summary = generator.summarize_reader(entries)
    assert summary.count("推测解码") == 2 and "投机解码" not in summary
    assert generator.reader_summary_review[0]["text"] == summary


def test_reader_overview_cannot_use_other_pr_evidence_for_an_example(monkeypatch):
    generator = ModelGenerator(object())
    generator.source_bound_overview = True
    entries = [
        {"title": "跳过已有缓存块的传输", "optimization": "发送端只传输缺失的缓存块。"},
        {"title": "复用暂停前的缓存", "optimization": "恢复时先查找仍在外部保存的缓存。"},
    ]
    reviews = []

    def generate(prompt, payload, identity, **kwargs):
        if prompt == "summary_day":
            assert list(payload["entries"]) == ["s1", "s2"]
            return json.dumps(
                {
                    "first": {
                        "lead": "两项改动都让已有缓存继续发挥作用",
                        "source_ids": ["s1", "s2"],
                        "examples": [
                            {"source_id": "s1", "text": "发送端只传输接收端缺失的缓存块"},
                            {"source_id": "s2", "text": "请求恢复时可以回读原先保存的缓存"},
                        ],
                    },
                    "second": None,
                }
            )
        assert prompt == "summary_bound_review" and kwargs["role"] == "review"
        assert payload["source_notes"]["example_1_1"] == ["s1"]
        reviews.append(payload)
        return json.dumps(
            {
                key: {
                    "source_fact": text,
                    "claim_fact": text,
                    "ok": True,
                    "source_ids": ["s2"]
                    if len(reviews) == 1 and key == "example_1_1"
                    else payload["source_notes"][key],
                }
                for key, text in payload["claims"].items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    summary = generator.summarize_reader(entries)
    assert len(reviews) == 2
    assert summary.startswith("两项改动都让已有缓存继续发挥作用。")
    assert generator.reader_summary_review[0]["examples"][0]["source_id"] == "s1"


@pytest.mark.parametrize(
    "method_suffix,effect,shortened",
    [
        (
            "在张量并行8路下，分块耗时从约44.2毫秒降到约6.1毫秒；"
            "并发32时首字延迟从1981毫秒降到829毫秒。",
            "在所测模型的TP8形状下，分块耗时由约44.2毫秒降至约6.1毫秒；"
            "服务实测并发32时首字延迟由1981毫秒降至829毫秒。",
            True,
        ),
        (
            "目标形状上内核比库默认实现快一点二到一点九倍；未启用推测解码时单并发输出吞吐提升百分之八点一。",
            "目标形状内核比库默认实现快一点二到一点九倍，未启用推测解码时单并发输出吞吐提升百分之八点一。",
            True,
        ),
        (
            "每层解码注意力步骤快 1.4 至 2.15 倍，该结果在双卡和四卡张量并行下成立。",
            "所测每层解码注意力步骤快 1.4 至 2.15 倍。",
            False,
        ),
        (
            "并发 8 时首字延迟由 28 毫秒降至 16 毫秒。",
            "并发 1 时首字延迟由 28 毫秒降至 16 毫秒。",
            False,
        ),
        (
            "实测分块耗时从 7 毫秒降至 4 毫秒，超过范围仍保留原分块。",
            "实测分块耗时从 7 毫秒降至 4 毫秒，超过范围仍保留原分块。",
            False,
        ),
    ],
)
def test_reader_method_drops_only_repeated_measured_sentences(method_suffix, effect, shortened):
    from sage_vllm_daily.daily_report.reader import method_without_repeated_readings

    method = "按输入形状选更小的分块，减少无效计算。"
    fields = {
        "title_zh": "减少无效计算",
        "problem": "原分块在小输入时会多做工作。",
        "optimization": method + method_suffix,
        "effects_and_limits": effect,
    }
    assert method_without_repeated_readings(fields, ()) == (
        method if shortened else fields["optimization"]
    )


def test_overview_review_receives_scope_cues_only_from_each_claims_allowed_sources(monkeypatch):
    generator = ModelGenerator(None)
    claims = {
        "example_1": "选用新路径时可减少搬运",
        "example_2": "核算开销以降低启动风险",
        "example_3": "修复后未能复现旧问题",
    }
    sources = {
        "s1": "新增可选开关，开启后跳过重复搬运。旧路径仍保留。",
        "s2": "此前的启动失败未能在主线复现，改动降低启动风险。",
        "s3": "旧版出现启动失败，修复后未能复现。",
    }
    notes = {claim: [source] for claim, source in zip(claims, sources, strict=True)}

    def review(prompt, payload, *_args, **kwargs):
        assert prompt == "summary_bound_review"
        assert "boundary_cues" in kwargs["correction"]
        assert payload["boundary_cues"] == {
            "example_1": [
                {"kind": "opt_in", "source_id": "s1", "quote": sources["s1"].split("。")[0] + "。"}
            ],
            "example_2": [{"kind": "unreproduced", "source_id": "s2", "quote": sources["s2"]}],
        }
        return json.dumps(
            {
                key: {
                    "source_fact": claim,
                    "claim_fact": claim,
                    "ok": True,
                    "source_ids": notes[key],
                }
                for key, claim in claims.items()
            }
        )

    monkeypatch.setattr(generator, "_generate", review)
    assert (
        generator._fact_check(
            "test",
            claims,
            sources,
            source_notes=notes,
            prompt="summary_bound_review",
        )
        == claims.keys()
    )


@pytest.mark.parametrize("drops_rejected_example", [False, True])
def test_reader_overview_retains_supported_actions_when_a_retry_still_fails(
    monkeypatch, drops_rejected_example
):
    generator = ModelGenerator(object())
    generator.source_bound_overview = True
    entries = [
        {"title": "复用请求准备结果", "optimization": "将不变的数据保存在缓存中。"},
        {"title": "减少请求重复查询", "optimization": "只在设备拓扑变化时重新查询。"},
    ]
    retained = "后续请求可复用已准备好的不变数据"
    unsupported = "所有部署都可以取消通信同步步骤"
    calls = []
    reviews = []

    def generate(prompt, payload, *_args, **_kwargs):
        calls.append(prompt)
        if prompt == "summary_day":
            if reviews:
                assert payload["verified_examples"] == {
                    "first": [{"source_id": "s1", "text": retained}],
                }
                if drops_rejected_example:
                    return json.dumps(
                        {
                            "first": {
                                "lead": "当天的改动减少了请求准备中的重复工作",
                                "source_ids": ["s1"],
                                "examples": [{"source_id": "s1", "text": retained}],
                            },
                            "second": None,
                        }
                    )
            return json.dumps(
                {
                    "first": {
                        "lead": "当天的改动减少了请求准备中的重复工作",
                        "source_ids": ["s1", "s2"],
                        "examples": [
                            {"source_id": "s1", "text": retained},
                            {"source_id": "s2", "text": unsupported},
                        ],
                    },
                    "second": None,
                }
            )
        reviews.append(set(payload["claims"]))
        return json.dumps(
            {
                key: {
                    "source_fact": text,
                    "claim_fact": text,
                    "ok": key != "example_1_2",
                    "source_ids": payload["source_notes"][key],
                }
                for key, text in payload["claims"].items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    summary = generator.summarize_reader(entries)
    assert retained in summary and unsupported not in summary
    assert generator.reader_summary_review[0]["examples"] == [{"source_id": "s1", "text": retained}]
    assert generator.fallbacks[-1]["reason"] == "summary_verified_subset"
    assert calls[:3] == ["summary_day", "summary_bound_review", "summary_day"]
    assert reviews[0] == {"theme_1", "example_1_1", "example_1_2"}
    if drops_rejected_example:
        assert len(calls) == 3 and len(reviews) == 1
    else:
        assert calls[3:] == ["summary_bound_review"]
        assert reviews[1:] == [{"theme_1", "example_1_2"}]


def test_reader_overview_can_open_with_a_retained_second_theme(monkeypatch):
    generator = ModelGenerator(object())
    generator.source_bound_overview = True
    entries = [
        {"title": "缩短启动时间", "optimization": "推迟加载无需预热的组件。"},
        {"title": "复用请求缓存", "optimization": "将不变部分保存在缓存中。"},
    ]

    def generate(prompt, payload, *_args, **_kwargs):
        if prompt == "summary_day":
            return json.dumps(
                {
                    "first": {
                        "lead": "多处改动都缩短了服务的启动时间",
                        "source_ids": ["s1"],
                        "examples": [
                            {"source_id": "s1", "text": "把不参与预热的组件留到需要时再加载"}
                        ],
                    },
                    "second": {
                        "lead": "另一条主线是减少重复准备",
                        "source_ids": ["s2"],
                        "examples": [
                            {"source_id": "s2", "text": "后续请求可复用已准备好的不变数据"}
                        ],
                    },
                }
            )
        return json.dumps(
            {
                key: {
                    "source_fact": text,
                    "claim_fact": text,
                    "ok": key in {"theme_2", "example_2_1"},
                    "source_ids": payload["source_notes"][key],
                }
                for key, text in payload["claims"].items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.summarize_reader(entries).startswith("本日重点之一是减少重复准备。")
    assert generator.reader_summary_review[0]["source_ids"] == ["s2"]


@pytest.mark.parametrize("approved_first_lead", (True, False))
def test_reader_overview_keeps_verified_actions_when_group_claims_are_rejected(
    monkeypatch, approved_first_lead
):
    generator = ModelGenerator(object())
    generator.source_bound_overview = True
    entries = [
        {"title": "复用未变的数据", "optimization": "先缓存不变数据，后续请求直接复用。"},
        {"title": "按实际批次分配资源", "optimization": "只为活跃请求分配临时空间。"},
        {"title": "清除失败请求的记录", "optimization": "请求失败时回收临时记录。"},
    ]
    kept = {"s1": "后续请求直接复用先前缓存的不变数据", "s2": "只为当前活跃的请求分配临时空间"}
    invalid = "只要出现失败请求就会清空整个缓存"
    first_lead = "准备结果开始跨请求保留和重复使用"
    second_lead = "所有改动都能缩短短输入请求的等待"

    def generate(prompt, payload, *_args, **_kwargs):
        if prompt == "summary_day":
            return json.dumps(
                {
                    "first": {
                        "lead": first_lead,
                        "source_ids": ["s1"],
                        "examples": [{"source_id": "s1", "text": kept["s1"]}],
                    },
                    "second": {
                        "lead": second_lead,
                        "source_ids": ["s2", "s3"],
                        "examples": [
                            {"source_id": "s2", "text": kept["s2"]},
                            {"source_id": "s3", "text": invalid},
                        ],
                    },
                }
            )
        return json.dumps(
            {
                key: {
                    "source_fact": text,
                    "claim_fact": text,
                    "ok": key in {"example_1_1", "example_2_1"}
                    or (approved_first_lead and key == "theme_1"),
                    "source_ids": payload["source_notes"][key],
                }
                for key, text in payload["claims"].items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    summary = generator.summarize_reader(entries)
    assert all(action in summary for action in kept.values())
    assert (first_lead in summary) == approved_first_lead
    assert second_lead not in summary and invalid not in summary
    assert len(summary.split("\n\n")) == 2
    assert generator.reader_summary_review[1]["source_ids"] == ["s2"]
    assert generator.reader_summary_review[1]["lead_verified"] is False
    assert generator.fallbacks[-1]["reason"] == "summary_verified_actions"


def test_reader_overview_retry_keeps_the_checked_theme_and_reviews_only_the_replacement(
    monkeypatch,
):
    generator = ModelGenerator(object())
    generator.source_bound_overview = True
    entries = [
        {"title": "复用未变的数据", "optimization": "先缓存不变数据，后续请求直接复用。"},
        {"title": "按需释放缓存", "optimization": "到达存储上限时优先清理已替换的旧缓存。"},
    ]
    first = {
        "lead": "第一项变化减少了请求准备中的重复工作",
        "source_ids": ["s1"],
        "examples": [{"source_id": "s1", "text": "后续请求直接复用已缓存的不变数据"}],
    }
    second = {
        "lead": "另一条主线是按实际压力管理缓存",
        "source_ids": ["s2"],
        "examples": [{"source_id": "s2", "text": "到达存储上限时优先清理已替换的旧缓存"}],
    }
    drafts, reviewed = [], []

    def generate(prompt, payload, *_args, **_kwargs):
        if prompt == "summary_day":
            if not drafts:
                drafts.append(True)
                return json.dumps({"first": first, "second": second})
            assert payload["approved_paragraphs"]["first"]["examples"] == first["examples"]
            assert (
                payload["review_feedback"]["example_2_1"]["draft"] == second["examples"][0]["text"]
            )
            return json.dumps({"first": {"lead": "被模型重写的前一段"}, "second": second})
        reviewed.append(set(payload["claims"]))
        return json.dumps(
            {
                key: {
                    "source_fact": text,
                    "claim_fact": text,
                    "ok": len(reviewed) > 1 or key != "example_2_1",
                    "source_ids": payload["source_notes"][key],
                }
                for key, text in payload["claims"].items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    summary = generator.summarize_reader(entries)
    assert first["lead"] in summary and second["lead"] in summary
    assert reviewed == [
        {"theme_1", "example_1_1", "theme_2", "example_2_1"},
        {"theme_2", "example_2_1"},
    ]


@pytest.mark.parametrize("replacement_only", [False, True])
def test_reader_overview_preserves_verified_lead_when_only_an_example_needs_scope_repair(
    monkeypatch, replacement_only
):
    generator = ModelGenerator(object())
    generator.source_bound_overview = True
    entries = [
        {
            "title": "按输入形状选调优配置",
            "optimization": "设备和输入形状匹配时自动选用内核调优配置。",
        },
        {
            "title": "将调优路径扩展到八路并行",
            "problem": "八路张量并行原来使用通用内核。",
            "optimization": "调优内核从四路扩展到八路并行。gfx942 仍限四路。",
            "method_excerpts": [
                "Use the tuned kernel at TP8.\n- gfx950 only;\n- gfx942 still builds TP4 only;"
            ],
        },
    ]
    lead = "给符合条件的部署扩大内核调优覆盖"
    drift = "扩大了预热覆盖，减少服务期间临时编译"
    kept = {"source_id": "s1", "text": "设备和输入形状匹配时自动选用内核调优配置"}
    before = {"source_id": "s2", "text": "八路并行也采用现有调优内核，四路路径保持原样"}
    repaired = {"source_id": "s2", "text": "在 gfx950 上，八路张量并行也采用现有调优内核"}
    reworded = {"source_id": "s1", "text": "匹配设备与输入形状时沿用调优配置"}
    reviews = []

    def generate(prompt, payload, *_args, **_kwargs):
        if prompt == "summary_day":
            if not reviews:
                row = {"lead": lead, "source_ids": ["s1", "s2"], "examples": [kept, before]}
            else:
                assert payload["verified_examples"] == {"first": [kept]}
                assert payload["review_feedback"]["example_1_2"]["source_ids"] == ["s2"]
                assert "gfx950" in payload["review_feedback"]["example_1_2"]["issue"]
                row = {"lead": drift, "source_ids": ["s2"], "examples": [repaired]}
                if not replacement_only:
                    row["source_ids"].append("s1")
                    row["examples"].append(reworded)
            return json.dumps({"first": row, "second": None})
        assert prompt == "summary_bound_review"
        reviews.append(payload["claims"])
        assert payload["source_notes"]["theme_1"] == ["s1", "s2"]
        return json.dumps(
            {
                key: {
                    "source_fact": text,
                    "claim_fact": text,
                    "ok": text != drift,
                    "source_ids": payload["source_notes"][key],
                }
                for key, text in payload["claims"].items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    summary = generator.summarize_reader(entries)
    assert summary == f"{lead}。{kept['text']}。{repaired['text']}。"
    assert reviews == [
        {"theme_1": lead, "example_1_1": kept["text"]},
        {"theme_1": lead, "example_1_2": repaired["text"]},
    ]
    assert generator.reader_summary_review[0]["examples"] == [kept, repaired]
    assert not generator.fallbacks


def test_overview_repairs_only_the_lead_when_all_examples_are_verified(monkeypatch):
    generator = ModelGenerator(object())
    generator.source_bound_overview = True
    entries = [
        {"title": "复用请求数据", "optimization": "缓存不变的请求准备结果。"},
        {"title": "推迟申请临时内存", "optimization": "只为当前活跃请求申请内存。"},
        {"title": "回收已退出请求", "optimization": "请求退出后释放临时记录。"},
    ]
    first = {
        "lead": "减少相同请求的重复准备工作",
        "source_ids": ["s1"],
        "examples": [{"source_id": "s1", "text": "后续请求复用不变的准备结果"}],
    }
    second = {
        "lead": "所有改动都减少了计算次数",
        "source_ids": ["s2", "s3"],
        "examples": [{"source_id": "s2", "text": "只为当前活跃请求申请临时内存"}],
    }
    replacement = "临时内存按活跃请求分配"
    reviews = []

    def generate(prompt, payload, *_args, **_kwargs):
        if prompt == "summary_day":
            if not reviews:
                return json.dumps({"first": first, "second": second})
            assert payload["lead_only"] == ["second"]
            assert list(payload["entries"]) == ["s2"]
            assert payload["verified_examples"] == {"second": second["examples"]}
            return json.dumps(
                {
                    "first": None,
                    "second": {
                        "lead": replacement,
                        "source_ids": ["s3"],
                        "examples": first["examples"],
                    },
                }
            )
        reviews.append(set(payload["claims"]))
        if len(reviews) > 1:
            assert payload["source_notes"] == {"theme_2": ["s2"]}
            assert set(payload["sources"]) == {"s2"}
        return json.dumps(
            {
                key: {
                    "source_fact": text,
                    "claim_fact": text,
                    "ok": len(reviews) > 1 or key != "theme_2",
                    "source_ids": payload["source_notes"][key],
                }
                for key, text in payload["claims"].items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    summary = generator.summarize_reader(entries)
    assert first["lead"] in summary and replacement in summary and second["lead"] not in summary
    assert generator.reader_summary_review[1]["examples"] == second["examples"]
    assert reviews == [{"theme_1", "example_1_1", "theme_2", "example_2_1"}, {"theme_2"}]


@pytest.mark.parametrize("supports_new_theme", [True, False])
def test_overview_can_choose_new_examples_after_a_lead_repair_fails(
    monkeypatch, supports_new_theme
):
    generator = ModelGenerator(object())
    generator.source_bound_overview = True
    entries = [
        {"title": "复用请求准备结果", "optimization": "缓存不变的请求准备结果。"},
        {"title": "缩短启动准备", "optimization": "只加载会用于预热的组件。"},
        {"title": "只传输缺失的缓存块", "optimization": "发送端只传接收端缺失的缓存块。"},
        {"title": "避免重复搬运索引", "optimization": "直接在使用设备上整理索引，省去一次拷贝。"},
    ]
    first = {
        "lead": "减少相同请求的重复准备工作",
        "source_ids": ["s1"],
        "examples": [{"source_id": "s1", "text": "后续请求复用不变的准备结果"}],
    }
    wrong = {
        "lead": "这些改动都缩短了模型启动时间",
        "source_ids": ["s2", "s3"],
        "examples": [
            {"source_id": "s2", "text": "启动时只加载会用于预热的组件"},
            {"source_id": "s3", "text": "发送端只传接收端缺失的缓存块"},
        ],
    }
    replacement = {
        "lead": "多项改动让数据少搬运一次",
        "source_ids": ["s3", "s4"],
        "examples": [
            wrong["examples"][1],
            {"source_id": "s4", "text": "在使用索引的设备上直接完成整理"},
        ],
    }
    reviewed = []
    drafts = []

    def generate(prompt, payload, identity, **kwargs):
        if prompt == "summary_day":
            drafts.append(identity)
            if len(drafts) == 1:
                return json.dumps({"first": first, "second": wrong})
            assert payload["approved_paragraphs"]["first"]["examples"] == first["examples"]
            if len(drafts) == 2:
                assert payload["lead_only"] == ["second"]
                assert set(payload["entries"]) == {"s2", "s3"}
                return json.dumps({"first": None, "second": {"lead": wrong["lead"]}})
            assert identity == "daily-summary:bound:reselect"
            assert "lead_only" not in payload and "verified_examples" not in payload
            assert list(payload["entries"]) == ["s1", "s2", "s3", "s4"]
            return json.dumps({"first": {}, "second": replacement})
        reviewed.append(set(payload["claims"]))
        return json.dumps(
            {
                key: {
                    "source_fact": text,
                    "claim_fact": text,
                    "source_ids": payload["source_notes"][key],
                    "ok": key != "theme_2" or (len(reviewed) == 3 and supports_new_theme),
                }
                for key, text in payload["claims"].items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    summary = generator.summarize_reader(entries)
    assert first["lead"] in summary and wrong["lead"] not in summary
    assert (replacement["lead"] in summary) is supports_new_theme
    assert len(drafts) == 3
    assert reviewed[1:] == [{"theme_2"}, {"theme_2", "example_2_2"}]
    assert generator.reader_summary_review[1].get("lead_verified", True) is supports_new_theme
    assert bool(generator.fallbacks) is not supports_new_theme


def test_reader_overview_does_not_confuse_checkpoint_name_prefixes_with_cache_reuse():
    from sage_vllm_daily.daily_report.overview import select_themes

    entries = [
        {"title": title}
        for title in (
            "为 FP8 跳过检查增加后缀回退以修复嵌套前缀",
            "在跨编码器缓存命中时跳过重复视觉编码",
            "按缓存组传输键值状态",
        )
    ]
    assert select_themes(entries, [entries[:2]], limit=1) == [entries[1:]]


@pytest.mark.parametrize("mixed_theme", [False, True])
def test_reader_overview_preserves_a_planned_independent_highlight(mixed_theme):
    class Planned(ModelGenerator):
        def _generate(self, prompt, payload, identity, **kwargs):
            assert prompt == "summary_plan" and payload["allow_singleton"]
            lead = ["e9", "e7", "e8"] if mixed_theme else ["e9"]
            return json.dumps({"themes": [lead, ["e1", "e2"]]})

    entries = [{"title": f"修正第 {index} 种视频输入形状"} for index in range(8)]
    entries.append({"title": "同机传输启用直连句柄以保留高速互联"})
    summary = Planned(None).summarize_reader(entries)
    lead, secondary = summary.split("\n\n")
    assert entries[8]["title"] in lead
    assert all(entry["title"] in secondary for entry in entries[:2])


def test_failed_analysis_can_use_its_own_archive_without_promoting_card():
    from sage_vllm_daily.contracts.daily_report import PRCandidate
    from sage_vllm_daily.daily_report.production import pending_display_card
    from sage_vllm_daily.daily_report.reader import apply_reader_projection

    batch, _ = fixture()
    batch.cards = []
    candidate = PRCandidate(repository="vllm-project/vllm", pr_number=100, title="Cache transfer")
    pending = pending_display_card(candidate=candidate)
    batch.pending_cards = [pending]
    valid = {
        "title_zh": "只传输缺失的缓存块",
        "problem": "工作进程会复制整份缓存。",
        "optimization": "只复制接收端缺失的缓存块。",
        "effects_and_limits": "接收端已有的缓存块可直接复用。",
    }
    assert (
        apply_reader_projection(batch, {}, {}, lambda *_: valid)[pending.card_id]["sources"] == []
    )
    assert not apply_reader_projection(
        batch,
        {},
        {"github:pull:vllm-project/vllm:100": {"body": "Copy only missing blocks."}},
        lambda *_: valid,
    )
    assert pending.needs_review and pending.content.reader_checked
    assert pending.content.effects_and_limits == valid["effects_and_limits"]


@pytest.mark.parametrize("malformed_first", [None, "fields", "display_spans", "after_repair"])
def test_reader_delivery_repairs_missing_boundary_and_binds_the_final_fields(
    monkeypatch, malformed_first
):
    from sage_vllm_daily.daily_report.reader_delivery import replay_reader_review

    quote = "Copy only missing blocks. The test did not cover multiple hosts."
    sources = {"archive:body": quote}
    draft = {
        "title_zh": "只传输缺失的缓存块",
        "problem": "接收端会反复收到已有缓存块。",
        "optimization": "发送端只传输接收端缺失的缓存块。",
        "effects_and_limits": "接收端可复用已经保存的缓存块。",
    }
    revised = "接收端可复用已保存的缓存块，本次验证只覆盖单机。"
    gen = ModelGenerator(None)
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append(prompt)
        if malformed_first == "fields" and len(calls) == 1:
            return "{}"
        if prompt == "reader_edit":
            assert payload["requested"] == ["effects_and_limits"]
            assert payload["approved"] == {
                k: v for k, v in draft.items() if k != "effects_and_limits"
            }
            return json.dumps({"effects_and_limits": [revised]})
        assert kwargs["role"] == "review"
        assert payload["sources"]["s1"] == {"p1": quote}
        cited = ["p1"]
        reply = {
            "fields": {k: {"ok": True, "note": "", "citations": cited} for k in draft},
            "key_facts": [
                {
                    "kind": "result",
                    "present": True,
                    "fact": "已有块可复用",
                    "citations": cited,
                    "display_quote": payload["fields"]["effects_and_limits"],
                },
                {
                    "kind": "boundary",
                    "present": payload["fields"]["effects_and_limits"] == revised,
                    "fact": "验证只覆盖单机",
                    "citations": cited,
                    "display_quote": "本次验证只覆盖单机",
                },
            ],
        }
        if malformed_first == "display_spans":
            if len(calls) == 1:
                reply["key_facts"][0]["display_refs"] = ["d3", "d4"]
            if len(calls) == 2:
                assert "不同栏或不相邻" in kwargs["correction"]
        if malformed_first == "after_repair":
            if identity.endswith(":recheck"):
                reply["key_facts"][0]["citations"] = ["p9"]
            if identity.endswith(":recheck:protocol-retry"):
                assert payload["fields"]["effects_and_limits"] == revised
                assert "引文编号必须出现在本次 sources 中" in kwargs["correction"]
        return json.dumps(reply)

    monkeypatch.setattr(gen, "_generate", generate)
    final, review = gen.audit_reader_entry("one", draft, sources)
    assert review["status"] == "verified" and review["initial"]["status"] == "needs_revision"
    assert final == {**draft, "effects_and_limits": revised}
    assert calls == (
        ["reader_delivery_review"] * (1 + (malformed_first in {"fields", "display_spans"}))
        + ["reader_edit"]
        + ["reader_delivery_review"] * (1 + (malformed_first == "after_repair"))
    )
    replay_reader_review(review, final, sources)
    with pytest.raises(ValueError, match="different evidence or final prose"):
        replay_reader_review(review, draft, sources)
    review["fields"]["optimization"]["citations"][0]["end"] -= 1
    with pytest.raises(ValueError, match="invalid source anchor"):
        replay_reader_review(review, final, sources)


def test_reader_delivery_binds_numbered_draft_sentences_without_retyping_them():
    from sage_vllm_daily.daily_report.reader_delivery import (
        bind_reader_review,
        display_passages,
        replay_reader_review,
        review_passages,
    )

    fields = {
        "title_zh": "恢复流水线并行启动",
        "problem": "部分模型在启动阶段失败。",
        "optimization": "统一传递各级提取的中间状态。",
        "effects_and_limits": "流水线并行度为二时，接受长度与单级运行基本一致。仅在本地两张卡验证。",
    }
    sources = {"body": "Two local GPUs. PP2 starts and has matching acceptance length."}
    _, catalog = review_passages(sources)
    display, _ = display_passages(fields)
    result_id, boundary_id = [
        key for key, row in display.items() if row["field"] == "effects_and_limits"
    ]
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": "PP2 接受长度与 PP1 基本一致。",
                "display_refs": [result_id],
                "citations": ["p1"],
            },
            {
                "kind": "boundary",
                "present": True,
                "fact": "只做了本地两卡验证。",
                "display_refs": [boundary_id],
                "citations": ["p1"],
            },
        ],
    }
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["status"] == "verified"
    assert receipt["key_facts"][0]["display_quote"] == display[result_id]["text"]
    replay_reader_review(receipt, fields, sources)
    reply["key_facts"][0]["display_refs"] = [result_id, result_id]
    with pytest.raises(ValueError, match="unknown_display_span"):
        bind_reader_review(reply, fields, sources, catalog=catalog)
    reply["key_facts"][0]["display_refs"] = ["d2", result_id]
    with pytest.raises(ValueError, match="disjoint_display_spans"):
        bind_reader_review(reply, fields, sources, catalog=catalog)


def test_reader_accepts_a_source_group_only_when_it_identifies_one_passage():
    from sage_vllm_daily.daily_report.reader_delivery import bind_reader_review, review_passages

    sources = {
        "body": "The old run failed.\n\nThe new run passed.",
        "diff": "Return the cached tensor directly.",
    }
    fields = {
        "title_zh": "复用已有张量",
        "problem": "旧路径读取张量时失败。",
        "optimization": "直接返回已有张量。",
        "effects_and_limits": "新路径验证通过。",
    }
    reply = {
        "fields": {key: {"ok": True, "citations": ["s2", "p3"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": fields["effects_and_limits"],
                "display_refs": ["d4"],
                "citations": ["p2"],
            }
        ],
    }
    _, catalog = review_passages(sources)
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["fields"]["optimization"]["citations"] == [catalog["p3"]]
    reply["fields"]["optimization"]["citations"] = ["s1"]
    with pytest.raises(ValueError, match="unknown_span"):
        bind_reader_review(reply, fields, sources, catalog=catalog)


def test_reader_rewrites_an_effect_that_only_repeats_the_method(monkeypatch):
    from sage_vllm_daily.daily_report.reader import repeated_effect
    from sage_vllm_daily.daily_report.reader_delivery import (
        bind_reader_review,
        replay_reader_review,
        review_passages,
    )

    generator = ModelGenerator(None)
    source = {
        "body": "Direct updates reuse the existing memory. Partial writes cannot be used until a full update ends."
    }
    effect = "直接更新复用现有内存。默认仍走原有路径。"
    distinct = "只有写完整份数据并收尾后，更新后的权重才可使用。"
    fields = {
        "title_zh": "复用在线权重内存",
        "problem": "旧路径每次更新都要重新申请权重内存。",
        "optimization": "新增可选直接更新复用现有内存。默认仍走原有路径。",
        "effects_and_limits": effect,
    }

    def review(text):
        return {
            "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
            "key_facts": [
                {
                    "kind": "result",
                    "present": True,
                    "fact": text,
                    "display_quote": text,
                    "citations": ["p1"],
                }
            ],
        }

    _, catalog = review_passages(source)
    old = bind_reader_review(review(effect), fields, source, catalog=catalog)
    assert old["status"] == "needs_revision" and not old["fields"]["effects_and_limits"]["ok"]
    old["status"] = "verified"
    old["fields"]["effects_and_limits"]["ok"] = True
    with pytest.raises(ValueError, match="entire effect"):
        replay_reader_review(old, fields, source, current_provenance_check=True)
    assert not repeated_effect({**fields, "effects_and_limits": effect + distinct})
    assert not repeated_effect(
        {
            **fields,
            "optimization": "改用新路径。设备测试通过。",
            "effects_and_limits": "设备测试通过。",
        }
    )

    def generate(prompt, payload, identity, **kwargs):
        if prompt == "reader_edit":
            assert payload["requested"] == ["effects_and_limits"]
            assert payload["approved"]["optimization"] == fields["optimization"]
            return json.dumps({"effects_and_limits": [effect, distinct]})
        return json.dumps(review(payload["fields"]["effects_and_limits"]))

    monkeypatch.setattr(generator, "_generate", generate)
    final, receipt = generator.audit_reader_entry("repeated-effect", fields, source)
    assert final == {**fields, "effects_and_limits": distinct}
    assert receipt["status"] == "verified"


def test_reader_requires_the_method_to_explain_an_explicit_execution_move(monkeypatch):
    from sage_vllm_daily.daily_report.reader import missing_execution_destination
    from sage_vllm_daily.daily_report.reader_delivery import (
        bind_reader_review,
        replay_reader_review,
        review_passages,
    )

    sources = {
        "change": "The V2 runner selects candidates on the GPU. V1 still uses the host implementation.",
        "config": "The default limit is reduced on both runners.",
    }
    fields = {
        "title_zh": "将候选匹配迁至 GPU",
        "problem": "主机上匹配候选时需要跨设备同步。",
        "optimization": "减少两个执行器的默认候选数量。",
        "effects_and_limits": "新版候选选择可以避免同步。",
    }
    fixed = "第二版执行器在设备端匹配并选出候选，第一版仍用主机路径。"
    _, catalog = review_passages(sources)
    reply = {
        "fields": {
            key: {"ok": True, "citations": ["p2" if key == "optimization" else "p1"]}
            for key in fields
        },
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "citations": ["p1"],
                "display_quote": fields["effects_and_limits"],
                "fact": fields["effects_and_limits"],
            }
        ],
    }
    assert missing_execution_destination(fields) == "GPU"
    assert missing_execution_destination({**fields, "title_zh": "恢复GPU间读取"}) is None
    assert missing_execution_destination({**fields, "optimization": fixed}) is None
    old = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert old["status"] == "needs_revision"
    assert {key for key, row in old["fields"].items() if not row["ok"]} == {"optimization"}
    assert old["fields"]["optimization"]["citations"] == [catalog["p2"], catalog["p1"]]
    old["status"] = "verified"
    old["fields"]["optimization"]["ok"] = True
    with pytest.raises(ValueError, match="headline"):
        replay_reader_review(old, fields, sources, current_provenance_check=True)

    generator = ModelGenerator(None)

    def generate(prompt, payload, identity, **kwargs):
        if prompt == "reader_edit":
            assert payload["requested"] == ["optimization"]
            assert payload["approved"]["effects_and_limits"] == fields["effects_and_limits"]
            assert sources["change"] in payload["material"]["optimization"]["excerpts"]
            return json.dumps({"optimization": fixed})
        return json.dumps(reply)

    monkeypatch.setattr(generator, "_generate", generate)
    final, audit = generator.audit_reader_entry("migration", fields, sources)
    assert final == {**fields, "optimization": fixed} and audit["status"] == "verified"


@pytest.mark.parametrize(
    "reported, expected", (("26/300", "verified"), ("26/400", "needs_revision"))
)
def test_reader_binds_exact_case_counts_after_normalizing_the_denominator(reported, expected):
    from sage_vllm_daily.daily_report.reader_delivery import bind_reader_review, review_passages

    sources = {"body": "The kernel reproducer failed in 26/300 rows before and in zero rows after."}
    fields = {
        "title_zh": "清理索引尾部残留",
        "problem": "旧索引会被后续请求读到。",
        "optimization": "先清理整行再写有效索引。",
        "effects_and_limits": f"复现中出现 {reported} 个异常输出，改动后为零。",
    }
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": "复现中出现 26/300 个异常输出，改动后为零。",
                "display_refs": ["d4"],
                "citations": ["p1"],
            }
        ],
    }
    _, catalog = review_passages(sources)
    assert bind_reader_review(reply, fields, sources, catalog=catalog)["status"] == expected


def test_reader_delivery_does_not_credit_an_unwritten_result_or_shared_scope():
    from sage_vllm_daily.daily_report.reader_delivery import bind_reader_review, review_passages

    source = "The standalone test matched all 26 cases. Perf used a separate serve."
    sources = {"body": source}
    _, catalog = review_passages(sources)
    cite = ["p1"]
    effects = "同一服务下延迟基本持平。"
    fields = {key: effects for key in ("title_zh", "problem", "optimization", "effects_and_limits")}
    reply = {
        "fields": {key: {"ok": True, "note": "", "citations": cite} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": "26/26 个用例完全一致。",
                "display_quote": effects,
                "citations": cite,
            },
            {
                "kind": "boundary",
                "present": True,
                "fact": "另一套关闭投机解码的 serve 中测量延迟。",
                "display_quote": effects,
                "citations": cite,
            },
            {
                "kind": "boundary",
                "present": True,
                "fact": "测试基于 nightly 构建的二进制。",
                "display_quote": effects,
                "citations": cite,
            },
        ],
    }
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["status"] == "needs_revision"
    assert not any(fact["present"] for fact in receipt["key_facts"])


def test_reader_comparison_cues_preserve_a_counterexample_in_its_own_column():
    from sage_vllm_daily.daily_report.reader_delivery import mixed_comparison_rows, review_passages

    _, catalog = review_passages(
        {
            "body": (
                "Measured service results.\r\n\r\n"
                "| Concurrency | TPOT P50, ms | ITL P50, ms | Throughput |\r\n"
                "| --- | --- | --- | --- |\r\n"
                "| 1 | 1.516 → 1.499 | 9.105 → 8.996 | 12 → 13 |\r\n"
                "| 16 | 2.142 → 2.216 | 11.927 → 11.768 | 18 → 20 |\r\n"
                "| 128 | 8.141 → 7.878 | 19.383 → 19.105 | 31 → 36 |\r\n"
            )
        }
    )
    assert mixed_comparison_rows(catalog) == [
        {
            "source_ref": "p2",
            "context_refs": ["p1"],
            "metric": "TPOT P50, ms",
            "lower": {"conditions": {"Concurrency": "128"}, "reading": "8.141 → 7.878"},
            "higher": {"conditions": {"Concurrency": "16"}, "reading": "2.142 → 2.216"},
        }
    ]


def test_reader_finds_mixed_results_in_rate_columns_and_timing_cells_with_units():
    from sage_vllm_daily.daily_report.reader_delivery import mixed_comparison_rows, review_passages

    _, catalog = review_passages(
        {
            "body": (
                "| Concurrency | Median TTFT | Output tok/s | Other latency |\n"
                "|---|---|---|---|\n"
                "| 1 | 1834 -> 1833 ms | 233.9 -> 242.3 | 2 s -> 3000 ms |\n"
                "| 8 | 1917 -> 1886 ms | 524.2 -> 512.5 | 900 -> 950 ms |\n"
                "| 32 | 2746 -> 3073 ms (+12%) | 782.1 -> 801.9 | 900 -> 901 ms |"
            )
        }
    )
    cues = {cue["metric"]: cue for cue in mixed_comparison_rows(catalog)}
    assert set(cues) == {"Median TTFT", "Output tok/s"}
    assert cues["Median TTFT"]["higher"]["conditions"] == {"Concurrency": "32"}
    assert cues["Output tok/s"]["lower"]["reading"] == "524.2 -> 512.5"


def test_reader_comparison_preserves_workload_and_only_same_source_context():
    from sage_vllm_daily.daily_report.reader_delivery import mixed_comparison_rows, review_passages

    _, catalog = review_passages(
        {
            "body": "Three runs per mode, millisecond results.\n\n"
            "| Mode | Accuracy base → PR | Input / output tokens | Baseline | TTFT OFF → ON (ms) |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| eager | 0.90 → 0.91 | 4096/128 | 1917.71 | 1917.71 → 1998.60 |\n"
            "| graph | 0.90 → 0.90 | 4096/128 | 2060.05 | 2060.05 → 2011.21 |\n",
            "comment": "Separate quality results use a larger batch.",
        }
    )
    assert mixed_comparison_rows(catalog) == [
        {
            "source_ref": "p2",
            "context_refs": ["p1"],
            "metric": "TTFT OFF → ON (ms)",
            "lower": {
                "conditions": {"Mode": "graph", "Input / output tokens": "4096/128"},
                "reading": "2060.05 → 2011.21",
            },
            "higher": {
                "conditions": {"Mode": "eager", "Input / output tokens": "4096/128"},
                "reading": "1917.71 → 1998.60",
            },
        }
    ]


def test_reader_evidence_plan_binds_each_number_to_its_own_excerpts():
    from sage_vllm_daily.daily_report.reader_delivery import bind_reader_evidence, review_passages

    sources = {
        "body": "Kernel latency dropped from 30.4 to 24.0 µs.\r\n\r\nServing latency was 40 ms."
    }
    _, catalog = review_passages(sources)
    reply = {
        "result": {
            "scope": "component",
            "fact": "算子耗时从 30.4 降至 24.0 微秒。",
            "citations": ["p1"],
        },
        "boundary": None,
    }
    evidence = bind_reader_evidence(reply, sources, catalog=catalog)
    assert evidence["key_facts"][0]["citations"] == [catalog["p1"]]
    reply["result"]["fact"] = "算子耗时从 40 降至 24.0 微秒。"
    with pytest.raises(ValueError, match="reader_evidence_unanchored_number"):
        bind_reader_evidence(reply, sources, catalog=catalog)


def test_reader_evidence_plan_matches_worded_decline_to_a_signed_percentage():
    from sage_vllm_daily.daily_report.reader_delivery import bind_reader_evidence, review_passages

    sources = {"body": "Service time: −21.0%. Component cost: −14 ms."}
    _, catalog = review_passages(sources)
    result = {"scope": "serving", "fact": "服务耗时约降 21%。", "citations": ["p1"]}
    reply = {"result": result, "boundary": None}
    assert (
        bind_reader_evidence(reply, sources, catalog=catalog)["key_facts"][0]["fact"]
        == result["fact"]
    )
    for unsupported in ("服务耗时增加 21%。", "服务耗时下降 14%。", "服务耗时下降至 21%。"):
        result["fact"] = unsupported
        with pytest.raises(ValueError, match="reader_evidence_unanchored_number"):
            bind_reader_evidence(reply, sources, catalog=catalog)


@pytest.mark.parametrize("bad", ["number", "json"])
def test_reader_evidence_planner_reextracts_once_with_binding_feedback(monkeypatch, bad):
    generator = ModelGenerator(None)
    sources = {"paper": "Kernel latency fell from 30.4 us to 24.0 us.\n\nThe GPU was H100."}
    good = {
        "result": {
            "scope": "component",
            "fact": "算子耗时从30.4降至24.0微秒。",
            "citations": ["p1"],
        },
        "boundary": None,
    }
    malformed = json.loads(json.dumps(good))
    malformed["result"]["citations"] = ["p2"]
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append(payload)
        assert prompt == (
            "reader_citation_repair"
            if bad == "number" and len(calls) == 2
            else "reader_evidence_plan"
        )
        assert "主实验" in kwargs["correction"] and "消融" in kwargs["correction"]
        if len(calls) == 1:
            assert list(payload) == ["sources"]
            return "{invalid json" if bad == "json" else json.dumps(malformed)
        assert payload["sources"] == calls[0]["sources"]
        assert payload["validation_error"] == (
            "reader_evidence_invalid_json" if bad == "json" else "reader_evidence_unanchored_number"
        )
        assert payload["previous_plan"] == ("{invalid json" if bad == "json" else malformed)
        assert "可信绑定诊断" in kwargs["correction"]
        assert malformed["result"]["fact"] not in kwargs["correction"]
        assert sources["paper"] not in kwargs["correction"]
        if bad == "number":
            assert payload["number_gaps"] == [
                {
                    "kind": "result",
                    "missing_numbers": ["24", "30.4"],
                    "citations": ["p2"],
                    "candidate_citations": ["p1"],
                    "candidate_number_matches": {"p1": ["24", "30.4"]},
                }
            ]
            assert '"missing_numbers": ["24", "30.4"]' in kwargs["correction"]
        else:
            assert "number_gaps" not in payload
        return json.dumps(
            {"repairs": [{"kind": "result", "citations": ["p1"]}]} if bad == "number" else good
        )

    monkeypatch.setattr(generator, "_generate", generate)
    evidence = generator.plan_reader_evidence("paper", sources)
    assert len(calls) == 2
    assert evidence["key_facts"][0]["fact"] == good["result"]["fact"]
    assert sources["paper"].split("\n\n")[0] in {
        ref["quote"] for ref in evidence["key_facts"][0]["citations"]
    }


def test_reader_evidence_planner_does_not_accept_or_repair_a_second_bad_plan(monkeypatch):
    generator = ModelGenerator(None)
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append(payload)
        if len(calls) == 2:
            return json.dumps({"repairs": [{"kind": "result", "citations": ["p1"]}]})
        return json.dumps(
            {
                "result": {"scope": "component", "fact": "耗时降至4.0微秒。", "citations": ["p1"]},
                "boundary": None,
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    with pytest.raises(ValueError, match="reader_evidence_unanchored_number"):
        generator.plan_reader_evidence("paper", {"paper": "Kernel latency was 24.0 us."})
    assert len(calls) == 2


def test_reader_evidence_planner_does_not_retry_unrelated_transport_failure(monkeypatch):
    generator = ModelGenerator(None)
    calls = []

    def generate(*args, **kwargs):
        calls.append(args)
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(generator, "_generate", generate)
    with pytest.raises(RuntimeError, match="provider unavailable"):
        generator.plan_reader_evidence("paper", {"paper": "Kernel latency was 24.0 us."})
    assert len(calls) == 1


def test_reader_plan_number_gaps_reuse_signed_percentage_binding():
    from sage_vllm_daily.daily_report.reader_delivery import (
        reader_evidence_number_gaps,
        review_passages,
    )

    sources = {"paper": "Service time: −21.0%. Component cost: 24 ms."}
    _, catalog = review_passages(sources)
    reply = {
        "result": {"scope": "serving", "fact": "服务耗时下降21%。", "citations": ["p1"]},
        "boundary": {"scope": "component", "fact": "组件耗时40毫秒。", "citations": ["p1"]},
    }
    assert reader_evidence_number_gaps(reply, sources, catalog=catalog) == [
        {
            "kind": "boundary",
            "missing_numbers": ["40"],
            "citations": ["p1"],
            "unhinted_numbers": ["40"],
        }
    ]
    assert reply["boundary"]["fact"] == "组件耗时40毫秒。"


def test_reader_plan_number_gap_suggests_existing_source_ids_without_adding_citations():
    from sage_vllm_daily.daily_report.reader_delivery import (
        reader_evidence_number_gaps,
        review_passages,
    )

    sources = {"table": "Latency was 24 ms.", "settings": "The GPU has 80 GB memory."}
    _, catalog = review_passages(sources)
    reply = {
        "result": {"scope": "component", "fact": "80GB显存上耗时24毫秒。", "citations": ["p1"]},
        "boundary": None,
    }
    assert reader_evidence_number_gaps(reply, sources, catalog=catalog) == [
        {
            "kind": "result",
            "missing_numbers": ["80"],
            "citations": ["p1"],
            "candidate_citations": ["p2"],
            "candidate_number_matches": {"p2": ["80"]},
        }
    ]
    assert reply["result"]["citations"] == ["p1"]


def test_reader_localizes_time_units_and_keeps_architecture_limits_bound_to_source():
    from sage_vllm_daily.daily_report.reader import paragraph, reader_field_issue

    source = "Measured on MI355X: from 40 µs to 25 μs; gfx942 and gfx1151 were not measured."
    text = paragraph("在 MI355X 上，耗时从 40 µs 降至 25 μs。gfx942 和 gfx1151 未覆盖。")
    assert text == "在 MI355X 上，耗时从 40微秒降至 25微秒。gfx942 和 gfx1151 未覆盖。"
    assert (
        paragraph("0.5 ms，4 ns，1 s，test_3ms，v1.2.3s")
        == "0.5毫秒，4纳秒，1秒，test_3ms，v1.2.3s"
    )
    assert reader_field_issue("effects_and_limits", text, [source]) is None
    assert reader_field_issue("effects_and_limits", text.replace("gfx1151", "gfx11"), [source])


@pytest.mark.parametrize("case", ("agreed", "stale", "contradicted", "changing_boundaries"))
def test_reader_resume_carries_missing_result_and_limit_only_from_a_bound_receipt(
    monkeypatch, case
):
    from sage_vllm_daily.daily_report.reader_delivery import bind_reader_review, review_passages

    generator = ModelGenerator(None)
    sources = {
        "body": "The combined kernel took 12 ms instead of 20 ms.\n\n"
        "Service throughput was unchanged under the same load."
    }
    draft = {
        "title_zh": "合并相邻计算",
        "problem": "旧路径分两次提交计算。",
        "optimization": "把相邻计算放在一次内核调用中。",
        "effects_and_limits": "两次提交合并为一次。",
    }
    effect = "算子耗时由 20 毫秒降至 12 毫秒。整机吞吐在相同负载下没有变化。"
    facts = [
        {"kind": "result", "fact": "算子耗时由 20 毫秒降至 12 毫秒。"},
        {"kind": "boundary", "fact": "整机吞吐在相同负载下没有变化。"},
    ]
    checks = {key: {"ok": True, "citations": ["p1"]} for key in draft}
    _, catalog = review_passages(sources)
    prior = bind_reader_review(
        {
            "fields": checks,
            "key_facts": [
                {**fact, "present": False, "citations": [f"p{i}"]}
                for i, fact in enumerate(facts, 1)
            ],
        },
        draft,
        sources,
        catalog=catalog,
    )
    assert prior["status"] == "needs_revision"
    if case == "stale":
        prior["key_facts"][0]["citations"][0] = {**catalog["p1"], "end": catalog["p1"]["end"] - 1}
    elif case == "contradicted":
        prior["recheck"] = bind_reader_review(
            {
                "fields": checks,
                "key_facts": [
                    {
                        "kind": "result",
                        "fact": "算子耗时由 12 毫秒升至 20 毫秒。",
                        "present": False,
                        "citations": ["p1"],
                    }
                ],
            },
            draft,
            sources,
            catalog=catalog,
        )
    elif case == "changing_boundaries":
        prior["recheck"] = bind_reader_review(
            {
                "fields": checks,
                "key_facts": [
                    {**facts[0], "present": False, "citations": ["p1"]},
                    {
                        "kind": "boundary",
                        "fact": "服务结果只覆盖同一负载。",
                        "present": False,
                        "citations": ["p2"],
                    },
                ],
            },
            draft,
            sources,
            catalog=catalog,
        )
    scopes = {"agreed": "prior_reader_review", "changing_boundaries": "source_plan"}

    def generate(prompt, payload, *_args, **_kwargs):
        if prompt == "reader_evidence_plan":
            assert case == "changing_boundaries" and list(payload) == ["sources"]
            return json.dumps(
                {
                    "result": {"fact": facts[0]["fact"], "scope": "component", "citations": ["p1"]},
                    "boundary": {"fact": facts[1]["fact"], "scope": "serving", "citations": ["p2"]},
                }
            )
        if prompt == "reader_edit":
            assert [
                item["kind"] for item in payload["material"]["effects_and_limits"]["missing_facts"]
            ] == [
                "result",
                "boundary",
            ]
            return json.dumps({"effects_and_limits": [effect]})
        if case not in scopes:
            assert "required_key_facts" not in payload
            return json.dumps(
                {
                    "fields": checks,
                    "key_facts": [
                        {
                            "kind": "result",
                            "fact": draft["effects_and_limits"],
                            "present": True,
                            "citations": ["p1"],
                            "display_refs": ["d4"],
                        }
                    ],
                }
            )
        assert payload["required_key_facts"] == facts
        assert payload["review_scope"] == scopes[case]
        repaired = payload["fields"]["effects_and_limits"] == effect
        return json.dumps(
            {
                "fields": checks,
                "key_facts": [
                    {
                        **fact,
                        "present": repaired,
                        "citations": [f"p{i}"],
                        "display_refs": [f"d{i + 3}"] if repaired else [],
                    }
                    for i, fact in enumerate(facts, 1)
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    final, receipt = generator.resume_reader_review(
        "sample", draft, sources, {"receipt": prior, "final": draft}
    )
    assert final["effects_and_limits"] == (
        effect if case in scopes else draft["effects_and_limits"]
    )
    assert receipt["status"] == "verified"
    assert receipt.get("review_scope") == scopes.get(case)


def test_whole_entry_review_replans_boundary_drift_once_before_blocking(monkeypatch):
    generator = ModelGenerator(None)
    sources = {
        "body": "Two cache lookups become one. Startup was unchanged in one service instance.\n\n"
        "The functional run did not measure serving throughput."
    }
    result = "同一请求只查一次缓存。"
    boundary = "单实例测试中启动耗时不变。"
    fields = {
        "title_zh": "合并同一请求的缓存查询",
        "problem": "旧路径重复查询同一请求的缓存。",
        "optimization": "合并两次查表，将结果传给后续步骤。",
        "effects_and_limits": result,
    }
    calls = []

    def generate(prompt, payload, *_args, **_kwargs):
        calls.append(prompt)
        if prompt == "reader_edit":
            return json.dumps({"effects_and_limits": [result + boundary]})
        if prompt == "reader_evidence_plan":
            assert list(payload) == ["sources"]
            return json.dumps(
                {
                    "result": {"fact": result, "scope": "behavior", "citations": ["p1"]},
                    "boundary": {"fact": boundary, "scope": "serving", "citations": ["p1"]},
                }
            )
        revised = payload["fields"]["effects_and_limits"] == result + boundary
        planned = payload.get("review_scope") == "source_plan"
        followup = boundary if not revised or planned else "这次功能测试没有测服务吞吐。"
        present = revised and planned
        return json.dumps(
            {
                "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
                "key_facts": [
                    {
                        "kind": "result",
                        "fact": result,
                        "present": True,
                        "citations": ["p1"],
                        "display_refs": ["d4"],
                    },
                    {
                        "kind": "boundary",
                        "fact": followup,
                        "present": present,
                        "citations": ["p1" if followup == boundary else "p2"],
                        "display_refs": ["d5"] if present else [],
                    },
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    final, receipt = generator.audit_reader_entry("cache", fields, sources)
    assert final == {**fields, "effects_and_limits": result + boundary}
    assert receipt["status"] == "verified" and receipt["review_scope"] == "source_plan"
    assert receipt["prior_boundary_reviews"]["status"] == "needs_revision"
    assert calls == [
        "reader_delivery_review",
        "reader_edit",
        "reader_delivery_review",
        "reader_evidence_plan",
        "reader_delivery_review",
        "reader_edit",
        "reader_delivery_review",
    ]


@pytest.mark.parametrize(
    "heading, expected",
    (
        ("裁剪解码重放末层KV写入以缩短等待", "needs_revision"),
        ("让解码重放起始层只写全批缓存", "verified"),
    ),
)
def test_verified_replay_method_rejects_a_title_that_removes_its_retained_cache_write(
    heading, expected
):
    from sage_vllm_daily.daily_report.reader_delivery import bind_reader_review, review_passages

    sources = {
        "body": "Replay advances the starting layer, preserving the KV write for the full batch."
    }
    fields = {
        "title_zh": heading,
        "problem": "旧重放起始层还要继续执行后续计算。",
        "optimization": "将重放起点前移到该层，只写入全批KV缓存，跳过后续计算。",
        "effects_and_limits": "全批缓存仍写入，后续计算可以跳过。",
    }
    receipt = bind_reader_review(
        {
            "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
            "key_facts": [
                {
                    "kind": "result",
                    "fact": fields["effects_and_limits"],
                    "present": True,
                    "citations": ["p1"],
                    "display_refs": ["d4"],
                }
            ],
        },
        fields,
        sources,
        catalog=review_passages(sources)[1],
    )
    assert receipt["status"] == expected
    assert receipt["fields"]["optimization"]["ok"]


@pytest.mark.parametrize("earlier_branch", [False, True])
def test_reader_review_points_to_the_experiment_version_in_the_existing_call(
    monkeypatch, earlier_branch
):
    generator = ModelGenerator(None)
    fields = {
        "title_zh": "只为本地分片分配内存",
        "problem": "分片之前填充完整张量，多占用显存。",
        "optimization": "先确定本地分片，再只分配该分片需要的内存。",
        "effects_and_limits": "未取到的分片不再占用这次分配。",
    }
    note = (
        "The measurements were collected on the deployment branch before porting to main."
        if earlier_branch
        else "The baseline used the unmodified current branch."
    )
    sources = {"body": "Only the local shard is allocated.\n\n" + note}
    calls = []

    def generate(prompt, payload, identity, *, correction, **kwargs):
        calls.append(prompt)
        if earlier_branch:
            assert payload["earlier_measurement_notes"] == ["p2"]
            assert payload["sources"]["s1"]["p2"] == note
            assert "只可作为标明来源的参考" in correction
        else:
            assert "earlier_measurement_notes" not in payload
        return json.dumps(
            {
                "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
                "key_facts": [
                    {
                        "kind": "result",
                        "present": True,
                        "fact": "只分配本地分片。",
                        "citations": ["p1"],
                        "display_refs": ["d4"],
                    }
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    final, receipt = generator.audit_reader_entry("local-shard", fields, sources)
    assert final == fields and receipt["status"] == "verified"
    assert calls == ["reader_delivery_review"]


def test_reader_repairs_a_measurement_from_before_review_changes(monkeypatch):
    generator = ModelGenerator(None)
    older = (
        "- The joint service test improved throughput by 12% at concurrency 4.\r\n"
        "  (Measured before the kernel changes from review.)"
    )
    current = "- The final kernel took 16 ms instead of 24 ms."
    sources = {"body": older + "\r\n" + current}
    fields = {
        "title_zh": "合并相邻计算以减少等待",
        "problem": "旧路径分两次启动计算。",
        "optimization": "把相邻计算放到同一次启动中。",
        "effects_and_limits": "并发为四时，服务吞吐提升了 12%。",
    }
    repaired = "最终内核的实测耗时从 24 降到 16 毫秒。"
    calls = []

    def generate(prompt, payload, *_args, **_kwargs):
        calls.append(prompt)
        if prompt == "reader_edit":
            issue = payload["material"]["effects_and_limits"]
            assert "较早实现" in issue["issue"] and issue["excerpts"] == [older]
            return json.dumps({"effects_and_limits": repaired})
        assert payload["sources"]["s1"] == {"p1": older, "p2": current}
        assert payload["earlier_measurement_notes"] == ["p1"]
        old_draft = payload["fields"]["effects_and_limits"] != repaired
        citation = "p1" if old_draft else "p2"
        return json.dumps(
            {
                "fields": {key: {"ok": True, "citations": [citation]} for key in fields},
                "key_facts": [
                    {
                        "kind": "result",
                        "present": True,
                        "display_refs": ["d4"],
                        "citations": [citation],
                        "fact": "并发为四时，服务吞吐提升了 12%。" if old_draft else repaired,
                    }
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    final, receipt = generator.audit_reader_entry("combined", fields, sources)
    assert final["effects_and_limits"] == repaired
    assert receipt["status"] == "verified" and receipt["initial"]["status"] == "needs_revision"
    assert calls == ["reader_delivery_review", "reader_edit", "reader_delivery_review"]


@pytest.mark.parametrize("explicit", [False, True])
def test_reader_detects_earlier_readings_with_additional_citations(explicit):
    from sage_vllm_daily.daily_report.reader_delivery import (
        bind_reader_review,
        replay_reader_review,
        review_passages,
    )

    sources = {
        "body": "The joint test improved by 3.5% and 2.1%. (Measured before the kernel changes from review.)\n\n"
        "The final kernel matches reference output. The current test found a 0.4% change."
    }
    fields = {
        "title_zh": "合并相邻计算",
        "problem": "旧路径重复提交计算。",
        "optimization": "将两段计算放到同一次提交。",
        "effects_and_limits": "合测中，两种负载分别提速 3.5% 和 2.1%。",
    }
    _, catalog = review_passages(sources)
    reply = {
        "fields": {key: {"ok": True, "citations": ["p2"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "citations": ["p1", "p2"],
                "display_refs": ["d4"],
                "fact": fields["effects_and_limits"]
                + ("测试早于评审后的内核改动。" if explicit else ""),
            }
        ],
    }
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["status"] == "needs_revision"
    assert "较早实现" in receipt["fields"]["effects_and_limits"]["note"]

    receipt["status"] = "verified"
    receipt["fields"]["effects_and_limits"]["ok"] = True
    replay_reader_review(receipt, fields, sources)
    with pytest.raises(ValueError, match="omits the experiment version"):
        replay_reader_review(receipt, fields, sources, current_provenance_check=True)

    fields["effects_and_limits"] = "评审后内核修改前的合测中，两种负载分别提速 3.5% 和 2.1%。"
    corrected = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert corrected["status"] == "verified"
    replay_reader_review(corrected, fields, sources, current_provenance_check=True)


def test_reader_can_keep_the_current_result_and_recheck_it_without_an_older_comparison(monkeypatch):
    generator = ModelGenerator(None)
    sources = {
        "body": "The final kernel took 16 ms instead of 24 ms.\n\n"
        "The joint service test improved by 12%. (Measured before the kernel changes from review.)"
    }
    current = "当前内核的测试耗时从 24 降到 16 毫秒。"
    earlier = "联合服务测试中，吞吐提升了 12%。"
    fields = {
        "title_zh": "合并相邻计算",
        "problem": "旧路径重复提交计算。",
        "optimization": "将两段计算放到同一次提交。",
        "effects_and_limits": current + earlier,
    }
    calls = []

    def generate(prompt, payload, *_args, **_kwargs):
        calls.append(prompt)
        assert prompt == "reader_delivery_review"
        reply = {
            "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
            "key_facts": [
                {
                    "kind": "result",
                    "present": True,
                    "citations": ["p1"],
                    "display_refs": ["d4"],
                    "fact": current,
                }
            ],
        }
        if payload["fields"]["effects_and_limits"] == fields["effects_and_limits"]:
            reply["key_facts"].append(
                {
                    "kind": "boundary",
                    "present": True,
                    "citations": ["p2"],
                    "display_refs": ["d5"],
                    "fact": earlier + "实验早于评审后的内核改动。",
                }
            )
        else:
            assert payload["fields"]["effects_and_limits"] == current
        return json.dumps(reply)

    monkeypatch.setattr(generator, "_generate", generate)
    final, receipt = generator.audit_reader_entry("earlier", fields, sources)
    assert final["effects_and_limits"] == current
    assert receipt["status"] == "verified" and receipt["initial"]["unattributed_experiments"] == [
        earlier
    ]
    assert calls == ["reader_delivery_review"] * 2


def test_reader_checks_separate_performance_and_accuracy_runs_against_the_cited_setup():
    from sage_vllm_daily.daily_report.reader_delivery import (
        bind_reader_review,
        replay_reader_review,
        review_passages,
    )

    sources = {
        "body": "Serving latency fell from 12 ms to 11 ms; accuracy was 95.2% and 95.1%.\n\n"
        "Accuracy and acceptance were measured separately on the full test set."
    }
    fields = {
        "title_zh": "按配置选择新路径",
        "problem": "旧路径增加了同步等待。",
        "optimization": "在适用配置下采用新路径。",
        "effects_and_limits": "同一次服务对照中，耗时从 12 降至 11 毫秒，准确率从 95.2% 降至 95.1%。",
    }
    _, catalog = review_passages(sources)
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "citations": ["p1", "p2"],
                "display_refs": ["d4"],
                "fact": fields["effects_and_limits"],
            }
        ],
    }
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["status"] == "needs_revision"
    assert "分别测量" in receipt["fields"]["effects_and_limits"]["note"]
    receipt["status"] = "verified"
    receipt["fields"]["effects_and_limits"]["ok"] = True
    with pytest.raises(ValueError, match="combines separate experiments"):
        replay_reader_review(receipt, fields, sources, current_provenance_check=True)

    fields["effects_and_limits"] = (
        "服务实测耗时从 12 降至 11 毫秒。准确率在完整测试集上另行测量，从 95.2% 降至 95.1%。"
    )
    reply["key_facts"][0].update(fact=fields["effects_and_limits"], display_refs=["d4", "d5"])
    assert bind_reader_review(reply, fields, sources, catalog=catalog)["status"] == "verified"


@pytest.mark.parametrize(
    "scope_note, qualification",
    (
        (
            "The patched arm ran a backport on a previous build, with the same store policy.",
            "同一规则的回移版本",
        ),
        ("Measured on our internal branch with the same store policy.", "采用同一规则的内部分支"),
        ("This campaign used an exact-content port to a pinned stack.", "固定版本上的回移实现"),
    ),
)
def test_reader_keeps_a_separate_build_qualification_on_the_relevant_result(
    scope_note, qualification
):
    from sage_vllm_daily.daily_report.reader_delivery import (
        bind_reader_review,
        qualify_alternate_build,
        replay_reader_review,
        review_passages,
    )

    sources = {
        "body": "Current component test: repeated stores fell from 40 to 20.\n\n"
        "Serving success stayed within run-to-run variation. " + scope_note
    }
    fields = {
        "title_zh": "减少重复回写",
        "problem": "旧规则反复写入相同的缓存块。",
        "optimization": "只回写曾从外层加载的缓存块。",
        "effects_and_limits": "组件测试的回写任务从 40 个降到 20 个。多轮服务测试的通过率基本持平。",
    }
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "citations": ["p1"],
                "display_refs": ["d4"],
                "fact": "组件测试的回写任务从 40 个降到 20 个。",
            },
            {
                "kind": "boundary",
                "present": True,
                "citations": ["p1", "p2"],
                "display_refs": ["d5"],
                "fact": "多轮服务测试的通过率在波动内。",
            },
        ],
    }
    _, catalog = review_passages(sources)
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["status"] == "needs_revision"
    with pytest.raises(ValueError, match="omits the measured build"):
        replay_reader_review(receipt, fields, sources, current_provenance_check=True)
    repaired = qualify_alternate_build(fields, receipt)
    assert repaired and repaired["effects_and_limits"].startswith(
        "组件测试的回写任务从 40 个降到 20 个。"
    )
    assert bind_reader_review(reply, repaired, sources, catalog=catalog)["status"] == "verified"
    fields["effects_and_limits"] = (
        "组件测试的回写任务从 40 个降到 20 个。"
        + qualification
        + "在多轮服务测试中通过率基本持平。"
    )
    assert bind_reader_review(reply, fields, sources, catalog=catalog)["status"] == "verified"


def test_comparison_condition_check_binds_readings_beyond_reviewer_citations():
    from sage_vllm_daily.daily_report.reader_delivery import (
        bind_reader_review,
        replay_reader_review,
        review_passages,
        unreported_comparison_context,
    )

    setup = "The fused path required Flash A to be default. Baseline uses Flash B backend."
    table = "Concurrency | A TTFT ms | B TTFT ms\n-- | -- | --\n2 | 70.2 | 76.4"
    effect = "并发为二时，首词等待从 70.2 毫秒升到 76.4 毫秒。"
    sources = {"body": f"{setup}\n\n## Validation\n\n{table}"}
    _, catalog = review_passages(sources)
    fields = {
        "title_zh": "融合注意力投影",
        "problem": "投影分段启动，增加调度开销。",
        "optimization": "把两次投影合到一次启动。",
        "effects_and_limits": effect,
    }
    reply = {
        "fields": {key: {"ok": True, "citations": ["p3"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "citations": ["p3"],
                "display_refs": ["d4"],
                "fact": effect,
            }
        ],
    }
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["status"] == "needs_revision"
    assert receipt["fields"]["effects_and_limits"]["runtime_scope_issue"]
    assert [ref["quote"] for ref in receipt["fields"]["effects_and_limits"]["citations"]] == [
        table,
        setup,
    ]
    with pytest.raises(ValueError, match="omits a comparison condition"):
        replay_reader_review(
            {**receipt, "status": "verified"}, fields, sources, current_provenance_check=True
        )
    assert (
        unreported_comparison_context(
            effect + "对照同时更换了注意力后端。",
            catalog,
        )
        is None
    )
    assert (
        unreported_comparison_context(
            "局部对照同时更换了注意力后端。" + effect,
            catalog,
        )
        is not None
    )
    assert (
        unreported_comparison_context(
            effect + "局部对照同时更换了注意力后端，耗时从 12 微秒降到 7 微秒。",
            catalog,
        )
        is not None
    )
    assert unreported_comparison_context("局部耗时从 12 微秒降到 7 微秒。", catalog) is None
    assert (
        unreported_comparison_context(
            effect,
            review_passages({"body": setup, "other": table})[1],
        )
        is None
    )
    same_backend = setup.replace("Flash B backend", "the same backend")
    assert (
        unreported_comparison_context(
            effect,
            review_passages({"body": f"{same_backend}\n\n{table}"})[1],
        )
        is None
    )


def test_reader_repairs_comparison_scope_after_restoring_a_missing_regression(monkeypatch):
    generator = ModelGenerator(None)
    setup = "The fused path required Flash A to be default. Baseline uses Flash B backend."
    table = "Concurrency | A TTFT ms | B TTFT ms\n-- | -- | --\n2 | 70.2 | 76.4"
    sources = {"body": f"{setup}\n\n## Validation\n\n{table}"}
    before = "服务对照的首词等待下降。"
    regression = "并发为二时，首词等待从 70.2 毫秒升到 76.4 毫秒。"
    qualified = regression + "这组对照同时更换了注意力后端。"
    fields = {
        "title_zh": "融合注意力投影",
        "problem": "投影分段启动，增加调度开销。",
        "optimization": "把两次投影合到一次启动。",
        "effects_and_limits": before,
    }
    edits = []

    def generate(prompt, payload, identity, **_kwargs):
        if prompt == "reader_edit":
            material = payload["material"]["effects_and_limits"]
            edits.append(material)
            return json.dumps({"effects_and_limits": [regression]})
        assert prompt == "reader_delivery_review"
        effect = payload["fields"]["effects_and_limits"]
        has_regression = effect != before
        checks = {key: {"ok": True, "citations": ["p3"]} for key in fields}
        if not has_regression:
            checks["effects_and_limits"].update(ok=False, note="补上所测并发下首词等待变长的对照。")
        return json.dumps(
            {
                "fields": checks,
                "key_facts": [
                    {
                        "kind": "result",
                        "present": has_regression,
                        "citations": ["p3"],
                        "display_refs": ["d4"] if has_regression else [],
                        "fact": "并发为二时首词等待变长。",
                    }
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    final, receipt = generator.audit_reader_entry("joint", fields, sources)
    assert len(edits) == 1
    assert (
        receipt["recheck"]["fields"]["effects_and_limits"]["joint_backend_sentence"] == regression
    )
    assert receipt["status"] == "verified"
    assert final == {**fields, "effects_and_limits": qualified}


@pytest.mark.parametrize(
    ("label", "condition", "metric", "metric_zh", "unit", "unit_zh"),
    (
        ("Concurrency", "并发", "TTFT", "首词等待", "ms", "毫秒"),
        ("Batch size", "批量", "Throughput", "输出吞吐", "tok/s", "词元/秒"),
    ),
)
def test_reader_checks_direction_across_reported_table_conditions(
    label, condition, metric, metric_zh, unit, unit_zh
):
    from sage_vllm_daily.daily_report.reader_delivery import (
        review_passages,
        unreported_comparison_context,
    )

    source = (
        f"| {label} | A {metric} {unit} | B {metric} {unit} |\n|---|---|---|\n"
        "| 2 | 70.2 | 76.4 |\n| 8 | 85 | 92 |\n| 16 | 99 | 94 |"
    )
    _, catalog = review_passages({"body": source})
    result = f"{metric_zh}在{condition}2、8、16时都上升（如{condition}2由70.2{unit_zh}升至76.4{unit_zh}）。"
    assert unreported_comparison_context(result, catalog)[1][0]["quote"] == source
    assert unreported_comparison_context(result.replace("2、8、16", "2、8"), catalog) is None
    assert unreported_comparison_context(result.replace("76.4", "80.1"), catalog) is None
    following = (
        f"{metric_zh}在{condition}2由70.2{unit_zh}升至76.4{unit_zh}，{condition}8、16也上升。"
    )
    assert unreported_comparison_context(following, catalog)[1][0]["quote"] == source


def test_reader_keeps_distinct_device_experiments_with_their_own_readings(monkeypatch):
    from sage_vllm_daily.daily_report.reader_delivery import (
        review_passages,
        unreported_comparison_context,
    )

    source = (
        "E2E, H100, batch size 4:\n\nThe new path ran 1.4x faster.\n\n"
        "A100 validation, same load:\n\nThe new path ran 3.6x faster."
    )
    _, catalog = review_passages({"body": source})
    misplaced = "在 H100 上，所测批量下速度为旧路径的 3.6 倍。"
    issue = unreported_comparison_context(misplaced, catalog)
    assert "另一种硬件" in issue.note
    assert [ref["quote"] for ref in issue.citations] == [
        "A100 validation, same load:",
        "The new path ran 3.6x faster.",
    ]
    assert [ref["quote"] for ref in issue.repair_citations] == [
        "E2E, H100, batch size 4:",
        "The new path ran 1.4x faster.",
    ]
    assert unreported_comparison_context(misplaced.replace("H100", "A100"), catalog) is None
    assert unreported_comparison_context(misplaced.replace("3.6", "1.4"), catalog) is None
    shared = review_passages({"body": source.replace("1.4x", "3.6x")})[1]
    assert unreported_comparison_context(misplaced, shared) is None

    fields = {
        "title_zh": "合并相邻计算",
        "problem": "旧路径分两次提交计算。",
        "optimization": "把相邻计算放在同一次提交。",
        "effects_and_limits": misplaced,
    }
    expected = misplaced.replace("3.6", "1.4")
    generator = ModelGenerator(None)

    def generate(prompt, payload, *_args, **_kwargs):
        if prompt == "reader_edit":
            material = payload["material"]["effects_and_limits"]
            assert not material["draft"]
            assert material["excerpts"] == [
                "E2E, H100, batch size 4:",
                "The new path ran 1.4x faster.",
            ]
            return json.dumps({"effects_and_limits": [expected]})
        draft = payload["fields"]["effects_and_limits"]
        citation = "p4" if draft == misplaced else "p2"
        return json.dumps(
            {
                "fields": {key: {"ok": True, "citations": [citation]} for key in fields},
                "key_facts": [
                    {
                        "kind": "result",
                        "present": True,
                        "citations": [citation],
                        "display_refs": ["d4"],
                        "fact": draft,
                    }
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    final, receipt = generator.audit_reader_entry("two-devices", fields, {"body": source})
    assert receipt["status"] == "verified"
    assert final == {**fields, "effects_and_limits": expected}


def test_old_measurement_condition_follows_matching_readings_across_passages():
    from sage_vllm_daily.daily_report.reader_delivery import (
        bind_reader_review,
        remove_unattributed_experiments,
        review_passages,
        unreported_comparison_context,
    )

    older = "Turn latency dropped 2.8% and 1.5%. Measured before the kernel changes from review."
    sources = {"body": f"{older}\n\nLatest component test reduced time by 22% to 57%."}
    _, catalog = review_passages(sources)
    effect = "服务实测在两档并发下延迟分别下降 2.8% 和 1.5%。"
    assert unreported_comparison_context(effect, catalog)[1][0]["quote"] == older
    assert unreported_comparison_context(effect + "这是评审修改前的实测。", catalog) is None
    current = "局部耗时下降 22% 到 57%。"
    assert unreported_comparison_context(current, catalog) is None
    fields = {
        "title_zh": "合并相邻计算",
        "problem": "旧路径重复提交计算。",
        "optimization": "将两段计算放到同一次提交。",
        "effects_and_limits": current + effect,
    }
    reply = {
        "fields": {key: {"ok": True, "citations": ["p2"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "citations": ["p2"],
                "display_refs": ["d4"],
                "fact": current,
            }
        ],
    }
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["status"] == "needs_revision"
    assert remove_unattributed_experiments(fields, receipt) == {
        **fields,
        "effects_and_limits": current,
    }


def test_reader_review_rejects_an_unidentified_measured_model_on_bind_and_replay():
    from sage_vllm_daily.daily_report.reader_delivery import (
        bind_reader_review,
        replay_reader_review,
        review_passages,
    )

    sources = {"body": "Benchmarked Qwen3-8B only. The end-to-end run took 48 ms instead of 52 ms."}
    _, catalog = review_passages(sources)
    fields = {
        "title_zh": "合并相邻计算",
        "problem": "旧路径分两次提交计算。",
        "optimization": "将两段计算放到同一次提交。",
        "effects_and_limits": "端到端耗时从 52 毫秒降到 48 毫秒，本次仅验证该模型。",
    }
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "citations": ["p1"],
                "display_refs": ["d4"],
                "fact": "端到端耗时从 52 毫秒降到 48 毫秒",
            }
        ],
    }
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["status"] == "needs_revision"
    assert receipt["fields"]["effects_and_limits"]["runtime_scope_issue"]
    assert "原文的模型名" in receipt["fields"]["effects_and_limits"]["note"]

    receipt["status"] = "verified"
    receipt["fields"]["effects_and_limits"]["ok"] = True
    replay_reader_review(receipt, fields, sources)
    with pytest.raises(ValueError, match="measured model unnamed"):
        replay_reader_review(receipt, fields, sources, current_provenance_check=True)

    named = {
        **fields,
        "effects_and_limits": fields["effects_and_limits"].replace("该模型", "Qwen3-8B"),
    }
    assert bind_reader_review(reply, named, sources, catalog=catalog)["status"] == "verified"


def test_reader_explains_per_process_wording_without_touching_rank_identifiers():
    from sage_vllm_daily.daily_report.reader import paragraph

    assert paragraph("每个 rank 持有一份索引。各rank 只访问本地状态，保留 rank_id。") == (
        "每个并行进程持有一份索引。各并行进程只访问本地状态，保留 rank_id。"
    )
    assert paragraph("单rank测试中，首词等待 P90 下降，TPS/GPU 提高。") == (
        "单个并行进程测试中，首词等待第90百分位下降，单卡词元吞吐提高。"
    )


def test_reader_requires_plain_language_for_configuration_literals_and_internal_names():
    from sage_vllm_daily.daily_report.reader import reader_field_assessment, reader_field_issue

    source = ["VLLM_ENABLE_FAST_SCALE=1 skips quantize_scales_on_load on MI355X."]
    for literal in ("VLLM_ENABLE_FAST_SCALE=1", "quantize_scales_on_load"):
        assessment = reader_field_assessment(
            "effects_and_limits", f"启用 {literal} 时沿用旧路径。", source
        )
        assert not assessment["fact_risks"] and assessment["content_usable"]
        assert any("用途" in note and literal in note for note in assessment["style_notes"])
        assert reader_field_issue("effects_and_limits", f"启用 {literal} 时沿用旧路径。", ())
    assert reader_field_issue("effects_and_limits", "启用快速缩放时仍沿用旧路径。", source) is None


def test_reader_readability_keeps_the_source_model_spelling():
    from sage_vllm_daily.daily_report.reader import paragraph, reader_field_issue

    source = ["Measured gpt-oss-120b on MI355X against CK, HipBLAS and triton."]
    effect = "在 MI355X 上用 gpt-oss-120b 对比 CK、HipBLAS 和 triton 后端，吞吐改善仅限测试时采用的并行方式及请求负载。"
    assert reader_field_issue("effects_and_limits", effect, source) is None
    assert reader_field_issue("effects_and_limits", effect.replace("MI355X", "MI350X"), source)
    assert paragraph("仅在triton_unfused下复现。") == "仅在未融合的 Triton 路径下复现。"
    assert paragraph("3P1D 部署使用 CUDA-graph。模型名为 Model-3P1D。") == (
        "3 个预填充实例配 1 个解码实例部署使用 CUDA 图。模型名为 Model-3P1D。"
    )


def test_reader_can_prefer_logged_memory_results_to_a_behavior_only_draft():
    from sage_vllm_daily.daily_report.reader import prefer_measured_effect

    source = (
        "## Memory comparison\n\nOn four GPUs, from server startup logs:\n\n"
        "| Mode | Buffer memory, base → shard |\n|---|---|\n| Test model | 1.66 → 0.41 GiB |"
    )
    effect = "每张卡只保留自己负责的请求，释放的显存用于键值缓存。"
    assert prefer_measured_effect({"body": source}, effect)
    assert not prefer_measured_effect(
        {"body": source}, effect + "所测每卡显存占用由 1.66 降至 0.41 GiB。"
    )
    assert not prefer_measured_effect(
        {"body": source.replace("server startup logs", "tensor size estimates")}, effect
    )


def test_reader_rechecks_old_results_cited_only_to_test_diffs():
    from sage_vllm_daily.daily_report.reader_delivery import (
        bind_reader_review,
        replay_reader_review,
        review_passages,
    )

    fields = {
        "title_zh": "覆盖分组缓存的回退路径",
        "problem": "不满整组时缺少回退覆盖。",
        "optimization": "新增分组尺寸的参数化用例。",
        "effects_and_limits": "用例检查回退路径能否返回参考结果。",
    }
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "citations": ["p1"],
                "display_refs": ["d4"],
                "fact": fields["effects_and_limits"],
            }
        ],
    }
    for path in ("tests/unit/test_cache.py", "src/cache.py"):
        sources = {
            f"github:pull:org/repo:42:files:head:hash:{path}": "+    assert process_cache(input) == expected"
        }
        _, catalog = review_passages(sources)
        receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
        replay_reader_review(receipt, fields, sources)
        if path.startswith("tests/"):
            with pytest.raises(ValueError, match="new review of test evidence"):
                replay_reader_review(receipt, fields, sources, current_provenance_check=True)
            receipt["test_evidence_checked"] = True
        replay_reader_review(receipt, fields, sources, current_provenance_check=True)


@pytest.mark.parametrize("display_refs", [["d4", "d5"], ["d4"]])
def test_reader_accepts_an_explicit_earlier_build_in_a_bound_followup_sentence(display_refs):
    from sage_vllm_daily.daily_report.reader_delivery import (
        bind_reader_review,
        replay_reader_review,
        review_passages,
    )

    sources = {
        "body": "Service validation reduced latency from 20 to 18 ms. "
        "The service run used the earlier checkout. The current branch passed component tests."
    }
    fields = {
        "title_zh": "缩短统计归约等待",
        "problem": "旧实现扩大了统计载荷。",
        "optimization": "归约时显式保持输入类型。",
        "effects_and_limits": "服务测试中延迟从 20 毫秒降至 18 毫秒。"
        "该服务数据来自较早的代码版本，当前分支只做了组件测试。",
    }
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "citations": ["p1"],
                "display_refs": display_refs,
                "fact": "早期代码版本的服务测试中延迟从 20 毫秒降至 18 毫秒。",
            }
        ],
    }
    _, catalog = review_passages(sources)
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["status"] == "verified"
    replay_reader_review(receipt, fields, sources, current_provenance_check=True)
    fields["effects_and_limits"] = fields["effects_and_limits"].replace(
        "该服务数据来自较早的代码版本，", "较早的代码版本也做了组件测试，"
    )
    assert bind_reader_review(reply, fields, sources, catalog=catalog)["status"] == "needs_revision"


@pytest.mark.parametrize(
    ("scope", "expected"),
    (
        ("固定版本组合下", "needs_revision"),
        ("回移版本上", "needs_revision"),
        ("基于 v1.2.4 的回移版本中", "needs_revision"),
        ("在 1.2.3 的回移版本上", "verified"),
    ),
)
def test_reader_preserves_a_specific_measured_build_named_in_the_cited_boundary(scope, expected):
    from sage_vllm_daily.daily_report.reader_delivery import (
        bind_reader_review,
        qualify_alternate_build,
        replay_reader_review,
        review_passages,
    )

    sources = {
        "body": "Component test: repeated stores fell from 40 to 20.\n\n"
        "This campaign used an exact-content port to a pinned v1.2.3 stack. Both arms passed."
    }
    fields = {
        "title_zh": "减少重复回写",
        "problem": "旧规则反复写入相同的缓存块。",
        "optimization": "只回写曾从外层加载的缓存块。",
        "effects_and_limits": f"组件测试的回写任务从 40 个降到 20 个。{scope}两组服务均跑通。",
    }
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "citations": ["p1"],
                "display_refs": ["d4"],
                "fact": "组件测试的回写任务从 40 个降到 20 个。",
            },
            {
                "kind": "boundary",
                "present": True,
                "citations": ["p2"],
                "display_refs": ["d5"],
                "fact": "基于 v1.2.3 的回移版本中，两组服务均跑通。",
            },
        ],
    }
    _, catalog = review_passages(sources)
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["status"] == expected
    assert qualify_alternate_build(fields, receipt) is None
    if expected == "verified":
        replay_reader_review(receipt, fields, sources, current_provenance_check=True)
    else:
        with pytest.raises(ValueError, match="omits the measured build"):
            replay_reader_review(receipt, fields, sources, current_provenance_check=True)


@pytest.mark.parametrize(
    "scope_note, qualification",
    (
        ("The earlier component results above predate this update.", "更新主线前的实测"),
        ("Measured before the width was aligned.", "宽度对齐前的实测"),
    ),
)
def test_reader_repairs_effect_with_the_uncited_measurement_version(
    monkeypatch, scope_note, qualification
):
    generator = ModelGenerator(None)
    sources = {
        "body": "The old allocator double-counted temporary buffers. "
        "The patch reuses the existing buffer. Throughput rose from 40 to 45 req/s.\n\n"
        + scope_note
    }
    fields = {
        "title_zh": "复用已有的临时缓冲区",
        "problem": "旧实现对临时缓冲区重复计费。",
        "optimization": "改为直接复用已分配的缓冲区。",
        "effects_and_limits": "服务吞吐从每秒 40 个请求升到 45 个。",
    }
    repaired = qualification + "中，服务吞吐从每秒 40 个请求升到 45 个。"

    def generate(prompt, payload, _identity, **kwargs):
        if prompt == "reader_edit":
            material = payload["material"]["effects_and_limits"]
            assert scope_note in material["excerpts"]
            assert "发生在哪项调整之前" in material["issue"]
            return json.dumps({"effects_and_limits": repaired})
        assert payload["earlier_measurement_notes"] == ["p2"]
        assert "关联哪组读数" in kwargs["correction"]
        fixed = payload["fields"]["effects_and_limits"] == repaired
        return json.dumps(
            {
                "fields": {
                    key: {
                        "ok": key != "effects_and_limits" or fixed,
                        "citations": ["p1"],
                        "note": "" if key != "effects_and_limits" or fixed else "需交代测试版本。",
                    }
                    for key in fields
                },
                "key_facts": [
                    {
                        "kind": "result",
                        "present": True,
                        "citations": ["p1", "p2"] if fixed else ["p1"],
                        "display_refs": ["d4"],
                        "fact": repaired if fixed else fields["effects_and_limits"],
                    }
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    revised, receipt = generator.audit_reader_entry("buffer", fields, sources)
    assert revised == {**fields, "effects_and_limits": repaired}
    assert receipt["status"] == "verified"


@pytest.mark.parametrize("incomplete_reply", ("{}", "not JSON"))
def test_reader_retries_an_omitted_effect_with_a_bounded_edit_request(
    monkeypatch, incomplete_reply
):
    generator = ModelGenerator(None)
    sources = {
        "body": "The patch reuses a prepared buffer. In four serving batches latency fell from 40 to "
        "35 ms, 42 to 38 ms, and 50 to 45 ms; in the largest batch latency was unchanged."
    }
    fields = {
        "title_zh": "复用已有的临时缓冲区",
        "problem": "旧实现反复分配临时缓冲区。",
        "optimization": "改为直接复用已分配的缓冲区。",
        "effects_and_limits": "服务测试中等待时间有所改善。",
    }
    revised = "服务对照中，一组请求的等待从 40 毫秒降至 35 毫秒，最大批次的等待基本持平。"
    facts = [
        {
            "kind": "result",
            "fact": "三组耗时分别从 40 降至 35、从 42 降至 38、从 50 降至 45 毫秒。",
        },
        {"kind": "boundary", "fact": "最大批次的等待没有变化。"},
    ]
    edits = []

    def generate(prompt, payload, _identity, **kwargs):
        if prompt == "reader_edit":
            edits.append(payload["requested"])
            assert payload["material"]["effects_and_limits"]["missing_facts"] == facts
            assert "只选一组代表值" in kwargs["correction"]
            return (
                incomplete_reply if len(edits) == 1 else json.dumps({"effects_and_limits": revised})
            )
        fixed = payload["fields"]["effects_and_limits"] == revised
        return json.dumps(
            {
                "fields": {
                    key: {
                        "ok": key != "effects_and_limits" or fixed,
                        "citations": ["p1"],
                        "note": ""
                        if key != "effects_and_limits" or fixed
                        else "写出具体读数和批次边界。",
                    }
                    for key in fields
                },
                "key_facts": [
                    {
                        **f,
                        "present": fixed,
                        "citations": ["p1"],
                        "display_refs": ["d4"] if fixed else [],
                    }
                    for f in facts
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    result, receipt = generator.audit_reader_entry("buffer", fields, sources)
    assert result == {**fields, "effects_and_limits": revised}
    assert receipt["status"] == "verified"
    assert edits == [["effects_and_limits"], ["effects_and_limits"]]


@pytest.mark.parametrize(
    "effect, expected",
    (
        ("测试中语音模型吞吐恢复到此前水平。", "needs_revision"),
        ("所测语音模型吞吐恢复到每秒 6.31 个请求。", "verified"),
        ("测试中语音模型吞吐提升约一成八。", "verified"),
    ),
)
def test_reader_requires_a_representative_reading_when_the_review_selects_a_measured_result(
    effect, expected
):
    from sage_vllm_daily.daily_report.reader_delivery import bind_reader_review, review_passages

    sources = {"body": "Speech model throughput on W7900: 5.34 to 6.31 req/s, up 18%."}
    fields = {
        "title_zh": "恢复缓存快速寻址",
        "problem": "缓存地址扩大后，注意力计算变慢。",
        "optimization": "将地址范围限定在单层视图内。",
        "effects_and_limits": effect,
    }
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "citations": ["p1"],
                "display_refs": ["d4"],
                "fact": "语音模型吞吐从 5.34 增到 6.31 req/s，约提升 18%。",
            }
        ],
    }
    receipt = bind_reader_review(reply, fields, sources, catalog=review_passages(sources)[1])
    assert receipt["status"] == expected
    if expected == "needs_revision":
        assert "一组能说明工程判断的读数" in receipt["fields"]["effects_and_limits"]["note"]


def test_reader_repairs_a_shared_result_table_with_the_uncited_evaluation_setup(monkeypatch):
    generator = ModelGenerator(None)
    setup = "Accuracy was evaluated separately on all test samples, with normal stopping."
    sources = {
        "body": "The streaming run improved latency. The results table also shows lower accuracy.\n\n"
        + setup
    }
    fields = {
        "title_zh": "启用流式处理",
        "problem": "旧路径的流式处理等待过长。",
        "optimization": "在流式处理时合并两次提交。",
        "effects_and_limits": "流式处理等待缩短。",
    }
    fixed = fields["effects_and_limits"] + "准确率在完整测试集上另行测量，略有下降。"

    def generate(prompt, payload, _identity, **kwargs):
        if prompt == "reader_edit":
            material = payload["material"]["effects_and_limits"]
            assert setup in material["excerpts"]
            assert "也按各自的样本和条件归因" in material["issue"]
            return json.dumps({"effects_and_limits": fixed})
        assert payload["separate_evaluation_notes"] == ["p2"]
        assert "同一张表" in kwargs["correction"]
        changed = payload["fields"]["effects_and_limits"] == fixed
        return json.dumps(
            {
                "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
                "key_facts": [
                    {
                        "kind": "result",
                        "present": True,
                        "citations": ["p1"],
                        "display_refs": ["d4"],
                        "fact": fields["effects_and_limits"],
                    },
                    {
                        "kind": "boundary",
                        "present": changed,
                        "citations": ["p1", "p2"] if changed else ["p1"],
                        "display_refs": ["d5"] if changed else [],
                        "fact": "完整测试集的准确率另测，略有下降。",
                    },
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    final, receipt = generator.audit_reader_entry("separate-setup", fields, sources)
    assert final["effects_and_limits"] == fixed and receipt["status"] == "verified"


@pytest.mark.parametrize("citation, expected", (("p1", "verified"), ("unknown", "unverified")))
def test_reader_ignores_extra_review_metadata_but_still_checks_citations(
    monkeypatch, citation, expected
):
    generator = ModelGenerator(None)
    fields = {
        "title_zh": "按需复用缓存块",
        "problem": "旧路径重复搬运已有的缓存块。",
        "optimization": "先核对缓存块，只发送接收端缺少的部分。",
        "effects_and_limits": "接收端已有的缓存块可直接复用。",
    }
    sources = {
        "body": "Transmit missing cache blocks only and reuse those already on the receiving side."
    }
    calls = []

    def generate(prompt, _payload, identity, **_kwargs):
        assert prompt == "reader_delivery_review"
        calls.append(identity)
        return json.dumps(
            {
                "fields": {
                    key: {"ok": True, "citations": [citation], "analysis": "Checked"}
                    for key in fields
                },
                "key_facts": [
                    {
                        "kind": "result",
                        "present": True,
                        "citations": [citation],
                        "display_refs": ["d4"],
                        "fact": fields["effects_and_limits"],
                        "confidence": "high",
                    }
                ],
                "overall": "passed",
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    final, receipt = generator.audit_reader_entry("metadata", fields, sources)
    assert final == fields and receipt["status"] == expected
    if expected == "verified":
        assert receipt["ignored_wire_fields"] == 6 and len(calls) == 1
    else:
        assert receipt["reason"] == "reader_review_unknown_span" and len(calls) == 2


def test_reader_rejects_a_boundary_that_only_refers_to_unspecified_source_conditions():
    from sage_vllm_daily.daily_report.reader import reader_field_issue

    assert reader_field_issue(
        "effects_and_limits", "加载不再失败。该结果在原文所述测试条件下成立。", []
    )
    assert not reader_field_issue(
        "effects_and_limits",
        "启用外部缓存的八卡测试中，加载不再失败。",
        ["The external cache test on 8 cards no longer fails to load."],
    )


@pytest.mark.parametrize(
    "failure", ["wire_shape", "invalid_json", "model", "rate_limit", "budget", "fact"]
)
def test_new_generator_failure_receipts_keep_version_and_precise_cause(monkeypatch, failure):
    from test_reader_publication import FIELDS_VALUE, SOURCES

    from sage_vllm_daily.agents.harness import (
        BudgetExceeded,
        HarnessError,
        ModelRateLimited,
        _InvalidFinalJSON,
    )
    from sage_vllm_daily.daily_report.publication import (
        READER_VALIDATOR_VERSION,
        decide_publication,
        receipt_from_native,
    )
    from sage_vllm_daily.daily_report.reader_delivery import ReaderReviewProtocol

    generator = ModelGenerator(None)
    errors = {
        "invalid_json": _InvalidFinalJSON(),
        "model": HarnessError(),
        "rate_limit": ModelRateLimited(),
        "budget": BudgetExceeded("tokens", {}),
        "fact": ReaderReviewProtocol("number_mismatch"),
    }

    def generate(*args, **kwargs):
        if failure == "wire_shape":
            return json.dumps({"fields": [], "key_facts": []})
        raise errors[failure]

    monkeypatch.setattr(generator, "_generate", generate)
    final, native = generator.audit_reader_entry("new-day-failure", dict(FIELDS_VALUE), SOURCES)
    expected = {
        "wire_shape": ("reader_review_wire_shape", "format"),
        "invalid_json": ("reader_review_protocol", "format"),
        "model": ("reader_review_model_unavailable", "runtime_budget"),
        "rate_limit": ("reader_review_rate_limited", "runtime_budget"),
        "budget": ("runtime_budget", "runtime_budget"),
        "fact": ("number_mismatch", "fact_conflict"),
    }
    reason, category = expected[failure]
    assert native["status"] == "unverified" and native["reason"] == reason
    assert native["validator_version"] == READER_VALIDATOR_VERSION
    checked = receipt_from_native(native, final, SOURCES)
    decision = decide_publication("new-day-failure", checked, final, SOURCES)
    assert (
        decision.status != "ready"
        and reason in decision.reasons
        and category in decision.categories
    )
    assert "validator_version_mismatch" not in decision.reasons


def test_reader_keeps_question_counts_separate_from_performance_units():
    from sage_vllm_daily.daily_report.reader import reader_field_issue

    mixed = "单次评测准确率与吞吐的差异在五个问题以内。"
    precise = "单次评测少答对五题，吞吐由每秒 915 个词元降到 904 个。"
    workload = "用五道题的样本评估吞吐，所测结果基本持平。"
    assert "各用原文对应的单位" in reader_field_issue("effects_and_limits", mixed, [])
    assert not reader_field_issue(
        "effects_and_limits",
        precise,
        [
            "The model answered 5 fewer questions; throughput fell from 915 tokens/s to 904 tokens/s."
        ],
    )
    assert not reader_field_issue("effects_and_limits", workload, [])


def test_reader_distinguishes_examples_in_the_prompt_from_evaluation_size():
    from sage_vllm_daily.daily_report.reader import paragraph, reader_field_issue

    source = "Serving benchmark: GSM8K (5-shot, 1,319 questions) scored 0.9575."
    assert paragraph("GSM8K（5-shot，1,319 题）的得分为 0.9575。") == (
        "GSM8K（每题附 5 个示例，1,319 题）的得分为 0.9575。"
    )
    assert paragraph("GSM8K（5-shot（每题提示附 5 个示例））得分保持一致。") == (
        "GSM8K（每题附 5 个示例）得分保持一致。"
    )
    repeated = "GSM8K 每题附 5 个示例（每题提示附 5 个示例），实际评测 1,319 题。"
    clean = "GSM8K 每题附 5 个示例，实际评测 1,319 题。"
    assert paragraph(repeated) == paragraph(clean) == clean
    assert reader_field_issue("effects_and_limits", repeated, [source])
    distinct = "GSM8K 每题附 5 个示例（每题提示附 2 个示例）。"
    assert paragraph(distinct) == distinct
    assert paragraph("GSM8K（0-shot）准确率保持一致。") == "GSM8K（每题不附示例）准确率保持一致。"
    wrong = "模型启动成功，五样本评测得分为 0.9575。"
    assert "每题提示中附带" in reader_field_issue("effects_and_limits", wrong, [source])
    assert reader_field_issue("effects_and_limits", "五样本、1,319 题，得分为 0.9575。", [source])
    assert not reader_field_issue(
        "effects_and_limits",
        "模型启动成功，评测 1,319 题，每题附 5 个示例，得分为 0.9575。",
        [source],
    )
    assert not reader_field_issue(
        "effects_and_limits", wrong, [source, "We also evaluated five test samples."]
    )


def test_reader_keeps_standard_byte_units_with_their_readings():
    from sage_vllm_daily.daily_report.prose import unexplained_english

    assert unexplained_english("缓存占用约 105.38 GiB，固态盘写入 2.61 TB。") == []
    assert unexplained_english("用 GiB 参数决定 foo.TB 内存路径。") == ["GiB", "foo.TB"]


@pytest.mark.parametrize(
    ("source", "overstated", "scoped"),
    [
        (
            "GPU smoke test used dummy weights. The remote cache blocks matched.",
            "在实际设备上，远端缓存块逐项一致。",
            "用替代权重在实际设备上运行时，远端缓存块逐项一致。",
        ),
        (
            "The test uses real cache tensors and a fake transport. The resulting cache matches.",
            "测试中，缓存传输结果一致。",
            "使用真实缓存张量和模拟传输时，测试结果一致。",
        ),
        (
            "Send a vision request with the old setting.\n\nNo crash",
            "发送图像请求后未崩溃，请求可正常返回。",
            "使用所测设置发送图像请求后未再次崩溃。",
        ),
    ],
)
def test_reader_verification_preserves_the_observed_runtime_scope(source, overstated, scoped):
    from sage_vllm_daily.daily_report.reader_delivery import bind_reader_review, review_passages

    sources = {"body": source}
    _, catalog = review_passages(sources)
    fields = {
        "title_zh": "恢复特定设置下的运行",
        "problem": "原先这条运行路径无法完成验证。",
        "optimization": "按该设置选用匹配的运行路径。",
        "effects_and_limits": overstated,
    }
    reply = {
        "fields": {key: {"ok": True, "citations": list(catalog)} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": scoped,
                "display_quote": overstated,
                "citations": list(catalog),
            }
        ],
    }
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["status"] == "needs_revision"
    assert not receipt["fields"]["effects_and_limits"]["ok"]
    fields["effects_and_limits"] = scoped
    reply["key_facts"][0]["display_quote"] = scoped
    assert bind_reader_review(reply, fields, sources, catalog=catalog)["status"] == "verified"


def test_reader_binds_test_weights_to_the_corresponding_result():
    from sage_vllm_daily.daily_report.reader_delivery import _runtime_scope_issues

    citations = [
        {
            "quote": (
                "- The kernel using recorded routing indices was 19% faster.\n"
                "- The device test using dummy weights completed the step 16.7% faster."
            )
        }
    ]
    assert not _runtime_scope_issues("回放真实路由编号时，内核提速 19%。", citations)
    assert _runtime_scope_issues("设备测试的单步耗时降低 16.7%。", citations)
    assert not _runtime_scope_issues("使用替代权重时，设备测试的单步耗时降低 16.7%。", citations)


def test_reader_keeps_separate_activation_and_untested_platform_outside_a_smoke_test():
    from sage_vllm_daily.daily_report.reader_delivery import (
        _runtime_scope_issues,
        correct_runtime_scope,
    )

    citations = [
        {
            "quote": (
                "The encoder graph is opt-in. The dummy weights smoke test passed. "
                "No test on the other backend."
            )
        }
    ]
    condition = "编码器图需显式开启，另一后端未测试。"
    assert _runtime_scope_issues(condition, citations) == []
    assert _runtime_scope_issues("设备测试完成了请求。", citations)
    fields = {
        "title_zh": "减少填充行计算",
        "problem": "图回放仍计算填充行。",
        "optimization": "按有效行确定序列长度。",
        "effects_and_limits": condition,
    }
    receipt = {
        "key_facts": [
            {
                "display_field": "effects_and_limits",
                "display_quote": condition,
                "citations": citations,
            }
        ]
    }
    assert correct_runtime_scope(fields, receipt) is None


def test_reader_checks_which_side_of_the_baseline_topology_failed():
    from sage_vllm_daily.daily_report.reader_delivery import (
        _runtime_scope_issues,
        correct_runtime_scope,
    )

    citations = [
        {
            "quote": (
                "| Remote cache: prefill TP1 → decode TP4 and TP4 → TP1 | pass. TP4 → TP1 crashed on main. |"
            )
        }
    ]
    wrong = "解码并行四到预填充并行一在主线版本上崩溃。"
    assert _runtime_scope_issues(wrong, citations)
    assert not _runtime_scope_issues("预填充并行四到解码并行一在主线版本上崩溃。", citations)
    fields = {
        "title_zh": "修复不同并行规模的交接",
        "problem": "异构并行规模的缓存交接可能崩溃。",
        "optimization": "分别核对两端的缓存布局。",
        "effects_and_limits": wrong + "两个方向在修复后均能继续运行。",
    }
    receipt = {
        "key_facts": [
            {
                "kind": "boundary",
                "display_field": "effects_and_limits",
                "display_quote": wrong,
                "citations": citations,
            }
        ]
    }
    assert correct_runtime_scope(fields, receipt) == {
        **fields,
        "effects_and_limits": "预填充并行 4 到解码并行 1 在主线版本上崩溃。两个方向在修复后均能继续运行。",
    }


def test_reader_restores_distinct_test_conditions_to_their_own_sentences():
    from sage_vllm_daily.daily_report.reader_delivery import correct_runtime_scope

    field = "effects_and_limits"
    fields = {
        "title_zh": "修复缓存传输",
        "problem": "旧路径可能读错缓存。",
        "optimization": "按两端布局拆分。",
        field: "设备测试完成了请求。单元测试确认结果逐字节一致。",
    }
    receipt = {
        "key_facts": [
            {
                "display_field": field,
                "display_quote": "设备测试完成了请求。",
                "citations": [{"quote": "Device test with dummy weights: the request completed."}],
            },
            {
                "display_field": field,
                "display_quote": "单元测试确认结果逐字节一致。",
                "citations": [{"quote": "Unit test used a fake transport. The bytes matched."}],
            },
        ]
    }
    assert correct_runtime_scope(fields, receipt) == {
        **fields,
        field: "使用替代权重时，设备测试完成了请求。使用模拟传输的单元测试确认结果逐字节一致。",
    }
    assert (
        correct_runtime_scope(
            {**fields, field: "单元测试确认结果逐字节一致，传输为模拟。"},
            {
                "key_facts": [
                    {
                        "display_field": field,
                        "display_quote": "单元测试确认结果逐字节一致，传输为模拟。",
                        "citations": [
                            {"quote": "Unit test used a fake transport. The bytes matched."}
                        ],
                    }
                ]
            },
        )
        is None
    )


def test_reader_retries_a_scoped_effect_without_reopening_other_fields(monkeypatch):
    generator = ModelGenerator(None)
    field = "effects_and_limits"
    sources = {
        "device": "The device test used dummy weights. The request completed.",
        "unit": "The unit test uses fake transport. The resulting bytes matched.",
    }
    fields = {
        "title_zh": "修复缓存读取的兼容问题",
        "problem": "跨设备读取时会拿到错位的缓存。",
        "optimization": "读取前按两端布局拆分缓存块。",
        field: "设备测试完成了请求。本地校验的传输结果逐字节一致。",
    }
    first = "使用替代权重的设备测试完成了请求。本地校验的传输结果逐字节一致。"
    second = "使用替代权重的设备测试完成了请求。模拟传输的单元测试中，结果逐字节一致。"
    calls = []

    def generate(prompt, payload, identity, **options):
        calls.append(identity.split(":")[-1])
        if prompt == "reader_edit":
            assert payload["requested"] == [field]
            assert payload["approved"] == {
                key: value for key, value in fields.items() if key != field
            }
            if identity.endswith(":repair-scope"):
                assert payload["material"][field]["draft"] == first
                return json.dumps({field: [second]})
            return json.dumps({field: [first]})
        device, unit = payload["fields"][field].rstrip("。").split("。")
        return json.dumps(
            {
                "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
                "key_facts": [
                    {
                        "kind": "result",
                        "present": True,
                        "fact": device,
                        "display_quote": device,
                        "citations": ["p1"],
                    },
                    {
                        "kind": "boundary",
                        "present": True,
                        "fact": unit,
                        "display_quote": unit,
                        "citations": ["p2"],
                    },
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    final, receipt = generator.audit_reader_entry("scoped", fields, sources)
    assert receipt["status"] == "verified"
    assert final == {**fields, field: second}
    assert calls == ["initial", "repair", "recheck", "repair-scope", "scope-recheck"]


def test_reader_uses_the_same_plain_terms_for_draft_generation_and_verification():
    from sage_vllm_daily.daily_report.reader import paragraph

    assert paragraph("让投机器跳过本轮不用的投机草稿，保留下一轮的投机验证。") == (
        "让草稿生成器跳过本轮不用的草稿，保留下一轮的草稿验证。"
    )
    assert paragraph(
        "使用 dummy 权重和 fake transport 测试，logprobs 一致，/dev/shm 空间不足时走分片。"
    ) == ("使用替代权重和模拟传输测试，对数概率一致，系统共享内存区空间不足时走分片。")


def test_reader_retries_repair_with_the_concrete_local_rejection(monkeypatch):
    generator = ModelGenerator(None)
    fields = {
        "title_zh": "按配置选择注意力路径",
        "problem": "旧路径每轮重复读取序列长度。",
        "optimization": "在适用配置下改走新路径并复用序列长度。",
        "effects_and_limits": "所测配置的单步耗时降低。",
    }
    boundary = "小并行规模仍沿用旧路径。"
    fixed = fields["effects_and_limits"] + boundary
    sources = {
        "body": "Streaming Chat tests used a new path. FIA remains at small parallel sizes. "
        "The new path reads latent Q and reduced per-step time."
    }
    calls = []

    def generate(prompt, payload, identity, **_kwargs):
        calls.append(prompt)
        if prompt == "reader_edit":
            assert payload["requested"] == ["effects_and_limits"]
            if identity.endswith(":repair-local"):
                assert "用中文描述对象和动作" in payload["material"]["effects_and_limits"]["issue"]
                return json.dumps({"effects_and_limits": fixed})
            return json.dumps(
                {"effects_and_limits": "Streaming Chat 中的 latent Q 更快，FIA 用于较小规模。"}
            )
        changed = payload["fields"]["effects_and_limits"] == fixed
        return json.dumps(
            {
                "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
                "key_facts": [
                    {
                        "kind": "result",
                        "present": True,
                        "citations": ["p1"],
                        "display_refs": ["d4"],
                        "fact": fields["effects_and_limits"],
                    },
                    {
                        "kind": "boundary",
                        "present": changed,
                        "citations": ["p1"],
                        "display_refs": ["d5"] if changed else [],
                        "fact": boundary,
                    },
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    final, receipt = generator.audit_reader_entry("local-repair", fields, sources)
    # Source-backed English is advisory. The separate fact review still refuses
    # a rewrite that did not preserve the required boundary.
    assert final["effects_and_limits"] == fields["effects_and_limits"]
    assert receipt["status"] == "needs_revision"
    assert calls == [
        "reader_delivery_review",
        "reader_edit",
        "reader_delivery_review",
    ]


def test_reader_review_requires_the_earlier_branch_to_be_visible_in_the_cited_prose():
    from sage_vllm_daily.daily_report.reader_delivery import bind_reader_review, review_passages

    fields = {
        "title_zh": "只填充本地分片",
        "problem": "先填充完整张量时会写入其他分片。",
        "optimization": "先切分张量，再填充本地分片。",
        "effects_and_limits": "固定服务负载下，每词耗时从 52.12 降至 49.94 毫秒。",
    }
    sources = {
        "body": (
            "Allocate only the local shard. "
            "The deployment branch measured 52.12 to 49.94 ms before porting to main."
        )
    }
    _, catalog = review_passages(sources)
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": "移植前在部署分支上测得每词耗时从 52.12 降至 49.94 毫秒。",
                "citations": ["p1"],
                "display_refs": ["d4"],
            }
        ],
    }
    assert bind_reader_review(reply, fields, sources, catalog=catalog)["status"] == "needs_revision"
    fields["effects_and_limits"] = "原部署分支在固定服务负载下，每词耗时从 52.12 降至 49.94 毫秒。"
    assert bind_reader_review(reply, fields, sources, catalog=catalog)["status"] == "verified"


def test_ordering_chapter_isolation_numbering_and_source_preservation():
    batch, replies = fixture()
    original = batch.model_dump(mode="json")
    generator = ReplayGenerator(replies)
    report = assemble(batch, generator)
    cards = adapt_cards(batch)
    for key, ids in generator.calls:
        assert ids == [c.card_id for c in cards if c.content.chapter == key]
    assert len(generator.calls) == 6  # five grouping calls plus a paper-introduction call
    assert report.chapters[0].groups[0].title == "省去权重重复复制"
    assert [e.card.card_id for e in report.chapters[1].groups[0].entries] == ["q-2", "q-1"]
    assert report.numbers == {
        "s-v": "V1",
        "s-a": "A1",
        "q-2": "V2",
        "q-1": "A2",
        "f-1": "V3",
        "o-1": "V4",
        "o-2": "A3",
        "p-1": "P1",
    }
    assert report.diagram_numbers["output_return"] == ["V4"]
    assert report.diagram_numbers["resource_reclaim"] == ["A3"]
    assert report.diagram_numbers["decode"] == []
    assert not report.chapters[4].groups and not report.chapters[4].intro
    assert "见七 Decode" not in markdown(report)
    field_blocks = [b for b in blocks(report) if b.kind == "field"]
    assert len(field_blocks) == 3 * len(cards)
    assert "环节定位" not in markdown(report)
    assert batch.model_dump(mode="json") == original
    reversed_batch = batch.model_copy(update={"cards": list(reversed(batch.cards))})
    assert input_hash(reversed_batch) == input_hash(batch)
    assert assemble(reversed_batch, ReplayGenerator(replies)) == report
    # Model permutations must not affect the final order.
    for value in replies["groups"].values():
        value["groups"].reverse()
        for group in value["groups"]:
            group["card_ids"].reverse()
    assert assemble(batch, ReplayGenerator(replies)) == report


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["groups"].pop(),
        lambda r: r["groups"][0]["card_ids"].append("s-v"),
        lambda r: r["groups"][0]["card_ids"].append("q-1"),
        lambda r: r["groups"][0]["card_ids"].append("invented"),
        lambda r: r["groups"][0].update(title="   "),
        lambda r: r["groups"][0].update(title="# 标题"),
        lambda r: r["groups"][0].update(title="1. 标题"),
        lambda r: r["groups"][0].update(title="一、标题"),
        lambda r: r["groups"][0].update(title="（一）标题"),
        lambda r: r["groups"][0].update(body="forbidden"),
        lambda r: r["groups"][0].update(card_ids="s-v"),
        lambda r: r["groups"][0].update(card_ids=[3]),
        lambda r: r.update(chapter="startup"),
        lambda r: r["groups"][1].update(title=r["groups"][0]["title"]),
        lambda r: r["groups"][1].update(title="  " + r["groups"][0]["title"] + "  "),
    ],
)
def test_invalid_model_groups_fail_without_silently_dropping_cards(mutate):
    batch, replies = fixture()
    mutate(replies["groups"]["startup"])
    with pytest.raises(ValueError):
        assemble(batch, ReplayGenerator(replies))


@pytest.mark.parametrize(
    "field,value",
    [
        ("chapter", "unknown"),
        ("diagram_nodes", ["decode"]),
        ("diagram_nodes", ["output"]),
        ("diagram_nodes", ["decode", "decode"]),
        ("problem", ""),
        ("source_links", [{"label": "bad", "url": "javascript:alert(1)"}]),
    ],
)
def test_provisional_handoff_rejects_unreadable_structure(field, value):
    batch, _ = fixture()
    batch.cards[0]["report_content"][field] = value
    with pytest.raises(ValueError):
        adapt_cards(batch)


def test_no_fabricated_extension_or_merging_duplicate_work():
    batch, _ = fixture()
    del batch.cards[0]["report_content"]
    with pytest.raises(KeyError):
        adapt_cards(batch)
    batch, _ = fixture()
    duplicate = copy.deepcopy(batch.cards[-1])
    duplicate["event"]["event_id"] = "other-version"
    batch.cards.append(duplicate)
    with pytest.raises(ValueError, match="one work"):
        adapt_cards(batch)


@pytest.mark.parametrize(
    "change", ["original", "number", "diagram", "chapter", "intro", "group_order"]
)
def test_report_validation_detects_mutation(change):
    batch, replies = fixture()
    report = assemble(batch, ReplayGenerator(replies))
    if change == "original":
        report.chapters[0].groups[0].entries[0].card.content.effects_and_limits += "改变"
    elif change == "number":
        report.chapters[0].groups[0].entries[0].number = "V9"
    elif change == "diagram":
        report.diagram_numbers["prefill"].pop()
    elif change == "chapter":
        report.chapters.reverse()
    elif change == "group_order":
        report.chapters[0].groups.reverse()
    else:
        report.chapters[4].intro = "不应从图中位置复制正文条目。"
    with pytest.raises(ValueError):
        validate_report(report, adapt_cards(batch))


@pytest.mark.parametrize(
    "bad_summary",
    [
        " ",
        None,
        {"paragraphs": []},
        "## 一 本日归纳\n正文",
        "```json\n{}\n```",
        '{"summary":"正文"}',
    ],
)
def test_summary_is_complete_plain_body(bad_summary):
    batch, replies = fixture()
    replies["summary"] = bad_summary
    with pytest.raises(ValueError):
        assemble(batch, ReplayGenerator(replies))


def test_empty_batch_has_no_model_calls_and_keeps_all_eleven_sections():
    batch, replies = fixture()
    batch.cards = []

    class NeverCall:
        def group(self, *args):
            pytest.fail("empty chapter called model")

        def summarize(self, *args):
            pytest.fail("empty batch called model")

    report = assemble(batch, NeverCall())
    assert markdown(report).count("\n## ") == 11
    assert not report.numbers and all(not ids for ids in report.diagram_numbers.values())
    assert "来源范围见报告开头说明" in markdown(report)
    batch.coverage_notice = None
    batch.synthetic = False
    assert "本日未收录新的相关论文。" in markdown(assemble(batch, NeverCall()))


def test_same_card_can_be_regrouped_for_changed_peer_batch():
    batch, replies = fixture()
    first = assemble(batch, ReplayGenerator(replies))
    # This tests no permanent categories/cache, not the model's semantic judgment.
    second_batch = batch.model_copy(deep=True)
    second_batch.cards = [
        raw for raw in second_batch.cards if raw.get("event", {}).get("event_id") != "q-2"
    ]
    replies["groups"]["scheduling"] = {
        "intro": "本节关注连续登记范围的组织。",
        "groups": [{"title": "压缩连续登记范围", "card_ids": ["q-1"]}],
    }
    second = assemble(second_batch, ReplayGenerator(replies))
    assert first.chapters[1].groups[0].title != second.chapters[1].groups[0].title
    assert first.chapters[1].intro != second.chapters[1].intro
    assert "## 四 请求接入与调度\n\n" + second.chapters[1].intro in markdown(second)


def test_model_transport_uses_chapter_only_sources_and_independent_fact_review():
    batch, replies = fixture()
    requests = []

    def respond(request):
        payload = json.loads(request.content)
        requests.append(payload)
        text = payload["messages"][1]["content"]
        if ":facts" in text.split("\n", 1)[0]:
            fact_input = json.loads(html.unescape(text.split("\n", 1)[1].rsplit("\n", 1)[0]))
            result = {
                key: {
                    "source_fact": "来源事实",
                    "claim_fact": "草稿事实",
                    "ok": True,
                    "source_ids": [next(iter(fact_input["sources"]))],
                }
                for key in fact_input["claims"]
            }
        elif "daily-summary" in text:
            result = replies["summary"]
        else:
            key = next(
                key for key in replies["groups"] if "group:" + key in text or "intro:" + key in text
            )
            result = replies["groups"][key]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": result
                            if isinstance(result, str)
                            else json.dumps(result, ensure_ascii=False),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"total_tokens": 10, "prompt_tokens": 5, "completion_tokens": 5},
            },
        )

    with LLMClient(
        ModelConfig("https://model.invalid/v1", "fake"),
        transport=httpx.MockTransport(respond),
        api_key="offline-key",
    ) as client:
        report = assemble(batch, ModelGenerator(client))
        assert len(requests) == 14
        assert all("tools" not in p for p in requests)
        assert report.summary == replies["summary"]
        assert "Final JSON schema" not in requests[-2]["messages"][0]["content"]
        assert "支持身份" not in requests[-2]["messages"][1]["content"]

        supplied = json.loads(
            html.unescape(
                requests[-2]["messages"][1]["content"].split("\n", 1)[1].rsplit("\n", 1)[0]
            )
        )
        assert set(supplied) == {"entries"}
        assert len(supplied["entries"]) == len(batch.cards)
        assert set(supplied["entries"][0]) == {
            "title",
            "problem",
            "optimization",
            "effects_and_limits",
        }
        # The summary sees original per-card causal context, never generated group titles.
        assert report.chapters[0].groups[0].title not in json.dumps(supplied, ensure_ascii=False)
        assert "offline-key" not in client.trace.to_jsonl()
    with pytest.raises(ValueError):
        GroupReply.model_validate_json('```json {"groups": []} ```')


def test_live_group_retries_partition_and_keeps_every_card_on_failure():
    from sage_vllm_daily.agents import LLMClient
    from sage_vllm_daily.config import ModelConfig

    requests = []

    def incomplete(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": '{"intro":"本章介绍缓存。","groups":[{"title":"缓存","card_ids":["one"]}]}',
                        },
                    }
                ],
                "usage": {"total_tokens": 10},
            },
        )

    with LLMClient(
        ModelConfig("https://model.invalid/v1", "fake"),
        transport=httpx.MockTransport(incomplete),
        api_key="offline-key",
    ) as client:
        generator = ModelGenerator(client)
        reply = generator.group("scheduling", [{"card_id": "one"}, {"card_id": "two"}])
    assert len(requests) == 2
    assert reply.groups[0].card_ids == ["one", "two"]
    assert "待核查" in reply.intro
    assert generator.fallbacks == [
        {"stage": "group:scheduling", "reason": "group_members_not_exact_partition"}
    ]
    batch, replies = fixture()
    original_groups = replies["groups"]["scheduling"]["groups"]
    card_ids = [card_id for group in original_groups for card_id in group["card_ids"]]
    replies["groups"]["scheduling"] = {
        "intro": reply.intro,
        "groups": [{"title": reply.groups[0].title, "card_ids": card_ids}],
    }
    report = assemble(batch, ReplayGenerator(replies))
    visible = markdown(report)
    assert reply.intro not in visible
    assert reply.groups[0].title not in visible
    chapter = next(chapter for chapter in report.chapters if chapter.key == "scheduling")
    assert [entry.card.card_id for entry in chapter.groups[0].entries] == card_ids
    headings = {block.text for block in blocks(report) if block.kind == "h2"}
    assert all(
        f"{entry.number} {entry.card.content.title_zh}" in headings
        for entry in chapter.groups[0].entries
    )


def test_pending_prose_rechecks_order_and_repairs_only_the_rejected_field(monkeypatch):
    generator = ModelGenerator(None)
    evidence = "The blocks already held by the CPU outlive newer blocks it does not hold."
    correct = "已经转存到 CPU 的块留得更久，分配器先淘汰尚未转存的新块。"
    fields = {
        "problem": "分配器先淘汰已经转存到 CPU 的块。",
        "optimization": "调整缓存块的释放顺序。",
    }
    replies = [
        {"facts": [{"fact": correct, "source_id": "s1"}]},
        {
            "problem": {
                "source_fact": "来源事实",
                "claim_fact": "草稿事实",
                "ok": False,
                "source_ids": [],
            },
            "optimization": {
                "source_fact": "来源事实",
                "claim_fact": "草稿事实",
                "ok": True,
                "source_ids": ["s1"],
            },
        },
        {"problem": correct},
        {
            "problem": {
                "source_fact": "来源事实",
                "claim_fact": "草稿事实",
                "ok": True,
                "source_ids": ["s1"],
            }
        },
    ]
    payloads = []

    def generate(prompt, payload, identity, **kwargs):
        payloads.append(payload)
        return json.dumps(replies[len(payloads) - 1])

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.ground_pending("cache-order", fields, [evidence]) == {"problem": correct}
    assert payloads[0] == {"sources": {"s1": evidence}}
    assert payloads[2]["fields"] == ["problem"]
    assert payloads[-1]["claims"] == {"problem": correct}
    assert generator.fallbacks == []


@pytest.mark.parametrize(
    "wrong",
    ["整个模块的耗时由数百毫秒降到个位数毫秒。", "整个模块快了几倍。", "整个模块快了数倍。"],
)
def test_summary_cannot_transfer_measurements_between_modules(monkeypatch, wrong):
    generator = ModelGenerator(None)
    entries = [
        {
            "chapter": "六 P/D 分离部署的缓存交接",
            "title": "按需加载依赖",
            "effects_and_limits": "子模块降至 5.6–9.2 ms，整个模块仍需 3864–4364 ms。",
        }
    ]
    safe = "本次收录关注配置加载时的依赖开销，改动减少运行时不需要的导入。"
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append(prompt)
        if prompt == "summary_single":
            assert "chapter" not in payload["entries"][0]
        if len(calls) == 1:
            return wrong
        if prompt == "summary_single":
            assert "具体测量留给正文" in kwargs["correction"]
            return safe
        assert payload["claims"] == {"summary": safe}
        return json.dumps(
            {
                "summary": {
                    "source_fact": "来源事实",
                    "claim_fact": "草稿事实",
                    "ok": True,
                    "source_ids": ["s1"],
                }
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.summarize(entries) == safe
    assert calls == ["summary_single", "summary_single", "summary_review"]


def test_daily_overview_uses_only_distinct_themed_entries_and_keeps_full_review_sources(
    monkeypatch,
):
    generator = ModelGenerator(None)
    entries = [
        {
            "title": f"任务 {i}",
            "chapter": "六 P/D 分离部署的缓存交接",
            "problem": "重复搬运。",
            "optimization": "复用设备上的数据。",
            "effects_and_limits": "耗时降低 2 ms。仅在当前组件测试。",
        }
        for i in range(9)
    ]
    summary = "多项工作复用设备已有的数据，减少重复搬运。验证集中在组件路径。"
    stages = []

    def generate(prompt, payload, _identity, **kwargs):
        stages.append(prompt)
        if prompt == "summary_plan":
            assert "chapter" not in payload["entries"]["e1"]
            return json.dumps({"themes": [["e1", "e1"]] if len(stages) == 1 else [["e2", "e3"]]})
        if prompt == "summary_theme":
            assert [entry["title"] for entry in payload["entries"]] == ["任务 1", "任务 2"]
            assert payload["entries"][0]["effects_and_limits"] == "仅在当前组件测试。"
            if stages.count("summary_theme") == 1:
                return "两项改动都减少了 Decode阶段的数据搬运。"
            assert "同一阶段或部署方式" in kwargs["correction"]
            return summary
        assert len(payload["sources"]) == 2 and "2 ms" in payload["sources"]["s1"]
        return json.dumps(
            {
                "summary": {
                    "ok": True,
                    "source_ids": ["s1"],
                    "source_fact": "复用数据",
                    "claim_fact": "复用数据",
                }
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.summarize(entries) == summary
    assert stages == [
        "summary_plan",
        "summary_plan",
        "summary_theme",
        "summary_theme",
        "summary_review",
    ]


def test_daily_overview_rewrites_only_the_unconfirmed_theme(monkeypatch):
    generator = ModelGenerator(None)
    entries = [{"title": f"工作 {i}", "problem": "减少重复准备。"} for i in range(9)]
    first = "两项改动都复用已经准备好的数据。"
    second = "另一组工作减少重复准备，改为按需加载。"
    rejected = "另一组工作消除了全部加载成本。"
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append(identity)
        if prompt == "summary_plan":
            return '{"themes":[["e1","e2"],["e3","e4"]]}'
        if prompt == "summary_theme":
            if identity.endswith(":1"):
                return first
            return second if "事实无法由正文直接支持" in kwargs["correction"] else rejected
        assert len(payload["sources"]) == 2
        ok = payload["claims"]["summary"] != rejected
        return json.dumps(
            {
                "summary": {
                    "ok": ok,
                    "source_fact": "减少开销",
                    "claim_fact": "准备工作",
                    "source_ids": ["s1"],
                }
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.summarize(entries) == f"{first}\n\n{second}"
    assert calls.count("daily-summary:theme:1") == 1
    assert calls.count("daily-summary:theme:2") == 2


def test_daily_overview_uses_short_actions_when_theme_prose_is_too_long(monkeypatch):
    generator = ModelGenerator(None)
    entries = [
        {"title": f"改动 {i}", "problem": "重复搬运。", "optimization": "复用缓冲区。"}
        for i in range(9)
    ]
    lead = "几项工作都在减少重复搬运"
    actions = ["工作进程复用已经准备好的缓冲区", "传输时跳过对端已有的缓存块"]

    def generate(prompt, payload, _identity, **_kwargs):
        if prompt == "summary_plan":
            return '{"themes":[["e1","e2"]]}'
        if prompt == "summary_theme":
            return "优化改动。" * 40
        if prompt == "summary_compact":
            assert len(payload["entries"]) == 2
            return json.dumps({"lead": lead, "actions": actions})
        assert prompt == "summary_review" and len(payload["sources"]) == 2
        return '{"summary":{"source_fact":"复用已有数据","claim_fact":"避免重传","ok":true,"source_ids":["s1","s2"]}}'

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.summarize(entries) == "。".join([lead, *actions]) + "。"


def test_daily_overview_can_plan_with_numbered_lines_if_json_is_unusable(monkeypatch):
    generator = ModelGenerator(None)
    entries = [{"title": f"改动 {i}", "optimization": "复用缓冲区。"} for i in range(9)]
    overview = "本组改动减少重复准备。两个路径都复用已分配的缓冲区。"

    def generate(prompt, payload, _identity, **kwargs):
        if prompt == "summary_plan":
            return "e1 e2"
        if prompt == "summary_plan_lines":
            assert not kwargs["require_json"] and len(payload["entries"]) == 9
            return "e1 e2"
        if prompt == "summary_theme":
            assert len(payload["entries"]) == 2
            return overview
        return '{"summary":{"source_fact":"复用已有数据","claim_fact":"复用缓冲区","ok":true,"source_ids":["s1","s2"]}}'

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.summarize(entries) == overview


def test_unanchored_source_notes_do_not_erase_supported_prose(monkeypatch):
    generator = ModelGenerator(None)
    fields = {"problem": "消息内容为空时，请求在生成前失败。"}
    evidence = "The request fails before generation when the content array is empty."
    calls = []

    def generate(prompt, payload, _identity, **_kwargs):
        calls.append(prompt)
        if prompt == "fact_extract":
            return json.dumps({"facts": [{"fact": "无依据的事实", "source_id": "s99"}]})
        assert payload["source_notes"] == []
        assert payload["sources"] == {"s1": evidence}
        return json.dumps(
            {
                "problem": {
                    "source_fact": "空消息在生成前失败",
                    "claim_fact": "空消息在生成前失败",
                    "ok": True,
                    "source_ids": ["s1"],
                }
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.ground_pending("one", fields, [evidence]) == {}
    assert calls == ["fact_extract", "fact_review"]
    assert generator.fallbacks == []


@pytest.mark.parametrize("simplifies", [True, False])
def test_pending_rewrite_simplifies_or_keeps_verified_prose(monkeypatch, simplifies):
    generator = ModelGenerator(None)
    evidence = "On Ascend 310P the sampling module fails to import the nonexistent missing_symbol."
    corrected = "在 Ascend 310P 上，采样模块因导入了不存在的函数而加载失败。"
    with_term = "采样模块导入了不存在的 missing_symbol 函数，导致模块加载失败。"
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append(identity)
        if prompt == "fact_extract":
            return '{"facts":[]}'
        if prompt == "pending_prose":
            assert payload["fields"] == ["problem"]
            if identity.endswith(":repair"):
                return json.dumps({"problem": with_term})
            assert "一句" in kwargs["correction"]
            assert payload["reviewed_drafts"] == {"problem": with_term}
            assert payload["untranslated_terms"] == {"problem": ["missing_symbol"]}
            return json.dumps({"problem": corrected if simplifies else "所有设备都无法运行。"})
        supported = payload["claims"]["problem"] in {with_term, corrected}
        return json.dumps(
            {
                "problem": {
                    "source_fact": "采样模块无法导入函数",
                    "claim_fact": payload["claims"]["problem"],
                    "ok": supported,
                    "source_ids": ["s1"] if supported else [],
                }
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.ground_pending("sample", {"problem": "整套系统无法运行。"}, [evidence]) == {
        "problem": corrected if simplifies else with_term
    }
    assert calls[-4:] == [
        "pending-facts:sample:repair",
        "pending-facts:sample:repair:recheck",
        "pending-facts:sample:simplify",
        "pending-facts:sample:simplify:recheck",
    ]
    assert generator.fallbacks == (
        []
        if simplifies
        else [{"stage": "pending-facts:sample:problem", "reason": "pending_source_terms_retained"}]
    )


@pytest.mark.parametrize("bad_refs", [[], ["s99"], ["s1", {}]])
def test_invalid_fact_reference_does_not_reject_other_fields(monkeypatch, bad_refs):
    generator = ModelGenerator(None)
    row = {"source_fact": "来源事实", "claim_fact": "草稿事实", "ok": True}
    monkeypatch.setattr(
        generator,
        "_generate",
        lambda *_args, **_kwargs: json.dumps(
            {
                "problem": {**row, "source_ids": bad_refs},
                "optimization": {**row, "source_ids": ["s1"]},
            }
        ),
    )
    assert generator._fact_check(
        "one", {"problem": "问题", "optimization": "改法"}, {"s1": "original evidence"}
    ) == {"optimization"}


def test_rejected_chapter_intro_preserves_group_membership(monkeypatch):
    generator = ModelGenerator(None)
    groups = [{"title": "调整缓存回收顺序", "card_ids": ["one"]}]
    card = {"card_id": "one", "title": "调整缓存回收顺序"}

    def generate(prompt, payload, identity, **kwargs):
        if prompt == "grouping":
            return json.dumps({"intro": "已经转存的块先被淘汰。", "groups": groups})
        return json.dumps(
            {
                "intro": {
                    "source_fact": "来源事实",
                    "claim_fact": "草稿事实",
                    "ok": True,
                    "source_ids": ["s99"],
                }
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    reply = generator.group("resource_reclaim", [card])
    assert reply.groups[0].card_ids == ["one"]
    assert "淘汰" not in reply.intro
    assert generator.fallbacks[-1]["reason"] == "source_fact_unconfirmed"


@pytest.mark.parametrize("failure", [None, "reading_order", "cross_field", "review"])
def test_entry_skill_guards_repeated_readings_and_requires_review(monkeypatch, failure):
    generator = ModelGenerator(None)
    material = {
        "title": "Import cost",
        "fields": {
            "problem": "在启动时条件下，旧路径加载额外依赖。",
            "optimization": "本次修改：延迟导入。",
            "effects_and_limits": "CPU 两次对照为 main 4 / 5 ms，PR 2 / 1 ms。例行测试退出码为 9。",
        },
        "required_effect_numbers": ["4", "5", "2", "1"],
        "repeated_measurements": [
            {"unit": "ms", "baseline": {"values": ["4", "5"]}, "candidate": {"values": ["2", "1"]}}
        ],
    }
    draft = {
        "problem": "旧路径启动时加载额外依赖。",
        "optimization": "改为延迟导入。",
        "effects_and_limits": "CPU 上重复测量两次，main 为 4 / 5 ms，本 PR 为 2 / 1 ms。",
    }
    if failure == "reading_order":
        draft["effects_and_limits"] = draft["effects_and_limits"].replace("4 / 5", "5 / 4")
    if failure == "cross_field":
        draft["problem"] += "例行测试退出码为 9。"
    stages = []

    def generate(prompt, payload, identity, **kwargs):
        stages.append(prompt)
        assert kwargs["require_json"]
        if prompt == "skills/vllm-daily-writing/SKILL":
            assert (ROOT / "src/sage_vllm_daily/daily_report" / (prompt + ".md")).is_file()
            assert payload == material
            return json.dumps(draft)
        assert prompt == "prose_review" and kwargs["role"] == "review"
        assert payload["draft"] == draft
        return json.dumps({key: {"ok": failure != "review", "reason": "核对结果"} for key in draft})

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.polish_entry("test-card", material) == (None if failure else draft)
    assert len(stages) == (1 if failure in {"reading_order", "cross_field"} else 2)
    assert bool(generator.fallbacks) == bool(failure)


def test_reader_view_normalizes_a_nested_reply_before_review(monkeypatch):
    generator = ModelGenerator(None)
    fields = {
        "problem": "core/worker/sample.py 引用了不存在的函数名，触发 ImportError: missing symbol，采样路径无法加载。",
        "optimization": "改为导入实际导出的函数。",
        "effects_and_limits": "现有材料只提供了 CI 通过的说明。",
    }
    material = {
        "title": "Fix sampling import",
        "fields": fields,
        "reader_view": True,
        "needs_review": True,
        "repeated_measurements": [],
    }
    title = "修正采样模块的导入"
    edited = {**fields, "problem": "采样模块引用了不存在的函数名，导致采样路径无法加载。"}
    expected = {"title_zh": title, **edited}

    def generate(prompt, payload, *args, **kwargs):
        if prompt.endswith("/SKILL"):
            assert "sample.py" in payload["fields"]["problem"]
            assert "core/worker" not in payload["fields"]["problem"]
            assert "missing symbol" not in payload["fields"]["problem"]
            return json.dumps({"title_zh": title, "fields": edited})
        assert payload["draft"] == expected and payload["needs_review"] is True
        assert payload["fields"] == fields
        return json.dumps({key: {"ok": True, "reason": "保留证据范围"} for key in expected})

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.polish_entry("pending-card", material) == expected


@pytest.mark.parametrize("second_reply", ["unneeded", "fixed", "still_english"])
def test_plain_chinese_repairs_even_short_fields_and_leaves_test_names(monkeypatch, second_reply):
    from sage_vllm_daily.daily_report.prose import plain_chinese_fallback, unexplained_english

    generator = ModelGenerator(None)
    fields = {
        "problem": "content 为空时，复制 ValidatorIterator 失败。",
        "optimization": "在 GPU worker 上先把 content 转成 list。",
        "effects_and_limits": "Pydantic 回归测试覆盖 DeepSeek V4.1，未提供吞吐结果。",
    }
    material = {
        "title": "Fix message copy",
        "fields": fields,
        "reader_view": True,
        "plain_chinese": True,
        "repeated_measurements": [],
    }
    revised = {
        "problem": "消息内容为空时，复制一次性迭代器会失败。",
        "optimization": "在 GPU 工作进程上先把内容转成列表。",
    }

    def generate(prompt, payload, identity, **kwargs):
        if identity.endswith(":readability"):
            assert "draft" not in payload
            assert set(payload["fields"]) == {"problem", "optimization"}
            assert "不要保留任何文件名、函数名" in kwargs["correction"]
            assert payload["untranslated_terms"] == {
                "problem": ["ValidatorIterator", "content"],
                "optimization": ["content", "list", "worker"],
            }
            if second_reply == "unneeded":
                return json.dumps(revised)
            return json.dumps(
                {"problem": revised["problem"], "optimization": fields["optimization"]}
            )
        if identity.endswith(":readability:retry"):
            assert second_reply != "unneeded"
            assert set(payload["fields"]) == {"optimization"}
            text = revised["optimization"] if second_reply == "fixed" else fields["optimization"]
            return json.dumps({"optimization": text})
        if prompt.endswith("/SKILL"):
            return json.dumps({"title_zh": "修复空消息复制失败", **fields})
        assert payload["fields"] == fields
        assert payload["draft"]["problem"] == revised["problem"]
        return json.dumps({key: {"ok": True, "reason": "含义一致"} for key in payload["draft"]})

    monkeypatch.setattr(generator, "_generate", generate)
    result = generator.polish_entry("card", material)
    assert result["effects_and_limits"] == fields["effects_and_limits"]
    missing = second_reply == "still_english"
    assert ("optimization" in result) != missing
    assert not unexplained_english("昇腾 310P、GPU 上的 DeepSeek V4.1 和 Qwen3.8-27B。")
    assert set(plain_chinese_fallback({**fields, **result})) == (
        {"optimization"} if missing else set()
    )
    assert set(plain_chinese_fallback(fields)) == {"problem", "optimization"}


@pytest.mark.parametrize("choice", ["simplified", "first", "reject"])
def test_dense_reader_field_has_one_local_edit_and_fidelity_choice(monkeypatch, choice):
    generator = ModelGenerator(None)
    first = (
        "从 Request、Message、Content、Iterator、Model、Decoder、Handler 进入消息预处理。"
        + "空内容会保留一次性迭代器，深拷贝失败会中断请求。" * 4
    )
    fields = {
        "problem": first,
        "optimization": "复制前将迭代器转成列表。",
        "effects_and_limits": "通过回归测试。",
    }
    material = {
        "title": "Fix request copy",
        "fields": fields,
        "reader_view": True,
        "repeated_measurements": [],
    }
    simplified = "旧流程有时把空内容留成一次性迭代器。后续复制无法处理它，请求会中断。"
    stages = []

    def generate(prompt, payload, identity, **kwargs):
        stages.append(identity)
        if identity.endswith(":readability"):
            assert payload["draft"] == {"problem": first}
            return json.dumps({"problem": simplified})
        if prompt.endswith("/SKILL"):
            return json.dumps({"title_zh": "修复请求复制失败", **fields})
        assert payload["draft"]["problem"] == simplified
        assert payload["first_draft"] == {"problem": first}
        verdict = {key: {"ok": True, "reason": "保留证据范围"} for key in payload["draft"]}
        if choice == "first":
            verdict["problem"]["use_first"] = True
        if choice == "reject":
            verdict["problem"]["ok"] = False
        return json.dumps(verdict)

    monkeypatch.setattr(generator, "_generate", generate)
    accepted = generator.polish_entry("card", material)
    assert accepted["title_zh"] == "修复请求复制失败"
    assert (
        accepted.get("problem")
        == {"first": first, "simplified": simplified, "reject": None}[choice]
    )
    assert stages == ["prose:card", "prose:card:readability", "prose:card:review"]


def test_diagram_capacity_static_structure_and_wrong_position(tmp_path):
    batch, replies = fixture()
    report = assemble(batch, ReplayGenerator(replies))
    numbers = tmp_path / "numbers.json"
    numbers.write_text(json.dumps(report.diagram_numbers), encoding="utf-8")
    before = MASTER.read_bytes()
    generated = tmp_path / "flow.svg"
    fill(MASTER, numbers, generated)
    verify_diagram(MASTER, generated, report.diagram_numbers)
    assert MASTER.read_bytes() == before
    wrong = copy.deepcopy(report.diagram_numbers)
    wrong["prefill"].pop()
    with pytest.raises(ValueError):
        verify_diagram(MASTER, generated, wrong)
    numbers.write_text(
        json.dumps({"pd_transfer": ["V" + str(i) for i in range(1, 80, 2)]}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="fit"):
        fill(MASTER, numbers, tmp_path / "overflow.svg")
    with pytest.raises(ValueError, match="exists"):
        fill(MASTER, numbers, generated)


def test_diagram_compacts_crowded_numbers_without_losing_labels(tmp_path):
    from sage_vllm_daily.daily_report.diagram import SLOTS

    counts = {slot: [] for slot in SLOTS}
    counts["decode"] = [f"V{i}" for i in range(16, 25)] + ["A5", "A6", "V25", "A7"]
    numbers, output = tmp_path / "numbers.json", tmp_path / "flow.svg"
    numbers.write_text(json.dumps(counts), encoding="utf-8")
    fill(MASTER, numbers, output)
    verify_diagram(MASTER, output, counts)
    svg = output.read_text(encoding="utf-8")
    assert "V16–V24" in svg
    output.write_text(svg.replace("V16–V24", "V16–V23"), encoding="utf-8")
    with pytest.raises(ValueError, match="diagram labels differ"):
        verify_diagram(MASTER, output, counts)


def test_end_to_end_offline_exports_failure_status_and_no_overwrite(tmp_path, monkeypatch):
    pytest.importorskip("docx")
    pytest.importorskip("resvg_py")
    batch, replies = fixture()
    output = tmp_path / "ok"
    run_daily_report(INPUT, output, ReplayGenerator(replies))
    status = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert status["status"] == "completed_program_checks"
    assert status["semantic_quality"] == "not_assessed"
    assert status["checks"]["page_layout"] == "not_checked_by_runtime"
    assert status["checks"]["word_font_settings"] == "passed"
    assert status["checks"]["word_figure_alignment"] == "passed"
    report = assemble(batch, ReplayGenerator(replies))
    verify_exports(report, output)
    with pytest.raises(FileExistsError):
        run_daily_report(INPUT, output, ReplayGenerator(replies))
    (output / "report.md").write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="Markdown"):
        verify_exports(report, output)
    import sage_vllm_daily.orchestration.daily_report as chain

    def broken(*args):
        raise OSError("secret model response must never be logged")

    monkeypatch.setattr(chain, "word", broken)
    failed = tmp_path / "failed"
    with pytest.raises(DailyReportFailed, match="word"):
        run_daily_report(INPUT, failed, ReplayGenerator(replies))
    manifest = json.loads((failed / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "failed" and manifest["stage"] == "word"
    assert (failed / "report.md").is_file() and not (failed / "report.docx").exists()
    assert "secret model" not in (failed / "manifest.json").read_text(encoding="utf-8")


def test_invalid_replay_and_input_have_terminal_failure_manifest(tmp_path):
    _, replies = fixture()
    replies["input_sha256"] = "other-version"
    with pytest.raises(DailyReportFailed, match="input"):
        run_daily_report(INPUT, tmp_path / "wrong-version", ReplayGenerator(replies))
    invalid = tmp_path / "invalid.json"
    invalid.write_text("not json", encoding="utf-8")
    with pytest.raises(DailyReportFailed, match="input"):
        run_daily_report(invalid, tmp_path / "invalid", ReplayGenerator(replies))
    assert (
        json.loads((tmp_path / "invalid/manifest.json").read_text(encoding="utf-8"))["status"]
        == "failed"
    )


def test_json_schemas_and_packaged_master_are_synchronized():
    from sage_vllm_daily.contracts.daily_report import DailyReport, ReportContent

    for model in (DailyReportInput, ReportContent, DailyReport, GroupReply):
        stored = json.loads(
            (ROOT / f"examples/daily-report/{model.__name__}.schema.json").read_text(
                encoding="utf-8"
            )
        )
        assert stored == model.model_json_schema()
    assert (
        MASTER.read_bytes() == (ROOT / "docs/templates/daily-report/flow/master.svg").read_bytes()
    )


def test_frozen_model_response_replay_and_multiline_source_round_trip(tmp_path):
    pytest.importorskip("docx")
    pytest.importorskip("resvg_py")
    batch, replies = fixture()
    card = batch.cards[-1]["report_content"]
    card["problem"] = "第一行 & <文本> **原文**\n第二行 [条件](来源)\t制表"
    card["source_links"].append(
        {"label": "第二来源 & 边界", "url": "https://example.invalid/details?x=1&y=2"}
    )
    batch = DailyReportInput.model_validate(batch.model_dump(mode="json"))
    replies["input_sha256"] = input_hash(batch)
    source = tmp_path / "input.json"
    source.write_text(batch.model_dump_json(), encoding="utf-8")
    first = tmp_path / "first"
    run_daily_report(source, first, ReplayGenerator(replies))
    frozen = json.loads((first / "responses.json").read_text(encoding="utf-8"))
    second = tmp_path / "second"
    run_daily_report(source, second, ReplayGenerator(frozen))
    assert (first / "report.md").read_bytes() == (second / "report.md").read_bytes()
    assert (first / "numbers.json").read_bytes() == (second / "numbers.json").read_bytes()
    assert (first / "report.json").read_bytes() == (second / "report.json").read_bytes()


def test_cli_is_wired_to_real_offline_chain_and_returns_failure_code(tmp_path, monkeypatch, capsys):
    from sage_vllm_daily.cli import main

    args = [
        "sage-daily",
        "assemble-report",
        "--input",
        str(INPUT),
        "--responses",
        str(RESPONSES),
        "--output",
        str(tmp_path / "cli"),
    ]
    monkeypatch.setattr("sys.argv", args)
    assert main() == 0
    assert (tmp_path / "cli/report.docx").is_file()
    monkeypatch.setattr("sys.argv", args)
    assert main() == 2
    assert "no completed run" in capsys.readouterr().err


def test_partition_failure_records_specific_members_and_finishes(tmp_path):
    _, replies = fixture()
    replies["groups"]["startup"] = {
        "intro": "本节关注启动准备中的重复工作。",
        "groups": [{"title": "错误成员示例", "card_ids": ["s-v", "s-v", "unknown"]}],
    }
    with pytest.raises(DailyReportFailed):
        run_daily_report(INPUT, tmp_path / "failed-partition", ReplayGenerator(replies))
    manifest = json.loads((tmp_path / "failed-partition/manifest.json").read_text(encoding="utf-8"))
    assert manifest["stage"] == "group:startup"
    assert manifest["error_code"] == "group_members_not_exact_partition"
    assert manifest["check_details"] == {
        "missing_card_ids": ["s-a"],
        "unknown_card_ids": ["unknown"],
        "duplicate_card_ids": ["s-v"],
    }
    assert not (tmp_path / "failed-partition/report.md").exists()


def test_plain_summary_is_inserted_whole_without_support_id_processing():
    batch, replies = fixture()
    replies["summary"] = "第一段：减少重复工作。\n\n第二段：保留已说明的验证边界。"
    report = assemble(batch, ReplayGenerator(replies))
    assert report.summary == replies["summary"]
    body = markdown(report).split("## 一 本日归纳\n\n", 1)[1].split("\n## 二 ", 1)[0]
    assert body == replies["summary"] + "\n"
    assert isinstance(report.model_dump()["summary"], str)


def test_previous_structured_summary_replay_is_explicitly_rejected():
    _, replies = fixture()
    replies.pop("schema_version")
    replies["summary"] = {"paragraphs": [{"text": "旧正文", "card_ids": ["s-v"]}]}
    with pytest.raises(ValueError, match="0.3"):
        ReplayGenerator(replies)


@pytest.mark.parametrize(
    "require_json,content,finish,passes",
    [
        (False, "完整正文。\n\n第二段。", "stop", True),
        (True, "完整正文。", "stop", False),
        (False, "被截断的正文", "length", False),
        (False, "泄露 offline-key", "stop", False),
    ],
)
def test_shared_transport_plain_mode_retains_stop_and_credential_guards(
    require_json, content, finish, passes
):
    from sage_vllm_daily.agents.harness import Budget, HarnessError

    def respond(request):
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": content}, "finish_reason": finish}
                ],
                "usage": {"total_tokens": 5},
            },
        )

    with LLMClient(
        ModelConfig("https://model.invalid/v1", "fake"),
        transport=httpx.MockTransport(respond),
        api_key="offline-key",
    ) as client:

        def action():
            return client.complete(
                "research",
                [{"role": "user", "content": "正文"}],
                Budget("summary"),
                require_json=require_json,
            )

        if passes:
            assert action().message["content"] == content
        else:
            with pytest.raises(HarnessError):
                action()
        assert "offline-key" not in client.trace.to_jsonl()


@pytest.mark.parametrize("target", ["defaults", "heading", "linked_heading", "text_run"])
def test_word_font_theme_overrides_are_rejected(tmp_path, target):
    from xml.etree import ElementTree as ET
    from zipfile import ZipFile

    pytest.importorskip("docx")
    pytest.importorskip("resvg_py")
    batch, replies = fixture()
    output = tmp_path / "fonts"
    run_daily_report(INPUT, output, ReplayGenerator(replies))
    report = assemble(batch, ReplayGenerator(replies))
    path = output / "report.docx"
    with ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    part = "word/document.xml" if target == "text_run" else "word/styles.xml"
    root = ET.fromstring(parts[part])
    selectors = {
        "defaults": f"{w}docDefaults/{w}rPrDefault/{w}rPr/{w}rFonts",
        "heading": f"{w}style[@{w}styleId='Heading3']/{w}rPr/{w}rFonts",
        "linked_heading": f"{w}style[@{w}styleId='Heading3Char']/{w}rPr/{w}rFonts",
        "text_run": f".//{w}r/{w}rPr/{w}rFonts",
    }
    # An explicit font alongside eastAsiaTheme reproduces the original defect:
    # office applications can choose the theme font instead of Microsoft YaHei.
    fonts = root.find(selectors[target])
    assert fonts is not None and fonts.get(w + "eastAsia") == "Microsoft YaHei"
    fonts.set(w + "eastAsiaTheme", "majorEastAsia")
    parts[part] = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    with ZipFile(path, "w") as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    with pytest.raises(ValueError, match="Word font"):
        verify_exports(report, output)


def test_chinese_report_round_trip_with_legacy_windows_encoding(tmp_path, monkeypatch):
    pytest.importorskip("docx")
    pytest.importorskip("resvg_py")
    original_open = Path.open

    def legacy_open(path, mode="r", buffering=-1, encoding=None, errors=None, newline=None):
        if "b" not in mode and encoding in (None, "locale"):
            encoding = "cp1252"
        return original_open(path, mode, buffering, encoding, errors, newline)

    monkeypatch.setattr(Path, "open", legacy_open)
    # Prove that the simulated default reproduces the Windows CI failure.
    with pytest.raises(UnicodeDecodeError):
        with INPUT.open(encoding="locale") as stream:
            stream.read()
    batch, replies = fixture()
    problem = "中文编码样例：第一行\n第二行"
    batch.cards[-1]["report_content"]["problem"] = problem
    replies["input_sha256"] = input_hash(batch)
    source = tmp_path / "input.json"
    source.write_text(batch.model_dump_json(), encoding="utf-8")
    output = tmp_path / "report"
    run_daily_report(source, output, ReplayGenerator(replies))
    report = assemble(batch, ReplayGenerator(replies))
    verify_exports(report, output)
    assert "中文编码样例" in (output / "report.md").read_text(encoding="utf-8")
    assert json.loads((output / "manifest.json").read_text(encoding="utf-8"))["status"] == (
        "completed_program_checks"
    )


@pytest.mark.parametrize("intro", [" ", "第一句。\n第二句。", "## 章标题", '{"intro":"正文"}'])
def test_chapter_introduction_must_be_nonempty_plain_paragraph(intro):
    batch, replies = fixture()
    replies["groups"]["startup"]["intro"] = intro
    with pytest.raises(ValueError):
        assemble(batch, ReplayGenerator(replies))


def test_papers_have_daily_introduction_without_subgroups():
    batch, replies = fixture()
    report = assemble(batch, ReplayGenerator(replies))
    assert report.chapters[-1].intro == replies["groups"]["papers"]["intro"]
    paper_text = markdown(report).split("## 十一 论文", 1)[1]
    assert "P1 " in paper_text and "### （" not in paper_text
    replies["groups"]["papers"]["groups"] = [{"title": "不应创建的分组", "card_ids": ["p-1"]}]
    with pytest.raises(ValueError, match="subgroups"):
        assemble(batch, ReplayGenerator(replies))


def test_stable_pr_reference_survives_display_renumbering():
    batch, replies = fixture()
    raw = next(card for card in batch.cards if card.get("event", {}).get("event_id") == "f-1")
    source, target, earlier = (copy.deepcopy(raw) for _ in range(3))
    for card, identity, number in (
        (source, "reference-source", 64983),
        (target, "reference-target", 64980),
        (earlier, "earlier-work", 60000),
    ):
        card["event"].update(event_id=identity, pr_number=number)
    source["report_content"]["effects_and_limits"] = "在 vLLM PR #64980 的合成前置改动基础上验证。"
    batch.cards = [source, target]
    replies["groups"] = {
        "prefill": {
            "intro": "本节关注减少合成计算中的重复工作。",
            "groups": [{"title": "合成方法", "card_ids": ["reference-source", "reference-target"]}],
        }
    }
    first = assemble(batch, ReplayGenerator(replies))
    batch.cards.append(earlier)
    replies["groups"]["prefill"]["groups"] = [
        {"title": "合成条目" + str(i), "card_ids": [identity]}
        for i, identity in enumerate(["reference-source", "reference-target", "earlier-work"])
    ]
    second = assemble(batch, ReplayGenerator(replies))
    assert first.numbers["reference-target"] == "V1"
    assert second.numbers["reference-target"] == "V2"
    for report in (first, second):
        entry = next(
            e
            for ch in report.chapters
            for g in ch.groups
            for e in g.entries
            if e.card.card_id == "reference-source"
        )
        assert (
            entry.card.content.effects_and_limits == source["report_content"]["effects_and_limits"]
        )
        assert r"PR \#64980" in markdown(report)
        assert not report.chapters[4].groups and not report.chapters[4].intro
        assert "见七 Decode" not in markdown(report)
        assert report.numbers["reference-target"] in report.diagram_numbers["prefill"]
        assert report.numbers["reference-target"] not in report.diagram_numbers["decode"]


@pytest.mark.parametrize("target", ["image", "caption"])
def test_word_figure_and_caption_must_be_centered(tmp_path, target):
    from xml.etree import ElementTree as ET
    from zipfile import ZipFile

    pytest.importorskip("docx")
    pytest.importorskip("resvg_py")
    batch, replies = fixture()
    output = tmp_path / "alignment"
    run_daily_report(INPUT, output, ReplayGenerator(replies))
    report = assemble(batch, ReplayGenerator(replies))
    path = output / "report.docx"
    with ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    root = ET.fromstring(parts["word/document.xml"])
    for paragraph in root.iter(w + "p"):
        is_image = paragraph.find(".//" + w + "drawing") is not None
        text = "".join(t.text or "" for t in paragraph.iter(w + "t"))
        if (target == "image" and is_image) or (target == "caption" and text.startswith("图 1 ")):
            alignment = paragraph.find(w + "pPr/" + w + "jc")
            assert alignment is not None and alignment.get(w + "val") == "center"
            alignment.set(w + "val", "left")
            break
    else:
        pytest.fail("expected figure/caption not found")
    parts["word/document.xml"] = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    with ZipFile(path, "w") as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    with pytest.raises(ValueError, match="not centered"):
        verify_exports(report, output)


def test_word_pagination_styles_keep_chapters_compact(tmp_path):
    docx = pytest.importorskip("docx")
    pytest.importorskip("resvg_py")
    batch, replies = fixture()
    output = tmp_path / "empty-chapter"
    run_daily_report(INPUT, output, ReplayGenerator(replies))
    report = assemble(batch, ReplayGenerator(replies))
    doc = docx.Document(output / "report.docx")
    assert doc.styles["Normal"].paragraph_format.line_spacing == pytest.approx(1.12, abs=1 / 240)
    assert doc.styles["Heading 1"].paragraph_format.keep_with_next is True
    headings = {
        paragraph.text: paragraph
        for paragraph in doc.paragraphs
        if paragraph.style.name == "Heading 1"
    }
    paragraphs = {paragraph.text: paragraph for paragraph in doc.paragraphs}
    assert len(headings) == 11
    assert any(chapter.groups for chapter in report.chapters)
    assert any(not chapter.groups for chapter in report.chapters)
    for chapter in report.chapters:
        fmt = headings[chapter.title].paragraph_format
        if chapter.groups:
            assert fmt.space_before is None and fmt.space_after is None
            assert paragraphs[chapter.intro].paragraph_format.keep_with_next is True
        else:
            assert fmt.space_before.pt == 6 and fmt.space_after.pt == 3
    verify_exports(report, output)


def test_legacy_brief_word_and_markdown_use_three_separate_fields(tmp_path):
    from sage_vllm_daily.daily_report.render import word

    docx = pytest.importorskip("docx")
    pytest.importorskip("resvg_py")
    batch, replies = fixture()
    output = tmp_path / "brief-format"
    run_daily_report(INPUT, output, ReplayGenerator(replies))
    report = assemble(batch, ReplayGenerator(replies))
    card = next(
        entry.card
        for chapter in report.chapters
        for group in chapter.groups
        for entry in group.entries
        if entry.card.content.body is None and entry.card.content.source_links
    )
    content = card.content
    content.presentation = "brief"
    content.problem += "此处保留正文中的“优化方法：”字样。"
    content.source_links.append(
        content.source_links[0].model_copy(
            update={"label": "复核来源", "url": "https://example.com/brief-reference"},
        )
    )
    text = markdown(report)
    labels = ["问题：", "优化方法：", "效果与边界："]
    fields = [content.problem, content.optimization, content.effects_and_limits]
    assert " 短讯 " not in text
    assert "正文中的“优化方法：”" in text
    (output / "report.md").write_text(text, encoding="utf-8")
    word(report, output / "report.docx", output / "flow.png")
    paragraphs = docx.Document(output / "report.docx").paragraphs
    start = next(
        i for i, p in enumerate(paragraphs) if p.text.startswith(labels[0] + content.problem)
    )
    for paragraph, label, field in zip(paragraphs[start : start + 3], labels, fields, strict=True):
        assert paragraph.text.startswith(label + field)
        assert [run.text for run in paragraph.runs if run.bold] == [label]
    verify_exports(report, output)


def test_explicit_report_card_id_does_not_require_legacy_event_id():
    batch, _ = fixture()
    raw = next(card for card in batch.cards if "event" in card)
    raw["card_id"] = raw["event"].pop("event_id")
    assert any(card.card_id == raw["card_id"] for card in adapt_cards(batch))
