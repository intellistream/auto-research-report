"""Fixed inference-report taxonomy; editorial placement, not technology tags."""

import hashlib
import json
from typing import Literal

from pydantic import ConfigDict, Field, model_validator

from sage_vllm_daily.contracts.base import Contract, NonEmptyText

SectionId = Literal[
    "startup_model_prep",
    "request_scheduling",
    "prefill",
    "pd_cache_handoff",
    "decode",
    "speculative_decoding",
    "output_return",
    "resource_reclaim",
    "papers",
]
SECTION_DEFINITIONS = (
    ("startup_model_prep", "三 服务启动与模型准备"),
    ("request_scheduling", "四 请求接入与调度"),
    ("prefill", "五 Prefill 输入上下文处理"),
    ("pd_cache_handoff", "六 P/D 分离部署的缓存交接"),
    ("decode", "七 Decode 常规生成"),
    ("speculative_decoding", "八 推测解码"),
    ("output_return", "九 输出返回与状态更新"),
    ("resource_reclaim", "十 资源回收与缓存保留"),
    ("papers", "十一 论文"),
)
LEGACY_SECTION_DEFINITIONS = (
    *SECTION_DEFINITIONS[:6],
    ("output_reclamation", "九 输出返回与资源回收"),
    ("papers", "十 论文"),
)
SECTION_POLICY_REVISION = "stage-role-v5"
TAXONOMY_VERSION = "inference-v2"


class SectionVerification(Contract):
    """Program-issued audit receipt, not a signature or a model-authored assertion."""

    policy_revision: NonEmptyText
    model: NonEmptyText
    input_digest: NonEmptyText


class ReportSectionAssignment(Contract):
    model_config = ConfigDict(
        json_schema_extra={
            "allOf": [
                {
                    "if": {
                        "properties": {"taxonomy_version": {"const": "inference-v1"}},
                        "required": ["taxonomy_version"],
                    },
                    "then": {
                        "properties": {
                            "section_id": {"enum": [None, *dict(LEGACY_SECTION_DEFINITIONS)]}
                        }
                    },
                    "else": {
                        "properties": {"section_id": {"enum": [None, *dict(SECTION_DEFINITIONS)]}}
                    },
                }
            ]
        }
    )
    taxonomy_version: Literal["inference-v1", "inference-v2"] = "inference-v2"
    section_id: SectionId | Literal["output_reclamation"] | None
    reason: NonEmptyText
    evidence_item_ids: list[NonEmptyText] = Field(default_factory=list)
    status: Literal["proposed", "confirmed", "needs_review"] = "proposed"
    verification: SectionVerification | None = None

    previous_assignment: dict | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def consistent(self):
        allowed = dict(
            LEGACY_SECTION_DEFINITIONS
            if self.taxonomy_version == "inference-v1"
            else SECTION_DEFINITIONS
        )
        if self.section_id is not None and self.section_id not in allowed:
            raise ValueError("section ID does not belong to taxonomy version")
        if self.status in {"proposed", "confirmed"} and (
            self.section_id is None or not self.evidence_item_ids
        ):
            raise ValueError("classification requires section and evidence")
        if len(set(self.evidence_item_ids)) != len(self.evidence_item_ids):
            raise ValueError("duplicate classification evidence IDs")
        return self


def classification_claim(assignment: ReportSectionAssignment) -> str:
    return json.dumps(
        assignment.model_dump(exclude={"status", "evidence_item_ids", "verification"}),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )


def section_input_digest(card, assignment: ReportSectionAssignment) -> str:
    """Bind source identity/text and current facts without sending body prose to the model."""
    data = card.model_dump(mode="json")
    # Derived prose has its own semantic receipt. Normalize to the historical
    # pre-writing value so existing source/analysis classification hashes survive.
    if "report_content" in data:
        data["report_content"] = None
    # Review-loop bookkeeping changes are not evidence changes.
    for key in (
        "report_section",
        "round",
        "review_history",
        "revision_notes",
        "final_status",
        "review_status",
        "analysis_source",
        "model",
    ):
        data.pop(key, None)
    payload = {
        "policy_revision": "stage-role-v4"
        if assignment.taxonomy_version == "inference-v1"
        else SECTION_POLICY_REVISION,
        "card": data,
        "assignment": assignment.model_dump(mode="json", exclude={"status", "verification"}),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()


def valid_section_verification(card) -> bool:
    assignment = card.report_section
    if assignment is None or assignment.status != "confirmed" or assignment.verification is None:
        return False
    receipt = assignment.verification
    available = {item.item_id for item in card.evidence_items}
    return bool(
        assignment.section_id
        and assignment.evidence_item_ids
        and set(assignment.evidence_item_ids) <= available
        and receipt.policy_revision
        == (
            "stage-role-v4"
            if assignment.taxonomy_version == "inference-v1"
            else SECTION_POLICY_REVISION
        )
        and receipt.input_digest == section_input_digest(card, assignment)
    )


def classification_rules() -> str:
    return (
        "\n".join(f"{key}: {title}" for key, title in SECTION_DEFINITIONS)
        + "\n"
        + (
            "按主要改动对象和流程职责单选，不按KV/通信/Decode/GC关键词分类。"
            "启动定容、编译预热与权重更新归startup_model_prep；"
            "接入、视觉编码、前缀查找、运行前主机信息准备、调度GC归request_scheduling；"
            "主要面向输入计算的内核及通信重叠归prefill；"
            "仅P/D两端缓存交接归pd_cache_handoff，不是所有通信；"
            "常规模型计算归decode；草稿与专用验证归speculative_decoding；"
            "响应、流式交付及相应状态更新归output_return；结束或取消后的释放、清理及缓存保留策略归resource_reclaim。两者并存时按主要改动职责单选，证据不足返回null，不能按执行位置或关键词猜测。论文实体才归papers，PR引用论文仍是PR。"
            "视觉图共享缓冲区归接入准备；共用Mamba图输入索引归调度，不因帮助推测而归验证。"
            "决策策略stage-role-v5：先判主要功能职责，再判阶段。共享模型计算只有在当前改动"
            "可归因的阶段证据表明主要收益或主要修改面向prefill时归prefill；历史profiling、"
            "背景基准或范围外的旧prefill测试不能证明本次改动主要面向prefill。"
            "来源明确证明通用模型计算且无当前主导阶段时归decode；不能证明职责或范围时返回null。"
            "保留原文阶段标签、否定和共享范围限定，不把普通collective通信当成P/D缓存交接。"
            "主要改动对象的直接职责优先于执行位置、收益场景和附带兼容能力。在D端拉取P端KV仍属P/D交接，不是因为运行在decode就归decode；图输入与索引的整理、持久缓冲区绑定属调度准备，不因支持推测而归草稿验证。量化算子和缓存格式即使顺带由现有P/D链路传输，也不等于改动主体是P/D交接。当前协议inference-v2拆分输出返回与资源回收；旧inference-v1合并分类必须重新提议并独立核查，不得直接改名或复用旧凭据。"
        )
    )
