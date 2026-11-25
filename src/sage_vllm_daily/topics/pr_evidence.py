"""Select a bounded author excerpt for relevance and evidence checks."""

import json
import os
import re
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from textwrap import wrap
from threading import Lock

import httpx

from sage_vllm_daily.retrieval.candidate_policy import SIGNALS

from .report_schema import ExcludedEvidenceItem, QueryPlan

_NON_RUNTIME_TITLE = re.compile(
    r"^\s*(?:\[(?:docs?|documentation|ci(?:/cd)?|tests?|testing|chore|lint|style|build|"
    r"release|typing|types?|sync|cleanup|misc|infra|deps?|revert|benchmark/ci|hotfix/ci)\]"
    r"|(?:docs?|ci|tests?|chore|style|lint|build|release|typing|deps?|revert)(?:\([^)]*\))?:"
    r"|merge (?:branch|main|upstream|pull request)\b|revert\b"
    r"|update (?:pre-commit|ruff|mypy|pytest|github actions|workflow|dockerfile|readme|changelog|docs)\b)",
    re.I,
)
_MAINTENANCE_TITLE = re.compile(
    r"\b(?:fix(?:es)?\s+typos?|typo\s+fix|update\s+readme|update\s+docs?|docstring|"
    r"format(?:ting)?\s+only|add\s+unit\s+tests?\s+only|enable\s+ruff|pre-commit)\b",
    re.I,
)
_NON_RUNTIME_LABELS = {
    "documentation",
    "docs",
    "ci",
    "chore",
    "dependencies",
    "style",
    "lint",
    "typing",
}
_MECHANISMS = (
    ("调度", "scheduler scheduling schedule"),
    ("预填充", "prefill chunked"),
    ("缓存", "cache caching kv"),
    ("执行图", "graph replay"),
    ("并行", "parallel distributed"),
    ("量化", "quantization quantized"),
    ("推测", "speculative speculation"),
    ("内存", "memory allocation"),
    ("批处理", "batch batching"),
    ("解码", "decode decoding"),
)
_QUERY_STOP = set(
    "a an the and or for to of in on with how what does is are vllm ascend "
    "llm model models support optimization optimize implementation research "
    "paper papers pr prs recent historical history evolution upstream baseline existing".split()
)
_GENERIC_REPO_WORDS = frozenset(
    "scheduler scheduling schedule prefill decode decoding cache caching kv batch batching "
    "memory kernel kernels attention graph graphs parallel parallelism token tokens latency "
    "throughput serving runtime engine worker runner async dynamic mixed offload quantization "
    "quantized routing moe perf performance system request requests layer layers weight weights "
    "tensor device npu gpu cuda triton flash v1 v0 ascend vllm model models config api server "
    "client chunk speculative disaggregated distributed allocation replay optimization optimize "
    "support enable fix add update improve inference".split()
)
_CHINESE_TOPIC_PHRASES = {
    "分块预填充": "chunked prefill",
    "分块预填充调度": "chunked prefill",
    "缓存迁移": "cache migration",
    "前缀缓存": "prefix caching",
    "令牌预算": "token budget",
    "推测解码": "speculative decoding",
    "预填充分离": "disaggregated prefill",
    "分页注意力": "paged attention",
    "连续批处理": "continuous batching",
    "混合批处理": "mixed batch",
    "执行图": "graph replay",
    "准入控制": "admission control",
    "公平性": "fairness",
    "饥饿": "starvation",
    "驱逐": "eviction",
}


@dataclass
class _TopicMatcher:
    phrases: set[tuple[str, str]] = field(default_factory=set)
    specific_tokens: set[str] = field(default_factory=set)
    all_words: set[str] = field(default_factory=set)
    chinese_terms: set[str] = field(default_factory=set)
    chinese_aliases: set[str] = field(default_factory=set)


def _topic_values(query, query_plan, tracks):
    values = [query]
    for track in tracks:
        value = (
            query_plan.get(track, [])
            if isinstance(query_plan, dict)
            else getattr(query_plan, track, [])
        )
        values.extend([value] if isinstance(value, str) else value)
    return values


def _topic_words(text):
    return set(re.findall(r"[a-z][a-z0-9]*(?:[_-][a-z0-9]+)*", text.casefold()))


def _extract_topic_matcher(query="", query_plan=None):
    """Use only the user topic and PR tracks, never planner background prose."""
    matcher = _TopicMatcher()
    values = _topic_values(
        query, query_plan, ("vllm_recent_queries", "vllm_historical_queries", "ascend_queries")
    )
    for value in values:
        value = re.sub(r"\b(?:repo|is|sort|in|updated|created|merged):\S+", " ", value)
        words = [
            w
            for w in re.findall(r"[a-z][a-z0-9]*(?:[_-][a-z0-9]+)*", value.casefold())
            if w not in _QUERY_STOP
        ]
        matcher.all_words.update(words)
        matcher.phrases.update(zip(words, words[1:]))
    matcher.specific_tokens = matcher.all_words - _GENERIC_REPO_WORDS
    # Standalone Chinese mechanism names are broad only when the request has no
    # sharper English mechanism. Do not turn an explicit phrase into singleton ORs.
    if not matcher.phrases and not matcher.specific_tokens:
        for chinese, english in _MECHANISMS:
            if chinese in query:
                matcher.chinese_terms.add(chinese)
                matcher.chinese_aliases.update(english.split())
                matcher.all_words.update(english.split())
    for chinese, english in _CHINESE_TOPIC_PHRASES.items():
        if chinese in query:
            matcher.chinese_terms.add(chinese)
            words = english.split()
            matcher.phrases.update(zip(words, words[1:]))
            matcher.all_words.update(words)
            matcher.specific_tokens.update(set(words) - _GENERIC_REPO_WORDS)
    return matcher


def _topic_mechanism_hit(title, labels, body, matcher):
    title_text = (title + " " + " ".join(labels)).casefold()
    head_text = (title_text + " " + body[:1000]).casefold()
    title_words, head_words = _topic_words(title_text), _topic_words(head_text)
    for first, second in matcher.phrases:
        if {first, second} <= title_words or any(
            re.search(
                r"(?<!\w)" + re.escape(separator.join((first, second))) + r"(?!\w)", head_text
            )
            for separator in (" ", "_", "-")
        ):
            return True
    if any(term in head_text for term in matcher.chinese_terms):
        return True
    if matcher.chinese_aliases & head_words or matcher.specific_tokens & head_words:
        return True
    if not matcher.phrases and not matcher.specific_tokens:
        title_hits = matcher.all_words & title_words
        head_hits = matcher.all_words & head_words
        if len(matcher.all_words) >= 2:
            return len(title_hits) >= 2 or bool(title_hits) and len(head_hits) >= 2
        return len(matcher.all_words) == 1 and bool(head_hits)
    return False


