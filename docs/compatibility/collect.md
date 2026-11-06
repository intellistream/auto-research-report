# 旧 Collect 入口兼容说明

SearchEvents 的最小实现已接入 `run --collection`（事件筛选 + 首次取材），开发任务见 [#8](https://github.com/intellistream/auto-research-report/issues/8)。旧 `collect`、`replay-collection` 与快照输入仍可使用；本页记录过渡实现，不表示需要长期维护两条主流程。

## 当前入口

`collect` 是独立执行的采集链；`run --collect` 会先跑一次这条链，再回放归档继续分析。两者共用同一套请求契约与预算。为满足首次代码分析，`run --collect` 对GitHub自动开启`archive_pull_files`；独立`collect`保持默认关闭，需用`--archive-pull-files`或配置显式开启。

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

或让一条命令先采集再分析（窗口由 `--date` 推出，预算取 `collect` 的默认值）：

```bash
sage-daily run --collect --date 2026-10-27 \
  --repository vllm-project/vllm --repository vllm-project/vllm-ascend \
  --collection-root collections --output outputs
```

`--collect` 与 `--input`、`--collection` 三选一；`--repository`/`--keyword`/`--category` 只在 `--collect` 下有效。它会先检查模型配置，缺少 `SAGE_CODEX_API_KEY` 时直接失败，不会先花十几分钟采集。GitHub `/files` 响应会归档为版本绑定的patch片段；同一批次同一PR聚合成一张卡。采集结果为 `partial` 时仍按既有规则拒绝出草稿，并报出归档路径供核对。

### 性能筛选（可选，默认关闭）

正常日报只需要推理性能相关的 PR。GitHub 每日发现已改为**只查当天合并**的 PR（`merged:>=START merged:<END`，半开区间，默认 `Asia/Shanghai`），每个候选再花一次详情请求确认 `merged_at`；门禁作用在这批已确认合并的候选上，省下的是被跳过 PR 的 5 个列表端点。深抓一个 PR 要 6–7 次请求（详情、timeline、评论、review、review 评论、commits，可选 files）。`--performance-profile performance` 在深抓之前用搜索响应里已有的元数据筛一次：

```bash
# 正常日报（run --collect）也可以开；两种入口语义相同
sage-daily run --date 2026-11-03 --collect --repository vllm-project/vllm \
  --performance-profile performance --output outputs
sage-daily collect --date 2026-11-03 --performance-profile performance --output collections
# 或在 config 文件的 GitHubSource 里写 "performance_profile": "performance"
```

只跳过两类：标题里已声明为非运行时工作的（`[Doc]`、`[CI]`、`[Test]`、`[Docker]`、`chore:` 等），以及标为外围子系统且全文找不到任何性能措辞的（`[Frontend]`、`[Tool Parser]`、`tracing:`、audio 等）；判不准的一律保留。规则先清掉模板正文再判断，因此 `vllm-ascend` 模板里那条 `**Performance impact**` 不会把任何 PR 变成性能改动。被跳过的候选记在 `discoveries.jsonl` 的 `skipped_by_profile` 里，`reasons` 写明依据，`coverage_limitations` 记录计数与规则版本，`complete` 只覆盖筛选后的范围。默认 `off` 与旧行为完全一致，历史归档和回放不受影响。

有两点容易被忽略，都在这条命令下成立：

- **它改变的是当天语料，不只是抓取计划。** 被跳过的 PR 若当天确实有事件（例如当天新建的文档 PR），这些事件根本不会生成。两个仓库同一天（2026-11-03）的**离线模拟**（归档字节 + MockTransport，非真实网络）：

  | | 合并候选 | 记录 | 跳过 | 模拟请求 | 事件 |
  | --- | --- | --- | --- | --- | --- |
  | vllm `off` | 100 | 69 | — | 446 | 74 |
  | vllm `performance` | 100 | 58 | 11 | 391（−12.3%） | 61 |
  | ascend `off` | 53 | 53 | — | 319 | 76 |
  | ascend `performance` | 53 | 33 | 20 | 219（−31.3%） | 42 |

  两个仓库的"合并候选"来自归档里当天的 `merged:` 结果页（100/53 条），记录数少于候选数是因为其中一部分详情 `merged_at` 落在窗口之外——搜索限定符只是发现，详情时间是准绳，这正是本节要说明的机制。

  保留下来的 PR 的事件与开启前**逐条相同**，被丢掉的只属于已声明的非运行时段范围。`vllm-ascend` 的降幅更大，因为它当天的合并 PR 里文档与 CI 占比更高。这些数字是"适配器会发出的请求数"，不是网络账单；真实数字只能来自真实 `collect` 运行。

- **`complete` 的含义随之收窄。** 它只表示"声明的（已筛选）范围"完成，既不能说"该仓库当天没有别的更新"，也不能说"被跳过的 PR 都不重要"。逐条理由在 `discoveries.jsonl` 与 `retrieval/relevance.py` 的规则里可查。

实测与规则见[采集契约](../contracts/collection.md)，离线复现脚本 `scripts/measure_performance_gate.py`。


模型配置见 [README](../../README.md#使用真实模型)。采集包的 `snapshot-v1.json` 与 `run --input` 格式兼容。`complete` 仅表示声明的采集计划未检测到缺口，不证明历史事件绝对全量；不完整采集会被日报入口拒绝，不能当作“当天无更新”。v1 快照只投影 GitHub 事件，丢失论文及部分材料类型与元数据，完整原始材料仍需从采集包核对。

## SearchEvents 接入与旧入口退出条件

- #2、#3 的来源适配、分页、限流、原始响应归档和回放能力由 SearchEvents 按需复用，不能随旧命令一起丢失。
- `run --collect` 已把检索与分析串成一条命令，但**只用注入的离线采集器验证过**；真实网络下的空结果、限流与部分成功路径尚未端到端跑过一次完整模型分析。
- 明确旧快照/命令的调用方迁移方式，再在后续 PR 删除重复入口和接线，同步本页、CLI 帮助、算子手册与样例。
- 此次文档调整不删除采集代码、不关闭来源任务，也不将 SearchEvents 描述为已经实现。

图文维护继续遵循 [CONTRIBUTING](../../CONTRIBUTING.md) 和[算子维护规范](../operators/maintenance.md)。
