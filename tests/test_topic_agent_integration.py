"""Offline public-query V2 integration, retaining real parsing, sessions and SAGE."""

import html
import json
import os
import re
import socket
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from threading import Lock
from xml.sax.saxutils import escape

import httpx
import pytest

from sage_vllm_daily.agents import harness
from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import agent_runtime, paper_reading, paper_search, query, verification
from sage_vllm_daily.topics.report_schema import (
    PaperReadingCard,
    PRProgressCard,
    QueryPlan,
    ResearchReportV2,
    apply_v2_to_legacy_report,
    evaluate_delivery_gate,
    serialize_report_v2,
)
from sage_vllm_daily.topics.reports import html_report
from sage_vllm_daily.topics.research_agent import (
    V2_POLISH_PROMPT,
    V2_REVISION_PROMPT,
    V2_WRITER_PROMPT,
    V2EditorialPolish,
    V2SynthesisDraft,
)
from sage_vllm_daily.topics.verification import V2_SYNTHESIS_REVIEW_PROMPT, V2SynthesisReview

NOW = datetime(2026, 11, 24, 1, tzinfo=timezone.utc)
QUESTION = "KV cache reuse and replay on Ascend"
CORE = "vllm-project/vllm"
SLOT_MODELS = {tier: "offline-" + tier for tier in ("fast", "reader", "writer", "review")}
ROUTES = ("workspace-reuse", "metadata-replay")


@pytest.fixture(autouse=True)
def offline_environment(monkeypatch):
    """Keep credentials, local corpora and live transports isolated; fixtures stay in memory."""
    for name in tuple(os.environ):
        if name.startswith(("RESEARCH_", "SAGE_DAILY_", "LONGCAT_")):
            monkeypatch.delenv(name, raising=False)

    def forbidden(*args, **kwargs):
        pytest.fail("Offline V2 integration prohibits live network and credential lookup")

    monkeypatch.setattr(harness, "personal_api_key", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(
        query,
        "search_daily_corpus_with_receipt",
        lambda *args, **kwargs: (
            [],
            {
                "configured": False,
                "corpus_dir": None,
                "scanned": 0,
                "parsed": 0,
                "matched": 0,
                "error_count": 0,
            },
        ),
    )
    monkeypatch.setattr(paper_search, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0.0)
    for tier, model_name in SLOT_MODELS.items():
        monkeypatch.setenv(f"RESEARCH_{tier.upper()}_MODEL", model_name)
    monkeypatch.setenv("RESEARCH_WRITER_FALLBACK_MODEL", "")


def task(payload):
    text = payload["messages"][1]["content"]
    boundary = r'<untrusted_source id="[^"]+">\n(.*)\n</untrusted_source>'
    assert re.fullmatch(boundary, text, re.S), "The harness must isolate all source material"
    while match := re.fullmatch(boundary, text, re.S):
        text = html.unescape(match[1])
    return json.loads(text)


def reply(content):
    if hasattr(content, "model_dump"):
        content = content.model_dump(mode="json", by_alias=True)
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": json.dumps(content)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 50, "total_tokens": 80},
        },
    )


