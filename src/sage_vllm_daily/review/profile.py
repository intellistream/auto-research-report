"""Report policy, snapshotted from README and docs/report-acceptance.md.

The README supplies categories; acceptance sections 每个条目的内容标准 and
A02/A04/A05 supply required content and experiment conditions. Defaults are
explicit, versionable data: reviewing a card never reads files or the network.
``performance`` means effects/measurements OR an explicit no-measurement reason.
Glossary entries are bilingual aliases, not a requirement to ban technical terms.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ReportProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    required_report_taxonomy: Literal["inference-v2"] | None = None

    required_fields: tuple[str, ...] = (
        "problem",
        "mechanism",
        "performance",
        "limitations",
        "evidence",
        "category",
    )
    allowed_categories: frozenset[str] = frozenset(
        {"kv_cache", "scheduling", "quantization", "kernel", "communication", "memory", "other"}
    )
    glossary: dict[str, tuple[str, ...]] = Field(
        default_factory=lambda: {
            "ttft": (
                "ttft",
                "time to first token",
                "首 token 时延",
                "首字时延",
                "首 token 延迟",
                "首token延迟",
                "首token时延",
                "首字延迟",
            ),
            "tpot": (
                "tpot",
                "time per output token",
                "每 token 时延",
                "每 token 延迟",
                "每token延迟",
                "每token时延",
                "每 token 输出延迟",
                "每token输出延迟",
                "每 token 输出时延",
                "每token输出时延",
                "每 token 生成时间",
            ),
            "latency": ("latency", "latencies", "e2el", "时延", "延迟", "耗时"),
            "throughput": ("throughput", "吞吐"),
            "memory": ("memory", "显存", "内存"),
            "kv_cache": ("kv cache", "kv 缓存", "历史计算结果缓存"),
            "speculative_decoding": ("speculative decoding", "推测解码"),
            "token": ("token", "模型处理的文字单元"),
        }
    )
