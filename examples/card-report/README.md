# Agent Card与报告生成联调

完整接口见[给caozhe的说明](../../docs/contracts/agent-report-handoff.md)。

安装项目依赖后在仓库根目录运行：

```console
python examples/card-report/demo.py --output outputs/card-report-handoff-demo
```

验证当前十一章布局：`python examples/card-report/demo.py --report-layout inference-v2 --output outputs/card-report-inference-demo`。该样例使用明确标注的合成确认分类，仅验证接口和真实报告算子，不是模型分类准确率实验。

示例使用合成材料，无网络、无模型调用。它构造合成通过状态Card，将新正文写入report_content，通过真实CollectCards、RenderDraft、ReportReviewLoopOperator、SaveRun算子，输出cards.jsonl、report.json、report.md及运行记录。目标目录必须不存在；重复运行请指定新目录。

报告代码可从cards.jsonl读取完整证据关系，从report.json的sections[].entries[].body读取条目正文。示例声明的通过状态仅用于离线联调，不模拟真实质量评测。

[live/cards.jsonl](live/cards.jsonl)包含上一轮三个真实PR的实际正文，原始pending状态没有被伪造为通过。每张卡的来源、构造方式和原运行编号在[provenance.json](live/provenance.json)。可直接验证字段、正文及packet；它们不会被现有放行规则直接列入报告正文。

人工查看可打开[排版后的vLLM #65310完整Card](live/vllm-65310.card.json)，与cards.jsonl对应行内容相同。
