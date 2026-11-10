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
            return json.dumps({"optimization": [
                {"source_id": "s1", "quote": "only copies missing blocks"},
                {"source_id": "s1", "quote": "fabricated claim about throughput"},
                {"source_id": "s9", "quote": "only copies missing blocks"},
            ]})
        if prompt in {"reader_entry", "reader_edit"}:
            draft = {key: valid[key] for key in payload["requested"]}
            if not checked:
                draft["optimization"] = valid.get(bad_method, "改动描述未通过自动核对，具体做法见来源。")
            else:
                assert "sources" not in payload
                assert payload["material"]["optimization"]["excerpts"] == [
                    {"source_id": "s1", "quote": "only copies missing blocks"},
                ]
                assert payload["approved"] == {k: v for k, v in valid.items() if k != "optimization"}
            return json.dumps(draft)
        assert prompt in {"reader_review", "reader_effect_review"}
        checked.append(set(payload["claims"]))
        return json.dumps({key: {"source_fact": text, "claim_fact": text, "ok": True,
                                 "source_ids": ["s1"]} for key, text in payload["claims"].items()})

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.write_reader_entry("cache", {"body": source}) == valid
    assert checked == [{"title_zh", "problem"}, {"effects_and_limits"}, {"optimization"}]


def test_reader_repairs_measurement_scope_with_original_evidence(monkeypatch):
    generator = ModelGenerator(None)
    source = "The baseline is 20 ms.\n```python\nprint('repro')\n```\nThe new cache helper takes 15 ms. The end-to-end latency was unchanged."
    accepted = {"title_zh": "缩短缓存准备的等待时间", "problem": "旧缓存准备每次等待共享队列。",
                "optimization": "缓存准备改为复用已有的槽位。"}
    bad = "端到端延迟由 20 毫秒降至 15 毫秒。"
    good = "缓存准备耗时从 20 毫秒降至 15 毫秒，端到端延迟没有变化。"

    def generate(prompt, payload, *_args, **_kwargs):
        if prompt == "reader_entry":
            assert "print" not in payload["sources"]["s1"]
            return json.dumps({"effects_and_limits": bad})
        if prompt == "reader_evidence":
            assert "print" in payload["sources"]["s1"]
            return json.dumps({"effects_and_limits": [
                {"source_id": "s1", "quote": "The new cache helper takes 15 ms."},
            ]})
        if prompt == "reader_edit":
            assert payload["material"]["effects_and_limits"]["issue"] == "将端到端改为缓存准备，端到端没有变化。"
            return json.dumps({"effects_and_limits": [bad, good]})
        assert prompt == "reader_effect_review" and payload["sources"]["s1"] == source
        return json.dumps({key: {"source_fact": "缓存准备耗时下降", "claim_fact": claim,
                                "ok": claim == good, "source_ids": ["s1"],
                                "correction": "将端到端改为缓存准备，端到端没有变化。"}
                           for key, claim in payload["claims"].items()})

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.write_reader_entry("cache", {"body": source}, existing=accepted) == {
        **accepted, "effects_and_limits": good,
    }


def test_reader_retries_incomplete_review_without_rewriting(monkeypatch):
    generator = ModelGenerator(None)
    draft = {"title_zh": "预热时保留已分配缓存", "problem": "旧路径在预热后重新申请缓存。",
             "optimization": "将预热申请的缓存交给实际请求使用。",
             "effects_and_limits": "即时执行仍沿用原路径，CUDA 图复用预热缓存。"}
    calls = []

    def generate(prompt, payload, identity, **_kwargs):
        calls.append(prompt)
        if prompt == "reader_entry":
            return json.dumps({**draft, "effects_and_limits": "eager仍沿用原路径，CUDA Graph复用预热缓存。"})
        assert prompt in {"reader_review", "reader_effect_review"}
        claims = payload["claims"]
        if identity.endswith(":retry"):
            assert claims == {"effects_and_limits": draft["effects_and_limits"]}
        else:
            claims = {key: value for key, value in claims.items() if key != "effects_and_limits"}
        return json.dumps({key: {"source_fact": text, "claim_fact": text, "ok": True,
                                 "source_ids": ["s1"]} for key, text in claims.items()})

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.write_reader_entry("cache", {"body": "The graph uses the warmup cache."}) == draft
    assert calls == ["reader_entry", "reader_review", "reader_effect_review", "reader_effect_review"]


