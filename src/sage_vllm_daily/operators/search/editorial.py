"""Compact screening, bounded evidence review and comparison with prior reports."""

import hashlib
import json
import re
from collections import Counter
from dataclasses import asdict, replace
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import Field, ValidationError

from sage_vllm_daily.agents.harness import AgentHarness, Budget, HarnessError, LLMClient, RoleConfig
from sage_vllm_daily.agents.pr_policy import PR_PERFORMANCE_POLICY
from sage_vllm_daily.contracts.base import Contract, NonEmptyText
from sage_vllm_daily.operators.search.screen_input import prepare
from sage_vllm_daily.retrieval.github_normalize import timestamp
from sage_vllm_daily.retrieval.http import CollectionError
from sage_vllm_daily.retrieval.raw_store import read_blob

POLICY = "editorial-v1"
POLICY_V2 = "editorial-v2"
EDITORIAL_POLICIES = (POLICY, POLICY_V2)
MAX_REVIEW_ITEMS = 24
MAX_REVIEW_REQUESTS = 40
MAX_BATCH = 20
MAX_INPUT_BYTES = 26_000  # Conservative preflight proxy; actual usage is logged.
COMPLETE_STATES = {"complete", "unstructured"}
RECORD = r"github:pull:vllm-project/(?:vllm|vllm-ascend):[1-9][0-9]*"
PR_LINK = re.compile(r"https://github\.com/(vllm-project/(?:vllm|vllm-ascend))/pull/([1-9][0-9]*)")
LOCAL_PR = re.compile(r"(?<![\w/])#([1-9][0-9]*)\b")
BACKPORT = re.compile(r"\b(?:backport|cherry[ -]pick)(?:ed)?\s+(?:of\s+)?", re.I)

RELEVANCE_PROMPT = """判断 PR 的实际改动是否直接改变推理路径上的开销（计算、内存、搬运、等待、通信、调度、加载或输出），并有具体性能优化机制，单纯修复启动失败、崩溃、挂起或 OOM 不算。明确的运行机制无需 benchmark。普通功能支持、API 行为、注册、纯正确性对齐、文档、CI、测试和重构，只有另有实际性能优化机制时才相关。
返回 {"decisions":[{"id":"p1","verdict":"relevant","reason":"说明实际改动和直接影响","evidence":"s1","object":"改动对象","action":"实际动作"}]}。每个 id 一行，reason 用一句短中文。relevant 和 irrelevant 必须选能直接支持判定的一个证据段 ID，不抄原文。irrelevant 指明实际改动属于什么无关范围，性能词和测试模板不算依据。空白、材料不足、截断后无法判断或含糊的正确性修复用 uncertain，reason 只写需要确认的问题，evidence/object/action 可省略。文件路径或局部 patch 可以证明具体的运行改动，不能单独证明整个 PR 无关。标题和标签只供参考。"""

HISTORY_PROMPT = """判断这条相关 PR 相比 prior 已报道的工作还有什么值得写。只有可从当前证据指出的新运行机制、新适用范围、服务修复或会改变旧结论的新测量才判 increment。单纯合入、同一补丁回移植或重述旧结果判 duplicate。无从确认变化时判 review，说明缺口。若关联 PR 讨论的是不同的工作则判 new。返回 {"decisions":[{"id":"p1","status":"increment","reason":"一句话说明增量或缺口","prior":"h1","evidence":"s1"}]}。increment/duplicate 必须选当前证据段和对应 prior ID；不抄原文。"""

RELEVANCE_V2_PROMPT = (
    RELEVANCE_PROMPT
    + """
若有 file_scope，它列出本次 PR 的全部文件，并附上每个非文档、非测试文件的完整 diff；只在这些证据共同支持时用 scope 填 "files" 来排除截断正文。evidence 必须引用其中一个文件路径或 diff。若没有 file_scope，不要据局部 diff 或截断正文排除。"""
)

RUNTIME_RECHECK_PROMPT = (
    RELEVANCE_V2_PROMPT
    + """
这是对可能漏掉的实际运行变化做独立复核。用作者描述的旧路径、新路径和具体触发条件判断，不沿用标题中的功能、重构或修复标签。
启用已有优化也可能改变开销，例如重启时直接挂载已处理的共享权重，避免重新加载或转换。恢复部署中的外置缓存命中、避免失效后反复重算，也属于真实运行变化，即使修复的是索引或路由正确性。要说明配置、旧路径和新路径，优先引用具体复现或对照。
测试自身变快、对齐输出格式、暴露参数、单纯注册后端及对别的版本的性能描述都不算。功能或等价性测试可以验证运行路径可用，不能证明未测量的收益。只有所引原文支持具体行为变化时才判 relevant。"""
)

