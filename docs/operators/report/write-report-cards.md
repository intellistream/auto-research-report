# WriteReportCards 正文写作与审查

实现位于 [operators/report/write_content.py](../../../src/sage_vllm_daily/operators/report/write_content.py)。本页在 2026-11-06 对照源码及离线案例核对。主责和交接方见[负责人表](../../contributing/ownership.md)。

## 图中位置与职责

开启 `run/demo --daily-report` 后，`CollectCards → WriteReportCards → RenderDraft`。此节点为 SAGE MapFunction，逐卡生成绑定来源的正文及可审计凭据。默认快照图对应未开启日报的路径。Word 由 SaveRun 之后的日报组装器导出。

## 接口与初始化

`WriteReportCards(config=None, resources=None, client=None, limits=None)` 接受模型配置、图资源注册器、可注入的写作客户端及 `WritingLimits`。默认每卡 40000 tokens、300 秒、32000 来源字符及最多 10 次模型调用。生产 CLI 通过 `--daily-report` 启用，Python 入口可注入 `writing_client` 和 `writing_limits`。

## 输入与输出

`execute(batch)` 读取 `cards`、可选的既有 `writing_audit` 和运行追踪。已通过上游审查且相关的 EvidenceCard 进入受约束写作。写作依次抽取来源信息、生成引言、验证关键事实和来源覆盖，局部拒绝时最多修复一次。成功卡附带 `report_content`，原审查状态保留。结果按输入顺序写回 `batch["cards"]`，每卡一条 `writing_audit`，状态为 `written`、`reused`、`skipped` 或 `failed`。空批次也附空审计列表。字段定义及 JSON 示例见[交接契约](../../contracts/agent-report-handoff.md)。

## 失败与副作用

未放行的卡跳过写作。证据截断、预算耗尽、协议错误或审查拒绝时记录失败类型，失败正文不进入 Card。该节点可调用模型，直接写入运行批次，审计文件由 SaveRun 持久化。通过 `close()` 释放自身创建的客户端，注入的客户端由调用方管理。

## 离线示例

从仓库根目录执行以下命令。案例复用 `examples/events.json` 和 `examples/annotations.json`，使用合成 PR 及正文，覆盖空批次、未放行卡和缺少模型配置。调用和断言见[完整脚本](../../../examples/operators/run_examples.py)中的 `write_report_cards`。已通过正文和凭据的交接见 [生产回归测试](../../../tests/test_production_daily_report.py)。

```bash
python examples/operators/run_examples.py --case WriteReportCards
```

```json
{
  "WriteReportCards": {
    "empty": [],
    "ineligible": "skipped",
    "missing_config": "missing_writer_config"
  }
}
```


## 2026-11-06 分类与展示交接核对

当前日报使用 inference-v2 一级分类、输入0.2与报告0.4。输出返回/状态更新与结束后回收/缓存保留由上游按主要职责单选，证据不足保留待确认；旧 inference-v1 先经 SectionClassifier.verify 重新提议和核查，previous_assignment 保留历史。原 Card 正文、证据与审查结果保持原交接语义。最终展示标题在独立投影中统一补齐，标题专用生成不重写正文；失败保留原题并显式记录。SaveRun 后的正常组稿与独立入口共用唯一图位置规则，论文和待处理不填执行图。详见[当前日报契约](../../contracts/daily-report.md)及[本轮维护清单](../../daily-display-v2-maintenance.md)。