def _mechanism_terms(query="", query_plan=None):
    """Focused academic terms; PR filtering uses the stricter topic matcher."""
    values = _topic_values(
        query,
        query_plan,
        ("academic_classic_queries", "academic_recent_queries", "accepted_venue_queries"),
    )
    text = " ".join(str(v) for v in values).casefold()
    terms = _topic_words(text) - _QUERY_STOP - _GENERIC_REPO_WORDS
    for chinese, _ in _MECHANISMS:
        if chinese in query:
            terms.add(chinese)
    terms.update(
        " ".join(pair)
        for value in values
        for pair in zip(value.casefold().split(), value.casefold().split()[1:])
        if not set(pair) & _QUERY_STOP
    )
    return terms


def _mechanism_overlap(text, terms):
    text = text.casefold()
    return any(
        term in text
        if re.search(r"[\u4e00-\u9fff]", term)
        else re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", text)
        for term in terms
    )


def prefilter_pr_candidates(pull_requests, *, query="", query_plan=None):
    """Screen search metadata only; never fetch details or call a model."""
    matcher = _extract_topic_matcher(query, query_plan)
    has_topic = bool(matcher.phrases or matcher.specific_tokens or matcher.all_words)
    context = " ".join(
        _topic_values(
            query, query_plan, ("vllm_recent_queries", "vllm_historical_queries", "ascend_queries")
        )
    )
    surviving, excluded = [], []
    for row in {row["id"]: row for row in pull_requests}.values():
        title = str(row.get("title") or "")
        labels = [
            str(v.get("name", "") if isinstance(v, dict) else v).casefold()
            for v in row.get("labels") or []
        ]
        body = str(row.get("body") or row.get("summary") or row.get("excerpt") or "")
        topic_hit = _topic_mechanism_hit(title, labels, body, matcher)
        title_hit = _topic_mechanism_hit(title, [], "", matcher)
        signal = any(
            re.search(pattern, title + " " + " ".join(labels), re.I)
            for _, pattern in SIGNALS.values()
        )
        reason = None
        dependency_bump = re.match(r"^\s*bump\b", title, re.I) and (
            not signal or re.search(r"\b(?:version|dependenc(?:y|ies)|requirements)\b", title, re.I)
        )
        if _NON_RUNTIME_TITLE.search(title) or _MAINTENANCE_TITLE.search(title) or dependency_bump:
            reason = "标题明确属于文档、测试、构建或日常维护。"
        elif set(labels) & _NON_RUNTIME_LABELS and not signal and not title_hit:
            reason = "维护类标签且标题没有运行机制信号。"
        files = row.get("changedFiles")
        if reason is None and isinstance(files, list) and files:
            paths = [
                v.get("filename") or v.get("path") or "" if isinstance(v, dict) else str(v)
                for v in files
            ]
            maintenance_only = all(
                re.search(
                    r"^(?:docs/|\.github/|tests/|benchmarks/ci/)|\.(?:md|rst|txt|yml|yaml|toml)$",
                    p,
                    re.I,
                )
                for p in paths
            )
            explicit_fix = (
                re.search(SIGNALS["explicit_performance"][1] + r"|\bbenchmark\w*\b", title, re.I)
                or title_hit
                or (signal and re.search(r"\b(?:fix|restore|repair)\b", title, re.I))
            )
            if maintenance_only and not explicit_fix:
                reason = "现有文件列表全部属于非运行路径。"
        if reason is None and has_topic:
            if (
                re.search(
                    r"^\s*\[(?:new\s+)?model\]|\badd\b.*\bmodel support\b|^support\s+[\w./-]+(?:\s+models?)?\s*$",
                    title,
                    re.I,
                )
                and not title_hit
            ):
                reason = "仅新增模型支持，未涉及目标机制。"
            hardware = re.match(r"^\s*\[(rocm|tpu|xpu|cpu|neuron|hpu)\]", title, re.I)
            if hardware and hardware[1].casefold() not in context.casefold() and not title_hit:
                reason = "仅涉及未请求的硬件平台，未体现跨平台机制。"
            if reason is None and not topic_hit:
                reason = "标题与摘要未命中当前调研主题的核心机制。"
        elif reason is None and not signal:
            reason = "题名与标签无运行机制信号。"
        if reason:
            excluded.append(
                ExcludedEvidenceItem(
                    source_id=row["id"],
                    source_type="pr",
                    title=title,
                    url=row.get("url"),
                    repository=row.get("repository"),
                    number=row.get("number"),
                    reason_code="deterministic_prefilter",
                    reason=reason,
                )
            )
        else:
            surviving.append(row)
    return surviving, excluded


PR_EXCERPT_LIMIT = 2600
_NON_PROSE = re.compile(
    r"^\s*```(?:diff|patch|bash|sh|shell|console|powershell)\b[^\n]*\n.*?(?:^\s*```[^\n]*$|\Z)",
    re.M | re.S | re.I,
)
_TEST_HEADING = re.compile(
    r"^\s*(?:#{1,6}\s+|\*\*)(?:\d+\.\s*)?.*?"
    r"(?:test(?:ed|ing|s)?|benchmark|validat(?:ion|ed)|coverage|e2e|"
    r"reproduction|end[- ]to[- ]end|测试|验证|基准)",
    re.I,
)
_HEADING = re.compile(r"^\s*#{1,6}\s+")
_SCOPED_HEADING = re.compile(r"^\s*(?:#{1,6}\s+|\*\*[^*]+\*\*)")
_TABLE_SEP = re.compile(r"^\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?$")
_RESULT = re.compile(
    r"\b(?:passed|failed|pending|not run|no benchmark|correctness|parity|throughput|latency|TTFT|TPOT|ITL|tok/s|ms|skipped)\b"
    r"|[+-]?\d+(?:\.\d+)?%|复测|未测|通过|待验证",
    re.I,
)
_BOUNDARY = re.compile(
    r"single[- ]pair|pre[- ]rebase|run order|dummy weights|same[- ]config|"
    r"ratios? are|ratios? compare|>\s*1\s*(?:is|=)|"
    r"not run|pending|skipped|limit|未测|待验证",
    re.I,
)


def _table_line(line: str) -> bool:
    return line.startswith("|") and line.count("|") >= 2


def _fenced_line_indices(lines: list[str]) -> set[int]:
    code, fence = set(), ""
    for index, line in enumerate(lines):
        line = line.strip()
        if fence:
            code.add(index)
            if re.fullmatch(re.escape(fence[0]) + "{" + str(len(fence)) + r",}\s*", line):
                fence = ""
        elif match := re.match(r"`{3,}|~{3,}", line):
            fence = match[0]
            code.add(index)
    return code


