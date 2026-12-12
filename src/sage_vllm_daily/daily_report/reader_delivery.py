"""Source-bound review of exactly the fields shown to the daily report reader."""

import re
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal
from html import unescape
from itertools import pairwise
from typing import Literal, NamedTuple

from pydantic import Field, StrictBool

from sage_vllm_daily.agents.research import (
    _canonical_chinese_quantity,
    _normalized_ratios,
    _numbers,
    _without_inexact_multipliers,
    exact_citation_quote,
)
from sage_vllm_daily.contracts.base import Contract, NonEmptyText
from sage_vllm_daily.daily_report.benchmark_scope import (
    configured_concurrency_conflict,
    missing_elapsed_output_scope,
    profiled_component_conflict,
    unbound_table_scope,
)
from sage_vllm_daily.daily_report.cache_benchmark_scope import cached_benchmark_scope
from sage_vllm_daily.daily_report.cache_recompute_scope import partial_cache_recompute_conflict
from sage_vllm_daily.daily_report.comparison_metrics import comparison_metric_scope
from sage_vllm_daily.daily_report.measurement_hints import (
    different_trial_repetitions,
    earlier_comparison_tables,
    inherited_table_revisions,
    measured_before_current_run,
)
from sage_vllm_daily.daily_report.merged_method import method_proof_issues
from sage_vllm_daily.daily_report.method_scope import parallel_scope_conflict
from sage_vllm_daily.daily_report.observed_comparisons import observed_comparison_issues
from sage_vllm_daily.daily_report.paper_relations import paper_relation_issues
from sage_vllm_daily.daily_report.prose import _ARCHITECTURE_NAME, _accelerator_singular
from sage_vllm_daily.daily_report.reader import (
    FIELDS,
    LIMITS,
    has_reader_reading,
    missing_execution_destination,
    reader_source_hash,
    repeated_effect,
)
from sage_vllm_daily.daily_report.runtime_settings import (
    _DECLARATION as _RUNTIME_DECLARATION,
)
from sage_vllm_daily.daily_report.runtime_settings import (
    retained_cache_weight_scope,
    runtime_setting,
)
from sage_vllm_daily.daily_report.serving_log import serving_throughput_conflict
from sage_vllm_daily.daily_report.startup_outcomes import (
    measured_startup_recovery,
    unconfirmed_startup_readiness,
)
from sage_vllm_daily.daily_report.trial_weight_scope import trial_weight_scope
from sage_vllm_daily.editorial.measurement_provenance import BEFORE_FINAL_REWORK, OTHER_REVISION
from sage_vllm_daily.operators.search.screen_input import measurement_comparisons
from sage_vllm_daily.review.profile import ReportProfile
from sage_vllm_daily.review.rules import (
    _ACCELERATOR_MODEL,
    _ACCELERATOR_PREFIX,
    _CARDINALS,
    _DEVICE_COUNT_UNIT,
    _DEVICE_HOUR_UNIT,
    _DEVICE_SUFFIX,
    _NAMED_ACCELERATOR,
    _canonical,
    _direction,
    _has_condition,
    _metric,
    _number_supported,
    _pair_supports,
    _pairs,
    _rounded,
    _table_cells,
    extract_numbers,
)
from sage_vllm_daily.review.rules import (
    _UNIT as _MEASUREMENT_UNIT,
)

_PERFORMANCE_COLUMN = re.compile(
    r"\b(?:TTFT|TPOT|ITL|throughput|latency|QPS|time per token)\b"
    r"|\b(?:toks?|tokens?|reqs?|requests?)/s\b|吞吐|延迟|时延|耗时",
    re.I,
)
_RESULT_COLUMN = re.compile(
    r"→|->|\b(?:baseline|before|after|change|delta)\b|基线|改动[前后]|变化量", re.I
)
_CACHE_WRITE = r"(?:KV(?:缓存)?|键值缓存)"
_OMITTED_REPLAY_WRITE = re.compile(
    rf"(?:去掉|取消|跳过|省去|裁剪)[^，。；]{{0,16}}{_CACHE_WRITE}写入(?=$|以|来)",
    re.I,
)
_RETAINED_BATCH_WRITE = re.compile(
    rf"(?:只|仅|仍|继续)(?:需|会)?写入(?:全批|整个批次)(?:的)?{_CACHE_WRITE}"
    rf"|(?:仍)?保留(?:全批|整个批次)(?:的)?{_CACHE_WRITE}写入",
    re.I,
)
_PAIR_VALUE = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_DECLINE_PERCENT = re.compile(
    rf"(?:下降|降低|减少|缩短|回落|降)(?:了)?\s*(?:大约|约|近)?\s*(?P<amount>{_PAIR_VALUE})\s*[%％]"
)
_PAIR_UNIT = r"(?:ns|[uµμ]s|ms|s|toks?/s|tokens?/s|reqs?/s|requests?/s|毫秒|微秒|秒)"
_PAIRED_READING = re.compile(
    rf"\s*(?P<before>{_PAIR_VALUE})\s*(?P<before_unit>{_PAIR_UNIT})?\s*(?:→|->)"
    rf"\s*(?P<after>{_PAIR_VALUE})\s*(?P<after_unit>{_PAIR_UNIT})?\s*"
    r"(?:\([+-]?\d+(?:\.\d+)?\s*%\))?\s*",
    re.I,
)
_EARLIER_BRANCH = re.compile(
    r"\b(?:before\s+(?:porting|rebasing)|pre[- ]port|earlier deployment branch)\b"
    r"|(?:移植|移入主线|合入主线|变基|内核修改|内核改动|评审修改|评审调整|代码修改)前"
    r"|(?:旧|早期|此前的|原)(?:部署|验证)分支|评审前(?:的)?(?:实现|版本|实测)",
    re.I,
)
_LIST_ITEM = re.compile(r"(?m)^(?:[-+*]|\d{1,2}[.)])[ \t]+")
_EARLIER_EXPERIMENT = re.compile(
    r"早于[^。！？；]{0,18}(?:改动|修改|变更|移植|变基|合入)"
    r"|(?:评审后|审阅后)[^。！？；]{0,8}(?:改动|修改)前"
    r"|(?:较早|早期)(?:的)?(?:实现|版本)(?:上的|上|的)(?:实测|实验|对照|测试)"
)
_ALTERNATE_BUILD_EXPERIMENT = re.compile(
    r"\b(?:arm|test|run|benchmark|measurement|experiment|validation)\b[^\r\n.!?]{0,65}"
    r"\b(?:ran|used|tested|measured|evaluated)\b[^\r\n.!?]{0,50}\bbackport(?:ed)?\b"
    r"|\b(?:measured|benchmarked|validated|tested|ran)\s+(?:on|against)\s+"
    r"(?:(?:our|the|an)\s+)?(?:internal|vendor|deployment)\s+branch\b"
    r"|\b(?:test|run|benchmark|validation)\s+used\s+(?:an?|the)\s+earlier\s+(?:checkout|revision|build)\b"
    r"|\b(?:test|run|benchmark|comparison|campaign)\s+used\s+(?:an?|the)\s+exact[- ]content\s+port\b",
    re.I,
)
_EARLIER_MEASUREMENT_TIMING = re.compile(
    r"\b(?:results?|measurements?|benchmarks?|readings?)\b[^\r\n.!?]{0,65}"
    r"\bpredate[sd]?\s+(?:this|the)\s+(?:update|rebase|revision)\b"
    r"|\b(?:measured|benchmarked|tested)\s+before\s+(?:the\s+)?(?:\w+\s+){0,3}"
    r"(?:width|stride|layout|padding|alignment|kernel|implementation)\s+was\s+"
    r"(?:aligned|changed|adjusted|fixed|updated)\b",
    re.I,
)
_MEASUREMENT_ADJUSTMENT = (
    r"(?:更新主线|同步主线|变基|宽度对齐|步长调整|布局调整|填充调整|内核修改|实现调整)"
)
_ALTERNATE_BUILD_CONTEXT = re.compile(
    r"回移(?:植|版|实现)?|回补(?:版|实现)|(?:旧版|较早版本|早期版本)上(?:复现|启用|运行|实测|[，,])"
    r"|[（(]\s*(?:较早|早期)(?:的)?(?:代码)?版本(?=[，,、）)])"
    r"|(?:测试|实验|验证|实测|读数|数据)(?:结果)?(?:来自|使用|基于)(?:了)?\s*"
    r"(?:较早|早期)(?:的)?(?:代码)?(?:版本|构建)"
    rf"|{_MEASUREMENT_ADJUSTMENT}(?:之前|前)(?:的)?(?:实测|测试|对照|测得|读数|数据|结果)"
    rf"|(?:实测|测试|对照|读数|数据|结果)[^。！？]{{0,12}}"
    rf"(?:早于{_MEASUREMENT_ADJUSTMENT}|(?:测于|采于|来自){_MEASUREMENT_ADJUSTMENT}(?:之前|前))"
    r"|(?:内部|厂商|(?:较早的?)?部署)分支|\bbackport(?:ed)?\b",
    re.I,
)
_MEASUREMENT_REFERENCE = re.compile(
    r"^(?:该|这组|这次|这轮|上述|前述)(?:组|次|轮)?(?:服务|端到端)?(?:实测|读数|数据|对照|验证|结果)"
)
_TABLE_REVISION_ZH = re.compile(
    r"(?:来自|基于|测于|采于|使用的是|对应)\s*(?:旧|较早|早期)(?:的)?(?:被测版本|版本|构建|基线|实现|提交)"
    r"|(?:旧|较早|早期)(?:的)?(?:被测版本|版本|构建|实现|提交)(?:上|下|中)"
    r"|(?:旧|较早|早期)(?:的)?(?:实测|运行)"
    r"|(?:后续(?:代码)?(?:修改|调整|改动)|重构|变基|更新)(?:之前|前)(?:的)?"
    r"(?:版本|构建|基线|实测|测试|对照|读数|数据|结果|(?:单机|服务)?基准|[，,])"
    r"|(?:该表|这张表)未(?:用|按|在)本次提交重跑"
)
_TABLE_REFERENCE = re.compile(
    r"^(?:该表|这张表|该项实测|这项实测|(?:这些|以上)(?:读数|实测结果|对照结果))"
)
_GROUP_READING_REFERENCE = re.compile(
    r"(?:这些|以上|上述|前述|这组|该组|整组|全组|各档|全部)(?:的)?"
    r"(?:读数|实测|对照|数据|结果)|(?:该表|这张表)"
)
_TRIAL_SOURCE = re.compile(r"^(?:该|这组)(?:结果|读数|数据|实测)来自(?=(?:单机|服务)?基准)")
_CURRENT_COMPARISON = re.compile(
    r"(?:在|基于|使用)(?:本次提交|当前提交|合入版本|最新实现)(?:上|中|的)"
    r"|(?:本次提交|当前提交|合入版本|最新实现)(?:的)?(?:实测|测试|对照)"
)
_BUILD_VERSION = re.compile(
    r"(?<![A-Za-z\d.])v?(\d+\.\d+\.\d+(?:-(?:rc|alpha|beta)[.\d]*)?)(?!\d|\.\d)", re.I
)
_SERVICE_RESULT = re.compile(r"服务(?:实测|测试|对照)|通过率|达标率|成功率|goodput|SLO", re.I)
_SERVICE_SCOPE = re.compile(
    r"服务|端到端|整机|请求(?:的)?(?:吞吐|耗时|延迟|时延)|首(?:字|词元)(?:等待|耗时|延迟|时延)"
    r"|(?:输出)?词元间隔|(?:每|逐)(?:输出)?词元(?:耗时|延迟|时延)"
    r"|\b(?:serving|e2e|TTFT|TPOT|ITL)\b",
    re.I,
)
_COMPONENT_SCOPE = re.compile(r"局部|算子|内核|写入耗时|单次(?:调用|复制)|单(?:组件|步)耗时")
_SAME_EXPERIMENT = re.compile(
    r"(?:同一(?:次|轮|场|套|组)?|同轮|同次)(?:服务|端到端)?(?:对照|测试|实测|实验|测量)"
    r"|同一(?:服务|实验|测试)(?:中|下|内)"
)
_TEST_WEIGHTS = re.compile(r"\b(?:dummy|synthetic|stub)[ -]weights?\b", re.I)
_TEST_WEIGHTS_ZH = re.compile(r"(?:替代|占位|测试|合成|模拟|虚拟|假)权重")
_MOCK_TRANSPORT = re.compile(r"\b(?:fake|mock(?:ed)?|stub|simulated) transport\b", re.I)
_MOCK_TRANSPORT_ZH = re.compile(
    r"模拟(?:的)?(?:传输|链路|搬运)|(?:传输|链路)(?:用|由|为|采用|是)?模拟"
)
_NO_CRASH_ONLY = re.compile(r"(?im)^[ \t]*no crash[.!]?[ \t]*(?=\r?$)")
_REQUEST_RESULT = re.compile(
    r"(?:请求|响应|答案|输出)[^。！？；]{0,12}(?:正常|成功|正确|顺利)(?:返回|生成|完成|输出)"
    r"|(?:正常|成功|正确|顺利)(?:返回|生成|输出)[^。！？；]{0,10}(?:响应|答案|结果)"
)
_OBSERVED_RESPONSE = re.compile(
    r"\b(?:returned|generated|produced) (?:a |an |the )?(?:valid |correct )?(?:response|answer|output)s?\b"
    r"|\b(?:requests?|responses?) (?:completed|succeeded|returned|matched)\b",
    re.I,
)
_TRIAL_OBSERVATION = re.compile(
    r"(?:测试|实验|实测|验证)(?:中|显示|表明|确认|发现|测得|完成|通过)"
    r"|(?:结果|输出|缓存块|逐项|逐字节)[^。！？；]{0,12}(?:一致|匹配)"
    r"|(?:完成|成功|正确)(?:了)?(?:请求|生成|返回|运行)|(?:未再|没有再)(?:崩溃|失败)"
)
_LOADING_AND_GENERATION = re.compile(
    r"(?:可|能|成功)(?:以|够)?加载(?:并|且|后)?(?:正常|成功)?生成"
    r"|加载(?:并|和|与)生成(?:均)?(?:成功|通过)"
)
_OBSERVED_LOADING_AND_GENERATION = re.compile(
    r"\b(?:loads?|loaded)\s+and\s+(?:generates?|generated)\b",
    re.I,
)
_PREFILL_TO_DECODE = re.compile(r"\bprefill\s+TP\s*\d+\s*(?:→|->|to)\s*decode\s+TP\s*\d+", re.I)
_BASELINE_TOPOLOGY_FAILURE = re.compile(
    r"\b(?:prefill\s+)?TP\s*(\d+)\s*(?:→|->|to)\s*(?:decode\s+)?TP\s*(\d+)\s+"
    r"(?:crashed|hung|failed) on (?:main|(?:the )?baseline)\b",
    re.I,
)
_PARALLELISM = (
    r"(?:端|侧)?(?:的)?\s*(?:(?:张量)?并行(?:度)?|TP)\s*(?:为|=)?\s*([0-9一二两三四五六七八九十]+)"
)
_DISPLAYED_BASELINE_TOPOLOGY = re.compile(
    r"(预填充|解码)"
    + _PARALLELISM
    + r"\s*(?:→|->|到|至|转向)\s*(预填充|解码)"
    + _PARALLELISM
    + r"[^。！？；]{0,20}(?:主线|基线|旧版|改动前|修复前)[^。！？；]{0,15}(?:崩溃|挂起|失败)",
    re.I,
)
_SEPARATE_ACCURACY = re.compile(
    r"\b(?:accuracy|quality|acceptance)\b[^\r\n.!?]{0,105}"
    r"\b(?:measured|evaluated|checked|tested)\s+(?:separately|in a separate (?:run|test|experiment))\b"
    r"|\bseparate\s+(?:accuracy|quality|acceptance)\s+(?:measurement|evaluation|test|run)\b"
    r"|(?:准确率|正确率|精度|接受率)[^。！？\r\n]{0,30}(?:另行|分别|单独)(?:测量|测试|评估|验证)",
    re.I,
)
_SEPARATE_WRITING = re.compile(
    r"(?:另行|分别|单独)(?:测量|测试|评估|验证|对照)|另(?:一次|一组|一轮)(?:实验|对照|测试)"
)
_ACCURACY = re.compile(r"准确率|正确率|精度|接受(?:长度|率)|\baccuracy\b", re.I)
_PERFORMANCE = re.compile(
    r"耗时|吞吐|延迟|时延|每(?:输出)?词元时间|首(?:字|词元)等待|\b(?:TTFT|TPOT|ITL)\b",
    re.I,
)
_BASELINE_BACKEND = re.compile(
    r"\b(?:baseline|control|stock)\b[^.\r\n]{0,30}\b(?:using|uses|used|runs? with|ran with)\s+"
    r"(?!the same\b|same\b|an? identical\b)[^.\r\n]{1,85}\bbackend\b",
    re.I,
)
_CANDIDATE_BACKEND = re.compile(
    r"\b(?:requires?|required)\b[^.\r\n]{1,85}\b(?:to be default|as the default)\b"
    r"|\b(?:candidate|patched|this PR)\b[^.\r\n]{0,25}\b(?:uses|used|runs? with|ran with)\b"
    r"[^.\r\n]{1,85}\bbackend\b",
    re.I,
)
_BACKEND_CHANGE_DISPLAY = re.compile(
    r"(?:同时|同步|一并|额外|还)[^。！？]{0,18}(?:换(?:用|成|了)|更换|切换|改用|变更)[^。！？]{0,22}后端"
    r"|(?:对照|两组|基线)[^。！？]{0,20}(?:使用|采用|用了|换了)(?:了)?不同(?:的)?[^。！？]{0,12}后端"
    r"|(?:基线|改动前)[^。！？]{0,32}后端[，,、；][^。！？]{0,30}(?:新|改动后)[^。！？]{0,28}后端"
    r"|后端[^。！？]{0,14}(?:同步|同时|一并|也)[^。！？]{0,8}(?:换了|更换|切换|改变)",
    re.I,
)
_BENCHMARK_ARM = re.compile(r"^(a|b|baseline|candidate|before|after|stock|patched)\s+(.+)$", re.I)
_ARM_ORDERS = (("a", "b"), ("baseline", "candidate"), ("before", "after"), ("stock", "patched"))
_ENUMERATED_RESULT = re.compile(
    r"(?P<condition>并发|批量)(?:数|大小)?\s*(?P<cases>\d+(?:\s*[、，]\s*\d+)+)"
    r"\s*(?:时|下)?(?:(?P<also>也)|都|均|反而)?(?:改善|变差|变慢|变长|变短|升高|降低|缩短|延长|上升|下降|提升)"
)
_BENCHMARK_CONDITIONS = {"并发": "concurrency", "批量": "batch size"}
_DEVICE = re.compile(
    rf"(?:(?<![A-Za-z0-9_.-])|(?<=\d[x-])){_ACCELERATOR_PREFIX}({_ARCHITECTURE_NAME.pattern}|{_ACCELERATOR_MODEL})"
    r"(?:(?![A-Za-z0-9_-]|\.[A-Za-z0-9_])|(?=[GNT]PUs?(?![A-Za-z0-9_]))|(?=-h(?:ours?|rs?)?\b))",
    re.I,
)
_DEVICE_PHRASE = re.compile(
    rf"(?<![A-Za-z0-9_.-]){_NAMED_ACCELERATOR}(?![A-Za-z0-9_-])|"
    rf"(?<![A-Za-z0-9_.])(?P<count>[+-]?{_PAIR_VALUE})[ \t]*"
    rf"(?:(?P<hours>{_DEVICE_HOUR_UNIT})|{_DEVICE_COUNT_UNIT})(?![A-Za-z0-9_])",
    re.I,
)
_DEVICE_COLUMN = rf"{_NAMED_ACCELERATOR}[ \t]*{_DEVICE_SUFFIX}"
_TEST_SCOPE_HEADER = re.compile(
    r"^(?:e2e|end[- ]to[- ]end|(?:tested|measured|testing) on|validation on)\b"
    r"|^[^.!?:]{1,90}\b(?:validation|test results|benchmark results)\b",
    re.I,
)
_MODEL_SCOPE_REFERENCE = re.compile(
    r"(?:仅|只)\s*(?:在|用|针对|覆盖|验证了?|测试了?|测了|评测了?)\s*(?:该|此|上述)模型"
)


