import json

from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.overview import overview_boundary_cues


def test_path_cues_keep_exact_source_clauses_for_each_claim():
    architecture = "某架构自动选用合并内核，其他设备仍走原路径。"
    condition = "启用可扩展缓存时，预热后按实测容量调整自动长度。"
    alternate = "显式指定长度仍按原逻辑校验。"
    sources = {
        "s1": f"合并相邻查询。{architecture}",
        "s2": f"{condition}\n{alternate}",
        "s3": "在单卡设备上实测时，首词等待变短。",
    }
    notes = {"example_1_1": ["s1"], "example_1_2": ["s2"], "example_2_1": ["s3"]}

    def cue(source_id, quote):
        return {"kind": "implementation_path", "source_id": source_id, "quote": quote}

    assert overview_boundary_cues(sources, notes) == {
        "example_1_1": [cue("s1", architecture)],
        "example_1_2": [cue("s2", condition), cue("s2", alternate)],
    }


def test_path_cues_do_not_pair_condition_and_alternate_from_different_entries():
    sources = {
        "s1": "启用缓存扩展时，原来启动失败。调整缓存分配顺序。",
        "s2": "显式指定长度仍按原逻辑校验。",
        "s3": "新内核在某架构的单卡测试中更快。其余设备未测量。",
    }
    assert overview_boundary_cues(sources, {"theme_1": list(sources)}) == {}


def test_overview_path_review_only_supplies_allowed_source_cues(monkeypatch):
    writer = ModelGenerator(None)
    claims = {"example_1_1": "该架构上合并查询，减少重复读取。"}
    sources = {
        "s1": "该架构默认采用融合内核，其他架构仍走原路径。",
        "s2": "启用另一种缓存时调整长度。显式指定长度仍按原逻辑校验。",
    }

    def generate(prompt, payload, identity, **kwargs):
        assert prompt == "summary_bound_review"
        assert payload["boundary_cues"] == {
            "example_1_1": [
                {"kind": "implementation_path", "source_id": "s1", "quote": sources["s1"]},
            ],
        }
        assert "必须保留决定新路径能否生效的架构" in kwargs["correction"]
        assert "旧故障未复现" not in kwargs["correction"]
        return json.dumps(
            {
                "example_1_1": {
                    "source_fact": sources["s1"],
                    "claim_fact": claims["example_1_1"],
                    "ok": True,
                    "source_ids": ["s1"],
                    "correction": "",
                },
            }
        )

    monkeypatch.setattr(writer, "_generate", generate)
    assert writer._fact_check(
        "scope",
        claims,
        sources,
        source_notes={"example_1_1": ["s1"]},
        prompt="summary_bound_review",
    ) == {"example_1_1"}
