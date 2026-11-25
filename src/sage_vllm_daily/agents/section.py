"""Short, independently verified editorial placement; never writes report prose."""

import json
import re
from contextlib import nullcontext
from pathlib import Path
from typing import Literal, get_args

import httpx
from pydantic import StrictBool

from sage_vllm_daily.agents import AgentHarness, Budget, HarnessError, LLMClient, RoleConfig, Trace
from sage_vllm_daily.contracts.base import Contract, NonEmptyText
from sage_vllm_daily.contracts.report_sections import (
    SECTION_POLICY_REVISION,
    ReportSectionAssignment,
    SectionId,
    SectionVerification,
    classification_rules,
    section_input_digest,
)
from sage_vllm_daily.schemas import is_paper_source

PRSectionId = Literal[tuple(section for section in get_args(SectionId) if section != "papers")]


class _RoleEvidence(Contract):
    primary_change: NonEmptyText
    primary_span_id: NonEmptyText | None
    context_only: NonEmptyText
    reason: NonEmptyText
    evidence_span_ids: list[NonEmptyText]


class _Proposal(_RoleEvidence):
    section_id: PRSectionId | None


class _PaperProposal(_RoleEvidence):
    section_id: Literal["papers"] | None


class _Approval(_RoleEvidence):
    supported: StrictBool


_SECTION_CHECKS = {
    "startup_model_prep": "直接改动是否是加载、初始化、编译预热或权重更新？运行中的内核优化不是启动。",
    "request_scheduling": "直接改动是否为输入校验、视觉编码、调度GC、CPU执行计划或图输入索引准备？P/D专用交接、模型内核计算和设备内存优化不是此类。",
    "prefill": "是否直接优化输入上下文的模型计算，或本次匹配证据证明共用计算的主要收益在Prefill？视觉编码属于接入；历史profiling和通用内核名不能证明本次阶段侧重。",
    "pd_cache_handoff": "是否直接改变P/D两端KV交接的选块、拉取、传输或同步？普通CPU/GPU卸载不是P/D；仅新格式能够被现有P/D链路携带也不是。",
    "decode": "是否直接改动模型算子、量化、常规模型执行或其设备内存管理？D端从P拉取KV和复用前缀是交接职责，不因位于Decode进程而成为常规模型计算；主机元数据准备和视觉编码也不属于此类。",
    "speculative_decoding": "是否直接改变草稿生成或专用验证算法？共享图输入索引、缓冲区绑定和通用采样，即使支持推测或在推测场景收益高，也不能仅因此归本类。",
    "output_return": "主要改动是否直接负责响应、流式交付及相应状态更新？结束或取消后的释放、清理和缓存保留属resource_reclaim。兼涉两者时必须有主要职责证据，否则不确认。",
    "resource_reclaim": "主要改动是否为结束或取消后的释放、清理及缓存保留策略？响应交付及状态更新属output_return，执行前调度GC也不是本类。兼涉两者时必须有主要职责证据，否则不确认。",
    "papers": "来源是否是论文实体？PR引用论文不能归入论文。",
}


def compact_section_input(event_or_card, evidence=None):
    """Select whole verbatim prose spans; omit tables/code, never truncate a claim.

    Existing evidence is authoritative (event.body may be a flattened snapshot).
    Aliases belong only to selected spans and resolve to original EvidenceItem IDs.
    """
    card = event_or_card if hasattr(event_or_card, "evidence_items") else None
    event = getattr(card, "event", None) if card is not None else event_or_card
    items = list(card.evidence_items if card is not None else evidence or ())
    kind = "paper" if is_paper_source(event_or_card) else "pr"
    title = getattr(card, "title", None) or getattr(event, "title", "")
    return _compact_section_input(title, kind, [(item.item_id, item.text) for item in items])


