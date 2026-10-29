# Auto Research Report

基于 SAGE 的 vLLM / vLLM-Ascend 性能优化情报日报流水线。

## 当前能力

- 使用真实的 `SAGE LocalEnvironment` 执行输入、日期筛选、分析、渲染和保存。
- 无密钥、无网络的合成样例回放；样例报告显著标注“合成样例”。
- 读取标准化 GitHub 快照，通过 OpenAI 兼容接口生成证据卡。
- 校验结构、原文引用、北京时间边界和重复事件；采集不完整或模型异常时退出失败。
- 每次运行生成 `events.jsonl`、`cards.jsonl`、`report.md` 和 `manifest.json`。报告均为待审核草稿。
- 独立的 arXiv 采集器（`scripts/arxiv_sage_collect.py`）：按北京时间半开窗口检索论文，核对分页与预算，保存原始 Atom 及 sha256，可离线回放。**尚未接入日报主流水线**，用法与验收边界见 [Issue #3 说明](docs/issue3-arxiv-acceptance.md)。

**尚未实现：GitHub 自动采集、PR 跨日进展合并、重要性排序、自动重试与备用切换、定时调度、Word 导出和发布。** 完整性标记由快照生产者提供，本项目尚不核验仓库事件是否全量抓取。精确引用校验不能替代人工事实审核。

## 当前算子图

最近核对：**2026-10-28**。图对应 [`run_pipeline()`](src/sage_vllm_daily/pipeline.py) 中实际执行的 `demo` / `run` 流水线。框内为五个 SAGE 算子；灰色节点表示图外准备和文件产物。

<!-- 算子图维护入口：改变节点、连接、数据契约、并行度或产物时，在同一个 PR 中同步更新此图、下方说明和核对日期。只画当前已实现并接入的节点。 -->
```mermaid
flowchart TB
    Prepare["图外准备<br/>读取标准化 JSON 快照、检查完整性与运行配置"]

    subgraph Pipeline["SAGE LocalEnvironment · 当前并行度均为 1"]
        SnapshotSource["SnapshotSource · BatchFunction<br/>发出整份快照，然后结束输入"]
        SelectDailyEvents["SelectDailyEvents · MapFunction<br/>北京时间日期筛选、事件去重、数量预算检查"]
        AnalyzeEvents["AnalyzeEvents · MapFunction<br/>批内逐条分析、结构与原文引用校验"]
        RenderDraft["RenderDraft · MapFunction<br/>保留相关卡片，按模板渲染 Markdown"]
        SaveRun["SaveRun · SinkFunction<br/>保存本次运行，标记 needs_review"]

        SnapshotSource -->|"snapshot"| SelectDailyEvents
        SelectDailyEvents -->|"snapshot + events"| AnalyzeEvents
        AnalyzeEvents -->|"snapshot + events + cards"| RenderDraft
        RenderDraft -->|"snapshot + events + cards + report"| SaveRun
    end

    Prepare --> SnapshotSource
    SaveRun --> Artifacts["运行产物<br/>events.jsonl · cards.jsonl<br/>report.md · manifest.json"]

    classDef arrSource fill:#dbeafe,stroke:#2563eb,color:#172554
    classDef arrMap fill:#eef2ff,stroke:#6366f1,color:#1e1b4b
    classDef arrSink fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef arrExternal fill:#f3f4f6,stroke:#6b7280,color:#111827
    class SnapshotSource arrSource
    class SelectDailyEvents,AnalyzeEvents,RenderDraft arrMap
    class SaveRun arrSink
    class Prepare,Artifacts arrExternal
```

- **数据粒度：** 箭头标注的是同一个批次中携带的字段。一份快照只发出一条数据消息，`AnalyzeEvents` 在内部串行遍历事件，尚未拆成事件级并行流。
- **分析方式：** 离线 demo 读取预制标注；模型模式逐事件调用配置的模型服务。渲染节点不额外调用模型。
- **完成边界：** 保存全部分析卡（包含未入选项）和相关条目的报告；先写 `.pending` 目录，完成后改名为最终目录。`needs_review` 表示等待审核。
- **第一阶段待接入：** [GitHub PR 自动检索（#2）](https://github.com/intellistream/auto-research-report/issues/2) 与 [arXiv 论文自动检索（#3）](https://github.com/intellistream/auto-research-report/issues/3)。接入后同步更新本图。

**维护约定：** 本节是当前执行图的维护入口。每次修改算子、连接关系、输入输出、并行度或产物时，在同一个 PR 中更新图、对应说明及核对日期；未实现的阶段继续通过 issue 跟踪。提交前对照 `run_pipeline()` 检查节点名称、顺序和数据粒度，并在 Markdown 预览中确认完整图没有重叠、裁切或错位。样式类统一使用 `arr` 前缀，避免 `transform` 等通用类名与预览器样式冲突。具体要求见 [协作规则](CONTRIBUTING.md)。


## 快速开始

需要 Python 3.11–3.13。SAGE 核心固定为 `isage==0.3.2.4`，不安装推理引擎，不需要 GPU/NPU。

```bash
git clone https://github.com/intellistream/auto-research-report.git
cd auto-research-report
python -m venv .venv
```

Linux/macOS 激活：`source .venv/bin/activate`。PowerShell 激活：`.\.venv\Scripts\Activate.ps1`。

```bash
python -m pip install -e ".[dev]"
sage-daily demo --date 2026-10-24
```

在仓库根目录运行。预期：5 条合成输入中，3 条属于目标日，2 条进入正文。终端输出本次草稿路径。无需 API key，也不会联网。

## 使用模型接口

默认模型：`Qwen/Qwen3.5-35B-A3B`。默认 A100：`https://a100-engine.sage.org.ai/v1`；备用 A6000：`https://a6000-engine.sage.org.ai/v1`。

由开发者将自己的个人密钥放入当前进程的 `SAGE_CODEX_API_KEY` 环境变量。密钥不得进入 Git、命令参数、样例或日志。`.env.example` 仅说明变量，CLI 不会自动加载 `.env`。

```bash
# 使用真实模型分析合成输入，输出仍标注合成样例。
sage-daily demo --date 2026-10-24 --analyzer llm --backend a100

# 分析采集同学提供的真实快照。
sage-daily run --input data/snapshot.json --date 2026-10-24 --backend a100

# 手动切换备用；不会自动重复请求。
sage-daily run --input data/snapshot.json --date 2026-10-24 --backend a6000
```

`SAGE_DAILY_BASE_URL` 如已设置，会覆盖 `--backend` 对应地址；切换备用前需清除该覆盖。只向你信任的 HTTPS 服务发送个人密钥。

默认每次最多分析 20 个窗口内事件，每个模型请求最多 1536 输出 token；超过条目数会明确失败，不会悄悄截断。确认调用预算后可设置 `--max-events`。当前逐条串行调用、关闭思考模式，拒绝截断、非 JSON、未正常完成或证据引用不匹配的输出。

## 开发检查

```bash
python -m pytest
ruff check .
ruff format --check .
```

CI 只使用合成样例和模拟 HTTP 响应，不需要个人密钥，不调用共享推理服务。手动 Demo 工作流可生成报告 artifact；尚未设置定时任务。

## 分工与资料

以下是后续开发任务；具体负责人姓名确定后替换 A / B / C。三人均覆盖 vLLM 和 vLLM-Ascend，按流水线模块协作。

### 同学 A：采集与归档

**输入：** 仓库列表、报告日期和采集范围。**输出：** 符合 `Snapshot` 契约的 JSON、原始 API 响应和采集记录。主修改目录为 `src/sage_vllm_daily/collectors/`。

1. **打通 GitHub 读取。** 读取两个仓库的 PR，提取标题、正文、链接、创建/合并时间和当前状态；先为每个仓库提供可核验样本。
2. **定义事件和时间。** 区分新建、合并、关闭与实质更新；生成稳定 `event_id`；按北京时间取窗口，保留发生时间和抓取时间。
3. **补齐证据。** 获取分析所需的评论、评审和代码变更片段，记录来源及时间；补采历史日报时，避免把截止时间之后的材料混入当天证据。
4. **处理采集异常。** 完成分页、限流处理、有限重试、搜索截断检测和失败记录；缺页或请求失败时标记 `collection_complete=false`。
5. **交付可回放数据。** 保存原始响应和标准化快照，提供离线转换方式及去重、时间边界、失败场景测试。

**验收重点：** B 能直接读取快照；C 能据完整性标记判断是否继续；任何条目都能回到原始证据；相同事件不重复出现。

### 同学 B：筛选、证据卡与质量评估

**输入：** A 的标准化快照，以及负责人审核过的样本。**输出：** 证据卡、筛选理由、标注集和质量评估结果。主修改目录为 `src/sage_vllm_daily/analyzers/`。

1. **建立判断标准。** 明确哪些改动值得进入性能日报，统一 KV cache、调度、量化、算子、通信、内存等分类，记录不入选的原因。
2. **制作人工标注集。** 从共同核验的 5 个 PR 开始，扩展到约 30 条；覆盖无关改动、无数字、微基准、端到端结果、性能回退和未合并条目。
3. **完善证据抽取。** 用中文解释瓶颈和机制，保留原文引用；区分作者报告与本项目复现，记录硬件、模型、工作负载、基线和限制。
4. **校验性能结论。** 推进数字、单位、比较对象和测试层级的结构化表达；缺失信息留空，不把算子提速推成服务吞吐提升或 Ascend 收益。
5. **评估和排序。** 在保留的验收样本上统计漏选、误选、数字错误和证据错误；给重要条目排序，并提供可解释的理由。

**验收重点：** 关键结论能定位到证据；无数据时不生成收益数字；状态和来源保持原始记录；重要条目召回以 90% 为起步目标，同时报告样本数与误选情况。

### 同学 C：SAGE 集成、运行与报告交付

**输入：** A 的快照、B 的分析接口和报告口径。**输出：** 可执行流程、日报草稿、运行清单和部署说明。主修改 `pipeline.py`、`reporting.py`、`cli.py`、`config.py` 及 `.github/workflows/`。

1. **接入真实数据。** 将 A / B 模块串入现有 SAGE 数据流，保留离线演示；检查数据契约，明确每一步的失败位置。
2. **管理模型调用。** 记录模型、参数、耗时和 token 用量；增加调用预算与有界并发，定义超时、限流和备用入口切换规则。
3. **完善报告呈现。** 按 B 的重要性结果组织条目，展示问题、机制、证据、条件、限制和来源；按约定合并同 PR 进展，并记录未展开条目的数量。
4. **保证运行可追溯。** 保存输入摘要、代码/提示词版本和逐条结果；区分成功、部分失败和失败，设计恢复与重跑，避免把失败当作“今日无更新”。
5. **部署每日草稿。** 在约定环境配置定时运行、日志和保留策略；连续观察 5 天，整理运行记录、错误说明和人工审核入口。

**验收重点：** 一条命令运行；无密钥的 CI 保持通过；失败有明确记录；重跑不会重复交付；生成内容保持待审核，发布由负责人决定。

### 项目负责人：口径、接口与验收

- 组织核验首批 5 个真实 PR，确定日报样稿、统计范围和证据标准。
- 确定运行环境、模型调用预算和报告交付时间，协调跨模块依赖。
- 审核共享 `schemas.py` 的变更；A 负责原始事件字段，B 负责分析字段，C 负责运行记录，涉及的同学共同检查兼容性。
- 每周检查一次真实日报的漏报、误报与修改时间；根据证据决定是否进入连续运行或发布阶段。

| 检查点 | A 交付 | B 交付 | C 交付 |
| --- | --- | --- | --- |
| 第 1 天 | 两仓库的字段映射和样本计划 | 5 个共同样本的标注规则 | 跑通现有演示，确认输入/输出契约 |
| 第 3 个工作日 | 可被读取的真实快照 | 5 个 PR 的证据卡 | 真实快照到日报草稿的完整演示 |
| 第一周末 | 采集异常测试和回放数据 | 标注集初版及错误统计 | 运行清单、错误处理和报告联调 |
| 第二周末 | 每日采集与补采记录 | 独立样本验收和每日抽查 | 连续 5 天运行记录及交付说明 |

上述计划以每人每周约 10–15 小时为参考，具体任务顺序、交接材料和验收方法见 [详细任务书](docs/student-tasks.md)。公共契约见 [架构与接口](docs/architecture.md)，提交要求见 [协作规则](CONTRIBUTING.md)。

## 上游参考

- [SAGE](https://github.com/RIDE-Lab/SAGE)：数据流运行时。
- [vLLM](https://github.com/vllm-project/vllm) 与 [vLLM-Ascend](https://github.com/vllm-project/vllm-ascend)：目标信息源。
- [Qwen 模型说明](https://huggingface.co/Qwen/Qwen3.5-35B-A3B)：模型接口与思考模式参数。

本仓库未收录个人密钥、群聊记录或既有研究材料。开源范围与许可证由项目负责人另行确定。
