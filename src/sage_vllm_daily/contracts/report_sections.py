"""Fixed inference-report taxonomy; editorial placement, not technology tags."""

import json
from typing import Literal

from pydantic import Field, model_validator

from sage_vllm_daily.contracts.base import Contract, NonEmptyText

SectionId = Literal[
    "startup_model_prep",
    "request_scheduling",
    "prefill",
    "pd_cache_handoff",
    "decode",
    "speculative_decoding",
    "output_reclamation",
    "papers",
]
SECTION_DEFINITIONS = (
    ("startup_model_prep", "三 服务启动与模型准备"),
    ("request_scheduling", "四 请求接入与调度"),
    ("prefill", "五 Prefill 输入上下文处理"),
    ("pd_cache_handoff", "六 P/D 分离部署的缓存交接"),
    ("decode", "七 Decode 常规生成"),
    ("speculative_decoding", "八 推测解码"),
    ("output_reclamation", "九 输出返回与资源回收"),
    ("papers", "十 论文"),
)


class ReportSectionAssignment(Contract):
    taxonomy_version: Literal["inference-v1"] = "inference-v1"
    section_id: SectionId | None
    reason: NonEmptyText
    evidence_item_ids: list[NonEmptyText] = Field(default_factory=list)
    status: Literal["proposed", "confirmed", "needs_review"] = "proposed"

    @model_validator(mode="after")
    def consistent(self):
        if self.status in {"proposed", "confirmed"} and (
            self.section_id is None or not self.evidence_item_ids
        ):
            raise ValueError("classification requires section and evidence")
        if len(set(self.evidence_item_ids)) != len(self.evidence_item_ids):
            raise ValueError("duplicate classification evidence IDs")
        return self


def classification_claim(assignment: ReportSectionAssignment) -> str:
    return json.dumps(
        assignment.model_dump(exclude={"status", "evidence_item_ids"}),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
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
            "输出流式返回及请求结束释放归output_reclamation。论文实体才归papers，PR引用论文仍是PR。"
            "视觉图共享缓冲区归接入准备；共用Mamba图输入索引归调度，不因帮助推测而归验证。"
            "跨阶段以主要解决的负载和改动为准；无法定位返回null，不强行兜底。"
        )
    )
