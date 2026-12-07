"""Only compare the same throughput measurement and workload."""

import hashlib
import json

import pytest

from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader import reader_source_hash
from sage_vllm_daily.daily_report.reader_delivery import (
    bind_reader_review,
    replay_reader_review,
    review_passages,
)
from sage_vllm_daily.daily_report.serving_log import serving_throughput_conflict


def _serving_report(before="85.55", after="91.51", *, concurrency=1, candidate_input=8192):
    def log(rate, tokens):
        return (
            "============ Serving Benchmark Result ============\n"
            "Successful requests: 32\n"
            "Failed requests: 0\n"
            f"Maximum request concurrency: {concurrency}\n"
            f"Total input tokens: {tokens}\n"
            "Total generated tokens: 32768\n"
            f"Output token throughput (tok/s): {rate}\n"
            "Peak output token throughput (tok/s): 199.0\n"
        )

    return (
        "- E2E: On example/Example-8B (TP=4), ~+5.7% output tok/s vs main.\n\n"
        "```bash\nvllm serve example/Example-8B --tensor-parallel-size 4\n```\n\n"
        f"```bash\nvllm bench serve --model example/Example-8B --num-prompts 32 --max-concurrency {concurrency}\n"
        f"```\n\nmain:\n```\n{log(before, 8192)}```\n\nPR:\n\n```\n{log(after, candidate_input)}```\n"
    )


_CLAIM = "Example-8B 四卡服务实测中，输出吞吐较主分支提升约 5.7%，该结果来自单并发。"


def _archive(text):
    return {f"github:pull:example/repo:1:body:{hashlib.sha256(text.encode()).hexdigest()}": text}


def test_serving_log_overrides_inconsistent_author_headline_in_review_and_checkpoint():
    source = _serving_report().replace("\n", "\r\n")
    sources = _archive(source)
    _, catalog = review_passages(sources)
    fields = {
        "title_zh": "跳过多余的数据搬运",
        "problem": "旧路径每次都重复复制相同数据。",
        "optimization": "直接复用已传过的数据。",
        "effects_and_limits": _CLAIM,
    }
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": _CLAIM,
                "citations": ["p1"],
                "display_quote": _CLAIM,
            }
        ],
    }
    new = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert new["status"] == "needs_revision"
    effect = new["fields"]["effects_and_limits"]
    assert "85.55 到 91.51" in effect["note"] and "7.0%" in effect["note"]
    citation = effect["citations"][-1]
    assert citation["quote"] == source[citation["start"] : citation["end"]]
    conflict = serving_throughput_conflict(_CLAIM, sources)
    assert conflict.corrected_display == _CLAIM.replace(
        "较主分支提升约 5.7%",
        "由 85.55 升至 91.51 词元/秒",
    )
    old = {
        **new,
        "status": "verified",
        "fields_sha256": reader_source_hash(fields),
        "fields": {key: {"ok": True, "citations": [catalog["p1"]]} for key in fields},
    }
    replay_reader_review(old, fields, sources)
    with pytest.raises(ValueError, match="paired serving logs"):
        replay_reader_review(old, fields, sources, current_provenance_check=True)


@pytest.mark.parametrize(
    "body,claim",
    [
        (_serving_report(candidate_input=8193), _CLAIM),
        (_serving_report().replace("PR:", "Another build:"), _CLAIM),
        (_serving_report(), _CLAIM.replace("单并发", "并发 8")),
        (_serving_report(), _CLAIM.replace("Example-8B", "Example-8B-Int4")),
        (_serving_report(), _CLAIM.replace("输出吞吐", "峰值输出吞吐")),
        (_serving_report(), _CLAIM.replace("输出吞吐", "peak output token throughput")),
        (_serving_report(), _CLAIM.replace("吞吐较主分支", "吞吐持平，平均首词延迟")),
        (_serving_report(after="90.43"), _CLAIM),
        (_serving_report().replace("TP=4", "TP=4, concurrency 8"), _CLAIM),
        (_serving_report().replace("TP=4", "TP=8"), _CLAIM),
    ],
)
def test_serving_log_checks_only_matching_rate_and_workload(body, claim):
    assert serving_throughput_conflict(claim, _archive(body)) is None


def test_serving_log_needs_full_source_for_headline_only_claim():
    excerpt = _serving_report()
    (source_id,) = _archive(excerpt + "\nMore tests follow.")
    assert serving_throughput_conflict(_CLAIM, {source_id: excerpt}) is None


def test_serving_log_repair_keeps_other_fields_and_still_requires_reader_review(monkeypatch):
    fields = {
        "title_zh": "省去多余的数据搬运",
        "problem": "旧路径每次都重复复制相同数据。",
        "optimization": "直接复用已传过的数据。",
        "effects_and_limits": "内核用时由 8 微秒降至 5 微秒。" + _CLAIM,
    }
    # Preserve the independent kernel reading while correcting the serving
    # rate; both measurements need original source evidence.
    source = _archive(
        _serving_report().replace(
            "output tok/s vs main.", "output tok/s vs main. Kernel time: 8 us → 5 us."
        )
    )
    calls = []
    generator = ModelGenerator(None)

    def review(prompt, payload, identity, **kwargs):
        calls.append((prompt, identity, kwargs["role"]))
        display = payload["fields"]
        assert display["effects_and_limits"].startswith("内核用时由 8 微秒降至 5 微秒。")
        assert "85.55 升至 91.51 词元/秒" in display["effects_and_limits"]
        assert all(display[key] == fields[key] for key in fields if key != "effects_and_limits")
        return json.dumps(
            {
                "fields": {key: {"ok": True, "citations": ["p1"]} for key in display},
                "key_facts": [
                    {
                        "kind": "result",
                        "present": True,
                        "citations": ["p1"],
                        "fact": "输出吞吐上升",
                        "display_quote": "输出吞吐由 85.55 升至 91.51 词元/秒",
                    }
                ],
            }
        )

    monkeypatch.setattr(generator, "_generate", review)
    corrected, receipt = generator.audit_reader_entry("p1", fields, source)
    assert receipt["status"] == "verified"
    assert calls == [("reader_delivery_review", "reader-delivery:p1:serving-log", "review")]
    assert "5.7%" not in corrected["effects_and_limits"]
    assert len(receipt["fields"]["effects_and_limits"]["citations"]) == 2
    replay_reader_review(receipt, corrected, source, current_provenance_check=True)


def test_serving_log_requires_raw_rate_anchors_when_multiple_pairs_exist():
    sources = _archive(
        _serving_report() + "\n" + _serving_report("280.85", "287.00", concurrency=8)
    )
    assert serving_throughput_conflict(_CLAIM, sources) is None
    first = "Example-8B 并发 1 时输出吞吐从85.55词元/秒到91.51词元/秒，增幅5.7%。"
    second = "Example-8B 并发 8 时输出吞吐从280.85词元/秒到287.00词元/秒，增幅2.2%。"
    conflict = serving_throughput_conflict(first, sources)
    assert conflict and "7.0%" in conflict.note and conflict.corrected_display is None
    assert serving_throughput_conflict(second, sources) is None
    assert serving_throughput_conflict(first.replace("并发 1", "并发 8"), sources) is None