class OfflineQuery:
    """Synthetic HTTP fixtures shared only by these two owned integration modules."""

    def __init__(self, monkeypatch):
        self.model_calls, self.source_calls, self.unexpected = [], [], []
        self.requests, self.pr_reviews, self.paper_reads = Counter(), Counter(), Counter()
        self.lock = Lock()
        self.reader_approved = True
        self.expire_after_review = self.failed_gate = False
        self.supplement_prs = self.supplement_papers = False
        self.reject_pr_once = self.reject_paper_once = self.reject_synthesis_once = False
        self.repair_pr = False
        self.rate_action = None
        self.successful_reviews = 0
        self.feedback = "补充生命周期结束时的释放边界，并明确 Ascend 的验证前提。"
        self.polished_answer = (
            "复用工作区减少重复分配，元数据回放保持共享状态；Ascend 收益仍待实测。"
        )
        self.revised_answer = (
            "工作区复用受请求生命周期约束，回放要求恢复元数据；Ascend 尚无配对性能证据。"
        )
        self.deadlines = []
        real_deadline = query.Deadline

        def tracked_deadline(seconds):
            deadline = real_deadline(seconds)
            self.deadlines.append(deadline)
            return deadline

        monkeypatch.setattr(query, "Deadline", tracked_deadline)
        self.plan = QueryPlan(
            original_query=QUESTION,
            academic_recent_queries=["KV cache reuse", "KV cache replay"],
            academic_classic_queries=["KV cache lifetime", "KV cache architecture"],
            vllm_recent_queries=["KV cache", "KV cache metadata"],
            vllm_historical_queries=["KV cache", "KV cache workspace"],
            ascend_queries=["KV cache"],
            focus_dimensions=["KV cache"],
            sub_questions=["Which lifetime and replay constraints apply on Ascend?"],
            requires_ascend_analysis=True,
            target_hardware=["Ascend NPU"],
        )
        self.papers = [
            self._paper("2501.10001", "2025-01-10T00:00:00Z", ROUTES[0]),
            self._paper("2611.10002", "2026-11-10T00:00:00Z", ROUTES[0]),
            self._paper("2611.10003", "2026-11-11T00:00:00Z", ROUTES[1]),
        ]
        self.prs = [self._pr(1), self._pr(2)]
        self.draft = self._draft()

    @staticmethod
    def _paper(arxiv_id, published, route):
        return {
            "id": "arxiv-" + arxiv_id,
            "arxivId": arxiv_id,
            "route": route,
            "title": "KV cache " + route.replace("-", " ") + " " + arxiv_id,
            "url": f"https://arxiv.org/abs/{arxiv_id}v1",
            "publishedAt": published,
            "summary": (
                "KV cache workspace reuse avoids repeated allocation during request execution. "
                "Metadata is retained before capture and restored before replay. "
                "No paired device latency measurement is reported."
            ),
        }

    @staticmethod
    def _pr(number):
        stamp = "2026-11-23T17:00:00Z" if number == 1 else "2025-01-10T00:00:00Z"
        url = f"https://github.com/{CORE}/pull/{number}"
        return {
            "number": number,
            "repository_url": f"https://api.github.com/repos/{CORE}",
            "html_url": url,
            "pull_request": {"html_url": url, "merged_at": stamp if number == 2 else None},
            "title": "KV cache " + ROUTES[number - 1].replace("-", " "),
            "body": (
                "The old path reallocates workspace on each decode call. "
                "Keep workspace until request completion and release it when the request ends. "
                "A deterministic scheduler test checks buffer ownership. "
                "No paired performance measurement is reported."
                if number == 1
                else "Metadata is saved before capture and restored before replay. "
                "Requests reuse the shared buffer without changing its lifetime. "
                "A deterministic replay test checks the restored metadata. "
                "No paired performance measurement is reported."
            ),
            "state": "open" if number == 1 else "closed",
            "created_at": stamp,
            "updated_at": stamp,
            "closed_at": stamp if number == 2 else None,
            "comments": 0,
        }

    def _draft(self):
        categories, matrix, chapters, roadmap = [], [], [], []
        for index, route in enumerate(ROUTES):
            paper_ids = [paper["id"] for paper in self.papers if paper["route"] == route]
            pr_ids = [f"pr-vllm-{index + 1}"]
            ids = paper_ids + pr_ids
            title = "工作区生命周期复用" if index == 0 else "元数据保存与回放"
            categories.append(
                {
                    "routeId": route,
                    "name": title,
                    "coreMechanism": "将对象保留与状态恢复的职责分开。",
                    "problemAddressed": "重复分配和回放状态错配增加执行开销。",
                    "tradeoff": "减少重复工作需要维护明确的状态边界。",
                    "sourceIds": ids,
                }
            )
            matrix.append(
                {
                    "routeId": route,
                    "routeName": title,
                    "methodName": "请求内保留工作区" if index == 0 else "捕获后恢复共享元数据",
                    "sourceType": "paper_and_pr",
                    "sourceIds": ids,
                    "vllmStatus": "open_pr" if index == 0 else "merged_core",
                    "ascendApplicability": "unverified",
                    "keyGain": "避免重复管理状态，实际设备收益未测。",
                    "limitation": "确定性测试不能代替设备上的端到端性能证据。",
                }
            )
            chapters.append(
                {
                    "routeId": route,
                    "title": title,
                    "bottleneckSolved": "限制重复分配和执行状态交接的成本。",
                    "comparativeNarrative": (
                        "论文讨论缓存对象的保留范围，PR 将工作区约束落实到请求生命周期；"
                        "可比较机制边界，但缺少同配置的设备延迟对照。"
                        if index == 0
                        else "论文以回放状态为分析对象，PR 明确捕获前保存和回放前恢复的顺序；"
                        "与工作区复用相比，这条路线主要约束状态一致性。"
                    ),
                    "tradeoffSummary": "复用必须在请求结束时释放；恢复顺序错误会破坏共享状态。",
                    "paperIds": paper_ids,
                    "prIds": pr_ids,
                    "vllmAscendSummary": "区分开放 PR 与已合并实现；Ascend 接口和设备收益尚待验证。",
                }
            )
            roadmap.append(
                {
                    "title": title + "的 Ascend 证据缺口",
                    "routeId": route,
                    "sourceIds": ids,
                    "rationale": "当前材料只有缓存机制与确定性测试，没有 Ascend 配对测量。",
                    "actionOrBlocker": "核对后端接口和释放顺序，在固定负载下比较延迟与正确性。",
                }
            )
        return V2SynthesisDraft.model_validate(
            {
                "executiveSummary": {
                    "directAnswer": "工作区复用与元数据回放分别减少重复管理与状态错配，Ascend 仍待验证。",
                    "keyTakeaways": ["对象生命周期与状态恢复顺序应分别约束。"],
                    "decisionMatrix": matrix,
                },
                "backgroundAndTaxonomy": {
                    "problemFraming": "缓存复用需要同时保证对象有效性与执行状态一致。",
                    "bottleneckAnalysis": "重复分配和共享元数据交接是不同的执行开销来源。",
                    "taxonomyOverview": categories,
                },
                "routeChapters": chapters,
                "engineeringRoadmap": {"openGaps": roadmap},
            }
        )

    @staticmethod
    def _atom(papers):
        entries = []
        for paper in papers:
            stamp, identity = paper["publishedAt"], paper["arxivId"] + "v1"
            entries.append(
                f"<entry><id>https://arxiv.org/abs/{identity}</id>"
                f"<title>{escape(paper['title'])}</title>"
                f"<summary>{escape(paper['summary'])}</summary>"
                "<author><name>Fixture Author</name></author><category term='cs.DC'/>"
                f"<published>{stamp}</published><updated>{stamp}</updated>"
                f"<link title='pdf' href='https://arxiv.org/pdf/{identity}.pdf'/></entry>"
            )
        return (
            '<feed xmlns="http://www.w3.org/2005/Atom" '
            'xmlns:os="http://a9.com/-/spec/opensearch/1.1/">'
            f"<os:totalResults>{len(entries)}</os:totalResults><os:startIndex>0</os:startIndex>"
            "<os:itemsPerPage>24</os:itemsPerPage>" + "".join(entries) + "</feed>"
        ).encode()

    @staticmethod
    def _work(paper):
        inverted = {}
        for index, word in enumerate(paper["summary"].split()):
            inverted.setdefault(word, []).append(index)
        return {
            "id": "https://openalex.org/W250110001",
            "title": paper["title"],
            "ids": {"arxiv": paper["url"]},
            "publication_year": 2025,
            "cited_by_count": 42,
            "abstract_inverted_index": inverted,
            "authorships": [{"author": {"display_name": "Fixture Author"}}],
            "primary_location": {
                "source": {"display_name": "Fixture Systems"},
                "landing_page_url": paper["url"],
            },
        }

    def source_http(self, request):
        self.source_calls.append(request)
        host, path = request.url.host, request.url.path
        assert request.method == "GET"
        if host == "api.github.com" and path == "/search/issues":
            expression = request.url.params["q"]
            selected = []
            if not self.supplement_prs or "workspace reuse" in expression:
                selected = [self.prs[1] if "is:merged" in expression else self.prs[0]]
            return httpx.Response(
                200,
                json={"items": selected, "total_count": len(selected), "incomplete_results": False},
            )
        if host == "api.github.com" and path.endswith("/files"):
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "vllm/v1/core/sched/scheduler.py",
                        "status": "modified",
                        "additions": 3,
                        "deletions": 1,
                        "patch": "+def retain_workspace(request):",
                    }
                ],
            )
        if host == "api.openalex.org" and path == "/works":
            return httpx.Response(
                200,
                json={"results": [] if self.supplement_papers else [self._work(self.papers[0])]},
            )
        if host == "api.semanticscholar.org":
            return httpx.Response(200, json={"data": []})
        if host == "api.crossref.org" and path == "/works":
            return httpx.Response(200, json={"message": {"items": [], "total-results": 0}})
        if host == "export.arxiv.org" and path == "/api/query":
            if "id_list" in request.url.params:
                arxiv_ids = {
                    re.sub(r"v\d+$", "", identity.strip())
                    for identity in request.url.params["id_list"].split(",")
                }
                selected = [paper for paper in self.papers if paper["arxivId"] in arxiv_ids]
                return httpx.Response(200, content=self._atom(selected))
            expression = request.url.params["search_query"]
            recent = "submittedDate:[199101010000" not in expression
            selected = self.papers[1:] if recent else self.papers[:1]
            if self.supplement_papers and recent:
                # Recent recovery reuses classic phrases within the recent date window.
                initial = any(
                    f'"{phrase}"' in expression for phrase in self.plan.academic_recent_queries
                )
                selected = [] if initial else selected
            return httpx.Response(200, content=self._atom(selected))
        if host == "arxiv.org" and path.startswith("/html/"):
            identity = path.rsplit("/", 1)[-1]
            paper = next(row for row in self.papers if identity == row["arxivId"] + "v1")
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                text=(
                    f"<html><head><meta name='citation_title' content='{paper['title']}'>"
                    f"<link rel='canonical' href='https://arxiv.org/html/{identity}'></head><body>"
                    f"<article class='ltx_document'><h1>{paper['title']}</h1>"
                    "<h2>Introduction</h2><p>" + paper["summary"] * 3 + "</p>"
                    "<h2>Method</h2><p>" + paper["summary"] * 3 + "</p>"
                    "<h2>Evaluation</h2><p>" + paper["summary"] * 3 + "</p></article></body></html>"
                ),
            )
        self.unexpected.append(str(request.url))
        pytest.fail("Unexpected fixture source request: " + str(request.url))

    def _paper_card(self, data):
        source_id = data["paper"]["paper_id"]
        self.paper_reads[source_id] += 1
        passages = re.findall(
            r"\[(\d+)\] ([^\n]+)\n(.*?)(?=\n\n\[\d+\] |\Z)", data["passages"], re.S
        )
        refs = [
            {
                "ref_id": "draft-" + tag,
                "block_id": tag,
                "section": section,
                "quote_excerpt": text.split(". ")[0],
            }
            for tag, section, text in passages
            if ". " in text
        ]
        assert refs and data["readingScope"]["fulltextVerified"] is True
        dirty = (
            self.reject_paper_once
            and source_id == self.papers[0]["id"]
            and self.paper_reads[source_id] == 1
        )
        return PaperReadingCard.model_validate(
            {
                **data["paper"],
                "read_depth": data["read_depth"],
                "route_id": next(p["route"] for p in self.papers if p["id"] == source_id),
                "vllm_relation": "可与 vLLM 缓存对象管理和执行状态交接比较。",
                "ascend_relevance": "" if dirty else "未取得 Ascend 配对测量，接口支持仍须核对。",
                "problem": {
                    "scenario": "请求执行时管理可复用缓存对象。",
                    "existing_gap": "重复分配和状态交接增加执行开销。",
                    "impact": "影响对象管理成本与回放正确性。",
                },
                "method": {
                    "key_idea": "将缓存对象保留范围与回放状态恢复分开。",
                    "concrete_design": "请求结束时释放，捕获前保存并在回放前恢复元数据。",
                },
                "effects_and_limits": {
                    "performance_summary": "讨论可复用状态的管理，没有设备延迟对照。",
                    "experimental_conditions": "当前材料未提供配对硬件性能测量。",
                    "limitations": "缺少 Ascend 设备上的独立复现。",
                },
                "evidence_refs": refs,
            }
        )

    def _pr_card(self, source, *, dirty=False, rejected=False):
        number = source["number"]
        return PRProgressCard(
            pr_id=source["id"],
            repository=source["repository"],
            number=number,
            title=source["title"],
            url=source["url"],
            problem="重复分配工作区增加对象管理开销。"
            if number == 1
            else "回放要求共享缓冲中的状态一致。",
            optimization=""
            if dirty
            else "永久保留工作区，不必释放。"
            if rejected
            else "请求内保留工作区，生命周期结束时释放。"
            if number == 1
            else "捕获前保存元数据，回放前恢复到共享缓冲。",
            effects_and_limits={
                "result_summary": "确定性测试覆盖对象状态，未报告设备收益。",
                "experimental_conditions": "只提供本地测试描述，没有配对性能测量。",
                "limitations": "尚须验证实际负载和 Ascend 后端。",
            },
            route_id=ROUTES[number - 1],
            evidence_refs=source["evidenceCatalog"][:1],
            **source["ascendSignals"],
        )

    def model_http(self, request):
        with self.lock:
            return self._model_http(request)

    def _model_http(self, request):
        payload = json.loads(request.content)
        assert request.url.host == "model.example.invalid"
        assert request.method == "POST" and request.url.path == "/v1/chat/completions"
        assert "tools" not in payload, "V2 synthesis consumes upstream cards directly"
        system, data = payload["messages"][0]["content"], task(payload)
        if system.startswith(paper_search.RESEARCH_PLAN_PROMPT):
            stage, tier = "plan_query", "fast"
        elif system.startswith(query.PR_TRIAGE_PROMPT_V2):
            stage, tier = "triage_prs", "fast"
        elif "papers" in data:
            stage, tier = "triage_papers", "fast"
        elif system.startswith(query.PR_CARD_PROMPT_V2):
            field_repair = any(
                issue.get("stage") == "pr_card_validation" for issue in data["reviewIssues"]
            )
            stage = (
                "revise_pr"
                if data["reviewIssues"] and not field_repair
                else "repair_pr_fields"
                if data["previousCards"] or field_repair
                else "draft_pr"
            )
            tier = "reader"
        elif system.startswith(verification.REVIEW_PROMPT):
            stage, tier = "review_pr", "review"
        elif system.startswith(verification.SUPPLEMENT_PROMPT):
            stage, tier = "plan_supplement", "reader"
        elif system.startswith(paper_reading.CARD_V2_PROMPT):
            stage, tier = "paper_card", "reader"
        else:
            prompts = {
                "draft_research": V2_WRITER_PROMPT,
                "polish_research": V2_POLISH_PROMPT,
                "review_research": V2_SYNTHESIS_REVIEW_PROMPT,
                "revise_research": V2_REVISION_PROMPT,
            }
            stage = next(
                (name for name, prompt in prompts.items() if system.startswith(prompt)), None
            )
            if stage is None:
                self.unexpected.append(system[:100])
                pytest.fail("Unexpected fixture model prompt")
            tier = "review" if stage == "review_research" else "writer"
        assert payload["model"] == SLOT_MODELS[tier]
        self.requests[stage] += 1
        self.model_calls.append({"stage": stage, "model": payload["model"], "data": data})
        if stage == self.rate_action and self.requests[stage] == 1:
            return httpx.Response(
                429, headers={"Retry-After": "1"}, json={"error": "fixture limit"}
            )
        if stage == "plan_query":
            return reply(self.plan)
        if stage == "triage_prs":
            return reply(
                {
                    "decisions": [
                        {
                            "sourceId": row["id"],
                            "relevance": "direct",
                            "reason": "直接涉及缓存资源管理。",
                        }
                        for row in data["pull_requests"]
                    ]
                }
            )
        if stage == "triage_papers":
            return reply(
                {
                    "decisions": [
                        {
                            "sourceId": paper["sourceId"],
                            "relevance": "direct",
                            "priority": 1,
                            "routeHint": next(
                                p["route"] for p in self.papers if p["id"] == paper["sourceId"]
                            ),
                            "oneLineNote": "讨论缓存对象生命周期和回放状态。",
                            "reason": "摘要包含缓存机制。",
                        }
                        for paper in data["papers"]
                    ]
                }
            )
        if stage == "paper_card":
            return reply(self._paper_card(data))
        if stage in {"draft_pr", "repair_pr_fields", "revise_pr"}:
            return reply(
                {
                    "prDecisions": [
                        {
                            "sourceId": source["id"],
                            "relevance": "direct",
                            "reason": "直接修改缓存状态交接。",
                            "card": self._pr_card(
                                source,
                                dirty=self.repair_pr
                                and source["number"] == 1
                                and stage == "draft_pr",
                                rejected=self.reject_pr_once
                                and source["number"] == 1
                                and stage == "draft_pr",
                            ).model_dump(mode="json"),
                        }
                        for source in data["evidence"]
                    ]
                }
            )
        if stage == "review_pr":
            assert len(data["requiredPRIds"]) == 1
            source_id = data["requiredPRIds"][0]
            self.pr_reviews[source_id] += 1
            reject = (
                self.reject_pr_once and source_id == "pr-vllm-1" and self.pr_reviews[source_id] == 1
            )
            return reply(
                {
                    "approved": not reject,
                    "issues": [
                        {
                            "kind": "unsupported_claim",
                            "claim": "永久保留工作区。",
                            "reason": "请求结束必须释放工作区。",
                            "sourceIds": [source_id],
                        }
                    ]
                    if reject
                    else [],
                    "supplementQueries": [],
                    "gapAssessments": [],
                    "prAssessments": [
                        {
                            "sourceId": source_id,
                            "verdict": "unsupported" if reject else "supported",
                            "relevanceSupported": True,
                            "reason": "应保留请求结束时的释放约束。",
                            "sourceIds": [source_id],
                        }
                    ],
                }
            )
        if stage == "plan_supplement":
            return reply({"queries": ["workspace reuse"]})
        if stage == "draft_research":
            assert {card["prId"] for card in data["pr_cards"]} == {"pr-vllm-1", "pr-vllm-2"}
            draft = self.draft.model_copy(deep=True)
            if self.failed_gate:
                draft.executive_summary.decision_matrix = []
                # An empty matrix is valid in V2.5; an empty overview mechanism
                # still makes the decision summary incomplete after prose revision.
                for category in draft.background_and_taxonomy.taxonomy_overview:
                    category.core_mechanism = category.core_idea_summary = ""
            return reply(draft)
        if stage == "polish_research":
            V2SynthesisDraft.model_validate(data["previousDraft"])
            return reply(
                V2EditorialPolish.model_validate(
                    {"executiveSummary": {"directAnswer": self.polished_answer}}
                )
            )
        if stage == "revise_research":
            assert data["reviewIssues"] or data["failedDeliveryGateChecks"]
            return reply(
                V2EditorialPolish.model_validate(
                    {"executiveSummary": {"directAnswer": self.revised_answer}}
                )
            )
        assert stage == "review_research"
        self.successful_reviews += 1
        candidate = ResearchReportV2.model_validate(data["candidate"])
        assert {card.paper_id for card in candidate.paper_cards} == {p["id"] for p in self.papers}
        assert set(data["rawSourcesById"]) == {p["id"] for p in self.papers} | {
            "pr-vllm-1",
            "pr-vllm-2",
        }
        assert data["deterministicIssues"] == []
        approved = self.reader_approved and not (
            self.reject_synthesis_once and self.successful_reviews == 1
        )
        if self.expire_after_review:
            self.deadlines[0].expires = 0
        return reply(
            V2SynthesisReview(
                approved=approved,
                factual_and_numeric_grounded=True,
                user_question_answered=True,
                taxonomy_and_comparison_clear=True,
                ascend_analysis_adequate=approved,
                issues=[]
                if approved
                else [
                    {
                        "fieldPath": "routeChapters[0].vllmAscendSummary",
                        "reason": self.feedback,
                        "sourceIds": ["pr-vllm-1"],
                    }
                ],
            )
        )

    def run(self, *, max_seconds=720, **options):
        config = ModelConfig(
            base_url="https://model.example.invalid/v1",
            model=SLOT_MODELS["reader"],
            provider="opencode-go",
            max_tokens=16000,
        )
        self.stages = []
        with LLMClient(
            config, api_key="offline-query-fixture", transport=httpx.MockTransport(self.model_http)
        ) as model:
            report = query.run_query(
                QUESTION,
                days=30,
                now=NOW,
                repositories=(CORE,),
                github_token="",
                model=model,
                transport=httpx.MockTransport(self.source_http),
                progress=self.stages.append,
                max_seconds=max_seconds,
                **options,
            )
            self.trace = deepcopy(model.trace.records)
        assert self.unexpected == [], "An optional stage swallowed an unexpected HTTP request"
        return report