class FieldReview(Contract):
    ok: StrictBool
    note: str = Field(default="", max_length=400)
    citations: list[NonEmptyText] = Field(default_factory=list, max_length=8)
    diagnostic_code: (
        Literal[
            "format",
            "binding",
            "evidence_gap",
            "fact_conflict",
            "number_mismatch",
            "overclaim",
            "condition_missing",
            "unsupported",
        ]
        | None
    ) = None


class FactDisplayBinding(Contract):
    display_ref: NonEmptyText
    citations: list[NonEmptyText] = Field(min_length=1, max_length=8)


class KeyFact(Contract):
    kind: Literal["result", "boundary"]
    present: StrictBool
    fact: NonEmptyText = Field(max_length=300)
    citations: list[NonEmptyText] = Field(min_length=1, max_length=8)
    display_quote: str = Field(default="", max_length=LIMITS["effects_and_limits"])
    display_refs: list[NonEmptyText] = Field(default_factory=list, max_length=3)
    display_bindings: list[FactDisplayBinding] = Field(default_factory=list, max_length=3)


class PriorClaimReview(Contract):
    disposition: Literal["removed", "corrected", "retained"]
    display_ref: NonEmptyText | None = None
    citations: list[NonEmptyText] = Field(default_factory=list, max_length=8)


class HeadlineActionReview(Contract):
    disposition: Literal["covered", "missing", "purpose", "unsupported"]
    method_refs: list[NonEmptyText] = Field(default_factory=list, max_length=8)
    citations: list[NonEmptyText] = Field(min_length=1, max_length=4)


class ReaderReview(Contract):
    fields: dict[str, FieldReview]
    key_facts: list[KeyFact] = Field(min_length=1, max_length=6)
    prior_claim_reviews: dict[str, PriorClaimReview] = Field(default_factory=dict)
    headline_action_reviews: dict[str, HeadlineActionReview] = Field(default_factory=dict)


class EvidenceFact(Contract):
    scope: Literal["behavior", "component", "serving"]
    fact: NonEmptyText = Field(max_length=300)
    citations: list[NonEmptyText] = Field(min_length=1, max_length=8)


class ReaderEvidence(Contract):
    result: EvidenceFact
    boundary: EvidenceFact | None


class CitationPatch(Contract):
    kind: Literal["result", "boundary"]
    # An empty list is the explicit, fail-closed "no supporting passage" result.
    citations: list[NonEmptyText] = Field(max_length=8)


class CitationRepair(Contract):
    repairs: list[CitationPatch] = Field(min_length=1, max_length=2)


class ReaderReviewProtocol(ValueError):
    """Stable diagnostic without model response text."""


def reanchor_evidence(citation, sources):
    """Fill absent offsets only for one exact occurrence in the named archive.

    Supplied offsets are authoritative: an invalid or partial locator is never
    repaired by guessing a different occurrence (including overlapping matches).
    """
    from sage_vllm_daily.daily_report.publication import EvidenceAnchor

    row = dict(citation)
    if "start" not in row and "end" not in row:
        text = sources.get(row.get("source_id"), "")
        quote = row.get("quote")
        if not isinstance(quote, str) or not quote.strip():
            raise ReaderReviewProtocol("evidence_gap")
        start = text.find(quote)
        if start < 0:
            raise ReaderReviewProtocol("evidence_gap")
        if text.find(quote, start + 1) >= 0:
            raise ReaderReviewProtocol("binding")
        row.update(start=start, end=start + len(quote))
    try:
        anchor = EvidenceAnchor.model_validate(row)
    except ValueError as error:
        raise ReaderReviewProtocol("binding") from error
    if not anchor.matches(sources):
        raise ReaderReviewProtocol("binding")
    return anchor.model_dump(mode="json")


def _validate_independent_display(anchors, fields, sources):
    """Each independent span carries its own exact, same-source evidence."""
    from sage_vllm_daily.daily_report.publication import DisplayAnchor

    seen, source_ids = set(), set()
    previous = (-1, -1)
    for row in anchors:
        try:
            anchor = DisplayAnchor.model_validate(
                {k: v for k, v in row.items() if k != "citations"}
            )
        except ValueError as error:
            raise ReaderReviewProtocol("binding") from error
        identity = (anchor.field, anchor.start, anchor.end)
        position = (FIELDS.index(anchor.field), anchor.start)
        if not anchor.matches(fields) or identity in seen or position <= previous:
            raise ReaderReviewProtocol("binding")
        previous = position
        if any(f == anchor.field and a < anchor.end and anchor.start < b for f, a, b in seen):
            raise ReaderReviewProtocol("binding")
        seen.add(identity)
        refs = row.get("citations", ())
        if not refs or not all(_source_anchor_is_valid(ref, sources) for ref in refs):
            raise ReaderReviewProtocol("evidence_gap")
        source_ids.update(ref["source_id"] for ref in refs)
        _validate_display_evidence(anchor.quote, refs, sources)
    if len(source_ids) != 1:
        raise ReaderReviewProtocol("reader_review_source_mismatch")


def _fact_displays(row):
    if "display_anchors" in row:
        return [(a["field"], a["quote"]) for a in row["display_anchors"]]
    return [(row.get("display_field"), row.get("display_quote"))]


def reader_key_facts(receipt):
    """Text of independently checked results and limits, without duplicate source material."""
    return list(
        dict.fromkeys((fact["kind"], fact["fact"]) for fact in receipt.get("key_facts", []))
    )


def _single_passage_groups(sources, catalog):
    passages = {}
    for ref, row in catalog.items():
        passages.setdefault(row["source_id"], []).append(ref)
    return {
        f"s{index}": refs[0]
        for index, source_id in enumerate(sources, 1)
        if len(refs := passages.get(source_id, ())) == 1
    }


def _bind_citations(citations, catalog, groups):
    refs = [groups.get(ref, ref) for ref in citations]
    if any(ref not in catalog for ref in refs):
        raise ReaderReviewProtocol("reader_review_unknown_span")
    return [catalog[ref] for ref in dict.fromkeys(refs)]


_HEADLINE_ACTION_BREAK = re.compile(
    r"(?<![合兼归吞汇拼拢])(?:并且?|同时|、)\s*(?="
    r"(?:在|将|把|跨|按|为|[先再后]|唤醒后)|"
    r"(?:新增|引入|支持|启用|禁用|停用|增加|补充|扩大|扩展|限制|收窄|"
    r"改用|改为|采用|切换|拆分|拆开|共享|复用|合并|融合|保留|恢复|修复|修正|"
    r"移除|删除|释放|卸载|注销|注册|校验|验证|清理|清空|转发|统一|减少|降低|消除|避免))"
)


def headline_action_clauses(title):
    """Flag explicit coordinated clauses for independent review, leaving purpose clauses intact."""
    clauses = [clause.strip() for clause in _HEADLINE_ACTION_BREAK.split(title)]
    if not 2 <= len(clauses) <= 4 or any(len(clause) < 4 for clause in clauses):
        return {}
    return {f"a{i}": clause for i, clause in enumerate(clauses, 1)}


def headline_method_passages(method):
    clauses = [value.strip() for value in re.split(r"[，；。！？]", method) if value.strip()]
    return {f"m{i}": clause for i, clause in enumerate(clauses, 1)}


def _bound_headline_reviews(clauses, decisions, method, catalog, groups):
    if decisions.keys() != clauses.keys():
        raise ReaderReviewProtocol("reader_review_headline_actions")
    method_passages = headline_method_passages(method)
    verdicts, used_refs = {}, set()
    for action, clause in clauses.items():
        decision = decisions[action]
        refs = set(decision.method_refs)
        if decision.disposition == "covered":
            if not refs or len(refs) != len(decision.method_refs) or refs - method_passages.keys():
                raise ReaderReviewProtocol("reader_review_headline_method_refs")
            if refs & used_refs:
                raise ReaderReviewProtocol("reader_review_headline_overlapping_refs")
            used_refs |= refs
        elif refs or (action == "a1" and decision.disposition == "purpose"):
            raise ReaderReviewProtocol("reader_review_headline_method_refs")
        verdicts[action] = {
            "clause": clause,
            "disposition": decision.disposition,
            "method_passages": {
                ref: method_passages[ref] for ref in method_passages if ref in refs
            },
            "citations": _bind_citations(decision.citations, catalog, groups),
        }
    return verdicts


def _unanchored_fact_numbers(fact, excerpts):
    fact, excerpts = _display_quantity_text(fact), _display_quantity_text(excerpts)
    missing = _numbers(fact) - _numbers(excerpts)
    missing_bytes = _byte_quantities(fact) - _byte_quantities(excerpts)
    if not missing:
        return missing_bytes
    declines = {
        number.value
        for number in extract_numbers(excerpts)
        if number.unit == "%" and number.value < 0
    }
    # Chinese prose expresses the sign in the verb, while a table can use −N%.
    for match in _DECLINE_PERCENT.finditer(fact):
        amount = match["amount"]
        if Decimal(amount.replace(",", "")).copy_negate() in declines:
            missing.difference_update(_numbers(amount))
    # Keep existing numeric-gap diagnostics stable. Once values bind, byte
    # dimensions must still agree; neither kind of mismatch can pass the binder.
    return missing or missing_bytes


def _fact_numbers_anchored(fact, excerpts):
    return _devices_anchored(fact, excerpts) and not _unanchored_fact_numbers(fact, excerpts)


def _byte_quantities(text):
    """Retain byte dimensions as well as values after count-scale normalization."""
    result = set()
    for match in re.finditer(
        rf"(?<![A-Za-z\d_.])([+-]?{_PAIR_VALUE})\s*"
        r"(?:(?P<prefix>[kKmMgGtT])(?P<binary>i)?B|B|bytes?|字节)(?![A-Za-z\d_])",
        text,
    ):
        power = "kmgt".index(match["prefix"].lower()) + 1 if match["prefix"] else 0
        value = Decimal(match[1].replace(",", "")) * (1024 if match["binary"] else 1000) ** power
        result.update("bytes:" + token for token in _numbers(format(value, "f")))
    return result


