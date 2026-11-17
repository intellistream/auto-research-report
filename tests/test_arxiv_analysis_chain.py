import json

import httpx
import pytest
from test_arxiv_adapter import DAY, collect, entry, feed, paged

from sage_vllm_daily.agents.research import ResearchAgent
from sage_vllm_daily.agents.search import _origin
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
from sage_vllm_daily.operators.search.events import SearchEvents
from sage_vllm_daily.reporting import ReportProfile, compose_report
from sage_vllm_daily.schemas import Analysis, EvidenceCard, LoopGuardConfig, PaperSubject

ABSTRACT = (
    "Multi-round LLM serving can move later requests to idle nodes, while historical KV "
    "cache remains on the original node and delays execution during transfer and loading.\n\n"
    "We introduce advisory requests that start KV transfer and loading before dispatch. "
    "A global scheduler selects the execution node, a node manager arranges KV storage and "
    "movement, and the serving framework executes the model request. "
    "Experiments show lower response latency under the evaluated workloads."
)
ARCHIVED_ABSTRACT = " ".join(ABSTRACT.split())
MECHANISM = (
    "Key idea：利用 advisory request，在正式调度前提前启动 KV Cache 的跨节点传输与加载。\n"
    "Design：\n"
    "1. 全局调度器选择后续请求的执行节点。\n"
    "2. 节点管理器安排 KV Cache 的存储与搬运。\n"
    "3. 底层 serving framework 执行模型请求。"
)
ANNOTATION = {
    "relevant": True,
    "relevance_reason": "论文直接处理多轮推理服务中的 KV Cache 跨节点迁移延迟。",
    "category": "kv_cache",
    "problem": (
        "多轮 LLM 服务中，后续请求可以被调度至其他空闲节点，但历史 KV Cache "
        "仍存放在原节点。请求到达后需要跨节点传输并加载，导致等待时间增长并增加响应延迟。"
    ),
    "mechanism": MECHANISM,
    "evidence_level": "end_to_end",
    "performance_summary": "摘要报告该方法在所评估工作负载下降低了响应延迟。",
    "limitations": ["当前首次分析只有摘要证据，尚未取得实验配置和完整结果表。"],
    "evidence_quotes": [ARCHIVED_ABSTRACT],
}


def paper_bundle(tmp_path):
    atom = entry().replace("<summary>Abstract text</summary>", f"<summary>{ABSTRACT}</summary>")
    return collect(tmp_path, paged({0: feed(atom, 1, 0)}))


def test_versionless_paper_is_not_admitted_to_initial_analysis(tmp_path):
    atom = entry("2610.00001").replace(
        "<summary>Abstract text</summary>", f"<summary>{ABSTRACT}</summary>"
    )
    bundle = collect(tmp_path, paged({0: feed(atom, 1, 0)}))
    with pytest.raises(ValueError, match="requires an archived version"):
        SearchEvents(bundle, DAY, max_events=5).execute()


def guard():
    return LoopGuardConfig(
        max_tokens_per_card=4096,
        max_tool_calls_per_card=4,
        max_seconds_per_card=30,
    )


def test_collected_paper_reaches_search_analysis_and_publications(tmp_path):
    batch = SearchEvents(paper_bundle(tmp_path), DAY, max_events=5).execute()
    assert batch["search"] == {
        "events": 1,
        "pull_requests": 0,
        "papers": 1,
        "evidence": 1,
        "events_without_evidence": [],
        "gap_reasons": {},
        "truncated_materials": 0,
        "omitted_materials": 0,
    }
    subject = batch["subjects"][0]
    assert isinstance(subject, PaperSubject)
    assert subject.subject_id == "arxiv:2610.00001@v1"
    assert batch["evidence"][0].item.source_type == "arxiv_abstract"
    assert batch["evidence"][0].item.text == ARCHIVED_ABSTRACT

    analyzed = AnalyzeEvents(
        {subject.subject_id: ANNOTATION}, None, guard(), continue_analysis_failures=True
    ).execute(batch)
    card = analyzed["cards"][0]
    assert card.analysis.problem == ANNOTATION["problem"]
    assert card.analysis.mechanism == MECHANISM
    assert _origin(card) == ("paper", {"arxiv_id": "2610.00001", "version": 1})
    assert analyzed["analysis_receipts"][0].status == "succeeded"

    passed = card.model_copy(update={"review_status": "auto_passed", "final_status": "passed"})
    report = compose_report(DAY, [passed], synthetic=False, profile=ReportProfile())
    publications = next(section for section in report.sections if section.key == "publications")
    assert [entry.card_id for entry in publications.entries] == [subject.subject_id]
    assert publications.entries[0].facts["问题"] == ANNOTATION["problem"]


@pytest.mark.parametrize(
    ("problem", "mechanism", "message"),
    [
        ("如何降低跨节点 KV Cache 传输延迟？", MECHANISM, "declarative"),
        (ANNOTATION["problem"], "论文提出提前传输 KV Cache。", "Key idea"),
    ],
)
def test_paper_card_enforces_owner_writing_rules(tmp_path, problem, mechanism, message):
    batch = SearchEvents(paper_bundle(tmp_path), DAY, max_events=5).execute()
    subject = batch["subjects"][0]
    analysis = Analysis.model_validate({**ANNOTATION, "problem": problem, "mechanism": mechanism})
    with pytest.raises(ValueError, match=message):
        EvidenceCard(
            event=subject,
            analysis=analysis,
            analysis_source="fixture",
            evidence_items=[batch["evidence"][0].item],
        )


def test_paper_effect_statement_requires_experimental_evidence(tmp_path):
    batch = SearchEvents(paper_bundle(tmp_path), DAY, max_events=5).execute()
    subject = batch["subjects"][0]
    analysis = Analysis.model_validate(
        {
            **ANNOTATION,
            "evidence_quotes": [
                "We introduce advisory requests that start KV transfer before dispatch."
            ],
        }
    )
    evidence = batch["evidence"][0].item.model_copy(
        update={"text": "We introduce advisory requests that start KV transfer before dispatch."}
    )
    with pytest.raises(ValueError, match="experimental or result evidence"):
        EvidenceCard(
            event=subject,
            analysis=analysis,
            analysis_source="fixture",
            evidence_items=[evidence],
        )


def test_model_analysis_uses_paper_prompt_and_resolves_abstract_quote(tmp_path):
    subject = SearchEvents(paper_bundle(tmp_path), DAY, max_events=5).execute()["subjects"][0]
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        response = {**ANNOTATION, "evidence_quotes": [], "evidence_span_ids": ["s1"]}
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": json.dumps(response)}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            },
        )

    config = ModelConfig(base_url="https://model.example.invalid/v1", model="test-model")
    agent = ResearchAgent(
        config,
        transport=httpx.MockTransport(handle),
        api_key="offline-placeholder",
        max_retries=0,
    )
    evidence = (
        SearchEvents(paper_bundle(tmp_path / "again"), DAY, max_events=5)
        .execute()["evidence"][0]
        .item
    )
    result = agent.analyze(subject, [evidence], body_fallback=False)
    assert result.analysis.problem == ANNOTATION["problem"]
    assert result.analysis.evidence_quotes == [ARCHIVED_ABSTRACT]
    assert "问题描述规则" in requests[0]["messages"][0]["content"]
    assert "Key idea" in requests[0]["messages"][0]["content"]
