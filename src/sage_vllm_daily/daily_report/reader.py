"""Source and release checks for the reader projection, independent of Card approval."""

import hashlib
import html
import json
import re
from collections import Counter
from difflib import SequenceMatcher
from urllib.parse import unquote, urlsplit

from sage_vllm_daily.daily_report.benchmarks import protected_benchmark
from sage_vllm_daily.daily_report.environment_scope import (
    is_environment_default_source,
    retained_environment_default,
)
from sage_vllm_daily.daily_report.measurement_hints import table_measurement_hints
from sage_vllm_daily.daily_report.observed_comparisons import (
    ambiguous_positive_multiplier,
    ambiguous_speedup_direction,
    repair_speedup_direction,
)
from sage_vllm_daily.daily_report.prose import (
    PROSE_FIELDS,
    source_terms_readable,
    unexplained_english,
    without_paper_result_names,
)
from sage_vllm_daily.daily_report.runtime_settings import retained_integer_limit_hunk
from sage_vllm_daily.operators.search.screen_input import measurement_comparisons

FIELDS = ("title_zh", *PROSE_FIELDS)
LIMITS = dict(zip(FIELDS, (42, 130, 130, 320), strict=True))
PLACEHOLDER = re.compile(
    r"未通过自动核对|具体(?:情况|做法|结果|内容)见来源|尚未整理完成|首次分析未完成|"
    r"暂缺问题|仍待核对|尚不足以(?:概括|确认)|原始条目描述的改动为|"
    r"需要人工核查|中文标题暂未生成|没有已核实|归纳生成待核查|以原文为准|"
    r"(?:来源|原文)未(?:给出|说明|提供)(?:旧行为|原行为|实测|性能|对照|数字)|"
    r"(?:在|限于|适用于?)(?:该|上述)?(?:原文|来源|归档)(?:所述|给出|列出)的?(?:测试|配置|场景|范围|条件)|"
    r"暂无具体(?:说明|内容)|^\s*待核[实查]|"
    r"(?:旧稿|原稿|上一(?:轮|版)?稿|草稿[里中])(?:把|将|写成|说成|描述为|未写|没有写|(?:所)?称)"
    r"|(?:不能|不应|不要)(?:直接)?(?:写成|表述为)[“「\"](?:均|都|全部|没有|已|未|仅)"
)
_INCREASE_AS_DECREASE = re.compile(r"降(?:到|至)原来(?:的)?\s*([1-9]\d*(?:\.\d+)?)\s*倍")
_PERFORMANCE_EVIDENCE = re.compile(
    r"\b(?:TTFT|ITL|TPOT|throughput|latency|speedup|decode.step time)\b", re.I
)
_PERFORMANCE_READING = re.compile(r"\d[\d,.]*\s*(?:ms\b|[µμu]s\b|s\b|tok(?:ens)?/s\b|x\b|%)", re.I)
_READER_PERFORMANCE = re.compile(
    r"(?:吞吐|时延|延迟|耗时|首词元|首次响应|启动次数|内核启动|TTFT|TPOT|ITL)", re.I
)
_READER_MEMORY = re.compile(r"显存|内存|缓存(?:容量|占用|空间)")
_MEMORY_UNIT = r"(?:[KMGT](?:i)?B|[千兆吉太]字节)(?![A-Za-z0-9_.])"
_MEMORY_READING = re.compile(rf"(?<![A-Za-z0-9_.])\d[\d,.]*\s*{_MEMORY_UNIT}", re.I)
_MEMORY_PAIR = re.compile(
    rf"\d[\d,.]*\s*(?:{_MEMORY_UNIT})?\s*(?:→|->)\s*\d[\d,.]*\s*{_MEMORY_UNIT}",
    re.I,
)
_MEASURED_MEMORY = re.compile(
    r"\b(?:startup logs?|(?:measured|observed|recorded) (?:peak )?(?:GPU |device )?memory)\b",
    re.I,
)
_READER_READING = re.compile(
    r"\d[\d,.]*\s*(?:[毫微纳]?秒|(?:词元|请求)\s*/\s*秒|倍|次|[%％]|"
    r"(?:[uµμn]?s|ms|toks?/s|tokens?/s|req/s|requests?/s)\b)"
    r"|[零一二两三四五六七八九十百千万点]+(?:[毫微纳]?秒|倍|成)"
    r"|(?:百分之|每秒)\s*[\d零一二两三四五六七八九十百千万]",
    re.I,
)
_QUESTION_COUNT_AS_PERFORMANCE = re.compile(
    r"(?:吞吐(?:量|率)?|时延|延迟|耗时|首词等待)(?:的)?(?:读数|结果)?"
    r"(?:差异|差距|相差|差了|降低|下降|提升|增加|变化|波动|误差)"
    r"(?:\s|在|为|约|不到|少于|超过|不超过|最多|至多|大约|了)*"
    r"[\d零一二两三四五六七八九十百千万点.]+\s*(?:个|道)?(?:问题|测试题|题)"
)
_EVAL_SHOT = re.compile(
    r"(?<![A-Za-z0-9_.-])(?P<count>[0-9]+)(?:[ \t]*[-–][ \t]*|[ \t]+)shot(?![A-Za-z0-9_-])"
    r"(?:[ \t]*[（(]每题(?:提示(?:中)?)?(?:附带?|提供|给出)[ \t]*(?P=count)[ \t]*个示例[）)])?",
    re.I,
)
_REPEATED_EVAL_EXAMPLES = re.compile(
    r"(?P<examples>每题附[ \t]*(?P<count>[0-9]+)[ \t]*个示例)"
    r"[ \t]*[（(]每题(?:提示(?:中)?)?(?:附带?|提供|给出)[ \t]*(?P=count)[ \t]*个示例[）)]"
)
_CHINESE_EVAL_SIZE = re.compile(
    r"(?P<count>[\d,]+|[零〇一二两三四五六七八九十]+)[ \t]*(?:个|道|条)?[ \t]*"
    r"(?:样本|(?:测试题|题)(?:的)?(?:评测|测试|准确率))"
)
_SOURCE_EVAL_SIZE = re.compile(
    r"\b(?P<count>\d[\d,]*|zero|one|two|three|four|five|six|seven|eight|nine|ten)[ \t]+"
    r"(?:questions?|(?:eval(?:uation)? |test )?samples?)\b",
    re.I,
)
_PR_BASELINE = re.compile(
    r"\bon main\b[^;\r\n]*?(?P<prior>\d+(?:\.\d+)?\s*(?:ms|s))\s+with\s+#(?P<pr>\d+)"
    r"[^;\r\n]*?(?P<current>\d+(?:\.\d+)?\s*(?:ms|s))\s+with\s+this PR\b",
    re.I,
)
_PROFILE_COMPARISON = re.compile(
    r"\bprofile window,\s*N\s*=\s*(?P<a>\d+)\s+and\s+N\s*=\s*(?P<b>\d+)\s+identical\)"
    r"[^\r\n]*?(?P<before>\d+)\s*(?:->|→)\s*(?P<after>\d+)",
    re.I,
)
_COMPARISON_LINE = re.compile(r"(?:->|→|\bvs\.?\b|\bfrom\b.*\bto\b|\bon main\b|\bbaseline\b)", re.I)
_RESULT_LIMIT_LINE = re.compile(
    r"\b(?:noise band|run.to.run|does not claim|did not improve|unchanged|not re.run)\b", re.I
)
_TTFT_ESTIMATE = re.compile(
    r"\b(?:works out to|estimated|projected|extrapolated)\b[^\r\n%]{0,120}?"
    r"(?P<percent>\d+(?:\.\d+)?)\s*%\s*(?:in\s+)?TTFT\b",
    re.I,
)
_FIRST_TOKEN_LATENCY = re.compile(r"首字(?:等待|时延|延迟)|首词元(?:等待|时延|延迟)|TTFT", re.I)
_ESTIMATE_WORD = re.compile(r"估算|推算|推估|预计|推导")
_CHINESE_DECIMAL_DIGITS = str.maketrans("0123456789.", "零一二三四五六七八九点")
_FENCED_SAMPLE = re.compile(
    r"(?ms)^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?^ {0,3}(?P=fence)[ \t]*(?=\n|$)"
)
_READER_TERMS = {
    "cuda graph": "CUDA 图",
    "cuda-graph": "CUDA 图",
    "kv cache": "KV 缓存",
    "prefix cache": "前缀缓存",
    "warmup": "预热",
    "tokens": "词元",
    "token": "词元",
    "eager": "即时执行",
    "tok/s": "词元/秒",
    "token/s": "词元/秒",
    "tokens/s": "词元/秒",
    "tps/gpu": "单卡词元吞吐",
    "prefill": "预填充",
    "decode": "解码",
    "bf16": "BF16",
    "fp8": "FP8",
    "int4": "INT4",
    "latency": "延迟",
    "throughput": "吞吐",
    "softmax": "指数归一化",
    "ttft": "首词元等待时间",
    "tpot": "每个输出词元耗时",
    "tbt": "每个输出词元间隔",
    "slo": "时延目标",
    "gemm": "矩阵乘法",
    "triton_unfused": "未融合的 Triton 路径",
    "logits": "未归一化分数",
    "logit": "未归一化分数",
    "logprobs": "对数概率",
    "logprob": "对数概率",
    "dummy weights": "替代权重",
    "dummy-weight": "替代权重",
    "dummy 权重": "替代权重",
    "fake transport": "模拟传输",
    "mock transport": "模拟传输",
    "/dev/shm": "系统共享内存区",
    "speculative decoding": "推测解码",
    "投机解码": "推测解码",
    "投机草稿": "草稿",
    "投机器": "草稿生成器",
    "投机步": "推测解码步骤",
    "投机验证": "草稿验证",
    "投机配置": "推测解码配置",
    "投机接受": "草稿接受",
}
_READER_TERM = re.compile(
    r"(?<![\w./-])(?:" + "|".join(_READER_TERMS) + r")(?![a-zA-Z0-9_./-])",
    re.I | re.ASCII,
)
_PER_RANK = re.compile(r"(?:每|各|单)(?:个)?[ \t]*rank(?![a-zA-Z0-9_./-])[ \t]*", re.I)
_PD_REPLICAS = re.compile(
    r"(?<![A-Za-z0-9_.-])(?P<p>\d+)P[ \t]*\+?[ \t]*(?P<d>\d+)D(?![A-Za-z0-9_.-])",
    re.I,
)
_NAMED_INSTANCE_LAYOUT = re.compile(r"(?P<name>[A-Za-z][A-Za-z0-9_.-]*)-\[(?P<layout>[^\]\r\n]+)\]")
_VLLM_MIXED_INSTANCES = re.compile(r"(?P<count>\d+)M", re.I)
_VLLM_INSTANCE_SOURCE = re.compile(r"\b(?:instances?\s+of\s+vllm|vllm\s+instances?)\b", re.I)
_VLLM_COUPLED_SOURCE = re.compile(
    r"\bvllm\b[^.\r\n]{0,100}\bcouples?\b[^.\r\n]{0,60}\bprefill\b"
    r"[^.\r\n]{0,60}\bdecod(?:e|ing)\b",
    re.I,
)
_PERCENTILE = re.compile(r"(?<![A-Za-z0-9_.-])p(?P<rank>50|90|95|99)(?![A-Za-z0-9_.-])", re.I)
_CODE_LITERAL = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+){2,}\s*=\s*(?:0|1|[Tt]rue|[Ff]alse)"
    r"|(?:[a-z][a-z0-9]*_){2,}[a-z][a-z0-9]*"
    r")(?![A-Za-z0-9_])"
)
_ADDED_HELPER = re.compile(r"(?m)^\+[ \t]*(?:async )?def ([A-Za-z_]\w*)\(")
_ADDED_HELPER_USE = re.compile(
    r"(?m)^\+[ \t]*(?:[A-Za-z_]\w*[ \t]*=[ \t]*|(?:if|elif)[ \t]+(?:not[ \t]+)?)"
    r"([A-Za-z_]\w*)\("
)
_ADDED_DISPATCH = re.compile(r"(?m)^\+[ \t]*(?:if|elif)[ \t]+(\w+(?:\.\w+)*)(?=\(|:)")
_ADDED_MEMBER_SETTING = re.compile(r"(?m)^\+[ \t]*(self\.\w+)[ \t]*=[ \t]*(\w+)\(")
_ADDED_CONJUNCTION = re.compile(r"(?m)^\+[ \t]+and\b|^\+[^\n]*\) and\b")
_REBASE_NOTICE = re.compile(
    r"this pull request has merge conflicts(?:\s+that must be resolved before it can be merged"
    r"|\s+with the base branch)\.\s*please rebase (?:the PR|your branch)(?:, @[\w-]+)?\."
    r"(?:\s+https://docs\.github\.com/[^\s]+)?",
    re.I,
)
_TIME_UNITS_ZH = {"ns": "纳秒", "us": "微秒", "µs": "微秒", "μs": "微秒", "ms": "毫秒", "s": "秒"}
# SI seconds use lowercase s; uppercase S can be a model suffix or siemens.
_TIME_READING = re.compile(
    r"(?<![A-Za-z0-9_.])(?P<number>\d[\d,.]*[ \t]*)"
    r"(?P<unit>ns|us|µs|μs|ms|(?-i:s))(?![A-Za-z0-9_./-])",
    re.I,
)
_EXPERT_PADDING = re.compile(
    r"expert[^\r\n]{0,48}padd(?:ing|ed)|padd(?:ing|ed)[^\r\n]{0,48}expert|"
    r"专家(?:权重|参数)?的?零?填充(?:区|部分|区域|块)",
    re.I,
)
_LOGIT_SOURCE = re.compile(r"(?<![a-z])logits?(?![a-z])", re.I)
_DRAFT_LOGIT_SOURCE = re.compile(r"\bdraft(?:[ _-]model)?[ _-]logits?\b", re.I)
_LOGARITHM_SOURCE = re.compile(r"logarithm|log[ _-]*(?:probs?|probabilit|odds|sum[ _-]*exp)", re.I)
_LITERAL_LOGIT = re.compile(
    r"(?:稠密|密集|候选|输出|分页|(?:BF|FP)\d+)[ \t]*(?:的)?对数(?!概率|似然|几率)"
    r"|对数(?:计算|矩阵|分数|元素|几率|张量|缓冲)",
    re.I,
)
_LITERAL_DRAFT_LOGIT = re.compile(r"草稿(?:模型)?的?对数(?!概率|似然|几率)")
_LOGIT_SCORE_TERM = re.compile(r"(?:候选的?)?对数(?P<object>几率|张量|缓冲)")
_LOGIT_OBJECT_LABELS = (
    (
        re.compile(r"累[积计]对数(?:数量|个数|计数)?(?=$|[\s、，,。；;与及])"),
        re.compile(r"\bcu_num_logits\b", re.I),
        "累计分数数量",
    ),
    (
        re.compile(r"对数处理器"),
        re.compile(r"\blogits?[ _-]*processors?\b", re.I),
        "词元分数处理器",
    ),
)
_LOGPROB_ID_LIST = re.compile(r"\blog[ _-]*probs?[ _-]+ids?\b", re.I)
_LOGARITHM_EXPRESSION = re.compile(
    r"\blog(?:2|10)?\s*\(|\b(?:natural|cumulative) log\b|自然对数|取对数|对数(?:概率|似然|转换)",
    re.I,
)
_LOG_PROCESSOR_SOURCE = re.compile(r"\b(?:logs?|logging)[ _-]+processors?\b", re.I)
_LOGIT_STORAGE_LABEL = re.compile(
    r"(?P<prefix>(?P<stage>解码|预填充|草稿|浮点)(?:阶段|模型)?(?:所需)?的?)[ \t]*日志"
    r"(?=[ \t]*(?:缓冲|工作区|缓存|(?P<limit>上限)|(?:仍)?(?:沿用|保留)[^，。；\r\n]{0,10}预留))"
)
_LOGIT_RESERVE_LABEL = re.compile(
    r"(?P<prefix>(?P<stage>解码|预填充|草稿)(?:行数|(?:词元|令牌)数|批(?:次大小|大小|量))"
    r"[^，,。！？；;\r\n]{0,24}(?:预留|分配)[ \t]*)日志(?=[ \t]*(?:缓冲|工作区|缓存))"
)
_LOGIT_STORAGE_SOURCE = re.compile(
    r"\b(?P<stage>decode|prefill|draft)(?:[ _-]model)?[ _-]+logits?[ _-]+"
    r"(?P<object>buffers?|workspace|cache|cap|limit|tensors?)\b",
    re.I,
)
_FLOAT_LOGIT_SOURCE = re.compile(
    r"\b(?:float32|fp32|floating[- ]point)[ _-]+logits?\b|"
    r"(?<![A-Za-z])logits?\b[^.\r\n]{0,120}\b(?:float32|fp32|floating[- ]point)\b",
    re.I,
)
_LOG_STORAGE_SOURCE = re.compile(
    r"\b(?P<stage>decode|prefill|draft|float32|fp32|floating[- ]point)"
    r"(?:[ _-]+(?:phase|model|debug|trace)){0,2}[ _-]+(?:logs?|logging|logger)\b",
    re.I,
)
_LOG_STORAGE_FOR_STAGE = re.compile(
    r"\b(?:log(?:ging)?[ _-]+(?:buffers?|workspace|cache)|logs?|logging)\s+(?:for|during|in)\s+"
    r"(?:the\s+)?(?P<stage>decode|prefill|draft)\b",
    re.I,
)
_LOGIT_STORAGE_STAGE = {"解码": "decode", "预填充": "prefill", "草稿": "draft", "浮点": "float"}
_STARTUP_OOM_LABEL = re.compile(
    r"(?:启动|初始化)(?:时|阶段|期间)?(?:的)?(?:显存不足|显存溢出|\s*OOM)", re.I
)
_OOM = r"(?:OOM|out of memory)"
_RUNTIME_OOM_SOURCE = re.compile(
    rf"\b{_OOM}\b[^.\r\n]{{0,35}}\b(?:at runtime|on (?:its|the) first (?:long )?(?:prefill|request|decode))\b"
    rf"|\b(?:video|request|prefill|decode)\b[^.\r\n]{{0,100}}\bthen\b[^.\r\n]{{0,90}}\b{_OOM}\b",
    re.I,
)
_STARTUP_OOM_SOURCE = re.compile(
    rf"\b{_OOM}\b[^.\r\n]{{0,30}}\b(?:at|during|on) (?:startup|boot|initialization|warmup)\b"
    rf"|\b(?:startup|boot|initialization|warmup)\b\s+(?:fail(?:s|ed)? (?:with|due to)|hit(?:s)?|has)\s+{_OOM}\b",
    re.I,
)
_PROFILING_SOURCE = re.compile(r"\bprofil(?:ing|er)|\bprofile run\b", re.I)


