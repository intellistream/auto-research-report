"""Search public evidence and synthesize one user-requested topic report."""

import json
import os
import re
import socket
import time
import unicodedata
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from datetime import time as clock_time
from threading import Lock
from typing import Annotated, Callable, Literal

import httpcore
import httpx
from httpcore._backends.sync import SyncBackend, SyncStream
from httpcore._exceptions import map_exceptions
from pydantic import Field, StringConstraints

from sage_vllm_daily.agents.harness import HarnessError, LLMClient, run_structured
from sage_vllm_daily.agents.tools import untrusted_source
from sage_vllm_daily.collectors.arxiv_atom import parse_arxiv_feed
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.retrieval.arxiv_http import API_URL, MINIMUM_INTERVAL_SECONDS

from .evidence_reading import BINDING_FAILURE_CODES, read_evidence
from .model_budget import CountedModel, ModelAttemptLimit
from .paper_scope import paper_scope_rejection
from .pr_evidence import pr_excerpt
from .quality import apply_research_quality
from .query_plan import (
    CROSS_DOMAIN_PHRASES,
    GENERIC_PAPER_WORDS,
    REPOSITORIES,
    EngineeringQuery,
    PaperQuery,
    build_coverage_queries,
    build_query_plan,
    build_zero_paper_fallback_queries,
    compile_arxiv_query,
    compile_github_queries,
    ensure_mechanism_recall,
    github_core_term,
    has_inference_system_intent,
    matches_mechanism,
    needs_method_comparison,
    paper_group_matches,
    protected_background,
    relaxed_paper_match,
    safe_term,
    short_topic_term,
)

# Preserve the public prompt import after moving planning into query_plan.
from .query_plan import PLAN_PROMPT as PLAN_PROMPT
from .report_title import fallback_short_title, generate_short_title
from .reports import digest, reader_markdown_text
from .research_synthesis import (
    isolate_research_citations,
    review_research,
    synthesize_research,
    verified_evidence_fallback,
)
from .verification import (
    MAX_SUPPLEMENT_ROUNDS,
    PROSE_FIELDS,
    REVISION_PROMPT,
    WORKFLOW_SECONDS,
    CitationError,
    Deadline,
    ResearchDeadline,
    StrictResult,
    assess_evidence,
    citation_receipt,
    failure_diagnostic,
    plan_supplement,
    review_candidate,
    unsupported_numeric_fields,
    validate_citations,
)

BEIJING = timezone(timedelta(hours=8))
PAPER_LIMIT = 24
PAPER_PAGE_SIZE = 24
SEARCH_MAX_PAGES = 2
PR_LIMIT = 24
PR_PAGE_SIZE = 24
SYNTHESIS_LIMIT = 6
PR_BATCH_SIZE = 6
REQUEST_SECONDS = 15
RESPONSE_BYTES = 3_000_000
ARXIV_LOCK = Lock()
_last_arxiv_request = 0.0
_request_clock = ContextVar("topic_request_clock", default=None)


class _RequestClock:
    def __init__(self, deadline):
        self.deadline = deadline
        self.expires = time.monotonic() + min(
            REQUEST_SECONDS, deadline.remaining if deadline else REQUEST_SECONDS
        )

    def remaining(self, timeout=None):
        remaining = self.expires - time.monotonic()
        if self.deadline:
            self.deadline.check()
            remaining = min(remaining, self.deadline.remaining)
        if remaining <= 0:
            raise ValueError("Source response exceeded request budget")
        return min(remaining, timeout) if timeout is not None else remaining


def _io_timeout(timeout):
    clock = _request_clock.get()
    return clock.remaining(timeout) if clock else timeout


class _DeadlineStream:
    """Clamp network operations, including each partial socket send."""

    def __init__(self, stream):
        self.stream = stream

    def read(self, max_bytes, timeout=None):
        return self.stream.read(max_bytes, timeout=_io_timeout(timeout))

    def write(self, buffer, timeout=None):
        if not isinstance(self.stream, SyncStream):
            return self.stream.write(buffer, timeout=_io_timeout(timeout))
        # SyncStream.write reuses one timeout for every partial send. Ordinary
        # and TLS sockets both expose send(), so enforce the clock inside that
        # loop instead of delegating a static timeout to httpcore.
        try:
            with map_exceptions(
                {socket.timeout: httpcore.WriteTimeout, OSError: httpcore.WriteError}
            ):
                while buffer:
                    self.stream._sock.settimeout(_io_timeout(timeout))
                    sent = self.stream._sock.send(buffer)
                    _io_timeout(timeout)
                    if sent <= 0:
                        raise httpcore.WriteError("Socket closed during source request")
                    buffer = buffer[sent:]
        except BaseException:
            self.close()
            raise

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        stream = _DeadlineStream(
            self.stream.start_tls(
                ssl_context, server_hostname=server_hostname, timeout=_io_timeout(timeout)
            )
        )
        try:
            _io_timeout(timeout)
        except BaseException:
            stream.close()
            raise
        return stream

    def close(self):
        return self.stream.close()

    def get_extra_info(self, info):
        return self.stream.get_extra_info(info)


class _DeadlineBackend:
    def __init__(self, backend):
        self.backend = backend

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if not isinstance(self.backend, SyncBackend):
            return _DeadlineStream(
                self.backend.connect_tcp(
                    host,
                    port,
                    timeout=_io_timeout(timeout),
                    local_address=local_address,
                    socket_options=socket_options,
                )
            )
        # socket.create_connection retries all resolved addresses with the same
        # timeout. Resolve once, then clamp every individual attempt instead.
        _io_timeout(timeout)
        with map_exceptions(
            {socket.timeout: httpcore.ConnectTimeout, OSError: httpcore.ConnectError}
        ):
            addresses = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
            last_error = OSError("No addresses for source host")
            for family, kind, protocol, _, address in addresses:
                _io_timeout(timeout)
                sock = None
                try:
                    sock = socket.socket(family, kind, protocol)
                    if local_address is not None:
                        sock.bind((local_address, 0))
                    sock.settimeout(_io_timeout(timeout))
                    sock.connect(address)
                    _io_timeout(timeout)
                    for option in socket_options or ():
                        sock.setsockopt(*option)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    return _DeadlineStream(SyncStream(sock))
                except OSError as error:
                    last_error = error
                    if sock is not None:
                        sock.close()
                    _io_timeout(timeout)
                except BaseException:
                    if sock is not None:
                        sock.close()
                    raise
            raise last_error

    def connect_unix_socket(self, path, timeout=None, **kwargs):
        return _DeadlineStream(
            self.backend.connect_unix_socket(path, timeout=_io_timeout(timeout), **kwargs)
        )

    def sleep(self, seconds):
        return self.backend.sleep(_io_timeout(seconds))


def _bound_request_transport(client, url):
    # HTTPX has no public sync network-backend hook. Keep this adapter in one
    # place and test it through the real HTTPX/httpcore stream, not a mock read.
    transport = client._transport_for_url(httpx.URL(url))
    if isinstance(transport, httpx.HTTPTransport):
        backend = transport._pool._network_backend
        if not isinstance(backend, _DeadlineBackend):
            if transport._pool.connections:
                raise ValueError("Source request budget requires a bounded connection")
            transport._pool._network_backend = _DeadlineBackend(backend)
        return True
    return False


class RetrievalLimit(RuntimeError):
    pass


@dataclass
class RetrievalBudget:
    max_expressions: int = 10
    max_http: int = 12
    expressions: int = 0
    http: int = 0
    parent: "RetrievalBudget | None" = None
    blocked_reason: str | None = None

    def expression(self):
        if self.blocked_reason:
            raise RetrievalLimit(self.blocked_reason)
        if self.expressions >= self.max_expressions:
            raise RetrievalLimit("expression_budget")
        if self.http >= self.max_http:
            raise RetrievalLimit("http_budget")
        if self.parent:
            self.parent.expression()
        self.expressions += 1

    def request(self):
        if self.blocked_reason:
            raise RetrievalLimit(self.blocked_reason)
        if self.http >= self.max_http:
            raise RetrievalLimit("http_budget")
        if self.parent:
            self.parent.request()
        self.http += 1


MODEL_ERRORS = (HarnessError, httpx.HTTPError, ValueError, ResearchDeadline)
SOURCE_ERRORS = (httpx.HTTPError, ValueError, TypeError, KeyError, ResearchDeadline, RetrievalLimit)
PR_ROW_ERRORS = (*SOURCE_ERRORS, AttributeError)

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1200)]
SourceIds = Annotated[list[Text], Field(min_length=1, max_length=8)]


class Finding(StrictResult):
    title: Text
    paragraphs: list[Text] = Field(min_length=1, max_length=3)
    sourceIds: SourceIds


class Comparison(StrictResult):
    problem: Text
    approach: Text
    tradeoff: Text
    sourceIds: SourceIds


class ResearchGap(StrictResult):
    title: Text
    observation: Text
    question: Text
    validation: Text
    sourceIds: SourceIds


class PRProgress(StrictResult):
    sourceId: Text
    problem: Text
    optimization: Text
    effects_and_limits: Text


class PRDecision(StrictResult):
    sourceId: Text
    relevance: Literal["direct", "related", "excluded"]
    reason: Text
    problem: Text | None = None
    optimization: Text | None = None
    effects_and_limits: Text | None = None


class Synthesis(StrictResult):
    abstract: str = ""
    researchQuestions: list[Text] = Field(default_factory=list, max_length=4)
    sections: list[Finding] = Field(default_factory=list, max_length=5)
    taxonomy: list[Comparison] = Field(default_factory=list, max_length=5)
    gaps: list[ResearchGap] = Field(default_factory=list, max_length=5)
    prProgress: list[PRProgress] = Field(default_factory=list, max_length=12)
    prDecisions: list[PRDecision] = Field(default_factory=list, max_length=PR_BATCH_SIZE)


# This public prompt still drives PR batches; research prose has its own prompt.
SYNTHESIS_PROMPT = """逐项判断本批每个真实PR与用户研究方向的相关性，直接相关的PR按推理性能日报写三段。
每个expectedPRIds都必须恰好返回一项prDecisions，sourceId逐字复制，写明relevance与reason。
direct表示确实实现、优化、修复或适配用户所问机制，或改变该机制的兼容性、状态契约、数据路径。
即使PR的主功能更广，只要实际改动上述机制的捕获、回放、调用或缓冲交接，也应判为direct。
related表示有具体背景关联但未直接改变该机制；excluded表示仅在继承功能、测试环境、
通用模板或无关性能对照中提及关键词。不能只依据标题或关键词次数决定。
若作者明确说明本PR已被后续PR取代，可将旧项列为related并在reason保留继任关系，避免把同一改动当成两项独立进展。
每项判定都要说明当前摘录中的具体依据。没有测试数据不会让直接的机制修复变得不相关。
叠加开发的PR要看相对其共同基础的本次增量。继承的实现、父提交的改动和仅作为前提的兼容能力不算本PR的新改动。
每项 PR 使用同一来源的三段中文，problem写原有问题，optimization写本次优化方法，
effects_and_limits写作者报告的效果、测试条件和适用边界。每段一句，建议20–80字。
direct必须填写上述三字段，related和excluded将三字段留空。不得把多个PR混为一项或推测未说明的收益。
若标题和摘录只说计划优化且未详述原有问题，problem直接写“原 PR 未说明具体问题”。方法未详述时也直接标明。
缺少测量时写清“本次摘录未见配对性能测试数据”，并保留可核实的机制和适用边界。
论文摘要用于核查背景与研究问题。
论文只提供 arXiv 摘要；PR 只提供 GitHub 元数据和作者描述摘录。不得声称核验了全文、提交差异、评论或复现实验。
分别说明局部微基准和端到端结果。无配对对照时不做因果归因。更新时间可能来自元数据编辑。
性能数字须在同一PR的作者说明中出现；PR编号、日期和代码补丁中的数字不能作为测量依据。
Research Gap 写明已知证据、当前证据无法回答的具体问题和可证伪的验证方案（对照、指标和条件）。
检索结果有限；源缺失、摘录未提及、观察到的反例都不能证明不存在其他研究。没有证据支撑时留空 gaps。
只需返回prDecisions和gaps两个字段。includeGaps为false时gaps留空，否则最多三项。
每项gap的sourceIds至多四条且不重复。requiredDirectIds中的PR必须保留为direct并完整修订三段。
sourceIds须逐字复制allowedSourceIds中的真实ID。PR的标题、编号、链接和状态由程序填充。
完整JSON格式示例
{"prDecisions":[{"sourceId":"实际PR来源ID","relevance":"direct","reason":"摘录中的直接机制改动",
"problem":"原有问题","optimization":"优化方法","effects_and_limits":"效果、条件和边界"}],
"gaps":[{"title":"待验证问题","observation":"所给证据中的观察","question":"尚待验证的具体问题",
"validation":"可证伪的对照测试","sourceIds":["实际来源ID"]}]}。
没有可支撑的研究缺口时gaps使用空数组。不要输出外部链接、命令或账号凭据。"""


