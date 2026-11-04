# 项目目录与依赖边界

代码按职责组织，人员分工见[负责人表](ownership.md)，四段交接与独立运行见[开发指南](workflows.md)。目录不以成员姓名命名，成员交接不需要移动代码。

## 从任务找到代码

以下路径相对于 `src/sage_vllm_daily/`；这是当前实现布局，不是待建目录。

```text
cli.py                     命令参数、调用与退出码
orchestration/             生产构图；daily.py 管理环境生命周期
  daily.py                 唯一日报顶层组装入口
  search.py                搜索与输入准备子图
  analysis.py              首次分析子图
  review.py                卡片评审反馈子图
  report.py                报告子图
operators/                 SAGE 节点实现，按四段职责维护
  search/                  MingXuan、shiwen：入口取材与输入准备
  analysis/                MingXuan、shiwen：首次结构化分析
  review/                  Ruicheng 牵头，Zhe、Changwu：审查与修订
  report/                  ziao：汇总、组稿、报告质量与保存
contracts/                 可序列化的公共业务模型
  stages.py                当前四段主链的实际交接模型
  research.py              研究协议模型及采集检查点，部分尚未接入主链
  improvement.py           外环改进协议；没有自动部署实现
runtime/                   图执行消息、资源、trace 与预算接入
agents/                    Search/Research 策略、提示词、模型及工具调用基础设施
review/                    规则、模型评审、反馈策略与报告评审逻辑
  decision.py              研究协议的确定性决策函数，尚未接入日报反馈图
retrieval/                 批量来源采集、归档与重放
  tasks.py                 CollectionBundle → TaskBatch，尚未接入日报主链
lookup/                    GitHub/arXiv 定向查询适配器
reporting.py               报告模型、组稿与渲染
devtools/                  开发入口；调用生产实现进行离线验证
  debug.py                 全链、阶段与节点调试
  debug_cli.py             debug 子命令
  export_contracts.py      协议 Schema 与合成示例导出
workflow/                  旧 Python 导入的兼容导出，不再放实现
pipeline.py                旧日报 API 的兼容导出
review/graph.py            旧卡片图 API 的兼容导出
```

`schemas.py`、`evidence.py` 和 `retrieval/contracts.py` 保留各自已有领域模型；`contracts/stages.py` 引用这些类型，不复制另一份定义。`collectors/snapshot.py` 负责已有快照读入，`analyzers/llm.py` 保留已有分析入口。`eval/` 维护独立质量评估。这次不搬迁另一开发线正在修改的采集实现，也不新增空壳业务模块。

SearchEvents 与 AnalyzeEvents 的具体分工由 MingXuan、shiwen 商定。SearchAgent 是环内定向补查，由审查组负责。ziao 的相关工作 join 和两层分类需要后续实现及公共接口评审；目录划分不表示这些能力已经完成。`agents/research.py` 同时用于首次分析和环内修订，其共享修改由两组共同评审。

## 依赖方向

生产主链为 `CLI → orchestration → operators → 领域实现/外部适配器`。`contracts/` 描述跨阶段数据，`runtime/` 保存进程内执行状态；客户端、时钟和 trace writer 不进入业务 JSON。

- 子图使用调用方提供的环境，返回流；只有顶层负责提交和关闭。
- 算子不导入 `orchestration/`、`devtools/` 或 CLI。组合顺序和生命周期不写进节点。
- 公共契约不导入算子、构图、运行时或开发工具，也不导入 SAGE 执行模块。
- `devtools/` 可以调用生产构图和算子；生产构图和节点不调用开发工具。
- 仓库生产代码和示例使用规范路径，兼容入口只服务旧调用方，不增加新逻辑。

这些边界及兼容对象身份由 `tests/test_architecture_boundaries.py` 检查。业务正确性仍由阶段、反馈图、失败场景和端到端测试验证；目录检查不能替代行为测试。

## 路径迁移与兼容

| 旧路径 | 当前实现路径 | 兼容方式 |
| --- | --- | --- |
| `workflows/{daily,search,analysis,review,report}.py` | `orchestration/` 下同名模块 | PR 内新增且尚未合入 main 的路径直接更新，不保留另一套构图入口 |
| `workflows/{debug,debug_cli}.py` | `devtools/` 下同名模块 | Python 调用方迁移；`sage-daily debug` 命令不变 |
| `workflow/contracts.py` | `contracts/research.py` | 旧模块显式导出原有业务类型 |
| `workflow/improvement.py` | `contracts/improvement.py` | 旧模块显式导出原有业务类型 |
| `workflow/tasks.py` | `retrieval/tasks.py` | 旧模块导出同一个 `build_tasks` 函数 |
| `workflow/routing.py` | `review/decision.py` | 旧模块导出同一个 `decide` 函数 |
| `workflow/export.py` | `devtools/export_contracts.py` | 旧模块导出原有三个导出/样例函数 |
| `pipeline.py`、`review/graph.py` | `orchestration/`、`operators/`、`runtime/` | 保留既有显式导出 |

旧 `workflow/` 是兼容包，不能作为新开发入口；未来移除需要单独声明破坏性版本和迁移期。本次没有警告副作用、动态导入拦截、模型复制或第二套执行逻辑。模型字段、JSON Schema、导出命令名 `export-workflow-contracts` 及 `schemas/workflow/`、`examples/workflow/` 文件布局保持不变。

## 文档与验证材料放哪里

| 内容 | 维护位置 |
| --- | --- |
| 目录、职责、交接与开发步骤 | `docs/contributing/`，从本页和负责人表进入 |
| 当前可执行算子的接口 | `docs/operators/`；沿用五类手册导航 |
| 公共数据及版本语义 | `docs/contracts/`，引用源码定义 |
| 可复现离线案例 | `examples/operators/` 与现有阶段调试；不复制业务实现 |
| 自动验证 | `tests/`；架构边界、阶段交接、领域行为和端到端测试各有明确文件 |
| 历史方案和验证记录 | `docs/superpowers/`、带日期的验证记录；不能作为当前路径索引 |

每项改动先确定主责目录，再检查上游输入、下游验收和文档影响。公共契约由提供方和所有接收方共同评审；共享部分尚未明确的协调人继续标为待定。具体必查项遵循[算子维护规范](../operators/maintenance.md)。

日报独立入口补充：`contracts/daily_report.py` 定义目标展示交付；`daily_report/` 实现集中适配、生成、组装及导出，`orchestration/daily_report.py` 负责执行与终态，`daily_report/cli.py` 仅组织参数和模型资源。它不替代旧 reporting.py 与旧报告阶段。见[运行说明](../daily-report-assembly.md)。