def _misplaced_startup_oom(text, sources):
    if not _STARTUP_OOM_LABEL.search(text):
        return False
    sources = tuple(sources)
    return not any(_STARTUP_OOM_SOURCE.search(source) for source in sources) and any(
        _PROFILING_SOURCE.search(paragraph) and _RUNTIME_OOM_SOURCE.search(paragraph)
        for source in sources
        for paragraph in re.split(r"\r?\n[ \t]*\r?\n", source)
    )


def _repair_logit_storage_labels(text, sources):
    patterns = (_LOGIT_STORAGE_LABEL, _LOGIT_RESERVE_LABEL)
    if not any(pattern.search(text) for pattern in patterns):
        return text
    numerical, limits, logging = set(), set(), set()
    for source in sources:
        for match in _LOGIT_STORAGE_SOURCE.finditer(source):
            stage = match["stage"].lower()
            numerical.add(stage)
            if match["object"].lower() in {"cap", "limit"}:
                limits.add(stage)
        if _FLOAT_LOGIT_SOURCE.search(source):
            numerical.add("float")
        logging.update(match["stage"].lower() for match in _LOG_STORAGE_SOURCE.finditer(source))
        logging.update(match["stage"].lower() for match in _LOG_STORAGE_FOR_STAGE.finditer(source))
    if logging & {"float32", "fp32", "floating-point", "floating point"}:
        logging.add("float")
    supported = numerical - logging

    def replace_label(match):
        stage = _LOGIT_STORAGE_STAGE[match["stage"]]
        if stage in supported and (not match.groupdict().get("limit") or stage in limits):
            return match["prefix"] + "分数"
        return match[0]

    for pattern in patterns:
        text = pattern.sub(replace_label, text)
    return text


