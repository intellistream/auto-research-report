"""Source and release checks for the reader projection, independent of Card approval."""

import hashlib
import html
import json
import re
from collections import Counter
from difflib import SequenceMatcher

from sage_vllm_daily.daily_report.benchmarks import protected_benchmark
from sage_vllm_daily.daily_report.prose import (
    PROSE_FIELDS,
    source_terms_readable,
    unexplained_english,
)

FIELDS = ("title_zh", *PROSE_FIELDS)
LIMITS = dict(zip(FIELDS, (42, 130, 130, 235), strict=True))
PLACEHOLDER = re.compile(
    r"未通过自动核对|具体(?:情况|做法|结果|内容)见来源|尚未整理完成|首次分析未完成|"
    r"暂缺问题|仍待核对|尚不足以(?:概括|确认)|原始条目描述的改动为|"
    r"需要人工核查|中文标题暂未生成|没有已核实|归纳生成待核查|以原文为准|"
    r"来源未(?:给出|说明)(?:旧行为|原行为)|暂无具体(?:说明|内容)|^\s*待核[实查]"
)
_INCREASE_AS_DECREASE = re.compile(r"降(?:到|至)原来(?:的)?\s*([1-9]\d*(?:\.\d+)?)\s*倍")
_PERFORMANCE_EVIDENCE = re.compile(r"\b(?:TTFT|ITL|TPOT|throughput|latency|speedup|decode.step time)\b", re.I)
_PERFORMANCE_READING = re.compile(r"\d[\d,.]*\s*(?:ms\b|[µμu]s\b|s\b|tok(?:ens)?/s\b|x\b|%)", re.I)
_READER_PERFORMANCE = re.compile(r"(?:吞吐|时延|延迟|耗时|首词元|首次响应|启动次数|内核启动|TTFT|TPOT|ITL)", re.I)
_READER_READING = re.compile(r"\d[\d,.]*\s*(?:[毫微纳]?秒|词元/秒|倍|次|%|ms\b|s\b|tok/s\b)", re.I)
_PR_BASELINE = re.compile(
    r"\bon main\b[^;\r\n]*?(?P<prior>\d+(?:\.\d+)?\s*(?:ms|s))\s+with\s+#(?P<pr>\d+)"
    r"[^;\r\n]*?(?P<current>\d+(?:\.\d+)?\s*(?:ms|s))\s+with\s+this PR\b", re.I,
)
_PROFILE_COMPARISON = re.compile(
    r"\bprofile window,\s*N\s*=\s*(?P<a>\d+)\s+and\s+N\s*=\s*(?P<b>\d+)\s+identical\)"
    r"[^\r\n]*?(?P<before>\d+)\s*(?:->|→)\s*(?P<after>\d+)", re.I,
)
_COMPARISON_LINE = re.compile(r"(?:->|→|\bvs\.?\b|\bfrom\b.*\bto\b|\bon main\b|\bbaseline\b)", re.I)
_RESULT_LIMIT_LINE = re.compile(r"\b(?:noise band|run.to.run|does not claim|did not improve|unchanged|not re.run)\b", re.I)
_FENCED_SAMPLE = re.compile(r"(?ms)^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?^ {0,3}(?P=fence)[ \t]*(?=\n|$)")
_READER_TERMS = {
    "cuda graph": "CUDA 图", "kv cache": "KV 缓存", "prefix cache": "前缀缓存",
    "warmup": "预热", "tokens": "词元", "token": "词元", "eager": "即时执行",
    "prefill": "预填充", "decode": "解码", "bf16": "BF16", "fp8": "FP8",
    "latency": "延迟", "throughput": "吞吐", "softmax": "指数归一化",
}
_READER_TERM = re.compile(
    r"(?<![\w./-])(?:" + "|".join(_READER_TERMS) + r")(?![a-zA-Z0-9_./-])", re.I | re.ASCII,
)
_EXPERT_PADDING = re.compile(
    r"expert[^\r\n]{0,48}padd(?:ing|ed)|padd(?:ing|ed)[^\r\n]{0,48}expert|"
    r"专家(?:权重|参数)?的?零?填充(?:区|部分|区域|块)", re.I,
)


def reader_source_hash(sources):
    return hashlib.sha256(json.dumps(sources, ensure_ascii=False).encode()).hexdigest()


def paragraph(text):
    text = re.sub(r"预\s*emption|\bpreemption\b", "抢占", text, flags=re.I)
    text = _READER_TERM.sub(lambda match: _READER_TERMS[match[0].casefold()], text.replace("`", ""))
    text = re.sub(r"(?<=[\u3400-\u9fff])[ \t]+(?=[\u3400-\u9fff])", "", text)
    parts = [line.strip() for line in text.splitlines() if line.strip()]
    return "".join(
        part + ("。" if i < len(parts) - 1 and part[-1] not in "。！？；.!?" else "")
        for i, part in enumerate(parts)
    )