def test_reader_recovers_a_missing_comparison_after_behavior_retry(monkeypatch):
    generator = ModelGenerator(None)
    source = "The old release took 120 ms; the immediately preceding release took 90 ms; this PR takes 65 ms."
    accepted = {"title_zh": "预热后复用已有缓存", "problem": "旧路径每次重新申请缓存。",
                "optimization": "将预热申请的缓存交给后续请求。"}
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
            return json.dumps({key: {"source_fact": source, "claim_fact": text, "ok": text == complete,
                                    "source_ids": ["s1"], "correction": "补上直接上一版的 90 毫秒。"}
                               for key, text in payload["claims"].items()})
        return json.dumps({"effects_and_limits": partial})

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.write_reader_entry("cache", {"body": source}, existing=accepted) == {
        **accepted, "effects_and_limits": complete,
    }


def test_reader_prefers_a_reviewed_measurement_over_a_behavior_only_draft(monkeypatch):
    generator = ModelGenerator(None)
    source = "On an A100, benchmark latency was 120 ms before the change and 85 ms after the change."
    accepted = {"title_zh": "预热后复用已有缓存", "problem": "旧路径每次重新申请缓存。",
                "optimization": "将预热申请的缓存交给后续请求。"}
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
        return json.dumps({key: {"source_fact": source, "claim_fact": text, "ok": True,
                                "source_ids": ["s1"], "correction": ""}
                           for key, text in payload["claims"].items()})

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.write_reader_entry("cache", {"body": source}, existing=accepted) == {
        **accepted, "effects_and_limits": measured,
    }
    assert reviewed == [behavior, measured]


def test_reader_keeps_the_immediately_preceding_pr_in_the_same_measurement():
    from sage_vllm_daily.daily_report.reader import measurement_passages, reader_field_issue

    source = "A burst takes 4.8 s on main, 75 ms with #12345 and 65 ms with this PR."
    draft = "同一批请求的耗时由主线 4.8 秒降至本次的 65 毫秒。"
    revised = "同一批请求的耗时为主线 4.8 秒、上一版 75 毫秒、本次 65 毫秒。"
    assert "75 ms" in reader_field_issue("effects_and_limits", draft, [source])
    assert reader_field_issue("effects_and_limits", revised, [source]) is None
    assert reader_field_issue("effects_and_limits", draft.replace("65", "60"), [source]) is None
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


def test_reader_keeps_the_full_uncapped_comparison_instead_of_an_existing_shortcut():
    from sage_vllm_daily.daily_report.benchmarks import protected_benchmark

    source = ("The capped run took 43 ms. A single uncapped burst of 800 loads takes "
              "4.5 s on main, 110 ms with #12345 and 90 ms with this PR.")
    approved = {"title_zh": "减少缓存准入的重复计数", "problem": "旧调度器反复计算等待加载的缓存需求。",
                "optimization": "让调度器保留等待加载所需的缓存计数。",
                "effects_and_limits": "缓存计数开销下降。"}
    result = ModelGenerator(None).write_reader_entry("cache", {"body": source}, existing=approved)
    assert result["effects_and_limits"] == (
        "在 800 个加载的单次不限额突发中，单次调度耗时为主线 4.5 秒、上一版 #12345 110 毫秒、本次 90 毫秒。"
        "这组读数衡量调度开销。"
    )
    assert protected_benchmark({"body": source}).sources[0].quote in source


def test_reader_keeps_profiler_and_service_cases_separate():
    from sage_vllm_daily.daily_report.benchmarks import protected_benchmark

    source = ("Exact launch-count reduction (profile window, N=6 and N=18 identical): "
              "`_kernel` (the MXFP8 activation quant) **250 -> 120 per decode step**.\n"
              "Only N=3 (-3.1%) and N=18 (-2.3%) are outside the noise band; the rest is within it. "
              "I therefore do not claim a specific end-to-end gain for this PR;")
    benchmark = protected_benchmark({"body": source})
    assert "请求数为 6 和 18 的两个实测批次" in benchmark.render()
    assert "改动前 250 次、改动后 120 次" in benchmark.render()
    assert "仅请求数为 3 和 18 的批次改善超出波动范围" in benchmark.render()
    assert len(benchmark.sources) == 2