def _compact_section_input(title, kind, items):
    candidates, omitted, truncated = [], False, len(items) > 12
    for item_index, (source_id, text) in enumerate(items[:12]):
        # Splitting around excluded code/table lines keeps every output span contiguous.
        fenced = False
        lines = []
        blocks = []
        for line in text.splitlines(keepends=True):
            fence = bool(re.match(r"^\s*(```|~~~)", line))
            excluded = fenced or fence or bool(re.match(r"^\s*\|", line))
            if excluded:
                omitted = True
                if lines:
                    blocks.append("".join(lines))
                    lines = []
            else:
                lines.append(line)
            if fence:
                fenced = not fenced
        blocks.append("".join(lines))
        for block in blocks:
            # Keep a heading and its first explanation/list as one verbatim
            # unit. Include original separators so provenance stays exact.
            parts = re.split(r"((?:\r?\n[ \t]*){2,})", block)
            paragraphs = []
            index = 0
            while index < len(parts):
                para = parts[index]
                heading = para.strip()
                if (
                    len(heading) < 160
                    and "\n" not in heading
                    and (heading.startswith("#") or heading.endswith((":", "：")))
                    and index + 2 < len(parts)
                    and parts[index + 2].strip()
                    and not parts[index + 2].lstrip().startswith("#")
                ):
                    para += parts[index + 1] + parts[index + 2]
                    index += 2
                paragraphs.append(para)
                index += 2
            for para in paragraphs:
                para = para.strip()
                if not para:
                    continue
                if re.fullmatch(
                    r"(?:#+\s*(?:Summary|Checklist|Description|Testing)|<!--.*?-->|- \[[ xX]\].*)",
                    para,
                    re.S | re.I,
                ):
                    omitted = True
                    continue
                if len(para) > 5000:
                    omitted = truncated = True
                    continue
                priority = int(
                    bool(
                        re.search(
                            r"prefill|decode|shared|common|current|previous|histor|not |only |"
                            r"implement|introduc|improv|change|fix|purpose|\w+/\w+",
                            para,
                            re.I,
                        )
                    )
                )
                if re.match(
                    r"(?:#+\s*)?(?:this change|changes|implementation|what changed)\s*[:：]?\s*\r?\n",
                    para,
                    re.I,
                ):
                    priority = 2
                candidates.append((-priority, item_index, len(candidates), source_id, para))
    selected, size = [], 0
    for entry in sorted(candidates):
        if len(selected) >= 24 or size + len(entry[-1]) > 5000:
            omitted = truncated = True
            continue
        selected.append(entry)
        size += len(entry[-1])
    selected.sort(key=lambda entry: entry[2])
    spans = [dict(span_id=f"s{i}", text=entry[-1]) for i, entry in enumerate(selected, 1)]
    owners = {f"s{i}": entry[-2] for i, entry in enumerate(selected, 1)}
    return dict(
        source_kind=kind,
        title=title[:500],
        source_spans=spans,
        omitted=omitted or len(items) > 12,
        truncated=truncated or len(title) > 500,
    ), owners