def _display_quantity_text(text, *, devices=None):
    # Identifier hyphens are not negative readings; Chinese/English count
    # scales express the same quantity (2.5 万 = 25 k = 25000).
    # Section/step labels identify prose, not measurements, in either notation.
    text = re.sub(
        r"第\s*[零〇一二两三四五六七八九十百\d]+\s*(?:章|节|步|项|条|段|次|轮|个|行)", "", text
    )
    digits = dict(zip("零〇一二两三四五六七八九", "001223456789", strict=True))

    def chinese(number):
        whole, point, fraction = number.partition("点")
        scale = 1
        if point and fraction and fraction[-1] in "千万亿":
            scale = {"千": 1000, "万": 10000, "亿": 100000000}[fraction[-1]]
            fraction = fraction[:-1]
        if point and (not fraction or any(char not in digits for char in fraction)):
            return None
        last_unit = max(
            (index for index, char in enumerate(whole) if char in "十百千万亿"), default=-1
        )
        if (
            last_unit >= 0
            and whole[last_unit] != "十"
            and whole[last_unit + 1 :]
            and "零" not in whole[last_unit + 1 :]
            and "〇" not in whole[last_unit + 1 :]
        ):
            return None  # Colloquial 一百二 is ambiguous; never invent its exact value.
        if all(char in digits for char in whole):
            value = "".join(digits[char] for char in whole)
        else:
            total = section = current = 0
            for char in whole:
                if char in digits:
                    current = int(digits[char])
                elif char in "十百千":
                    section += (current or 1) * {"十": 10, "百": 100, "千": 1000}[char]
                    current = 0
                else:
                    group_scale = {"万": 10000, "亿": 100000000}[char]
                    section += current
                    total = (
                        (total + section) * group_scale
                        if char == "亿"
                        else total + section * group_scale
                    )
                    section = current = 0
            value = str(total + section + current)
        value += "." + "".join(digits[char] for char in fraction) if point else ""
        return format(Decimal(value) * scale, "f")

    def quantity(match):
        number, unit = match["number"], match["unit"]
        suffix = text[match.end() :]
        if number in {"千", "万", "亿"} and re.search(r"\d[\d,.eE+-]*\s*$", text[: match.start()]):
            return match[0]  # The scale in 1.5 亿 belongs to the Arabic number.
        if (
            unit in {"个", "次", "台"}
            and number == "一"
            or unit == "次"
            and re.match(r"提交|启动|(?:时间|空间|计算)?复杂度", suffix)
            or unit == "个"
            and suffix.startswith("批次")
        ):
            return match[0]
        value = chinese(number)
        if value is None:
            return match[0]
        if unit == "成":
            value, unit = format(Decimal(value) * 10, "f"), "%"
        if re.fullmatch(_DEVICE_COUNT_UNIT, unit, re.I):
            unit = " " + unit  # Preserve the model until its count has been bound.
        return ("-" if match["sign"] else "") + value + unit

    text = re.sub(
        r"百分之([零〇一二两三四五六七八九十百千万亿点]+)",
        lambda match: (chinese(match[1]) + "%") if chinese(match[1]) is not None else match[0],
        text,
    )
    text = re.sub(
        r"([一二两三四五六七八九十])成([零〇一二两三四五六七八九])",
        lambda match: format(Decimal(chinese(match[1])) * 10 + Decimal(chinese(match[2])), "f")
        + "%",
        text,
    )

    def duration(match):
        def seconds(value):
            return value if value.isdigit() else chinese(value)

        minutes = seconds(match["minutes"])
        remainder = seconds(match["seconds"]) if match["seconds"] else "30"
        if minutes is None or remainder is None:
            return match[0]
        return f"{int(minutes) * 60 + int(remainder)}秒"

    clock_part = r"(?:\d+|[零〇一二两三四五六七八九十百千万亿]+)"
    text = re.sub(
        rf"(?<![数几上第.\d])(?P<minutes>{clock_part})\s*分(?:钟)?\s*"
        rf"(?:(?P<seconds>{clock_part})\s*秒钟?|半钟?)",
        duration,
        text,
    )

    text = re.sub(
        r"(?<![数几上负零〇一二两三四五六七八九十百千万亿点])(?P<sign>负?)(?P<number>[零〇一二两三四五六七八九十百千万亿点]+)\s*"
        rf"(?P<unit>{_DEVICE_HOUR_UNIT}|{_DEVICE_COUNT_UNIT}|[毫微纳]?秒钟?|分钟|小时|钟头|倍|成|[%％]|台|个|次|词元|令牌|请求|[千兆吉太]字节)",
        quantity,
        text,
        flags=re.I,
    )
    text = re.sub(r"(?<=[A-Za-z0-9_])(?<!\de)(?<!\dE)-(?=\d)", " ", text)
    text = re.sub(r"\bboth\b", "two", text, flags=re.I)
    text = re.sub(rf"\bsingle[ -]+(?={_DEVICE_COUNT_UNIT}\b)", "1 ", text, flags=re.I)
    text = re.sub(
        rf"(\d|\b(?:{'|'.join(_CARDINALS)}))-(?={_DEVICE_COUNT_UNIT}\b)",
        r"\1 ",
        text,
        flags=re.I,
    )
    text = re.sub(r"(?<=\d)\s*(?:个?百分点|percent(?:age\s+points?)?\b)", "%", text, flags=re.I)
    text = re.sub(
        rf"\b({'|'.join(_CARDINALS)})\b(?=\s+(?:{_DEVICE_COUNT_UNIT}|(?:milli|micro|nano)?seconds?|minutes?|hours?)\b)",
        lambda match: str(_CARDINALS[match[1].lower()]),
        text,
        flags=re.I,
    )

    def device_count(match):
        if match["count"] is None:
            # Keep unbound identifiers only during the device binding pass.
            return match[0] if devices is not None else " "
        if devices is not None:
            model = re.search(_ACCELERATOR_MODEL, match[0], re.I)
            model = _device_key(model[0]) if model else None
            unit = "device_hours" if match["hours"] else "device_count"
            devices.add((Decimal(match["count"].replace(",", "")), unit, model))
        return match["count"] + (" 卡时 " if match["hours"] else " 卡 ")

    # Bind the whole phrase before stripping identifiers such as RTX 4090 or
    # Ascend 910B, whose digits must never become bare counts or byte amounts.
    text = re.sub(
        rf"(?im)^[ \t]*({_DEVICE_COLUMN})[ \t]*[:=][ \t]*(\d+)[ \t]*\r?$",
        r"\2 \1",
        text,
    )
    text = _DEVICE_PHRASE.sub(device_count, text)
    if devices is not None:
        return text  # Unbound model names (e.g. 910B) must not be scaled as numbers.
    scales = {
        "千": 1000,
        "万": 10000,
        "亿": 100000000,
        "k": 1000,
        "K": 1000,
        "M": 1000000,
        "B": 1000000000,
    }

    def scaled(match):
        if match[2] == "B":
            suffix = text[match.end() :]
            byte_rate = re.match(r"\s*(?:/|per\b|bytes?\b|字节)", suffix)
            separated = bool(text[match.end(1) : match.start(2)])
            explicit_count = re.match(
                r"\s*(?:tokens?|parameters?|params?|samples?)\b", suffix, re.I
            )
            money = re.search(r"[$€£￥]\s*$", text[: match.start(1)])
            if byte_rate or (separated and not explicit_count and not money):
                return match[0]
        return format(Decimal(match[1].replace(",", "")) * scales[match[2]], "f")

    # Chinese nouns may directly follow a count, unlike Latin identifier suffixes.
    # Do not consume compound scales or idioms such as 万一/万岁 as a count unit.
    text = re.sub(
        rf"(?<![A-Za-z\d_.])([+-]?{_PAIR_VALUE})\s*([万亿])"
        r"(?![A-Za-z\d_.千万亿一能岁象众物事般幸])",
        scaled,
        text,
    )
    return re.sub(
        rf"(?<![A-Za-z\d_.])([+-]?{_PAIR_VALUE})\s*([千kKMB])(?![A-Za-z\d_]|\.[A-Za-z\d_])",
        scaled,
        text,
    )


def _display_quantity_matches(number, raw, *, decline=False, approximate=False):
    """Compare units and precision before rejecting any competing source quantity."""
    value = raw.value
    source_quantum = Decimal(10) ** -raw.decimal_places
    target_quantum = Decimal(10) ** -number.decimal_places
    if number.unit:
        dimension, base = _canonical(raw)
        target_dimension, _ = _canonical(number)
        if dimension != target_dimension:
            return False
        scale = _canonical(replace(number, value=Decimal(1)))[1]
        value = base / scale
        source_quantum *= _canonical(replace(raw, value=Decimal(1)))[1] / scale
    if decline and number.value > 0 and number.unit != "x":
        value = abs(value)
    return value == number.value or (
        source_quantum < target_quantum
        and (number.decimal_places > 0 or approximate)
        and _rounded(value, number)
    )


def _display_source_numbers(excerpts):
    """Read units declared next to a value, including runtime and log labels."""
    excerpts = re.sub(
        rf"(?m)\((?P<unit>{_MEASUREMENT_UNIT})\):[ \t]*(?P<amount>[+-]?{_PAIR_VALUE})[ \t]*\r?$",
        r"\g<amount> \g<unit>",
        excerpts,
        flags=re.I,
    )
    excerpts = _RUNTIME_DECLARATION.sub(
        lambda m: m["amount"].replace("_", "") + " " + m["unit"]
        if m["name"].endswith((f"_POLL_INTERVAL_{m['unit']}", f"_TIMEOUT_{m['unit']}"))
        else m[0],
        excerpts,
    )
    # A matching vLLM server launch and TP setting establish the single
    # tensor-parallel group size. A bare concurrency or batch count cannot.
    parallel_counts = set()
    for server in re.finditer(
        r"(?m)^[ \t]*vllm[ \t]+serve[ \t]+[^\r\n]*?--tensor-parallel-size(?:[ \t]+|=)"
        r"(\d+)(?=[ \t]*(?:--|\r?$))",
        excerpts,
    ):
        if re.search(rf"\bTP[ \t]*[:=][ \t]*{server[1]}\b", excerpts, re.I):
            parallel_counts.add(server.start(1))
    return [
        replace(n, unit="device_count") if n.start in parallel_counts and not n.unit else n
        for n in extract_numbers(excerpts)
    ]


_RATIO_CLAUSE = re.compile(
    r"[。；;，!！?？\n]|\.(?!\d)|,(?!\d)|\b(?:while|whereas|but|and)\b|(?=\bwith(?:out)?\b)|而|但|同时",
    re.I,
)
_RATIO_RANGE = re.compile(
    rf"(?<![\d.])([+]?{_PAIR_VALUE})\s*[x×倍]?\s*(?:[-–—~至到]|to)\s*"
    rf"([+]?{_PAIR_VALUE})\s*[x×倍]",
    re.I,
)
_RATIO_NEGATED = re.compile(
    r"\b(?:not|no|never|without|cannot|fail(?:s|ed)?\s+to)\b|n['’]t\b|未|没有|并非|不是|不曾|无法|不能",
    re.I,
)


@dataclass(frozen=True)
class _RatioContext:
    metric: str | None
    direction: int
    negated: bool
    qualified: bool
    interval: tuple[Decimal, Decimal] | None


def _ratio_context(text, number, exact):
    parts = _RATIO_CLAUSE.split(text[: number.start])
    before = parts[-1]
    after = _RATIO_CLAUSE.split(text[number.end :], maxsplit=1)[0]
    clause = before + number.raw + after
    profile = ReportProfile()
    # The reader expands SLO to 时延目标. A target used as a condition
    # ("under a tight SLO") does not label the measured ratio as latency.
    before = re.sub(r"(?:时延|延迟)目标下", "", before)
    metric = _metric(before, profile) or _metric(after, profile)
    # A configuration can separate a subject from its only predicate
    # ("Throughput with 8 GPUs increased 3x"). Never cross a prior result
    # or override a metric in the adjunct itself ("with 3x memory usage").
    if (
        not metric
        and len(parts) > 1
        and re.match(r"with(?:out)?\b", before, re.I)
        and _direction(before, None)
        and not _direction(parts[-2], None)
        and not any(n.unit == "x" for n in extract_numbers(parts[-2]))
    ):
        metric = _metric(parts[-2], profile)
    if re.search(r"首(?:字|词元| token )(?:延迟|时延|等待)", clause):
        metric = "ttft"
    elif re.search(r"每(?:个)?输出词元耗时", clause):
        metric = "tpot"
    direction = _direction(clause, metric)
    if re.search(
        r"\b(?:fell|fall\w*|declin\w*|slow\w*|degrad\w*|shrank|shrink\w*|smaller|"
        r"(?:went|goes?|going)\s+down|as\s+low\s+as)\b|回落|变慢|下跌|低于",
        clause,
        re.I,
    ):
        direction = -1
    elif not direction and re.search(
        r"\b(?:grew|rose|sped up|larger|more|greater|as high as)\b|增长|变快|增至", clause, re.I
    ):
        direction = 1
    interval = None
    for match in _RATIO_RANGE.finditer(clause):
        if match.start() <= len(before) < match.end():
            interval = (Decimal(match[1].replace(",", "")), Decimal(match[2].replace(",", "")))
            break
    qualified = not exact[number.start : number.end].strip() or bool(
        re.search(r"(?:约|近|最多|至少|不到|超过)\s*$", before)
    )
    return _RatioContext(
        metric, direction, bool(_RATIO_NEGATED.search(clause)), qualified, interval
    )


def _ratio_supported(number, text, source, *, approximate):
    wanted = _ratio_context(text, number, _without_inexact_multipliers(text, numeric=True))
    literals = [raw for raw in extract_numbers(source) if raw.unit == "x"]
    if not literals:
        return (
            not wanted.negated
            and not wanted.interval
            and _number_supported(number, text, [source], ReportProfile())
        )
    exact = _without_inexact_multipliers(source, numeric=True)
    contexts = [(raw, _ratio_context(source, raw, exact)) for raw in literals]
    # Only an independently labelled before/after pair can supply a missing
    # metric. Never retry a rejected literal through generic number matching.
    if (
        wanted.metric
        and not wanted.negated
        and not wanted.interval
        and all(ctx.metric != wanted.metric for _, ctx in contexts)
        and any(
            pair.metric == wanted.metric
            and _pair_supports(number, wanted.metric, wanted.direction, pair)
            for pair in _pairs(source, ReportProfile())
        )
    ):
        return True
    # Preserve unlabelled parallel magnitudes ("threefold and tenfold reductions").
    parallel = (
        len(contexts) > 1
        and all(ctx.metric is None for _, ctx in contexts)
        and [raw.value for raw in literals]
        == [n.value for n in extract_numbers(text) if n.unit == "x"]
    )
    supported = False
    for raw, observed in contexts:
        if wanted.metric and wanted.metric != observed.metric and not parallel:
            continue
        if wanted.interval != observed.interval or not _display_quantity_matches(
            number, raw, approximate=approximate
        ):
            continue
        if observed.negated != wanted.negated:
            return False
        if observed.qualified and not wanted.qualified and not wanted.interval:
            continue
        if observed.direction and wanted.direction and observed.direction != wanted.direction:
            return False
        if observed.direction < 0 and not wanted.direction and wanted.metric:
            return False
        supported = True
    return supported


def _device_key(model):
    model = re.sub(r"[ \t-]", "", model)
    return "device:" + _accelerator_singular(model).casefold()


def _device_keys(text):
    return {_device_key(match[1]) for match in _DEVICE.finditer(text)}


def _devices_anchored(text, excerpts):
    named = _device_keys(text)
    if not named:
        return True
    if not named <= _device_keys(excerpts):
        return False
    required, available = set(), set()
    remaining = _display_quantity_text(text, devices=required)
    # A classifier left next to a model after binding cannot be proved by
    # the identifier alone (e.g. an unrecognised vendor between the two).
    if re.search(
        rf"[\d零〇一二两三四五六七八九十百千万亿]\s*[张块颗]\s*(?!{_DEVICE_SUFFIX})"
        rf"(?:[A-Za-z]+|[\u4e00-\u9fff]{{1,4}})?[ \t]*{_NAMED_ACCELERATOR}(?![A-Za-z0-9_])",
        remaining,
        re.I,
    ):
        return False
    bound = {reading for reading in required if reading[2] is not None}
    if not bound:
        return True
    _display_quantity_text(excerpts, devices=available)
    if not bound <= available and "|" in excerpts:
        # A named table column binds only its own cells, never a neighbouring GPU.
        for row in _table_cells(excerpts, ReportProfile()):
            for heading, cell, _ in row:
                if cell.unit == "device_count" and re.fullmatch(_DEVICE_COLUMN, heading, re.I):
                    for model in _device_keys(heading):
                        available.add((cell.value, cell.unit, model))
    # Generic counts can still use tables and TP configurations in the unit
    # checker. A named count requires the same count on that exact model.
    return bound <= available