@pytest.fixture
def offline_query(monkeypatch):
    return OfflineQuery(monkeypatch)


def assert_native_runtime(report):
    runtime = report["researchProcess"]["runtime"]
    assert runtime["engine"] == "sage-local" and runtime["version"]
    assert runtime["graphVersion"] == "sage-research-report-v2.5-venue-feedback-v5"
    assert runtime["nativeFeedback"] is True and runtime["status"] == "completed"
    assert runtime["visits"] == dict(Counter(runtime["nodes"]))
    assert runtime["visits"]["CaptureResearch"] == runtime["visits"]["QueryTermsSource"] == 1
    assert runtime["visits"]["FeedbackTransition"] == runtime["steps"]
    assert runtime["topology"]["futureBinding"] == {
        "future": "research_feedback",
        "from": "FeedbackTransition",
        "to": "GuardAction",
    }
    assert {"from": "FeedbackTransition", "to": "GuardAction"} in runtime["topology"]["edges"]
    actions = {node["action"]: node for node in runtime["topology"]["nodes"] if "action" in node}
    assert len(actions) == 34
    assert set(actions) == {node.action for node in agent_runtime.ACTION_NODES}
    for action, node in actions.items():
        assert node["operator"] == "MapTransformation"
        assert {"from": "Select_" + action, "to": node["id"]} in runtime["topology"]["edges"]
        assert {"from": node["id"], "to": "FeedbackTransition"} in runtime["topology"]["edges"]
        transitions = [
            row
            for row in runtime["transitions"]
            if row["from"] == action and row["node"] != "GuardAction"
        ]
        assert all(row["node"] == node["function"] for row in transitions)
        assert len(transitions) == runtime["visits"].get(node["id"], 0)
    return runtime


