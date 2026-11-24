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


@pytest.mark.parametrize("separator", [". ", ".", "、"])
def test_model_analysis_uses_paper_prompt_and_resolves_abstract_quote(tmp_path, separator):
    subject = SearchEvents(paper_bundle(tmp_path), DAY, max_events=5).execute()["subjects"][0]
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        response = {**ANNOTATION, "evidence_quotes": [], "evidence_span_ids": ["s1"]}
        response["mechanism"] = (
            MECHANISM.replace("1. ", "1" + separator)
            .replace("2. ", "2" + separator)
            .replace("3. ", "3" + separator)
        )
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


@pytest.mark.parametrize("legacy_event", [False, True])
def test_live_search_analysis_and_section_verification_skip_placement_models(
    tmp_path, legacy_event
):
    from test_analysis_report_section import agent_for, live_node

    from sage_vllm_daily.contracts.report_sections import valid_section_verification

    batch = SearchEvents(paper_bundle(tmp_path), DAY, max_events=5).execute()
    if legacy_event:
        batch["subjects"] = []
        batch["evidence"][0] = batch["evidence"][0].model_copy(
            update={"event_id": batch["events"][0].event_id}
        )
    agent, calls = agent_for([ANNOTATION])
    analyzed = live_node(agent).execute(batch)
    assert not analyzed["analysis_failures"]
    card = analyzed["cards"][0]
    assert card.report_section.section_id == "papers"
    verified = agent.section_classifier().verify(card)
    assert valid_section_verification(verified)
    assert len(calls) == 1  # Body analysis only; placement and confirmation use identity.
    assert verified.analysis == card.analysis


@pytest.mark.parametrize("legacy_event", [False, True])
def test_paper_source_classification_mismatch_is_rejected(tmp_path, legacy_event):
    from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment

    batch = SearchEvents(paper_bundle(tmp_path), DAY, max_events=5).execute()
    event = batch["events"][0] if legacy_event else batch["subjects"][0]
    with pytest.raises(ValueError, match="Classification conflicts"):
        EvidenceCard(
            event=event,
            analysis=Analysis.model_validate(ANNOTATION),
            analysis_source="fixture",
            evidence_items=[batch["evidence"][0].item],
            report_section=ReportSectionAssignment(
                section_id="decode",
                reason="Wrong engineering placement",
                evidence_item_ids=[batch["evidence"][0].item.item_id],
            ),
        )


@pytest.mark.parametrize("unsupported_number", [False, True])
@pytest.mark.parametrize("separator", [". ", ".", "、"])
def test_paper_revision_ignores_only_design_ordinals(tmp_path, unsupported_number, separator):
    from test_research_agent import agent_for, issue, rewrite

    batch = SearchEvents(paper_bundle(tmp_path), DAY, max_events=5).execute()
    subject = batch["subjects"][0]
    card = AnalyzeEvents({subject.subject_id: ANNOTATION}, None, guard()).execute(batch)["cards"][0]
    text = (
        "Key idea：提前发起 KV Cache 跨节点传输。\nDesign：\n"
        "1. 全局调度器选择执行节点。\n2. 节点管理器搬运 KV Cache。"
        + ("性能提升 99%。" if unsupported_number else "")
    )
    text = text.replace("1. ", "1" + separator).replace("2. ", "2" + separator)
    agent, calls = agent_for({"rewrites": [rewrite(card, text=text)]})
    result = agent.revise(card, [issue(card, "mechanism")], card.evidence_items)
    assert len(calls) == 1
    if unsupported_number:
        assert result.analysis.mechanism == card.analysis.mechanism
        assert result.revision_notes["issue"].status == "cannot_fix"
    else:
        assert result.analysis.mechanism == text
        assert result.revision_notes["issue"].status == "fixed"


def test_overflow_preserves_all_candidates(tmp_path):
    from sage_vllm_daily.operators.search.events import CandidateLimitExceeded

    atoms = entry().replace("<summary>Abstract text</summary>", f"<summary>{ABSTRACT}</summary>")
    atoms += "".join(
        entry(f"2610.{n:05d}v1").replace(
            "Abstract text", "Web cache replacement only, unrelated to inference."
        )
        for n in range(2, 22)
    )
    bundle = collect(tmp_path / "raw", paged({0: feed(atoms, 21, 0, size=21)}), page_size=21)
    path = tmp_path / "failure/search-candidates.json"
    source = SearchEvents(bundle, DAY, overflow_path=path)
    with pytest.raises(CandidateLimitExceeded, match="21.*20") as caught:
        source.execute()
    saved = json.loads(path.read_text("utf-8"))
    assert saved["status"] == "analysis_limit_exceeded"
    assert saved["count"] == 21 and saved["limit"] == 20
    assert len(saved["candidates"]) == 21
    assert saved["candidates"] == caught.value.candidates == source.overflow_candidates
    assert all(row["subject_id"] and row["title"] for row in saved["candidates"])


@pytest.mark.parametrize("separator", [". ", ".", "、"])
def test_initial_paper_rejects_unsupported_prose_numbers(tmp_path, separator):
    from test_analysis_report_section import agent_for

    from sage_vllm_daily.agents.research import InitialNumericError, _analysis_numbers

    batch = SearchEvents(paper_bundle(tmp_path), DAY).execute()
    bad = {**ANNOTATION, "mechanism": MECHANISM.replace("1. ", "1" + separator) + "性能提升 99%。"}
    agent, _ = agent_for([bad] * 5)
    with pytest.raises(InitialNumericError):
        agent.analyze(batch["subjects"][0], [batch["evidence"][0].item], body_fallback=False)
    assert "99.5" in _analysis_numbers("mechanism", "99.5%", paper=True)