def _display_numbers_anchored(text, excerpts):
    if not _devices_anchored(text, excerpts):
        return False
    text = _display_quantity_text(_normalized_ratios(text))
    excerpts = _display_quantity_text(_normalized_ratios(excerpts))
    if _byte_quantities(text) - _byte_quantities(excerpts):
        return False
    readings = extract_numbers(text)
    reported = _display_source_numbers(excerpts)
    # Digits in identifiers (PP1, Qwen3, FP8) and conceptual prose counts
    # (两次提交) are not measured quantities. Hardware is checked separately.
    required = set().union(*(_numbers(n.raw) for n in readings))
    required.update(
        number
        for match in re.finditer(
            r"(?<![第负零〇一二两三四五六七八九十百千万亿点])"
            r"[数几上]?[负零〇一二两三四五六七八九十百千万亿点]+\s*(?:秒|倍|[%％]|台|卡|个|次)",
            text,
        )
        if not (
            match[0].endswith("次")
            and re.match(r"提交|启动", text[match.end() :])
            or match[0] in {"两个", "二个"}
            and text[match.end() :].startswith("批次")
            and len({n.raw for n in readings if _numbers(n.raw) <= _numbers(excerpts)}) >= 2
        )
        for number in _numbers(match[0])
    )
    missing = _unanchored_fact_numbers(text, excerpts) & required
    for number in readings:
        # A token set cannot distinguish "8 ms" from "8 GPUs". Bind each
        # measurement even when its digits already occur elsewhere in the source.
        dimension = _canonical(number)[0]
        measured = dimension in {"time", "device_count", "device_hours", "%", "x"}
        check_unit = measured or (
            number.unit and any(raw.value == number.value for raw in reported)
        )
        tokens = _numbers(number.raw) & missing if missing else set()
        if not check_unit and not tokens:
            continue
        clause = re.split(r"[。；;\n]", text[: number.start])[-1]
        decline = bool(re.search(r"下降|降低|减少|缩短|回落|降|少|差", clause))
        approximate = bool(re.search(r"(?:约|大约|近)\s*$", clause))
        if dimension == "x":
            if not _ratio_supported(number, text, excerpts, approximate=approximate):
                return False
            missing.difference_update(tokens)
        elif any(
            _display_quantity_matches(number, raw, decline=decline, approximate=approximate)
            for raw in reported
        ) or (measured and _number_supported(number, text, [excerpts], ReportProfile())):
            missing.difference_update(tokens)
        elif check_unit:
            return False
    # An approximate magnitude is not an invented exact count: a source's
    # measured hundreds of seconds supports 数百秒, but never an exact 100 s.
    if re.search(r"[数几上]百\s*秒", text) and any(
        n.unit == "s" and 100 <= n.value < 1000 for n in reported
    ):
        missing.discard("approx:hundreds")
    return not missing


def _validate_display_evidence(text, citations, sources):
    """Check quantities/devices against only the exactly cited source archives.

    A passage can inherit its device or another sentence's result from the
    same archive. Uncited archives never supply missing numbers or devices.
    """
    if not citations or not all(_source_anchor_is_valid(ref, sources) for ref in citations):
        raise ReaderReviewProtocol("evidence_gap")
    excerpts = "\n".join(sources[sid] for sid in dict.fromkeys(r["source_id"] for r in citations))
    if not _devices_anchored(text, excerpts):
        raise ReaderReviewProtocol("fact_conflict")
    if not _display_numbers_anchored(text, excerpts):
        raise ReaderReviewProtocol("number_mismatch")


def _bind_fact_metric(text, citations, catalog, *, preserve=False):
    issue = comparison_metric_scope(text, catalog)
    if issue is None:
        return text
    if preserve or issue.normalized_fact is None or len(issue.normalized_fact) > 300:
        raise ReaderReviewProtocol("reader_review_metric_fact")
    citations.extend(ref for ref in issue.citations if ref not in citations)
    return issue.normalized_fact


def bind_reader_evidence(reply, sources, *, catalog):
    evidence = ReaderEvidence.model_validate(reply)
    if evidence.boundary is not None and evidence.result.fact == evidence.boundary.fact:
        raise ReaderReviewProtocol("reader_evidence_duplicate_fact")
    facts = []
    groups = _single_passage_groups(sources, catalog)
    for kind in ("result", "boundary"):
        fact = getattr(evidence, kind)
        if fact is None:
            continue
        citations = _bind_citations(fact.citations, catalog, groups)
        text = _bind_fact_metric(fact.fact, citations, catalog)
        if not _fact_numbers_anchored(text, "\n".join(ref["quote"] for ref in citations)):
            raise ReaderReviewProtocol("reader_evidence_unanchored_number")
        facts.append({"kind": kind, "scope": fact.scope, "fact": text, "citations": citations})
    return {"source_sha256": reader_source_hash(sources), "key_facts": facts}


def _citation_repair_hints(missing, fact, catalog, *, limit=5):
    """Cover distinct missing numbers before spending hints on repeated common values."""
    tokens = set(re.findall(r"[a-z][a-z0-9_-]*", fact.lower()))
    candidates = []
    for index, (ref, locator) in enumerate(catalog.items()):
        quote = _display_quantity_text(locator["quote"])
        covered = missing.intersection(
            _numbers(quote) | _byte_quantities(quote) | _device_keys(locator["quote"])
        )
        if covered:
            words = set(re.findall(r"[a-z][a-z0-9_-]*", locator["quote"].lower()))
            candidates.append((ref, covered, len(tokens & words), index))
    selected, uncovered = {}, set(missing)
    while candidates and len(selected) < limit:
        best = max(
            candidates, key=lambda row: (len(row[1] & uncovered), row[2], len(row[1]), -row[3])
        )
        selected[best[0]] = _diagnostic_numbers(best[1])
        uncovered -= best[1]
        candidates.remove(best)
    return selected, _diagnostic_numbers(uncovered)


def _diagnostic_numbers(values):
    # The existing correction prompt displays identifier digits as hints.
    # Match the full device identity first, never a bare count or another model.
    labels = {
        label
        for key in values
        for label in (re.findall(r"\d+", key) if key.startswith("device:") else [key])
    }
    # The binder uses canonical identities (e.g. 8E+1). Show ordinary hardware
    # capacities as printed in papers, without expanding arbitrary exponents.
    return sorted(
        format(Decimal(value), "f")
        if re.fullmatch(r"-?\d(?:\.\d+)?E\+(?:[1-9]|1[0-2])", value)
        else value
        for value in labels
    )


def reader_evidence_number_gaps(reply, sources, *, catalog):
    """Describe failed numeric bindings; never add a citation or change a fact."""
    evidence = ReaderEvidence.model_validate(reply)
    groups = _single_passage_groups(sources, catalog)
    gaps = []
    for kind in ("result", "boundary"):
        fact = getattr(evidence, kind)
        if fact is None:
            continue
        try:
            refs = _bind_citations(fact.citations, catalog, groups)
        except ReaderReviewProtocol:
            continue
        excerpts = "\n".join(ref["quote"] for ref in refs)
        missing = _unanchored_fact_numbers(fact.fact, excerpts)
        missing.update(_device_keys(fact.fact) - _device_keys(excerpts))
        if missing:
            hints, unhinted = _citation_repair_hints(missing, fact.fact, catalog)
            gaps.append(
                {
                    "kind": kind,
                    "missing_numbers": _diagnostic_numbers(missing),
                    "citations": fact.citations,
                    **(
                        {"candidate_citations": list(hints), "candidate_number_matches": hints}
                        if hints
                        else {}
                    ),
                    **({"unhinted_numbers": unhinted} if unhinted else {}),
                }
            )
    return gaps


def bind_reader_citation_repair(reply, previous, sources, *, catalog):
    """Repair only citations on facts with diagnosed numeric gaps, then rebind all facts."""
    try:
        repair = CitationRepair.model_validate(reply)
    except ValueError:
        raise ReaderReviewProtocol("reader_citation_repair_shape") from None
    required = {
        gap["kind"] for gap in reader_evidence_number_gaps(previous, sources, catalog=catalog)
    }
    if (
        not required
        or len(repair.repairs) != len(required)
        or {r.kind for r in repair.repairs} != required
    ):
        raise ReaderReviewProtocol("reader_citation_repair_scope")
    if any(not row.citations for row in repair.repairs):
        raise ReaderReviewProtocol("reader_evidence_unrepairable")
    patched = ReaderEvidence.model_validate(previous).model_dump()
    for row in repair.repairs:
        refs = list(dict.fromkeys([*patched[row.kind]["citations"], *row.citations]))
        if len(refs) > 8:
            raise ReaderReviewProtocol("reader_citation_repair_budget")
        patched[row.kind]["citations"] = refs
    try:
        return bind_reader_evidence(patched, sources, catalog=catalog)
    except ReaderReviewProtocol as error:
        # Preserve this exact rejected candidate for bounded offline diagnostics.
        # The original exception code and all citation/fact guards remain unchanged.
        error._reader_evidence_candidate = patched
        raise


def validate_reader_evidence(evidence, sources):
    """Revalidate a stored plan before either drafting or independently reviewing it."""
    if not isinstance(evidence, dict) or evidence.get("source_sha256") != reader_source_hash(
        sources
    ):
        raise ReaderReviewProtocol("reader_evidence_plan_source_mismatch")
    facts = evidence.get("key_facts")
    if (
        not isinstance(facts, list)
        or not 1 <= len(facts) <= 3
        or any(not isinstance(fact, dict) for fact in facts)
        or any(not isinstance(fact.get("fact"), str) for fact in facts)
        or sum(fact.get("kind") == "result" for fact in facts) != 1
        or any(fact.get("kind") not in {"result", "boundary"} for fact in facts)
        or len({fact.get("fact") for fact in facts}) != len(facts)
    ):
        raise ReaderReviewProtocol("reader_evidence_plan_shape")
    _, catalog = review_passages(sources)
    bound = []
    for fact in facts:
        refs = []
        try:
            citations = fact["citations"]
            if not isinstance(citations, list) or not 1 <= len(citations) <= 8:
                raise ValueError("Missing evidence citations")
            for citation in citations:
                if not _source_anchor_is_valid(citation, sources):
                    raise ValueError("Evidence citation does not match original text")
                ref = f"validated-{len(catalog) + 1}"
                catalog[ref] = citation
                refs.append(ref)
            if "scope" not in fact and evidence.get("scope") == "prior_reader_review":
                # Historical source-bound review receipts predate the per-fact
                # scope field. Validate their anchors without inventing a scope.
                text = _bind_fact_metric(fact["fact"], citations, catalog, preserve=True)
                if not _fact_numbers_anchored(text, "\n".join(ref["quote"] for ref in citations)):
                    raise ValueError("Evidence numbers do not match cited original text")
                checked = dict(fact)
            else:
                checked = bind_reader_evidence(
                    {
                        "result": {"scope": fact["scope"], "fact": fact["fact"], "citations": refs},
                        "boundary": None,
                    },
                    sources,
                    catalog=catalog,
                )["key_facts"][0]
        except (KeyError, TypeError, ValueError) as error:
            raise ReaderReviewProtocol("reader_evidence_plan_binding") from error
        bound.append({**checked, "kind": fact["kind"]})
    return {
        "source_sha256": evidence["source_sha256"],
        "key_facts": bound,
        **({"scope": evidence["scope"]} if "scope" in evidence else {}),
    }


def _supported_display(kind, fact, quote, fields):
    quote = quote.strip()
    if len(quote) < 6:
        return None
    # Explicit pass/fail counts cannot be credited to an unrelated result sentence.
    counts = re.findall(
        r"(?<![\d.])(\d+)\s*/\s*(\d+)(?=\s*(?:[个项条例组]|cases?\b|[（(、，。]|$))", fact, re.I
    )
    if counts:
        displayed_numbers = _numbers(quote)
        if any(not _numbers("/".join(pair)) <= displayed_numbers for pair in counts):
            return None
    separate = r"(?i)(?:另一套|另一组|另行)[^。！？；]{0,18}(?:服务|实验|测试|配置|serve|benchmark)"
    if kind == "boundary" and re.search(separate, fact) and _SAME_EXPERIMENT.search(quote):
        return None
    # A build-provenance qualification cannot be credited to an unrelated caveat.
    provenance = r"(?i)\bnightly\b|夜间构建|二进制.{0,10}(?:叠加|未重建|未重新编译)|未从.{0,12}(?:重建|重新构建)"
    if kind == "boundary" and re.search(provenance, fact) and not re.search(provenance, quote):
        return None
    if _EARLIER_BRANCH.search(fact) and not (
        _EARLIER_BRANCH.search(quote) or _EARLIER_EXPERIMENT.search(quote)
    ):
        return None
    locations = (
        ("effects_and_limits",)
        if kind == "result"
        else ("effects_and_limits", "optimization", "problem")
    )
    for field in locations:
        try:
            return field, exact_citation_quote(quote, fields[field])
        except ValueError:
            continue
    return None


def _drops_retained_replay_write(fields):
    title, method = fields["title_zh"], fields["optimization"]
    return (
        "重放" in title
        and "重放" in method
        and _OMITTED_REPLAY_WRITE.search(title)
        and _RETAINED_BATCH_WRITE.search(method)
    )


def _omits_experiment_version(fact, display, citations):
    if _EARLIER_BRANCH.search(display) or _EARLIER_EXPERIMENT.search(display):
        return False
    if _EARLIER_BRANCH.search(fact) or _EARLIER_EXPERIMENT.search(fact):
        return True
    earlier = [ref["quote"] for ref in citations if OTHER_REVISION.search(ref["quote"])]
    if not earlier:
        return False

    def readings(text):
        return {(abs(number.value), number.unit) for number in extract_numbers(text) if number.unit}

    displayed = readings(display)
    if displayed and len(earlier) == len(citations):
        return True
    # Extra background citations cannot hide a pair of readings found only in the older test.
    earlier_values = readings("\n".join(earlier))
    other_values = readings(
        "\n".join(ref["quote"] for ref in citations if ref["quote"] not in earlier)
    )
    return len((displayed & earlier_values) - other_values) >= 2


def _mixes_separate_experiments(display, citations):
    if not any(describes_separate_evaluation(ref["quote"]) for ref in citations):
        return False
    return any(
        _SAME_EXPERIMENT.search(sentence)
        and _ACCURACY.search(sentence)
        and _PERFORMANCE.search(sentence)
        and not _SEPARATE_WRITING.search(sentence)
        for sentence in re.split(r"[。！？\n]", display)
    )


def describes_separate_evaluation(text):
    """Identify original conditions that distinguish quality runs from performance runs."""
    return bool(_SEPARATE_ACCURACY.search(text))


def describes_limited_runtime(text):
    return bool(
        _TEST_WEIGHTS.search(text) or _MOCK_TRANSPORT.search(text) or _NO_CRASH_ONLY.search(text)
    )


def _uses_scoped_trial(display, excerpts, marker):
    if not marker.search(excerpts):
        return False

    def readings(text):
        return {(abs(item.value), item.unit) for item in extract_numbers(text) if item.unit}

    # A citation can include adjacent bullets for separate trials. Carry a scope
    # condition only if the displayed values use that trial or cannot be separated.
    starts = [0, *(match.start() for match in _LIST_ITEM.finditer(excerpts)), len(excerpts)]
    scoped, separate = set(), set()
    for start, end in pairwise(starts):
        block = excerpts[start:end]
        (scoped if marker.search(block) else separate).update(readings(block))
    displayed = readings(display)
    if not displayed and not _TRIAL_OBSERVATION.search(display):
        if not _LOADING_AND_GENERATION.search(display):
            return False
        observed = [
            line for line in excerpts.splitlines() if _OBSERVED_LOADING_AND_GENERATION.search(line)
        ]
        return bool(observed) and all(marker.search(line) for line in observed)
    return not (displayed & separate) or bool(displayed & (scoped - separate))