# These cues only nominate exclusions for a second reading. They never admit a PR.
RUNTIME_CUE = re.compile(
    r"\b(?:reus\w*|shar\w*|attach\w*|avoid\w*|eliminat\w*|skip\w*|remov\w*|"
    r"reduc\w*|restor\w*|recover\w*)\b[^;\n]{0,100}\b"
    r"(?:weights?|scales?|allocat\w*|cop(?:y|ies)|recomput\w*|transfers?|kernel launches?|"
    r"device.to.host|synchroniz\w*|cache hits?|hit rate|schedul\w* overhead)\b"
    r"|\b(?:external |prefix |KV )?cache hit rate\b[^\n]{0,100}\b0(?:\.0+)?%"
    r"|\b(?:engine|server|worker|model loading)\b[^.\n]{0,65}"
    r"\b(?:crash\w*|hang\w*|OOM|out of memory|fails? (?:to start|at startup))\b"
    r"|\b(?:cannot|unable to|fails? to) (?:start|load|serve|initialize)\b",
    re.I,
)
VERIFICATION_CUE = re.compile(
    r"(?im)^(?:[ \t]*#{1,6}[ \t]+.*\b(?:benchmarks?|validation|performance|comparison|"
    r"results?|profiling|end.to.end)\b|[ \t]*\|[^|\r\n]+\|[^\r\n]*\d)"
)
HISTORY_V2_PROMPT = """逐条把当前有报道价值的事实与 prior 对齐。先检查机制、适用范围、服务修复和测量条件及结果是否已经在任何一条 prior 报道过，即使语言不同也算已报道。新合入、回移植、原结论换一种说法、同一基准的重复数字均不算增量。若 body_already_reported 列出了同正文的往期记录，不把正文当作新增来源。
优先找最可能的新事实。若往期明确说某项验证待补充，而当前段落给出了该验证的条件和结果，可以写这项新测量，即使实现机制已经报道过。正文其他部分有截断也不妨碍判断已有直接证据的单项事实。
每条返回一至两个对齐事实。给当前证据段 evidence、段内逐字短引文 quote、最接近的往期记录 prior 及其逐字短引文 prior_quote。relation 用 reported、new 或 unclear。先检查所有 prior，再声称 new；delta 只写一项差异及必要条件，其他关系省略 delta。输出简短中文。返回 {"decisions":[{"id":"p1","status":"increment","reason":"简述结论","claims":[{"evidence":"s01","quote":"当前原文","prior":"h1","prior_quote":"往期原文","relation":"new","delta":"一个可验证的新增事实"}]}]}。若仅关联到另一项不同工作，status 用 new，仍需给出对齐证据。重复用 duplicate；无法对齐时用 review 并说明具体缺口。"""


def relevance_prompt(policy):
    prompt = RELEVANCE_V2_PROMPT if policy == POLICY_V2 else RELEVANCE_PROMPT
    return prompt + PR_PERFORMANCE_POLICY


class PriorWork(Contract):
    record_id: str = Field(pattern=f"^{RECORD}$")
    day: date
    summary: NonEmptyText
    head_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    body_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class Reply(Contract):
    # Item validation is deliberately independent: a bad row must not invalidate its peers.
    decisions: list[object] = Field(max_length=40)


class Relevance(Contract):
    id: NonEmptyText
    verdict: Literal["relevant", "irrelevant", "uncertain"]
    reason: NonEmptyText = Field(max_length=240)
    evidence: str = ""
    object: str = ""
    action: str = ""
    scope: Literal["", "files"] = ""


class Comparison(Contract):
    id: NonEmptyText
    status: Literal["new", "increment", "duplicate", "review"]
    reason: NonEmptyText = Field(max_length=240)
    evidence: str = ""
    prior: str = ""


class ClaimAlignment(Contract):
    evidence: NonEmptyText
    quote: NonEmptyText = Field(max_length=360)
    prior: NonEmptyText
    prior_quote: NonEmptyText = Field(max_length=360)
    relation: Literal["reported", "new", "unclear"]
    delta: str = Field(default="", max_length=240)


class AlignedComparison(Contract):
    id: NonEmptyText
    status: Literal["new", "increment", "duplicate", "review"]
    reason: NonEmptyText = Field(max_length=240)
    claims: list[ClaimAlignment] = Field(default_factory=list, max_length=3)


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def read_history(path, day, *, policy=POLICY):
    if path is None:
        return {}
    history = {}
    for item in json.loads(Path(path).read_text(encoding="utf-8")):
        prior = PriorWork.model_validate(item)
        if prior.day >= day:
            continue
        key = (prior.record_id, prior.day) if policy == POLICY_V2 else prior.record_id
        current = history.get(key)
        if current and prior.day == current.day and prior != current:
            raise ValueError(f"Conflicting report history for {prior.record_id} on {prior.day}")
        if current is None or current.day < prior.day:
            history[key] = prior
    if policy == POLICY_V2:
        grouped = {}
        for prior in sorted(history.values(), key=lambda item: item.day, reverse=True):
            grouped.setdefault(prior.record_id, []).append(prior)
        return grouped
    return history


def historical_matches(row, body, history, policy=POLICY):
    record = row["record_id"]
    repo = record.split(":")[2]
    refs = [record]
    refs.extend(f"github:pull:{repo}:{n}" for n in LOCAL_PR.findall(body))
    refs.extend(f"github:pull:{repo}:{n}" for repo, n in PR_LINK.findall(body))
    matched = [history[key] for key in dict.fromkeys(refs) if key in history]
    if policy == POLICY_V2:
        return [prior for reports in matched for prior in reports]
    return matched[:4]


