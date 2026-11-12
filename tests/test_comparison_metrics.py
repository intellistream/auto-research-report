import json

from sage_vllm_daily.daily_report.comparison_metrics import comparison_metric_scope
from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader_delivery import replay_reader_review, review_passages

CACHE_TABLE = (
    "| Context | KV cache memory main → PR | KV cache tokens main → PR |\n"
    "|---|---|---|\n"
    "| 12000 | 15 → 12 GiB | 100,000 → 60,000 |\n"
    "| 16000 | 15 → 10.5 GiB | 100,000 → 50,000 |"
)


def scope(text, source):
    return comparison_metric_scope(text, review_passages({"body": source})[1])


def test_only_the_measured_cache_quantity_gets_the_rounded_series():
    claim = "预留编码显存挤占 KV 缓存，两档下分别减少了约 20% 和 30%。"
    issue = scope(claim, CACHE_TABLE)
    assert "KV 缓存显存容量" in issue.qualified_display
    assert not scope(issue.qualified_display, CACHE_TABLE)
    wrong = claim.replace("KV 缓存", "KV 缓存词元数")
    conflict = scope(wrong, CACHE_TABLE)
    assert conflict.qualified_display is None and "KV 缓存显存容量" in conflict.normalized_fact
    assert not scope("两档 KV 缓存词元数分别减少 40% 和 50%。", CACHE_TABLE)
    assert not scope(claim, CACHE_TABLE.replace("60,000", "80,000").replace("50,000", "70,000"))


def test_same_time_unit_does_not_make_profile_capture_and_startup_the_same_measure():
    table = (
        "| | Memory-profiling capture | Engine init |\n|---|---|---|\n"
        "| main | 18 s | 58 s |\n| this PR (n=2) | 12 s, 14 s | 54 s, 56 s |"
    )
    wrong = scope("引擎初始化耗时从 18000 毫秒降到 12000 毫秒。", table)
    assert "显存分析阶段捕获耗时" in wrong.note
    assert not scope("显存分析阶段捕获耗时从 18 秒降到 12 秒。", table)
    assert not scope("引擎初始化耗时从 18 毫秒降到 12 毫秒。", table)
    mixed = scope("引擎初始化从 18 秒降到 12 秒，显存分析阶段捕获从 58 秒降到 54 秒。", table)
    assert mixed.normalized_fact is None


def test_a_question_count_qualifies_only_the_adjoining_quality_gap():
    table = "| | Accuracy | Output tok/s |\n|---|---|---|\n| main | 0.952 | 932 |\n| this PR | 0.948 | 907 |"
    note = "The 0.4-point gap is 4 questions. The request batch was unchanged."
    wrong = "评测准确率和吞吐的差异在四个问题以内。"
    issue = scope(wrong, f"{table}\n\n{note}")
    assert "题数差只对应原表的准确率" in issue.note and len(issue.citations) == 2
    assert issue.normalized_fact == "评测准确率的差异在四个问题以内。"
    assert not scope(wrong, f"{table}\n\n## Another trial\n\n{note}")
    assert not scope(wrong, f"{table}\n\n{note.replace('0.4', '0.7')}")


def test_native_review_names_the_metric_and_normalizes_the_bound_fact(monkeypatch):
    sources = {"body": CACHE_TABLE}
    generator = ModelGenerator(None)
    fields = {
        "title_zh": "给编码器按实际视频尺寸预留显存",
        "problem": "视频编码的预留不足时，大视频会因显存不足而失败。",
        "optimization": "按实际视频预算预留编码显存。",
        "effects_and_limits": "预留编码显存挤占 KV 缓存，两档下分别减少约 20% 和 30%。",
    }
    calls = []

    def generate(prompt, payload, *_args, **_kwargs):
        calls.append(prompt)
        assert "KV 缓存显存容量" in payload["fields"]["effects_and_limits"]
        return json.dumps(
            {
                "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
                "key_facts": [
                    {
                        "kind": "result",
                        "present": True,
                        "fact": "KV 缓存词元数两档分别减少约 20% 和 30%。",
                        "display_refs": ["d4"],
                        "citations": ["p1"],
                    },
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    final, audit = generator.audit_reader_entry("video", fields, sources)
    assert calls == ["reader_delivery_review"] and audit["status"] == "verified"
    assert "KV 缓存显存容量" in audit["key_facts"][0]["fact"]
    replay_reader_review(audit, final, sources, current_provenance_check=True)