def _runtime_scope_issues(display, citations):
    excerpts = "\n".join(ref["quote"] for ref in citations)
    issues = []
    if _uses_scoped_trial(display, excerpts, _TEST_WEIGHTS) and not _TEST_WEIGHTS_ZH.search(
        display
    ):
        issues.append("这组设备验证使用替代权重。保留结果时交代权重和运行路径的范围。")
    if _uses_scoped_trial(display, excerpts, _MOCK_TRANSPORT) and not _MOCK_TRANSPORT_ZH.search(
        display
    ):
        issues.append("原文使用真实缓存张量和模拟传输。请明确传输是模拟的。")
    if (
        _NO_CRASH_ONLY.search(excerpts)
        and _REQUEST_RESULT.search(display)
        and not _OBSERVED_RESPONSE.search(excerpts)
    ):
        issues.append("当前记录只说未再崩溃。请写这一观察结果，删除没有原文支撑的请求返回结论。")
    if match := _incorrect_baseline_topology(display, excerpts):
        _, _, failing_topologies = match
        supported = "或".join(
            f"预填充并行 {p} 到解码并行 {d}" for p, d in sorted(failing_topologies)
        )
        issues.append(f"原文的主线故障发生在{supported}。请核对两端角色与并行度。")
    return issues


def _incorrect_baseline_topology(display, excerpts):
    failing_topologies = {
        (prefill, decode)
        for line in excerpts.splitlines()
        if _PREFILL_TO_DECODE.search(line)
        for prefill, decode in _BASELINE_TOPOLOGY_FAILURE.findall(line)
    }
    if not failing_topologies:
        return None
    for match in _DISPLAYED_BASELINE_TOPOLOGY.finditer(display):
        first, left, second, right = match.groups()
        left = left if left.isdecimal() else _canonical_chinese_quantity("", left)
        right = right if right.isdecimal() else _canonical_chinese_quantity("", right)
        pair = (left, right) if first == "预填充" else (right, left)
        if first != second and pair not in failing_topologies:
            return match, pair, failing_topologies
    return None


def correct_runtime_scope(fields, receipt):
    """Restore explicit test conditions and reversed directions in bound display text."""
    effect = "effects_and_limits"
    sentences, _ = display_passages(fields)
    complete = {item["text"] for item in sentences.values() if item["field"] == effect}
    backend_sentence = receipt.get("fields", {}).get(effect, {}).get("joint_backend_sentence")
    if backend_sentence in complete and fields[effect].count(backend_sentence) == 1:
        qualified = backend_sentence
        if qualified[-1] not in "。！？":
            qualified += "。"
        qualified += "这组对照同时更换了注意力后端。"
        return {**fields, effect: fields[effect].replace(backend_sentence, qualified, 1)}
    corrections = {}
    for fact in receipt["key_facts"]:
        if fact.get("display_field") != effect:
            continue
        quote = fact["display_quote"]
        if fields[effect].count(quote) != 1:
            continue
        excerpts = "\n".join(citation["quote"] for citation in fact["citations"])
        replacement = quote
        mistake = _incorrect_baseline_topology(quote, excerpts)
        if mistake and len(mistake[2]) == 1:
            match, pair, ((prefill, decode),) = mistake
            if pair == (decode, prefill):
                suffix = quote[match.end(4) :]
                gap = " " if re.match(r"[\u3400-\u9fff]", suffix) else ""
                replacement = (
                    quote[: match.start()]
                    + f"预填充并行 {prefill} 到解码并行 {decode}{gap}"
                    + suffix
                )
        if (
            quote.count("单元测试") == 1
            and "真实传输" not in quote
            and not _MOCK_TRANSPORT_ZH.search(quote)
            and _uses_scoped_trial(quote, excerpts, _MOCK_TRANSPORT)
        ):
            replacement = replacement.replace("单元测试", "使用模拟传输的单元测试", 1)
        if (
            quote in complete
            and not re.search(r"真实权重|生产权重|单元测试", quote)
            and not _TEST_WEIGHTS_ZH.search(quote)
            and _uses_scoped_trial(quote, excerpts, _TEST_WEIGHTS)
        ):
            replacement = "使用替代权重时，" + replacement
        if quote == replacement:
            continue
        start = fields[effect].index(quote)
        span = (start, start + len(quote))
        if span in corrections and corrections[span] != replacement:
            return None
        corrections[span] = replacement
    spans = sorted(corrections)
    if not spans or any(left[1] > right[0] for left, right in pairwise(spans)):
        return None
    revised = fields[effect]
    for start, end in reversed(spans):
        revised = revised[:start] + corrections[start, end] + revised[end:]
    return {**fields, effect: revised}


def describes_alternate_build_experiment(text):
    """Identify an experiment explicitly run on a separate build."""
    return bool(
        _ALTERNATE_BUILD_EXPERIMENT.search(text) or _EARLIER_MEASUREMENT_TIMING.search(text)
    )


def _display_with_experiment_scope(quote, effect):
    """Allow the next sentence to name the build for the same displayed measurement."""
    sentences = re.findall(r"[^。！？]+[。！？]?", effect)
    literal = quote.rstrip("。！？")
    matches = [
        index for index, text in enumerate(sentences) if text.strip().rstrip("。！？") == literal
    ]
    if len(matches) != 1 or matches[0] + 1 == len(sentences):
        return quote
    following = sentences[matches[0] + 1].strip()
    if _MEASUREMENT_REFERENCE.match(following) and not has_reader_reading(following):
        return quote + following
    return quote


def _omits_alternate_build_scope(fact, display, citations):
    notes = [
        ref["quote"] for ref in citations if describes_alternate_build_experiment(ref["quote"])
    ]
    if version := _named_alternate_build(fact, notes):
        return version not in _BUILD_VERSION.findall(display.casefold())
    if _ALTERNATE_BUILD_CONTEXT.search(display):
        return False
    return bool(notes) and (
        bool(_ALTERNATE_BUILD_CONTEXT.search(fact))
        or bool(_SERVICE_RESULT.search(display))
        or (len(notes) == len(citations) and bool(_PERFORMANCE.search(display)))
    )


def _named_alternate_build(fact, notes):
    # A cited experiment can mention several dependencies. Require a single shared version.
    versions = set(_BUILD_VERSION.findall(fact.casefold()))
    versions &= {version for note in notes for version in _BUILD_VERSION.findall(note.casefold())}
    return next(iter(versions)) if len(versions) == 1 else None


def _omits_measured_result(kind, fact, display):
    return (
        kind == "result"
        and _PERFORMANCE.search(fact)
        and has_reader_reading(fact)
        and not has_reader_reading(display)
    )


def _reference_only_measurement(fact, facts, effect):
    """An unused separate-build serving result need not accompany a component-only claim."""
    if fact["kind"] != "boundary" or fact["present"] or _SERVICE_SCOPE.search(effect):
        return False
    if not fact["citations"] or not all(
        describes_alternate_build_experiment(ref["quote"]) for ref in fact["citations"]
    ):
        return False
    excerpt = "\n".join(ref["quote"] for ref in fact["citations"])
    readings = _measured_values(fact["fact"])
    if not _SERVICE_SCOPE.search(excerpt) or len(readings & _measured_values(excerpt)) < 2:
        return False
    if readings & _measured_values(effect):
        return False
    return any(
        row["kind"] == "result"
        and row["present"]
        and row["display_quote"]
        and _COMPONENT_SCOPE.search(row["display_quote"])
        and _measured_values(row["display_quote"])
        and all(not describes_alternate_build_experiment(ref["quote"]) for ref in row["citations"])
        for row in facts
    )


def review_passages(sources):
    """Give the reviewer short IDs, keeping tables and separately scoped comparisons intact."""
    wire, catalog = {}, {}
    for index, (source_id, text) in enumerate(sources.items(), 1):
        paragraphs = {}
        start = 0
        ends = [match.start() for match in re.finditer(r"\r?\n[ \t]*\r?\n", text)]
        for end in [*ends, len(text)]:
            cuts = [start, end]
            if OTHER_REVISION.search(text, start, end):
                items = [match.start() for match in _LIST_ITEM.finditer(text, start, end)]
                if any(OTHER_REVISION.search(text, a, b) for a, b in pairwise([*items, end])):
                    cuts = [start, *(offset for offset in items if offset > start), end]
            for a, b in pairwise(cuts):
                raw = text[a:b]
                quote = raw.strip()
                if quote:
                    key = f"p{len(catalog) + 1}"
                    offset = a + len(raw) - len(raw.lstrip())
                    catalog[key] = {
                        "source_id": source_id,
                        "quote": quote,
                        "start": offset,
                        "end": offset + len(quote),
                    }
                    paragraphs[key] = quote
            start = end
        if paragraphs:
            wire[f"s{index}"] = paragraphs
    return wire, catalog


def mixed_comparison_rows(catalog):
    """Point to opposing readings and keep the source conditions of both rows."""
    cues = []
    refs = list(catalog)
    for index, ref in enumerate(refs):
        locator = catalog[ref]
        for comparison in measurement_comparisons(locator["quote"], locator["start"]):
            if comparison["kind"] != "table":
                continue
            header, _, *body = [
                [cell.strip() for cell in line.strip().strip("|").split("|")]
                for line in comparison["text"].splitlines()
            ]
            metrics = [
                (column, metric)
                for column, metric in enumerate(header[1:], 1)
                if _PERFORMANCE_COLUMN.search(metric)
            ]
            if not metrics:
                continue
            conditions = [
                (i, label)
                for i, label in enumerate(header[: metrics[0][0]])
                if label and (i == 0 or not _RESULT_COLUMN.search(label))
            ]
            if len({label.casefold() for _, label in conditions}) != len(conditions):
                continue
            context = [
                other
                for other in refs[max(0, index - 1) : index + 2]
                if other != ref
                and catalog[other]["source_id"] == locator["source_id"]
                and not catalog[other]["quote"].lstrip().startswith("|")
            ]
            for column, metric in metrics:
                samples = []
                for cells in body:
                    if len(cells) == len(header) and (
                        match := _PAIRED_READING.fullmatch(cells[column])
                    ):
                        before_unit, after_unit = match["before_unit"], match["after_unit"]
                        if (
                            before_unit
                            and after_unit
                            and before_unit.casefold() != after_unit.casefold()
                        ):
                            continue
                        before = Decimal(match["before"].replace(",", ""))
                        after = Decimal(match["after"].replace(",", ""))
                        samples.append((after - before, cells))
                if not samples:
                    continue
                lowest = min(samples, key=lambda sample: sample[0])
                highest = max(samples, key=lambda sample: sample[0])
                if lowest[0] < 0 < highest[0]:
                    cue = {"source_ref": ref, "context_refs": context, "metric": metric}
                    for direction, (_, row) in (("lower", lowest), ("higher", highest)):
                        cue[direction] = {
                            "conditions": {label: row[i] for i, label in conditions if row[i]},
                            "reading": row[column],
                        }
                    cues.append(cue)
    return cues[:3]


def _measured_values(text):
    return {(abs(value.value), value.unit) for value in extract_numbers(text) if value.unit}


def _benchmark_arm_series(table):
    """Read like-for-like metric columns without mixing conditions or units."""
    header, _, *rows = [
        [cell.strip() for cell in line.strip().strip("|").split("|")] for line in table.splitlines()
    ]
    metrics = {}
    for index, label in enumerate(header):
        if (match := _BENCHMARK_ARM.fullmatch(label)) and _PERFORMANCE_COLUMN.search(match[2]):
            metric = match[2].casefold()
            units = extract_numbers("1 " + metric.rsplit(maxsplit=1)[-1])
            if units and units[0].unit:
                metrics.setdefault((metric, units[0].unit), {})[match[1].casefold()] = index
    for (_, unit), arms in metrics.items():
        order = next((pair for pair in _ARM_ORDERS if arms.keys() == set(pair)), None)
        if order is None:
            continue
        columns = [arms[name] for name in order]
        readings = []
        for row in rows:
            if len(row) != len(header):
                continue
            values = [extract_numbers(row[index]) for index in columns]
            if all(
                len(item) == 1 and item[0].raw == row[index] and item[0].unit in {"", unit}
                for index, item in zip(columns, values, strict=True)
            ):
                readings.append((row[0], tuple((item[0].value, unit) for item in values)))
        yield header[0].casefold(), readings


def _contradictory_benchmark_cases(sentence, values, catalog):
    match = _ENUMERATED_RESULT.search(sentence)
    if not match:
        return None
    conditions = set(re.findall(r"\d+", match["cases"]))
    for locator in catalog.values():
        for table in measurement_comparisons(locator["quote"], 0):
            if table["kind"] != "table":
                continue
            for label, readings in _benchmark_arm_series(table["text"]):
                if label != _BENCHMARK_CONDITIONS[match["condition"]]:
                    continue
                rows = dict(readings)
                if len(rows) != len(readings) or not conditions <= rows.keys():
                    continue
                pairs = [rows[condition] for condition in conditions]
                anchors = rows.values() if match["also"] else pairs
                if not any(
                    len(pair := {(abs(value), unit) for value, unit in samples}) == 2
                    and pair <= values
                    for samples in anchors
                ):
                    continue
                directions = {after.compare(before) for (before, _), (after, _) in pairs}
                if len(directions) > 1:
                    return locator
    return None


class ComparisonIssue(NamedTuple):
    note: str
    citations: list[dict]
    earlier_sentence: str | None = None
    backend_sentence: str | None = None
    repair_citations: list[dict] | None = None


def _wrong_measured_device(sentences, readings, catalog):
    """Bind unique readings to the hardware named at the start of their experiment."""
    named = [
        ({item.casefold() for item in _DEVICE.findall(sentence)}, values)
        for sentence, values in zip(sentences, readings, strict=True)
    ]
    if not any(len(devices) == 1 and values for devices, values in named):
        return None
    experiments, unscoped = {}, {}
    previous_source = None
    active = None
    for locator in catalog.values():
        source_id = locator["source_id"]
        quote = locator["quote"]
        if source_id != previous_source:
            active = None
            previous_source = source_id
        lead = quote.splitlines()[0].strip(" #*")
        devices = {item.casefold() for item in _DEVICE.findall(lead)}
        if devices and _TEST_SCOPE_HEADER.search(lead):
            active = (devices, [], {})
            experiments.setdefault(source_id, []).append(active)
        elif quote.startswith("#"):
            active = None
        values = _measured_values(quote)
        if active is None:
            unscoped.setdefault(source_id, set()).update(values)
        else:
            active[1].append(locator)
            for reading in values:
                active[2].setdefault(reading, locator)
    for devices, values in named:
        if len(devices) != 1 or not values:
            continue
        for source_id, groups in experiments.items():
            same = [group for group in groups if group[0] & devices]
            if not same:
                continue
            elsewhere = (
                values
                - unscoped.get(source_id, set())
                - {reading for _, _, results in same for reading in results}
            )
            for hardware, passages, results in groups:
                if hardware & devices:
                    continue
                if distinct := elsewhere & results.keys():
                    sample = min(distinct)
                    return ComparisonIssue(
                        "这组读数在原文属于另一种硬件的实验。"
                        "用当前设备原表的一项代表读数与该试验的关键取舍，省去其他设备的结果。",
                        [passages[0], results[sample]],
                        repair_citations=same[0][1][:5] if len(same) == 1 else None,
                    )
    return None


class EarlierTableScope(NamedTuple):
    note: str
    citations: list[dict]
    qualified_display: str | None


def _table_origin(row):
    source = row["source_id"]
    parent, marker, span = source.rpartition(":chars:")
    if marker and (match := re.fullmatch(r"(\d+)-(\d+)", span)):
        start, end = map(int, match.groups())
        if 0 <= row["start"] < row["end"] <= end - start:
            return parent, start + row["start"], start + row["end"]
    return source, row["start"], row["end"]


def _table_revision_scope(sentence, following, revision):
    def version_in(text):
        return _TABLE_REVISION_ZH.search(text) or (
            revision
            and re.search(
                rf"(?<![a-f\d]){revision}[a-f\d]*(?![a-f\d])",
                text,
                re.I,
            )
        )

    prefix, separator, tail = sentence.replace(";", "；").rpartition("；")
    if separator and _measured_values(prefix) and not version_in(prefix + following):
        if (
            _measured_values(tail)
            and version_in(tail)
            and not _GROUP_READING_REFERENCE.search(tail)
        ):
            return False, True
    return bool(version_in(sentence + following)), False


