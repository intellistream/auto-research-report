# v2 真实开发样本

本目录含 5 个 PR、1 篇论文、1 篇官方博客的来源核验种子。所有卡片为 `assistant_source_checked`，审核状态为 `needs_review`。这些不是合成数据，也不是人工审核通过的金标准或某日完整日报。

```bash
sage-daily validate-evidence --input examples/evidence
```

入口由 `manifest.json` 显式列出。SourceSnapshot 只保存有定位的短选段，哈希只覆盖该选段；完整上下文在原始链接。哈希与逐字引用通过不等于结论已通过事实审核。

阅读：[逐项核验记录](../../docs/seed-review.md)、[v2 契约](../../docs/evidence-contract-v2.md)、[日报验收标准](../../docs/report-acceptance.md)。

这些样本已经用于开发，后续评估需另建独立保留集。同一 PR、同一论文的多版本不得跨开发/验收分组。
