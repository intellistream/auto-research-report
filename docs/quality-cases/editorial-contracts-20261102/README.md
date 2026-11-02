# 编辑约束实测材料

本文档是 [本轮实施报告](../../agent-loop-editorial-contracts-20261102.md) 的完整材料索引。所有运行均须语义评阅；最终 A7 和迁移样本都未放行。

- 原始模型输入：[a7-input.json](a7-input.json)、[transfer-input.json](transfer-input.json)。A7 来自上一轮实际 Search 结果；新 PR 正文的 GitHub 返回保留在 [fresh-source-65030.json](fresh-source-65030.json)。没有人工事实答案输入。
- A7 全部开发尝试：[1](a7-run1/result.json)、[2](a7-run2/result.json)、[3](a7-run3/result.json)、[4](a7-run4/result.json)、[5](a7-run5/result.json)、[最终](a7-final/result.json)。对应目录内有输入、trace、usage 和已生成的草稿。
- 迁移尝试：[1](transfer-run1/result.json)、[2](transfer-run2/result.json)、[最终](transfer-final/result.json)。均没有合法实验，不生成稿件。
- [最终 A7 待审稿](a7-final/draft.md)、[Codex 逐项语义评阅](review.md)。这是参与开发后的明文评阅，不是人工盲评。
- 每个 `result.json.attempts` 保存该次实际 Prompt、schema、完整输入及模型提议；`run.json` 保存模型和配置。`implementation-final/` 是两个最终运行开始时的 13 个编辑源码/Prompt 的精确副本，与各自运行指纹匹配；不是要安装的另一份包。
- 当前提交相对该快照，仅补充正确性字段补丁的作者来源限制与格式调整；最终两个运行没有走该补丁分支。下面的完整结果重放验证了这两个运行的输入、Prompt 与结果保持一致。

```powershell
python docs/quality-cases/editorial-contracts-20261102/replay.py
```

重放不联网、不需凭据、不调用模型。它使用保存的提议/失败重新执行当前编辑逻辑，断言模型输入、Prompt 和最终结果相同；不证明再次调用 Qwen 会得到相同文案。

**记录完整性边界：**早期 `a7-run1..3` 没有独立 raw-responses 文件；`a7-run4..5` 与 `transfer-run1..2` 的记录器只保存能从底层返回的响应。其失败 trace 和调用输入仍在，但被底层拒绝的全部原文不能补造。最终版本已在协议校验前记录 HTTP envelope，见两个 `*-final/raw-responses.json`；失败内容、finish_reason、usage 均可查。最终未发生凭据泄露，脱敏行为另有离线回归。

[manifest.json](manifest.json) 对归档文件字节做 SHA-256 校验；`.gitattributes` 禁止 Git 自动改变这些归档的换行。`summary.json` 从运行记录汇总调用与 token，不把调用数当独立样本数。
