# 两日样本日报：无环路与当前 card 环路

先读[并排阅读稿](comparison.html)和[本轮结论](../../agent-loop-validation-20261103.md)。这是两个日期各四条 PR 的有限样本，不是全日发现、论文 join 或整套生产调度测试。`write-entry` 没有进入本实验，不能把 card loop 的表现归因于逐断言新 Prompt。

先按日期、仓库、PR 编号确定八条，读取本地历史原文；未把人工最终日报内容送入模型。初次分析统一冻结，先完成 [pre-loop-assessment.md](pre-loop-assessment.md)，再执行环路，最后写 [post-loop-assessment.md](post-loop-assessment.md)。原文参考 [source-rubric.json](source-rubric.json) 只供独立评阅，不是必须全写进日报的清单或新的运行时规则。评阅为 Codex 辅助，不是人类盲评；编辑分钟数未测。

## 结果与保留范围

- A100 首批八条均 502，未产生初稿；切换到 A6000 同一模型后重开一轮、两臂同后端。全部失败保留，不按生成质量筛选。
- A6000 八次初始 HTTP 均 200；两份完整响应被初始数字包含检查拒绝，见 [initial-failure-diagnosis.json](initial-failure-diagnosis.json)。六条有效初稿进入配对。
- 六条整个 `analysis` 前后不变；57 条预标正确命题保留，既有错误和遗漏也未减少。loop 16 次 HTTP 200、额外 83,440 tokens；其中有截断审稿和预算升级，不能当语义纠错。完整用量见 [run-summary.json](run-summary.json)。
- Search 固定为无新增证据的替身，本轮调用数为 0，不宣称验证了真实搜索。

`a6000-frozen-runs.zip` 保存 409 个原始文件：两阶段的 frozen inputs、来源版本、全部实现/Prompt、请求响应、初稿和最终卡片、review trace、失败、四份完整 Markdown 阅读稿，以及本页 HTML 的构建脚本。`archive-entries.json` 锁定 ZIP 每个成员的原始字节。采用压缩包避免在仓库中重复展开两套相同源码和来源；不截断 HTTP 输出或仅挑选成功结果。

`a100-failures` 保存首批原运行 manifest、八条失败结果与八份网关响应。仅公开副本中的 Cloudflare 客户端 IP 被去除（包括 base64 副本），映射在 `redactions.json`；原始响应字节和哈希仍在本地研究目录。原 manifest 中相关原始哈希因此与公开脱敏文件不同，不能冒称它们逐字相同。A6000 ZIP 不受此脱敏影响。

## 离线复核与后续复测

```powershell
python docs/quality-cases/report-pair-20261103/verify_archive.py
```

此命令不解压、不联网，核验 409 份内容、运行 manifest 中的哈希、共同初稿及六条正文相同；不是再次模型推理，也不证明语义正确。

新实验使用仓库 `scripts/evaluate_report_pair.py` 的 `prepare` → `run --phase initial` → `render` → 冻结初稿评阅 → `run --phase loop` → `render`。每阶段必须新目录；初始失败不自动补抽，阶段预算重新计量，不声称生产断点续跑。两臂保持同一后端、配置和初稿。不要在看过结果后修改 Prompt 再覆盖本档案。
