# SaveRun：保存报告、证据卡与运行记录

当前实现：[operators/report/save.py](../../../src/sage_vllm_daily/operators/report/save.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：汇总与报告输出。SAGE类型：SinkFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-12-04；历史源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/pipeline.py#L159)。本文说明当前实现；示例使用合成输入和离线代理。

## 图中位置

以下位置与中文标签对应 [README 当前算子图](../../../README.md#当前算子图)。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `SaveRun` | 保存待审草稿 | `ReportReviewLoopOperator` | 草稿与审计文件 |

## 职责与流程位置

ReportReviewLoopOperator → SaveRun → 文件。先创建destination同名加.pending的临时目录，写完events/cards/report/review/trace/manifest后rename为最终目录。run_pipeline在SAGE执行结束后还会检查最终manifest存在。

## 接口与初始化

```python
def __init__(self, destination: Path, metadata: dict):
    ...

def execute(self, batch):
    # A unique staging directory prevents a failed run from looking complete.
    ...
```

| 参数 | 类型/默认 | 用途 |
| --- | --- | --- |
| destination | Path；必填 | 本次运行的最终目录 |
| metadata | dict；必填 | run_pipeline构造的运行身份、来源摘要、配置和版本 |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| batch.snapshot / events / cards | 原快照与处理后的事件、卡片 |
| batch.report / report_structured | Markdown和结构报告 |
| batch.report_review* | 报告审查状态、问题、原因与逐轮记录 |
| batch.review_log / trace | 卡片日志与追踪；有空默认 |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| Python返回值 | None，Sink不向下游输出业务消息 |
| 目录产物 | 无终态复用时为 13 个基础文件，包括快照、搜索摘要、分析失败、逐项分析回执及写作凭据。manifest.review_status 固定为 needs_review |
| 终态复用附加产物 | `initial-terminal-reuse.json` 与 `analysis-checkpoint-parent/`；manifest.initial_terminal_reuse 绑定 proof SHA、schema 和复用数量，详见[运行产物](../../contracts/report-and-artifacts.md) |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

落盘前先校验 ReportBatch。路径冲突、序列化或磁盘错误可能留下 `.pending` 暂存目录。首次分析阶段可留存独立检查点，SaveRun 将本批失败写入 `analysis-failures.json`，并把每项 succeeded/failed/reused、输入/策略摘要及 token/tool/active seconds 写入 `analysis-receipts.json`。manifest 的 `analysis_accounting` 分别记录输入、成功、复用、失败和未追踪数量；`complete` 只有在回执恰好覆盖全部分析输入时为 true。旧产物没有回执时以 `untracked` 明示，不能作为分析完成。分析或写作有失败时 manifest 记录 `partial_draft`。

2026-12-04 核对：收到内部 `terminal_reuse` 时，再验父档未变且复用卡/日志与原对象精确相同，随后将其原 JSONL 行字节写入新档（包括原换行），不重新序列化这些行。父 INITIAL、终态、逐轮记录、trace、回执、失败和 inventory 原字节复制到 `analysis-checkpoint-parent/`，历史失败和 prior/attempt/cumulative 用量进入独立 proof；本次 `reused` 零新增分析用量不代表历史用量为零。父档改变、复用卡/日志改变均拒绝完成保存。原父目录和旧回执不修改。

封存文件的边界检查先规范化父目录和目标路径，因此 Windows 的同目录 8.3 临时路径别名可正常使用；绝对文件名、`..`、反斜杠及指向父目录外的链接仍拒绝。正常与逃逸反例见 `tests/test_initial_terminal_reuse.py`；完整封存仍由上述 `InitialTerminalReuse` 示例执行。

## 状态与副作用

磁盘写入和目录改名；不发布、不发送、不记录人工批准。输出清单见report-and-artifacts公共说明。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case SaveRun
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def save_run():
    batch = RenderDraft(DAY, synthetic=True).execute(empty_report_batch())
    batch = ReportReviewLoopOperator(guard()).execute(batch)
    with TemporaryDirectory(prefix="operator-example-") as directory:
        destination = Path(directory) / "run"
        assert SaveRun(destination, {"run_id": "example"}).execute(batch) is None
        manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["review_status"] == "needs_review"
        files = sorted(p.name for p in destination.iterdir())
        assert len(files) == 13
        assert {"analysis-failures.json", "analysis-receipts.json", "writing-audit.json", "search.json", "snapshot.json"} <= set(
            files
        )
        destination.with_name(destination.name + ".pending").mkdir()
        error = expect_error(FileExistsError, lambda: SaveRun(destination, {}).execute(batch))
        return {
            "files": files,
            "review_status": manifest["review_status"],
            "existing_staging": error,
        }
```

本次离线执行的输出摘要：

```json
{
  "files": [
    "analysis-failures.json",
    "analysis-receipts.json",
    "cards.jsonl",
    "events.jsonl",
    "manifest.json",
    "report.json",
    "report.md",
    "report_review_log.jsonl",
    "review_log.jsonl",
    "search.json",
    "snapshot.json",
    "trace.jsonl",
    "writing-audit.json"
  ],
  "review_status": "needs_review",
  "existing_staging": "FileExistsError"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

附加产物的完整合成案例：`python examples/operators/run_examples.py --case InitialTerminalReuse`。2026-12-04 实际执行证明 2 张旧卡原行字节一致、只分析/审查第 3 张卡、累计 12 tokens（含原失败 3 tokens），并用 `validated_initial_receipts` 重验封存血缘；错误来源和父档漂移均拒绝。无复用的 `SaveRun` 案例仍为原 13 文件。

## 验证依据与维护

相关既有测试：[tests/test_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_pipeline.py), [tests/test_report_loop.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_report_loop.py), [tests/test_review_loop.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_review_loop.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。


## 2026-11-06 分类与展示交接核对

当前日报使用 inference-v2 一级分类、输入0.2与报告0.4。输出返回/状态更新与结束后回收/缓存保留由上游按主要职责单选，证据不足保留待确认；开发阶段仅接受新版分类、输入和报告，不保留旧分类读取或升级路径。原 Card 正文、证据与审查结果保持原交接语义。最终展示标题在独立投影中统一补齐，标题专用生成不重写正文；失败保留原题并显式记录。SaveRun 后的正常组稿与独立入口共用唯一图位置规则，待审核工程条目同样填入唯一位置，论文不填执行图。详见[当前日报契约](../../contracts/daily-report.md)及[本轮维护清单](../../daily-display-v2-maintenance.md)。


## 2026-12-18 成功组稿收尾核对

`SaveRun` 本身仍产生上述 13 个基础文件及适用的恢复附件，输入、返回值和 `SaveRun` CASES 均未改。
完整 `run --daily-report` 在本节点结束后调用组稿，成功返回时另由顶层编排写入
`daily-report-result.json`，四项结果不再追加到已封存的父 `manifest.json`。
这份索引不计入本节点 13 文件示例，也不是新 Sink 或发布批准；
失败收尾仍走顶层原异常分支，旧档不自动兼容。
[固定路径、双摘要、最小合成示例及边界](../../contracts/report-and-artifacts.md#daily-report-result)。