def test_reader_binds_mean_ttft_to_its_hardware_workload_and_parallel_settings():
    from sage_vllm_daily.daily_report.benchmarks import protected_benchmark

    source = ("## Performance\r\n- **Model:** `example/gemma-4-test`\r\n"
              "- **Hardware:** TPU v7x-8 (8 cores)\r\n"
              "- **Workload:** 512×512 images, 512 input tokens, 64 output tokens\r\n"
              "| Tensor Parallelism | Mean TTFT (ms) | Median TTFT (ms) |\r\n"
              "| :---: | :---: | :---: |\r\n"
              "| **TP=2** | **39,029.73 ms** | 40,205.52 ms |\r\n"
              "| **TP=8** | **17,705.13 ms** | 18,191.11 ms |\r\n")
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


def test_reader_overview_replaces_an_overlapping_theme_with_a_distinct_one():
    from sage_vllm_daily.daily_report.overview import select_themes

    entries = [{"title": title} for title in (
        "修正编码器图回放查询长度", "减少计算图回放次数", "隔离图回放缓冲区",
        "移除结构化输出模块的启动依赖", "暂停时选择保留外部缓存", "恢复请求前重建卸载键",
    )]
    assert select_themes(entries, [entries[:2], entries[2:4]]) == [entries[:2], entries[4:]]


def test_reader_overview_does_not_confuse_checkpoint_name_prefixes_with_cache_reuse():
    from sage_vllm_daily.daily_report.overview import select_themes

    entries = [{"title": title} for title in (
        "为 FP8 跳过检查增加后缀回退以修复嵌套前缀",
        "在跨编码器缓存命中时跳过重复视觉编码", "按缓存组传输键值状态",
    )]
    assert select_themes(entries, [entries[:2]], limit=1) == [entries[1:]]


def test_failed_analysis_can_use_its_own_archive_without_promoting_card():
    from sage_vllm_daily.contracts.daily_report import PRCandidate
    from sage_vllm_daily.daily_report.production import pending_display_card
    from sage_vllm_daily.daily_report.reader import apply_reader_projection

    batch, _ = fixture()
    batch.cards = []
    candidate = PRCandidate(repository="vllm-project/vllm", pr_number=100, title="Cache transfer")
    pending = pending_display_card(candidate=candidate)
    batch.pending_cards = [pending]
    valid = {"title_zh": "只传输缺失的缓存块", "problem": "工作进程会复制整份缓存。",
             "optimization": "只复制接收端缺失的缓存块。", "effects_and_limits": "接收端已有的缓存块可直接复用。"}
    assert apply_reader_projection(batch, {}, {}, lambda *_: valid)[pending.card_id]["sources"] == []
    assert not apply_reader_projection(
        batch, {}, {"github:pull:vllm-project/vllm:100": {"body": "Copy only missing blocks."}},
        lambda *_: valid,
    )
    assert pending.needs_review and pending.content.reader_checked
    assert pending.content.effects_and_limits == valid["effects_and_limits"]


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
        return json.dumps({"summary": {"ok": ok, "source_fact": "减少开销",
                                       "claim_fact": "准备工作", "source_ids": ["s1"]}})

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.summarize(entries) == f"{first}\n\n{second}"
    assert calls.count("daily-summary:theme:1") == 1
    assert calls.count("daily-summary:theme:2") == 2


def test_daily_overview_uses_short_actions_when_theme_prose_is_too_long(monkeypatch):
    generator = ModelGenerator(None)
    entries = [{"title": f"改动 {i}", "problem": "重复搬运。", "optimization": "复用缓冲区。"}
               for i in range(9)]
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
        json.dumps({"pd_transfer": ["V" + str(i) for i in range(1, 80)]}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="fit"):
        fill(MASTER, numbers, tmp_path / "overflow.svg")
    with pytest.raises(ValueError, match="exists"):
        fill(MASTER, numbers, generated)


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


def test_explicit_report_card_id_does_not_require_legacy_event_id():
    batch, _ = fixture()
    raw = next(card for card in batch.cards if "event" in card)
    raw["card_id"] = raw["event"].pop("event_id")
    assert any(card.card_id == raw["card_id"] for card in adapt_cards(batch))
