import json

import pytest

from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader_delivery import (
    bind_reader_review,
    display_passages,
    replay_reader_review,
    review_passages,
)
from sage_vllm_daily.daily_report.startup_outcomes import (
    measured_startup_recovery,
    unconfirmed_startup_readiness,
)

SOURCE = "github:pull:vllm-project/vllm:1:body:digest"
STARTUP_TABLE = (
    "| Configuration | Startup | Accuracy |\n"
    "| --- | --- | ---: |\n"
    "| PP2 × TP2, before fix | `NotImplementedError` | — |\n"
    "| PP2 × TP2, this PR | OK | 0.93 |\n"
    "| PP1 × TP4, before fix | OK | 0.92 |\n"
    "| PP1 × TP4, this PR | OK | 0.92 |"
)
SOURCES = {
    SOURCE: (
        "The draft model's architecture check rejects pipeline parallel startup. "
        "Reuse a derived configuration view and keep the target graph settings.\n\n"
        + STARTUP_TABLE
        + "\n\nThe separate PP1 comparison shows unchanged accuracy."
    )
}
FIELDS = {
    "title_zh": "复用草稿配置以保留目标图设置",
    "problem": "草稿重复校验部署配置，会拒绝流水线并行并改变目标图设置。",
    "optimization": "把草稿配置标为派生视图，复用目标已解析的并行配置和图设置。",
    "effects_and_limits": "单流水线对照中，改动前后准确率均为 0.92。",
}
RECOVERED = "流水线并行二、张量并行二的实测从启动失败恢复到可用。"


def recovery(sources):
    return measured_startup_recovery(review_passages(sources)[1])


def test_startup_recovery_binds_same_configuration_and_real_result():
    proof = recovery(SOURCES)
    assert proof.configuration == "PP2 × TP2"
    assert proof.citation["quote"] == STARTUP_TABLE
    assert proof.is_stated(RECOVERED)
    assert proof.is_stated("修复后 PP2×TP2 能正常启动，另一组准确率不变。")
    assert not proof.is_stated("PP1×TP4 能正常启动，PP2×TP2 的准确率改善。")
    assert not proof.is_stated("PP2×TP2 仍未能正常启动。")
    assert not proof.is_stated("PP2×TP2 启动失败，另一项 PP1×TP4 服务恢复可用。")


@pytest.mark.parametrize(
    "source",
    [
        STARTUP_TABLE.replace("PP2 × TP2, this PR", "PP2 × TP4, this PR"),
        STARTUP_TABLE.replace("`NotImplementedError`", "OK"),
        STARTUP_TABLE.replace("Startup", "Time to startup"),
        "**End-to-end (first revision):**\n\n" + STARTUP_TABLE,
        "| Test | Result |\n| --- | --- |\n| Server startup | Passed |",
        "| Check | Before | After |\n| --- | --- | --- |\n| Startup | OK | OOM |",
    ],
)
def test_startup_recovery_skips_noncomparable_cases(source):
    assert recovery({SOURCE: source}) is None


def test_startup_recovery_reads_qualitative_before_after_table():
    proof = recovery(
        {
            SOURCE: (
                "| Check | Without this patch | With this patch |\n| --- | --- | --- |\n"
                "| startup | engine core failed | `Application startup complete` |"
            )
        }
    )
    assert proof.citation["quote"].endswith("`Application startup complete` |")
    assert proof.is_stated("所测机器上由引擎报错变为可正常服务。")


def test_reproduction_command_and_patch_do_not_establish_ready_service():
    code = "github:pull:vllm-project/vllm:1:files:head:digest:planner.py"
    sources = {
        SOURCE: "The engine failed during cache initialization.\n\n```sh\nvllm serve example/model\n```",
        code: "-    return None\n+    return layout.bytes_per_block",
    }
    _, catalog = review_passages(sources)
    assert unconfirmed_startup_readiness("修复后引擎可以正常启动。", catalog) == (
        catalog["p1"],
        catalog["p2"],
    )
    assert not unconfirmed_startup_readiness("使用分布局时按已分配的块大小统计。", catalog)
    assert not unconfirmed_startup_readiness("未验证引擎能否正常启动。", catalog)
    assert not unconfirmed_startup_readiness("修复后引擎仍不能正常启动。", catalog)
    for result in (
        "INFO: Application startup complete.",
        "With this patch, the server starts and serves requests.",
        "| Build | Startup and generation |\n| --- | --- |\n| Patched | Generates |",
        "The authors reran the validation on four devices.",
    ):
        observed = {**sources, SOURCE: sources[SOURCE] + "\n\n" + result}
        assert not unconfirmed_startup_readiness(
            "修复后引擎可以正常启动。", review_passages(observed)[1]
        )


