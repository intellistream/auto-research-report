import json

import pytest

from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.overview import structured_lead


def test_structured_lead_renders_only_the_verified_parallel_clauses():
    lead, parts = structured_lead(
        "不应显示未核对的标题。",
        [
            {"source_id": "s1", "text": "草稿生成复用执行图。"},
            {"source_id": "s2", "text": "采样提前准备缓冲。"},
        ],
        ["s1", "s2"],
    )
    assert lead == "草稿生成复用执行图，采样提前准备缓冲"
    assert parts == [("s1", "草稿生成复用执行图"), ("s2", "采样提前准备缓冲")]


def test_structured_lead_rejects_an_unattached_parallel_source():
    with pytest.raises(ValueError, match="does not match"):
        structured_lead(
            "",
            [
                {"source_id": "s1", "text": "草稿生成复用执行图"},
                {"source_id": "s3", "text": "采样提前准备缓冲"},
            ],
            ["s1", "s2"],
        )


@pytest.mark.parametrize("mode", ["structured_overview", "bound_theme_examples"])
def test_structured_overview_rechecks_common_lead_per_source_and_preserves_examples(
    monkeypatch, mode
):
    generator = ModelGenerator(object())
    generator.source_bound_overview = True
    setattr(generator, mode, True)
    entries = [
        {"title": "让草稿生成复用执行图", "optimization": "把草稿生成纳入图重放，减少即时执行。"},
        {"title": "提前分配采样缓冲", "optimization": "预热时提前分配采样缓冲，减少显存逐步增长。"},
    ]
    examples = [
        {"source_id": "s1", "text": "草稿生成完整复用已有执行图，减少即时执行"},
        {"source_id": "s2", "text": "在预热阶段提前分配采样缓冲，减少显存逐步增长"},
    ]
    bad = "扩大图重放覆盖，减少运行期间的即时执行"
    calls = []

    def generate(prompt, payload, *_args, **kwargs):
        calls.append(prompt)
        if len(calls) == 1:
            assert "lead_parts" in kwargs["correction"]
            return json.dumps(
                {
                    "first": {
                        "lead": bad,
                        "source_ids": ["s1", "s2"],
                        "examples": examples,
                    },
                    "second": None,
                }
            )
        if len(calls) == 3:
            assert payload["lead_only"] == ["first"]
            assert payload["verified_examples"] == {"first": examples}
            assert "theme_1" in payload["review_feedback"]
            return json.dumps(
                {
                    "first": {
                        "lead_parts": [
                            {"source_id": "s1", "text": "草稿生成复用执行图"},
                            {"source_id": "s2", "text": "采样提前准备缓冲"},
                        ],
                    },
                    "second": None,
                }
            )
        assert payload["source_notes"]["theme_1_part_1"] == ["s1"]
        assert payload["source_notes"]["theme_1_part_2"] == ["s2"]
        if len(calls) == 2:
            assert payload["claims"]["theme_1_part_1"] == payload["claims"]["theme_1_part_2"] == bad
        else:
            assert payload["claims"] == {
                "theme_1_part_1": "草稿生成复用执行图",
                "theme_1_part_2": "采样提前准备缓冲",
            }
        return json.dumps(
            {
                key: {
                    "source_fact": text,
                    "claim_fact": text,
                    "source_ids": payload["source_notes"][key],
                    "ok": len(calls) != 2 or key != "theme_1_part_2",
                    "correction": "第二条只提前分配采样缓冲。"
                    if len(calls) == 2 and key == "theme_1_part_2"
                    else "",
                }
                for key, text in payload["claims"].items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    summary = generator.summarize_reader(entries)
    assert summary.startswith("草稿生成复用执行图，采样提前准备缓冲。")
    assert bad not in summary
    assert generator.reader_summary_review == [
        {"text": summary, "examples": examples, "source_ids": ["s1", "s2"]}
    ]
    assert calls == ["summary_day", "summary_bound_review", "summary_day", "summary_bound_review"]


def test_example_bound_overview_keeps_real_shared_theme_without_structured_writer(monkeypatch):
    generator = ModelGenerator(object())
    generator.source_bound_overview = True
    generator.bound_theme_examples = True
    entries = [
        {"title": "刷新图回放输入", "optimization": "补齐批次尾部，避免图回放读到上一批输入。"},
        {"title": "隔离图回放输出", "optimization": "需要保留时复制图输出，避免下一批回放覆盖。"},
        {"title": "简化启动探测", "optimization": "直接读取缓存所需空间，省去单块探测。"},
    ]
    lead = "让图回放各用各的批次数据"
    examples = [
        {"source_id": "s1", "text": "补齐本批输入尾部，防止回放读到上一批数据"},
        {"source_id": "s2", "text": "需要保留的图输出单独复制，防止下一批覆盖"},
    ]
    calls = []

    def generate(prompt, payload, *_args, **_kwargs):
        calls.append(prompt)
        if prompt == "summary_day":
            assert set(payload["entries"]) == {"s1", "s2", "s3"}
            return json.dumps(
                {
                    "first": {"lead": lead, "source_ids": ["s1", "s2", "s3"], "examples": examples},
                    "second": None,
                }
            )
        assert payload["source_notes"]["theme_1_part_1"] == ["s1"]
        assert payload["source_notes"]["theme_1_part_2"] == ["s2"]
        assert payload["claims"]["theme_1_part_1"] == payload["claims"]["theme_1_part_2"] == lead
        return json.dumps(
            {
                key: {
                    "source_fact": text,
                    "claim_fact": text,
                    "ok": True,
                    "correction": "",
                    "source_ids": payload["source_notes"][key],
                }
                for key, text in payload["claims"].items()
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    assert generator.summarize_reader(entries).startswith(lead)
    assert calls == ["summary_day", "summary_bound_review"]
    assert generator.reader_summary_review[0]["source_ids"] == ["s1", "s2"]