def earlier_table_scope(display, catalog):
    """Match rounded readings to an explicitly versioned comparison, apart from other tables."""

    def matches(displayed, reported):
        return all(
            any(
                unit == raw_unit
                and value
                == raw.quantize(
                    Decimal(1).scaleb(value.as_tuple().exponent),
                    rounding=ROUND_HALF_UP,
                )
                for raw, raw_unit in reported
            )
            for value, unit in displayed
        )

    earlier = {}
    for note_ref, table_ref, revision in earlier_comparison_tables(catalog):
        earlier.setdefault(table_ref, (note_ref, revision))
    if not earlier:
        return None
    sentences = list(re.finditer(r"[^。！？]+[。！？]?", display))
    tables = {
        key: _measured_values(row["quote"])
        for key, row in catalog.items()
        if row["quote"].startswith("|")
    }
    inherited = None
    for index, part in enumerate(sentences):
        sentence = part[0]
        values = _measured_values(sentence)
        if len(values) < 2:
            continue
        origins = {}
        for ref, reported in tables.items():
            if matches(values, reported):
                row = catalog[ref]
                origin = _table_origin(row)
                key = origin, row["quote"]
                previous = origins.get(key)
                priority = ref in earlier, row["source_id"] == origin[0]
                if previous is None or priority > (
                    previous in earlier,
                    catalog[previous]["source_id"] == origin[0],
                ):
                    origins[key] = ref
        matching = list(origins.values())
        table_ref = next((ref for ref in matching if ref in earlier), None)
        if table_ref is None:
            continue
        note_ref, revision = earlier[table_ref]
        explicit_revision = measured_before_current_run(catalog[note_ref]["quote"])
        extra_anchors = []
        ambiguous_copies = []
        if len(matching) > 1:
            if not explicit_revision:
                continue
            if inherited is None:
                inherited = inherited_table_revisions(catalog)
            copies = [ref for ref in matching if ref != table_ref]
            original_source = _table_origin(catalog[table_ref])[0]
            if any(
                _table_origin(catalog[ref])[0] != original_source
                or catalog[ref]["quote"] != catalog[table_ref]["quote"]
                for ref in copies
            ):
                continue
            scopes = {ref: earlier.get(ref) or inherited.get(ref) for ref in copies}
            if any(
                build and not build.startswith(explicit_revision)
                for _, build in filter(None, scopes.values())
            ):
                continue
            for ref, bound_scope in scopes.items():
                if bound_scope and bound_scope[1]:
                    extra_anchors.append(catalog[bound_scope[0]])
                else:
                    ambiguous_copies.append(catalog[ref])
        following = sentences[index + 1][0].strip() if index + 1 < len(sentences) else ""
        if _measured_values(following) or not (
            _MEASUREMENT_REFERENCE.match(following) or _TABLE_REFERENCE.match(following)
        ):
            following = ""
        scope = sentence + following
        stated_version, only_last_reading = _table_revision_scope(sentence, following, revision)
        if stated_version and not _CURRENT_COMPARISON.search(scope):
            continue
        qualified = None
        if not only_last_reading and not ambiguous_copies and not _CURRENT_COMPARISON.search(scope):
            if explicit_revision:
                start = part.start()
                qualified = (
                    display[:start] + f"较早版本（{explicit_revision}）实测中，" + display[start:]
                )
            elif revision and (source := _TRIAL_SOURCE.match(following)):
                offset = display.index(following, part.end()) + source.end()
                qualified = display[:offset] + "后续修改前的" + display[offset:]
            else:
                before_rework = BEFORE_FINAL_REWORK.search(catalog[note_ref]["quote"])
                label = (
                    "该项实测来自重构前的版本。"
                    if before_rework
                    else (
                        "该项实测来自后续修改前的版本。" if revision else "该表未用本次提交重跑。"
                    )
                )
                end = part.end()
                full_stop = "" if sentence.endswith(("。", "！", "？")) else "。"
                qualified = display[:end] + full_stop + label + display[end:]
        note = (
            f"原文明确有一份表测于较早提交 {explicit_revision}，相同读数的副本未独立交代被测版本。"
            "如保留这些读数，将它们归到版本明确的早期试验，并保留那次试验的条件。"
            if ambiguous_copies
            else "这组读数的原表明确对应较早版本。请在结果所在句或紧接的说明里直接交代被测版本，"
            "同时保留读数的试验对象和关键条件。后续验证按原文单独归因。"
        )
        if only_last_reading:
            note = "版本说明只限定最后一项读数。请在整组结果之前注明较早的被测版本，或只保留一项带版本的代表读数。"
        return EarlierTableScope(
            note,
            [catalog[note_ref], catalog[table_ref], *extra_anchors, *ambiguous_copies],
            qualified,
        )
    return None


def unreported_comparison_context(display, catalog, *, sources=None):
    """Check comparison conditions even when the model cites another copy of the readings."""
    if sources and (conflict := serving_throughput_conflict(display, sources)):
        return ComparisonIssue(conflict.note, [conflict.citation])
    if metric := comparison_metric_scope(display, catalog):
        return ComparisonIssue(metric.note, list(metric.citations))
    if profile := profiled_component_conflict(display, catalog):
        return ComparisonIssue(*profile)
    if cap := configured_concurrency_conflict(display, catalog):
        return ComparisonIssue(cap.note, list(cap.citations))
    if workload := missing_elapsed_output_scope(display, catalog.values()):
        note, citation = workload
        return ComparisonIssue(note, [citation])
    if condition := unbound_table_scope("", display, catalog.values()):
        return ComparisonIssue(
            f"「{condition.display_clause}」{condition.note}", [condition.citation]
        )
    sentences = re.findall(r"[^。！？]+[。！？]?", display)
    readings = [_measured_values(sentence) for sentence in sentences]
    contexts = [
        sentence
        + (sentences[index + 1] if index + 1 < len(sentences) and not readings[index + 1] else "")
        for index, sentence in enumerate(sentences)
    ]
    if scope := earlier_table_scope(display, catalog):
        return ComparisonIssue(scope.note, scope.citations)
    if cached := cached_benchmark_scope(display, catalog):
        return ComparisonIssue(cached.note, list(cached.citations))
    if weights := trial_weight_scope(display, catalog):
        return ComparisonIssue(weights.note, list(weights.citations))
    if observed := observed_comparison_issues(display, catalog):
        notes = " ".join(dict.fromkeys(issue.note for issue in observed))
        anchors = {
            (ref["source_id"], ref["start"], ref["end"]): ref
            for issue in observed
            for ref in issue.citations
        }
        return ComparisonIssue(notes, list(anchors.values()))
    if repetitions := different_trial_repetitions(display, catalog):
        quality, performance, citations = repetitions
        return ComparisonIssue(
            f"原文的准确率每个对照只测 {quality} 次，性能读数来自 {performance} 次运行。"
            "分别写清两项实测，不能写成同轮运行。",
            citations,
        )
    if scope := _wrong_measured_device(sentences, readings, catalog):
        return scope
    earlier = [
        (ref, _measured_values(ref["quote"]))
        for ref in catalog.values()
        if OTHER_REVISION.search(ref["quote"])
    ]
    for index, (values, context) in enumerate(zip(readings, contexts, strict=True)):
        if locator := _contradictory_benchmark_cases(sentences[index], values, catalog):
            return ComparisonIssue(
                "稿件列出的多档条件在原表中变化方向不同。保留一档能说明问题的实测反例，"
                "其余各档若要概括，按原表分别判断。",
                [locator],
            )
        if _EARLIER_BRANCH.search(context) or _EARLIER_EXPERIMENT.search(context):
            continue
        for ref, earlier_values in earlier:
            if len(values & earlier_values) >= 2:
                return ComparisonIssue(
                    "这组读数来自较早实现。写明发生在哪项调整之前，或改用当前版本的独立对照。",
                    [ref],
                    earlier_sentence=sentences[index].strip(),
                )

    passages = list(catalog.values())
    for index, ref in enumerate(passages):
        if not (_BASELINE_BACKEND.search(ref["quote"]) and _CANDIDATE_BACKEND.search(ref["quote"])):
            continue
        for result in passages[index + 1 : index + 8]:
            if result["source_id"] != ref["source_id"]:
                break
            tables = [
                item["text"]
                for item in measurement_comparisons(result["quote"], 0)
                if item["kind"] == "table"
            ]
            if not tables:
                continue
            for table in tables:
                for _, series in _benchmark_arm_series(table):
                    for _, samples in series:
                        pair = {(abs(value), unit) for value, unit in samples}
                        if len(pair) != 2:
                            continue
                        for position, values in enumerate(readings):
                            if pair <= values and not _BACKEND_CHANGE_DISPLAY.search(
                                contexts[position]
                            ):
                                sentence = sentences[position].strip()
                                return ComparisonIssue(
                                    f"「{sentence}」这组对照同时切换了后端。"
                                    "在这组读数所在句或紧接的说明里交代后端变化，其他局部测量分别归因。",
                                    [ref, result],
                                    backend_sentence=sentence,
                                )
            break  # Later tables may belong to a different comparison.
    return None


def display_passages(fields):
    """Number the actual draft sentences so the reviewer can select exact text."""
    wire, catalog = {}, {}
    for field in FIELDS:
        for match in re.finditer(r"[^。！？]+[。！？]?", fields[field]):
            text = match[0].strip()
            if text:
                key = f"d{len(catalog) + 1}"
                start = match.start() + len(match[0]) - len(match[0].lstrip())
                catalog[key] = {"field": field, "start": start, "end": start + len(text)}
                wire[key] = {"field": field, "text": text}
    return wire, catalog


def _disjoint_display_error(fields, catalog, refs, *, kind, index):
    """Describe trusted display positions only; the rejected prose never enters metadata."""
    selected = [{"ref": ref, **catalog[ref]} for ref in refs]
    mismatches = []
    for left, right in zip(selected, selected[1:]):
        pair = {"left_ref": left["ref"], "right_ref": right["ref"]}
        if left["field"] != right["field"]:
            pair["type"] = "cross_field"
        elif left["start"] > right["start"]:
            pair["type"] = "reversed_order"
        elif left["end"] > right["start"]:
            pair["type"] = "overlap"
        elif fields[left["field"]][left["end"] : right["start"]].strip():
            skipped, count = [], 0
            for ref, row in catalog.items():
                if (
                    row["field"] == left["field"]
                    and left["end"] <= row["start"]
                    and row["end"] <= right["start"]
                ):
                    count += 1
                    if len(skipped) < 8:
                        skipped.append(ref)
            pair.update(
                type="skipped_text",
                field=left["field"],
                gap_start=left["end"],
                gap_end=right["start"],
                skipped_refs=skipped,
                skipped_ref_count=count,
                skipped_refs_truncated=count > len(skipped),
            )
        else:
            continue
        mismatches.append(pair)
    error = ReaderReviewProtocol("reader_review_disjoint_display_spans")
    error.display_span_diagnostics = {
        "key_fact_index": index,
        "kind": kind,
        "total_display_spans": len(catalog),
        "selected": selected,
        "mismatch_types": list(dict.fromkeys(row["type"] for row in mismatches)),
        "mismatches": mismatches,
    }
    return error


def remove_unattributed_experiments(fields, receipt):
    """Keep a separate checked result when an older comparison can be removed whole."""
    quotes = receipt.get("unattributed_experiments", [])
    effect = "effects_and_limits"
    if not quotes or {key for key, row in receipt["fields"].items() if not row["ok"]} != {effect}:
        return None
    sentences, _ = display_passages(fields)
    effect_sentences = {row["text"] for row in sentences.values() if row["field"] == effect}
    text = fields[effect]
    for quote in quotes:
        if quote not in effect_sentences or text.count(quote) != 1:
            return None
        text = text.replace(quote, "").strip()
    facts = [fact for fact in receipt["key_facts"] if fact["display_quote"] not in quotes]
    if not any(
        fact["kind"] == "result" and fact["present"] and fact["display_field"] == effect
        for fact in facts
    ) or any(
        not fact["present"]
        or (fact["display_field"] == effect and fact["display_quote"] not in text)
        for fact in facts
    ):
        return None
    return {**fields, effect: text}


def remove_optional_profile_comparison(fields, receipt, catalog):
    """Omit a separate, over-scoped profiling sentence when a distinct checked result remains."""
    effect = "effects_and_limits"
    sentences = [
        row["text"] for row in display_passages(fields)[0].values() if row["field"] == effect
    ]
    if len(sentences) < 2 or not (issue := profiled_component_conflict(sentences[-1], catalog)):
        return None
    supplemental = sentences[-1]
    result = next((fact for fact in receipt["key_facts"] if fact["kind"] == "result"), None)
    if (
        not result
        or not result["citations"]
        or any(
            cite["source_id"] == evidence["source_id"]
            and cite["start"] < evidence["end"]
            and evidence["start"] < cite["end"]
            for cite in result["citations"]
            for evidence in issue[1]
        )
    ):
        return None
    if any(
        fact["display_quote"] == supplemental
        and not profiled_component_conflict(fact["fact"], catalog)
        for fact in receipt["key_facts"]
    ):
        return None
    return remove_unattributed_experiments(
        fields, {**receipt, "unattributed_experiments": [supplemental]}
    )


def qualify_alternate_build(fields, receipt):
    """Add an explicit build label to a separately displayed result boundary."""
    effect = "effects_and_limits"
    scopes, current = set(), []
    for fact in receipt["key_facts"]:
        quote = fact["display_quote"]
        if not quote or fact["display_field"] != effect:
            continue
        if fact["kind"] == "result":
            current.append(quote)
            continue
        if not _omits_alternate_build_scope(fact["fact"], quote, fact["citations"]):
            continue
        cited_builds = [
            ref["quote"]
            for ref in fact["citations"]
            if describes_alternate_build_experiment(ref["quote"])
        ]
        if _named_alternate_build(fact["fact"], cited_builds):
            continue
        for citation in fact["citations"]:
            if match := _ALTERNATE_BUILD_EXPERIMENT.search(citation["quote"]):
                note = match[0].casefold()
                label = next(
                    (
                        zh
                        for word, zh in (
                            ("backport", "回移版本"),
                            ("exact-content port", "回移版本"),
                            ("exact content port", "回移版本"),
                            ("internal", "内部分支"),
                            ("vendor", "厂商分支"),
                            ("deployment", "部署分支"),
                        )
                        if word in note
                    ),
                    "较早版本",
                )
                scopes.add((quote, label))
    if len(scopes) != 1 or not current:
        return None
    quote, label = next(iter(scopes))
    passages, _ = display_passages(fields)
    whole_sentence = any(
        passage["field"] == effect and passage["text"] == quote for passage in passages.values()
    )
    if (
        not whole_sentence
        or fields[effect].count(quote) != 1
        or any(quote in result or result in quote for result in current)
    ):
        return None
    return {**fields, effect: fields[effect].replace(quote, f"{label}上，{quote}", 1)}


def _unresolved_model_scope(fields):
    if not _MODEL_SCOPE_REFERENCE.search(fields["effects_and_limits"]):
        return False
    return not _has_condition("。".join(fields[key] for key in FIELDS), "model")


_QUOTED_CLAIM = re.compile(r"[“「]([^”」]{5,160})[”」]")
_MISSING_COMPARISON = re.compile(r"(?:缺少|没有|未给出|未提供)[^。！？]{0,20}(?:基准|基线|对照)")


def _compact_claim(text):
    return re.sub(r"\s+", "", text).casefold()


def _source_anchor_is_valid(citation, sources):
    if not isinstance(citation, dict) or not isinstance(citation.get("source_id"), str):
        return False
    text = sources.get(citation["source_id"], "")
    start, end = citation.get("start"), citation.get("end")
    return (
        type(start) is int
        and type(end) is int
        and 0 <= start < end <= len(text)
        and text[start:end] == citation.get("quote")
    )


