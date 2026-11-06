import copy

import pytest


def data():
    return {
        "contexts": [],
        "qualitative_findings": [],
        "comparisons": [],
        "numeric_measurements": [],
        "mechanisms": [
            {
                "unit_id": "m1",
                "behavior_role": "workaround",
                "subject": {
                    "text": "Sparse models",
                    "source_refs": [{"source_id": "s1", "quote": "keep exact quote"}],
                },
                "triggers": [{"text": "c8_enable_reshape_optim off", "source_refs": []}],
                "after": {"text": "Failure is avoided", "source_refs": []},
                "boundaries": [{"text": "初始化方式保持不变", "source_refs": []}],
            }
        ],
    }


def test_translation_preserves_relation_positions_quotes_and_correct_chinese():
    from sage_vllm_daily.editorial.bound_translation import apply_translations, translation_targets

    original = data()
    targets = translation_targets(original)
    assert len(targets) == 3
    values = ["稀疏模型", "关闭 c8_enable_reshape_optim", "避开故障"]
    result = apply_translations(
        original, targets, [{"target": t["target"], "text": v} for t, v in zip(targets, values)]
    )
    assert original == data()
    assert result["mechanisms"][0]["behavior_role"] == "workaround"
    assert result["mechanisms"][0]["triggers"][0]["text"] == values[1]
    assert (
        result["mechanisms"][0]["subject"]["source_refs"]
        == original["mechanisms"][0]["subject"]["source_refs"]
    )
    assert result["mechanisms"][0]["boundaries"] == original["mechanisms"][0]["boundaries"]


@pytest.mark.parametrize("fault", ["missing", "duplicate", "foreign", "identifier"])
def test_translation_rejects_missing_slots_and_identifier_changes(fault):
    from sage_vllm_daily.editorial.bound_translation import apply_translations, translation_targets

    original = data()
    targets = translation_targets(original)
    replies = [{"target": t["target"], "text": "中文 " + t["original"]} for t in targets]
    if fault == "missing":
        replies.pop()
    elif fault == "duplicate":
        replies[-1] = copy.deepcopy(replies[0])
    elif fault == "foreign":
        replies[0]["target"] = "outside"
    else:
        replies[1]["text"] = "关闭其他开关"
    with pytest.raises(ValueError, match="translation"):
        apply_translations(original, targets, replies)


def test_fixed_failure_means_resolved_not_failed_repair():
    from sage_vllm_daily.editorial.bound_translation import translate_literals

    original = data()
    original["mechanisms"][0]["after"]["text"] = "Failure is fixed"
    converted, records = translate_literals(original)
    assert converted["mechanisms"][0]["after"]["text"] == "故障得到修复"
    assert original["mechanisms"][0]["after"]["text"] == "Failure is fixed"
    assert records[0]["original"] == "Failure is fixed"


def test_translation_does_not_accept_numeric_substring_as_preservation():
    from sage_vllm_daily.editorial.bound_translation import apply_translations, translation_targets

    original = {"qualitative_findings": [{"conditions": ["80 requests on v0.26"]}]}
    targets = translation_targets(original)
    for changed in ["180个请求，版本v0.26", "80个请求，版本v0.260"]:
        with pytest.raises(ValueError, match="identifier_changed"):
            apply_translations(original, targets, [{"target": "t1", "text": changed}])
    result = apply_translations(
        original, targets, [{"target": "t1", "text": "80个请求，版本v0.26"}]
    )
    assert result["qualitative_findings"][0]["conditions"][0] == "80个请求，版本v0.26"


@pytest.mark.parametrize(
    "original,preserved,changed",
    [
        (
            "Run launch_single_node_pd.py",
            "运行`launch_single_node_pd.py`",
            "运行 launch_single_node_pd.sh",
        ),
        ("Fix releases/v0.32.0rc", "修复 releases/v0.32.0rc 分支", "修复 releases/v0.32.0"),
    ],
)
def test_translation_checks_complete_file_and_version_tokens(original, preserved, changed):
    from sage_vllm_daily.editorial.bound_translation import apply_translations, translation_targets

    payload = {"text": original}
    targets = translation_targets(payload)
    assert apply_translations(payload, targets, [{"target": "t1", "text": preserved}]) == {
        "text": preserved,
    }
    with pytest.raises(ValueError, match="identifier_changed"):
        apply_translations(payload, targets, [{"target": "t1", "text": changed}])