def make_segments(body, repo, budget, *, source_complete, response_id=None, source_field=None):
    screen = prepare(body, repo, budget=budget, source_complete=source_complete)
    locator = (
        {"response_id": response_id, "source_field": source_field or "/body"} if response_id else {}
    )
    return {
        "body_sha256": screen.body_sha256,
        "body_chars": len(body),
        "material_state": screen.material_state,
        "input_rule_version": screen.rule_version,
        "input_chars": screen.selected_chars,
        "omitted": [asdict(item) for item in screen.omitted],
        **({"body_source": locator} if locator and not screen.segments else {}),
        "segments": [
            {
                "id": s.segment_id,
                "kind": s.kind,
                "text": s.text,
                "start": s.start,
                "end": s.end,
                "sha256": s.sha256,
                **locator,
            }
            for s in screen.segments
        ],
    }


def archived_source_reader(directory, responses):
    """Read JSON fields by recorded response ID, checking the archived blob digest."""
    by_id = {raw.response_id: raw for raw in responses}

    @lru_cache(maxsize=32)
    def payload(response_id):
        return json.loads(read_blob(directory, by_id[response_id]))

    def read(response_id, pointer):
        value = payload(response_id)
        for part in pointer.split("/")[1:]:
            key = part.replace("~1", "/").replace("~0", "~")
            value = value[int(key)] if isinstance(value, list) else value[key]
        return value

    return read


def _archive_view(row, body, budget):
    locator = next(
        (s for s in row["segments"] if s.get("source_field", "").endswith("/body")),
        row.get("body_source", {}),
    )
    return {
        **row,
        **make_segments(
            body,
            row["record_id"].split(":")[2],
            budget,
            source_complete=True
            if row["material_state"] in COMPLETE_STATES or locator.get("source_field") == "/body"
            else None,
            response_id=locator.get("response_id"),
            source_field=locator.get("source_field"),
        ),
    }


def _has_omitted_evidence(row, body, cue):
    return any(
        item["reason"] == "over_budget" and cue.search(body[item["start"] : item["end"]])
        for item in row.get("omitted", ())
    )


def _citation(row, key, quote=None):
    segment = next((s for s in row["segments"] if s["id"] == key), None)
    if segment is None:
        return None
    start = segment["start"]
    if quote is None:
        quote = segment["text"]
    else:
        offset = segment["text"].find(quote)
        if offset < 0:
            return None
        start += offset
    return {
        "segment_id": key,
        "quote": quote,
        "start": start,
        "end": start + len(quote),
        "sha256": hashlib.sha256(quote.encode()).hexdigest(),
        **{k: segment[k] for k in ("response_id", "source_field") if k in segment},
    }


def _decision(
    row,
    *,
    verdict="uncertain",
    reason,
    outcome="judged",
    gap="",
    citation=None,
    object="",
    action="",
):
    return {
        "record_id": row["record_id"],
        "verdict": verdict,
        "reason": reason,
        "outcome": outcome,
        "gap": gap,
        "citations": [citation] if citation else [],
        "object": object,
        "action": action,
        "consequence": "",
        "input_sha256": digest(row),
        "material_state": row["material_state"],
        "input_rule_version": row["input_rule_version"],
    }


def _relevance(row, reply):
    answer = Relevance.model_validate(reply)
    if answer.verdict == "uncertain":
        return _decision(row, reason=answer.reason, gap=answer.reason)
    citation = _citation(row, answer.evidence)
    if not citation:
        raise ValueError("Missing or unknown evidence ID")
    if answer.verdict == "relevant" and not (answer.object.strip() and answer.action.strip()):
        raise ValueError("Relevant decision needs the actual object and action")
    if answer.verdict == "irrelevant" and answer.scope == "files":
        scope = row.get("file_scope", [])
        if answer.evidence in scope:
            decision = _decision(row, verdict="irrelevant", reason=answer.reason, citation=citation)
            decision["citations"] += [
                _citation(row, key) for key in scope if key != answer.evidence
            ]
            # The body can remain partial while the independently verified file scope
            # covers every actual change. Completeness here describes decision evidence.
            decision["material_state"] = "complete"
            return decision
    if answer.verdict == "irrelevant" and (
        row["material_state"] not in COMPLETE_STATES
        or citation.get("source_field", "").endswith("/patch")
    ):
        return _decision(row, reason=answer.reason, gap="排除依据仅覆盖部分改动")
    return _decision(
        row,
        verdict=answer.verdict,
        reason=answer.reason,
        citation=citation,
        object=answer.object,
        action=answer.action,
    )


def _verified_duplicate(row, prior, citation):
    if row["material_state"] not in COMPLETE_STATES:
        return False
    if prior["record_id"] == row["record_id"]:
        return bool(
            prior["head_sha"]
            and row.get("head_sha") == prior["head_sha"]
            and row["body_sha256"] == prior["body_sha256"]
        )
    repo, number = prior["record_id"].split(":")[2:]
    quote = citation["quote"]
    for match in BACKPORT.finditer(quote):
        target = quote[match.end() :].lstrip()
        if re.match(rf"https://github\.com/{re.escape(repo)}/pull/{number}\b", target):
            return True
        if row["record_id"].split(":")[2] == repo and re.match(rf"#{number}\b", target):
            return True
    return False