def reader_method_reference(receipt, fields, sources):
    """Return the checked method and its original-source excerpts for a rewrite."""
    if (
        receipt.get("status") != "verified"
        or receipt.get("fields_sha256") != reader_source_hash(fields)
        or receipt.get("source_sha256") != reader_source_hash(sources)
    ):
        return None
    check = receipt.get("fields", {}).get("optimization", {})
    citations = check.get("citations", ())
    if (
        not check.get("ok")
        or not citations
        or not all(_source_anchor_is_valid(ref, sources) for ref in citations)
    ):
        return None
    return {"text": fields["optimization"], "citations": citations}


def _claim_is_retained(finding, decision, effect):
    appears = _compact_claim(finding["quote"]) in _compact_claim(effect)
    if decision["disposition"] == "removed":
        return appears
    if decision["disposition"] == "retained" or _compact_claim(effect) == _compact_claim(
        finding["draft"]
    ):
        return True
    # Merely quoting the same test again cannot validate an unchanged assertion
    # about a missing baseline. A differently scoped assertion can use its own proof.
    return (
        appears
        and bool(_MISSING_COMPARISON.search(finding["note"]))
        and all(citation in finding["citations"] for citation in decision["citations"])
    )


def _bound_prior_claim_reviews(prior_claims, decisions, fields, catalog, groups):
    expected = {f"r{i}": finding for i, finding in enumerate(prior_claims, 1)}
    if decisions.keys() != expected.keys():
        raise ReaderReviewProtocol("reader_review_prior_claims_missing_or_extra")
    displayed, _ = display_passages(fields)
    effect = fields["effects_and_limits"]
    checked = {}
    for key, finding in expected.items():
        decision = decisions[key]
        sentence = displayed.get(decision.display_ref, {})
        if decision.disposition != "removed" and sentence.get("field") != "effects_and_limits":
            raise ReaderReviewProtocol("reader_review_prior_claim_unanchored_display")
        citations = _bind_citations(decision.citations, catalog, groups)
        if decision.disposition == "corrected" and not citations:
            raise ReaderReviewProtocol("reader_review_prior_claim_unanchored_correction")
        row = {
            "disposition": decision.disposition,
            "display_quote": sentence.get("text"),
            "citations": citations,
        }
        if _claim_is_retained(finding, row, effect):
            row["disposition"] = "retained"
        checked[key] = row
    return checked


def bind_reader_review(
    reply, fields, sources, *, catalog, prior_claims=(), headline_clauses=None, required_facts=()
):
    """Validate complete review coverage and persist locators in original source IDs."""
    review = ReaderReview.model_validate(reply)
    catalog = {ref: reanchor_evidence(row, sources) for ref, row in catalog.items()}
    if review.fields.keys() != set(FIELDS):
        raise ReaderReviewProtocol("reader_review_fields")
    if not any(f.kind == "result" for f in review.key_facts):
        raise ReaderReviewProtocol("reader_review_result")
    checks = {}
    groups = _single_passage_groups(sources, catalog)
    for field, check in review.fields.items():
        if check.ok and check.diagnostic_code is not None:
            raise ReaderReviewProtocol("reader_review_fields")
        if (check.ok and not check.citations) or (not check.ok and not check.note.strip()):
            raise ReaderReviewProtocol("reader_review_unanchored_field")
        checks[field] = {
            "ok": check.ok,
            "note": check.note,
            "citations": _bind_citations(check.citations, catalog, groups),
            **({"diagnostic_code": check.diagnostic_code} if check.diagnostic_code else {}),
        }
    missing_method_proof, merged_evidence, retired_method = method_proof_issues(
        checks, sources, catalog
    )
    for field in ("title_zh", "optimization"):
        check = checks[field]
        if not merged_evidence or (check["ok"] and field not in missing_method_proof):
            continue
        check["ok"] = False
        if check["note"]:
            check["unbound_note"] = check["note"]
        check["note"] = (
            "按合入差异和修订说明写当前运行范围、主要动作和默认行为。"
            "当前接口、默认值及客户端行为只从本栏 excerpts 确定。其他已核对栏位仅提供背景。"
            "读者只需要理解实际启用条件时，省略内部客户端传参和兼容性的实现细节。"
        )
        check["repair_citations"] = merged_evidence
    method = checks["optimization"]
    if axis_issue := parallel_scope_conflict(
        fields["optimization"], (ref["quote"] for ref in method["citations"])
    ):
        method["ok"] = False
        method["note"] = " ".join(filter(None, [method["note"], axis_issue]))
    setting = runtime_setting(fields["optimization"], sources)
    if setting and setting.corrected_method:
        check = checks["optimization"]
        check["ok"] = False
        check["note"] = " ".join(filter(None, [check["note"], setting.note]))
        check["citations"] = [*check["citations"], *setting.citations]
    elif setting:
        checks["optimization"]["citations"].extend(
            ref for ref in setting.citations if ref not in checks["optimization"]["citations"]
        )
    if repeated_effect(fields):
        check = checks["effects_and_limits"]
        check["ok"] = False
        check["note"] = " ".join(
            filter(
                None,
                [
                    check["note"],
                    "效果栏逐句复述了方法。按原文说明可确认的开销变化、运行条件或失败边界，省去方法已写的步骤。",
                ],
            )
        )
    if checks["title_zh"]["ok"] and (destination := missing_execution_destination(fields)):
        check = checks["optimization"]
        check["ok"] = False
        check["note"] = " ".join(
            filter(
                None,
                [
                    check["note"],
                    f"标题写了迁到{destination}，方法未解释迁移。按标题引文写出迁移的处理步骤和仍用原路径的条件。",
                ],
            )
        )
        check["citations"] = list(
            {
                (ref["source_id"], ref["start"]): ref
                for ref in [*check["citations"], *checks["title_zh"]["citations"]]
            }.values()
        )
    headline_reviews = (
        _bound_headline_reviews(
            headline_clauses,
            review.headline_action_reviews,
            fields["optimization"],
            catalog,
            groups,
        )
        if headline_clauses
        else {}
    )
    unsupported = [row for row in headline_reviews.values() if row["disposition"] == "unsupported"]
    missing = [row for row in headline_reviews.values() if row["disposition"] == "missing"]
    headline_issue = unsupported or (missing if checks["title_zh"]["ok"] else [])
    if headline_issue:
        check = checks["title_zh" if unsupported else "optimization"]
        clauses = "、".join(f"「{row['clause']}」" for row in headline_issue)
        note = (
            f"合入材料不能支持标题中的{clauses}。标题收窄到原文和方法共同支持的主要改动。"
            if unsupported
            else f"标题中的{clauses}缺少做法。按所附原文用中文补齐具体操作与适用条件。"
        )
        check["ok"] = False
        check["note"] = " ".join(filter(None, [check["note"], note]))
        check["citations"] = list(
            {
                (ref["source_id"], ref["start"]): ref
                for ref in (
                    *check["citations"],
                    *(ref for row in headline_issue for ref in row["citations"]),
                )
            }.values()
        )
    if checks["optimization"]["ok"] and _drops_retained_replay_write(fields):
        check = checks["title_zh"]
        check["ok"] = False
        check["note"] = " ".join(
            filter(
                None,
                [
                    check["note"],
                    "方法已确认重放时仍写入全批缓存。按原文把标题改成实际省去的计算。",
                ],
            )
        )
        check["citations"] = list(
            {
                (ref["source_id"], ref["start"]): ref
                for ref in [*check["citations"], *checks["optimization"]["citations"]]
            }.values()
        )
    _, display_catalog = display_passages(fields)
    required_text = {(kind, unescape(text)): text for kind, text in required_facts}
    key_facts = []
    unattributed_experiments = []
    for fact_index, fact in enumerate(review.key_facts):
        citations = _bind_citations(fact.citations, catalog, groups)
        fact_text = _bind_fact_metric(
            required_text.get((fact.kind, unescape(fact.fact)), fact.fact),
            citations,
            catalog,
            preserve=(fact.kind, unescape(fact.fact)) in required_text,
        )
        quote = fact.display_quote
        refs = fact.display_refs
        if fact.display_bindings:
            binding_refs = [row.display_ref for row in fact.display_bindings]
            if refs and refs != binding_refs:
                raise ReaderReviewProtocol("binding")
            refs = binding_refs
        anchors = []
        independent = False
        if refs:
            if len(set(refs)) != len(refs) or any(ref not in display_catalog for ref in refs):
                raise ReaderReviewProtocol("reader_review_unknown_display_span")
            selected = [display_catalog[ref] for ref in refs]
            field = selected[0]["field"]
            if any(
                (FIELDS.index(left["field"]), left["start"])
                >= (FIELDS.index(right["field"]), right["start"])
                or (left["field"] == right["field"] and left["end"] > right["start"])
                for left, right in zip(selected, selected[1:])
            ) or (
                fact.kind == "result"
                and len(selected) > 1
                and any(row["field"] != "effects_and_limits" for row in selected)
            ):
                raise _disjoint_display_error(
                    fields, display_catalog, refs, kind=fact.kind, index=fact_index
                )
            independent = (
                any(row["field"] != field for row in selected)
                or any(
                    fields[field][left["end"] : right["start"]].strip()
                    for left, right in zip(selected, selected[1:])
                    if left["field"] == right["field"] == field
                )
                or bool(fact.display_bindings)
            )
            if independent:
                for index, row in enumerate(selected):
                    span_citations = (
                        _bind_citations(fact.display_bindings[index].citations, catalog, groups)
                        if fact.display_bindings
                        else citations
                    )
                    anchors.append(
                        {
                            **row,
                            "quote": fields[row["field"]][row["start"] : row["end"]],
                            "citations": span_citations,
                        }
                    )
                _validate_independent_display(anchors, fields, sources)
                if {ref["source_id"] for ref in citations} != {
                    ref["source_id"] for a in anchors for ref in a["citations"]
                }:
                    raise ReaderReviewProtocol("reader_review_source_mismatch")
                citations = list(
                    {
                        (r["source_id"], r["start"], r["end"]): r
                        for a in anchors
                        for r in a["citations"]
                    }.values()
                )
                _validate_display_evidence(fact_text, citations, sources)
                quote = "\n".join(row["quote"] for row in anchors)
            else:
                quote = fields[field][selected[0]["start"] : selected[-1]["end"]]
        display = (
            _supported_display(
                fact.kind,
                fact_text,
                quote,
                {**fields, "effects_and_limits": quote} if independent else fields,
            )
            if fact.present
            else None
        )
        displays = (
            [(a["field"], a["quote"]) for a in anchors]
            if independent and display
            else [display]
            if display
            else []
        )
        for field, displayed in displays:
            scoped = (
                _display_with_experiment_scope(displayed, fields[field])
                if field == "effects_and_limits"
                else displayed
            )
            issues = []
            if _omits_experiment_version(fact_text, scoped, citations):
                issues.append(
                    "这组读数来自较早实现。若保留，交代测量发生在哪次改动之前，也可以改写为当前版本能证实的结果。"
                )
                if field == "effects_and_limits" and displayed not in unattributed_experiments:
                    unattributed_experiments.append(displayed)
            if _mixes_separate_experiments(displayed, citations):
                issues.append(
                    "原文将准确率或接受情况与性能分别测量。分开说明各自结果和条件，不能称为同一次服务对照。"
                )
            if _omits_alternate_build_scope(fact_text, scoped, citations):
                issues.append(
                    "这组数据来自原文说明的其他版本。保留结论时要写明被测版本及复用的规则。"
                )
            if _omits_measured_result(fact.kind, fact_text, displayed):
                issues.append(
                    "正文只概括了实测方向。选一组能说明工程判断的读数，并写清其适用条件。"
                )
            condition_issue = (
                unbound_table_scope(fact_text, scoped, citations) if fact.kind == "result" else None
            )
            if condition_issue:
                issues.append(f"「{condition_issue.display_clause}」{condition_issue.note}")
            if field == "effects_and_limits" and (
                scope_issues := _runtime_scope_issues(displayed, citations)
            ):
                issues.extend(scope_issues)
                checks[field]["runtime_scope_issue"] = True
            if issues:
                check = checks[field]
                check["ok"] = False
                check["note"] = " ".join(filter(None, [check["note"], *issues]))
                condition_citations = [condition_issue.citation] if condition_issue else []
                check["citations"] = list(
                    {
                        (ref["source_id"], ref["start"]): ref
                        for ref in [*check["citations"], *citations, *condition_citations]
                    }.values()
                )
        key_facts.append(
            {
                "kind": fact.kind,
                "present": display is not None,
                "fact": fact_text,
                "citations": citations,
                "display_field": display[0] if display and not independent else None,
                "display_quote": display[1] if display and not independent else None,
                **({"display_anchors": anchors} if independent else {}),
            }
        )
    if context := unreported_comparison_context(
        fields["effects_and_limits"], catalog, sources=sources
    ):
        issue, citations, earlier_sentence, backend_sentence, repair_citations = context
        check = checks["effects_and_limits"]
        check["ok"] = False
        check["runtime_scope_issue"] = True
        if backend_sentence:
            check["joint_backend_sentence"] = backend_sentence
        if repair_citations:
            check["repair_citations"] = repair_citations
        if issue not in check["note"]:
            check["note"] = " ".join(filter(None, [check["note"], issue]))
        check["citations"] = list(
            {
                (ref["source_id"], ref["start"]): ref for ref in [*check["citations"], *citations]
            }.values()
        )
        if earlier_sentence and earlier_sentence not in unattributed_experiments:
            unattributed_experiments.append(earlier_sentence)
    cache_scope = retained_cache_weight_scope(fields, sources)
    if cache_scope is not None and not cache_scope.is_stated(fields):
        check = checks["optimization"]
        check["ok"] = False
        check["note"] = " ".join(
            filter(
                None,
                [
                    check["note"],
                    f"块哈希不含权重。保留缓存时交代有效性条件。{cache_scope.condition}。",
                ],
            )
        )
        check["citations"] = list(
            {
                (ref["source_id"], ref["start"]): ref
                for ref in [*check["citations"], cache_scope.citation]
            }.values()
        )
    if partial := partial_cache_recompute_conflict(fields, catalog):
        check = checks[partial.field]
        check["ok"] = False
        check["note"] = " ".join(filter(None, [check["note"], partial.note]))
        check["citations"].extend(ref for ref in partial.citations if ref not in check["citations"])
    if _unresolved_model_scope(fields):
        check = checks["effects_and_limits"]
        check["ok"] = False
        check["runtime_scope_issue"] = True
        check["note"] = " ".join(
            filter(
                None,
                [
                    check["note"],
                    "「仅验证该模型」的对象没有写出来。结果只覆盖一个模型时，写出原文的模型名；"
                    "原文没有披露时可说明只覆盖一个模型。",
                ],
            )
        )
    effect = checks["effects_and_limits"]
    claim_reviews = (
        _bound_prior_claim_reviews(
            prior_claims,
            review.prior_claim_reviews,
            fields,
            catalog,
            groups,
        )
        if prior_claims
        else {}
    )
    for finding, decision in zip(prior_claims, claim_reviews.values(), strict=True):
        if decision["disposition"] != "retained":
            continue
        effect["ok"] = False
        effect["note"] = " ".join(filter(None, [effect["note"], finding["note"]]))
        effect["citations"] = list(
            {
                (ref["source_id"], ref["start"], ref["end"]): ref
                for ref in (
                    *effect["citations"],
                    *finding["citations"],
                )
            }.values()
        )
    if startup_sources := unconfirmed_startup_readiness(fields["effects_and_limits"], catalog):
        effect["ok"] = False
        effect["note"] = " ".join(
            filter(
                None,
                [
                    effect["note"],
                    "原文记录了旧路径报错并给出启动命令。效果写明合入代码避免了哪项具体报错和适用条件，"
                    "删去对服务已恢复启动或可用的概括。",
                ],
            )
        )
        effect["citations"] = list(
            {
                (ref["source_id"], ref["start"]): ref
                for ref in (
                    *effect["citations"],
                    *checks["optimization"]["citations"],
                    *startup_sources,
                )
            }.values()
        )
    effect_citations = [
        *effect["citations"],
        *(
            ref
            for fact in key_facts
            if any(field == "effects_and_limits" for field, _ in _fact_displays(fact))
            for ref in fact["citations"]
        ),
    ]
    if retired_method and any(ref in retired_method for ref in effect_citations):
        effect["ok"] = False
        effect["note"] = (
            "当前适用条件不能从已被合入修订撤销的实现推出。删去该限制，保留原实验的代表读数和试验条件。"
        )
        effect["repair_citations"] = [
            *(ref for ref in effect_citations if ref not in retired_method),
            *merged_evidence,
        ]
    reference_facts = []
    if effect["ok"]:
        reference_facts = [
            fact
            for fact in key_facts
            if (fact["kind"], fact["fact"]) not in required_facts
            and _reference_only_measurement(fact, key_facts, fields["effects_and_limits"])
        ]
        key_facts = [fact for fact in key_facts if fact not in reference_facts]
    for field, note in paper_relation_issues(fields, sources).items():
        checks[field]["ok"] = False
        checks[field]["note"] = note
    status = (
        "verified"
        if all(check["ok"] for check in checks.values())
        and all(fact["present"] for fact in key_facts)
        else "needs_revision"
    )
    if status == "verified":
        for field, check in checks.items():
            _validate_display_evidence(fields[field], check["citations"], sources)
        for fact in key_facts:
            _validate_display_evidence(fact["fact"], fact["citations"], sources)
            for _, displayed in _fact_displays(fact):
                _validate_display_evidence(displayed, fact["citations"], sources)
    from sage_vllm_daily.daily_report.publication import READER_VALIDATOR_VERSION

    return {
        "status": status,
        "validator_version": READER_VALIDATOR_VERSION,
        "source_sha256": reader_source_hash(sources),
        "fields_sha256": reader_source_hash(fields),
        "fields": checks,
        "key_facts": key_facts,
        **(
            {"rejected_claims": list(prior_claims), "prior_claim_reviews": claim_reviews}
            if prior_claims
            else {}
        ),
        **({"headline_action_reviews": headline_reviews} if headline_reviews else {}),
        **(
            {"unattributed_experiments": unattributed_experiments}
            if unattributed_experiments
            else {}
        ),
        **({"reference_only_facts": reference_facts} if reference_facts else {}),
    }


