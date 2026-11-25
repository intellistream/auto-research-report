# 旧 Collect 入口兼容说明

SearchEvents 已接入 `run --collection`（事件筛选 + 首次取材），并支持 GitHub PR 与带版本的 arXiv 论文摘要进入 AnalyzeEvents；开发任务见 [#8](https://github.com/intellistream/auto-research-report/issues/8)。旧 `collect`、`replay-collection` 与快照输入仍可使用；本页记录过渡实现，不表示需要长期维护两条主流程。

## 当前入口

`run --collect` 和 `collect --source arxiv` 都支持重复传入 `--query`。例如，`--query 'all:"attention"' --query '(ti:"large language models" AND abs:"accelerators")' --category cs.LG` 会分别执行两组查询并合并候选。简单短语仍可通过 `--keyword` 传入。要复用实测的检索范围，将[参考清单](../../examples/arxiv-topic/reference.2024-01-18.json)里的每个 queries 值传给一个 `--query`，每个 categories 值传给一个 `--category`。

推理性能日报可用 `--arxiv-inference` 加载七组固定查询。默认类别是 `cs.DC`、`cs.LG`、`cs.PF`。显式传入 `--category` 可覆盖类别。自定义检索使用 `--query` 或 `--keyword`。新增查询覆盖少步采样、解码顺序、端侧模型、低精度推理、模型压缩和动态计算。每篇论文仍保留全部命中的查询，进入分析时仅保留一个版本化身份。[真实查询及逐篇核对](../arxiv-topic-acceptance.md)

2026-11-24 验收补充：CLI 对 complete 显示“请求成功，本次查询结果为 N 条”；failed 显示“请求失败，结果未确认”；partial 显示“部分完成”，并列出未完成查询/范围。不完整采集退出2且不生成正常日报，不把失败或部分成功解释为空结果。对应测试 `tests/test_arxiv_collection_status.py`。

2026-11-23：`run --collect` 默认将已有 arXiv 缓存绑定到 `<collection-root>/.cache/arxiv`，有无复用归档均启用；注入的 collector 仍按原样执行。缓存 TTL 继续为 3600 秒，命中保留原 `captured_at` 并另记 `reused_at`。相同查询在有效期内重复运行不再下载；过期、失败或解析不通过的页面沿用原有缓存规则。

`collect` 是独立执行的采集链。`run --collect` 先归档再回放分析，自动开启 `archive_pull_files` 和 `versioned_patch_evidence`。独立 `collect` 可通过 `--archive-pull-files` 和 `--versioned-patch-evidence` 显式启用。

对应实现为 [retrieval/pipeline.py](../../src/sage_vllm_daily/retrieval/pipeline.py)。`RequireComplete` 已实现，但这条入口没有调用它。节点接口见[采集算子手册](../operators/README.md#采集与归档)，字段及产物见[采集契约](../contracts/collection.md)。

## 现有调用方式

```bash
# 采集不调用模型；GITHUB_TOKEN 可提高 GitHub API 额度
sage-daily collect --date 2026-10-27 --output collections

# arXiv 单来源，或使用 config/retrieval-both.example.json 配置双来源
sage-daily collect --date 2026-10-21 --source arxiv --keyword "KV cache" --category cs.DC --output collections
sage-daily collect --date 2024-04-16 --arxiv-inference --output collections

# 将 collect-RUN_ID 替换为本次实际输出目录
sage-daily replay-collection --input collections/2026-10-27/collect-RUN_ID

# 日报分析使用模型；先按 README 配置模型访问
sage-daily run --input collections/2026-10-27/collect-RUN_ID/snapshot-v1.json --date 2026-10-27 --output outputs

# arXiv 必须从完整采集包进入，snapshot-v1 会丢失论文
sage-daily run --collection collections/2026-10-21/collect-RUN_ID --date 2026-10-21 --output outputs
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

`--collect` 与 `--input`、`--collection` 三选一。`--repository`、`--keyword`、`--category` 只在 `--collect` 下有效。主流程先检查模型凭据。GitHub `/files` 响应归档为版本绑定的 patch 片段，同一批次同一 PR 聚合成一张卡。arXiv Atom 记录保留 `vN` 与摘要，每个版本生成一张论文卡。混合来源要求 arXiv 查询全部完成、GitHub 合入名单完整。个别 GitHub 详情取材失败时，仍然生成带缺口说明的草稿。

### 论文进入报告

纯论文归档与混合归档都可使用报告入口。以下命令读取一个与报告日期匹配的已验证归档。

```bash
sage-daily run --collection /path/to/archive --date 2025-02-11 --daily-report --direct-reader-writing --backend opencode-go --output outputs
```

论文保留 arXiv ID 和版本，进入「十一 论文」，沿用问题、优化方法、效果与边界三段。固定版本的摘要和补查证据可追溯。历史日使用当日截止时间，只在能归属于该日期时使用本次观察到的版本。后续版本超出截止时间时记为材料缺口。已完整返回零条候选时输出 `no_cards`，超时和限流留在采集故障记录。

未通过卡片审查的论文保留在 `daily-report/pending-papers.json`，报告覆盖说明显示待核数量。混合日报中，论文遇到可识别的写作证据或校对失败时，也会列入该清单。原始写作结果与失败原因保留，独立通过校验的其他条目可继续成稿。由同一次运行产生的 `manifest.json`、`report.json` 和 `flow.png` 可交给网站的 `scripts/import-pipeline-report.py <daily-report> --output <preview-dir>` 做预览。发布走网站侧的人工复核流程。

### 每日发现范围：只看当日合并（`discovery_scope="merged"`）

生产日报（`run --collect --daily-report`）只关心**当日合并**的 PR。GitHub 发现因此改成每个仓库一条合并窗口查询：

```text
repo:<repo> is:pr merged:START..END_MINUS_ONE_SECOND
```

半开区间 `[start, end)` 借闭区间 `..(end - 1s)` 表达；窗口默认 `Asia/Shanghai`，两端换算成 UTC 后写入。`collect` 默认仍是 `activity` 范围（四条生命周期查询），历史归档与回放原样可读——合并窗口是生产日报路径注入的显式选择，不是全局默认值。

每个候选仍要多花一次详情请求：详情里的 `merged_at` 才是准入准绳，搜索限定符只是发现。时间合法但越界的候选整条排除并计入 `coverage_limitations`；身份不符、缺字段或时间不可解析的候选记为失败并保留响应 ID。因此当日候选集是"窗口内合并的 PR"，而不是"搜索说合并了的 PR"。

**候选筛选只有一个入口。** `GitHubSource.candidate_policy`（`all` / `performance-v1` / `selected-v1`）是唯一筛选器，由生产日报的分阶段发现驱动；`performance-v1` 与合并窗口互斥，契约校验直接拒绝这种组合，避免完整清单被 Top‑N 削掉。本分支不引入第二套筛选器，先前分支里的 `performance_profile` 与 `retrieval/relevance.py` 已移除——那是 PR #31 的独立议题。

**`complete` 的含义随之收窄。** 它只表示"声明窗口内合并的 PR 已采集完成"，既不能说"该仓库当天没有别的更新"，也不能说被排除的候选都不重要。这条限制固定写入 `coverage_limitations`。

查询语法、端点语义与失败分类的完整说明见[采集契约](../contracts/collection.md)。


模型配置见 [v2.0 启动指南](../daily-report-v2.0.md#安装)和 [LongCat 配置](../longcat.md#本机配置)。采集包的 `snapshot-v1.json` 与 `run --input` 格式兼容，但该旧文件只投影 GitHub 事件；论文分析必须从完整 CollectionBundle 经 `run --collection` 或 `run --collect --keyword` 进入。`complete` 仅表示声明的采集计划未检测到缺口，不证明历史事件绝对全量；不完整采集会被日报入口拒绝，不能当作“当天无更新”。

## SearchEvents 接入与旧入口退出条件

- #2、#3 的来源适配、分页、限流、原始响应归档和回放能力由 SearchEvents 按需复用，不能随旧命令一起丢失。
- `run --collect` 已把检索与分析串成一条命令，但**只用注入的离线采集器验证过**；真实网络下的空结果、限流与部分成功路径尚未端到端跑过一次完整模型分析。
- 明确旧快照/命令的调用方迁移方式，再在后续 PR 删除重复入口和接线，同步本页、CLI 帮助、算子手册与样例。
- 本次接线不删除采集代码或旧快照入口；arXiv 当前分析范围是版本化摘要，不能据此宣称已完成全文采集与实验表解析。

图文维护继续遵循 [CONTRIBUTING](../../CONTRIBUTING.md) 和[算子维护规范](../operators/maintenance.md)。

### 有界性能候选采集（显式启用）

`run --collect --repository vllm-project/vllm --repository vllm-project/vllm-ascend --performance-candidates 24 ...` 或 `collect --date YYYY-MM-DD --performance-candidates 24` 会启用 `performance-v1`。配置文件可设置 GitHub source 的 `candidate_policy: "performance-v1"` 与 `candidate_limit: 24`；默认仍是 `all`。

该策略先归档搜索结果，再仅用标题与标签筛选性能、计算内核、运行时与内存主题；正文模板不参与筛选。明显的 Doc/CI/Style/Sync 标题前缀不进入详情采集，但 documentation 等标签本身不会排除真实运行时修改。创建时间不早于报告窗口末端的 PR 排除。每仓库优先生命周期查询候选，再按信号得分、PR 编号排序；两个仓库轮流取得名额，总计最多 N 个 PR。限制是明确的采集范围，不是耗尽 `max_records` 后把失败改成成功。

全部候选（含未选中者）写入 `discoveries.jsonl`，`candidate_decision` 保存标题、标签、分数、信号、名次及原因；排除项使用 `excluded_by_policy`。离线回放从原始响应重算，拒绝不一致的选择记录。`coverage_limitations` 明示发现数、入选数与范围，`complete` 只表示声明的计划完成，不表示覆盖当天所有性能变更，也不承诺关键词召回率。标题、标签和分页数据均为采集时状态。

该模式在搜索计数超过 100 时先拆分时间窗口，避免多页搜索计数漂移；默认 `all` 保留原有 1000 阈值。搜索时间语义不变，失败与拆分预算仍严格记录。CLI 性能模式预算为 2000 请求、800 页、128 次拆分、1800 秒；`collect` 的显式预算参数可覆盖这些值，配置文件完全遵循自身预算。此选项仅限制采集；分析事件数、审查与证据门禁继续独立生效。