def reader_field_issue(key, text, sources):
    if not isinstance(text, str) or not text.strip():
        return "缺少这个栏位。"
    if PLACEHOLDER.search(text):
        return "用来源里的具体行为替换过程说明。"
    if any(float(ratio) > 1 for ratio in _INCREASE_AS_DECREASE.findall(text)):
        return "核对倍数和增减方向。原耗时与新耗时的比值不能写成新耗时是原来的倍数。"
    if _EXPERT_PADDING.search(text):
        sources = tuple(sources)
        if not any(_EXPERT_PADDING.search(source) for source in sources):
            return "原文不支持专家填充区这一改动对象。按来源描述实际涉及的组件。"
    if key == "optimization" and re.search(r"(?:退出|退订)时(?:才)?发送", text):
        sources = tuple(sources)
        if any("the argument only when opting out" in source for source in sources):
            return "这里的 opting out 指显式取消默认清除并选择保留缓存，不是退出程序时发送参数。"
    if key == "effects_and_limits":
        sources = tuple(sources)
        if re.search(r"(?:时延|延迟)[^。；]{0,14}提升\s*\d[^。；]{0,20}倍", text):
            return "延迟越低越好。请明确写耗时如何变化，或把加速倍数写成速度指标。"
        if re.fullmatch(r"该表仅在[^。]+(?:。[^。]+仍用原有选择逻辑)?。?", text) and prefer_measured_effect(
            dict(enumerate(sources)), text
        ):
            return "先写原文中的一项验证结果，再交代配置表的生效范围。"
        if baseline := omitted_comparison_baseline(text, sources):
            return f"同一对照包含直接上一版 #{baseline['pr']} 的 {baseline['prior']}，请与主线和本次读数并列。"
        if profile := omitted_profile_cases(text, sources):
            return f"这组读数只来自请求数为 {profile['a']} 和 {profile['b']} 的采样，请写明实测批次。"
    if len(text) > LIMITS[key]:
        return f"当前有 {len(text)} 字，缩到 {LIMITS[key]} 字以内，优先删配置和次要测试。"
    if any(char in text for char in "\n\r`") or (
        key == "title_zh" and re.search(r"[。！？：；]", text)
    ):
        return "写一个自然段。标题只用一个短语，去掉引号、标点和代码格式。"
    chinese = len(re.findall(r"[\u3400-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    if (chinese < (5 if key == "title_zh" else 8) or latin > max(12, chinese)
        or not source_terms_readable(text, sources)):
        terms = "、".join(unexplained_english(text)[:5])
        return "用中文描述对象和动作，只保留必要专名和型号。" + (
            f"优先把这些实现词换成中文或省去：{terms}。" if terms else ""
        )
    return None


def reader_field(key, text, sources):
    return reader_field_issue(key, text, sources) is None


def omitted_comparison_baseline(text, sources):
    def contains(reading):
        value, unit = re.fullmatch(r"([\d.]+)\s*(ms|s)", reading, re.I).groups()
        unit = "(?:毫秒|ms)" if unit.casefold() == "ms" else "(?:秒|s)"
        return re.search(r"(?<![\d.])" + re.escape(value) + r"\s*" + unit + r"(?![A-Za-z])", text)

    return next((match for source in sources for match in _PR_BASELINE.finditer(source)
                 if contains(match["current"]) and not contains(match["prior"])), None)


def omitted_profile_cases(text, sources):
    numbers = set(re.findall(r"\d+", text))
    return next((match for source in sources for match in _PROFILE_COMPARISON.finditer(source)
                 if {match["before"], match["after"]} <= numbers
                 and not {match["a"], match["b"]} <= numbers), None)


def compact_reader_sources(sources):
    """Keep measurements and explanatory prose while removing long reproduction scripts."""
    return {
        key: stripped if len(stripped := _FENCED_SAMPLE.sub("", text).strip()) >= 80 else text
        for key, text in sources.items()
    }


def prefer_measured_effect(sources, text):
    """Give usable performance evidence a chance when the draft only states behavior."""
    return not (_READER_PERFORMANCE.search(text) and _READER_READING.search(text)) and any(
        _PERFORMANCE_EVIDENCE.search(source) and len(_PERFORMANCE_READING.findall(source)) >= 2
        for source in sources.values()
    )


def measurement_passages(sources):
    """Surface short original comparisons and adjacent scope notes before prose writing."""
    ranked = []
    for source_id, source in sources.items():
        heading = ""
        for line in source.splitlines():
            line = line.strip()
            if line.startswith("#"):
                heading = line
            if not 30 <= len(line) <= 1500 or line.startswith(("+", "- ", "import ", "#")):
                line = line.removeprefix("- ").strip() if line.startswith("- ") else ""
            if not line or len(line) > 1500:
                continue
            score = (4 if _PR_BASELINE.search(line) else 0) + (3 if _RESULT_LIMIT_LINE.search(line) else 0)
            if _COMPARISON_LINE.search(line) and len(re.findall(r"\d+", line)) >= 2:
                score += 2 + bool(_PERFORMANCE_READING.search(line))
            if score:
                ranked.append((score, {"source_id": source_id, "heading": heading[:180], "text": line}))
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
            if not (isinstance(source_id, str) and source_id in sources and isinstance(quote, str)
                    and 15 <= len(quote.strip()) <= 850):
                continue
            source = " ".join(sources[source_id].split())
            for excerpt in (quote, html.unescape(quote)):
                if " ".join(excerpt.split()) in source:
                    excerpts.setdefault(key, []).append({"source_id": source_id, "quote": excerpt.strip()})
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


def archived_reader_sources(collection, day, originals):
    """Use the same cutoff and matching version as SearchEvents, even without a Card."""
    from sage_vllm_daily.collectors.snapshot import daily_window
    from sage_vllm_daily.operators.search._initial_evidence import (
        _split_materials,
        diff_payload,
        latest_admissible_diff,
    )

    if collection is None:
        return {}
    if collection.request.window != type(collection.request.window).for_day(day):
        raise ValueError("Reader collection does not cover the report date")
    _, cutoff = daily_window(day)
    materials = {m.material_id: m for m in collection.materials}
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
        sections = [(m.material_id, m.content[:18000 if m.kind == "pr_body" else 2500])
                    for m in eligible if m.kind != "code_diff"]
        if diff is not None and diff in eligible and (patch := diff_payload(diff)):
            files = sorted(
                (f for f in patch["files"] if isinstance(f, dict) and f.get("patch")),
                key=lambda f: str(f.get("filename", "")).startswith(("docs/", "tests/", ".github/")),
            )
            sections[1:1] = [(f"{diff.material_id}:{f.get('filename', i)}",
                              f"{f.get('filename', '')}\n{str(f['patch'])[:2400]}")
                             for i, f in enumerate(files[:4])]
        output[record.record_id] = dict(sections[:6])
    return output


def reader_sources(card, archived):
    sources = dict(archived)
    if card is not None:
        for item in card.evidence_items:
            if item.source_type != "diff" or not sources:
                sources.setdefault(item.item_id, item.text[:8000])
    return dict(list(sources.items())[:8])


def apply_reader_projection(batch, originals, archived, writer, *, protect_benchmarks=True):
    """Keep the upstream status and placement while replacing display prose only."""
    blockers = {}

    def checked(content, card_id, record_id):
        card = originals.get(card_id)
        sources = reader_sources(card, archived.get(record_id, {}))
        fields = {key: getattr(content, key) for key in FIELDS}
        benchmark = protected_benchmark(sources) if protect_benchmarks else None
        if benchmark and (fields["effects_and_limits"] != benchmark.render() or content.body is not None):
            return recover(content, card_id, sources)
        if all(reader_field(key, text, sources.values()) for key, text in fields.items()) and not repeated_method(fields):
            return None
        return recover(content, card_id, sources)

    def recover(content, card_id, sources):
        fields = dict(writer(card_id, sources)) if sources else {}
        if protect_benchmarks and (benchmark := protected_benchmark(sources)):
            fields["effects_and_limits"] = benchmark.render()
        missing = [key for key in FIELDS if not reader_field(key, fields.get(key), sources.values())]
        if not missing and repeated_method(fields):
            missing = ["optimization"]
        if missing:
            blockers[card_id] = {"fields": missing, "sources": list(sources)}
            return content
        return content.model_copy(update={
            **{key: fields[key] for key in FIELDS},
            "body": None,
            "reader_checked": True,
            "original_title": content.original_title or content.title_zh,
            "title_status": "generated",
            "title_error": None,
        })

    from sage_vllm_daily.contracts.daily_report import ReportContent

    for raw in batch.cards:
        content = ReportContent.model_validate(raw["display_content"])
        identity = raw["card_id"]
        updated = checked(content, identity, identity)
        if updated is not None:
            raw["display_content"] = updated.model_dump(mode="json")
    if batch.pending_in_body:
        for item in batch.pending_cards:
            record_id = item.work_id.replace("github:", "github:pull:", 1).replace("#", ":", 1)
            sources = reader_sources(originals.get(item.card_id), archived.get(record_id, {}))
            item.content = recover(item.content, item.card_id, sources)
    return blockers


def compact_overview_source(entries):
    """A fallback uses actual reader titles, without synthesizing unsupported effects."""
    counts = Counter(e["chapter"] for e in entries)
    paragraphs = []
    for chapter, _ in counts.most_common(2):
        titles = list(dict.fromkeys(e["title"].rstrip("。") for e in entries if e["chapter"] == chapter))
        label = chapter.split(" ", 1)[-1].replace("Prefill ", "").replace("Decode ", "")
        if titles:
            paragraphs.append(f"{label}方面，" + "、".join(titles[:3]) + "。")
    return "\n\n".join(paragraphs)