def _repair_logit_object_labels(text, sources):
    matching = [label for label in _LOGIT_OBJECT_LABELS if label[0].search(text)]
    if not matching:
        return text
    source = "\n".join(sources)
    # A list of probability IDs can be mentioned beside independent sampler inputs.
    math_source = _LOGPROB_ID_LIST.sub("", source)
    if (
        _LOGARITHM_SOURCE.search(math_source)
        or _LOGARITHM_EXPRESSION.search(math_source)
        or _LOG_PROCESSOR_SOURCE.search(source)
    ):
        return text
    for label, evidence, replacement in matching:
        if evidence.search(source):
            text = label.sub(replacement, text)
    return text


def reader_source_hash(sources):
    return hashlib.sha256(json.dumps(sources, ensure_ascii=False).encode()).hexdigest()


def _reader_instance_layout(match, sources):
    if _PD_REPLICAS.fullmatch(match["layout"]):
        return f"{match['name']}（{match['layout']}）"
    mixed = _VLLM_MIXED_INSTANCES.fullmatch(match["layout"])
    if match["name"].casefold() != "vllm" or mixed is None:
        return match[0]
    # M is ambiguous outside a named instance layout. Keep the original label
    # unless the paper identifies it as vLLM instances with coupled P/D stages.
    if not any(
        match[0].casefold() in source.casefold() and _VLLM_INSTANCE_SOURCE.search(source)
        for source in sources
    ):
        return match[0]
    if not any(
        (coupled := _VLLM_COUPLED_SOURCE.search(source))
        and not re.search(r"\b(?:not|never|no longer)\b", coupled[0], re.I)
        for source in sources
    ):
        return match[0]
    return f"{mixed['count']} 个未拆分的 {match['name']} 实例"


def paragraph(text, sources=()):
    sources = tuple(sources)
    text = re.sub(r"预\s*emption|\bpreemption\b", "抢占", text, flags=re.I)
    text = _READER_TERM.sub(lambda match: _READER_TERMS[match[0].casefold()], text.replace("`", ""))
    text = re.sub(r"(秒[ \t]*/[ \t]*)tokens?(?![A-Za-z0-9_./-])", r"\1词元", text, flags=re.I)
    text = _PER_RANK.sub(
        lambda match: {"每": "每个", "各": "各", "单": "单个"}[match[0][0]] + "并行进程", text
    )
    text = _NAMED_INSTANCE_LAYOUT.sub(lambda match: _reader_instance_layout(match, sources), text)
    text = _PD_REPLICAS.sub(
        lambda match: f"{match['p']} 个预填充实例配 {match['d']} 个解码实例", text
    )
    text = _PERCENTILE.sub(lambda match: f"第{match['rank']}百分位", text)
    text = _TIME_READING.sub(
        lambda match: match["number"].rstrip() + _TIME_UNITS_ZH[match["unit"].lower()],
        text,
    )
    text = _EVAL_SHOT.sub(
        lambda match: f"每题附 {match['count']} 个示例"
        if match["count"].strip("0")
        else "每题不附示例",
        text,
    )
    text = _REPEATED_EVAL_EXAMPLES.sub(r"\g<examples>", text)
    text = re.sub(r"(?<=[\u3400-\u9fff])[ \t]+(?=[\u3400-\u9fff])", "", text)
    if _LITERAL_DRAFT_LOGIT.search(text) or _LOGIT_SCORE_TERM.search(text):
        if _LITERAL_DRAFT_LOGIT.search(text) and any(
            _DRAFT_LOGIT_SOURCE.search(source) for source in sources
        ):
            text = _LITERAL_DRAFT_LOGIT.sub("草稿候选分数", text)
        if (
            _LOGIT_SCORE_TERM.search(text)
            and any(_LOGIT_SOURCE.search(source) for source in sources)
            and not any(_LOGARITHM_SOURCE.search(source) for source in sources)
        ):
            text = _LOGIT_SCORE_TERM.sub(
                lambda match: "候选分数" + ("" if match["object"] == "几率" else match["object"]),
                text,
            )
    text = _repair_logit_storage_labels(text, sources)
    text = _repair_logit_object_labels(text, sources)
    text = repair_speedup_direction(text, sources)
    parts = [line.strip() for line in text.splitlines() if line.strip()]
    return "".join(
        part + ("。" if i < len(parts) - 1 and part[-1] not in "。！？；.!?" else "")
        for i, part in enumerate(parts)
    )


