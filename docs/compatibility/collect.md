# 旧 Collect 入口兼容说明

SearchEvents 的最小实现已接入 `run --collection`（事件筛选 + 首次取材），开发任务见 [#8](https://github.com/intellistream/auto-research-report/issues/8)。旧 `collect`、`replay-collection` 与快照输入仍可使用；本页记录过渡实现，不表示需要长期维护两条主流程。

## 当前入口

`collect` 是独立执行的采集链，尚未与日报主链连成一条命令。

对应实现为 [retrieval/pipeline.py](../../src/sage_vllm_daily/retrieval/pipeline.py)。`RequireComplete` 已实现，但这条入口没有调用它。节点接口见[采集算子手册](../operators/README.md#采集与归档)，字段及产物见[采集契约](../contracts/collection.md)。

## 现有调用方式

```bash
# 采集不调用模型；GITHUB_TOKEN 可提高 GitHub API 额度
sage-daily collect --date 2026-10-27 --output collections

# arXiv 单来源，或使用 config/retrieval-both.example.json 配置双来源
sage-daily collect --date 2026-10-21 --source arxiv --keyword "KV cache" --category cs.DC --output collections

# 将 collect-RUN_ID 替换为本次实际输出目录
sage-daily replay-collection --input collections/2026-10-27/collect-RUN_ID

# 日报分析使用模型；先按 README 配置模型访问
sage-daily run --input collections/2026-10-27/collect-RUN_ID/snapshot-v1.json --date 2026-10-27 --output outputs
```

也可以用采集包直接进入首次分析（`SearchEvents`，事件与材料来自已验证归档）：

```bash
sage-daily run --collection collections/2026-10-27/collect-RUN_ID --date 2026-10-27 --output outputs
```

模型配置见 [README](../../README.md#使用真实模型)。采集包的 `snapshot-v1.json` 与 `run --input` 格式兼容。`complete` 仅表示声明的采集计划未检测到缺口，不证明历史事件绝对全量；不完整采集会被日报入口拒绝，不能当作“当天无更新”。v1 快照只投影 GitHub 事件，丢失论文及部分材料类型与元数据，完整原始材料仍需从采集包核对。

## SearchEvents 接入与旧入口退出条件

- #2、#3 的来源适配、分页、限流、原始响应归档和回放能力由 SearchEvents 按需复用，不能随旧命令一起丢失。
- 事件发现仍取决于先跑 `collect`；一次命令的检索→分析联调、空结果与限流路径待 #8 继续推进。
- 明确旧快照/命令的调用方迁移方式，再在后续 PR 删除重复入口和接线，同步本页、CLI 帮助、算子手册与样例。
- 此次文档调整不删除采集代码、不关闭来源任务，也不将 SearchEvents 描述为已经实现。

图文维护继续遵循 [CONTRIBUTING](../../CONTRIBUTING.md) 和[算子维护规范](../operators/maintenance.md)。
