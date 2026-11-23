"""Keep supplementary searches compact while preserving exact method names."""

from datetime import datetime, timezone

from sage_vllm_daily.topics import query
from sage_vllm_daily.topics.verification import Deadline


def test_compact_supplement_terms_preserve_methods_and_remove_overconstrained_queries():
    assert query._supplement_terms(
        [
            "prefix cache eviction tenant isolation long context latency",
            "PREFIX CACHING",
            "PagedAttention",
            "state migration",
        ],
        ["prefix caching"],
    ) == ["PagedAttention", "state migration"]
    assert query._supplement_terms(["cache migration for concurrent tenants"], []) == [
        "cache migration for concurrent tenants"
    ]
    assert query._supplement_terms(["tenant prefix migration tail latency"], [], broaden=True) == []
    assert query._supplement_terms(
        ["cache eviction", "tenant prefix migration tail latency"], [], broaden=True
    ) == ["cache eviction", "tenant prefix migration tail latency"]


def test_invalid_reviewer_searches_fall_back_to_one_bounded_planner_call(monkeypatch):
    now = datetime(2026, 11, 22, tzinfo=timezone.utc)
    workflow = query._ResearchWorkflow(
        "复杂部署条件下的状态迁移",
        object(),
        None,
        start=now,
        end=now,
        repositories=query.REPOSITORIES,
        token="",
        deadline=Deadline(),
        progress=None,
    )
    workflow.coverage["searchTerms"] = ["state transfer"]
    planned, collected = [], []

    def planner(*args):
        planned.append(args)
        return ["state migration", "migration tail latency"]

    def collect(terms, reason):
        collected.append((terms, reason))
        workflow.rounds.append({"round": 1})

    monkeypatch.setattr(query, "plan_supplement", planner)
    monkeypatch.setattr(workflow, "_collect", collect)
    assert workflow._supplement(
        ["缺少带日期的机制证据"],
        ["multi tenant long context state migration latency isolation"],
    )
    assert len(planned) == 1
    assert collected == [(["state migration", "migration tail latency"], "缺少带日期的机制证据")]
    assert workflow.repositories == query.REPOSITORIES
    assert workflow.start == workflow.end == now


def test_qualified_reviewer_terms_avoid_an_extra_planning_call(monkeypatch):
    now = datetime(2026, 11, 22, tzinfo=timezone.utc)
    workflow = query._ResearchWorkflow(
        "缓存迁移",
        object(),
        None,
        start=now,
        end=now,
        repositories=query.REPOSITORIES,
        token="",
        deadline=Deadline(),
        progress=None,
    )
    collected = []

    def unexpected_planner(*args):
        raise AssertionError("Qualified reviewer terms should be used directly")

    monkeypatch.setattr(query, "plan_supplement", unexpected_planner)
    monkeypatch.setattr(workflow, "_collect", lambda terms, reason: collected.append(terms))
    assert workflow._supplement(["缺少迁移证据"], ["cache migration", "migration tail latency"])
    assert collected == [["cache migration", "migration tail latency"]]