def _reader_fact_issue(key, text, sources):
    if not isinstance(text, str) or not text.strip():
        return "缺少这个栏位。"
    if PLACEHOLDER.search(text):
        return "用来源里的具体行为替换过程说明。"
    if re.search(
        r"\b(?:reader_[a-z_]+|hybrid_[a-z_]+|paper_selection_[a-z_]+|priority_selection_skipped|budget:\s*(?:tokens?|seconds?|tool_calls?)\s+limit reached)\b",
        text,
    ):
        return "内部诊断信息不能进入读者正文。"
    if key == "title_zh" and _misplaced_startup_oom(text, sources):
        return "原文的启动剖析漏计了显存，显存不足发生在处理请求时。请把故障阶段写准确。"
    sources = tuple(sources)
    if (literal := _CODE_LITERAL.search(text)) and not any(
        literal[0] in source for source in sources
    ):
        return "正文含有来源未支持的命令或代码标识。"
    from sage_vllm_daily.daily_report.prose import unsupported_source_literals

    if unsupported_source_literals(text, sources):
        return "正文含有来源未支持的型号、命令或专名。"
    if any(float(ratio) > 1 for ratio in _INCREASE_AS_DECREASE.findall(text)):
        return "核对倍数和增减方向。原耗时与新耗时的比值不能写成新耗时是原来的倍数。"
    sources = tuple(sources)
    if issue := ambiguous_positive_multiplier(text, sources):
        return issue
    if _EXPERT_PADDING.search(text):
        if not any(_EXPERT_PADDING.search(source) for source in sources):
            return "原文不支持专家填充区这一改动对象。按来源描述实际涉及的组件。"
    if _LITERAL_DRAFT_LOGIT.search(text):
        if any(_DRAFT_LOGIT_SOURCE.search(source) for source in sources):
            return "草稿模型缓存的是候选词元的分数。用“草稿候选分数”说明缓存对象。"
    if _LITERAL_LOGIT.search(text):
        if any(_LOGIT_SOURCE.search(source) for source in sources) and not any(
            _LOGARITHM_SOURCE.search(source) for source in sources
        ):
            return "这里的 logits 是用来排序或选择候选的分数。按用途写成分数，别写成取对数。"
    if _repair_logit_storage_labels(text, sources) != text:
        return "这里的 logits 是数值分数。请用分数缓冲或分数工作区描述该对象。"
    if _repair_logit_object_labels(text, sources) != text:
        return "请按实际对象写成分数数量或词元分数处理器。"
    if key == "optimization" and re.search(r"(?:退出|退订)时(?:才)?发送", text):
        sources = tuple(sources)
        if any("the argument only when opting out" in source for source in sources):
            return "这里的 opting out 指显式取消默认清除并选择保留缓存，不是退出程序时发送参数。"
    if key in {"problem", "effects_and_limits"} and _FIRST_TOKEN_LATENCY.search(text):
        sources = tuple(sources)
        if _unqualified_ttft_estimate(text, sources):
            return "这组首字等待的百分比是原文推算值，请在同一句明确写出推算口径。"
    if key == "effects_and_limits":
        sources = tuple(sources)
        if _REPEATED_EVAL_EXAMPLES.search(text):
            return "同一项每题示例数只写一次，保留独立的评测题数。"
        if _QUESTION_COUNT_AS_PERFORMANCE.search(text):
            return "题数表示准确性评测的样本或差额。请把它与吞吐、等待时间分别表述，各用原文对应的单位。"
        if _shot_mistaken_for_test_size(text, sources):
            return "原文的 N-shot 是每题提示中附带 N 个示例。请分别写示例数和实际评测题数。"
        if ambiguous_speedup_direction(text) or re.search(
            r"(?:时延|延迟)[^，,。；]{0,14}提升\s*\d[^。；]{0,20}倍", text
        ):
            return "用来源里的实测耗时降幅或加速比表述，分清耗时变化和速度变化。"
        if re.fullmatch(
            r"该表仅在[^。]+(?:。[^。]+仍用原有选择逻辑)?。?", text
        ) and prefer_measured_effect(dict(enumerate(sources)), text):
            return "先写原文中的一项验证结果，再交代配置表的生效范围。"
        if baseline := omitted_comparison_baseline(text, sources):
            return f"同一对照包含直接上一版 #{baseline['pr']} 的 {baseline['prior']}，请与主线和本次读数并列。"
        if profile := omitted_profile_cases(text, sources):
            return (
                f"这组读数只来自请求数为 {profile['a']} 和 {profile['b']} 的采样，请写明实测批次。"
            )
    from sage_vllm_daily.daily_report.prose import _numeric_literals
    from sage_vllm_daily.daily_report.reader_delivery import _display_numbers_anchored

    excerpts = "\n".join(sources)
    if not _display_numbers_anchored(text, excerpts) and (
        _numeric_literals(text) - _numeric_literals(excerpts)
    ):
        return "正文数字或推算缺少来源支持。"
    return None


def reader_field_assessment(key, text, sources):
    """Structure, factual risks and editorial suggestions have separate authority."""
    sources = tuple(sources)
    usable = isinstance(text, str) and bool(text.strip()) and not PLACEHOLDER.search(text)
    risk = _reader_fact_issue(key, text, sources)
    notes = []
    if not usable:
        return {"content_usable": False, "fact_risks": [risk], "style_notes": []}
    if len(text) > LIMITS[key]:
        notes.append(
            f"当前有 {len(text)} 字，建议缩到 {LIMITS[key]} 字以内，并保留数字、条件与引用。"
        )
    if literal := _CODE_LITERAL.search(text):
        notes.append(f"建议用中文说明“{literal[0]}”的用途，保留来源规定的启用条件。")
    if any(char in text for char in "\n\r`") or (
        key == "title_zh" and re.search(r"[。！？：；]", text)
    ):
        notes.append("建议写一个自然段，标题只用一个短语。")
    chinese = len(re.findall(r"[\u3400-\u9fff]", text))
    remaining = without_paper_result_names(text, sources)
    latin = len(re.findall(r"[A-Za-z]", remaining))
    if (
        chinese < (5 if key == "title_zh" else 8)
        or latin > max(12, chinese)
        or not source_terms_readable(text, sources)
    ):
        terms = "、".join(unexplained_english(remaining)[:5])
        notes.append(
            "用中文描述对象和动作，只保留必要专名和型号。"
            + (f"优先把这些实现词换成中文或省去：{terms}。" if terms else "")
        )
    return {"content_usable": True, "fact_risks": [risk] if risk else [], "style_notes": notes}


def reader_field_issue(key, text, sources):
    result = reader_field_assessment(key, text, sources)
    return next(iter(result["fact_risks"]), None)


def compress_reader_candidate(fields, sources, compress):
    """One optional edit; any factual or conditional change keeps the original draft.

    A deliberately strict guard permits only whitespace/punctuation changes and
    deletion of exact duplicate sentences. Substantive rewrites require a new review.
    """
    original = dict(fields)
    revised = compress(dict(original))
    if not isinstance(revised, dict) or revised.keys() != original.keys():
        return original

    def statements(text):
        return set(filter(None, re.split(r"[。；;！!？?]+", re.sub(r"\s+", "", text))))

    if any(
        not isinstance(revised[key], str)
        or statements(text) != statements(revised[key])
        or reader_field_issue(key, revised[key], sources.values())
        or len(revised[key]) > LIMITS[key]
        for key, text in original.items()
    ):
        return original
    return revised


def reader_field(key, text, sources):
    return reader_field_issue(key, text, sources) is None


def _shot_mistaken_for_test_size(text, sources):
    sizes = _CHINESE_EVAL_SIZE.findall(text)
    if not sizes:
        return False
    from sage_vllm_daily.agents.research import _canonical_chinese_quantity, _numbers

    shots = {count.lstrip("0") or "0" for source in sources for count in _EVAL_SHOT.findall(source)}
    real_sizes = {
        number
        for source in sources
        for count in _SOURCE_EVAL_SIZE.findall(source)
        for number in _numbers(count)
    }
    only_shots = shots - real_sizes
    for size in sizes:
        count = size.replace(",", "")
        if not count.isdecimal():
            count = _canonical_chinese_quantity("", count)
        if (count.lstrip("0") or "0") in only_shots:
            return True
    return False


