"""Synthetic HTTP model replies through production assembly and all delivery formats."""

import copy
import html
import json
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.daily_report import (
    DailyReport,
    DailyReportInput,
    GroupReply,
    PROutcome,
)
from sage_vllm_daily.daily_report.adapter import adapt_cards
from sage_vllm_daily.daily_report.assembly import CHAPTERS, assemble, validate_report
from sage_vllm_daily.daily_report.generation import ModelGenerator, ReplayGenerator
from sage_vllm_daily.daily_report.render import (
    blocks,
    markdown,
    verify_exports,
)
from sage_vllm_daily.orchestration.daily_report import run_daily_report

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples/daily-report"
PROBLEMS = {
    "startup": "模型启动时重复复制权重导致准备开销增加",
    "scheduling": "长请求占用队列导致短请求等待时间增加",
    "prefill": "输入计算的中间结果反复读写",
    "pd_transfer": "分离部署时重复搬运接收端已有的缓存块",
    "decode": "逐词生成时重复计算可复用的缓存索引",
    "speculative": "验证候选词时重复执行已有的准备工作",
    "output_return": "逐项发送结果通知造成额外开销",
    "resource_reclaim": "请求结束后逐项登记待回收资源",
    "papers": "分块计算占用过多临时存储",
}
SUMMARIES = {key: "本章关注" + problem + "的问题。" for key, problem in PROBLEMS.items()}
FRONT = {
    "overview_chapter_summary": "本日合成材料关注请求等待、缓存搬运与生成计算中的重复工作。",
    "flow_chapter_summary": "本章说明工程条目在推理流程中的位置及两条生成分支的关系。",
}


def all_chapters():
    batch = DailyReportInput.model_validate_json((EXAMPLES / "input.json").read_text("utf-8"))
    engine = next(raw for raw in batch.cards if raw.get("event"))
    paper = next(raw for raw in batch.cards if raw.get("origin"))
    cards = []
    for index, key in enumerate(CHAPTERS, 1):
        raw = copy.deepcopy(paper if key == "papers" else engine)
        if key != "papers":
            raw["event"].update(event_id="synthetic-" + key, pr_number=1000 + index)
            raw["report_content"]["source_links"] = [
                {
                    "label": f"合成 PR #{1000 + index}",
                    "url": f"https://github.com/{raw['event']['repository']}/pull/{1000 + index}",
                }
            ]
        content = raw["report_content"]
        content.update(
            chapter=key,
            diagram_nodes=[] if key == "papers" else [key],
            title_zh="处理" + PROBLEMS[key],
            problem=PROBLEMS[key] + "。",
            optimization="改为批量处理该章所述工作。",
            effects_and_limits="仅为合成测试材料，尚未实测收益。",
        )
        if key == "decode":
            content["body"] = "问题：" + PROBLEMS[key] + "。\n\n方法：复用已有索引；尚未实测收益。"
        cards.append(raw)
    batch.cards = cards
    return batch


def model_responder(requests, *, reject=None, missing=False):
    def respond(request):
        envelope = json.loads(request.content)
        text = envelope["messages"][1]["content"]
        identity = text.split("\n", 1)[0]
        data = json.loads(html.unescape(text.split("\n", 1)[1].rsplit("\n", 1)[0]))
        requests.append((identity, data))
        if "claims" in data:
            output = {
                key: {
                    "source_fact": "合成来源中的事实",
                    "claim_fact": "合成草稿中的事实",
                    "ok": key != reject,
                    "source_ids": (data.get("source_notes") or {}).get(key)
                    or [next(iter(data["sources"]))],
                }
                for key in data["claims"]
            }
        elif "max_themes" in data:
            output = {"themes": [list(data["entries"])[:3]]}
        elif "cards" in data:
            key = next(key for key in CHAPTERS if ":" + key in identity)
            # Final prose and stable identities are scoped to this chapter only.
            assert len(data["cards"]) == 1
            row = data["cards"][0]
            assert row["card_id"] and row["work_id"] and row["source_links"]
            assert PROBLEMS[key] in (row.get("body") or row["problem"])
            assert all(
                problem not in json.dumps(row, ensure_ascii=False)
                for other, problem in PROBLEMS.items()
                if other != key
            )
            if key == "decode":
                assert "body" in row and "problem" not in row
            output = {
                "intro": "本章引入" + PROBLEMS[key] + "的问题。",
                "groups": []
                if key == "papers"
                else [{"title": "处理本章重复工作", "card_ids": [row["card_id"]]}],
            }
            if not missing:
                output["chapter_summary"] = SUMMARIES[key]
        elif "overview" in data:
            assert data["overview"] == FRONT["overview_chapter_summary"]
            assert "常规生成与推测解码是可选分支" in data["flow"]
            assert "问题总结：" not in data["flow"]
            output = FRONT
        else:
            assert "entries" in data
            output = FRONT["overview_chapter_summary"]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": output
                            if isinstance(output, str)
                            else json.dumps(output, ensure_ascii=False),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
            },
        )

    return respond