def _table_line_indices(lines: list[str]) -> set[int]:
    """Recognize optional outer pipes using the separator, outside fenced code."""
    code = _fenced_line_indices(lines)
    rows = {i for i, line in enumerate(lines) if i not in code and _table_line(line)}
    for index, line in enumerate(lines):
        # GitHub also renders shorter dash cells; normalize only for detection.
        separator = re.sub(r"(?<!-)-{1,2}(?!-)", "---", line)
        if index in code or not _TABLE_SEP.fullmatch(separator):
            continue
        rows.add(index)
        if index > 0 and index - 1 not in code and "|" in lines[index - 1]:
            if not _SCOPED_HEADING.match(lines[index - 1]):
                rows.add(index - 1)
        for following in range(index + 1, len(lines)):
            if (
                following in code
                or not lines[following].strip()
                or "|" not in lines[following]
                or _SCOPED_HEADING.match(lines[following])
            ):
                break
            rows.add(following)
    return rows


def _render(lines: list[str], selected: set[int]) -> str:
    result = []
    previous = -1
    for index in sorted(selected):
        if index > previous + 1:
            result.append("[…]")
        result.append(lines[index])
        previous = index
    if previous < len(lines) - 1:
        result.append("[…]")
    return "\n".join(result)


def _table_contexts(lines: list[str]) -> dict[int, set[int]]:
    """Bind each table row to its own header, setup and adjacent qualifications."""
    code = _fenced_line_indices(lines)
    table_indices = _table_line_indices(lines)
    tables = []
    for index in sorted(table_indices):
        if not tables or index != tables[-1][-1] + 1:
            tables.append([])
        tables[-1].append(index)

    contexts = {}
    setup_by_section = {}
    for rows in tables:
        start, end = rows[0], rows[-1]
        heading = next(
            (
                index
                for index in range(start - 1, -1, -1)
                if index not in code and _SCOPED_HEADING.match(lines[index])
            ),
            None,
        )
        section_start = heading + 1 if heading is not None else 0
        earlier_table = next(
            (index for index in range(start - 1, section_start - 1, -1) if index in table_indices),
            section_start - 1,
        )
        prefix = [
            index
            for index in range(earlier_table + 1, start)
            if index not in code and not lines[index].startswith(("<details", "</details"))
        ][-3:]
        if heading not in setup_by_section:
            setup_by_section[heading] = set(prefix)
        context = setup_by_section[heading] | set(prefix)
        if heading is not None:
            context.add(heading)
        # A qualification may span multiple lines (for example a single-pair,
        # pre-rebase caveat). Keep it with the measurement, not as spare prose.
        following = []
        for index in range(end + 1, min(len(lines), end + 4)):
            if index in table_indices or _SCOPED_HEADING.match(lines[index]):
                break
            following.append(index)
        if any(_BOUNDARY.search(lines[index]) for index in following):
            context.update(following)
        header = set(rows[:2] if len(rows) > 1 else rows)
        for index in rows:
            contexts[index] = context | header
    return contexts


def _validation_lines(lines: list[str], matches: Callable[[str], bool]) -> list[int]:
    section = []
    in_tests = False
    for index, line in enumerate(lines):
        if _TEST_HEADING.search(line):
            in_tests = True
        elif _HEADING.match(line) and not line.startswith("####"):
            in_tests = False
        if in_tests and line:
            section.append(index)
    return sorted(
        section,
        key=lambda index: (
            not matches(lines[index]),
            not bool(_RESULT.search(lines[index])),
            index,
        ),
    )


def _unfold_prose_paragraphs(prose: str) -> list[str]:
    """Join Markdown prose wraps without absorbing structural evidence lines."""
    lines = [line.strip() for line in prose.splitlines()]
    table_indices = _table_line_indices(lines)
    unfolded, paragraph = [], []
    list_item = re.compile(r"(?:[-*+]\s+|\d+[.)]\s+)")
    fence = ""
    for index, line in enumerate(lines):
        fenced_line = bool(fence) or line.startswith(("```", "~~~"))
        if fence and line.startswith(fence):
            fence = ""
        elif not fence and (match := re.match(r"`{3,}|~{3,}", line)):
            fence = match.group()
        label = False
        if line.endswith((":", "：")):
            following = next((i for i in range(index + 1, len(lines)) if lines[i]), None)
            label = following in table_indices or (
                len(line) <= 120
                and following is not None
                and bool(list_item.match(lines[following]))
            )
        structural = (
            fenced_line
            or line.startswith(("#", ">", "- [", "<img", "<!--", "<details", "</details"))
            or bool(re.fullmatch(r"\*\*[^*]+\*\*[:：]?", line))
            or index in table_indices
            or bool(list_item.match(line))
            or bool(re.fullmatch(r"(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,}", line))
            or label
        )
        if not line or structural:
            if paragraph:
                unfolded.append(" ".join(paragraph))
                paragraph.clear()
            if line:
                unfolded.append(line)
        else:
            paragraph.append(line)
    if paragraph:
        unfolded.append(" ".join(paragraph))
    return unfolded


