"""Deterministic, source-bound fields that the prose writer cannot rewrite.

These renderers preserve reported observations. They neither certify correctness
nor assign a resource interpretation to a metric whose meaning is unspecified.
"""

import re

from sage_vllm_daily.contracts.editorial import (
    EditorialField,
    ExperimentRecord,
    SourceCatalog,
    SourceRef,
)
from sage_vllm_daily.contracts.editorial_facts import FactInventory, SourceFact
from sage_vllm_daily.contracts.tables import TableCompilation, TableDocument, TableObservation
from sage_vllm_daily.editorial.facts import (
    build_inventory,
    facts_for_field,
    html_caption_refs,
    prose_blocks,
)
from sage_vllm_daily.editorial.render import number


def _source_ids(refs: list[SourceRef], catalog: SourceCatalog) -> list[str]:
    by_id = catalog.by_id()
    for ref in refs:
        if ref.source_id not in by_id:
            raise ValueError(f"Unknown source: {ref.source_id}")
        if ref.quote not in by_id[ref.source_id].text:
            raise ValueError(f"Unbound quote for source: {ref.source_id}")
    return list(dict.fromkeys(ref.source_id for ref in refs))


def _display_prose(text: str) -> str:
    # Closed phrase substitutions only; leave unfamiliar clauses intact.
    text = re.sub(r"\bUT\s*:\s*(\d+)\s+passed\b", r"UT：\1 项单测通过", text, flags=re.I)
    text = re.sub(r"\b(\d+)\s+prompts\b", r"\1 条提示词", text, flags=re.I)
    return re.sub(r"\bdisabled by default\b", "默认关闭", text, flags=re.I).strip()


def _reviewer(fact: SourceFact, catalog: SourceCatalog) -> bool:
    by_id = catalog.by_id()
    return (
        fact.attribution == "reviewer"
        or fact.source_type == "review_comment"
        or any(by_id[ref.source_id].source_type == "review_comment" for ref in fact.evidence)
    )


def _group_context(fact: SourceFact, catalog: SourceCatalog) -> tuple[str, list[SourceRef]]:
    by_id = catalog.by_id()
    ordinary = {block.source_id for block in prose_blocks(catalog)[0]}
    headings = [by_id[sid] for sid in fact.ancestry if sid in ordinary]
    refs = [SourceRef(source_id=b.source_id, quote=b.text) for b in headings]
    labels = [re.sub(r"^\s*#{1,6}\s*", "", b.text).strip(" *:：") for b in headings]
    return " / ".join(dict.fromkeys(labels)) or "全局材料", refs


def render_inventory(
    inventory: FactInventory,
    catalog: SourceCatalog,
    allowed_group_ids: set[str] | None = None,
) -> dict[str, EditorialField]:
    """Render scope and author checks independently of writer-selected facts.

    An optional group filter restricts tests, never global configuration or
    limitations. Without a filter all tests retain their own heading labels.
    An empty source catalog cannot support even an absence-of-recognition field.
    """
    if not catalog.blocks:
        return {}
    result = {}
    for field in ("scope", "validation"):
        entries, refs = [], []
        for fact in facts_for_field(inventory, field):
            _source_ids(fact.evidence, catalog)
            if fact.raw_text not in "\n".join(ref.quote for ref in fact.evidence):
                raise ValueError(f"Unbound fact text: {fact.fact_id}")
            if field == "validation" and (
                _reviewer(fact, catalog)
                or (allowed_group_ids is not None and fact.group_id not in allowed_group_ids)
            ):
                continue
            context, context_refs = _group_context(fact, catalog)
            attribution = "评审指出" if _reviewer(fact, catalog) else "作者报告"
            kind = f"{fact.test_kind}：" if field == "validation" else ""
            entries.append(f"【{context}】{attribution}，{kind}{_display_prose(fact.raw_text)}")
            refs.extend(context_refs + fact.evidence)
        if entries:
            text = "\n".join(entries)
            if field == "validation":
                text += "\n以上仅为作者报告的有限范围检查，不能证明完整正确性；各分组结果不跨硬件或配置继承。"
            source_ids = _source_ids(refs, catalog)
        else:
            category = (
                "配置或限制事实" if field == "scope" else "适用于所选范围的作者正确性检查事实"
            )
            text = f"在已扫描材料中未识别出{category}；这不等于原文没有相关信息。"
            source_ids = [sid for sid in inventory.scanned_source_ids if sid in catalog.by_id()]
            source_ids = list(dict.fromkeys(source_ids)) or [catalog.blocks[0].source_id]
        result[field] = EditorialField(text=text, source_ids=source_ids)
    return result