def replay_reader_review(
    receipt, fields, sources, *, current_provenance_check=False, headline_actions=False
):
    from sage_vllm_daily.daily_report.publication import READER_VALIDATOR_VERSION

    if "validator_version" in receipt and receipt["validator_version"] != READER_VALIDATOR_VERSION:
        raise ValueError("Reader review uses a different validator version")
    if "paper_relations" in receipt:
        from sage_vllm_daily.daily_report.relation_audit import validate_relation_audit

        relation = validate_relation_audit(receipt["paper_relations"], fields, sources)
        if receipt["status"] == "verified" and relation["status"] != "verified":
            raise ValueError("Reader review has unresolved paper relationships")
    if receipt["status"] == "verified" and paper_relation_issues(fields, sources):
        raise ValueError("Reader review checkpoint conflicts with source relationships")
    if (
        receipt["source_sha256"] != reader_source_hash(sources)
        or receipt["fields_sha256"] != reader_source_hash(fields)
        or set(fields) != set(FIELDS)
    ):
        raise ValueError("Reader review replay uses different evidence or final prose")
    prior_claims = receipt.get("rejected_claims", ())
    prior_reviews = receipt.get("prior_claim_reviews", {})
    if receipt["status"] == "verified" and len(prior_reviews) != len(prior_claims):
        raise ValueError("Reader review replay is missing a prior claim verdict")
    for index, finding in enumerate(prior_claims, 1):
        if (
            not finding["quote"]
            or finding["quote"] not in finding["draft"]
            or not finding["note"]
            or not finding["citations"]
            or not all(_source_anchor_is_valid(ref, sources) for ref in finding["citations"])
        ):
            raise ValueError("Reader review replay has an invalid prior claim")
        if receipt["status"] != "verified":
            continue
        decision = prior_reviews[f"r{index}"]
        effect = fields["effects_and_limits"]
        if (
            decision["disposition"] not in {"removed", "corrected"}
            or _claim_is_retained(finding, decision, effect)
            or (
                decision["disposition"] == "corrected"
                and (
                    not decision["display_quote"]
                    or decision["display_quote"] not in effect
                    or not decision["citations"]
                    or not all(
                        _source_anchor_is_valid(ref, sources) for ref in decision["citations"]
                    )
                )
            )
        ):
            raise ValueError("Reader review replay has an unresolved prior claim")
    if receipt["status"] == "unverified":
        return
    if receipt["fields"].keys() != set(FIELDS) or not any(
        fact["kind"] == "result" for fact in receipt["key_facts"]
    ):
        raise ValueError("Incomplete reader review replay")
    headline_reviews = receipt.get("headline_action_reviews", {})
    if headline_actions or headline_reviews:
        clauses = {key: row["clause"] for key, row in headline_reviews.items()}
        if clauses != headline_action_clauses(fields["title_zh"]):
            raise ValueError("Reader review replay is missing a headline action verdict")
        method_passages = headline_method_passages(fields["optimization"])
        used_refs = set()
        for row in headline_reviews.values():
            disposition = row["disposition"]
            passages = row["method_passages"]
            if (
                not row["citations"]
                or not all(_source_anchor_is_valid(ref, sources) for ref in row["citations"])
                or (disposition == "covered") != bool(passages)
                or any(method_passages.get(ref) != text for ref, text in passages.items())
                or used_refs.intersection(passages)
                or (disposition in {"missing", "unsupported"} and receipt["status"] == "verified")
            ):
                raise ValueError("Reader review replay has an invalid headline action verdict")
            used_refs.update(passages)
    if current_provenance_check and receipt.get("test_evidence_checked") is not True:
        for fact in receipt["key_facts"]:
            citations = fact["citations"]
            if (
                fact["kind"] == "result"
                and citations
                and all(
                    ":files:" in ref["source_id"]
                    and re.search(
                        r"(?:^|/)(?:tests?/|test_[^/]+$)", ref["source_id"].rsplit(":", 1)[-1]
                    )
                    for ref in citations
                )
            ):
                raise ValueError("Reader review checkpoint needs a new review of test evidence")
    for row in [*receipt["fields"].values(), *receipt["key_facts"]]:
        if (row.get("ok") or "kind" in row) and not row["citations"]:
            raise ValueError("Reader review replay lacks a source anchor")
        for citation in [*row["citations"], *row.get("repair_citations", ())]:
            if not _source_anchor_is_valid(citation, sources):
                raise ValueError("Reader review replay has an invalid source anchor")
        if row.get("present"):
            if "display_anchors" in row:
                anchors = row["display_anchors"]
                if not anchors:
                    raise ReaderReviewProtocol("binding")
                _validate_independent_display(anchors, fields, sources)
                if row["kind"] == "result" and any(
                    a["field"] != "effects_and_limits" for a in anchors
                ):
                    raise ReaderReviewProtocol("binding")
                refs = {
                    (r["source_id"], r["start"], r["end"], r["quote"]) for r in row["citations"]
                }
                if refs != {
                    (r["source_id"], r["start"], r["end"], r["quote"])
                    for a in anchors
                    for r in a["citations"]
                }:
                    raise ReaderReviewProtocol("binding")
                combined = "\n".join(a["quote"] for a in anchors)
                if (
                    _supported_display(
                        row["kind"],
                        row["fact"],
                        combined,
                        {**fields, "effects_and_limits": combined},
                    )
                    is None
                ):
                    raise ReaderReviewProtocol("binding")
            else:
                display = row.get("display_field"), row.get("display_quote")
                if (
                    _supported_display(row["kind"], row["fact"], display[1] or "", fields)
                    != display
                ):
                    raise ValueError("Reader review replay has an invalid display anchor")
            for display in _fact_displays(row) if current_provenance_check else ():
                scoped = (
                    _display_with_experiment_scope(display[1], fields[display[0]])
                    if display[0] == "effects_and_limits"
                    else display[1]
                )
                if _omits_experiment_version(row["fact"], scoped, row["citations"]):
                    raise ValueError("Reader review checkpoint omits the experiment version")
                if _mixes_separate_experiments(display[1], row["citations"]):
                    raise ValueError("Reader review checkpoint combines separate experiments")
                if _omits_alternate_build_scope(row["fact"], scoped, row["citations"]):
                    raise ValueError("Reader review checkpoint omits the measured build")
                if _omits_measured_result(row["kind"], row["fact"], display[1]):
                    raise ValueError("Reader review checkpoint omits the measured result")
                if row["kind"] == "result" and unbound_table_scope(
                    row["fact"], scoped, row["citations"]
                ):
                    raise ValueError(
                        "Reader review checkpoint omits a table condition at its result"
                    )
                if display[0] == "effects_and_limits" and _runtime_scope_issues(
                    display[1], row["citations"]
                ):
                    raise ValueError("Reader review checkpoint overstates a scoped runtime result")
    for fact in receipt.get("reference_only_facts", ()):
        if not all(
            _source_anchor_is_valid(ref, sources) for ref in fact["citations"]
        ) or not _reference_only_measurement(
            fact, receipt["key_facts"], fields["effects_and_limits"]
        ):
            raise ValueError("Reader review replay has an invalid reference-only result")
    if current_provenance_check and receipt["status"] == "verified":
        if repeated_effect(fields):
            raise ValueError("Reader review checkpoint repeats the method as its entire effect")
        if missing_execution_destination(fields):
            raise ValueError(
                "Reader review checkpoint does not explain the headline's execution move"
            )
        if _drops_retained_replay_write(fields):
            raise ValueError(
                "Reader review checkpoint headline removes the retained replay cache write"
            )
        if _unresolved_model_scope(fields):
            raise ValueError("Reader review checkpoint leaves the measured model unnamed")
        cache_scope = retained_cache_weight_scope(fields, sources)
        if cache_scope is not None and not cache_scope.is_stated(fields):
            raise ValueError(
                "Reader review checkpoint omits the validity condition for retaining the cache"
            )
        _, catalog = review_passages(sources)
        if partial_cache_recompute_conflict(fields, catalog):
            raise ValueError("Reader review checkpoint overstates the measured cache reuse")
        if any(comparison_metric_scope(fact["fact"], catalog) for fact in receipt["key_facts"]):
            raise ValueError("Reader review checkpoint changes the measured quantity")
        startup = measured_startup_recovery(catalog)
        if unconfirmed_startup_readiness(fields["effects_and_limits"], catalog):
            raise ValueError(
                "Reader review checkpoint infers startup readiness from the reproduction"
            )
        if startup is not None and not startup.is_stated(fields["effects_and_limits"]):
            raise ValueError("Reader review checkpoint omits a measured startup recovery")
        missing_method_proof, _, retired_method = method_proof_issues(
            receipt["fields"], sources, catalog
        )
        if missing_method_proof:
            raise ValueError("Reader review checkpoint lacks merged implementation proof")
        if parallel_scope_conflict(
            fields["optimization"],
            (ref["quote"] for ref in receipt["fields"]["optimization"]["citations"]),
        ):
            raise ValueError("Reader review checkpoint changes the cited parallel axis")
        effect_rows = [
            receipt["fields"]["effects_and_limits"],
            *(
                fact
                for fact in receipt["key_facts"]
                if any(field == "effects_and_limits" for field, _ in _fact_displays(fact))
            ),
        ]
        if retired_method and any(
            ref in retired_method for row in effect_rows for ref in row["citations"]
        ):
            raise ValueError(
                "Reader review checkpoint relies on retired implementation for its effects"
            )
        setting = runtime_setting(fields["optimization"], sources)
        if setting and setting.corrected_method:
            raise ValueError("Reader review checkpoint conflicts with an applied runtime setting")
        if serving_throughput_conflict(fields["effects_and_limits"], sources):
            raise ValueError("Reader review checkpoint conflicts with paired serving logs")
        if unreported_comparison_context(fields["effects_and_limits"], catalog):
            raise ValueError("Reader review checkpoint omits a comparison condition")
    if receipt["status"] == "verified":
        for field, check in receipt["fields"].items():
            if check.get("ok"):
                _validate_display_evidence(fields[field], check["citations"], sources)
        for fact in receipt["key_facts"]:
            if fact.get("present"):
                _validate_display_evidence(fact["fact"], fact["citations"], sources)
                for _, displayed in _fact_displays(fact):
                    _validate_display_evidence(displayed, fact["citations"], sources)
    passed = all(check["ok"] is True for check in receipt["fields"].values()) and all(
        fact["present"] is True for fact in receipt["key_facts"]
    )
    if receipt["status"] != ("verified" if passed else "needs_revision"):
        raise ValueError("Reader review replay status conflicts with the verdicts")


def rejected_reader_claims(record, sources):
    """Recover an explicit disputed assertion and its source evidence for a same-source retry."""
    try:
        receipt, fields = record["receipt"], record["final"]
        replay_reader_review(receipt, fields, sources)
        findings = list(receipt.get("rejected_claims", ()))
        if receipt["status"] == "needs_revision":
            effect = fields["effects_and_limits"]
            check = receipt["fields"]["effects_and_limits"]
            if not check["ok"] and check["citations"]:
                quote = next(
                    (text for text in _QUOTED_CLAIM.findall(check["note"]) if text in effect), None
                )
                if quote and not any(
                    _compact_claim(row["quote"]) == _compact_claim(quote) for row in findings
                ):
                    findings.append(
                        {
                            "quote": quote,
                            "draft": effect,
                            "note": check["note"],
                            "citations": check["citations"],
                        }
                    )
    except (KeyError, TypeError, ValueError):
        return ()
    return tuple(findings)


def checkpoint_reader_evidence(record, sources):
    """Carry stable missing facts, or request a new source-only plan for changing boundaries."""
    try:
        receipt = record["receipt"]
        if receipt["status"] != "needs_revision":
            return None, False
        fields = record["final"]
        replay_reader_review(receipt, fields, sources)
        facts = receipt["key_facts"]
        if receipt["fields"]["effects_and_limits"]["ok"] and not receipt.get("review_scope"):
            facts = [
                fact
                for fact in facts
                if not _reference_only_measurement(fact, facts, fields["effects_and_limits"])
            ]
        if not any(fact["present"] is False for fact in facts):
            return None, False
        if len(facts) > 3 or sum(fact["kind"] == "result" for fact in facts) != 1:
            return None, False
        recheck = receipt.get("recheck")
        if recheck and recheck["status"] == "needs_revision":
            if recheck["source_sha256"] != receipt["source_sha256"]:
                return None, False
            if set(reader_key_facts(recheck)) != set(reader_key_facts(receipt)):
                return None, all(
                    all(check["ok"] for check in review["fields"].values())
                    and any(
                        fact["kind"] == "boundary" and not fact["present"]
                        for fact in review["key_facts"]
                    )
                    for review in (receipt, recheck)
                )
        for fact in facts:
            excerpts = "\n".join(ref["quote"] for ref in fact["citations"])
            if not _fact_numbers_anchored(fact["fact"], excerpts):
                return None, False
        _, catalog = review_passages(sources)
        if any(
            comparison_metric_scope(fact["fact"], catalog)
            or profiled_component_conflict(fact["fact"], catalog)
            for fact in facts
        ):
            return None, False
    except (KeyError, TypeError, ValueError):
        return None, False
    return {
        "source_sha256": receipt["source_sha256"],
        "key_facts": facts,
        "scope": "prior_reader_review",
    }, False