def _comparison(row, reply):
    answer = Comparison.model_validate(reply)
    priors = row["prior"]
    prior = next((item for item in priors if item["id"] == answer.prior), None)
    citation = _citation(row, answer.evidence)
    status, reason = answer.status, answer.reason
    if status in {"duplicate", "increment"} and not (prior and citation):
        raise ValueError("Comparison needs current and historical evidence")
    if status == "duplicate" and not _verified_duplicate(row, prior, citation):
        status, reason = "review", f"疑似已报道，尚需核对版本或回移植证据。{reason}"
    return {
        "status": status,
        "reason": reason,
        "evidence": citation,
        "prior_record_ids": [prior["record_id"]]
        if prior
        else [item["record_id"] for item in priors],
    }


def _aligned_comparison(row, reply):
    answer = AlignedComparison.model_validate(reply)
    priors = {item["id"]: item for item in row["prior"]}
    claims = []
    for claim in answer.claims:
        prior = priors.get(claim.prior)
        citation = _citation(row, claim.evidence, claim.quote)
        if not (citation and prior and claim.prior_quote in prior["summary"]):
            raise ValueError("Comparison requires verbatim current and prior excerpts")
        if claim.relation == "new" and not claim.delta.strip():
            raise ValueError("A new fact needs an explicit delta")
        claims.append((claim, prior, citation))

    status, reason = "review", answer.reason
    prior, citation = None, None
    if answer.status in {"increment", "new"}:
        novel = next((item for item in claims if item[0].relation == "new"), None)
        if novel:
            claim, prior, citation = novel
            if not row.get("history_incomplete") and (
                not row.get("body_already_reported")
                or citation.get("source_field", "").endswith("/patch")
            ):
                status, reason = answer.status, claim.delta
            else:
                reason = (
                    "当前正文与往期取材相同，需核对正文之外的版本证据"
                    if row.get("body_already_reported")
                    else "往期证据未完整纳入对照，需核对遗漏的报道"
                )
        else:
            reason = "逐条对照未确认有报道价值的新事实"
    elif answer.status == "duplicate":
        for claim, matched, evidence in claims:
            if claim.relation != "reported":
                continue
            prior, citation = matched, evidence
            if (
                not row.get("history_incomplete")
                and all(item[0].relation == "reported" for item in claims)
                and _verified_duplicate(row, prior, _citation(row, claim.evidence))
            ):
                status = "duplicate"
                break
        if status == "review":
            reason = "所对齐的事实已报道，需核对版本和其他改动"
    return {
        "status": status,
        "reason": reason,
        "evidence": citation,
        "prior_record_ids": list(
            dict.fromkeys(
                [prior["record_id"]] if prior else [item["record_id"] for item in priors.values()]
            )
        ),
    }


def _wire(row):
    result = {
        "title": row["title"],
        "state": row["material_state"],
        "segments": [{k: s[k] for k in ("id", "kind", "text")} for s in row["segments"]],
    }
    if "prior" in row:
        result["prior"] = [
            {k: item[k] for k in ("id", "record_id", "day", "summary")} for item in row["prior"]
        ]
    for key in (
        "file_scope",
        "body_already_reported",
        "history_incomplete",
        "shortlist_context",
        "mechanism_spans",
        "archived_head",
        "scope_options",
    ):
        if key in row:
            result[key] = row[key]
    if context := result.get("shortlist_context"):
        if (prior := context.get("prior")) and (evidence := prior.get("evidence")):
            result["shortlist_context"] = {
                **context,
                "prior": {
                    **prior,
                    "evidence": {
                        key: value for key, value in evidence.items() if key != "response_id"
                    },
                },
            }
    return result