def _unqualified_ttft_estimate(text, sources):
    claims = [
        sentence
        for sentence in re.split(r"[。！？；\n]", text)
        if _FIRST_TOKEN_LATENCY.search(sentence) and not _ESTIMATE_WORD.search(sentence)
    ]
    for source in sources:
        for match in _TTFT_ESTIMATE.finditer(source):
            value = match["percent"]
            arabic = r"(?<![\d.])" + re.escape(value) + r"\s*[%％]"
            chinese = "百分之" + value.translate(_CHINESE_DECIMAL_DIGITS)
            chinese += r"(?![零一二两三四五六七八九十点])"
            if any(re.search(arabic, claim) or re.search(chinese, claim) for claim in claims):
                return True
    return False


def omitted_comparison_baseline(text, sources):
    def contains(reading):
        value, unit = re.fullmatch(r"([\d.]+)\s*(ms|s)", reading, re.I).groups()
        unit = "(?:毫秒|ms)" if unit.casefold() == "ms" else "(?:秒|s)"
        return re.search(r"(?<![\d.])" + re.escape(value) + r"\s*" + unit + r"(?![A-Za-z])", text)

    return next(
        (
            match
            for source in sources
            for match in _PR_BASELINE.finditer(source)
            if contains(match["current"]) and not contains(match["prior"])
        ),
        None,
    )


def omitted_profile_cases(text, sources):
    numbers = set(re.findall(r"\d+", text))
    return next(
        (
            match
            for source in sources
            for match in _PROFILE_COMPARISON.finditer(source)
            if {match["before"], match["after"]} <= numbers
            and not {match["a"], match["b"]} <= numbers
        ),
        None,
    )


def compact_reader_sources(sources):
    """Keep measurements and explanatory prose while removing long reproduction scripts."""
    return {
        key: stripped if len(stripped := _FENCED_SAMPLE.sub("", text).strip()) >= 80 else text
        for key, text in sources.items()
    }


def prefer_measured_effect(sources, text):
    """Give a representative observed result a chance when the draft only states behavior."""
    if (_READER_PERFORMANCE.search(text) and has_reader_reading(text)) or (
        _READER_MEMORY.search(text) and (_MEMORY_READING.search(text) or has_reader_reading(text))
    ):
        return False
    if any(
        _PERFORMANCE_EVIDENCE.search(source) and len(_PERFORMANCE_READING.findall(source)) >= 2
        for source in sources.values()
    ):
        return True
    for source_id, source in sources.items():
        if not (_MEASURED_MEMORY.search(source) and _MEMORY_PAIR.search(source)):
            continue
        tables = [item for item in measurement_comparisons(source, 0) if item["kind"] == "table"]
        for hint in table_measurement_hints(source_id, source, tables):
            context = " ".join([hint["heading"], *hint.get("setup", []), *hint.get("scope", [])])
            if _MEMORY_PAIR.search(hint["text"]) and _MEASURED_MEMORY.search(context):
                return True
    return False


def has_reader_reading(text):
    """Recognize a written time, rate, or relative change in Chinese or source units."""
    return bool(_READER_READING.search(text))


def measurement_passages(sources):
    """Surface short original comparisons and adjacent scope notes before prose writing."""
    ranked = []
    ranked_tables = []
    for source_id, source in sources.items():
        tables = [item for item in measurement_comparisons(source, 0) if item["kind"] == "table"]
        table_lines = {line.strip() for item in tables for line in item["text"].splitlines()}
        ranked_tables.extend(
            (1 if "version_note" in hint and "tested_revision" not in hint else 5, hint)
            for hint in table_measurement_hints(source_id, source, tables)
        )
        heading = ""
        for line in source.splitlines():
            line = line.strip()
            if line.startswith("#"):
                heading = line
            if line.startswith("|") or line in table_lines:
                continue
            if not 30 <= len(line) <= 1500 or line.startswith(("+", "- ", "import ", "#")):
                line = line.removeprefix("- ").strip() if line.startswith("- ") else ""
            if not line or len(line) > 1500:
                continue
            score = (4 if _PR_BASELINE.search(line) else 0) + (
                3 if _RESULT_LIMIT_LINE.search(line) or _TTFT_ESTIMATE.search(line) else 0
            )
            if _COMPARISON_LINE.search(line) and len(re.findall(r"\d+", line)) >= 2:
                score += 2 + bool(_PERFORMANCE_READING.search(line))
            if score:
                ranked.append(
                    (score, {"source_id": source_id, "heading": heading[:180], "text": line})
                )
    ranked.extend(sorted(ranked_tables, key=lambda row: -row[0])[:2])
    return [item for _, item in sorted(ranked, key=lambda row: -row[0])[:8]]


def anchored_reader_quotes(reply, fields, sources):
    """Only allow verbatim excerpts from the specified source into a retry packet."""
    if not isinstance(reply, dict):
        return {}
    excerpts = {}
    for key in fields:
        rows = reply.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows[:3]:
            if not isinstance(row, dict):
                continue
            source_id, quote = row.get("source_id"), row.get("quote")
            if not (
                isinstance(source_id, str)
                and source_id in sources
                and isinstance(quote, str)
                and 15 <= len(quote.strip()) <= 850
            ):
                continue
            source = " ".join(sources[source_id].split())
            for excerpt in (quote, html.unescape(quote)):
                if " ".join(excerpt.split()) in source:
                    excerpts.setdefault(key, []).append(
                        {"source_id": source_id, "quote": excerpt.strip()}
                    )
                    break
    return excerpts


def repeated_method(fields):
    def normalized(key):
        return re.sub(r"\W", "", fields.get(key, "")).casefold()

    method = normalized("optimization")
    return bool(method) and (
        method == normalized("title_zh")
        or SequenceMatcher(None, normalized("problem"), method).ratio() >= 0.8
    )


def repeated_effect(fields):
    """Find an effect that only restates method text and has no separate observed result."""
    effect = fields.get("effects_and_limits") or ""
    if has_reader_reading(effect) or re.search(r"实测|测得|验证|测试|对照|一致|持平", effect):
        return False
    method = re.sub(r"\W", "", fields.get("optimization") or "").casefold()
    sentences = [re.sub(r"\W", "", part).casefold() for part in re.findall(r"[^。！？]+", effect)]
    return bool(sentences) and all(
        len(sentence) >= 6 and sentence in method for sentence in sentences
    )


_DEVICE_MOVE = re.compile(
    r"(?:迁移|迁|移植|移动|移|转移|转|挪)(?:到|至)\s*(GPU|CPU|显卡|设备端|设备侧|主机)", re.I
)
_DEVICE_ACTION = re.compile(r"GPU|显卡|计算卡|显存|设备(?:端|侧|上)|CUDA", re.I)
_HOST_ACTION = re.compile(r"CPU|主机|宿主|处理器", re.I)


def missing_execution_destination(fields):
    """Locate an explicit move in the headline whose destination is absent from the method."""
    move = _DEVICE_MOVE.search(fields["title_zh"])
    if not move:
        return None
    pattern = _HOST_ACTION if move[1].lower() in {"cpu", "主机"} else _DEVICE_ACTION
    return None if pattern.search(fields["optimization"]) else move[1]


def method_without_repeated_readings(fields, sources):
    """Drop trailing benchmark sentences when their readings and limits recur in the result."""
    method = fields.get("optimization") or ""
    sentences = list(re.finditer(r"[^。！？]+[。！？]?", method))
    if len(sentences) < 2:
        return method

    def comparison_text(text):
        text = re.sub(r"张量并行(?:度)?\s*(?:为|=)?\s*(\d+)\s*路?", r"TP\1", text, flags=re.I)
        text = re.sub(r"(TP\d+)\s*形状", r"\1", text, flags=re.I)
        text = re.sub(r"(?<=形状)上(?=内核|算子)", "", text)
        text = re.sub(r"(?:由|从)(?=\s*(?:约\s*)?\d)", "从", text)
        text = text.replace("降到", "降至").replace("升到", "升至")
        return re.sub(r"[，、；;：:\s。！？]", "", text).removeprefix("在")

    effect = comparison_text(fields.get("effects_and_limits") or "")
    end = len(method)
    for sentence in reversed(sentences[1:]):
        text = sentence[0]
        if (
            not has_reader_reading(text)
            or not re.search(r"耗时|吞吐|延迟|时延|[快慢].{0,18}倍|(?:首字|首词元)等待", text)
            or re.search(r"改为|切换|新增|替代|沿用|回退|复用|保留|跳过", text)
        ):
            break
        position = 0
        for clause in re.split(r"[；;]", text):
            fragment = comparison_text(clause)
            position = effect.find(fragment, position)
            if len(fragment) < 12 or position == -1:
                break
            position += len(fragment)
        else:
            end = sentence.start()
            continue
        break
    shortened = method[:end].rstrip()
    if shortened != method and (
        repeated_method({**fields, "optimization": shortened})
        or not reader_field("optimization", shortened, sources)
    ):
        return method
    return shortened