_ACCURACY = re.compile(r"\b(?:accuracy|relative\s+error|correctness)\b|准确性|相对误差", re.I)
_PERFORMANCE = re.compile(
    r"\b(?:latency|throughput|memory|TTFT|TPOT|ms|MiB|GiB)\b|延迟|吞吐|显存", re.I
)
_SUMMARY = re.compile(
    r"\b(?:total|summary|average|mean|geomean|aggregate|overall)\b|合计|汇总|平均", re.I
)
_PERFORMANCE_UNITS = {
    "ns",
    "us",
    "µs",
    "ms",
    "s",
    "B",
    "KiB",
    "MiB",
    "GiB",
    "TiB",
    "kB",
    "MB",
    "GB",
    "TB",
    "tok/s",
    "tokens/s",
    "req/s",
    "requests/s",
}


def _performance_table(table: TableDocument, observations: list[TableObservation]) -> bool:
    if not table.supported:
        return False
    # A performance caption can refer to accuracy results below it. Only an
    # explicit accuracy heading/header or leading caption label disqualifies it.
    headings = " ".join(table.heading_path + [part for path in table.column_paths for part in path])
    if _ACCURACY.search(headings):
        return False
    for ref in table.caption:
        leading = re.sub(r"^[\s#*]+", "", ref.quote)
        if _ACCURACY.match(leading):
            return False
    return any(
        obs.kind == "comparison"
        and (obs.unit in _PERFORMANCE_UNITS or _PERFORMANCE.search(obs.label))
        for obs in observations
    )


def _observation_text(observation: TableObservation) -> str:
    if observation.kind == "empty":
        value = "原表为空"
    else:
        value = observation.text
        # The compiler's atom units, not a neighboring header's unit, govern
        # presentation. Preserve sequences and both comparison sides verbatim.
        if observation.unit and observation.unit not in value:
            value += f" {observation.unit}"
    return f"{observation.label}：{value}"


def _table_context(table, compilation, catalog):
    """Source-proved headings/protocols plus adjacent prose, without raw tables."""
    by_id = catalog.by_id()
    table_ids = {sid for t in compilation.tables for sid in t.source_ids}
    ordinary = {b.source_id for b in prose_blocks(catalog, table_ids)[0]}
    own_caption_ids = {ref.source_id for ref in table.caption}
    other_caption_ids = {
        ref.source_id
        for t in compilation.tables
        if t.table_id != table.table_id
        for ref in t.caption
    }
    heading_ids = list(
        dict.fromkeys(
            sid
            for source_id in table.source_ids
            if source_id in by_id
            for sid in by_id[source_id].ancestry
            if sid in ordinary
        )
    )
    refs = [SourceRef(source_id=sid, quote=by_id[sid].text) for sid in heading_ids]
    refs.extend(ref for ref in table.caption if ref.source_id in ordinary)
    # Compiler captions are physical-line refs. Replace a table-bearing HTML
    # line with its precise plain-text caption; never echo that whole line.
    captions = [
        fragments
        for fragments in html_caption_refs(catalog)
        if all(ref.source_id in own_caption_ids for ref in fragments)
    ]
    if len(captions) == 1:
        refs.extend(captions[0])
    refs.extend(
        ref
        for ref in table.notes
        if ref.source_id in ordinary and ref.source_id not in other_caption_ids
    )
    ancestors = {by_id[sid].group_id for sid in heading_ids}
    sibling_tables = [
        t
        for t in compilation.tables
        if t.item_id == table.item_id and set(t.group_ids).intersection(table.group_ids)
    ]
    for fact in build_inventory(catalog, table_ids).facts:
        if fact.role != "performance_protocol" or fact.item_id != table.item_id:
            continue
        if any(ref.source_id not in ordinary for ref in fact.evidence):
            continue
        inherited = fact.group_id in ancestors and fact.group_id not in table.group_ids
        local = fact.group_id in table.group_ids and len(sibling_tables) == 1
        if inherited or local:
            refs.extend(fact.evidence)
    return list({(ref.source_id, ref.quote): ref for ref in refs}.values())