def pr_excerpt(body: str, matches: Callable[[str], bool], limit: int = PR_EXCERPT_LIMIT) -> str:
    """Retain opening context, matching passages, and reported tests in source order."""
    prose = _NON_PROSE.sub("\n", body)
    lines = _unfold_prose_paragraphs(prose)
    lines = [line for line in lines if not line.startswith(("- [", "<img", "<!--"))]
    joined = "\n".join(lines)
    if len(joined) <= limit:
        return joined

    # A numeric cell without its columns can reverse a comparison. Never wrap
    # or truncate table rows, and account for their context before selecting one.
    expanded = []
    paragraph_contexts = {}
    table_indices = _table_line_indices(lines)
    for line_index, line in enumerate(lines):
        parts = (
            [line] if line_index in table_indices else wrap(line, width=580, break_on_hyphens=False)
        )
        indices = set(range(len(expanded), len(expanded) + len(parts)))
        for index in indices:
            # Preserve an ordinary mechanism paragraph as one evidence block.
            # An exceptionally long paragraph still needs a bounded local window
            # so a late relevant sentence can be found without its boilerplate.
            paragraph_contexts[index] = (
                indices
                if len(line) <= limit
                else {value for value in (index - 1, index) if value in indices}
            )
        expanded.extend(parts)
    lines = expanded
    table_contexts = _table_contexts(lines)
    selected: set[int] = set()

    def select(indices: Iterable[int], ceiling: int = limit) -> None:
        for index in indices:
            if index in selected:
                continue
            candidate = selected | {index} | table_contexts.get(index, set())
            candidate |= set().union(*(paragraph_contexts[value] for value in candidate))
            if len(_render(lines, candidate)) <= ceiling:
                selected.update(candidate)

    # The opening explains the change even when its implementation uses a
    # different name from the query. Select complete mechanism paragraphs before
    # broad keyword matches can retain only their trailing cache mention.
    select(range(min(2, len(lines))))
    first_test = next(
        (index for index, line in enumerate(lines) if _TEST_HEADING.search(line)), len(lines)
    )
    select(range(first_test), limit // 2)
    # A measurement whose own header/setup cannot fit is omitted altogether.
    select(table_contexts, limit - min(240, limit // 5))
    focus = [index for index, line in enumerate(lines) if matches(line)]
    select(focus)
    select(
        index
        for index in _validation_lines(lines, matches)
        if _BOUNDARY.search(lines[index]) and index not in table_contexts
    )
    select(_validation_lines(lines, matches))
    select(range(len(lines)))
    return _render(lines, selected)


def _pr_body_prose(body: str) -> str:
    """Remove template scaffolding without mistaking it for author evidence."""
    body = re.sub(r"<!--.*?(?:-->|\Z)", "", body or "", flags=re.S)
    meaningful = []
    for line in body.splitlines():
        line = line.strip()
        if (
            not line
            or re.match(r"[-*+]\s*\[\s*\]", line)
            or re.match(r"#{1,6}\s", line)
            or re.match(r"(?:document\s+timestamp|status\s*:\s*draft)\b", line, re.I)
            or re.fullmatch(r"(?:fix(?:es)?|close[sd]?|resolve[sd]?)\s*:?\s*#\d+[.!]?", line, re.I)
            or re.fullmatch(
                r"(?:[-*]\s*)?(?:https?://\S+|<https?://[^>]+>|\[[^]]*\]\(https?://[^)]+\))", line
            )
            or re.fullmatch(r"[\s|:*-]+", line)
        ):
            continue
        meaningful.append(line)
    return "\n".join(meaningful)


def is_sparse_or_template_pr_body(body: str) -> bool:
    """Count prose, rather than the contribution template, as author evidence."""
    return len(re.sub(r"\s|[*`#|]", "", _pr_body_prose(body))) < 180


_CORE_LOCK = Lock()
_PR_REPOSITORIES = {"vllm-project/vllm", "vllm-project/vllm-ascend"}


def _github_budget(client, token):
    state = getattr(client, "_pr_evidence_budget", None)
    if state is None:
        ceiling = 5000 if token else 60
        state = {
            "calls": 0,
            "seen": set(),
            "in_flight": set(),
            "remaining": ceiling,
            "ceiling": ceiling,
            "reset_at": time.time() + 3600,
            "rateLimited": False,
            "headers_seen": False,
            "has_next": {},
        }
        client._pr_evidence_budget = state
        client._pr_core_budget = state  # Existing callers inspect this alias.
    return state


def _core_json(
    client,
    url,
    token,
    deadline,
    *,
    max_calls: int | None = None,
    cancel_event=None,
    on_progress=None,
):
    """Reserve actual GitHub quota; only successful/permanent responses enter seen."""
    from .paper_search import _retry_after_seconds, _wait_with_heartbeat
    from .verification import ResearchDeadline

    for attempt in range(2):
        while True:
            with _CORE_LOCK:
                state = _github_budget(client, token)
                now = time.time()
                if now >= state["reset_at"]:
                    state.update(
                        remaining=state["ceiling"],
                        reset_at=now + 3600,
                        rateLimited=False,
                        headers_seen=False,
                    )
                if (
                    url in state["seen"]
                    or url in state["in_flight"]
                    or (max_calls is not None and state["calls"] >= max(0, max_calls))
                    or (cancel_event is not None and cancel_event.is_set())
                    or (deadline is not None and deadline.remaining <= 0)
                ):
                    return None
                wait = max(0.0, state["reset_at"] - now) if state["remaining"] <= 0 else 0.0
                if not wait:
                    state["calls"] += 1
                    state["remaining"] -= 1
                    state["in_flight"].add(url)
                    break
                state["rateLimited"] = True
                reset_at = state["reset_at"]
            if wait > 60 or deadline is None or wait + 1 >= deadline.remaining:
                return None
            try:
                _wait_with_heartbeat(
                    wait,
                    deadline,
                    cancel_event=cancel_event,
                    on_progress=on_progress,
                    waiting_for="github_rate_limit",
                )
            except ResearchDeadline:
                return None
            with _CORE_LOCK:
                # A completed wait also works with deterministic test clocks.
                if state["reset_at"] == reset_at:
                    state.update(
                        remaining=state["ceiling"], reset_at=time.time() + 3600, rateLimited=False
                    )
                    state["headers_seen"] = False
        seconds = min(10, deadline.remaining) if deadline is not None else 10
        headers = {"Accept": "application/vnd.github+json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        expires = time.monotonic() + seconds
        retry = False
        try:
            with client.stream(
                "GET", url, headers=headers, timeout=seconds, follow_redirects=False
            ) as response:
                remaining = response.headers.get("X-RateLimit-Remaining")
                reset = response.headers.get("X-RateLimit-Reset")
                retry_after = response.headers.get("Retry-After")
                limited = response.status_code in {403, 429} and (
                    remaining is not None
                    or reset is not None
                    or retry_after is not None
                    or response.status_code == 429
                )
                with _CORE_LOCK:
                    ceiling = response.headers.get("X-RateLimit-Limit")
                    if ceiling and ceiling.isdigit():
                        state["ceiling"] = int(ceiling)
                    if remaining is not None and remaining.isdigit():
                        available = max(0, int(remaining) - max(0, len(state["in_flight"]) - 1))
                        state["remaining"] = (
                            min(state["remaining"], available)
                            if state["headers_seen"]
                            else available
                        )
                        state["headers_seen"] = True
                    if reset and reset.isdigit():
                        state["reset_at"] = float(reset)
                    if limited:
                        state["remaining"] = 0
                        if retry_after is not None:
                            retry_at = time.time() + _retry_after_seconds(retry_after, 60.0)
                            state["reset_at"] = (
                                max(state["reset_at"], retry_at)
                                if reset and reset.isdigit()
                                else retry_at
                            )
                    if state["remaining"] == 0:
                        state["rateLimited"] = True
                    state["has_next"][url] = bool(
                        re.search(r'rel="next"', response.headers.get("Link", ""))
                    )
                    if response.status_code in {404, 410}:
                        state["seen"].add(url)
                if limited:
                    retry = attempt == 0
                else:
                    response.raise_for_status()
                    raw = bytearray()
                    for chunk in response.iter_bytes(chunk_size=65536):
                        if (
                            len(raw) + len(chunk) > 2_000_000
                            or time.monotonic() >= expires
                            or (deadline is not None and deadline.remaining <= 0)
                            or (cancel_event is not None and cancel_event.is_set())
                        ):
                            return None
                        raw.extend(chunk)
                    result = json.loads(raw)
                    with _CORE_LOCK:
                        state["seen"].add(url)
                    return result
        except (httpx.HTTPError, ValueError, OSError):
            return None
        finally:
            with _CORE_LOCK:
                state["in_flight"].discard(url)
        if not retry:
            return None
    return None


_github_json = _core_json


def _safe_cues(patch: str) -> list[str]:
    """Retain identifiers only: a patch is evidence, never executable instructions."""
    names = re.findall(
        r"\b(?:def|class)\s+([A-Za-z_]\w{1,79})|\b([A-Za-z_]\w{2,79})\s*\(",
        patch[:24000],
    )
    return list(dict.fromkeys(a or b for a, b in names))[:6]


def enrich_pr_evidence(
    client: httpx.Client,
    pr: dict,
    *,
    token: str = "",
    deadline=None,
    fetch_comments: bool = True,
    max_files: int = 20,
    max_calls: int | None = None,
    cancel_event=None,
    on_progress=None,
) -> dict:
    """Fetch bounded core-API clues. Optional enrichment never prevents retrieval."""
    result = dict(pr)
    try:
        repository, number = pr.get("repository"), pr.get("number")
        if repository not in _PR_REPOSITORIES or type(number) is not int or number < 1:
            return result
        if deadline is not None and deadline.remaining <= 0:
            return result
        max_files = max(1, int(max_files))
        page_size = min(100, max_files)
        base = f"https://api.github.com/repos/{repository}"
        options = dict(max_calls=max_calls, cancel_event=cancel_event, on_progress=on_progress)
        files, page, files_truncated = [], 1, False
        while len(files) < max_files:
            url = f"{base}/pulls/{number}/files?per_page={page_size}"
            if page > 1:
                url += f"&page={page}"
            rows = _core_json(client, url, token, deadline, **options)
            if not isinstance(rows, list):
                files_truncated = True
                break
            known = {item.get("filename") for item in files if isinstance(item, dict)}
            if rows and all(
                isinstance(item, dict) and item.get("filename") in known for item in rows
            ):
                files_truncated = True
                break
            files.extend(rows[: max_files - len(files)])
            state = getattr(client, "_pr_evidence_budget", {})
            has_next = state.get("has_next", {}).get(url, False)
            total_files = pr.get("changed_files")
            files_truncated = (
                has_next
                or len(rows) >= page_size
                or (type(total_files) is int and total_files > len(files))
            )
            if len(rows) < page_size and not has_next:
                break
            page += 1
        result["filesTruncated"] = files_truncated
        result["commentsTruncated"] = pr.get("comments") != 0
        if isinstance(files, list):
            stats, cues = [], []
            for item in files[:max_files]:
                if not isinstance(item, dict) or not isinstance(item.get("filename"), str):
                    continue
                path = item["filename"][:300]
                stats.append(
                    {
                        "path": path,
                        "status": str(item.get("status", "modified"))[:20],
                        "additions": max(0, int(item.get("additions") or 0)),
                        "deletions": max(0, int(item.get("deletions") or 0)),
                    }
                )
                symbols = _safe_cues(str(item.get("patch") or ""))
                if symbols:
                    cues.append(f"{path}: {', '.join(symbols)}")
            if stats:
                result["changedFiles"] = [item["path"] for item in stats]
                result["fileStats"] = stats
                directories = list(
                    dict.fromkeys(path.rpartition("/")[0] or "." for path in result["changedFiles"])
                )
                result["fileSummary"] = (
                    f"本页 {len(stats)} 个文件；目录：{', '.join(directories[:8])}；"
                    f"新增文件 {sum(item['status'] == 'added' for item in stats)} 个，"
                    f"删除文件 {sum(item['status'] == 'removed' for item in stats)} 个；"
                    f"新增 {sum(item['additions'] for item in stats)} 行，"
                    f"删除 {sum(item['deletions'] for item in stats)} 行。"
                    + ("符号线索：" + "; ".join(cues[:8]) if cues else "")
                    + (" 文件列表可能未覆盖全部改动。" if len(files) >= max_files else "")
                )[:1800]
        if fetch_comments and is_sparse_or_template_pr_body(
            pr.get("body") or pr.get("summary", "")
        ):
            comments = _core_json(
                client, f"{base}/issues/{number}/comments?per_page=5", token, deadline, **options
            )
            comment_url = f"{base}/issues/{number}/comments?per_page=5"
            state = getattr(client, "_pr_evidence_budget", {})
            total_comments = pr.get("comments")
            result["commentsTruncated"] = (
                not isinstance(comments, list)
                or len(comments) >= 5
                or state.get("has_next", {}).get(comment_url, False)
                or (type(total_comments) is int and total_comments > len(comments))
            )
            highlights = []
            if isinstance(comments, list):
                for comment in comments[:5]:
                    if not isinstance(comment, dict):
                        continue
                    user = comment.get("user") or {}
                    login = str(user.get("login", ""))
                    if user.get("type") == "Bot" or "[bot]" in login.lower():
                        continue
                    body = str(comment.get("body") or "")
                    technical = re.search(
                        r"test|bench|schedul|cache|kernel|graph|latency|throughput|fix|implement|\b(?:CANN|NPU|CUDA|API)\b|测试|实现|性能|修复|算子",
                        body,
                        re.I,
                    )
                    if not technical and (
                        len(_pr_body_prose(body)) < 80
                        or comment.get("author_association")
                        not in {"OWNER", "MEMBER", "COLLABORATOR"}
                    ):
                        continue
                    excerpt = pr_excerpt(body, lambda _: True, limit=500)
                    if excerpt.strip():
                        highlights.append(f"{login}: {excerpt}")
            if highlights:
                result["discussionHighlights"] = "\n".join(highlights)[:1200]
        enrichment = [
            result[key] for key in ("fileSummary", "discussionHighlights") if result.get(key)
        ]
        if enrichment:
            result["enrichmentText"] = "\n".join(enrichment)
            result["evidenceLevel"] = (
                "GitHub PR 说明 + 改动文件与讨论线索"
                if result.get("discussionHighlights") and result.get("changedFiles")
                else "GitHub PR 说明 + 改动文件线索"
                if result.get("changedFiles")
                else "GitHub PR 说明 + 讨论线索"
            )
            if result.get("summaryOrigin") == "daily_corpus":
                result["evidenceLevel"] = result["evidenceLevel"].replace(
                    "GitHub PR 说明", "GitHub PR 元数据与本地日报摘要"
                )
    except Exception:
        # Optional enrichment preserves the original PR and corpus evidence.
        pass
    state = getattr(client, "_pr_evidence_budget", {})
    if state.get("rateLimited"):
        result.update(rateLimited=True, resetAt=state.get("reset_at"))
    if on_progress is not None:
        on_progress(
            {
                "stage": "enriching_prs",
                "prId": pr.get("id"),
                "filesFetched": len(result.get("fileStats", [])),
                "rateLimited": bool(result.get("rateLimited")),
            }
        )
    return result


enrich_pull_request_evidence = enrich_pr_evidence


def _signal_time(value):
    try:
        timestamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def _feature_words(text):
    ignored = set(
        "vllm ascend npu gpu cpu cuda rocm decode decoding prefill prefilling spec speculative "
        "support supported supporting add adds added fix fixes fixed perf performance feature "
        "enable enables enabled update refactor improve improvement optimization optimize model "
        "models batch batching cache caching kv attention inference scheduler scheduling runner "
        "engine runtime worker metadata memory kernel kernels layer layers config token tokens "
        "async parallel distributed mixed continuous stage main core base new use using via into "
        "the for with and from this that tests test implement implementation draft rfc wip bugfix "
        "misc benchmark benchmarks latency throughput request requests step steps block blocks "
        "chunk path mode graph graphs v1 v2 multi single fast faster speed speedup reduce lower "
        "overhead wait waiting".split()
    )
    # Keep mechanism compounds intact before generic component words are removed.
    return {
        word.replace("-", "_")
        for word in re.findall(r"[a-z][a-z0-9]*(?:[_-][a-z][a-z0-9]*)*", text.casefold())
        if len(word) >= 3 and any(part not in ignored for part in re.split(r"[_-]", word))
    }


_MODEL_FAMILIES = frozenset({"qwen", "llama", "deepseek", "mistral", "gemma"})
_VLLM_EXPLICIT_LINK_RE = re.compile(r"vllm-project/vllm(?:/pull/|#)(\d+)(?!\d)", re.I)
_VLLM_WORD_RE = re.compile(r"\bvllm\b", re.I)
_HASH_NUM_RE = re.compile(r"(?<!\w)#(\d+)(?!\d)")
_ROCM_PATTERN = re.compile(
    r"(?<![a-z])(?:rocm|hip(?:Malloc|Memcpy|Stream|Graph|Event|LaunchKernel)?|gfx\d+[a-z0-9]*|aiter)(?![a-z])",
    re.I,
)
_CUDA_PATTERN = re.compile(
    r"flash_?infer|flash_?attn|cutlass|cublas|marlin|machete|nvfp4|nvidia|cuda(?:[ _-]?graphs?|Malloc|Memcpy|Stream|Event)?|torch\.cuda|triton[ _/-]cuda",
    re.I,
)
_ENV_NOTE_PATTERN = re.compile(
    r"environment\s+note|tests?\s+ran\s+(?:inside|in|on)|tested\s+(?:in|on)|"
    r"\b(?:docker|container|image|CI|runner)\b|vllm-openai-(?:rocm|cuda)",
    re.I,
)
_DEP_PATTERN = re.compile(
    r"\b(?:kernels?|ops?|operators?|backends?|cutlass|cublas|flash_?infer|"
    r"flash_?attn|hipMalloc|hipMemcpy|hipLaunchKernel|cudaMalloc|cudaMemcpy)\b|"
    r"torch\.cuda|cuda[ _-]?graphs?|"
    r"(?:requires?|depends?\s+on|implements?|calls?|uses?)\s+(?:the\s+)?(?:CUDA|ROCm|HIP)\b",
    re.I,
)
_PORT_RE = re.compile(r"\b(?:port|ported|porting)\b|适配|移植", re.I)
_NO_PORT_RE = re.compile(
    r"\b(?:no|not|without)\b[^.;\n]{0,30}\b(?:port|ported|porting)\b|尚未.{0,12}(?:适配|移植)|未(?:适配|移植)",
    re.I,
)


class AscendSignalIndex:
    """Reuse upstream references and title features across an entire PR collection."""

    def __init__(self):
        self.by_vllm_number: dict[int, dict] = {}
        self.entries: list[tuple[int, dict, frozenset[str]]] = []
        self.by_feature: dict[str, list[int]] = {}

    def match_peer(
        self, number: int | None, features: frozenset[str]
    ) -> tuple[dict | None, str | None]:
        if number is not None and int(number) in self.by_vllm_number:
            return self.by_vllm_number[int(number)], "explicit"
        query_words = features - _MODEL_FAMILIES
        if not query_words:
            return None, None
        candidate_indices = {
            index for word in query_words for index in self.by_feature.get(word, ())
        }
        for index in sorted(candidate_indices):
            _, candidate, peer_features = self.entries[index]
            overlap = features & peer_features
            distinctive = (
                len(features) == 1
                and overlap == features
                and len(next(iter(features))) >= 5
                and not features & _MODEL_FAMILIES
            )
            if overlap - _MODEL_FAMILIES and (
                distinctive or (len(overlap) >= 2 and len(overlap) / max(1, len(features)) >= 0.6)
            ):
                return candidate, "heuristic"
        return None, None


def build_ascend_signal_index(ascend_prs) -> AscendSignalIndex:
    result = AscendSignalIndex()
    for candidate in ascend_prs:
        if (
            candidate.get("repository") != "vllm-project/vllm-ascend"
            or type(candidate.get("number")) is not int
        ):
            continue
        text = " ".join(
            str(candidate.get(key) or "")
            for key in ("title", "body", "summary", "dailyCorpusSummary")
        )
        numbers = _VLLM_EXPLICIT_LINK_RE.findall(text)
        if _VLLM_WORD_RE.search(text):
            numbers.extend(_HASH_NUM_RE.findall(text))
        for number in numbers:
            result.by_vllm_number.setdefault(int(number), candidate)
        index = len(result.entries)
        features = frozenset(_feature_words(str(candidate.get("title") or "")))
        result.entries.append((index, candidate, features))
        for word in features - _MODEL_FAMILIES:
            result.by_feature.setdefault(word, []).append(index)
    return result


def infer_ascend_signals(
    pr: dict,
    ascend_prs: Sequence[dict] | AscendSignalIndex = (),
    *,
    ascend_index: AscendSignalIndex | None = None,
) -> dict:
    """Conservative applicability signals; portability is not hardware validation."""
    repository = pr.get("repository", "")
    title = str(pr.get("title") or "")
    files = [path for path in pr.get("changedFiles") or [] if isinstance(path, str)]
    body = "\n".join(
        str(pr.get(key) or "") for key in ("title", "body", "summary", "enrichmentText")
    )
    merged = bool(pr.get("mergedAt") or pr.get("merged_at") or pr.get("state") == "merged")
    merged_at = _signal_time(pr.get("mergedAt") or pr.get("merged_at"))
    if merged and merged_at is None:
        merged_at = _signal_time(pr.get("updatedAt") or pr.get("createdAt"))
    start = _signal_time(pr.get("windowStart")) or datetime.now(timezone.utc) - timedelta(days=30)
    engagement = pr.get("comments", 0)
    reactions = pr.get("reactions") or {}
    popular = isinstance(engagement, (int, float)) and engagement >= 10
    popular |= (
        isinstance(reactions, dict)
        and isinstance(reactions.get("total_count"), int)
        and reactions["total_count"] >= 10
    )
    if (
        pr.get("draft")
        or pr.get("isDraft")
        or re.match(r"\s*(?:\[(?:RFC|WIP|Draft)\]|RFC\s*:)", title, re.I)
    ):
        status = "rfc_or_draft"
    elif merged:
        core = (
            pr.get("prTrack") in {"historical_core", "ascend_core"}
            or pr.get("vllmStatusHint") == "merged_core"
        )
        status = (
            "merged_core"
            if core or popular or (merged_at and merged_at < start)
            else "merged_recent"
        )
    else:
        status = "open_pr"
    identity = f"{repository} #{pr.get('number', '?')}"
    if repository == "vllm-project/vllm-ascend":
        native = [path for path in files if path.startswith("vllm_ascend/")]
        backends = [
            name
            for name in ("ACLGraph", "ATB", "CANN")
            if name.casefold() in (body + " ".join(files)).casefold()
        ]
        return {
            "vllm_status": status,
            "ascend_applicability": "ascend_native" if merged else "ascend_pr_available",
            "ascend_evidence": f"{identity} {'已合并' if merged else '未合并'}；"
            + (
                "涉及 " + ", ".join(native[:6])
                if native
                else "尚无已获取的 vllm_ascend 文件清单，需核验具体适配路径。"
            ),
            "hardware_dependency": "Ascend NPU / CANN / vllm-ascend"
            + ("；" + ", ".join(backends) if backends else ""),
        }
    # Explicit references may occur anywhere; heuristic matches use titles only.
    if ascend_index is None:
        ascend_index = (
            ascend_prs
            if isinstance(ascend_prs, AscendSignalIndex)
            else build_ascend_signal_index(ascend_prs)
        )
    peer, match_strength = ascend_index.match_peer(
        pr.get("number"), frozenset(_feature_words(title))
    )
    rocm_files = [path for path in files if _ROCM_PATTERN.search(path)]
    cuda_files = [
        path
        for path in files
        if path not in rocm_files
        and (
            (path.startswith("csrc/") and not path.startswith("csrc/cpu/"))
            or path.endswith((".cu", ".cuh"))
            or _CUDA_PATTERN.search(path)
        )
    ]
    portable_prefixes = (
        "vllm/v1/core/sched/",
        "vllm/v1/engine/",
        "vllm/v1/kv_cache",
        "vllm/engine/",
        "vllm/core/",
        "vllm/config/",
        "vllm/distributed/kv_transfer/",
        "vllm/entrypoints/",
    )
    framework = [
        path for path in files if path.endswith(".py") and path.startswith(portable_prefixes)
    ]

    def supporting(path):
        return path.startswith(("tests/", "docs/")) or path.endswith((".md", ".rst"))

    implementation = [path for path in files if not supporting(path)]
    if (
        implementation
        and not cuda_files
        and not rocm_files
        and all(path in framework for path in implementation)
    ):
        body = "\n".join(
            line
            for line in body.splitlines()
            if not _ENV_NOTE_PATTERN.search(line) or _DEP_PATTERN.search(line)
        )
    rocm_body = list(dict.fromkeys(match.group() for match in _ROCM_PATTERN.finditer(body)))[:6]
    cuda_body = list(dict.fromkeys(match.group() for match in _CUDA_PATTERN.finditer(body)))[:6]
    if "triton" in body.casefold() and re.search(r"cuda.only|nvidia|torch\.cuda", body, re.I):
        cuda_body.append("Triton CUDA-only")
    hardware = "尚未取得足以确定硬件依赖的改动证据；需核验设备后端、算子与运行时。"
    if cuda_files or cuda_body:
        hardware = "CUDA/NVIDIA 后端线索：" + ", ".join([*cuda_files[:6], *cuda_body])
    if rocm_files or rocm_body:
        rocm_hardware = "AMD ROCm/HIP 硬件专用后端：" + ", ".join([*rocm_files[:6], *rocm_body])
        hardware = hardware + "；" + rocm_hardware if cuda_files or cuda_body else rocm_hardware
    if framework and (cuda_files or cuda_body or rocm_files or rocm_body):
        hardware += "；同时涉及框架配置或执行接口：" + ", ".join(framework[:6])
    cuda_only = bool(implementation) and all(
        path in cuda_files and (path.startswith("csrc/") or path.endswith((".cu", ".cuh")))
        for path in implementation
    )
    peer_text = " ".join(str((peer or {}).get(key) or "") for key in ("title", "body", "summary"))
    peer_port = peer and (
        any(str(path).startswith("vllm_ascend/") for path in peer.get("changedFiles") or [])
        or (_PORT_RE.search(peer_text) and not _NO_PORT_RE.search(peer_text))
    )
    if peer and not (cuda_only and not peer_port):
        applicability = "ascend_pr_available"
        basis = (
            f"显式引用上游 vllm-project/vllm#{pr['number']}"
            if match_strength == "explicit"
            else "依据标题机制词匹配，尚需核验对应关系"
        )
        evidence = f"对应 vllm-project/vllm-ascend #{peer['number']}：{peer.get('title', '')}（{'已合并' if peer.get('mergedAt') or peer.get('state') == 'merged' else '未合并'}）；{basis}；该交叉引用不代表上游所有功能均已适配。"
    elif cuda_files or cuda_body or rocm_files or rocm_body:
        applicability = "cuda_specific_needs_port"
        evidence = hardware + "；尚无已确认的 Ascend 移植证据，需移植算子并验证 CANN 路径。"
    elif (
        framework
        and not cuda_files
        and not cuda_body
        and not rocm_files
        and not rocm_body
        and all(path in framework or supporting(path) for path in files)
    ):
        applicability = "portable_framework"
        evidence = (
            "已获取的改动位于框架 Python 层："
            + ", ".join(framework[:6])
            + "；未见 CUDA/ROCm 内核改动，仍需在 Ascend 验证接口与行为。"
        )
        hardware = "平台无关 Python 框架层；设备执行与通信后端仍需适配验证。"
    else:
        applicability = "unverified"
        evidence = "现有文件与说明不足以确认 Ascend 可用性；需检查 vllm-ascend 对应接口、CANN 算子及设备测试。"
    return {
        "vllm_status": status,
        "ascend_applicability": applicability,
        "ascend_evidence": evidence,
        "hardware_dependency": hardware,
    }


def _corpus_records(value):
    if isinstance(value, list):
        for item in value:
            yield from _corpus_records(item)
    elif isinstance(value, dict):
        yield value
        for key in (
            "cards",
            "items",
            "pullRequests",
            "prProgress",
            "prCards",
            "report",
            "reportV2",
            "card",
            "pr",
        ):
            if key in value:
                yield from _corpus_records(value[key])


def _corpus_prose(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "\n".join(_corpus_prose(child) for child in value.values())
    if isinstance(value, list):
        return "\n".join(_corpus_prose(child) for child in value)
    return ""


def _corpus_row(item):
    repository, number = item.get("repository"), item.get("number")
    if repository not in _PR_REPOSITORIES or type(number) is not int or number < 1:
        return None
    title = item.get("title")
    if not isinstance(title, str) or not title.strip():
        return None
    summary = "\n".join(
        dict.fromkeys(
            text
            for key in (
                "dailyCorpusSummary",
                "summary",
                "body",
                "problem",
                "optimization",
                "effects_and_limits",
                "effectsAndLimits",
            )
            if (text := _corpus_prose(item.get(key)))
        )
    )[:6000]
    merged = item.get("mergedAt") or item.get("merged_at")
    merged_time = _signal_time(merged)
    merged = merged_time.isoformat() if merged_time else None
    stamp = item.get("eventAt") or item.get("updatedAt") or merged or item.get("createdAt") or ""
    stamp_time = _signal_time(stamp)
    stamp = stamp_time.isoformat() if stamp_time else ""
    return {
        **item,
        "id": f"pr-{repository.split('/')[-1]}-{number}",
        "workId": f"github:{repository}#{number}",
        "url": f"https://github.com/{repository}/pull/{number}",
        "title": title.strip(),
        "summary": summary,
        "dailyCorpusSummary": summary,
        "sourceOrigin": "daily_corpus",
        "summaryOrigin": "daily_corpus",
        "prTrack": "daily_corpus",
        "state": "merged"
        if merged or item.get("state") == "merged"
        else "closed"
        if item.get("state") == "closed"
        else "open",
        "mergedAt": merged,
        "createdAt": item.get("createdAt") or "",
        "updatedAt": stamp,
        "eventAt": stamp,
        "event": item.get("event") or "updated",
        "evidenceLevel": "本地日报归档（非实时 GitHub 状态）",
    }


def search_daily_corpus(
    query_plan: QueryPlan | None,
    terms: Sequence[str],
    *,
    corpus_dir: str | Path | None = None,
    limit: int | None = None,
    max_files: int | None = None,
    max_dirs: int | None = None,
) -> list[dict]:
    """Compatibility wrapper for callers that only need matching rows."""
    return search_daily_corpus_with_receipt(
        query_plan,
        terms,
        corpus_dir=corpus_dir,
        limit=limit,
        max_files=max_files,
        max_dirs=max_dirs,
    )[0]


def search_daily_corpus_with_receipt(
    query_plan: QueryPlan | None,
    terms: Sequence[str],
    *,
    corpus_dir: str | Path | None = None,
    limit: int | None = None,
    max_files: int | None = None,
    max_dirs: int | None = None,
) -> tuple[list[dict], dict]:
    """Reuse all matching bounded local documents; never write or require a corpus."""
    location = (
        corpus_dir if corpus_dir is not None else os.getenv("RESEARCH_DAILY_CORPUS_DIR", "").strip()
    )
    receipt = {
        "configured": bool(location),
        "corpus_dir": str(location) if location else None,
        "scanned": 0,
        "parsed": 0,
        "matched": 0,
        "error_count": 0,
    }
    if not location or (limit is not None and limit <= 0):
        return [], receipt
    phrases = list(terms)
    if query_plan is not None:
        for group in (
            "vllm_historical_queries",
            "vllm_recent_queries",
            "ascend_queries",
            "focus_dimensions",
        ):
            phrases.extend(getattr(query_plan, group, []))
    words = _feature_words(" ".join(phrases))
    candidates = {}
    try:
        root = Path(location)
        if root.is_symlink() or not root.is_dir():
            receipt["error_count"] += 1
            return [], receipt

        def scan_error(_error):
            receipt["error_count"] += 1

        for directory_index, (directory, subdirs, filenames) in enumerate(
            os.walk(root, followlinks=False, onerror=scan_error)
        ):
            subdirs[:] = sorted(
                name
                for name in subdirs
                if not name.startswith(".") and not (Path(directory) / name).is_symlink()
            )
            if (max_files is not None and receipt["scanned"] >= max_files) or (
                max_dirs is not None and directory_index >= max_dirs
            ):
                break
            for filename in sorted(filenames):
                path = Path(directory) / filename
                if path.suffix.lower() not in {".json", ".jsonl", ".md"}:
                    continue
                if max_files is not None and receipt["scanned"] >= max_files:
                    break
                receipt["scanned"] += 1
                try:
                    if path.is_symlink():
                        continue
                    if path.stat().st_size > 2_000_000:
                        receipt["oversizedFiles"] = receipt.get("oversizedFiles", 0) + 1
                        continue
                    with path.open("rb") as handle:
                        raw = handle.read(2_000_001)
                    if len(raw) > 2_000_000:
                        receipt["oversizedFiles"] = receipt.get("oversizedFiles", 0) + 1
                        continue
                    content = raw.decode("utf-8-sig")
                    objects = []
                    if path.suffix.lower() == ".json":
                        objects = [json.loads(content)]
                    elif path.suffix.lower() == ".jsonl":
                        for line in content.splitlines():
                            if not line.strip():
                                continue
                            try:
                                objects.append(json.loads(line))
                            except ValueError:
                                receipt["error_count"] += 1
                                continue
                    else:
                        for block in re.findall(r"```(?:json|jsonl)\s*\n(.*?)```", content, re.S):
                            try:
                                objects.append(json.loads(block))
                            except ValueError:
                                receipt["error_count"] += 1
                                continue
                        for section in re.split(r"(?m)(?=^#{1,4}\s)", content):
                            link = re.search(
                                r"https://github\.com/(vllm-project/(?:vllm-ascend|vllm))/pull/(\d+)\b",
                                section,
                            )
                            if link:
                                heading = section.splitlines()[0].strip("# ")
                                objects.append(
                                    {
                                        "repository": link[1],
                                        "number": int(link[2]),
                                        "title": heading,
                                        "summary": section[:6000],
                                    }
                                )
                    if objects or path.suffix.lower() == ".md":
                        receipt["parsed"] += 1
                    for obj in objects:
                        for item in _corpus_records(obj):
                            row = _corpus_row(item)
                            if not row:
                                continue
                            text = row["title"] + "\n" + row["summary"]
                            score = len(words & _feature_words(text)) + 3 * sum(
                                phrase.casefold() in text.casefold()
                                for phrase in phrases
                                if phrase.strip()
                            )
                            if not score:
                                continue
                            ranked = (score, len(row["summary"]))
                            prior = candidates.get(row["workId"])
                            if prior is None or ranked > prior[0]:
                                candidates[row["workId"]] = (ranked, row)
                except (OSError, ValueError, TypeError, RecursionError):
                    receipt["error_count"] += 1
                    continue
    except (OSError, ValueError, TypeError):
        receipt["error_count"] += 1
    receipt["matched"] = len(candidates)
    rows = [
        row
        for _, row in sorted(candidates.values(), key=lambda pair: pair[0], reverse=True)[:limit]
    ]
    return rows, receipt


def load_daily_corpus_entries(
    query_plan=None,
    terms=(),
    *,
    corpus_dir=None,
    limit: int | None = None,
    max_files: int | None = None,
    max_dirs: int | None = None,
):
    """Return matching corpus entries; detailed receipts remain available separately."""
    return search_daily_corpus(
        query_plan,
        terms,
        corpus_dir=corpus_dir,
        limit=limit,
        max_files=max_files,
        max_dirs=max_dirs,
    )