def _reader_patch_rank(file):
    path = str(file.get("filename", ""))
    support = path.startswith((".", "docs/", "tests/", "benchmarks/")) or path.rsplit("/", 1)[
        -1
    ] in {
        "CMakeLists.txt",
        "pyproject.toml",
        "setup.py",
    }
    patch = file["patch"]
    return (support, not bool(re.search(r"(?m)^-[^-]", patch)))


def _reader_runtime_file(file):
    path = file.get("filename", "").casefold()
    parts = path.split("/")
    name = parts[-1]
    return (
        not _reader_patch_rank(file)[0]
        and not {"docs", "examples", "test", "tests", "benchmarks", "benches"}.intersection(
            parts[:-1]
        )
        and not (name.startswith(("test_", "bench_")) or name in {"tests.rs", "test.rs"})
        and name.rsplit(".", 1)[-1] in {"py", "rs", "c", "cc", "cpp", "cu", "cuh", "h", "hpp"}
    )


def _linked_patch_hunks(hunks, primary_index):
    """Keep a short new helper and its use in a changed setting or branch."""
    budget = 1100
    uses = {}
    for index, hunk in enumerate(hunks):
        if index == primary_index or len(hunk) <= budget:
            for match in _ADDED_HELPER_USE.finditer(hunk):
                uses.setdefault(match[1], []).append(index)
    for index, hunk in enumerate(hunks):
        if index == primary_index or len(hunk) > budget:
            continue
        for match in _ADDED_HELPER.finditer(hunk):
            for use in uses.get(match[1], ()):
                if use != index and (use == primary_index or len(hunk) + len(hunks[use]) <= budget):
                    return {index, use} - {primary_index}
    return set()


def _linked_dispatch_hunks(hunks, primary_index):
    """Keep a new conjunctive guard with the changed branch that uses it."""
    budget = 3000
    dispatches = {}
    for index, hunk in enumerate(hunks):
        for branch in _ADDED_DISPATCH.finditer(hunk):
            dispatches.setdefault(branch[1], set()).add(index)
    aliases = {}
    for index, hunk in enumerate(hunks):
        for setting in _ADDED_MEMBER_SETTING.finditer(hunk):
            if branches := dispatches.get(setting[1]):
                aliases.setdefault(setting[2], set()).update({index, *branches})
    for index, hunk in enumerate(hunks):
        helpers = list(_ADDED_HELPER.finditer(hunk))
        for helper_index, helper in enumerate(helpers):
            end = (
                helpers[helper_index + 1].start() if helper_index + 1 < len(helpers) else len(hunk)
            )
            if not _ADDED_CONJUNCTION.search(hunk, helper.end(), end):
                continue
            linked = dispatches.get(helper[1], aliases.get(helper[1], set())) - {index}
            if linked:
                matched = linked | {index}
                if sum(len(hunks[i]) for i in matched) <= budget:
                    return matched - {primary_index}
    return set()


def reader_dispatch_hunks(sources):
    """Locate the exact linked code excerpts already included in a reader source packet."""
    result = {}
    for source_id, source in sources.items():
        hunks = re.split(r"(?m)(?=^@@ )", source)
        if len(hunks) < 2:
            continue
        if indices := _linked_dispatch_hunks(hunks, None):
            result[source_id] = [hunks[index] for index in sorted(indices)]
    return result


def _reader_patch_excerpt(patch, *, keep_linked=False, keep_dispatch=False):
    limit = 2400
    if len(patch) <= limit:
        return patch
    # Prefer a bounded hunk with both sides of a changed runtime path.
    hunks = [hunk for hunk in re.split(r"(?m)(?=^@@ )", patch) if hunk]
    excerpts = [hunk if len(hunk) <= limit else hunk[:limit].rsplit("\n", 1)[0] for hunk in hunks]
    primary = max(
        range(len(excerpts)),
        key=lambda index: min(
            len(re.findall(r"(?m)^-[^-]", excerpts[index])),
            len(re.findall(r"(?m)^\+[^+]", excerpts[index])),
        ),
    )
    linked = set()
    if keep_linked:
        eligible = [
            excerpts[index] if index == primary else hunk for index, hunk in enumerate(hunks)
        ]
        if keep_dispatch:
            linked = _linked_dispatch_hunks(eligible, primary)
        if not linked:
            linked = _linked_patch_hunks(eligible, primary)
    return "\n".join(
        excerpts[primary] if index == primary else hunks[index]
        for index in sorted({primary, *linked})
    )


class _CodeOnlySources(dict):
    """A source-path receipt whose current evidence is the collected versioned patch."""


def _reader_patch_sections(
    patch, material_id, citations=(), *, keep_dispatch=False, keep_limit_context=False
):
    files = sorted(
        (
            file
            for file in patch["files"]
            if isinstance(file, dict) and isinstance(file.get("patch"), str) and file["patch"]
        ),
        key=_reader_patch_rank,
    )
    anchors = {}
    for citation in citations:
        index = re.fullmatch(r"/(\d+)/patch", citation.source_field or "")
        if (
            index is None
            or citation.segment_id != f"patch-{index[1]}"
            or len(citation.quote) > 2400
        ):
            continue
        # The planning JSON index and response IDs do not survive collection replay.
        # Rebind the exact quote against this report's already admissible diff.
        matches = [
            file["filename"]
            for file in files
            if file.get("filename")
            and not _reader_patch_rank(file)[0]
            and file["patch"][citation.start : citation.end] == citation.quote
        ]
        if len(matches) == 1:
            anchors.setdefault(matches[0], citation.quote)
    if anchors:
        files.sort(key=lambda file: file.get("filename") not in anchors)
    # In a mixed-language patch, metadata and examples can otherwise consume
    # the entire excerpt budget. Preserve any already bound shortlist quote.
    if len(files) > 4 and not any(_reader_runtime_file(file) for file in files[:4]):
        files.sort(
            key=lambda file: (file.get("filename") not in anchors, not _reader_runtime_file(file))
        )
    sections = []
    for index, file in enumerate(files[:4]):
        filename = file.get("filename", index)
        excerpt = _reader_patch_excerpt(
            file["patch"],
            keep_linked=not _reader_patch_rank(file)[0],
            keep_dispatch=keep_dispatch,
        )
        if (quote := anchors.get(filename)) and quote not in excerpt:
            excerpt = quote
        if keep_limit_context and str(filename).endswith(".py") and _reader_runtime_file(file):
            if limit_hunk := retained_integer_limit_hunk(file["patch"], excerpt):
                excerpt = "\n".join((limit_hunk, excerpt))
        sections.append((f"{material_id}:{filename}", f"{file.get('filename', '')}\n{excerpt}"))
    return sections, bool(anchors) and len(anchors) == len(citations)


