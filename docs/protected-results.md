# 保护结果关系的可选写作接口

`sage_vllm_daily.editorial.protected_results` 提供结果装配；现在可通过`editorial.card_output`写入`EvidenceCard.report_content`，报告生成已支持读取该字段。原有分析入口不会自动推断packet。生产者调用方法与报告负责人对接见[Card正文接口](contracts/agent-report-handoff.md)。
用途是保留已核对的“对象—条件—结果”关系：写作者只生成问题与机制介绍，结果段由程序根据结构化单元生成。

```python
from sage_vllm_daily.editorial.protected_results import (
    UnitPacket, assemble_results, verify_assembly,
)

packet = UnitPacket.model_validate(packet_json)
assembly = assemble_results(intro_text, packet)
assert verify_assembly(assembly, packet)
report_text = assembly.text
ledger = assembly.model_dump(mode="json")
```

调用方必须保留最初核对的 `packet`，不能把后续修改的正文或材料重新作为校验基准。

## 材料交接

- `sources` 保存来源 ID 到原文的映射；原始采集件另外保存 URL、版本和抓取时间。
- `contexts` 保存共享测试条件和版本边界；`units` 用 `context_id` 引用。不同负载、放大实验和正常规模估算使用不同 context。
- 每个 unit 固定 `subject`、`metric`、局部条件、来源引用与限制。比较结果分别保存 baseline 和 candidate，不让写作者重新组合对象。
- 数值区分 `observed`、`author_estimate`、`calculated`。当前 calculated 只支持同单位精确加法，必须保留各加数，不支持自动单位换算、比率推导或统计聚合。
- 对“残差和 scales 逐位相等、FP8 有少量差异”这样的正确性描述，按不同对象分别建 statement，不能合成所有输出共享的结论。
- 一个 context 的条件呈现在结果之前，版本边界在该组之后。边界文本应明确指称对象，避免使用会随位置改变含义的“以下结果”。

## 校验边界

接口检查字段形状、引用定位、单位一致性、加法、ID 唯一性及装配后文本完整性。ledger 记录结果单元的字符区间和摘要；字符区间不含共享条件，完整装配校验同时覆盖条件与边界。

这些检查不能证明引用支持某个中文解释，也不能识别 intro 内的错误或它与结果段的矛盾。`source_refs` 中找到原文，不等于完成语义审核；哈希一致，也不等于事实正确。材料解释与最终全文审核仍不可省略。

SearchAgent 只在缺少源材料时定向补查。条件解析失败、格式失败、解释错误应回到对应解析或审核步骤，不能靠再次搜索冒充修复。

## 迁移条件

本轮开发对照使用 Codex 辅助核对和编码的 packet，验证的是下游写作保留能力。尚未证明 AnalyzeEvents 能自动产出同样准确的关系。接入生产前，需先验证真实上游输出的关系正确率、覆盖与未知值处理，再比较完整日报的事实错误、遗漏、可读性和实际人工编辑时间。

本地实验材料位于工作区 `research/2026-11-03-protected-results`；其中保存完整模型响应、冻结输入、程序装配结果、来源与逐稿评阅。该目录不属于仓库分发接口。