def _phrase(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    return " ".join(re.findall(r"[^\W_]+(?:\+\+|#(?=\s|$))?", normalized))


def _matches(value: str, terms: list[str]) -> bool:
    return matches_mechanism(value, terms)


def _prefer_title(
    rows: list[dict], terms: list[str], date_key: str, limit: int, *, query_plan=None
) -> list[dict]:
    def mechanism_score(row):
        if query_plan is None:
            return 0
        title = row["title"]
        text = title + " " + row.get("summary", "")
        return sum(
            2 if _matches(title, concept.terms) else 1 if _matches(text, concept.terms) else 0
            for concept in query_plan.concepts
        )

    ranked = sorted(
        rows,
        key=lambda row: (
            mechanism_score(row),
            sum(_matches(row["title"], [term]) for term in terms),
            sum(_matches(row.get("summary", ""), [term]) for term in terms),
            row[date_key],
        ),
        reverse=True,
    )
    return sorted(ranked[:limit], key=lambda row: row[date_key], reverse=True)


def _paper_relevance(row, plan):
    """A bounded, deterministic gate against the original question, not a broad query."""
    title = row.get("title", "")
    text = title + " " + row.get("abstract", row.get("summary", ""))
    categories = [*row.get("categories", []), row.get("primary_category") or ""]
    if not any(cat.startswith("cs.") or cat == "stat.ML" for cat in categories) and not _matches(
        text, list(CROSS_DOMAIN_PHRASES)
    ):
        return 0
    concepts = [concept.terms for concept in plan.concepts]
    question = plan.originalQuery + " " + " ".join(term for group in concepts for term in group)
    system_question = has_inference_system_intent(plan)
    if paper_scope_rejection(row, plan):
        return 0
    if (
        re.search(r"\b(?:acl\s*graph|aclgraph|ascend\s+graph)\b", plan.originalQuery, re.I)
        and not re.search(
            r"kv[ -]?cache|prefill|offload|disaggregat|continuous[ -]?batch|连续批|解耦",
            plan.originalQuery,
            re.I,
        )
        and not _matches(
            text,
            [
                "graph capture",
                "graph replay",
                "graph execution",
                "CUDA graph",
                "ACL Graph",
                "aclgraph",
                "static graph",
                "graph compilation",
                "TorchAir",
            ],
        )
    ):
        return 0
    topic = short_topic_term(plan).casefold()
    subject = re.sub(r"[\u2010-\u2015]", "-", " ".join(title.split()))
    subject = re.sub(r"\btraining[ -]free\b", "", subject, flags=re.I)
    subject = re.sub(
        r"\bpost[ -]?training\s+(?:(?:model|weight[ -]only)\s+)?quantization\b",
        "quantization",
        subject,
        flags=re.I,
    )
    # Auxiliary methods and comparators do not change the optimization target.
    target = re.split(
        r"\b(?:against|versus|baselines?|guided by|evidence from|with|using|via|by|from)\b",
        subject,
        maxsplit=1,
        flags=re.I,
    )[0]
    # Auxiliary measurements are not a second optimization target.
    target = re.sub(
        r"\b(?:inference|serving)\s+(?:(?:kernel|runtime|performance|inference|serving)\s+)?"
        r"(?:profiling|profiles?|telemetry|evidence|traces?|benchmark(?:s|ing)?|"
        r"evaluations?|metrics?|logs?|measurements?)\b",
        "",
        target,
        flags=re.I,
    )
    training = r"(?:pre[ -]?training|post[ -]?training|fine[ -]?tuning|training)"
    inference = r"(?:inference|serving|decoding|prefill|batching|kv[ -]cache)"
    training_subject = re.search(rf"\b{training}\b", subject, re.I)
    training_target = re.search(rf"\b{training}\b", target, re.I)
    inference_target = re.search(rf"\b{inference}\b", target, re.I)
    # Explicit co-targets preserve real joint serving. A training target plus
    # an arbitrary occurrence of "inference" is not enough to establish this.
    qualifiers = r"(?:(?:LLM|VLM|GPU|NPU|online|offline)\s+){0,2}"
    joint_target = re.search(
        rf"\b{training}(?:\s+(?:jobs|workloads|tasks))?\s*(?:and|&|/|[-–—])\s*{qualifiers}{inference}\b|"
        rf"\b{inference}(?:\s+(?:jobs|workloads|tasks|requests))?\s*(?:and|&|/|[-–—])\s*{qualifiers}{training}\b",
        target,
        re.I,
    )
    training_objective = re.search(
        r"\b(?:we\s+(?:study|propose|optimize)|to\s+improve)[^.]{0,120}"
        r"\b(?:training efficiency|pretraining|training optimization)\b",
        row.get("abstract", row.get("summary", "")),
        re.I,
    )
    if system_question and (training_subject or training_objective):
        if (training_target and not joint_target) or not inference_target:
            return 0
    domain_conflict = re.search(
        r"\b(?:kinematic\w*|retarget\w*|robot\w*|grasp\w*|dexterous|motion[ -]capture|"
        r"humanoid\w*|vision[ -]language[ -]action|vla|motion\s+diffusion|"
        r"mobile\s+gui|gui\s+control|touchscreen|biomedical|clinical|medical|"
        r"biolog\w*|genomic\w*|protein|drug|molecular|crystal\w*|materials?|traffic|transportation|"
        r"financial|portfolio|stock\s+market|trading)\b",
        text,
        re.I,
    )
    explicit_system = _matches(
        text,
        [
            *CROSS_DOMAIN_PHRASES,
            "LLM inference scheduler",
            "LLM serving scheduler",
            "NPU compiler",
            "GPU compiler",
            "tensor compiler",
            "kernel launch",
            "operator fusion",
            "graph compilation",
        ],
    )
    if system_question and domain_conflict:
        language_system = re.compile(
            r"\b(?:LLM|VLM|language[ -]models?|large[ -]language[ -]models?)\s+"
            r"(?:inference|serving|systems?|scheduler|decoding)|"
            r"\bvLLM(?:[ -]Ascend)?\b|\bKV[ -]cache\s+(?:compression|offload|management)",
            re.I,
        )
        conflicting_subject = re.search(
            r"robot|humanoid|\bvla\b|motion\s+mamba|dexo|mobile\s+gui|gui\s+control", title, re.I
        )
        strong_conflict = re.search(
            r"\b(?:robot\w*|humanoid\w*|vla|grasp\w*|dexterous|kinematic\w*|retarget\w*)\b|"
            r"vision[ -]language[ -]action|motion[ -](?:capture|diffusion)|mobile\s+gui|gui\s+control",
            text,
            re.I,
        )
        # A comparator in a robotics/GUI title is not the paper's subject.
        # Bare vLLM/KV/CUDA names cannot establish language-system focus here.
        subject_title = re.split(
            r"\b(?:against|versus|vs|compared|baselines?)\b|"
            r"\b(?:with|using|via)\b(?=.*\bbaselines?\b)|对照|基线",
            title,
            maxsplit=1,
            flags=re.I,
        )[0]
        language_subject = re.search(
            r"\b(?:LLM|VLM|language[ -]models?|large[ -]language[ -]models?|vLLM(?:[ -]Ascend)?)\s+"
            r"(?:inference|serving|systems?|scheduler|decoding|compiler)\b|"
            r"\bKV[ -]cache\s+(?:compression|offload|management)\b",
            subject_title,
            re.I,
        )
        if (
            not explicit_system
            or not language_system.search(text)
            or ((conflicting_subject or strong_conflict) and not language_subject)
        ):
            return 0
    # Include portable mechanisms even when the planner supplied only platform
    # synonyms. These are also used by the zero-paper searches.
    for pattern, terms in (
        (
            r"graph|静态图",
            [
                "graph capture",
                "graph execution",
                "graph replay",
                "CUDA graph",
                "ACL Graph",
                "aclgraph",
                "Ascend graph",
            ],
        ),
        (
            r"offload|卸载",
            ["offload", "offloading", "CPU NPU offload", "KV cache offload", "weight offload"],
        ),
        (r"kv[\s-]*cache|键值缓存", ["KV cache", "key value cache"]),
    ):
        if system_question and re.search(pattern, question, re.I):
            concepts.append(terms)
    if system_question and not _matches(
        text,
        [
            "LLM",
            "language model",
            "inference",
            "serving",
            "prefill",
            "decode",
            "decoding",
            "KV cache",
            "MoE",
            "expert offloading",
            "prompt processing",
            *CROSS_DOMAIN_PHRASES,
        ],
    ):
        return 0
    score = 0
    for group in concepts:
        specific = [
            term
            for term in group
            if term.casefold() == topic
            or any(word.casefold() not in GENERIC_PAPER_WORDS for word in term.split())
        ]
        score += max(
            (
                (4 if len(term.split()) > 1 else 2)
                if _matches(title, [term])
                else (2 if len(term.split()) > 1 else 1)
                if _matches(text, [term])
                else 0
                for term in specific
            ),
            default=0,
        )
    return score if score >= 2 else 0


def _rank_papers(rows, plan):
    scored = [{**row, "relevanceScore": _paper_relevance(row, plan)} for row in rows]
    ranked = sorted(
        (row for row in scored if row["relevanceScore"] > 0),
        key=lambda row: (row["relevanceScore"], row["publishedAt"]),
        reverse=True,
    )
    baseline = protected_background(ranked, plan)[:2] if needs_method_comparison(plan) else []
    ids = {row["id"] for row in baseline}
    return [*(row for row in ranked if row["id"] not in ids)][
        : PAPER_LIMIT - len(baseline)
    ] + baseline


def _safe_model_metadata(call):
    """Copy only protocol enums and numeric counters, never arbitrary model text."""
    result = {}
    if call.get("usage_unknown") is True:
        result["usage_unknown"] = True
    for key in ("prompt_tokens", "completion_tokens", "reasoning_tokens"):
        value = call.get(key)
        if type(value) is int and value >= 0 and not call.get("usage_unknown"):
            result[key] = value
    status = call.get("http_status")
    if type(status) is int and 100 <= status <= 599:
        result["http_status"] = status
    enums = {
        "finish_reason": {"stop", "length", "tool_calls", "function_call", "content_filter"},
        "error_code": {
            "rate_limit_exceeded",
            "insufficient_quota",
            "model_unavailable",
            "timeout",
            "budget_exhausted",
            "invalid_response",
            "authentication_error",
            "server_error",
        },
        "transport_error": {
            "ConnectError",
            "ConnectTimeout",
            "ReadError",
            "ReadTimeout",
            "WriteError",
            "WriteTimeout",
            "PoolTimeout",
            "RemoteProtocolError",
        },
        "protocol_error": {
            "KeyError",
            "IndexError",
            "TypeError",
            "ValueError",
            "AttributeError",
            "LocalProtocolError",
            "ModelRequestRejected",
        },
        "protocol_stage": {
            "request_build",
            "request_validation",
            "transport",
            "response_json",
            "usage",
            "billing",
            "model_identifier",
            "message",
            "reasoning",
            "tool_calls",
            "final_text",
        },
    }
    for key, allowed in enums.items():
        value = call.get(key)
        if isinstance(value, str) and value in allowed:
            result[key] = value
    context = call.get("error_context")
    if (
        isinstance(context, dict)
        and isinstance(context.get("phase"), str)
        and context["phase"] in enums["protocol_stage"]
    ):
        phase = context["phase"]
        safe = {
            "phase": phase,
            "message": "request construction failed"
            if phase == "request_build"
            else "local model request rejected"
            if phase == "request_validation"
            else "transport operation failed"
            if phase == "transport"
            else "response protocol validation failed",
            **{
                key: context[key]
                for key in ("send_started", "body_started")
                if type(context.get(key)) is bool
            },
        }
        exception_type = context.get("exception_type")
        if (
            isinstance(exception_type, str)
            and exception_type in enums["protocol_error"] | enums["transport_error"]
        ):
            safe["exception_type"] = exception_type
        frames = context.get("frames")
        safe["frames"] = [
            {"file": frame["file"], "function": frame["function"], "line": frame["line"]}
            for frame in (frames if isinstance(frames, list) else [])[:6]
            if isinstance(frame, dict)
            and re.fullmatch(r"[\w.-]+\.py", str(frame.get("file", "")))
            and re.fullmatch(r"\w+|<module>|<lambda>", str(frame.get("function", "")))
            and type(frame.get("line")) is int
            and frame["line"] > 0
        ]
        result["errorContext"] = safe
    if type(call.get("retry_safe")) is bool:
        result["retrySafe"] = call["retry_safe"]
    return result


def normalize_query(query: str) -> str:
    if not isinstance(query, str):
        raise ValueError("研究方向须为文本。")
    query = " ".join(query.split())
    if not 2 <= len(query) <= 120 or len(_phrase(query)) < 2:
        raise ValueError("请输入 2–120 字的研究方向，包含文字或数字。")
    return query


def _search_terms(query: str, model: LLMClient | None, deadline=None) -> list[str]:
    """Compatibility helper; long questions use the same concept planner."""
    literal = safe_term(query)
    if query.isascii() and 1 <= len(literal.split()) <= 3:
        return [literal]
    plan = build_query_plan(query, model, deadline)
    return [concept.terms[0] for concept in plan.concepts[:2]]


_deep_stage_session = ContextVar("deep_stage_session", default=None)


def _request(
    client: httpx.Client,
    url: str,
    *,
    params: dict | None = None,
    headers: dict,
    deadline=None,
    budget=None,
    progress=None,
    _deep_bypass=False,
) -> bytes:
    session = _deep_stage_session.get()
    if session is not None and not _deep_bypass:

        def replay():
            if progress:
                progress()
            if deadline:
                deadline.check()
            if budget:
                budget.request()

        return session.retrieve_request(
            url,
            params,
            lambda: _request(
                client,
                url,
                params=params,
                headers=headers,
                deadline=deadline,
                budget=budget,
                progress=progress,
                _deep_bypass=True,
            ),
            replay,
        )
    if url not in {API_URL, "https://api.github.com/search/issues"} and not re.fullmatch(
        r"https://api\.github\.com/repos/vllm-project/(?:vllm|vllm-ascend)/pulls/[1-9]\d{0,7}", url
    ):
        raise ValueError("Unsupported public search endpoint")
    if progress:
        progress()
    if deadline:
        deadline.check()
    if budget:
        budget.request()
    clock = _RequestClock(deadline)
    bounded = _bound_request_transport(client, url)
    token = _request_clock.set(clock)
    try:
        with client.stream(
            "GET", url, params=params, headers=headers, timeout=clock.remaining()
        ) as response:
            clock.remaining()
            if response.is_error:
                # Retain the public provider's exact diagnostic, bounded by the
                # same byte/time limits as successful responses.
                if not bounded and not response.is_stream_consumed:
                    response.raise_for_status()
                error_body = bytearray()
                for chunk in response.iter_bytes():
                    clock.remaining()
                    error_body.extend(chunk[: max(0, 4096 - len(error_body))])
                    if len(error_body) >= 4096:
                        break
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as error:
                    try:
                        data = json.loads(error_body)
                        error.upstream_message = str(data.get("message", ""))[:500]
                    except (ValueError, AttributeError):
                        error.upstream_message = ""
                    raise
            # In-memory mock responses are safe. An injected blocking stream
            # without a cancellable/timed network backend cannot enforce this
            # contract, so reject it before calling its potentially blocking iterator.
            if not bounded and not response.is_stream_consumed:
                raise ValueError("Source stream cannot enforce request budget")
            body = bytearray()
            chunks = response.iter_bytes()
            while True:
                clock.remaining()
                try:
                    chunk = next(chunks)
                except StopIteration:
                    break
                if progress:
                    progress()
                clock.remaining()
                if len(body) + len(chunk) > RESPONSE_BYTES:
                    raise ValueError("Source response exceeded request budget")
                body.extend(chunk)
            if progress:
                progress()
            clock.remaining()
    finally:
        _request_clock.reset(token)
    return bytes(body)


def _excerpt(value: str, max_length: int = 1600) -> str:
    text = " ".join(value.split())
    return text if len(text) <= max_length else text[:max_length].rstrip() + " […]"


def _time(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timestamp.utcoffset() is None:
        raise ValueError("Expected timezone-aware source timestamp")
    return timestamp.astimezone(timezone.utc)


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _search_receipt(query_id, track, expression, start, end):
    return {
        "queryId": query_id,
        "track": track,
        "expression": expression,
        "query": expression,
        "startDate": _stamp(start),
        "endDate": _stamp(end),
        "status": "unavailable",
        "returned": 0,
        "total": None,
        "limited": False,
        "reasonCode": "source_failure",
        "upstreamTotal": None,
        "pageFetched": 0,
        "fetched": 0,
        "identityRejected": 0,
        "dateRejected": 0,
        "phraseRejected": 0,
        "domainRejected": 0,
        "deduplicated": 0,
        "selected": 0,
        "selectionLimitRejected": 0,
    }


def _finish_search_receipt(receipt, selected, *, incomplete=False):
    """Fetched rows partition into rejects, duplicates, retained and capped rows."""
    receipt["selected"] = selected
    rejected = sum(
        receipt[key]
        for key in (
            "identityRejected",
            "dateRejected",
            "phraseRejected",
            "domainRejected",
            "deduplicated",
        )
    )
    receipt["selectionLimitRejected"] = receipt["fetched"] - rejected - selected
    receipt["rejectedCandidates"] = receipt["domainRejected"]
    if receipt["status"] == "budget_exhausted" or receipt.get("stopReason") == "source_failure":
        return
    sampled = incomplete or (receipt["upstreamTotal"] or 0) > receipt["fetched"]
    filtered = rejected - receipt["deduplicated"]
    limited = sampled or filtered > 0 or receipt["selectionLimitRejected"] > 0
    receipt.update(
        status="limited" if limited else "complete",
        limited=limited,
        reasonCode="page_limit"
        if sampled
        else "result_limit"
        if receipt["selectionLimitRejected"]
        else "irrelevant_candidates"
        if receipt["domainRejected"] and not selected
        else "filtered_candidates"
        if filtered
        else "complete",
    )


def _search_failure(receipt, error):
    # Never serialize exception text: it can contain URLs, auth headers or keys.
    receipt.update(
        errorType=re.sub(r"[^A-Za-z0-9_]", "", type(error).__name__)[:80],
        errorStage="arxiv_search" if receipt["track"] != "engineering" else "github_search",
        failureReason="timeout"
        if isinstance(error, httpx.TimeoutException)
        else "network"
        if isinstance(error, httpx.TransportError)
        else "http_status"
        if isinstance(error, httpx.HTTPStatusError)
        else "budget"
        if isinstance(error, (RetrievalLimit, ResearchDeadline))
        else "invalid_source",
    )
    if isinstance(error, httpx.HTTPStatusError):
        message = getattr(error, "upstream_message", "")
        safe_messages = {"More than five AND / OR / NOT operators were used.", "Validation Failed"}
        rate_limit = error.response.status_code == 403 and (
            error.response.headers.get("x-ratelimit-remaining") == "0"
            or re.search(r"rate[ -]limit", message, re.I)
        )
        receipt.update(
            httpStatus=error.response.status_code,
            errorType=type(error).__name__,
            upstreamMessage="API rate limit exceeded"
            if rate_limit
            else message
            if message in safe_messages
            else "HTTP source request failed",
            limited=True,
        )
        if rate_limit:
            receipt.update(
                status="limited", reasonCode="github_rate_limited", stopReason="source_failure"
            )
            return
    if isinstance(error, RetrievalLimit):
        reason = (
            str(error)
            if str(error) in {"http_budget", "expression_budget", "github_rate_limited"}
            else "http_budget"
        )
        receipt.update(
            status="limited" if reason == "github_rate_limited" else "budget_exhausted",
            limited=True,
            reasonCode=reason,
        )
    elif isinstance(error, ResearchDeadline):
        receipt.update(status="budget_exhausted", limited=True, reasonCode="deadline")
    elif receipt["pageFetched"]:
        receipt.update(
            status="limited", limited=True, reasonCode="source_failure", stopReason="source_failure"
        )
    # ExecutionCancelled is deliberately not part of SOURCE_ERRORS.


def _arxiv_page(client, expression, offset, deadline, budget, progress, *, background=False):
    global _last_arxiv_request
    # Every page follows the same public endpoint, pacing and shared HTTP budget.
    while not ARXIV_LOCK.acquire(timeout=0.1):
        if progress:
            progress()
        if deadline:
            deadline.check()
    try:
        delay = _last_arxiv_request + MINIMUM_INTERVAL_SECONDS - time.monotonic()
        if deadline and delay >= deadline.remaining:
            raise ResearchDeadline("arXiv pacing exceeded research deadline")
        while delay > 0:
            if progress:
                progress()
            time.sleep(min(delay, 0.1))
            delay = _last_arxiv_request + MINIMUM_INTERVAL_SECONDS - time.monotonic()
        _last_arxiv_request = time.monotonic()
        raw = _request(
            client,
            API_URL,
            params={
                "search_query": expression,
                "start": offset,
                "max_results": PAPER_PAGE_SIZE,
                "sortBy": "relevance" if background else "submittedDate",
                "sortOrder": "descending",
            },
            headers={"Accept": "application/atom+xml"},
            deadline=deadline,
            budget=budget,
            progress=progress,
        )
        feed = parse_arxiv_feed(raw)
        if feed.start_index != offset:
            raise ValueError("Unexpected arXiv page offset")
        return feed
    finally:
        ARXIV_LOCK.release()


def _search_papers(
    client,
    terms,
    start,
    end,
    deadline=None,
    *,
    budget=None,
    progress=None,
    track="recent",
    query_plan=None,
    deferred_pages=None,
):
    spec = (
        terms
        if isinstance(terms, PaperQuery)
        else PaperQuery(id="paper-search", conceptIds=["c1"], groups=[terms])
    )
    terms = list(dict.fromkeys(term for group in spec.groups for term in group))
    expression = compile_arxiv_query(spec, start, end)
    receipt = _search_receipt(spec.id, track, expression, start, end)
    coverage = {
        "source": "arXiv",
        "track": track,
        "status": "unavailable",
        "returned": 0,
        "note": "论文来源暂时不可用。",
        "queries": [receipt],
    }
    if progress:
        progress()
    candidates = {}
    plan = query_plan or build_query_plan(" ".join(terms))

    def fetch_pages():
        try:
            if budget:
                budget.expression()
            for page in range(SEARCH_MAX_PAGES):
                for attempt in range(2):
                    try:
                        feed = _arxiv_page(
                            client,
                            expression,
                            page * PAPER_PAGE_SIZE,
                            deadline,
                            budget,
                            progress,
                            background=track == "background",
                        )
                        break
                    except (httpx.TimeoutException, httpx.NetworkError) as error:
                        _search_failure(receipt, error)
                        if attempt:
                            raise
                        receipt["transientRetryCount"] = receipt.get("transientRetryCount", 0) + 1
                        if deadline and deadline.remaining <= 0.1:
                            raise
                        time.sleep(0.1)
                receipt["pageFetched"] += 1
                receipt["upstreamTotal"] = receipt["total"] = feed.total_results
                for paper in feed.papers[:PAPER_PAGE_SIZE]:
                    if progress:
                        progress()
                    receipt["fetched"] += 1
                    if not start <= paper.published <= end:
                        receipt["dateRejected"] += 1
                        continue
                    source_id = "arxiv-" + paper.arxiv_id.replace("/", "-")
                    row = {
                        "id": source_id,
                        "title": paper.title,
                        "url": f"https://arxiv.org/abs/{paper.arxiv_id}{paper.version or ''}",
                        "publishedAt": _stamp(paper.published),
                        "updatedAt": _stamp(paper.updated),
                        "evidenceLevel": "arXiv 预印本摘要",
                        "summary": _excerpt(paper.abstract),
                        "abstract": paper.abstract,
                        "categories": list(paper.categories),
                        "primary_category": paper.primary_category,
                        "track": track,
                    }
                    text = paper.title + " " + paper.abstract
                    phrase_match = all(paper_group_matches(text, group) for group in spec.groups)
                    relaxed = (
                        not phrase_match
                        and has_inference_system_intent(plan)
                        and relaxed_paper_match(text, spec.groups)
                    )
                    if not phrase_match and not relaxed:
                        receipt["phraseRejected"] += 1
                    elif not _paper_relevance(row, plan):
                        receipt["domainRejected"] += 1
                    elif source_id in candidates:
                        receipt["deduplicated"] += 1
                    else:
                        candidates[source_id] = row
                        if relaxed:
                            receipt["phraseRelaxed"] = receipt.get("phraseRelaxed", 0) + 1
                if (
                    len(feed.papers) < PAPER_PAGE_SIZE
                    or (page + 1) * PAPER_PAGE_SIZE >= feed.total_results
                ):
                    break
                if page + 1 < SEARCH_MAX_PAGES:
                    yield True
        except SOURCE_ERRORS as error:
            _search_failure(receipt, error)
            if not receipt["pageFetched"]:
                coverage["status"] = receipt["status"]
                return

    def result():
        if not receipt["pageFetched"]:
            return [], coverage
        rows = _rank_papers(list(candidates.values()), plan)
        failed = receipt["reasonCode"] == "source_failure" and receipt["limited"]
        _finish_search_receipt(receipt, len(rows), incomplete=failed)
        receipt["returned"] = len(rows)
        coverage.update(
            status=receipt["status"],
            returned=len(rows),
            total=receipt["total"],
            note=(
                f"最多读取 {SEARCH_MAX_PAGES} 页、每页 {PAPER_PAGE_SIZE} 条预印本候选，"
                f"按原问题与计算领域筛选，保留至多 {PAPER_LIMIT} 条；分层计数见查询回执。"
            ),
        )
        return rows, coverage

    pages = fetch_pages()
    if deferred_pages is None:
        for _ in pages:
            pass
    elif next(pages, False):

        def resume():
            next(pages, None)
            return result()

        deferred_pages.append((receipt, resume))
    return result()


def _pr_row(item, repository, term, start, end, *, receipt=None):
    number = item["number"]
    pull = item["pull_request"]
    expected = f"https://github.com/{repository}/pull/{number}"
    if (
        type(number) is not int
        or number < 1
        or item["repository_url"] != f"https://api.github.com/repos/{repository}"
        or pull["html_url"] != expected
        or item["state"] not in {"open", "closed"}
        or not isinstance(item["title"], str)
        or not item["title"].strip()
    ):
        raise ValueError("Invalid PR identity")
    title, body = item["title"], item.get("body") or ""
    if not isinstance(body, str):
        raise ValueError("Invalid PR description")
    updated = _time(item["updated_at"])
    created = _time(item["created_at"])
    closed = _time(item["closed_at"]) if item.get("closed_at") else None
    merged = _time(pull["merged_at"]) if pull.get("merged_at") else None
    if not start <= updated <= end:
        if receipt is not None:
            receipt["dateRejected"] += 1
        return None
    terms = [term] if isinstance(term, str) else term
    if terms and not _matches(title + " " + body, terms):
        if receipt is not None:
            receipt["phraseRejected"] += 1
        return None
    # Ordered from most specific event to last metadata update for equal timestamps.
    events = {"merged": merged, "closed": closed, "created": created, "updated": updated}
    event, when = max(
        ((event, at) for event, at in events.items() if at is not None and start <= at <= end),
        key=lambda pair: pair[1],
    )
    return {
        "id": f"pr-{repository.split('/')[-1]}-{number}",
        "workId": f"github:{repository}#{number}",
        "url": expected,
        "repository": repository,
        "number": number,
        "title": _excerpt(title, 450),
        "summary": pr_excerpt(body, lambda text: _matches(text, terms)),
        "evidenceLevel": "GitHub PR 元数据与作者描述" if body.strip() else "GitHub PR 元数据",
        "state": "merged" if merged else item["state"],
        "createdAt": _stamp(created),
        "updatedAt": _stamp(updated),
        "closedAt": _stamp(closed) if closed else None,
        "mergedAt": _stamp(merged) if merged else None,
        "event": event,
        "eventAt": _stamp(when),
    }


def _search_prs(
    client,
    repository,
    terms,
    start,
    end,
    token,
    deadline=None,
    *,
    budget=None,
    progress=None,
    query_plan=None,
    deferred_pages=None,
):
    budget = budget or RetrievalBudget()
    specs = [
        term
        if isinstance(term, EngineeringQuery)
        else EngineeringQuery(id=f"pr-{i}", conceptIds=["c1"], terms=[term])
        for i, term in enumerate(terms, 1)
    ]
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        **({"Authorization": "Bearer " + token} if token else {}),
    }
    candidates = {}
    queries = []
    origins = {}
    # Explicit identities share the existing HTTP pool; at most two, never an
    # unbounded sweep through issue numbers. Terms cannot veto a named PR.
    explicit = re.findall(
        r"(?<![\w])#([1-9]\d{0,7})\b|github\.com/"
        + re.escape(repository)
        + r"/pull/([1-9]\d{0,7})\b",
        query_plan.originalQuery if query_plan else "",
    )
    for number in list(dict.fromkeys(a or b for a, b in explicit))[:2]:
        receipt = _search_receipt(
            f"{repository}-{number}", "engineering", f"identity:{repository}#{number}", start, end
        )
        receipt["retrievalStrategies"] = ["explicit_identity"]
        queries.append(receipt)
        try:
            budget.expression()
            raw = _request(
                client,
                f"https://api.github.com/repos/{repository}/pulls/{number}",
                headers=headers,
                deadline=deadline,
                budget=budget,
                progress=progress,
            )
            item = json.loads(raw)
            if item["number"] != int(number) or item["base"]["repo"]["full_name"] != repository:
                raise ValueError("Invalid PR identity")
            item = {
                **item,
                "repository_url": f"https://api.github.com/repos/{repository}",
                "pull_request": {"html_url": item["html_url"], "merged_at": item.get("merged_at")},
            }
            receipt.update(pageFetched=1, fetched=1, total=1, upstreamTotal=1)
            row = _pr_row(item, repository, [], start, end, receipt=receipt)
            if row:
                candidates[row["workId"]] = row
                origins[row["workId"]] = receipt
            _finish_search_receipt(receipt, int(row is not None))
        except SOURCE_ERRORS as error:
            _search_failure(receipt, error)
            if receipt.get("reasonCode") == "github_rate_limited":
                budget.blocked_reason = "github_rate_limited"
                break
    # Every generated query is independently budgeted. Precision alternatives
    # precede word-group variants, and all results share the PR identity pool.
    pending = sorted(
        [
            (priority, spec, expression)
            for spec in specs
            for priority, expression in enumerate(
                compile_github_queries(repository, spec.terms, start, end)
            )
        ],
        key=lambda row: row[0],
    )
    pending = list(
        {
            expression: (priority, spec, expression)
            for priority, spec, expression in reversed(pending)
        }.values()
    )[::-1]
    for index, (priority, spec, expression) in enumerate(pending, 1):
        if budget.blocked_reason == "github_rate_limited":
            break
        if progress:
            progress()
        receipt = _search_receipt(
            f"{repository.rsplit('/', 1)[1]}-{spec.id}-{index}",
            "engineering",
            expression,
            start,
            end,
        )
        queries.append(receipt)
        receipt["queryPriority"] = priority

        def fetch_pages(spec=spec, receipt=receipt, expression=expression, fallback_for=None):
            matched = set()
            try:
                if budget:
                    budget.expression()
                incomplete = False
                for page in range(1, SEARCH_MAX_PAGES + 1):
                    strategy = "relevance" if page == 1 else "recent_updated"
                    receipt.setdefault("retrievalStrategies", []).append(strategy)
                    raw = _request(
                        client,
                        "https://api.github.com/search/issues",
                        params={
                            "q": expression,
                            **({"sort": "updated", "order": "desc"} if page > 1 else {}),
                            "per_page": PR_PAGE_SIZE,
                            "page": 1,
                        },
                        headers=headers,
                        deadline=deadline,
                        budget=budget,
                        progress=progress,
                    )
                    data = json.loads(raw)
                    items, total = data["items"], data["total_count"]
                    if type(total) is not int or total < 0 or not isinstance(items, list):
                        raise ValueError("Invalid GitHub search response")
                    receipt["pageFetched"] += 1
                    receipt["upstreamTotal"] = receipt["total"] = total
                    incomplete |= data.get("incomplete_results") is not False
                    for item in items[:PR_PAGE_SIZE]:
                        if progress:
                            progress()
                        receipt["fetched"] += 1
                        try:
                            row = _pr_row(item, repository, spec.terms, start, end, receipt=receipt)
                        except PR_ROW_ERRORS:
                            receipt["identityRejected"] += 1
                            continue
                        if row:
                            matched.add(row["workId"])
                            if row["workId"] in candidates:
                                receipt["deduplicated"] += 1
                            else:
                                candidates[row["workId"]] = row
                                origins[row["workId"]] = receipt
                    receipt["returned"] = len(matched)
                    _finish_search_receipt(
                        receipt,
                        sum(origin is receipt for origin in origins.values()),
                        incomplete=incomplete,
                    )
                    if len(items) < PR_PAGE_SIZE or page * PR_PAGE_SIZE >= total:
                        break
                    if page < SEARCH_MAX_PAGES:
                        yield True
            except SOURCE_ERRORS as error:
                _search_failure(receipt, error)
                if budget and receipt.get("reasonCode") == "github_rate_limited":
                    budget.blocked_reason = "github_rate_limited"
                if (
                    isinstance(error, httpx.HTTPStatusError)
                    and error.response.status_code == 422
                    and fallback_for is None
                ):
                    core = github_core_term(spec.terms)
                    shorter = compile_github_queries(repository, [core], start, end)[0]
                    if len(shorter) >= len(expression):
                        core = core.split()[0]
                        shorter = compile_github_queries(repository, [core], start, end)[0]
                    if len(shorter) < len(expression):
                        fallback = EngineeringQuery(
                            id=spec.id, conceptIds=spec.conceptIds, terms=[core]
                        )
                        retry = _search_receipt(
                            receipt["queryId"] + "-core", "engineering", shorter, start, end
                        )
                        retry["fallbackFor"] = receipt["queryId"]
                        receipt["fallbackQueryId"] = retry["queryId"]
                        queries.append(retry)
                        yield from fetch_pages(fallback, retry, shorter, receipt)
                if not receipt["pageFetched"]:
                    return
                incomplete = True

        pages = fetch_pages()
        if deferred_pages is None:
            for _ in pages:
                pass
        elif priority:
            # Let both repositories and academic tracks receive their first
            # precision queries before spending the shared budget on variants.
            def resume(pages=pages):
                for _ in pages:
                    pass
                return result()

            deferred_pages.append((receipt, resume))
        elif next(pages, False):
            receipt["continuation"] = True

            def resume(pages=pages):
                next(pages, None)
                return result()

            deferred_pages.append((receipt, resume))

    def result():
        totals = [row["total"] for row in queries if row["pageFetched"]]
        limited = False
        rate_limited = budget.blocked_reason == "github_rate_limited" or any(
            row["reasonCode"] == "github_rate_limited" for row in queries
        )

        terms = [term for spec in specs for term in spec.terms]
        rows = _prefer_title(
            list(candidates.values()), terms, "eventAt", PR_LIMIT, query_plan=query_plan
        )
        selected_ids = {row["workId"] for row in rows}
        for receipt in queries:
            if receipt["pageFetched"]:
                _finish_search_receipt(
                    receipt,
                    sum(
                        origin is receipt and key in selected_ids for key, origin in origins.items()
                    ),
                    incomplete=receipt["limited"] and receipt["reasonCode"] == "page_limit",
                )
            limited |= receipt["limited"]
        limited |= len(candidates) > PR_LIMIT
        status = (
            ("limited" if limited else "complete")
            if totals
            else "limited"
            if rate_limited
            else (
                "budget_exhausted"
                if queries and all(row["status"] == "budget_exhausted" for row in queries)
                else "unavailable"
            )
        )
        note = (
            "GitHub 搜索触发率限，已停止同一额度池的后续请求，本次覆盖受限。"
            if rate_limited
            else f"在固定请求额度内组合相关性优先与近期更新检索，每仓最多保留 {PR_LIMIT} 条。"
            "更新时间可能来自元数据修改。" + ("部分检索失败或超过采样上限。" if limited else "")
            if totals
            else "GitHub 来源暂时不可用。"
        )
        return rows, {
            "source": "GitHub",
            "repository": repository,
            "status": status,
            "returned": len(rows),
            **({"total": totals[0]} if len(terms) == 1 and totals else {}),
            "note": note,
            "queries": queries,
        }

    return result()


def _synthesis_sources(coverage, papers, pull_requests, preferred_ids=()):
    terms = coverage["searchTerms"]
    sources = []
    groups = [(papers, "publishedAt")]
    groups.extend(
        ([row for row in pull_requests if row["repository"] == repository], "eventAt")
        for repository in REPOSITORIES
    )
    for rows, date_key in groups:
        ranked = sorted(
            rows,
            key=lambda row: (
                row["id"] in preferred_ids,
                _matches(row["title"], terms),
                row[date_key],
            ),
            reverse=True,
        )
        sources.extend(ranked[:SYNTHESIS_LIMIT] if date_key == "publishedAt" else ranked)
    return sources


def _evidence_excerpts(sources):
    return [
        {key: row[key] for key in ("id", "title", "evidenceLevel")}
        | {
            "date": row.get("eventAt", row.get("publishedAt")),
            "summary": row["summary"] if "repository" in row else _excerpt(row["summary"], 1050),
        }
        | (
            {"state": row["state"], "event": row["event"], "repository": row["repository"]}
            if "state" in row
            else {}
        )
        for row in sources
    ]


def _normalize_batch(result, sources, required_ids):
    expected = {source["id"] for source in sources if source.get("repository")}
    decisions = result["prDecisions"]
    received = [row["sourceId"] for row in decisions]
    if len(received) != len(set(received)) or set(received) != expected:
        raise CitationError("Every supplied PR must receive exactly one relevance decision")
    direct = {row["sourceId"] for row in decisions if row["relevance"] == "direct"}
    if not set(required_ids) <= direct:
        raise CitationError("Revision must retain every previously direct PR")
    progress = []
    local_repairs = []
    by_id = {source["id"]: source for source in _evidence_excerpts(sources)}
    fallback = {
        "problem": "本次摘录中的问题参数尚待核查，具体情况以原始PR说明为准。",
        "optimization": "本次摘录中的实现参数尚待核查，具体机制以原始PR说明为准。",
        "effects_and_limits": "本摘要省略了未能同口径核对的量化表述。实际测试、数据及适用条件见原 PR。",
    }
    for row in decisions:
        if row["relevance"] == "direct":
            for field in PROSE_FIELDS:
                if not row.get(field):
                    row[field] = fallback[field]
                    local_repairs.append(
                        {
                            "stage": "synthesizing",
                            "code": "pr_field_unavailable",
                            "sourceId": row["sourceId"],
                            "field": field,
                        }
                    )
            for field in unsupported_numeric_fields(row, by_id[row["sourceId"]]):
                row[field] = fallback[field]
                local_repairs.append(
                    {
                        "stage": "synthesizing",
                        "code": "numeric_claim_unbound",
                        "sourceId": row["sourceId"],
                        "field": field,
                    }
                )
            progress.append({key: row[key] for key in ("sourceId", *PROSE_FIELDS)})
    result["prProgress"] = progress
    result["prDecisions"] = [
        {key: row[key] for key in ("sourceId", "relevance", "reason")} for row in decisions
    ]
    validate_citations(result, _evidence_excerpts(sources))
    result["_localRepairs"] = local_repairs
    return result


def _write_batch(
    query, coverage, sources, model, deadline, previous=None, issues=None, *, include_gaps=True
):
    allowed = sorted(source["id"] for source in sources)
    payload = {
        "query": query,
        "coverage": coverage,
        "evidence": _evidence_excerpts(sources),
        "allowedSourceIds": allowed,
        "expectedPRIds": [source["id"] for source in sources if source.get("repository")],
        "includeGaps": include_gaps,
    }
    required_ids = [
        row["sourceId"]
        for row in (previous or {}).get("prDecisions", [])
        if row["relevance"] == "direct"
        and row["sourceId"] in payload["expectedPRIds"]
        and not any(
            issue.get("relevanceObjection") and row["sourceId"] in issue["sourceIds"]
            for issue in issues or []
        )
    ]
    payload["requiredDirectIds"] = required_ids
    if previous is not None:
        previous_draft = {
            key: previous[key]
            for key in ("abstract", "researchQuestions", "sections", "taxonomy", "gaps")
        }
        previous_draft["prProgress"] = [
            {key: row[key] for key in ("sourceId", *PROSE_FIELDS)}
            for row in previous.get("prProgress", [])
            if row["sourceId"] in payload["expectedPRIds"]
        ]
        previous_draft["prDecisions"] = [
            row
            for row in previous.get("prDecisions", [])
            if row["sourceId"] in payload["expectedPRIds"]
        ]
        if not include_gaps:
            previous_draft["gaps"] = []
        for group in ("sections", "gaps"):
            previous_draft[group] = [
                {key: value for key, value in row.items() if key not in {"id", "status"}}
                for row in previous[group]
            ]
        payload.update(previousDraft=previous_draft, issues=issues)
    budget = deadline.budget(
        "topic-query-revision" if previous is not None else "topic-query-report",
        35 if payload["expectedPRIds"] else 65,
        90000,
    )
    prior_calls = len(getattr(getattr(model, "trace", None), "records", []))
    result = run_structured(
        "research",
        SYNTHESIS_PROMPT + (REVISION_PROMPT if previous is not None else ""),
        untrusted_source(
            json.dumps(payload, ensure_ascii=False),
            "topic-evidence",
        ),
        Synthesis,
        budget,
        client=model,
        max_retries=1,
    ).model_dump()
    try:
        _normalize_batch(result, sources, required_ids)
    except CitationError:
        used_calls = len(getattr(getattr(model, "trace", None), "records", [])) - prior_calls
        if used_calls >= 2 or budget.remaining_seconds < 5 or deadline.remaining < 5:
            raise
        payload["citationCorrection"] = (
            "上一稿未满足完整的PR判定或证据约束。每个expectedPRIds恰好返回一项prDecisions，"
            "requiredDirectIds必须保留direct，所有direct写齐三段；引用逐字使用实际来源ID。"
            "性能数字只可来自对应PR的实际说明。无法支持的Research Gap应删除。"
        )
        result = run_structured(
            "research",
            SYNTHESIS_PROMPT + (REVISION_PROMPT if previous is not None else ""),
            untrusted_source(json.dumps(payload, ensure_ascii=False), "topic-evidence"),
            Synthesis,
            budget,
            client=model,
            max_retries=0,
        ).model_dump()
        _normalize_batch(result, sources, required_ids)
    if not include_gaps:
        result["gaps"] = []
    used_ids = set()
    for group in ("sections", "taxonomy", "gaps"):
        for row in result[group]:
            used_ids.update(row["sourceIds"])
    for row in result.get("prProgress", []):
        used_ids.add(row["sourceId"])

    for index, section in enumerate(result["sections"], 1):
        section["id"] = f"finding-{index}"
    for index, gap in enumerate(result["gaps"], 1):
        gap.update(id=f"gap-{index}", status="待验证假设")
    result["references"] = [
        {
            **{key: source[key] for key in ("id", "title", "url", "evidenceLevel")},
            "kind": "pr" if "workId" in source else "paper",
            "year": (source.get("createdAt") or source["publishedAt"])[:4],
            **({"workId": source["workId"]} if "workId" in source else {}),
        }
        for source in sources
        if source["id"] in used_ids
    ]
    return result


class PRBatchFailure(HarnessError):
    def __init__(self, decisions, receipts, diagnostics):
        super().__init__("PR batches did not produce a complete reviewable report")
        self.decisions, self.receipts, self.diagnostics = decisions, receipts, diagnostics


def _group_superseded_prs(draft, sources):
    """Use explicit same-repository successor links to count a change once."""
    direct = {row["sourceId"]: row for row in draft["prDecisions"] if row["relevance"] == "direct"}
    by_number = {
        (source["repository"], source["number"]): source
        for source in sources
        if source["id"] in direct and type(source.get("number")) is int
    }
    replaced = set()
    for (repository, number), source in by_number.items():
        for older_number in re.findall(
            r"\bsupersedes\s+(?:PR\s+)?#(\d+)\b", source["title"], flags=re.I
        ):
            target = by_number.get((repository, int(older_number)))
            if target and target["number"] < number:
                replaced.add(target["id"])
                direct[target["id"]].update(
                    relevance="related",
                    reason=f"同仓 #{number} 在标题中明确声明承接该 PR，合并到后续变更说明。",
                )
    draft["prProgress"] = [row for row in draft["prProgress"] if row["sourceId"] not in replaced]


def _synthesize(
    query, coverage, sources, model, deadline, previous=None, issues=None, *, progress=None
):
    papers = [source for source in sources if not source.get("repository")]
    prs = [source for source in sources if source.get("repository")]
    batches = [
        prs[offset : offset + PR_BATCH_SIZE] for offset in range(0, len(prs), PR_BATCH_SIZE)
    ] or [[]]
    prior_decisions = {row["sourceId"]: row for row in (previous or {}).get("prDecisions", [])}
    reclassified = {
        source_id
        for issue in issues or []
        if issue.get("relevanceObjection")
        for source_id in issue["sourceIds"]
    }
    merged = Synthesis().model_dump()
    merged["references"] = []
    receipts, diagnostics = [], []
    for batch in batches:
        if progress:
            progress()
        deadline.check()
        expected = [source["id"] for source in batch]
        try:
            result = _write_batch(
                query,
                coverage,
                [*papers, *batch],
                model,
                deadline,
                previous,
                issues,
                include_gaps=not merged["gaps"],
            )
            for field in ("prProgress", "prDecisions", "gaps"):
                merged[field].extend(result[field])
            diagnostics.extend(result.pop("_localRepairs", []))
            merged["references"].extend(result["references"])
            receipts.append({"sourceIds": expected, "status": "complete"})
        except MODEL_ERRORS as error:
            diagnostics.append(
                failure_diagnostic(error, "revising" if previous else "synthesizing")
            )
            receipts.append({"sourceIds": expected, "status": "pending"})
            for source_id in expected:
                prior = prior_decisions.get(source_id)
                merged["prDecisions"].append(
                    prior
                    if prior and prior["relevance"] == "direct" and source_id not in reclassified
                    else {
                        "sourceId": source_id,
                        "relevance": "pending",
                        "reason": "本批模型处理未完成，相关性仍待筛选。",
                    }
                )
    completed = {row["sourceId"] for row in merged["prProgress"]}
    direct = {row["sourceId"] for row in merged["prDecisions"] if row["relevance"] == "direct"}
    if not direct <= completed or not any(row["status"] == "complete" for row in receipts):
        raise PRBatchFailure(merged["prDecisions"], receipts, diagnostics)
    _group_superseded_prs(merged, prs)
    merged["references"] = list({row["id"]: row for row in merged["references"]}.values())
    # Only the first successful batch supplies scoped research questions.
    merged["gaps"] = merged["gaps"][:3]
    for index, gap in enumerate(merged["gaps"], 1):
        gap["id"] = f"gap-{index}"
    merged["_batchReceipts"] = receipts
    merged["_batchDiagnostics"] = diagnostics
    return merged


def _supplement_terms(queries, searched_terms, *, broaden=False):
    seen = {term.casefold() for term in searched_terms}
    terms = []
    for query in queries:
        phrase = _phrase(query)
        if (
            2 <= len(phrase) <= 100
            and phrase.isascii()
            and 1 <= len(phrase.split()) <= 5
            and phrase.casefold() not in seen
        ):
            terms.append(phrase)
            seen.add(phrase.casefold())
    if broaden and not any(len(term.split()) <= 3 for term in terms):
        return []
    return terms[:2]


class _ResearchWorkflow:
    def __init__(
        self,
        query,
        model,
        client,
        *,
        start,
        end,
        repositories,
        token,
        deadline,
        progress,
        original_query=None,
    ):
        self.query = query
        self.model = model
        self.client = client
        self.start, self.end = start, end
        self.repositories, self.token = repositories, token
        self.deadline, self.progress = deadline, progress
        if model is not None:
            self.model = CountedModel(model, deadline, self._checkpoint)
        self.original_query = query if original_query is None else original_query
        self.plan = None
        self.retrieval_budget = RetrievalBudget(max_expressions=16, max_http=20)
        self.academic_budget = RetrievalBudget(
            max_expressions=4, max_http=8, parent=self.retrieval_budget
        )
        self.recovery_budget = RetrievalBudget(
            max_expressions=4, max_http=4, parent=self.retrieval_budget
        )
        self.engineering_budget = RetrievalBudget(
            max_expressions=12, max_http=12, parent=self.retrieval_budget
        )
        self.papers, self.pull_requests = [], []
        self.coverage = {
            "startDate": start.date().isoformat(),
            "endDate": end.date().isoformat(),
            "searchTerms": [],
            "sources": [],
        }
        self.rounds = []
        self.checks = []
        self.evidence = []
        self.revision_used = False
        self.issues = []
        self.gap_assessments = []
        self.stop_reason = "completed"
        self.review_status = "unavailable"
        self.publication_check = None
        self.diagnostics = []
        self.repair_history = []
        self.current_diagnostics = []
        self.pr_revision = 0
        self.stage = "searching"
        self.pr_decisions = []
        self.pr_batches = []
        self.pr_assessments = []
        self.last_reviewed = None
        self.evidence_readings = []
        self.research_review = None
        self.research_synthesis = {
            "status": "insufficient_evidence",
            "revisionUsed": False,
            "checks": [],
        }
        self.latest_synthesis = None
        self.completed_stages = []

    def _save_stage(self, stage, published):
        """Keep the last valid material before any later checkpoint can fail."""
        self.latest_synthesis = deepcopy(published)
        self.completed_stages.append(stage)

    def _interrupted(self, reason):
        self.stop_reason = reason
        self.research_synthesis.update(status="budget_exhausted", unfinishedStage=self.stage)
        self.research_review = {
            "status": "unavailable",
            "approved": False,
            "issues": [
                {
                    "kind": "missing_evidence",
                    "claim": "未完成步骤：" + self.stage,
                    "reason": "时间或模型预算已耗尽，保留此前有效阶段产物。",
                    "sourceIds": [],
                }
            ],
        }
        self.research_synthesis["review"] = deepcopy(self.research_review)
        return deepcopy(self.latest_synthesis)

    def _notify(self, stage):
        self.stage = stage
        if self.progress:
            self.progress(stage)

    def _checkpoint(self):
        self.deadline.check()
        if self.progress:
            self.progress(self.stage)
        if self.model is not None and self.model.blocked:
            raise ModelAttemptLimit("Topic model attempt limit reached")

    def _retain_search(self, rows, source):
        """Save each completed search before checking cancellation/deadline again."""
        paper = source["source"] == "arXiv"
        pool = self.papers if paper else self.pull_requests
        candidates = list({row["id"]: row for row in [*rows, *pool]}.values())
        if paper:
            self.papers = _rank_papers(
                candidates, self.plan or build_query_plan(self.original_query)
            )
            kept = {row["id"] for row in self.papers}
        else:
            self.pull_requests = [
                row
                for repo in self.repositories
                for row in _prefer_title(
                    [row for row in candidates if row["repository"] == repo],
                    self.coverage["searchTerms"],
                    "eventAt",
                    PR_LIMIT,
                    query_plan=self.plan,
                )
            ]
            kept = {row["id"] for row in self.pull_requests}
        if any(row["id"] not in kept for row in candidates):
            source["status"] = "limited"
            for receipt in source.get("queries", []):
                if receipt["status"] == "complete":
                    receipt.update(status="limited", limited=True, reasonCode="result_limit")

        def key(row):
            return row["source"], row.get("repository"), row.get("track")

        previous = {key(row): row for row in self.coverage["sources"]}
        old = previous.get(key(source))
        combined = {**source}
        if old:
            combined.pop("total", None)
            prior = old.get("queries", [])
            combined["queries"] = [
                *prior,
                *(row for row in source.get("queries", []) if not any(row is old for old in prior)),
            ]
            combined["note"] = old["note"] + " 补查记录见各次查询回执。"
            if old["status"] != source["status"] or old["status"] == "limited":
                combined["status"] = "limited"
        previous[key(source)] = combined
        for row in previous.values():
            row["returned"] = (
                sum(paper.get("track") == row.get("track") for paper in self.papers)
                if row["source"] == "arXiv"
                else sum(pr["repository"] == row["repository"] for pr in self.pull_requests)
            )
        self.coverage["sources"] = list(previous.values())

    def _collect(
        self,
        terms,
        reason=None,
        *,
        paper_specs=None,
        engineering_specs=None,
        track="recent",
        start=None,
        end=None,
        deferred_pages=None,
    ):
        self._checkpoint()
        start, end = start or self.start, end or self.end
        if paper_specs is None:
            paper_specs = [
                PaperQuery(
                    id=f"supplement-{len(self.rounds) + 1}", conceptIds=["c1"], groups=[terms]
                )
            ]
        if engineering_specs is None:
            engineering_specs = [
                EngineeringQuery(
                    id=f"supplement-pr-{len(self.rounds) + 1}-{i}", conceptIds=["c1"], terms=[term]
                )
                for i, term in enumerate(terms, 1)
            ]
        prior_ids = {row["id"] for row in [*self.papers, *self.pull_requests]}
        self.coverage["searchTerms"] = list(dict.fromkeys([*self.coverage["searchTerms"], *terms]))
        received = []
        for spec in paper_specs:
            self._checkpoint()
            rows, source_coverage = _search_papers(
                self.client,
                spec,
                start,
                end,
                self.deadline,
                budget=self.recovery_budget if reason is not None else self.academic_budget,
                progress=self._checkpoint,
                track=track,
                query_plan=self.plan,
                deferred_pages=deferred_pages,
            )
            self._retain_search(rows, source_coverage)
            received.append(source_coverage)
        if engineering_specs:
            repositories = sorted(
                self.repositories,
                key=lambda repo: not (
                    "ascend" in repo and re.search(r"ascend|昇腾|acl\s*graph", self.query, re.I)
                ),
            )
            for repo in repositories:
                self._checkpoint()
                rows, source_coverage = _search_prs(
                    self.client,
                    repo,
                    engineering_specs,
                    self.start,
                    self.end,
                    self.token,
                    self.deadline,
                    budget=self.engineering_budget,
                    progress=self._checkpoint,
                    query_plan=self.plan,
                    deferred_pages=deferred_pages,
                )
                self._retain_search(rows, source_coverage)
                received.append(source_coverage)
        added = sorted({row["id"] for row in [*self.papers, *self.pull_requests]} - prior_ids)
        if reason is not None:
            self.rounds.append(
                {
                    "round": len(self.rounds) + 1,
                    "reason": reason,
                    "addedSourceIds": added,
                    "queries": [
                        {
                            "source": row["source"],
                            **({"repository": row["repository"]} if "repository" in row else {}),
                            **attempt,
                        }
                        for row in received
                        for attempt in row.get("queries", [])
                    ],
                }
            )
        return added

    def _initial_search(self):
        self.plan = ensure_mechanism_recall(
            build_query_plan(
                self.original_query,
                self.model,
                self.deadline,
                requires_papers=True,
                progress=self.progress,
            )
        )
        terms = list(
            dict.fromkeys(term for concept in self.plan.concepts for term in concept.terms)
        )
        # Sample every initial source/track before spending requests on page two.
        deferred_pages = []
        self._collect(
            terms,
            paper_specs=self.plan.recentPaperQueries,
            engineering_specs=self.plan.engineeringQueries,
            deferred_pages=deferred_pages,
        )
        self._collect(
            terms,
            paper_specs=self.plan.backgroundPaperQueries,
            engineering_specs=[],
            track="background",
            start=datetime(1991, 1, 1, tzinfo=timezone.utc),
            end=self.start - timedelta(seconds=1),
            deferred_pages=deferred_pages,
        )
        # Paper policy is independent of PR hits and of model availability.
        if self.plan.requiresPapers and not self.papers:
            for index, spec in enumerate(build_zero_paper_fallback_queries(self.plan)):
                self._checkpoint()
                self._notify(f"supplementing_{len(self.rounds) + 1}")
                background = index == 1
                self._collect(
                    [term for group in spec.groups for term in group],
                    "零相关论文强制补查：拓宽机制同义词，保留推理系统领域锚点。",
                    paper_specs=[spec],
                    engineering_specs=[],
                    track="background" if background else "recent",
                    start=datetime(1991, 1, 1, tzinfo=timezone.utc) if background else self.start,
                    end=self.start - timedelta(seconds=1) if background else self.end,
                )
                if self.papers:
                    break
        # Recover zero-paper topics before optional second pages/word variants.
        # Within engineering, target-repository variants precede broad pages.
        for _, resume in sorted(
            deferred_pages,
            key=lambda row: (
                not (
                    "ascend" in row[0].get("repository", "")
                    and re.search(r"ascend|昇腾|acl\s*graph", self.query, re.I)
                ),
                row[0].get("continuation", False),
                row[0].get("queryPriority", 0),
                -row[0]["selected"],
            ),
        ):
            self._checkpoint()
            rows, source = resume()
            self._retain_search(rows, source)
        # A dated background hit must not make a PD/other mechanism question
        # look covered. These bounded searches also work without a model client.
        missing = assess_evidence(self.papers, self.pull_requests, query_plan=self.plan)
        if self.papers and missing:
            for spec in build_coverage_queries(self.plan, missing):
                if len(self.rounds) >= MAX_SUPPLEMENT_ROUNDS:
                    break
                if (
                    self.retrieval_budget.expressions >= self.retrieval_budget.max_expressions
                    or self.retrieval_budget.http >= self.retrieval_budget.max_http
                ):
                    break
                self._notify(f"supplementing_{len(self.rounds) + 1}")
                self._collect(
                    [term for group in spec.groups for term in group],
                    "；".join(missing),
                    paper_specs=[spec],
                    engineering_specs=[],
                )
                missing = assess_evidence(self.papers, self.pull_requests, query_plan=self.plan)
                if not missing:
                    break
            if missing and len(self.rounds) >= MAX_SUPPLEMENT_ROUNDS:
                self.stop_reason = "supplement_limit"

    def _supplement(self, reasons, proposed=None):
        self._checkpoint()
        if (
            self.retrieval_budget.expressions >= self.retrieval_budget.max_expressions
            or self.retrieval_budget.http >= self.retrieval_budget.max_http
        ):
            return False
        if len(self.rounds) >= MAX_SUPPLEMENT_ROUNDS:
            self.stop_reason = "supplement_limit"
            return False
        try:
            broaden = not self.papers and not self.pull_requests
            terms = _supplement_terms(proposed or [], self.coverage["searchTerms"], broaden=broaden)
            if not terms:
                queries = plan_supplement(
                    self.query,
                    self.coverage,
                    reasons,
                    self.coverage["searchTerms"],
                    self.model,
                    self.deadline,
                )
                terms = _supplement_terms(queries, self.coverage["searchTerms"], broaden=broaden)
            if not terms:
                self.stop_reason = "no_new_queries"
                return False
            self._notify(f"supplementing_{len(self.rounds) + 1}")
            self._collect(terms[:2], "；".join(reasons))
            return True
        except MODEL_ERRORS:
            self.stop_reason = "deadline" if not self.deadline.remaining else "model_unavailable"
            return False

    def _review(self, candidate):
        self._notify("reviewing")
        try:
            result = review_candidate(
                self.query,
                candidate,
                self.coverage,
                _evidence_excerpts(self.evidence),
                self.model,
                self.deadline,
                progress=self._checkpoint,
            )
        except MODEL_ERRORS as error:
            self.diagnostics.extend(
                getattr(error, "diagnostics", None) or [failure_diagnostic(error, "reviewing")]
            )
            raise
        self.diagnostics.extend(result.pop("_diagnostics", []))
        self.issues = result["issues"]
        self.gap_assessments = result["gapAssessments"]
        self.pr_assessments = result.get("prAssessments", [])
        supported = {
            row["sourceId"]
            for row in self.pr_assessments
            if row["verdict"] == "supported" and row["relevanceSupported"]
        }
        self._set_pr_diagnostics(
            [row for row in self.current_diagnostics if row.get("sourceId") not in supported]
        )
        self.checks.append(
            {
                "pass": len(self.checks) + 1,
                "approved": result["approved"],
                "issues": self.issues,
                "gapAssessments": self.gap_assessments,
                "prAssessments": self.pr_assessments,
                "reviewedGapCount": len(self.gap_assessments),
                "evidenceIds": result.pop("_evidenceIds", [row["id"] for row in self.evidence]),
                "citationCheck": citation_receipt(candidate),
                "formatAttempts": result.pop("_formatAttempts", 1),
                "reviewBatches": result.pop("_reviewBatches", []),
            }
        )
        self.last_reviewed = candidate, result, list(self.evidence)
        return result

    def _publish_supported(self, candidate, review, evidence=None):
        published = deepcopy(candidate)
        signed = {
            row["sourceId"]
            for row in review.get("prAssessments", [])
            if row["verdict"] == "supported" and row["relevanceSupported"]
        }
        published["prProgress"] = [
            row for row in candidate.get("prProgress", []) if row["sourceId"] in signed
        ]
        accepted_gaps = {
            row["gapId"] for row in review["gapAssessments"] if row["verdict"] == "supported"
        }
        published["gaps"] = [row for row in candidate["gaps"] if row["id"] in accepted_gaps]
        if not review["approved"]:
            published.update(abstract="", researchQuestions=[], sections=[], taxonomy=[])
        if candidate.get("prDecisions"):
            ledger = {row["sourceId"]: deepcopy(row) for row in candidate["prDecisions"]}
            for assessment in review.get("prAssessments", []):
                if assessment["relevanceSupported"] is False:
                    ledger[assessment["sourceId"]] = {
                        "sourceId": assessment["sourceId"],
                        "relevance": "pending",
                        "reason": "相关性判定仍待核查 " + assessment["reason"],
                    }
            for source in self.pull_requests:
                ledger.setdefault(
                    source["id"],
                    {
                        "sourceId": source["id"],
                        "relevance": "pending",
                        "reason": "新增补查材料尚未完成逐项审查。",
                    },
                )
            published["prDecisions"] = list(ledger.values())
            self.pr_decisions = published["prDecisions"]
        direct = {
            row["sourceId"]
            for row in published.get("prDecisions", [])
            if row["relevance"] == "direct"
        }
        published["pendingPRIds"] = sorted(direct - signed)
        if not review["approved"] and not any(
            published.get(field) for field in ("prProgress", "gaps", "sections", "taxonomy")
        ):
            self.review_status = "needs_review"
            self.stop_reason = "review_rejected"
            return None
        bindings = {source["id"]: source for source in self.evidence}
        bindings.update({source["id"]: source for source in evidence or []})
        validate_citations(published, _evidence_excerpts(list(bindings.values())))
        self.publication_check = citation_receipt(published)
        published["references"] = [
            row
            for row in published.get("references", [])
            if row["id"] in self.publication_check["sourceIds"]
        ]
        processing_pending = any(row["relevance"] == "pending" for row in self.pr_decisions)
        self.review_status = (
            "approved"
            if review["approved"] and not processing_pending and not published["pendingPRIds"]
            else "needs_review"
        )
        if self.review_status != "approved":
            self.stop_reason = "partial_review" if not review["approved"] else "partial_coverage"
        return published

    def _set_pr_diagnostics(self, rows):
        """Current findings are a revision snapshot; repair events are append-only."""

        def key(row):
            return row.get("sourceId"), row.get("field"), row["code"]

        repairs = [
            row for row in rows if row["code"] in {"numeric_claim_unbound", "pr_field_unavailable"}
        ]
        current = {key(row): {**row, "revision": self.pr_revision} for row in repairs}
        for row in self.current_diagnostics:
            if key(row) not in current:
                self.repair_history.append({**row, "revision": self.pr_revision, "resolved": True})
        for row in current.values():
            event = {**row, "resolved": False}
            if event not in self.repair_history:
                self.repair_history.append(event)
        self.current_diagnostics = list(current.values())

    def _draft(self, previous=None, issues=None):
        self._checkpoint()
        self.pr_revision += 1
        try:
            candidate = _synthesize(
                self.query,
                self.coverage,
                self.evidence,
                self.model,
                self.deadline,
                previous=previous,
                issues=issues,
                progress=self._checkpoint,
            )
        except PRBatchFailure as error:
            self.pr_decisions = error.decisions
            self.pr_batches.extend(error.receipts)
            self._set_pr_diagnostics(error.diagnostics)
            self.diagnostics.extend(row for row in error.diagnostics if not row.get("field"))
            raise
        self.pr_decisions = candidate.get("prDecisions", [])
        self.pr_batches.extend(candidate.pop("_batchReceipts", []))
        diagnostics = candidate.pop("_batchDiagnostics", [])
        self._set_pr_diagnostics(diagnostics)
        self.diagnostics.extend(row for row in diagnostics if not row.get("field"))
        return candidate

    def _run_pr(self):
        self._initial_search()
        if not self.deadline.remaining:
            self.stop_reason = "deadline"
            return None
        if self.model is None:
            if self.stop_reason == "completed":
                self.stop_reason = "model_unavailable"
            return None
        missing = assess_evidence(
            self.papers, self.pull_requests, requires_papers=True, query_plan=self.plan
        )
        while missing and len(self.rounds) < MAX_SUPPLEMENT_ROUNDS:
            if not self._supplement(missing):
                break
            self._checkpoint()
            missing = assess_evidence(
                self.papers, self.pull_requests, requires_papers=True, query_plan=self.plan
            )
        if missing and len(self.rounds) >= MAX_SUPPLEMENT_ROUNDS:
            self.stop_reason = "supplement_limit"
        if not self.papers and not self.pull_requests:
            self.review_status = "insufficient_evidence"
            self.stop_reason = (
                "deadline" if not self.deadline.remaining else "insufficient_evidence"
            )
            return None
        self.evidence = _synthesis_sources(self.coverage, self.papers, self.pull_requests)
        self._notify("synthesizing")
        try:
            candidate = self._draft()
        except CitationError as error:
            self.diagnostics.append(failure_diagnostic(error, "synthesizing"))
            self.review_status = "needs_review"
            self.stop_reason = "citation_error"
            self.issues = [
                {
                    "kind": "citation_error",
                    "claim": "模型稿中的证据绑定",
                    "reason": "程序检测到未提供的、重复的或缺少的来源引用。",
                    "sourceIds": [],
                }
            ]
            return None
        except MODEL_ERRORS as error:
            self.diagnostics.append(failure_diagnostic(error, "synthesizing"))
            self.stop_reason = "deadline" if not self.deadline.remaining else "model_unavailable"
            if isinstance(error, PRBatchFailure) and any(
                item["code"] == "citation_error" for item in error.diagnostics
            ):
                self.review_status = "needs_review"
                self.stop_reason = "citation_error"
            return None
        try:
            result = self._review(candidate)
            if not result["approved"]:
                evidence_requests = [
                    issue["reason"]
                    for issue in result["issues"]
                    if issue["kind"] == "missing_evidence"
                ]
                if evidence_requests:
                    self._supplement(evidence_requests, result["supplementQueries"])
                self.deadline.check()
                self.evidence = _synthesis_sources(
                    self.coverage,
                    self.papers,
                    self.pull_requests,
                    self.rounds[-1]["addedSourceIds"] if self.rounds else (),
                )
                self.revision_used = True
                self._notify("revising")
                revision_issues = list(result["issues"])
                revision_issues.extend(
                    {
                        "kind": "scope_mismatch",
                        "claim": row["sourceId"],
                        "reason": row["reason"],
                        "sourceIds": [row["sourceId"]],
                        "relevanceObjection": True,
                    }
                    for row in result.get("prAssessments", [])
                    if row["relevanceSupported"] is False
                )
                candidate = self._draft(previous=candidate, issues=revision_issues)
                result = self._review(candidate)
            published = self._publish_supported(candidate, result)
            if missing and len(self.rounds) >= MAX_SUPPLEMENT_ROUNDS:
                self.stop_reason = "supplement_limit"
            return published
        except MODEL_ERRORS as error:
            if self.stage == "revising":
                self.diagnostics.append(failure_diagnostic(error, "revising"))
            self.review_status = "needs_review" if self.checks else "unavailable"
            self.stop_reason = "deadline" if not self.deadline.remaining else "review_unavailable"
            if self.last_reviewed is not None:
                return self._publish_supported(*self.last_reviewed)
            return None

    def _read_evidence(self):
        return read_evidence(
            self.papers,
            self.pull_requests,
            self.plan.model_dump(),
            self.model,
            self.deadline,
            pr_decisions=self.pr_decisions,
            progress=self._checkpoint,
            client=self.client,
        )

    def run(self):
        published = self._run_pr()
        pr_gaps = deepcopy((published or {}).get("gaps", []))
        # PR receipts remain independent of research prose and its review.
        self.pr_review = deepcopy(self._pr_review_receipt())
        self._save_stage("pr_analysis", published)
        if self.model is None or not (self.papers or self.pull_requests):
            return published
        if self.model.blocked or not self.deadline.remaining:
            return self._interrupted(
                self.model.stop_reason
                or ("deadline" if not self.deadline.remaining else "budget_exhausted")
            )
        plan = self.plan.model_dump()
        self._notify("reading_evidence")
        self.evidence_readings = self._read_evidence()
        self._save_stage("evidence_reading", published)
        if self.model.blocked or not self.deadline.remaining:
            return self._interrupted(self.model.stop_reason or "deadline")
        read = [row for row in self.evidence_readings if row["readStatus"] == "read"]
        if not read:
            self.research_synthesis["status"] = "unavailable"
            self.stop_reason = "synthesis_skipped_no_verified_evidence"
            self.research_synthesis["reasonCodes"] = ["synthesis_skipped_no_verified_evidence"]
            if any(
                row.get("reasonCode") in BINDING_FAILURE_CODES for row in self.evidence_readings
            ):
                self.research_synthesis["reasonCodes"].append("evidence_binding_failed")
            return self._fallback_research(plan, published)
        if not any(row["relevance"] == "direct" for row in read):
            self.research_synthesis["reasonCodes"] = ["no_direct_evidence"]
        prior_body = None
        for attempt in range(2):
            if attempt:
                if self.model.blocked or self.deadline.remaining < 5:
                    self._interrupted(self.model.stop_reason or "deadline")
                    break
                if len(self.model.attempts) + 2 > self.model.max_attempts:
                    self._interrupted("model_call_limit")
                    break
                self.research_synthesis["revisionUsed"] = True
            try:
                self._notify("revising_research" if attempt else "synthesizing_research")
                body = synthesize_research(
                    plan,
                    self.evidence_readings,
                    self.papers,
                    self.pull_requests,
                    {
                        "prProgress": (published or {}).get("prProgress", []),
                        "prReview": self.pr_review,
                    },
                    self.model,
                    self.deadline,
                    previous=prior_body,
                    review=self.research_review,
                    progress=self._checkpoint,
                )
                prior_body = body
                published = {**(published or {}), **deepcopy(body)}
                # An absent checklist in the new body clears the old version's
                # checklist too; dict expansion alone would resurrect it.
                published["needsReview"] = deepcopy(body.get("needsReview", []))
                published["withdrawnClaims"] = deepcopy(body.get("withdrawnClaims", []))
                # PR gaps have their own independent receipt and remain useful
                # even when a later body/revision has no additional gaps.
                published["gaps"] = [*deepcopy(pr_gaps), *published["gaps"]]
                # Body gap paths are local to the body until the PR appendix is
                # prepended. Translate every diagnostic locator to final prose.
                for warning in published["needsReview"]:
                    for key in ("path", "field", "section"):
                        if isinstance(warning.get(key), str):
                            warning[key] = re.sub(
                                r"^gaps\.(\d+)(?=\.|$)",
                                lambda match: f"gaps.{int(match[1]) + len(pr_gaps)}",
                                warning[key],
                            )
                published = isolate_research_citations(
                    published,
                    {row["sourceId"] for row in read},
                    {row["id"] for row in [*self.papers, *self.pull_requests]},
                )
                for index, section in enumerate(published["sections"], 1):
                    section["id"] = f"finding-{index}"
                for index, gap in enumerate(published["gaps"], 1):
                    gap.setdefault("id", f"research-gap-{index}")
                    gap["status"] = "待验证假设"
                used = set(body["abstractSourceIds"])
                for key in ("sections", "taxonomy", "gaps"):
                    used.update(source_id for row in body[key] for source_id in row["sourceIds"])
                used.update(
                    source_id
                    for table in body.get("comparisonTables", [])
                    for row in table["rows"]
                    for source_id in row["sourceIds"]
                )
                references = {
                    row["id"]: row
                    for row in published.get("references", [])
                    if row["id"] in {reading["sourceId"] for reading in read}
                }
                for source in [*self.papers, *self.pull_requests]:
                    if source["id"] in used:
                        references[source["id"]] = {
                            **{key: source[key] for key in ("id", "title", "url", "evidenceLevel")},
                            "kind": "pr" if source.get("repository") else "paper",
                            "year": (source.get("createdAt") or source["publishedAt"])[:4],
                            **({"workId": source["workId"]} if "workId" in source else {}),
                        }
                published["references"] = list(references.values())
                self.research_review = {"status": "unavailable", "approved": False, "issues": []}
                self.research_synthesis["status"] = "needs_revision"
                self._save_stage("research_revision" if attempt else "research_draft", published)
                self._notify("reviewing_research")
                self.research_review = review_research(
                    plan,
                    body,
                    self.evidence_readings,
                    self.papers,
                    self.pull_requests,
                    self.model,
                    self.deadline,
                    progress=self._checkpoint,
                )
                if self.research_review.get("bindingErrors"):
                    self.stop_reason = "citation_error"
                    self.diagnostics.append(
                        {
                            "stage": self.stage,
                            "code": "citation_error",
                            "validation": deepcopy(self.research_review["bindingErrors"]),
                        }
                    )
            except MODEL_ERRORS as error:
                self.diagnostics.append(failure_diagnostic(error, self.stage))
                self.research_synthesis["unfinishedStage"] = self.stage
                self.stop_reason = (
                    "citation_error" if isinstance(error, CitationError) else "review_unavailable"
                )
                self.research_review = {
                    "status": "unavailable",
                    "approved": False,
                    "issues": [
                        {
                            "kind": "citation_error"
                            if isinstance(error, CitationError)
                            else "missing_evidence",
                            "claim": "研究综合或独立审阅",
                            "reason": "本步骤未通过结构、来源或预算校验。",
                            "sourceIds": [],
                        }
                    ],
                }
                if self.model.blocked or not self.deadline.remaining:
                    self.research_synthesis["checks"].append(deepcopy(self.research_review))
                    self._interrupted(self.model.stop_reason or "deadline")
                    break
            self.research_synthesis["checks"].append(deepcopy(self.research_review))
            self.research_synthesis["status"] = (
                "generated" if self.research_review["status"] == "approved" else "needs_revision"
            )
            self._save_stage("research_review", published)
            if self.research_review["status"] == "approved":
                self.research_synthesis.pop("unfinishedStage", None)
                if self.stop_reason in {"citation_error", "review_unavailable"}:
                    self.stop_reason = "completed"
                break
            # Revision requires a valid first draft; no unbound draft is retained.
            if prior_body is None:
                break
        self.research_synthesis["review"] = self.research_review or {
            "status": "unavailable",
            "approved": False,
            "issues": [],
        }
        if prior_body is None:
            published = self._fallback_research(plan, published)
        return published

    def _fallback_research(self, plan, published):
        fallback = verified_evidence_fallback(
            plan, self.evidence_readings, self.papers, self.pull_requests, self.pr_review
        )
        if not fallback:
            return published
        references = {row["id"]: row for row in (published or {}).get("references", [])}
        references.update({row["id"]: row for row in fallback["references"]})
        fallback["references"] = list(references.values())
        fallback["gaps"] = deepcopy((published or {}).get("gaps", []))
        published = {**(published or {}), **fallback}
        reasons = [*self.research_synthesis.get("reasonCodes", []), "synthesis_unavailable"]
        self.research_synthesis.update(
            status="unavailable", reasonCodes=list(dict.fromkeys(reasons))
        )
        self.stop_reason = "synthesis_unavailable"
        self._save_stage("research_evidence_fallback", published)
        return published

    def _pr_review_receipt(self):
        notices = {
            "approved": "已完成本次 PR 与研究假设的证据审查。",
            "needs_review": "仍有 PR 证据问题待核查，本报告保留来源材料。",
            "unavailable": "PR 证据审查未完成，本报告保留来源材料。",
            "insufficient_evidence": "本次证据不足，尚不能形成可审查结论。",
        }
        return {
            "status": self.review_status,
            "roundsUsed": len(self.rounds),
            "revisionUsed": self.revision_used,
            "issues": self.issues,
            "checks": self.checks,
            "gapAssessments": self.gap_assessments,
            "prAssessments": self.pr_assessments,
            "reviewedGapCount": len(self.gap_assessments),
            "evidenceIds": self.checks[-1]["evidenceIds"] if self.checks else [],
            "notice": notices[self.review_status],
            "publicationCitationCheck": self.publication_check,
            "diagnostics": [*self.diagnostics, *self.current_diagnostics],
            "currentDiagnostics": deepcopy(self.current_diagnostics),
            "repairHistory": deepcopy(self.repair_history),
        }

    def receipts(self):
        searches = [
            receipt for source in self.coverage["sources"] for receipt in source.get("queries", [])
        ]
        if not self.deadline.remaining:
            self.stop_reason = "deadline"
        if self.model is not None and self.model.blocked:
            self.stop_reason = self.model.stop_reason
        pr_review = getattr(self, "pr_review", self._pr_review_receipt())
        research_review = self.research_review or {
            "status": "insufficient_evidence"
            if self.research_synthesis["status"] == "insufficient_evidence"
            else "unavailable",
            "approved": False,
            "issues": [],
        }
        self.research_synthesis["review"] = research_review
        return {
            "queryPlan": self.plan.model_dump() if self.plan else {},
            "evidenceReadings": self.evidence_readings,
            "prReview": pr_review,
            "paperReview": {
                "status": "complete"
                if any(
                    row["readStatus"] == "read"
                    and row["readDepth"] in {"abstract_only", "full_text_sections"}
                    for row in self.evidence_readings
                )
                else "unavailable",
                "readDepth": "full_text_sections"
                if any(
                    row["readStatus"] == "read" and row["readDepth"] == "full_text_sections"
                    for row in self.evidence_readings
                )
                else "abstract_only",
                "excerptBindingsValidated": bool(
                    any(
                        row["readStatus"] == "read"
                        and row["readDepth"] in {"abstract_only", "full_text_sections"}
                        for row in self.evidence_readings
                    )
                ),
                "papersRead": sum(
                    row["readStatus"] == "read"
                    and row["readDepth"] in {"abstract_only", "full_text_sections"}
                    for row in self.evidence_readings
                ),
                "fullTextPapersRead": sum(
                    row["readStatus"] == "read" and row["readDepth"] == "full_text_sections"
                    for row in self.evidence_readings
                ),
                "notice": "只核查实际阅读范围与原文切片绑定；全文核心章节是有界提取，不代表整篇图表或科学结论审稿通过。",
            },
            "researchSynthesis": self.research_synthesis,
            "review": {
                **pr_review,
                **research_review,
                "notice": "研究正文独立审阅：" + research_review["status"],
            },
            "researchProcess": {
                "version": 2,
                "supplementRounds": self.rounds,
                "stopReason": self.stop_reason,
                "deadlineSeconds": self.deadline.seconds,
                "elapsedSeconds": round(time.monotonic() - self.deadline.started, 3),
                "model_attempts": len(self.model.attempts) if self.model is not None else 0,
                "maxModelAttempts": getattr(self.model, "max_attempts", 10),
                "modelAttempts": self.model.attempts if self.model is not None else [],
                "modelCalls": [
                    {
                        "role": call["role"],
                        "stage": call.get("card_id"),
                        "status": call["status"],
                        "elapsedSeconds": round(call["elapsed_seconds"], 3),
                        "tokens": None if call.get("usage_unknown") else call["tokens"],
                        "usageEstimated": call.get("usage_estimated", False),
                        **_safe_model_metadata(call),
                    }
                    for call in getattr(getattr(self.model, "trace", None), "records", [])[
                        self.model.trace_started if self.model is not None else 0 :
                    ]
                    if call.get("kind") == "llm"
                ],
                "prBatches": self.pr_batches,
                "completedStages": list(self.completed_stages),
                "unfinishedStage": self.research_synthesis.get("unfinishedStage"),
                "searchReceipts": searches,
                "evidenceCoverage": {
                    "papers": {
                        "recent": sum(row.get("track") != "background" for row in self.papers),
                        "background": sum(row.get("track") == "background" for row in self.papers),
                        "direct": sum(
                            row.get("relevance") == "direct"
                            or (
                                row.get("track") != "background"
                                and row.get("relevanceScore", 0) > 0
                                and row.get("relevance") not in {"background", "related"}
                            )
                            for row in self.papers
                        ),
                    },
                    "pullRequests": {
                        "retrieved": len(self.pull_requests),
                        "direct": sum(row["relevance"] == "direct" for row in self.pr_decisions),
                    },
                    "missing": assess_evidence(
                        self.papers,
                        self.pull_requests,
                        query_plan=self.plan,
                        pr_decisions=self.pr_decisions,
                    ),
                },
                "retrievalBudget": {
                    "expressions": self.retrieval_budget.expressions,
                    "httpRequests": self.retrieval_budget.http,
                    "maxExpressions": self.retrieval_budget.max_expressions,
                    "maxHttpRequests": self.retrieval_budget.max_http,
                    "pools": {
                        name: {
                            "expressions": pool.expressions,
                            "httpRequests": pool.http,
                            "maxExpressions": pool.max_expressions,
                            "maxHttpRequests": pool.max_http,
                            "stopReason": pool.blocked_reason,
                        }
                        for name, pool in (
                            ("academic", self.academic_budget),
                            ("recovery", self.recovery_budget),
                            ("engineering", self.engineering_budget),
                        )
                    },
                },
            },
        }


def run_query(
    query: str,
    *,
    days: int = 90,
    repositories: tuple[str, ...] = REPOSITORIES,
    github_token: str | None = None,
    backend: str | None = None,
    progress: Callable[[str], None] | None = None,
    now: datetime | None = None,
    transport: httpx.BaseTransport | None = None,
    model: LLMClient | None = None,
    max_seconds: float = WORKFLOW_SECONDS,
    deep_stage_backend: str | None = None,
    deep_stage_options=None,
) -> dict:
    """Run bounded public retrieval and optional synthesis. Upstream errors stay local."""
    selected_stage_backend = (
        os.getenv("SAGE_DEEP_STAGE_BACKEND", "python")
        if deep_stage_backend is None
        else deep_stage_backend
    )
    if type(selected_stage_backend) is not str or selected_stage_backend not in {"python", "sage"}:
        raise ValueError("deep_stage_backend must be python or sage")
    deadline = Deadline(max_seconds)
    original_query = query
    query = normalize_query(query)
    if type(days) is not int or not 1 <= days <= 365:
        raise ValueError("检索天数须为 1–365。")
    if not repositories or any(repo not in REPOSITORIES for repo in repositories):
        raise ValueError("仅支持 vLLM 与 vLLM Ascend 的公开 PR 检索。")
    repositories = tuple(dict.fromkeys(repositories))
    token = (os.getenv("GITHUB_TOKEN", "") if github_token is None else github_token).strip()
    if any(ord(c) < 32 or ord(c) > 126 for c in token):
        raise ValueError("GitHub 凭据配置无效。")
    end = (now or datetime.now(timezone.utc)).astimezone(BEIJING)
    start = datetime.combine(end.date() - timedelta(days=days - 1), clock_time.min, BEIJING)

    stage_session = None
    stage_token = None
    workflow_type = _ResearchWorkflow
    if selected_stage_backend == "sage" or deep_stage_options is not None:
        try:
            from sage_vllm_daily.operators.research.stages import (
                PublicResearchStages,
                staged_workflow,
            )
        except ImportError:
            raise RuntimeError(
                "public SAGE stages require installed optional dependencies"
            ) from None
        stage_session = PublicResearchStages(
            selected_stage_backend,
            {
                "query": original_query,
                "start": _stamp(start),
                "end": _stamp(end),
                "repositories": repositories,
            },
            deep_stage_options,
            deadline=time.time() + deadline.remaining,
        )
        workflow_type = staged_workflow(_ResearchWorkflow, stage_session)

    owned_model = None
    try:
        if progress:
            progress("searching")
        if model is None:
            try:
                config = ModelConfig.for_report(backend or os.getenv("SAGE_DAILY_BACKEND"))
                owned_model = model = LLMClient(
                    replace(config, timeout_seconds=65, max_tokens=5000)
                )
            except ValueError:
                pass
    except BaseException:
        if stage_session is not None:
            stage_session.close()
        raise

    try:
        if model and token:
            model.trace.add_secret(token)
        with httpx.Client(
            follow_redirects=False,
            trust_env=False,
            timeout=REQUEST_SECONDS,
            transport=transport,
            headers={"User-Agent": "auto-research-report/2.0 (topic query)"},
        ) as client:
            if stage_session is not None:
                stage_token = _deep_stage_session.set(stage_session)
            workflow = workflow_type(
                query,
                model,
                client,
                start=start,
                end=end,
                repositories=repositories,
                token=token,
                deadline=deadline,
                progress=progress,
                original_query=original_query,
            )
            try:
                synthesis = workflow.run()
            except ResearchDeadline:
                synthesis = workflow._interrupted("deadline")
            except ModelAttemptLimit:
                synthesis = workflow._interrupted(workflow.model.stop_reason or "model_call_limit")
        report = _assemble_report(
            original_query,
            days,
            workflow.coverage,
            workflow.papers,
            workflow.pull_requests,
            synthesis,
            pr_decisions=workflow.pr_decisions,
            receipts=workflow.receipts(),
        )
        if report["review"]["status"] != "approved":
            report["limitations"].append(report["review"]["notice"])
        model_config = getattr(model, "config", None)
        report["generation"] = {
            "capturedAt": _stamp(end),
            "provider": getattr(model_config, "provider", None),
            "model": getattr(model_config, "model", None),
            "status": report["synthesisStatus"],
            "evidenceVersion": "topic-query-research-rendering-v8",
        }
        # Title is optional enrichment after quality adjudication, sharing the
        # exact workflow proxy and its remaining attempts/time. Refresh receipts
        # without rerunning the quality gate for a cosmetic title failure.
        report["title"], report["titleGeneration"] = generate_short_title(
            report,
            workflow.model,
            deadline,
            progress=workflow._checkpoint,
        )
        report["researchProcess"] = workflow.receipts()["researchProcess"]
        if stage_session is not None:
            report["deepStages"] = stage_session.summary()
        report["version"] = digest(
            {key: value for key, value in report.items() if key != "version"}
        )
        return report
    finally:
        if stage_token is not None:
            _deep_stage_session.reset(stage_token)
        if stage_session is not None:
            stage_session.close()
        if owned_model is not None:
            owned_model.close()


def _pr_progress(pull_requests, synthesis, decisions=None):
    written = {row["sourceId"]: row for row in (synthesis or {}).get("prProgress", [])}
    by_id = {
        row["sourceId"]: row
        for row in (
            decisions if decisions is not None else (synthesis or {}).get("prDecisions", [])
        )
    }
    result = []
    for source in pull_requests:
        prose = written.get(source["id"])
        decision = by_id.get(source["id"])
        if prose is None:
            prose = {
                "problem": "当前保留PR原始标题与作者说明，原有问题待核查。",
                "optimization": (
                    "作者说明摘录：" + _excerpt(reader_markdown_text(source["summary"]), 500)
                    if source["summary"]
                    else "公开元数据中没有可整理的优化方法说明。"
                ),
                "effects_and_limits": "本条仅保留作者材料，未独立核验；效果、实验条件和适用范围仍待核查。",
            }
        result.append(
            {
                "sourceId": source["id"],
                "sourceIds": [source["id"]],
                "workId": source.get("workId")
                or f"github:{source['repository']}#{source['number']}",
                **{key: source[key] for key in ("title", "url", "repository", "number")},
                **{key: prose[key] for key in PROSE_FIELDS},
                **({"textFormat": "plain"} if source["id"] not in written else {}),
                "evidenceLevel": source.get("evidenceLevel", "GitHub PR 元数据与作者说明"),
                "status": "reviewed" if source["id"] in written else "metadata_only",
                "relevance": decision["relevance"] if decision else "pending",
                "relevanceReason": (
                    decision["reason"] if decision else "本条尚未完成逐项相关性筛选。"
                ),
            }
        )
    return result


def _assemble_report(
    query, days, coverage, papers, pull_requests, synthesis, *, pr_decisions=None, receipts=None
):
    as_of = coverage["endDate"]
    fulltext_read = any(
        row.get("readStatus") == "read" and row.get("readDepth") == "full_text_sections"
        for row in (receipts or {}).get("evidenceReadings", [])
    )
    limitations = [
        (
            "论文阅读包含有界全文核心章节与摘要，具体范围见各篇阅读记录；"
            if fulltext_read
            else "论文限于 arXiv 摘要；"
        )
        + "近期轨道按请求日期检索，背景轨道检索早于该窗口的文献，不能视作近期新增。",
        "PR 时间线按最近活动筛选，限于公开的标题、描述和状态；未逐条复核提交或复现实验。",
        "命中结果是有限样本；未检索到材料的情形不能支撑领域范围的 Research Gap。",
    ]
    if any(source["status"] != "complete" for source in coverage["sources"]):
        limitations.append("部分来源不可用或超出采样范围，具体情况见检索覆盖。")
    if synthesis is None:
        if papers or pull_requests:
            status = "unavailable"
            abstract = f"已收集 {len(papers)} 篇论文和 {len(pull_requests)} 条 PR。自动综合未完成，可查阅本报告中的原始链接、摘要、时间线和检索覆盖。"
        else:
            status = "insufficient_evidence"
            abstract = "当前检索未获得可用证据。本报告记录了检索范围和各来源状态，暂无法提出证据支持的研究结论。"
        synthesis = {
            "abstract": abstract,
            "researchQuestions": [
                f"{query}在检索期间有哪些论文和工程进展，现有材料还留下哪些待验证问题？"
            ],
            "sections": [],
            "taxonomy": [],
            "gaps": [],
            "references": [],
        }
    else:
        status = (
            "unavailable"
            if synthesis.get("synthesisBoundary") == "synthesis_unavailable"
            else "generated"
        )
        limitations.append(
            f"核心来源取至多{SYNTHESIS_LIMIT}条作有限阅读，全部已检索PR逐批筛选；"
            + (
                "全文核心章节是有界提取，未核查整篇图表或复现实验。"
                if fulltext_read
                else "未读论文全文或复现实验。"
            )
            + "Research Gap仍为待验证假设。"
        )

    report = {
        **synthesis,
        "query": query,
        "title": fallback_short_title(query, (receipts or {}).get("queryPlan")),
        "titleGeneration": {"status": "fallback", "reason": "not_requested"},
        "requestedDays": days,
        "asOf": as_of,
        "status": "research-draft",
        "synthesisStatus": status,
        "methodology": {
            "type": "按需主题调研",
            "searchDate": as_of,
            "scope": f"近期窗口为北京时间 {coverage['startDate']} 至 {as_of}，涵盖 arXiv 和所选 GitHub 仓库；背景文献早于该窗口。",
            "searchStrategy": "；".join(coverage["searchTerms"]),
            "synthesis": "基于摘录生成带来源的综合与研究假设。"
            if status == "generated"
            else "本次未生成综合结论。",
            "inclusionCriteria": [
                "命中分组检索词且落在各自轨道日期内的 arXiv 预印本，以及近期 GitHub PR 候选。"
            ],
            "exclusionCriteria": ["对应轨道日期外的条目、重复条目及超出每来源采样上限的结果。"],
        },
        "coverage": coverage,
        "papers": papers,
        "pullRequests": pull_requests,
        "prProgress": _pr_progress(pull_requests, synthesis, pr_decisions),
        "limitations": limitations,
        "revision": 1,
        "publication": {
            "stage": "research-draft",
            "notice": "按需调研报告 · 证据与结论以本次检索覆盖为限。",
        },
    }
    progress = report["prProgress"]
    report["prCoverage"] = {
        "fetched": len(progress),
        "screened": sum(row["relevance"] != "pending" for row in progress),
        **{
            key: sum(row["relevance"] == key for row in progress)
            for key in ("direct", "related", "excluded", "pending")
        },
        "summarized": sum(
            row["relevance"] == "direct" and row["status"] == "reviewed" for row in progress
        ),
    }
    report.update(receipts or {})
    apply_research_quality(report)
    report["version"] = digest(report)
    return report
