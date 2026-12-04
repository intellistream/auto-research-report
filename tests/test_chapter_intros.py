"""Check the new-model intro length limit without changing stored report fields."""

import json

import pytest

from sage_vllm_daily.contracts.daily_report import GroupReply
from sage_vllm_daily.daily_report.generation import ModelGenerator


@pytest.mark.parametrize("can_shorten", [False, True])
def test_new_intro_length_guard_does_not_truncate_old_stored_intros(monkeypatch, can_shorten):
    generator = ModelGenerator(None)
    long = "缓存" * 30 + "。"
    short = "缓" * 59 + "。"
    attempts = []

    def generate(prompt, payload, *args, **kwargs):
        if prompt == "grouping":
            attempts.append(kwargs.get("correction", ""))
            return json.dumps(
                {
                    "intro": short if can_shorten and len(attempts) > 1 else long,
                    "groups": [{"title": "缓存准备", "card_ids": ["one"]}],
                }
            )
        return json.dumps(
            {
                "intro": {
                    "source_fact": "来源",
                    "claim_fact": "稿件",
                    "ok": True,
                    "source_ids": ["s1"],
                }
            }
        )

    monkeypatch.setattr(generator, "_generate", generate)
    reply = generator.group("startup", [{"card_id": "one", "problem": "缓存开销。"}])
    assert len(attempts) == 2 and "最多60字符" in attempts[1]
    assert reply.groups[0].card_ids == ["one"]
    assert reply.intro == short if can_shorten else reply.intro not in {short, long}
    if not can_shorten:
        assert generator.fallbacks[-1]["reason"] == "chapter_intro_too_long"
    assert GroupReply(intro=long, groups=[]).intro == long