class SectionClassifier:
    def __init__(
        self,
        config,
        *,
        budget: Budget,
        trace=None,
        client=None,
        transport=None,
        api_key=None,
        connection=None,
    ):
        if budget is None:
            raise ValueError("SectionClassifier requires the shared card Budget")
        self.config, self.budget = config, budget
        self.trace = trace if trace is not None else Trace()
        self.client, self.transport, self.api_key = client, transport, api_key
        self.connection = connection

    def _run(self, payload, *, verify=False, independent=False):
        paper = payload["source_kind"] == "paper"
        schema = _Approval if verify else (_PaperProposal if paper else _Proposal)
        prompt_file = "section_verify.md" if verify else "section_classify.md"
        system = (Path(__file__).with_name("prompts") / prompt_file).read_text("utf-8")
        if verify:
            system += "\n本次必须核对的问题：" + _SECTION_CHECKS[payload["candidate"]["section_id"]]
        elif independent:
            system += (
                "\n这是独立栏目复核。先核对直接修改的代码或功能是否专用于某个流程职责。"
                "专用的草稿验证内核归推测解码，直接改变分离部署缓存交接的代码归P/D。"
                "常规模型计算含运行中的通用内核与模型并行通信。"
                "只有本次变更确实以预填充为主时才从常规模型计算归入prefill。"
                "证据不足时返回null。"
            )
        context = (
            nullcontext(self.connection)
            if self.connection is not None
            else LLMClient(
                self.config,
                client=self.client,
                transport=self.transport,
                api_key=self.api_key,
                trace=self.trace,
                roles={"research": RoleConfig(temperature=0, max_tokens=512)},
            )
        )
        with context as connection:
            return AgentHarness(
                connection, max_retries=int(verify), retry_schema=False
            ).run_structured(
                "research",
                system + "\n" + classification_rules(),
                json.dumps(payload, ensure_ascii=False),
                schema,
                self.budget,
            )

    def _assignment(self, raw, owners):
        if any(ref not in owners for ref in raw.evidence_span_ids):
            raise ValueError("Unknown classification span")
        if raw.primary_span_id is not None and (
            raw.primary_span_id not in owners or raw.primary_span_id not in raw.evidence_span_ids
        ):
            raise ValueError("Primary responsibility must cite a selected source span")
        if raw.section_id is not None and raw.primary_span_id is None:
            raise ValueError("Classification requires primary responsibility evidence")
        refs = list(dict.fromkeys(owners[ref] for ref in raw.evidence_span_ids))
        if raw.section_id is not None and not refs:
            raise ValueError("Classification needs actual source spans")
        return ReportSectionAssignment(
            section_id=raw.section_id,
            reason=raw.reason,
            evidence_item_ids=refs,
            status="proposed" if raw.section_id else "needs_review",
        )

    def propose(self, event, evidence, round=0):
        if self.budget.card_id != event.event_id:
            raise ValueError("Section budget belongs to another card")
        self.budget.round = round
        if is_paper_source(event):
            return self._paper_assignment(evidence)
        payload, owners = compact_section_input(event, evidence)
        raw = self._run(payload)
        if not owners:
            return ReportSectionAssignment(
                section_id=None,
                reason="No usable source spans to support placement",
                status="needs_review",
            )
        return self._assignment(raw, owners)

    @staticmethod
    def _paper_assignment(evidence):
        refs = list(dict.fromkeys(item.item_id for item in evidence if item.text.strip()))
        return ReportSectionAssignment(
            section_id="papers" if refs else None,
            reason="Explicit paper source identity" if refs else "No paper evidence available",
            evidence_item_ids=refs,
            status="proposed" if refs else "needs_review",
        )

    def confirm_archived(self, title, sources, *, candidate=None):
        """Independently confirm a display location using the report's original sources."""
        payload, owners = _compact_section_input(title, "pr", list(sources.items()))
        if not owners:
            return None
        if candidate is None:
            candidate = self._assignment(self._run(payload), owners).section_id
        reviewed = self._run(payload, independent=True)
        assignment = self._assignment(reviewed, owners)
        if assignment.section_id is None:
            return None
        if assignment.section_id != candidate:
            for section in (assignment.section_id, candidate):
                if section is None or section == "papers":
                    continue
                payload["candidate"] = {"section_id": section}
                approved = self._run(payload, verify=True)
                if approved.supported:
                    reviewed = _Proposal(
                        section_id=section, **approved.model_dump(exclude={"supported"})
                    )
                    assignment = self._assignment(reviewed, owners)
                    break
                self.trace.record(
                    kind="section_verification",
                    card_id=self.budget.card_id,
                    status="rejected",
                    reason=approved.reason,
                )
            else:
                return None
        spans = {row["span_id"]: row["text"] for row in payload["source_spans"]}
        return {
            "section_id": assignment.section_id,
            "reason": assignment.reason,
            "source_id": owners[reviewed.primary_span_id],
            "quote": spans[reviewed.primary_span_id],
        }

    def verify(self, card):
        if self.budget.card_id != card.card_id:
            raise ValueError("Section budget belongs to another card")
        self.budget.round = card.round
        result = card.model_copy(deep=True)
        if is_paper_source(card):
            assignment = self._paper_assignment(card.evidence_items)
            result.report_section = assignment
            if assignment.section_id is not None:
                assignment.status = "confirmed"
                assignment.verification = SectionVerification(
                    policy_revision=SECTION_POLICY_REVISION,
                    model="source-kind-rule",
                    input_digest=section_input_digest(result, assignment),
                )
            return result
        payload, owners = compact_section_input(card)
        candidate = result.report_section
        if candidate is None:
            result.report_section = ReportSectionAssignment(
                section_id=None,
                reason="No independently supported placement yet",
                status="needs_review",
            )
        if candidate is not None:
            candidate.verification = None
            candidate.status = "proposed" if candidate.section_id else "needs_review"
        needs_proposal = candidate is None or candidate.section_id is None
        for attempt in range(2):
            has_candidate = not needs_proposal
            # An empty placement is a proposal task, not an approval task.
            # The old rationale is not evidence and must not anchor the reviewer.
            if has_candidate:
                payload["candidate"] = {"section_id": candidate.section_id}
            else:
                payload.pop("candidate", None)
            try:
                raw = self._run(payload, verify=has_candidate)
                if has_candidate:
                    data = raw.model_dump(exclude={"supported"})
                    schema = _PaperProposal if payload["source_kind"] == "paper" else _Proposal
                    # Validate primary references even when the auditor rejects.
                    reviewed = self._assignment(
                        schema(**data, section_id=candidate.section_id if raw.supported else None),
                        owners,
                    )
                else:
                    reviewed = self._assignment(raw, owners)
            except (HarnessError, httpx.HTTPError, ValueError) as error:
                if not attempt and not isinstance(error, ValueError):
                    raise
                self.trace.record(
                    kind="section_verification",
                    card_id=card.card_id,
                    status="unconfirmed",
                    reason=type(error).__name__,
                )
                break
            if has_candidate:
                if raw.supported:
                    result.report_section = reviewed
                    reviewed.status = "confirmed"
                    reviewed.verification = SectionVerification(
                        policy_revision=SECTION_POLICY_REVISION,
                        model=self.config.model,
                        input_digest=section_input_digest(result, reviewed),
                    )
                    break
                self.trace.record(
                    kind="section_verification",
                    card_id=card.card_id,
                    status="rejected",
                    reason="primary_role_not_supported",
                )
                # Only pass an auditor's interpretation after its source coordinates
                # survive _assignment(). It is a question to recheck against the
                # original spans, not a new fact or a ban on the previous candidate.
                if raw.primary_span_id is not None and raw.evidence_span_ids:
                    payload["rejected_candidate"] = {
                        "section_id": candidate.section_id,
                        **raw.model_dump(exclude={"supported"}),
                    }
                # Preserve the unconfirmed candidate if reproposal fails; a
                # rejection must not silently remove existing correct content.
                needs_proposal = True
            else:
                if reviewed.section_id is None and candidate is not None and candidate.section_id:
                    # No supported replacement is not evidence that the previous
                    # candidate should disappear. Keep it visibly unconfirmed.
                    self.trace.record(
                        kind="section_verification",
                        card_id=card.card_id,
                        status="unconfirmed",
                        reason="reproposal_without_supported_replacement",
                    )
                    break
                result.report_section = candidate = reviewed
                if candidate.section_id is None:
                    break
                needs_proposal = False
            # At most two calls. A proposal on the final call is never confirmation.
        return result
