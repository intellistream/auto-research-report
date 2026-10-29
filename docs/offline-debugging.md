# 离线全链与子流程调试

实现入口为 [devtools/debug.py](../src/sage_vllm_daily/devtools/debug.py)，调用 [orchestration/](../src/sage_vllm_daily/orchestration/) 的生产子图；目录迁移不改变下列命令。公共算子样例直接从 `operators/` 导入实现。

安装开发依赖后在仓库根目录执行。默认示例不读模型密钥、不发网络请求；使用真实 SAGE 构图、契约、反馈和报告审查。外部分析与补查由离线 fixture 替代，因此结果只证明工程行为。

## 整图

```bash
sage-daily demo --date 2026-10-24
sage-daily debug --stage all --input examples/events.json --date 2026-10-24 --annotations examples/annotations.json --output outputs/debug-all
```

两者都调用生产 run_pipeline。完整图包括输入准备、首次分析、卡片审查反馈、汇总、报告审查与保存；不会直接构造最终报告来跳过中间过程。

## 四段依次交接

以下命令各自启动一个 SAGE 环境，消费前一步的标准业务 JSON，调用对应生产子图。使用未存在的输出文件名；已存在的阶段输出不覆盖。并行调试必须使用不同输出路径，当前没有多进程原子预占机制。

```bash
sage-daily debug --stage search --input examples/events.json --date 2026-10-24 --output outputs/debug/prepared.json
sage-daily debug --stage analysis --input outputs/debug/prepared.json --date 2026-10-24 --annotations examples/annotations.json --output outputs/debug/analyzed.json
sage-daily debug --stage review --input outputs/debug/analyzed.json --date 2026-10-24 --output outputs/debug/reviewed.json
sage-daily debug --stage report --input outputs/debug/reviewed.json --date 2026-10-24 --output outputs/debug/report.json
```

search 目前表示快照输入准备，并不联网执行尚待集成的每日发现。四份输出分别是 PreparedInput、AnalyzedBatch、ReviewedBatch、ReportBatch，具体约束见[阶段契约](contracts/stages.md)。最后的 report.json 是 ReportBatch 交接文件，与完整运行输出的 StructuredReport 文件不是同一种格式。

可以只修改属于自己阶段的实现，再用已有的前段 JSON 反复运行当前段。JSON 仅包含业务数据；每次调用创建新预算，不恢复历史模型会话、已消耗 token 或实时 deadline。真实运行中累计预算仍由同一个运行上下文传递。

## 单节点

继续使用 PR #15 的离线节点入口，无需为每个节点另建一套业务实现：

```bash
python examples/operators/run_examples.py --all
python examples/operators/run_examples.py --case SearchAgentNode
python examples/operators/run_examples.py --case AnalyzeEvents
sage-daily debug --node AnalyzeEvents
```

不传输入时，节点案例调用真实 execute 方法并断言正常/关键边界；它们不替代整图反馈测试。固定案例依赖源码 checkout（普通 wheel 不包含 examples），可以从任意当前目录运行 editable 安装的入口。完整案例和对应手册见[节点示例说明](../examples/operators/README.md)。

业务节点还支持自定义标准输入，直接调用该节点的 execute：

```bash
sage-daily debug --node SelectDailyEvents --input examples/events.json --date 2026-10-24 --output outputs/debug/node-prepared.json
sage-daily debug --node AnalyzeEvents --input outputs/debug/node-prepared.json --date 2026-10-24 --annotations examples/annotations.json --output outputs/debug/node-analyzed.json
sage-daily debug --node RenderDraft --input outputs/debug/reviewed.json --date 2026-10-24 --output outputs/debug/node-rendered.json
```

三个节点的输出分别为 PreparedInput、AnalyzedBatch 和 RenderedBatch。RenderedBatch 只包含已组稿结果，尚未执行报告审查，不是最终 ReportBatch。运行时 CardMessage 节点继续使用固定案例或 review 子流程调试，不接受伪造的 JSON 运行上下文。节点模式不支持 --no-review；没有作用的参数会报错，不会静默忽略。自定义业务输入模式不依赖 examples 脚本。

## 失败与验收

| 情况 | 预期 |
| --- | --- |
| 非 synthetic 来源 | 离线阶段拒绝，不连接外部服务 |
| 采集不完整 | 拒绝进入正常分析，不能按零事件继续 |
| 日期与交接事件不一致 | 拒绝交接，不能跨日误用结果 |
| analysis 未提供 annotations | 执行前拒绝，不回退到真实模型 |
| 单事件分析失败 | 保存失败检查点和已完成卡，正常交接文件/草稿不生成 |
| review 未终结 | report 拒绝；显式关闭审查另有待核实语义 |
| 空批次 | 完整经过空卡路径，最终产生待审空日报 |
| 输出已存在 | 阶段调试拒绝覆盖；改用新文件名 |

执行 `python -m pytest` 检查错误场景、阶段串联和整图接线，再运行 `ruff check .`、`ruff format --check .`。首次分析活动预算、失败检查点和阶段身份校验均有独立回归案例；测试结果不等于真实模型质量评估。