def test_live_generation_entry_writes_all_eleven_summaries_and_replays_without_changes(tmp_path):
    batch = all_chapters()
    original = batch.model_dump(mode="json")
    source = tmp_path / "input.json"
    source.write_text(batch.model_dump_json(), encoding="utf-8")
    requests = []
    with LLMClient(
        ModelConfig("https://model.invalid/v1", "fake"),
        transport=httpx.MockTransport(model_responder(requests)),
        api_key="offline-key",
    ) as client:
        output = run_daily_report(source, tmp_path / "generated", ModelGenerator(client))
    report = DailyReport.model_validate_json((output / "report.json").read_text("utf-8"))
    assert {ch.key: ch.chapter_summary for ch in report.chapters} == SUMMARIES
    assert report.overview_chapter_summary == FRONT["overview_chapter_summary"]
    assert report.flow_chapter_summary == FRONT["flow_chapter_summary"]
    assert all(ch.intro != ch.chapter_summary for ch in report.chapters)
    assert [block.text for block in blocks(report) if block.kind == "h1"] == [
        "一 本日归纳",
        "二 推理流程与优化位置",
        *CHAPTERS.values(),
    ]
    docx = pytest.importorskip("docx")
    paragraphs = [p.text for p in docx.Document(output / "report.docx").paragraphs]
    md = (output / "report.md").read_text("utf-8")
    for summary in [*FRONT.values(), *SUMMARIES.values()]:
        assert paragraphs.count("问题总结：" + summary) == 1
        assert md.count("**问题总结：**" + summary) == 1
    verify_exports(report, output)
    assert batch.model_dump(mode="json") == original
    manifest = json.loads((output / "manifest.json").read_text("utf-8"))
    assert manifest["checks"]["chapter_summaries"] == "passed"
    assert manifest["status"] == "completed_program_checks"
    assert manifest["semantic_quality"] == "not_assessed"
    assert (
        len(requests) == 23
    )  # Nine chapter calls/reviews, day planner/overview/review, front matter/review.
    replies = json.loads((output / "responses.json").read_text("utf-8"))
    replay = run_daily_report(source, tmp_path / "replay", ReplayGenerator(replies))
    for name in ("report.json", "report.md", "numbers.json"):
        assert (output / name).read_bytes() == (replay / name).read_bytes()
    assert "offline-key" not in (output / "model.trace.jsonl").read_text("utf-8")


@pytest.mark.parametrize("reject", ["chapter_summary", "flow_chapter_summary"])
def test_unconfirmed_summary_is_omitted_and_cannot_be_hidden_by_candidate_coverage(
    tmp_path, reject
):
    batch = all_chapters()
    batch.cards = [batch.cards[0]]
    first = adapt_cards(batch)[0]
    batch.pr_outcomes = [
        {
            "candidate": {
                "repository": batch.cards[0]["event"]["repository"],
                "pr_number": 1001,
                "title": first.content.title_zh,
            },
            "status": "included",
            "reason": "合成输入已收录",
        }
    ]
    batch.pr_outcomes = [PROutcome.model_validate(row) for row in batch.pr_outcomes]
    batch = DailyReportInput.model_validate(batch.model_dump(mode="json"))
    source = tmp_path / "input.json"
    source.write_text(batch.model_dump_json(), encoding="utf-8")
    with LLMClient(
        ModelConfig("https://model.invalid/v1", "fake"),
        transport=httpx.MockTransport(model_responder([], reject=reject)),
        api_key="offline-key",
    ) as client:
        output = run_daily_report(source, tmp_path / "rejected", ModelGenerator(client))
    report = json.loads((output / "report.json").read_text("utf-8"))
    manifest = json.loads((output / "manifest.json").read_text("utf-8"))
    assert manifest["candidate_coverage"]["pending"] == 0
    assert manifest["status"] == "partial_draft"
    assert manifest["checks"]["chapter_summaries"] == "incomplete"
    assert report["chapters"][0]["groups"][0]["entries"][0]["card"]["card_id"] == first.card_id
    assert "待核查" not in (output / "report.md").read_text("utf-8")
    frozen = json.loads((output / "responses.json").read_text("utf-8"))
    assert frozen["chapter_summary_policy"] == "chapter-summary/0.1"
    replayed = run_daily_report(source, tmp_path / "rejected-replay", ReplayGenerator(frozen))
    assert json.loads((replayed / "manifest.json").read_text("utf-8"))["status"] == "partial_draft"
    if reject == "chapter_summary":
        assert "chapter_summary" not in report["chapters"][0]
        assert report["chapters"][0]["intro"].startswith("本章引入")
    else:
        assert "flow_chapter_summary" not in report
        assert report["overview_chapter_summary"] == FRONT["overview_chapter_summary"]