@pytest.mark.parametrize("reader_approved", [True, False])
@pytest.mark.parametrize("expire_after_review", [False, True])
def test_query_runs_sage_v2_cards_polish_and_independent_synthesis_review(
    offline_query, reader_approved, expire_after_review, monkeypatch
):
    monkeypatch.setattr(query._ResearchWorkflow, "polish_mode", "always", raising=False)
    case = offline_query
    case.reader_approved, case.expire_after_review = reader_approved, expire_after_review
    report = case.run()
    runtime = assert_native_runtime(report)
    rounds = 1 if reader_approved or expire_after_review else 2
    assert runtime["visits"]["DraftResearch"] == runtime["visits"]["PolishResearch"] == 1
    assert runtime["visits"]["ReviewResearch"] == rounds
    assert runtime["visits"].get("ReviseResearch", 0) == rounds - 1
    assert runtime["visits"]["FinishResearch"] == 1
    assert runtime["visits"]["SearchAcceptedVenuePapers"] == 1
    assert runtime["visits"]["ReviewPaperCard"] == runtime["visits"]["AssemblePaperCard"] == 1
    assert runtime["visits"]["ReviewPR"] == 1 and case.requests["review_pr"] == 2
    assert not {"ReadEvidence", "ValidateResearch", "PrepareReaderAttempt"} & set(runtime["nodes"])
    assert [call["stage"] for call in case.model_calls if call["stage"].endswith("research")] == [
        "draft_research",
        "polish_research",
        "review_research",
        *[stage for _ in range(rounds - 1) for stage in ("revise_research", "review_research")],
    ]
    assert {call["model"] for call in case.model_calls} == set(SLOT_MODELS.values())
    assert report["researchSynthesis"]["writerModel"] == SLOT_MODELS["writer"]
    assert report["researchSynthesis"]["reviewModel"] == SLOT_MODELS["review"]
    assert len(report["researchSynthesis"]["attempts"]) == rounds

    v2 = ResearchReportV2.model_validate(report["reportV2"])
    assert report["reportV2"] == serialize_report_v2(v2)
    assert v2.delivery_gate == evaluate_delivery_gate(v2)
    assert v2.delivery_gate.passed is (not expire_after_review)
    if expire_after_review:
        assert v2.delivery_gate.failures == ["exhaustive_coverage_complete"]
    assert (
        report["deliveryGate"]
        == report["reportV2"]["deliveryGate"]
        == report["researchSynthesis"]["deliveryGate"]
    )
    projected = apply_v2_to_legacy_report({}, v2)
    for field in (
        "abstract",
        "sections",
        "taxonomy",
        "gaps",
        "executiveSummary",
        "backgroundAndTaxonomy",
        "routeChapters",
        "engineeringRoadmap",
    ):
        assert report[field] == projected[field]
    projected_prs = {row["sourceId"]: row for row in projected["prProgress"]}
    assert {row["sourceId"] for row in report["prProgress"]} == projected_prs.keys()
    for row in report["prProgress"]:
        # Public PR publication adds identity/relevance metadata to the V2 prose.
        assert {key: row[key] for key in projected_prs[row["sourceId"]]} == projected_prs[
            row["sourceId"]
        ]
        assert row["workId"] == f"github:{row['repository']}#{row['number']}"
        assert row["relevance"] == "direct" and row["relevanceReason"]
    expected_answer = case.revised_answer if rounds == 2 else case.polished_answer
    assert report["abstract"] == expected_answer
    publishable = reader_approved and not expire_after_review
    assert (
        report["synthesisStatus"]
        == report["generation"]["status"]
        == ("generated" if publishable else "needs_review")
    )
    assert (
        report["researchSynthesis"]["status"]
        == report["review"]["status"]
        == ("approved" if publishable else "needs_review")
    )
    assert report["researchSynthesis"]["review"]["approved"] is publishable
    assert len(v2.paper_cards) == 3 and len(v2.pr_cards) == 2
    assert all(card.read_depth == "fulltext" for card in v2.paper_cards)
    assert v2.delivery_gate.route_count == 2 and v2.delivery_gate.fulltext_paper_count == 3
    assert all(not card.is_placeholder for card in v2.pr_cards)
    assert {card.vllm_status for card in v2.pr_cards} == {"open_pr", "merged_core"}
    assert report["prCoverage"]["summarized"] == 2
    assert report["paperReview"]["status"] == "approved"
    assert report["paperCoverage"]["status"] == "complete"
    assert report["retrievalCoverageSummary"]["academicClassicFetched"] == 1
    assert report["retrievalCoverageSummary"]["academicRecentFetched"] == 2
    assert report["retrievalCoverageSummary"]["fulltextReadCount"] == 3
    assert report["retrievalCoverageSummary"]["vllmHistoricalFetched"] == 1
    assert report["retrievalCoverageSummary"]["vllmRecentFetched"] == 1
    reads = report["researchSynthesis"]["reads"]
    source_ids = {p["id"] for p in case.papers} | {"pr-vllm-1", "pr-vllm-2"}
    assert report["researchSynthesis"]["readSourceIds"] == sorted(source_ids)
    assert [row["sourceId"] for row in reads] == sorted(source_ids)
    reviewed_raw = next(
        call["data"]["rawSourcesById"]
        for call in case.model_calls
        if call["stage"] == "review_research"
    )
    for read in reads:
        raw = reviewed_raw[read["sourceId"]]
        assert read["characters"] == len(raw)
        assert read["sha256"] == sha256(raw.encode()).hexdigest()
    bindings = {row["id"]: row for row in report["references"]}
    assert set(bindings) == source_ids | {ref.ref_id for ref in v2.appendices.evidence_catalog}
    for card in [*v2.paper_cards, *v2.pr_cards]:
        source_id = getattr(card, "paper_id", getattr(card, "pr_id", None))
        assert bindings[source_id]["url"] == card.url
        for ref in card.evidence_refs:
            assert ref.source_id == source_id and ref.source_url == card.url
            assert ref.quote_excerpt in reviewed_raw[source_id]
    assert {request.url.host for request in case.source_calls} >= {
        "api.github.com",
        "api.openalex.org",
        "arxiv.org",
        "export.arxiv.org",
    }
    assert sum(request.url.path.endswith("/files") for request in case.source_calls) == 2
    assert sum(request.url.path.startswith("/html/") for request in case.source_calls) == 3
    assert {"synthesizing", "reviewing"} <= set(case.stages)
    document = html_report(report)
    assert expected_answer in document
    assert all(
        html.escape(card.url, quote=True) in document for card in [*v2.paper_cards, *v2.pr_cards]
    )


