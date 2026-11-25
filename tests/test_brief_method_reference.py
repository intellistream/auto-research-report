import json

import pytest

from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader import reader_source_hash
from sage_vllm_daily.daily_report.reader_delivery import review_passages

SOURCES = {
    "body": (
        "Grid size is based on the longest write. Each worker masks blocks past its own write length. "
        "Tests found that short writes do not regress."
    )
}


@pytest.mark.parametrize("mode", ["retain", "contradict", "paraphrase"])
def test_brief_preserves_or_checks_the_verified_operation_object(monkeypatch, mode):
    generator = ModelGenerator(None)
    effect = "实测短写入耗时没有增加。"
    fields = {
        "title_zh": "按各次写入长度屏蔽多余程序",
        "problem": "旧路径将长写入逐段串行处理，批内每次准备写入都要等待同一执行单元完成。" * 5,
        "optimization": ("用最长写入确定网格大小，但每个程序按自己那次写入的长度判断是否屏蔽。"),
        "effects_and_limits": effect,
    }
    if mode != "retain":
        fields["effects_and_limits"] += "短写入仍与相同工作负载的旧路径比较。" * 10
    source = review_passages(SOURCES)[1]["p1"]
    original = {
        "status": "verified",
        "fields_sha256": reader_source_hash(fields),
        "source_sha256": reader_source_hash(SOURCES),
        "fields": {"optimization": {"ok": True, "citations": [source]}},
        "key_facts": [
            {
                "kind": "result",
                "fact": effect,
                "display_field": "effects_and_limits",
                "display_quote": effect,
            }
        ],
    }
    problem = "旧路径的串行长写入使其余程序等待。"
    calls = []

    def generate(prompt, payload, *_args, **_kwargs):
        calls.append(prompt)
        if prompt.startswith("reader_brief"):
            if mode == "retain":
                assert set(payload["max_characters"]) == {"problem"}
                return json.dumps({"problem": problem})
            assert prompt == "reader_brief"
            method = (
                "按最长写入屏蔽多余程序。"
                if mode == "contradict"
                else "各次写入按自身长度屏蔽多余程序。"
            )
            return json.dumps(
                {"problem": problem, "optimization": method, "effects_and_limits": effect}
            )
        assert prompt == "reader_delivery_review"
        draft = payload["fields"]
        if mode != "retain":
            assert payload["checked_method"] == {
                "text": fields["optimization"],
                "source_refs": ["p1"],
            }
        else:
            assert (
                "checked_method" not in payload and draft["optimization"] == fields["optimization"]
            )
        checks = {key: {"ok": True, "citations": ["p1"]} for key in fields}
        return json.dumps(
            {
                "fields": checks,
                "key_facts": [
                    {
                        "kind": "result",
                        "fact": effect,
                        "present": True,
                        "display_quote": effect,
                        "citations": ["p1"],
                    },
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    short, audit = generator.compress_reader_entry("entry", fields, original, SOURCES)
    if mode == "contradict":
        assert short is None and audit["reason"] == "reader_brief_method_scope"
        assert calls == ["reader_brief"]
    else:
        assert audit["status"] == "verified"
        assert short["problem"] == problem
        assert calls[-1] == "reader_delivery_review"
        if mode == "retain":
            assert short == {**fields, "problem": problem}
        else:
            assert short["optimization"] == "各次写入按自身长度屏蔽多余程序。"