@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        3,
        [],
        "只有英文 English" + "。第二句。",
        "第一句。第二句。",
        "第一行\n第二行",
        "**问题**",
        "Only English.",
        '{"中文":"JSON"}',
        "问题总结：已有前缀",
        "中" * 181,
    ],
)
def test_invalid_optional_summaries_are_rejected(value):
    with pytest.raises(ValidationError):
        GroupReply.model_validate({"intro": "导语。", "groups": [], "chapter_summary": value})


def test_missing_live_field_retries_without_inventing_a_summary_or_dropping_cards(monkeypatch):
    generator = ModelGenerator(None)
    calls = []

    def missing(*args, **kwargs):
        calls.append(args)
        return json.dumps(
            {"intro": "旧响应导语。", "groups": [{"title": "旧分组", "card_ids": ["one"]}]}
        )

    monkeypatch.setattr(generator, "_generate", missing)
    reply = generator.group("startup", [{"card_id": "one", "problem": "重复复制。"}])
    assert len(calls) == 2
    assert reply.chapter_summary is None
    assert reply.groups[0].card_ids == ["one"]
    assert generator.fallbacks[-1]["reason"] == "chapter_summary_missing"


def test_front_matter_rejects_a_summary_citing_the_other_chapter(monkeypatch):
    generator = ModelGenerator(None)

    def generate(prompt, payload, *args, **kwargs):
        if prompt == "chapter_front_matter":
            return json.dumps(FRONT)
        return json.dumps(
            {
                key: {"source_fact": "来源", "claim_fact": "稿件", "ok": True, "source_ids": ["s2"]}
                for key in payload["claims"]
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.summarize_front_matter({"overview": "当天问题。", "flow": "流程说明。"}) == {
        "flow_chapter_summary": FRONT["flow_chapter_summary"]
    }


def test_legacy_reports_and_frozen_replies_remain_readable_without_default_summaries(tmp_path):
    batch = DailyReportInput.model_validate_json((EXAMPLES / "input.json").read_text("utf-8"))
    replies = json.loads((EXAMPLES / "responses.json").read_text("utf-8"))
    replies.pop("front_matter_summaries")
    replies.pop("chapter_summary_policy")
    for reply in replies["groups"].values():
        reply.pop("chapter_summary")
    output = run_daily_report(
        EXAMPLES / "input.json", tmp_path / "legacy", ReplayGenerator(replies)
    )
    report = DailyReport.model_validate_json((output / "report.json").read_text("utf-8"))
    validate_report(report, adapt_cards(batch))
    assert "问题总结：" not in markdown(report)
    assert all(ch.chapter_summary is None for ch in report.chapters)
    assert (
        json.loads((output / "manifest.json").read_text("utf-8"))["checks"]["chapter_summaries"]
        == "legacy_not_provided"
    )
    verify_exports(report, output)
    empty = assemble(batch.model_copy(update={"cards": []}), ModelGenerator(None))
    assert all(ch.chapter_summary is None for ch in empty.chapters)
    empty.chapters[0].chapter_summary = "不能为空章编造关注点。"
    with pytest.raises(ValueError, match="empty chapter"):
        validate_report(empty, [])


def test_pending_summary_input_preserves_the_actual_displayed_fields_and_review_state(monkeypatch):
    batch = all_chapters()
    batch.cards = [batch.cards[0]]
    batch.cards[0]["display_needs_review"] = True
    original = adapt_cards(batch)[0]
    generator = ModelGenerator(None)
    captured = []

    def generate(prompt, payload, *args, **kwargs):
        if prompt == "grouping":
            row = payload["cards"][0]
            assert row["needs_review"] is True
            assert row["effects_and_limits"] == original.content.effects_and_limits
            return json.dumps(
                {
                    "intro": "本章介绍待核查工作。",
                    "chapter_summary": "本章关注权重准备中的重复工作，具体效果仍待核查。",
                    "groups": [{"title": "权重准备", "card_ids": [original.card_id]}],
                }
            )
        if prompt in {"fact_review", "summary_review"}:
            captured.extend(payload["sources"].values())
            return json.dumps(
                {
                    key: {
                        "source_fact": "原文",
                        "claim_fact": "稿件",
                        "ok": True,
                        "source_ids": ["s1"],
                    }
                    for key in payload["claims"]
                }
            )
        return (
            FRONT["overview_chapter_summary"]
            if prompt in {"summary_day", "summary_single", "summary"}
            else json.dumps(FRONT)
        )

    monkeypatch.setattr(generator, "_generate", generate)
    assemble(batch, generator)
    assert any("该条目仍需人工核查" in source for source in captured)


def test_report_schemas_exported_by_the_contract_tool_match_the_authoritative_examples(tmp_path):
    from sage_vllm_daily.devtools.export_contracts import export_contracts

    export_contracts(tmp_path)
    index = json.loads((tmp_path / "daily-report-schemas.json").read_text("utf-8"))
    assert "DailyReport" in index
    for filename in index.values():
        assert json.loads((tmp_path / filename).read_text("utf-8")) == json.loads(
            (EXAMPLES / filename).read_text("utf-8")
        )
    schema = json.loads((tmp_path / index["DailyReport"]).read_text("utf-8"))
    assert "chapter_summary" not in schema["$defs"]["DailyChapter"]["required"]
    assert "overview_chapter_summary" not in schema["required"]


def test_new_failed_replay_keeps_missing_summaries_distinct_from_legacy(tmp_path):
    replies = json.loads((EXAMPLES / "responses.json").read_text("utf-8"))
    replies["front_matter_summaries"] = {}
    for reply in replies["groups"].values():
        reply.pop("chapter_summary")
    output = run_daily_report(
        EXAMPLES / "input.json", tmp_path / "failed-summaries", ReplayGenerator(replies)
    )
    manifest = json.loads((output / "manifest.json").read_text("utf-8"))
    assert manifest["status"] == "partial_draft"
    assert manifest["checks"]["chapter_summaries"] == "incomplete"
    assert set(manifest["missing_chapter_summaries"]) == {
        *replies["groups"],
        "overview_chapter_summary",
        "flow_chapter_summary",
    }
    assert "问题总结：" not in (output / "report.md").read_text("utf-8")


def test_model_transport_failure_does_not_invent_a_summary(monkeypatch):
    from sage_vllm_daily.agents.harness import HarnessError

    generator = ModelGenerator(None)

    def unavailable(*args, **kwargs):
        raise HarnessError("Model service unavailable")

    monkeypatch.setattr(generator, "_generate", unavailable)
    reply = generator.group("decode", [{"card_id": "one", "problem": "索引重复计算。"}])
    assert reply.chapter_summary is None
    assert reply.groups[0].card_ids == ["one"]
    assert generator.fallbacks[-1]["reason"] == "HarnessError"


@pytest.mark.parametrize(
    "failure,expected_calls,accepted",
    [
        ("invalid_json", 2, True),
        ("protocol", 2, True),
        ("unavailable", 1, False),
        ("semantic_rejection", 1, False),
    ],
)
def test_summary_fact_review_retries_only_invalid_json_with_unchanged_sources(
    monkeypatch, failure, expected_calls, accepted
):
    from sage_vllm_daily.agents.harness import HarnessError

    generator = ModelGenerator(None)
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append((copy.deepcopy(payload), identity, kwargs))
        if len(calls) == 1:
            if failure == "invalid_json":
                return "{"
            if failure == "protocol":
                raise HarnessError("Model output failed JSON or protocol validation")
            if failure == "unavailable":
                raise HarnessError("Model request failed with HTTP 503")
        return json.dumps(
            {
                "chapter_summary": {
                    "source_fact": "重复处理已有缓存。",
                    "claim_fact": "重复缓存处理。",
                    "ok": failure != "semantic_rejection",
                    "source_ids": ["s1"],
                }
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    result = generator._fact_check(
        "group:decode:facts", {"chapter_summary": "重复缓存处理。"}, {"s1": "重复处理已有缓存。"}
    )
    assert result == ({"chapter_summary"} if accepted else set())
    assert len(calls) == expected_calls
    if expected_calls == 2:
        assert calls[0][0] == calls[1][0]
        assert calls[1][1] == "group:decode:facts:protocol-retry"
        assert "不改变事实标准" in calls[1][2]["correction"]


@pytest.mark.parametrize("claim,expected_calls", [("chapter_summary", 2), ("intro", 1)])
def test_invalid_review_json_still_fails_after_the_summary_only_retry(
    monkeypatch, claim, expected_calls
):
    generator = ModelGenerator(None)
    calls = []

    def malformed(*args, **kwargs):
        calls.append(args)
        return "{"

    monkeypatch.setattr(generator, "_generate", malformed)
    assert generator._fact_check("one", {claim: "问题。"}, {"s1": "原文。"}) == set()
    assert len(calls) == expected_calls


@pytest.mark.parametrize(
    "shape",
    ["dict", "list", "duplicate", "unknown", "missing", "bad_key", "foreign_source", "negative"],
)
def test_summary_review_envelopes_preserve_identity_and_fact_verdicts(monkeypatch, shape):
    generator = ModelGenerator(None)
    verdict = {
        key: {
            "source_fact": "原文中的重复工作。",
            "claim_fact": "重复工作。",
            "ok": True,
            "source_ids": ["s1"],
        }
        for key in ("intro", "chapter_summary")
    }
    if shape == "foreign_source":
        verdict["chapter_summary"]["source_ids"] = ["s99"]
    if shape == "negative":
        verdict["chapter_summary"]["ok"] = False
    rows = [{"key": key, **row} for key, row in verdict.items()]
    if shape == "duplicate":
        rows.append(dict(rows[-1]))
    elif shape == "unknown":
        rows[-1]["key"] = "foreign"
    elif shape == "missing":
        rows.pop()
    elif shape == "bad_key":
        rows[-1]["key"] = []
    wrapped = verdict if shape == "dict" else rows
    monkeypatch.setattr(
        generator, "_generate", lambda *_args, **_kwargs: json.dumps({"claims": wrapped})
    )
    result = generator._fact_check(
        "group:decode:facts",
        {"intro": "重复工作。", "chapter_summary": "重复工作。"},
        {"s1": "原文中的重复工作。"},
    )
    assert result == (
        {"intro", "chapter_summary"}
        if shape in {"dict", "list"}
        else {"intro"}
        if shape in {"foreign_source", "negative"}
        else set()
    )


@pytest.mark.parametrize("front_matter", [False, True])
@pytest.mark.parametrize("can_shorten", [False, True])
def test_live_summaries_retry_overlong_sentences_without_truncating_or_weakening_legacy(
    monkeypatch, front_matter, can_shorten
):
    generator = ModelGenerator(None)
    long = "缓存" * 30 + "。"  # 61 characters: valid for stored reports, too long for new text.
    short = "缓" * 59 + "。"  # Exact 60-character generation boundary.
    attempts = []

    def generate(prompt, payload, *args, **kwargs):
        if prompt in {"grouping", "chapter_front_matter"}:
            attempts.append(kwargs.get("correction", ""))
            value = short if can_shorten and len(attempts) > 1 else long
            output = (
                {"overview_chapter_summary": value, "flow_chapter_summary": short}
                if front_matter
                else {
                    "intro": "缓存准备带来额外开销。",
                    "chapter_summary": value,
                    "groups": [{"title": "缓存准备", "card_ids": ["one"]}],
                }
            )
        else:
            output = {
                key: {
                    "source_fact": "合成来源事实",
                    "claim_fact": "合成稿件事实",
                    "ok": True,
                    "source_ids": (payload.get("source_notes") or {}).get(key) or ["s1"],
                }
                for key in payload["claims"]
            }
        return json.dumps(output, ensure_ascii=False)

    monkeypatch.setattr(generator, "_generate", generate)
    if front_matter:
        result = generator.summarize_front_matter({"overview": "缓存开销。", "flow": "生成路径。"})
        assert result == (
            {"overview_chapter_summary": short, "flow_chapter_summary": short}
            if can_shorten
            else {}
        )
    else:
        result = generator.group("startup", [{"card_id": "one", "problem": "缓存开销。"}])
        assert result.chapter_summary == (short if can_shorten else None)
        assert result.groups[0].card_ids == ["one"]
    assert len(attempts) == 2
    assert "最多60字符" in attempts[1]
    if not can_shorten:
        assert generator.fallbacks[-1]["reason"] == "chapter_summary_too_long"
    # Existing report/replay contracts keep their original, wider read limit.
    stored = GroupReply(intro="原有导语。", chapter_summary=long, groups=[])
    assert stored.chapter_summary == long