def test_query_delivery_gate_overrides_optimistic_review_without_discarding_v2(offline_query):
    case = offline_query
    case.failed_gate = True
    report = case.run()
    runtime = assert_native_runtime(report)
    assert runtime["visits"]["ReviewResearch"] == 2 and runtime["visits"]["ReviseResearch"] == 1
    gate = report["deliveryGate"]
    assert gate["passed"] is False and gate["failures"] == ["direct_answer_present"]
    assert report["reportV2"]["deliveryGate"] == report["researchSynthesis"]["deliveryGate"] == gate
    assert report["synthesisStatus"] == report["generation"]["status"] == "needs_review"
    assert report["review"]["status"] == report["researchSynthesis"]["status"] == "needs_review"
    assert report["researchSynthesis"]["review"]["approved"] is False
    assert any(
        issue["kind"] == "delivery_gate"
        for issue in report["researchSynthesis"]["review"]["issues"]
    )
    revision = next(call["data"] for call in case.model_calls if call["stage"] == "revise_research")
    assert [check["name"] for check in revision["failedDeliveryGateChecks"]] == [
        "direct_answer_present"
    ]
    assert all(check["detail"] for check in revision["failedDeliveryGateChecks"])
    assert report["routeChapters"] == report["reportV2"]["routeChapters"]
    assert report["sections"] and report["paperCards"] and report["prCards"]
    assert report["abstract"] == case.revised_answer