def archived_reader_sources(
    collection,
    day,
    originals,
    *,
    keep_dispatch=False,
    keep_limit_context=False,
    keep_env_defaults=True,
):
    """Use the same cutoff and matching version as SearchEvents, even without a Card."""
    from sage_vllm_daily.collectors.snapshot import daily_window
    from sage_vllm_daily.daily_report.merged_method import archived_scope_correction
    from sage_vllm_daily.operators.search._initial_evidence import (
        _split_materials,
        diff_payload,
        latest_admissible_diff,
    )

    if collection is None:
        return {}
    if collection.request.window != type(collection.request.window).for_day(day):
        raise ValueError("Reader collection does not cover the report date")
    if not collection.records:
        return {}
    _, cutoff = daily_window(day)
    materials = {m.material_id: m for m in collection.materials}
    shortlist = {
        receipt.record_id: receipt.shortlist.citations
        for source in collection.request.sources
        if source.source_type == "github"
        for receipt in source.screening_receipts
        if receipt.shortlist is not None and receipt.shortlist.status == "selected"
    }
    patch_options = {"keep_dispatch": keep_dispatch}
    if keep_limit_context:
        patch_options["keep_limit_context"] = True
    output = {}
    for record in collection.records:
        if not record.record_id.startswith("github:pull:"):
            continue
        eligible, _ = _split_materials(record, materials, cutoff)
        card = originals.get(record.record_id)
        version = getattr(getattr(card, "event", None), "version", None)
        if version is None:
            diff = latest_admissible_diff(collection, record, cutoff)
        else:
            diff = materials.get(version.patch.material_id) if version.patch else None
        sections = [
            (m.material_id, m.content[: 18000 if m.kind == "pr_body" else 2500])
            for m in eligible
            if m.kind != "code_diff"
            and not (
                m.kind == "issue_comment" and _REBASE_NOTICE.fullmatch(" ".join(m.content.split()))
            )
        ]
        witness = None
        if diff is not None and diff in eligible and (patch := diff_payload(diff)):
            patch_sections, selected_from_patch = _reader_patch_sections(
                patch,
                diff.material_id,
                shortlist.get(record.record_id, ()),
                **patch_options,
            )
            if keep_env_defaults and patch_sections:
                runtime_files = {
                    file["filename"]: file["patch"]
                    for file in patch["files"]
                    if isinstance(file, dict)
                    and isinstance(file.get("patch"), str)
                    and file["patch"]
                    and str(file.get("filename", "")).startswith(("vllm/", "vllm_ascend/"))
                    and str(file["filename"]).endswith(".py")
                    and _reader_runtime_file(file)
                }
                witness = retained_environment_default(
                    diff.material_id, runtime_files, patch_sections
                )
            if selected_from_patch and not any(m.kind == "pr_body" for m in eligible):
                # An issue or review comment in the date window can describe an
                # earlier revision. Keep the independent source-path proof here.
                output[record.record_id] = _CodeOnlySources(
                    [*patch_sections, *([witness] if witness else [])]
                )
                continue
            sections[1:1] = patch_sections
            body = next((m.content for m in eligible if m.kind == "pr_body"), "")
            if body and (
                correction := archived_scope_correction(
                    record,
                    materials,
                    patch["head_sha"],
                    body,
                    patch_sections,
                    cutoff,
                )
            ):
                sections.insert(1 + len(patch_sections), correction)
        output[record.record_id] = dict(sections[:6])
        if witness:
            key, text = witness
            output[record.record_id][key] = text
    return output


def _cited_reader_excerpt(text, quotes):
    """Keep one original, bounded passage containing the written card's citations."""
    excerpt = text[:8000]
    if all(quote in excerpt for quote in quotes):
        return excerpt
    starts = [text.find(quote) for quote in quotes]
    if any(start < 0 for start in starts):
        raise ValueError("reader_source_evidence_unavailable")
    first = min(starts)
    last = max(start + len(quote) for start, quote in zip(starts, quotes))
    if last - first > 8000:
        raise ValueError("reader_source_evidence_budget_exceeded: cited passage exceeds 8000 chars")
    start = max(0, first - 400, last - 8000)
    return text[start : start + 8000]


PAPER_READER_SOURCE_CHARACTERS = 32000


class _ReaderSources(dict):
    """An ordinary source mapping with private evidence-budget omissions."""

    def __init__(self):
        super().__init__()
        self.omitted_blocks = []


class _ReaderSourceBudgetError(ValueError):
    def __init__(self, omitted_blocks):
        self.omitted_blocks = omitted_blocks
        super().__init__("reader_source_evidence_budget_exceeded: no whole paper block fits")


def _paper_reader_sources(card):
    """Hand off bounded, version-pinned original paper material without row loss."""
    from sage_vllm_daily.lookup.arxiv import is_unavailable

    event = card.event
    if not event.version or not re.fullmatch(r"v[1-9]\d*", event.version):
        raise ValueError("reader_paper_version_required")
    expected = event.arxiv_id + event.version
    sources, seen, total = _ReaderSources(), set(), 0
    for item in card.evidence_items:
        if is_unavailable(item) or not item.text.strip():
            continue
        if item.source_type not in {"arxiv_abstract", "arxiv_section", "arxiv_table"}:
            raise ValueError("reader_paper_source_type_invalid")
        locator = urlsplit(item.locator)
        kind, separator, identifier = unquote(locator.path).lstrip("/").partition("/")
        if (
            locator.scheme not in {"http", "https"}
            or locator.hostname not in {"arxiv.org", "www.arxiv.org"}
            or locator.username
            or locator.password
            or not separator
            or kind not in {"abs", "html", "pdf"}
            or identifier.removesuffix(".pdf") != expected
        ):
            raise ValueError("reader_paper_source_version_mismatch")
        identity = (item.source_type, item.locator, item.text)
        if identity in seen:
            continue
        seen.add(identity)
        source_id = f"{item.item_id} | {item.locator}"
        size = len(source_id) + len(item.text)
        if total + size > PAPER_READER_SOURCE_CHARACTERS:
            sources.omitted_blocks.append(
                {"source_id": source_id, "characters": len(item.text), "reason": "evidence_budget"}
            )
            continue
        total += size
        sources[source_id] = item.text
    if not sources:
        if sources.omitted_blocks:
            raise _ReaderSourceBudgetError(sources.omitted_blocks)
        raise ValueError("reader_source_evidence_unavailable: paper has no original material")
    return sources


def reader_sources(card, archived):
    from sage_vllm_daily.schemas import PaperEvent, PaperSubject

    content = getattr(card, "report_content", None)
    if content is None and isinstance(getattr(card, "event", None), (PaperEvent, PaperSubject)):
        return _paper_reader_sources(card)
    refs = [ref for unit in content.packet.units for ref in unit.source_refs] if content else []
    quotes = {}
    for ref in refs:
        quotes.setdefault(ref.source_id, []).append(ref.quote)
    sources = {
        key: text for key, text in archived.items() if not is_environment_default_source(key)
    }
    extra = {key: text for key, text in archived.items() if is_environment_default_source(key)}
    if card is not None and not isinstance(archived, _CodeOnlySources):
        for item in card.evidence_items:
            if item.source_type in {"comment", "issue_comment"} and _REBASE_NOTICE.fullmatch(
                " ".join(item.text.split())
            ):
                continue
            if item.source_type != "diff" or not sources:
                if item.item_id not in sources and item.item_id not in extra:
                    sources[item.item_id] = _cited_reader_excerpt(
                        item.text, quotes.get(item.item_id, [])
                    )
    required = {}
    available = sources | extra
    for ref in refs:
        # Archived PR patch sections may use file-specific IDs instead of the
        # analysis card's whole-diff ID. Keep their independent source selection.
        source_id = ref.source_id
        if ref.quote not in available.get(source_id, ""):
            source_id = next((key for key, text in available.items() if ref.quote in text), None)
        if source_id is None:
            raise ValueError(f"reader_source_evidence_unavailable: {ref.source_id}")
        if source_id not in extra:
            required[source_id] = sources[source_id]
    if len(required) > 8:
        raise ValueError("reader_source_evidence_budget_exceeded: more than 8 cited sources")
    return dict(list((required | sources).items())[:8]) | extra


def reader_placement_chapter(receipt, sources):
    """Resolve a verified source-bound placement independently of the upstream Card."""
    from sage_vllm_daily.daily_report.production import SECTION_CHAPTER

    if not isinstance(receipt, dict):
        raise ValueError("Missing reader placement receipt")
    chapter = SECTION_CHAPTER.get(receipt.get("section_id"))
    quote = receipt.get("quote")
    if (
        receipt.get("source_sha256") != reader_source_hash(sources)
        or not isinstance(quote, str)
        or not quote.strip()
        or quote not in sources.get(receipt.get("source_id"), "")
        or chapter in {None, "papers"}
    ):
        raise ValueError("Reader placement receipt does not match the original sources")
    return chapter