def test_reader_review_and_checkpoint_distinguish_failure_bypass_from_ready_service():
    code = "github:pull:vllm-project/vllm:1:files:head:digest:planner.py"
    sources = {
        SOURCE: "The engine failed during startup.\n\n`vllm serve example/model`\n\nvllm serve example/model",
        code: "+    return layout.bytes_per_block",
    }
    _, catalog = review_passages(sources)
    confirmed = "使用多块布局时直接返回块大小，绕开单块探测的报错。"
    for effect, status in (
        (confirmed, "verified"),
        (confirmed + "引擎可以正常启动。", "needs_revision"),
    ):
        fields = {**FIELDS, "effects_and_limits": effect}
        refs = display_passages(fields)[0]
        effect_ref = [key for key, row in refs.items() if row["field"] == "effects_and_limits"][-1]
        reply = {
            "fields": {key: {"ok": True, "citations": ["p4"]} for key in fields},
            "key_facts": [
                {
                    "kind": "result",
                    "present": True,
                    "fact": refs[effect_ref]["text"],
                    "display_refs": [effect_ref],
                    "citations": ["p4"],
                }
            ],
        }
        receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
        assert receipt["status"] == status
        if status == "verified":
            replay_reader_review(receipt, fields, sources, current_provenance_check=True)
        else:
            effect_check = receipt["fields"]["effects_and_limits"]
            assert catalog["p3"] in effect_check["citations"]
            legacy = {
                **receipt,
                "status": "verified",
                "fields": {
                    **receipt["fields"],
                    "effects_and_limits": {**effect_check, "ok": True},
                },
            }
            with pytest.raises(ValueError, match="infers startup readiness"):
                replay_reader_review(legacy, fields, sources, current_provenance_check=True)


def test_full_review_repairs_startup_even_when_model_selects_other_result(monkeypatch):
    calls = []
    generator = ModelGenerator(None)

    def generate(prompt, payload, identity, **kwargs):
        calls.append(prompt)
        if prompt == "reader_edit":
            assert payload["requested"] == ["effects_and_limits"]
            assert STARTUP_TABLE in payload["material"]["effects_and_limits"]["excerpts"]
            assert "先写同一被测配置" in kwargs["correction"]
            return json.dumps({"effects_and_limits": RECOVERED}, ensure_ascii=False)
        assert payload["measured_startup_recovery"] == "p2"
        draft = payload["fields"]
        _, catalog = display_passages(draft)
        effect_ref = next(
            ref for ref, locator in catalog.items() if locator["field"] == "effects_and_limits"
        )
        return json.dumps(
            {
                "fields": {
                    key: {
                        "ok": True,
                        "note": "",
                        "citations": ["p1" if key != "effects_and_limits" else "p2"],
                    }
                    for key in draft
                },
                "key_facts": [
                    {
                        "kind": "result",
                        "present": True,
                        "fact": draft["effects_and_limits"],
                        "display_refs": [effect_ref],
                        "citations": ["p2"],
                    }
                ],
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(generator, "_generate", generate)
    final, receipt = generator.audit_reader_entry("startup", FIELDS, SOURCES)
    assert receipt["status"] == "verified"
    assert final["effects_and_limits"] == RECOVERED
    assert calls == ["reader_delivery_review", "reader_edit", "reader_delivery_review"]


def test_legacy_missing_startup_stays_out_of_short_form():
    generator = ModelGenerator(None)
    result, receipt = generator.compress_reader_entry(
        "startup",
        FIELDS,
        {
            "status": "verified",
            "key_facts": [{"kind": "result", "fact": FIELDS["effects_and_limits"]}],
        },
        SOURCES,
    )
    assert result is None
    assert receipt["reason"] == "reader_brief_original_startup_omitted"


def test_brief_rewrite_cannot_drop_recovery_outside_old_key_facts(monkeypatch):
    generator = ModelGenerator(None)
    full = {**FIELDS, "effects_and_limits": FIELDS["effects_and_limits"] + RECOVERED}

    def generate(prompt, payload, identity, **kwargs):
        assert prompt == "reader_brief"
        assert "PP2 × TP2" in kwargs["correction"]
        return json.dumps(
            {key: FIELDS[key] for key in ("problem", "optimization", "effects_and_limits")}
        )

    monkeypatch.setattr(generator, "_generate", generate)
    result, receipt = generator.compress_reader_entry(
        "startup",
        full,
        {
            "status": "verified",
            "key_facts": [{"kind": "result", "fact": FIELDS["effects_and_limits"]}],
        },
        SOURCES,
    )
    assert result is None
    assert receipt["reason"] == "reader_brief_scope_omitted"


@pytest.mark.parametrize("effect", [FIELDS["effects_and_limits"], RECOVERED])
def test_current_checkpoint_replay_rechecks_measured_startup(effect):
    fields = {**FIELDS, "effects_and_limits": effect}
    catalog = review_passages(SOURCES)[1]
    effect_ref = next(
        ref
        for ref, item in display_passages(fields)[1].items()
        if item["field"] == "effects_and_limits"
    )
    receipt = bind_reader_review(
        {
            "fields": {key: {"ok": True, "note": "", "citations": ["p2"]} for key in fields},
            "key_facts": [
                {
                    "kind": "result",
                    "present": True,
                    "fact": effect,
                    "display_refs": [effect_ref],
                    "citations": ["p2"],
                }
            ],
        },
        fields,
        SOURCES,
        catalog=catalog,
    )
    assert receipt["status"] == "verified"
    replay_reader_review(receipt, fields, SOURCES)
    if effect == RECOVERED:
        replay_reader_review(receipt, fields, SOURCES, current_provenance_check=True)
    else:
        with pytest.raises(ValueError, match="omits a measured startup recovery"):
            replay_reader_review(receipt, fields, SOURCES, current_provenance_check=True)