def _batches(rows, limit):
    batch, size = [], 0
    for row in rows:
        weight = len(json.dumps(_wire(row), ensure_ascii=False).encode())
        if batch and (len(batch) >= limit or size + weight > MAX_INPUT_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(row)
        size += weight
    if batch:
        yield batch


def _write_json(path, data):
    # One file per immutable input. Readers never see a partially written checkpoint.
    temp = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


class CompactScreen:
    def __init__(self, config, directory, policy=POLICY):
        self.config, self.directory = config, Path(directory)
        self.inference = {k: v for k, v in asdict(config).items() if k != "longcat_native_tools"}
        self.calls = []
        self.cache_hits = 0
        self.validation_failures = []
        self.policy = policy

    def _call(self, batch, phase, prompt, *, context=None):
        by_id = {f"p{i}": row for i, row in enumerate(batch, 1)}
        payload = [{"id": k, **_wire(row)} for k, row in by_id.items()]
        if context is not None:
            payload = {"candidates": payload, "day_catalog": context}
        result, error = [], None
        budget = Budget("daily-editorial-screen", max_tokens=30_000, max_seconds=120)
        tokens_per_item = {
            "history": 650 if self.policy == POLICY_V2 else 175,
            "shortlist": 225,
            "shortlist-mechanism": 300,
        }.get(phase, 175)
        with LLMClient(
            replace(
                self.config,
                max_tokens=min(4000, 320 + tokens_per_item * len(batch)),
                timeout_seconds=90,
            ),
            roles={"research": RoleConfig(temperature=0, json_object=True)},
        ) as client:
            try:
                result = (
                    AgentHarness(client, max_retries=0)
                    .run_structured(
                        "research", prompt, json.dumps(payload, ensure_ascii=False), Reply, budget
                    )
                    .decisions
                )
            except (HarnessError, ValueError) as exc:
                error = str(exc)
            trace = list(client.trace.records)
        self.calls.extend({**entry, "phase": phase} for entry in trace)
        _write_json(
            self.directory / f"{phase}-call-{uuid4().hex}.json",
            {
                "input": payload,
                "records": {k: row["record_id"] for k, row in by_id.items()},
                "result": result,
                "trace": trace,
                "error": error,
                "phase": phase,
            },
        )
        ids = Counter(
            entry["id"]
            for entry in result
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
        )
        return {
            by_id[entry["id"]]["record_id"]: entry
            for entry in result
            if isinstance(entry, dict)
            and isinstance(entry.get("id"), str)
            and entry["id"] in by_id
            and ids[entry["id"]] == 1
        }

    def run(self, rows, phase, *, rules=None, context=None, retry=True):
        prompt, validate = rules or (relevance_prompt(self.policy), _relevance)
        if rules is None and phase == "history":
            prompt, validate = (
                (HISTORY_V2_PROMPT, _aligned_comparison)
                if self.policy == POLICY_V2
                else (HISTORY_PROMPT, _comparison)
            )
        # Bind the strict scope into both the call and its cache key, including
        # archive/blocker rechecks supplied through ``rules``.
        if PR_PERFORMANCE_POLICY not in prompt:
            prompt += PR_PERFORMANCE_POLICY
        decisions, remaining, paths = {}, [], {}
        retry_details = {}
        for row in rows:
            rid = row["record_id"]
            # A resumed archive assigns fresh response IDs to the same text.
            # Revalidate a saved model answer against this run's actual locators.
            key_parts = [self.policy, phase, prompt, self.inference, rid, _wire(row)]
            if context is not None:
                key_parts.append(context)
            key = digest(key_parts)
            path = self.directory / f"{phase}-item-{key}.json"
            paths[rid] = path
            if path.exists():
                saved_bytes = path.read_bytes()
                try:
                    raw = json.loads(saved_bytes)
                    decisions[rid] = validate(row, raw)
                except (KeyError, TypeError, ValueError) as exc:
                    content_digest = hashlib.sha256(saved_bytes).hexdigest()
                    quarantine = path.with_name(f"{path.stem}.invalid-{content_digest}.json")
                    if quarantine.exists():
                        if quarantine.read_bytes() != saved_bytes:
                            raise ValueError("Screening quarantine hash collision")
                        path.unlink()
                    else:
                        path.replace(quarantine)
                    failure = {
                        "phase": phase,
                        "attempt": 0,
                        "record_id": rid,
                        "kind": "invalid_cached_reply",
                        "detail": type(exc).__name__,
                        "quarantined_checkpoint": quarantine.name,
                    }
                    self.validation_failures.append(failure)
                    _write_json(path.with_suffix(".failed.json"), failure)
                else:
                    self.cache_hits += 1
                    continue
            remaining.append(row)
        limits = (3, 1) if phase == "history" and self.policy == POLICY_V2 else (MAX_BATCH, 5)
        for attempt, limit in enumerate(limits if retry else limits[:1], 1):
            retry = []
            for batch in _batches(remaining, limit):
                correction = ""
                if attempt > 1:
                    if phase.startswith("shortlist"):
                        correction = (
                            "\n重试校验未通过的条目。每项给出独立的判断，仅引用该项原文段 ID。"
                            "最多三个互不重复的证据 ID，优先保留直接支撑理由的证据。"
                            "理由只保留可观察的变化和影响判断的条件。"
                            "把百分比、耗时和前后计数留在引文中，例如“高并发仍有开销”。"
                        )
                    elif phase == "history" and self.policy == POLICY_V2:
                        correction = (
                            "\n重试上一轮未通过校验的对照。每条只提交最关键的一项事实。"
                            "evidence 和 prior 各用一个现有 ID。"
                            "quote 与 prior_quote 各复制对应段落中一小段连续原文，"
                            "保留原标点和换行，不拼接、不翻译。无法对齐时提交 review 和空 claims。"
                        )
                    elif validate is _relevance:
                        correction = (
                            "\n重试校验未通过的条目。每个候选 ID 在 decisions 数组中恰好出现一次。"
                            "有多段证据也只写一个判断，引用一个最直接的原文段。"
                        )
                    correction += "\n上一轮问题：" + json.dumps(
                        {
                            f"p{i}": retry_details[row["record_id"]]
                            for i, row in enumerate(batch, 1)
                        },
                        ensure_ascii=False,
                    )
                raw = (
                    self._call(batch, phase, prompt + correction, context=context)
                    if context is not None
                    else self._call(batch, phase, prompt + correction)
                )
                for row in batch:
                    rid = row["record_id"]
                    try:
                        decisions[rid] = validate(row, raw[rid])
                    except (KeyError, ValueError, ValidationError) as exc:
                        detail = (
                            "回执缺失或 ID 重复"
                            if isinstance(exc, KeyError)
                            else "; ".join(
                                f"{'.'.join(map(str, issue['loc']))}: {issue['msg']}"
                                for issue in exc.errors(include_input=False)
                            )
                            if isinstance(exc, ValidationError)
                            else str(exc)
                        )
                        retry_details[rid] = detail
                        self.validation_failures.append(
                            {
                                "phase": phase,
                                "attempt": attempt,
                                "record_id": rid,
                                "kind": "missing_reply"
                                if isinstance(exc, KeyError)
                                else "invalid_reply",
                                "detail": detail,
                                "model_reply": raw.get(rid),
                            }
                        )
                        retry.append(row)
                    else:
                        _write_json(paths[rid], raw[rid])
            remaining = retry
        return decisions


def _file_segment(raw, index, field, text, kind):
    return {
        "id": f"f{index}-{field}",
        "kind": kind,
        "text": text,
        "start": 0,
        "end": len(text),
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
        "response_id": raw.response_id,
        "source_field": f"/{index}/{field}",
    }


def _complete_patch(file, patch):
    # GitHub may return an excerpt. Compare the actual changed lines with the file totals.
    lines = patch.split("\n")
    return (
        lines[0].startswith("@@ ")
        and type(file.get("additions")) is int
        and type(file.get("deletions")) is int
        and sum(line.startswith("+") for line in lines) == file["additions"]
        and sum(line.startswith("-") for line in lines) == file["deletions"]
    )


def _add_file_evidence(row, files, raw, changed_files):
    scope = []
    paths = set()
    room = 2400
    complete = (
        type(changed_files) is int
        and 0 < changed_files == len(files)
        and raw.page_offset == 0
        and not raw.headers.get("link")
    )
    for index, file in enumerate(files):
        filename = file.get("filename") if isinstance(file, dict) else None
        if not isinstance(filename, str) or not filename or filename in paths:
            complete = False
            continue
        paths.add(filename)
        scope.append(_file_segment(raw, index, "filename", filename, "changed file"))
        status, previous = file.get("status"), file.get("previous_filename")
        if isinstance(previous, str) and previous:
            scope.append(_file_segment(raw, index, "previous_filename", previous, "renamed from"))
        non_runtime = filename.startswith(("docs/", "tests/")) and (
            status in ("added", "removed", "modified")
            or status == "renamed"
            and isinstance(previous, str)
            and previous.startswith(("docs/", "tests/"))
        )
        if non_runtime:
            continue
        patch = file.get("patch")
        if not isinstance(patch, str) or not patch.strip() or not room:
            complete = False
            continue
        excerpt = patch[:room]
        scope.append(_file_segment(raw, index, "patch", excerpt, f"patch {filename}"))
        room -= len(excerpt)
        complete &= (
            status in ("added", "removed", "modified")
            and previous is None
            and excerpt == patch
            and _complete_patch(file, patch)
        )
    if complete and sum(len(s["text"]) for s in scope) <= 5000:
        row["segments"].extend(scope)
        row["file_scope"] = [s["id"] for s in scope]
    else:
        row["segments"].extend(s for s in scope if s["kind"].startswith("patch "))


def review_row(collector, row, budget, request_limit, *, policy=POLICY):
    """Use one detail and, when needed, one page of file patches, through the shared archive."""
    _, _, repo, number = row["record_id"].split(":")
    path = f"/repos/{repo}/pulls/{number}"
    detail, raw = collector.http.get(path, page_offset=0)
    if not isinstance(detail, dict) or detail.get("number") != int(number):
        raise CollectionError("invalid_pr_shape", raw.response_id)
    body = detail.get("body") or ""
    if not isinstance(body, str):
        raise CollectionError("invalid_pr_shape", raw.response_id)
    rebuilt = {
        **row,
        **make_segments(body, repo, budget, source_complete=True, response_id=raw.response_id),
        "head_sha": (detail.get("head") or {}).get("sha"),
        "review_response_ids": [raw.response_id],
    }
    # Reassess added text or newly proven completeness before spending on files.
    if (
        rebuilt["segments"]
        and (
            rebuilt["input_chars"] > row["input_chars"]
            or (
                rebuilt["material_state"] in COMPLETE_STATES
                and row["material_state"] not in COMPLETE_STATES
            )
        )
        and (policy == POLICY or rebuilt["material_state"] in COMPLETE_STATES)
    ):
        return rebuilt, body
    if request_limit < 2:
        return rebuilt, body
    try:
        files, raw = collector.page(path + "/files", {"per_page": 100}, offset=0)
    except CollectionError as error:
        if policy == POLICY:
            raise
        rebuilt["file_error"] = error.code
        return rebuilt, body
    if not isinstance(files, list):
        raise CollectionError("invalid_list_shape", raw.response_id)
    rebuilt["review_response_ids"].append(raw.response_id)
    if policy == POLICY_V2:
        try:
            merged_at = timestamp(detail.get("merged_at"))
        except (AttributeError, TypeError, ValueError):
            merged_at = None
        merged_snapshot = (
            merged_at is not None
            and collector.request.window.contains(merged_at)
            and raw.captured_at >= merged_at
        )
        _add_file_evidence(
            rebuilt, files, raw, detail.get("changed_files") if merged_snapshot else None
        )
        return rebuilt, body
    room = 2400
    # A diff excerpt is positive evidence for an actual change. It cannot prove absence.
    for i, file in enumerate(files):
        patch = file.get("patch") if isinstance(file, dict) else None
        filename = file.get("filename") if isinstance(file, dict) else None
        if not isinstance(patch, str) or not patch or not isinstance(filename, str):
            continue
        if filename.startswith(("tests/", "docs/", ".github/", "benchmarks/")):
            continue
        quote = patch[: min(room, 900)]
        rebuilt["segments"].append(
            {
                "id": f"f{i}",
                "kind": f"patch {filename}",
                "text": quote,
                "start": 0,
                "end": len(quote),
                "sha256": hashlib.sha256(quote.encode()).hexdigest(),
                "response_id": raw.response_id,
                "source_field": f"/{i}/patch",
            }
        )
        room -= len(quote)
        if room <= 0:
            break
    return rebuilt, body


def _comparison_row(row, matches, policy):
    compared = {
        **row,
        "prior": [
            {
                "id": f"h{i}",
                **item.model_dump(mode="json"),
                "summary": item.summary[: 1800 if policy == POLICY_V2 else 650],
            }
            for i, item in enumerate(matches[:8] if policy == POLICY_V2 else matches, 1)
        ],
    }
    if policy == POLICY_V2:
        compared["history_incomplete"] = len(matches) > 8 or any(
            len(item.summary) > 1800 for item in matches
        )
        compared["body_already_reported"] = [
            item["id"]
            for item in compared["prior"]
            if item["record_id"] == row["record_id"] and item["body_sha256"] == row["body_sha256"]
        ]
    return compared


def recheck_runtime_exclusions(model, rows, decisions, history, *, bodies=None):
    """Read likely false negatives again using only evidence already in the plan."""
    proposals = []
    for row in rows:
        rid = row["record_id"]
        current = decisions[rid]
        if current["verdict"] != "irrelevant" or current["outcome"] != "judged":
            continue
        prior = history.get(rid, ())
        prior_changed = bool(prior) and not any(p.body_sha256 == row["body_sha256"] for p in prior)
        has_runtime_cue = any(RUNTIME_CUE.search(segment["text"]) for segment in row["segments"])
        body = (bodies or {}).get(rid, "")
        omitted_cue = _has_omitted_evidence(row, body, RUNTIME_CUE)
        if omitted_cue:
            row = _archive_view(row, body, 9000)
        if row["segments"] and (prior_changed or has_runtime_cue or omitted_cue):
            proposals.append((not (prior_changed or omitted_cue), row))
    proposals.sort(key=lambda pair: pair[0])
    checked = proposals[:MAX_REVIEW_ITEMS]
    answers = model.run(
        [row for _, row in checked], "runtime-recheck", rules=(RUNTIME_RECHECK_PROMPT, _relevance)
    )
    recovered = []
    for rid, answer in answers.items():
        if answer["verdict"] == "relevant" and answer["outcome"] == "judged":
            decisions[rid] = {
                **answer,
                "stage": "bounded_review",
                "attempt": decisions[rid].get("attempt", 1) + 1,
            }
            recovered.append(rid)
    # Rechecking an evidence-backed exclusion can only reopen it with a valid
    # positive decision. Record incomplete rechecks separately for replay.
    stopped = {
        row["record_id"]: "原文有待核对的运行变化，复核预算已用完"
        for _, row in proposals[MAX_REVIEW_ITEMS:]
    }
    unresolved = [row["record_id"] for _, row in checked if row["record_id"] not in answers]
    return {
        "eligible": [row["record_id"] for _, row in proposals],
        "checked": [row["record_id"] for _, row in checked],
        "results": answers,
        "recovered": recovered,
        "stopped": stopped,
        "unresolved": unresolved,
        "inputs": [row for _, row in checked],
    }


def run_editorial(
    rows,
    bodies,
    history,
    collector,
    config,
    directory,
    input_budget,
    *,
    policy=POLICY,
    shortlist=False,
):
    model = CompactScreen(config, directory, policy)
    visible = [row for row in rows if row["segments"]]
    results = model.run(visible, "initial")
    initial = {}
    for row in rows:
        rid = row["record_id"]
        if rid in results:
            initial[rid] = results[rid]
        elif not row["segments"]:
            initial[rid] = _decision(row, reason="没有可用正文", gap="需要 PR 详情或实际改动")
        else:
            initial[rid] = _decision(
                row, reason="初筛回执缺失或未通过校验", gap="screening_failed", outcome="failed"
            )
    final = {rid: decision.copy() for rid, decision in initial.items()}
    active = {row["record_id"]: row for row in rows}
    review_rows, review_log = [], []
    requests = 0
    ordered = rows
    if policy == POLICY_V2:
        # Spend the shared budget on unanswered relevance before expanding history context.
        ordered = sorted(rows, key=lambda row: initial[row["record_id"]]["verdict"] != "uncertain")
    for row in ordered:
        rid = row["record_id"]
        entry = initial[rid]
        if entry["outcome"] != "judged":
            continue
        needs_relevance = entry["verdict"] == "uncertain"
        needs_version = (
            entry["verdict"] == "relevant"
            and row["material_state"] not in COMPLETE_STATES
            and historical_matches(row, bodies[rid], history, policy)
        )
        if not (needs_relevance or needs_version):
            continue
        if len(review_log) >= MAX_REVIEW_ITEMS or requests >= MAX_REVIEW_REQUESTS:
            if needs_relevance:
                final[rid] = {**entry, "outcome": "budget_stopped"}
            continue
        previous = len(collector.http.responses)
        try:
            rebuilt, body = review_row(
                collector,
                row,
                max(input_budget, 5000),
                min(1 if needs_version else 2, MAX_REVIEW_REQUESTS - requests),
                policy=policy,
            )
        except CollectionError as error:
            review_log.append({"record_id": rid, "status": error.code})
        else:
            if needs_version and rebuilt["segments"]:
                active[rid] = rebuilt
                bodies[rid] = body
                review_log.append({"record_id": rid, "status": "history_material"})
            elif rebuilt["segments"] and (
                rebuilt["body_sha256"] != row["body_sha256"]
                or rebuilt["input_chars"] > row["input_chars"]
                or (
                    rebuilt["material_state"] in COMPLETE_STATES
                    and row["material_state"] not in COMPLETE_STATES
                )
                or rebuilt.get("file_scope")
                or any(s["kind"].startswith("patch ") for s in rebuilt["segments"])
            ):
                active[rid] = rebuilt
                bodies[rid] = body
                review_rows.append(rebuilt)
                review_log.append({"record_id": rid, "status": "reassess"})
            else:
                review_log.append(
                    {"record_id": rid, "status": rebuilt.get("file_error", "no_new_material")}
                )
        requests += len(collector.http.responses) - previous
    reviewed = model.run(review_rows, "bounded_review")
    for row in review_rows:
        rid = row["record_id"]
        if rid in reviewed:
            final[rid] = {**reviewed[rid], "stage": "bounded_review", "attempt": 2}
        else:
            final[rid] = {**initial[rid], "outcome": "failed"}

    runtime_recheck = None
    if policy == POLICY_V2:
        runtime_recheck = recheck_runtime_exclusions(
            model, active.values(), final, history, bodies=bodies
        )
        for row in runtime_recheck["inputs"]:
            if row["record_id"] in runtime_recheck["recovered"]:
                active[row["record_id"]] = row

    supplements, supplement_log = [], []
    if shortlist:
        for rid, row in active.items():
            if final[rid]["verdict"] != "relevant":
                continue
            body = bodies[rid]
            if not _has_omitted_evidence(row, body, VERIFICATION_CUE):
                continue
            rebuilt = _archive_view(row, body, 12_000)
            log = {"record_id": rid, "status": "archive_expanded"}
            if _has_omitted_evidence(rebuilt, body, VERIFICATION_CUE) and not row.get(
                "review_response_ids"
            ):
                if (
                    len(review_log) + len(supplement_log) >= MAX_REVIEW_ITEMS
                    or requests >= MAX_REVIEW_REQUESTS
                ):
                    log.update(
                        status="budget_stopped", reason="归档仍有未呈现的验证段，补采预算已用完"
                    )
                else:
                    previous = len(collector.http.responses)
                    try:
                        detail, detail_body = review_row(
                            collector,
                            rebuilt,
                            12_000,
                            min(2, MAX_REVIEW_REQUESTS - requests),
                            policy=policy,
                        )
                    except CollectionError as error:
                        log.update(status=error.code, reason="归档验证段仍不完整，补采失败")
                    else:
                        if detail["input_chars"] >= rebuilt["input_chars"] or detail.get(
                            "file_scope"
                        ):
                            rebuilt, body = detail, detail_body
                            log.update(
                                status="detail_or_diff", responses=detail["review_response_ids"]
                            )
                        else:
                            log.update(
                                status="no_new_material", reason="补采未取得更完整的验证材料"
                            )
                    requests += len(collector.http.responses) - previous
            supplement_log.append(log)
            if rebuilt["input_chars"] > row["input_chars"]:
                active[rid] = {**rebuilt, "verification_expanded": True}
                bodies[rid] = body
                supplements.append(active[rid])

    comparisons = []
    for rid, decision in final.items():
        if decision["verdict"] != "relevant":
            continue
        row = active[rid]
        matches = historical_matches(row, bodies[rid], history, policy)
        if matches:
            comparisons.append(_comparison_row(row, matches, policy))
        else:
            decision["report_selection"] = {
                "status": "new",
                "reason": "存在明确的推理改动，往期索引未匹配到已报道工作",
            }
    history_results = model.run(comparisons, "history")
    for row in comparisons:
        rid = row["record_id"]
        final[rid]["report_selection"] = history_results.get(rid) or {
            "status": "review",
            "reason": "往期对照未得到有效回执",
            "prior_record_ids": [item["record_id"] for item in row["prior"]],
        }
    if policy == POLICY_V2:
        prior_records = [prior for key in sorted(history) for prior in history[key]]
    else:
        prior_records = [history[key] for key in sorted(history)]
    return list(final.values()), {
        "initial_verdicts": list(initial.values()),
        "review": review_log,
        "review_responses": requests,
        "review_inputs": review_rows,
        "shortlist_inputs": supplements,
        "shortlist_evidence_review": supplement_log,
        **({"runtime_recheck": runtime_recheck} if runtime_recheck is not None else {}),
        **(
            {
                "history_inputs": [
                    {k: row[k] for k in ("record_id", "segments", "material_state", "body_sha256")}
                    for row in comparisons
                ]
            }
            if policy == POLICY_V2
            else {}
        ),
        "history_matches": {
            row["record_id"]: [item["record_id"] for item in row["prior"]] for row in comparisons
        },
        "history_sha256": digest([prior.model_dump(mode="json") for prior in prior_records]),
        "history_count": len(prior_records),
        "cache_hits": model.cache_hits,
        "calls": model.calls,
        "validation_failures": model.validation_failures,
    }