def apply_reader_projection(
    batch,
    originals,
    archived,
    writer,
    *,
    protect_benchmarks=True,
    audit=None,
    isolate_paper_failures=False,
    replayed_paper_failures=None,
    isolate_entry_failures=False,
    selected_paper_ids=(),
    on_entry_failure=None,
):
    """Keep the upstream status and placement while replacing display prose only."""
    blockers = {}
    written = {}

    def checked(content, card_id, record_id):
        card = originals.get(card_id)
        sources = acquire(
            card,
            card_id,
            record_id,
            isolate_entry_failures or (isolate_paper_failures and content.chapter == "papers"),
        )
        if sources is None:
            return None
        if isolate_entry_failures or (isolate_paper_failures and content.chapter == "papers"):
            previous = (replayed_paper_failures or {}).get(card_id)
            if previous is not None:
                if previous["source_sha256"] != reader_source_hash(sources):
                    raise ValueError("Deferred paper replay uses different evidence")
                blockers[card_id] = previous
                return None
            return attempt(check_fields, content, card_id, sources, isolate=True)
        return attempt(check_fields, content, card_id, sources)

    def acquire(card, card_id, record_id, isolate):
        try:
            return reader_sources(card, archived.get(record_id, {}))
        except (ValueError, OSError, TypeError, KeyError) as error:
            if not isolate:
                raise
            failure = {
                "source_sha256": reader_source_hash({}),
                "error_code": "reader_source_unavailable",
            }
            if omitted := getattr(error, "omitted_blocks", None):
                failure.update(
                    error_code="reader_source_budget_exceeded", omitted_source_blocks=omitted
                )
            blockers[card_id] = failure
            if on_entry_failure is not None:
                on_entry_failure(card_id, failure)
            return None

    def attempt(operation, content, card_id, sources, *, isolate=False):
        try:
            return operation(content, card_id, sources)
        except HybridDeepFailed as error:
            # The routing layer already charged the failed deep call. Preserve
            # that failure and continue accumulating independent reader checkpoints.
            failure = {
                "source_sha256": reader_source_hash(sources),
                "error_code": "hybrid_deep_failed",
                "error_type": type(error).__name__,
                "cause_type": type(error.__cause__).__name__,
            }
            blockers[card_id] = failure
            if on_entry_failure is not None:
                on_entry_failure(card_id, failure)
            return written.get(card_id, content)
        except (ReaderReviewProtocol, RelationAuditError, BudgetExceeded) as error:
            if not isolate:
                raise
            if isinstance(error, BudgetExceeded):
                code = f"budget: {error.resource} limit reached"
            else:
                code = str(error)
                code = code if re.fullmatch(r"[a-z_]+", code) else type(error).__name__
            blockers[card_id] = {
                "source_sha256": reader_source_hash(sources),
                "error_code": code,
            }
            return written.get(card_id, content)
        except (HarnessError, ReportModelUnavailable, ValueError) as error:
            if not isolate:
                raise
            blockers[card_id] = {
                "source_sha256": reader_source_hash(sources),
                "error_code": "reader_model_unavailable"
                if isinstance(error, (HarnessError, ReportModelUnavailable))
                else "reader_entry_failed",
            }
            return written.get(card_id, content)

    def check_fields(content, card_id, sources):
        fields = {key: getattr(content, key) for key in FIELDS}
        benchmark = protected_benchmark(sources) if protect_benchmarks else None
        if benchmark and (
            fields["effects_and_limits"] != benchmark.render() or content.body is not None
        ):
            return recover(content, card_id, sources)
        if all(
            reader_field(key, text, sources.values()) for key, text in fields.items()
        ) and not repeated_method(fields):
            return projected(content, card_id, fields, sources) if audit is not None else None
        return recover(content, card_id, sources)

    def recover(content, card_id, sources):
        fields = dict(writer(card_id, sources)) if sources else {}
        if protect_benchmarks and (benchmark := protected_benchmark(sources)):
            fields["effects_and_limits"] = benchmark.render()
        missing = [
            key for key in FIELDS if not reader_field(key, fields.get(key), sources.values())
        ]
        if not missing and repeated_method(fields):
            missing = ["optimization"]
        if missing:
            blockers[card_id] = {"fields": missing, "sources": list(sources)}
            return content
        return projected(content, card_id, fields, sources)

    def projected(content, card_id, fields, sources):
        # An interrupted audit must not discard a complete writer draft.
        written[card_id] = content.model_copy(
            update={
                **fields,
                "body": None,
                "original_title": content.original_title or content.title_zh,
                "title_status": "generated",
                "title_error": None,
            }
        )
        if audit is not None:
            fields = audit(card_id, {key: fields[key] for key in FIELDS}, sources)
            if not isinstance(fields, dict) or not all(
                isinstance(fields.get(key), str) and fields[key].strip() for key in FIELDS
            ):
                raise ReaderReviewProtocol("reader_fields_or_sources_missing")
        return content.model_copy(
            update={
                **{key: fields[key] for key in FIELDS},
                "body": None,
                "reader_checked": True,
                "original_title": content.original_title or content.title_zh,
                "title_status": "generated",
                "title_error": None,
            }
        )

    from sage_vllm_daily.agents.harness import BudgetExceeded, HarnessError
    from sage_vllm_daily.contracts.daily_report import ReportContent
    from sage_vllm_daily.daily_report.generation import ReportModelUnavailable
    from sage_vllm_daily.daily_report.model_routing import HybridDeepFailed
    from sage_vllm_daily.daily_report.reader_delivery import ReaderReviewProtocol
    from sage_vllm_daily.daily_report.relation_audit import RelationAuditError

    for raw in batch.cards:
        content = ReportContent.model_validate(raw["display_content"])
        identity = raw["card_id"]
        updated = checked(content, identity, identity)
        if updated is not None:
            raw["display_content"] = updated.model_dump(mode="json")
    if batch.pending_in_body:
        for item in batch.pending_cards:
            if item.source_type == "paper" and not batch.pending_papers_in_body:
                continue
            record_id = item.work_id.replace("github:", "github:pull:", 1).replace("#", ":", 1)
            sources = acquire(
                originals.get(item.card_id), item.card_id, record_id, isolate_entry_failures
            )
            if sources is None:
                continue
            previous = (replayed_paper_failures or {}).get(item.card_id)
            if isolate_entry_failures and previous is not None:
                if previous["source_sha256"] != reader_source_hash(sources):
                    raise ValueError("Deferred reader replay uses different evidence")
                blockers[item.card_id] = previous
                continue
            item.content = attempt(
                recover, item.content, item.card_id, sources, isolate=isolate_entry_failures
            )
    return blockers


def reader_publication_sources(batch, originals, archived, *, isolate=False):
    """Rebuild current source packets for visible entries and declared omissions."""
    from sage_vllm_daily.daily_report.adapter import adapt_cards

    all_entries = batch.model_copy(
        update={
            "reader_ready_ids": None,
            "reader_draft_ids": None,
            "pending_in_body": True,
            "pending_papers_in_body": True,
        }
    )

    def material(item):
        try:
            return reader_sources(
                originals.get(item.card_id),
                archived.get(
                    item.card_id,
                    archived.get(
                        item.work_id.replace("github:", "github:pull:", 1).replace("#", ":", 1),
                        {},
                    ),
                ),
            )
        except (ValueError, OSError, TypeError, KeyError):
            if not isolate:
                raise
            return {}

    return {item.card_id: material(item) for item in adapt_cards(all_entries)}


def reader_publication_decisions(batch, originals, sources, receipts, *, failures=None):
    """Evaluate the actual projection, including entries omitted from publication."""
    from sage_vllm_daily.daily_report.adapter import adapt_cards
    from sage_vllm_daily.daily_report.publication import aggregate_publication, decide_publication

    all_entries = batch.model_copy(
        update={
            "reader_ready_ids": None,
            "reader_draft_ids": None,
            "pending_in_body": True,
            "pending_papers_in_body": True,
        }
    )
    return aggregate_publication(
        decide_publication(
            item.card_id,
            receipts.get(item.card_id),
            {key: getattr(item.content, key) for key in FIELDS},
            sources.get(item.card_id, {}),
            upstream_card=originals.get(item.card_id),
            failure="format"
            if item.card_id in receipts and item.content.body is not None
            else (failures or {}).get(item.card_id),
        )
        for item in adapt_cards(all_entries)
    )


def compact_overview_source(entries):
    """A fallback uses actual reader titles, without synthesizing unsupported effects."""
    counts = Counter(e["chapter"] for e in entries)
    paragraphs = []
    for chapter, _ in counts.most_common(2):
        titles = list(
            dict.fromkeys(e["title"].rstrip("。") for e in entries if e["chapter"] == chapter)
        )
        label = chapter.split(" ", 1)[-1].replace("Prefill ", "").replace("Decode ", "")
        if titles:
            paragraphs.append(f"{label}方面，" + "、".join(titles[:3]) + "。")
    return "\n\n".join(paragraphs)
