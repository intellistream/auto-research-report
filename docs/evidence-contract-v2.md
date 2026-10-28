# 优化证据卡 v2 数据契约

状态：2026-10-27 可执行原型。Python 真值为 `src/sage_vllm_daily/evidence.py`；导出接口为 `schemas/evidence-card-v2.schema.json`。版本号为 `2.0`。

## 对象与职责

| 字段 | 职责 |
| --- | --- |
| origin | 用 kind 区分 github_pr、paper、article；文章不伪造仓库或 PR 编号 |
| observed_at | 抓取/检查此卡所用材料的时点；PR 状态也是观测值 |
| event | 具体进展类型、时间精度、日期依据；first_submission 与 publication 分开 |
| evidence_temporality | captured_state_only 表示仅知道抓取时内容；versioned_record 表示绑定可确认的版本记录 |
| problem / mechanism / effects | 带 evidence_ids 的中文结论；basis 区分作者陈述、作者测量、代码解读、推断 |
| measurements | 多组实验，各自保存指标、单位、比较关系、条件、证据和局限 |
| no_measurement_reason | 没有测量时必须说明原因，不能填虚构的 0 值结果 |
| sources / evidence | 原文快照或选段及 SHA-256；引文连接到具体来源与定位 |
| limitations / unknowns | 已知适用限制、缺失条件和待核实事项 |
| annotation_origin / review_status | 样本由谁生成，与课题组是否审核分别表达；当前实现只接受 needs_review |

SourceSnapshot 的 sha256 只对应其 UTF-8 content。本批例子的 scope 是 selected_excerpt，短引文用于定位；它们不是完整 PR、论文或文章。生成完整解释仍需要读取原文上下文。PR head SHA 是代码身份，不能充当可变 PR 正文的版本号。

## 时间规则

- exact：必须有带时区 timestamp，不能另填 day。
- date：必须有 day，不允许 timestamp；timezone 未知时保留 null。
- unknown：无时间值，必须给 unknown_reason。
- `date_membership()` 返回该事件的 in_window、outside_window 或 uncertain。它不替你决定一篇论文是否值得报道；例如 first_submission 不在当天，并不证明当天没有公开公告。

默认日期窗口为北京时间。UTC 的日期级时间可能跨两个北京时间日期，落在边界范围时返回 uncertain。

## 测量规则

ExperimentConditions 的硬件、模型、精度、并行配置、工作负载、基线版本、候选版本和重复次数均为必需键，但允许 null。未知值不能被模型自动填满。

comparison 可取 matched_pair、unmatched、absolute、reported_ratio。只有匹配对照、有独立归因且非零基线时，`improvement_percent()` 才返回计算值；时延使用下降方向，吞吐使用上升方向。该函数仅计算算术变化，不判断统计显著性。零基线不计算百分比。

作者只给 1.7–3.2 倍时，保存 ratio_min/ratio_max，基线与优化后绝对值均为空。不同配置的区间端点不能被随意配对。combined 或 uncertain 归因不自动输出单项收益百分比。

所有输入数值要求非负且有限。当前契约面向吞吐、时延、容量等非负指标；未来引入可为负的统计量时应新增明确字段，而非直接放宽全部字段。

## 已实现的检查与边界

已实现：来源内容哈希、逐字引用、来源/证据/测量编号唯一性、跨字段引用完整性、PR URL 身份、时间精度、事件早于观察时间、数值有限性、比较字段一致性、无测量理由。目录读取显式按 manifest 枚举，拒绝缺失、重复和越界路径。

这些检查不证明原文真实、不自动检测数值抽取是否与表格一致，也不证明某段引文足以支持中文结论。selected_excerpt 可以被一并篡改并重算哈希，因此来源真实性仍需核对上游或可信完整快照。抽取质量与历史时态由人工和后续语义评估检查。

七张种子均标注 `assistant_source_checked` 和 `needs_review`，没有伪装为人工金标准。来源是公开原文，运行未使用付费模型，也未复现 GPU/NPU 实验。

## 与 v1 流水线兼容

当前 `schemas.py`、`demo` 和 `run` 保持 v1 契约。新增 `validate-evidence` 单独读取 v2，不把 v2 偷偷传入旧分析器。旧测试与示例继续回归。

未来迁移分两步：先让收集器提供新 origin/event/sources，再让分析器输出有证据引用的 claims/measurements。旧 `performance_summary` 可作为待审核文字迁移，但不能凭文字自动宣称完成结构化实验核验；缺少来源定位或条件时明确补证。

本次没有实现旧卡自动迁移、完整报告编排、直接 commit origin、审核通过状态或模型生成 v2。这些将在对应数据源/交付模块接入时扩展；P0 先覆盖已核验的 PR、论文和文章。

## 使用与检查

### 后续编辑字段要求（尚未进入可执行 schema）

2026-10-27 新增的产品要求见 [验收规范](report-acceptance.md)。下一次契约升级需要单独表示：背景说明；论文摘要版本、问题句及作者方法的起点；一句核心思想；带证据的具体步骤；流程主落点与次落点；优化手段；归类依据及置信状态。背景也应有来源；正文补充问题时保存不同来源位置。

当前 problem / mechanism 文本可以承载这种表达顺序，但不等于已经具备上述结构化字段和自动检查。Python 模型、JSON Schema 与现有种子本轮未迁移。实现时应同步变更并验证，不直接往 v2 样本中塞入未声明字段。

```bash
sage-daily validate-evidence --input examples/evidence
sage-daily validate-evidence --input examples/evidence/ascend-19409.json
python -m pytest tests/test_evidence.py
```

导出 schema：

```python
import json
from pathlib import Path
from sage_vllm_daily.evidence import EvidenceCardV2

Path("schemas/evidence-card-v2.schema.json").write_text(
    json.dumps(EvidenceCardV2.model_json_schema(), ensure_ascii=False, indent=2) + "\n",
    encoding="utf-8",
)
```

仓库测试检查导出文件与 Python 模型一致。外部只按 JSON Schema 校验时，仍需执行 Python 验证器才能覆盖逐字引用等跨字段约束。
