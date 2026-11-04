# 主要职责与空候选实验归档

[完整结果与限制](../../report-section-primary-role-20261104.md)。PR 保持 Draft。

- `previous-assessment.json`：上一轮冻结初稿复核基线，使用其中 `scores.new` 比较，不能误取旧合并协议的 `scores.old`。
- `selection-assessment.json`：本轮被否决的“仅比较类别 ID”方案，错误确认 5 个，不能作为交付实现。
- `approval-assessment.json`：最终提案／批准分离方案；原标签与既有裁定标签分别评分。
- `production-assessment.json`：9 例生产入口，重新生成初稿，不是同初稿因果对照。
- `audit.json`：逐例语义标签、确认校验、真实终态、用量和字段保留结果。`preservation` 组没有人工分类标签，`correct=null`；它的 2 个有效确认只用于检查分类状态变化时正文是否保留。

| 压缩包 | 内容 | 文件数（含 manifest） |
|---|---|---:|
| `selection-artifacts.json.gz` | 不采用的 v3；28 例、40 个模型响应 | 444 |
| `approval-artifacts.json.gz` | 最终 v4；28 例、45 个模型响应 | 449 |
| `production-artifacts.json.gz` | 9 例实际生产节点、42 个模型响应 | 262 |
| `preservation-artifacts.json.gz` | 3 张已有装配正文 Card、6 个模型响应 | 174 |

`sha256.json` 保存包哈希。格式与[上一轮归档](../report-sections-20261104/README.md)一致：解压 JSON 的 `files` 是相对路径到原始字节 Base64 的映射，`format="file-bytes-base64-v1"`。所有原始换行、源码、Prompt、HTTP 请求／响应、Trace、初稿、终稿及用量均保留；按 manifest 校验恢复后的字节，禁止改变冻结记录。

离线评分：

```text
python scripts/evaluate_section_repair.py score 恢复后的approval目录 docs/quality-cases/section-primary-role-20261104/evaluator-labels.json docs/quality-cases/section-primary-role-20261104/adjudications.json
```

评分器会在该次冻结实现的子进程中重算确认记录，不应拿当前策略去校验历史版本并将全部历史确认算成失败。`pending_whole_cards` 是未放行总数，精确 `pending/escalated/no_card` 状态见 `audit.json`。

`audit.py`、`publish.py` 和 `run_preservation_probes.py` 是记录执行目录约定的实验脚本，不属于生产运行接口。模型访问仅发生在显式在线驱动中。人工标签与裁定文件只供离线评分，未进入模型请求。三个正文探针采用独立新预算，不纳入同预算配对准确率比较。