def render_table_measurement(
    compilation: TableCompilation, catalog: SourceCatalog
) -> tuple[EditorialField | None, list[str], str | None]:
    """Show all metrics for first/last load rows in the first performance table.

    This is a deterministic display selection, not a representativeness claim.
    All other tables and observations remain intact in the caller's compilation.
    """
    for table in compilation.tables:
        observations = [o for o in compilation.observations if o.table_id == table.table_id]
        if not _performance_table(table, observations):
            continue
        rows = [
            row
            for row in table.rows
            if any(o.row == row.row for o in observations)
            and not any(_SUMMARY.search(value) for value in row.row_dimensions.values())
        ]
        if not rows:
            continue
        selected_rows = [rows[0]] if len(rows) == 1 else [rows[0], rows[-1]]
        refs = _table_context(table, compilation, catalog)
        context = "\n".join(dict.fromkeys(ref.quote for ref in refs))
        lines = [
            "作者报告的表格测量。以下仅展示该表首、末非汇总负载行的全部指标；不求平均，不推断序列间配对。"
        ]
        if context:
            lines.append("原文实验条件：" + context)
        selected_ids = []
        for row in selected_rows:
            row_observations = sorted(
                [o for o in observations if o.row == row.row], key=lambda o: o.column
            )
            dimensions = "、".join(f"{key}={value}" for key, value in row.row_dimensions.items())
            label = dimensions or f"原表第 {row.row} 行"
            lines.append(f"【{label}】" + "；".join(_observation_text(o) for o in row_observations))
            for observation in row_observations:
                selected_ids.extend([observation.cell_id, *observation.related_cell_ids])
                refs.extend(observation.evidence)
        return (
            EditorialField(text="\n".join(lines), source_ids=_source_ids(refs, catalog)),
            list(dict.fromkeys(selected_ids)),
            table.table_id,
        )
    return None, [], None


def render_metric_interpretation(experiment: ExperimentRecord | None) -> EditorialField | None:
    """Restate a validated record's measurements without inferring consequences.

    The caller validates the ExperimentRecord against its source catalog first.
    No definition of KV cache (allocation, usage, capacity, etc.) is assumed.
    """
    if experiment is None:
        return None
    entries, refs = [], []
    for metric in experiment.metrics:
        if metric.kind == "comparison":
            value = f"{number(metric.baseline)} → {number(metric.candidate)} {metric.unit}"
        elif metric.kind == "reported_delta":
            value = f"报告变化量 {number(metric.value)} {metric.unit}（未给出前后值）"
        elif metric.kind == "ratio":
            value = f"报告倍率 {number(metric.value)}×"
        else:
            value = f"单次观测值 {number(metric.value)} {metric.unit}"
        scope = {"per_device": "（每卡）", "whole_system": "（整机）", "unspecified": ""}[
            metric.scope
        ]
        entries.append(f"{metric.name}{scope}：{value}")
        refs.extend(metric.evidence)
    text = "测量记录为：" + "；".join(entries) + "。这些数值只陈述所报告的测量结果。"
    if any(re.search(r"\bKV[ _-]*cache\b", metric.name, re.I) for metric in experiment.metrics):
        text += "在指标定义未经单独确认时，KV cache 数值变化不等同于代价变化或并发能力变化。"
    return EditorialField(text=text, source_ids=list(dict.fromkeys(ref.source_id for ref in refs)))
