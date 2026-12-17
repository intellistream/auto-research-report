# 报告对象与运行产物

首次分析恢复的概览复用仍使用原 `KimiOverviewCheckpoint`：随机运行目录由原日报组稿函数在报告模型调用前晚绑定一次，必须处于原计划输出根的同日报告目录。源哈希、标题、问题、做法和方法引文不匹配就拒绝复用；不以另一份概览或人工文字替代，模型角色、每日计数及 fresh Flash 复核保持。

原 reader 检查点准备工具可接受仅含 `retry_placement_sha256` 的明确位置复核请求。它绑定当前合法同源 placement 的 canonical JSON SHA，仅在新检查点移除匹配位置；正文、正文审核及其余位置不变。新位置仍须原生确认，原缓存与回执留在父档。参数与拒绝条件见[正式部署入口](../../deploy/daily-report/README.md)。

RenderDraft生成StructuredReport与Markdown；ReportReviewLoopOperator更新报告和审查字段。默认栏目为highlights、ascend、upstream、publications、pending。报告重组只投影证据卡，不能把待核实内容升级成确定结论。

SaveRun落盘：

| 文件 | 内容 |
| --- | --- |
| events.jsonl | 目标日筛选后的RawEvent |
| cards.jsonl | 包含审查状态和证据的处理结果卡 |
| report.md | Markdown草稿 |
| report.json | StructuredReport的JSON表达 |
| review_log.jsonl | 卡片各轮记录，按卡顺序汇总 |
| report_review_log.jsonl | 报告各轮审查与修订记录 |
| trace.jsonl | 脱敏调用/节点追踪 |
| manifest.json | 身份、来源摘要、配置、统计、审查与审核状态 |
| initial-terminal-reuse.json（条件生成） | schema=`initial-terminal-reuse/1`；父文件 SHA、复用行 SHA、本次 cards/log/receipts SHA、历史失败及 prior/attempt/cumulative 用量 |
| analysis-checkpoint-parent/（条件生成） | 联合恢复时复制的原父档与 `initial/analysis.json` 原字节；递归父链也保留，不改原目录 |

2026-12-04 核对：后两项只在验证过的 INITIAL/终态联合恢复中生成。manifest.initial_terminal_reuse 记录 proof_file/proof_sha256/reused_cards；复用卡及 review_log 行保留原字节，不重新写成新审核。新 `reused` 回执只表示本轮零新增分析消耗，历史成功/失败用量仍由 proof 累计，旧 escalated 仍未通过。完整约束及重验 API 见[阶段恢复契约](stages.md#已封存终态与首次分析检查点的联合恢复)，实际合成示例见 `InitialTerminalReuse`。

先写destination.pending，成功后rename为destination。pending可能是失败残留，不能消费为完成结果。manifest.status=draft_ready、review_status=needs_review；report_review单独表示auto_passed/escalated。自动放行不等于人工批准，也不触发发布。

首次分析异常在正常报告目录之外保存 `.failed/analysis.json`、`analysis.trace.jsonl` 和失败清单，保留成功卡片与安全错误类型，不生成正常草稿。失败状态不是 draft_ready。保存节点当前实现位于 [operators/report/save.py](../../src/sage_vllm_daily/operators/report/save.py)，落盘前校验 ReportBatch；详见[阶段契约](stages.md)。

report_review_issues是ReviewIssue的JSON列表，report_review_reason是升级原因或None，report_review_log是逐轮记录。来源文件和证据的身份可追溯，不应在文档复制真实运行日志、密钥或认证头。

### ReportEntry

定义：[ReportEntry(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/reporting.py#L73)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
card_id: str
title: str
source_url: str
status: str
facts: dict[str, str] = Field(default_factory=dict)
quotes: list[str] = Field(default_factory=list)
unresolved: list[str] = Field(default_factory=list)
ranking_reason: str | None = None
```

### ReportSection

定义：[ReportSection(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/reporting.py#L84)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
key: SectionKey
title: str
entries: list[ReportEntry] = Field(default_factory=list)
```

### StructuredReport

定义：[StructuredReport(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/reporting.py#L90)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
day: date
synthetic: bool
collection_complete: bool | None
collection_notes: list[str] = Field(default_factory=list)
notice: str
total_cards: int
relevant_cards: int
sections: list[ReportSection]
```

## 独立十一章日报产物

当前交付使用输入0.2、报告0.4及冻结响应0.3，具体见[日报展示契约](daily-report.md)和[运行清单](../daily-report-assembly.md)，不复用旧报告审查状态表示语义放行。原ReportBatch/StructuredReport契约不变。

<a id="daily-report-result"></a>

## 成功组稿后的结果索引

核对日期：2026-12-18；实现基线为 PR #161 的 `fa36eef`。实际写入点为
[`_record_daily_report_result`](../../src/sage_vllm_daily/orchestration/daily.py)，不是新 SAGE 算子。

启用 `daily_report=True` 的 `run_pipeline`（包括 CLI `run/demo --daily-report`）在 SaveRun、十一章组稿及适用的选稿复核均成功返回后，
把结果另存为运行目录下的 `daily-report-result.json`，不再为了登记成功结果改写父 `manifest.json`。
`daily_report_path`、`daily_report_status`、`daily_report_delivery_result`、`publication_ready`
这四项原父级收尾字段迁到结果索引；SaveRun 的阶段交接及子日报清单契约不变。
独立 `assemble-report` 只调用组稿入口，不写这份父级结果索引。

```text
<run-dir>/
  manifest.json                # SaveRun 的分析/审查父清单
  daily-report-result.json     # 成功收尾的结果索引
  daily-report/
    manifest.json              # 十一章日报子清单及原发布检查依据
```

| 字段 | 实际写入语义 |
| --- | --- |
| `schema_version` | 固定为 `daily-report-result/1` |
| `parent_manifest` | `path` 固定为 `manifest.json`；`sha256` 是该父文件完整原始字节的 SHA-256 |
| `report_manifest` | `path` 固定为 `daily-report/manifest.json`；`sha256` 是该子文件完整原始字节的 SHA-256 |
| `daily_report_path` | 固定为 `daily-report` |
| `daily_report_status` | 来自被计算摘要的同一份子清单 `status` |
| `daily_report_delivery_result` | 原样保存子清单 `delivery_result`；该字段缺失时为 JSON `null` |
| `publication_ready` | 写入 JSON `false`，不授予机器发布权 |

两个路径都相对于结果索引所在的运行目录，不能按调用者当前工作目录解释。
摘要针对读取时的原始字节，不是重新排序或序列化 JSON 后的摘要。
父、子清单均不反向绑定该索引，因此不产生循环摘要；这只保证成功流程不再回写父文件，不提供文件系统写保护。

### 最小合成结果索引与只读核对

以下是结果索引的完整 JSON 示例。两个输入分别是带末尾换行的
`b'{"synthetic":true}\n'` 和
`b'{"status":"internal_partial","delivery_result":{"state":"partial_draft"}}\n'`。
它们只是此示例的父/子清单**局部合成片段**，不是完整日报清单，不能独立作为日报输入或生产档案。
示例的两个摘要由这两段精确字节计算，不来自真实生成或模型回复。

```json
{
  "schema_version": "daily-report-result/1",
  "parent_manifest": {
    "path": "manifest.json",
    "sha256": "cb8daed7b30399a1c3c8b83b3b7bee4b774a30fc389afc1d375e4c23a3cc4ae8"
  },
  "report_manifest": {
    "path": "daily-report/manifest.json",
    "sha256": "8cf5d4cc46505086bdca3302daced03cf8351a71c159a5c1e79af717ab99b3c0"
  },
  "daily_report_path": "daily-report",
  "daily_report_status": "internal_partial",
  "daily_report_delivery_result": {
    "state": "partial_draft"
  },
  "publication_ready": false
}
```

下面脚本只读运行目录并核对索引对应的文件和结果字段。可保存到临时文件 `check-result-index.py`，
执行 `python check-result-index.py <run-dir>`；它不是新增 CLI 或发布验收工具。

```python
import hashlib
import json
import sys
from pathlib import Path

run = Path(sys.argv[1])
result = json.loads((run / "daily-report-result.json").read_bytes())
assert result["schema_version"] == "daily-report-result/1"
raw_by_key = {}
for key, relative in (
    ("parent_manifest", "manifest.json"),
    ("report_manifest", "daily-report/manifest.json"),
):
    reference = result[key]
    assert reference["path"] == relative
    raw = (run / relative).read_bytes()
    assert reference["sha256"] == hashlib.sha256(raw).hexdigest()
    raw_by_key[key] = raw

child = json.loads(raw_by_key["report_manifest"])
assert result["daily_report_path"] == "daily-report"
assert result["daily_report_status"] == child["status"]
assert result["daily_report_delivery_result"] == child.get("delivery_result")
assert result["publication_ready"] is False
print("result-index fields match; publication not assessed")
```

本检查通过也只说明当前三份文件的索引字段相符，不能独立证明来源可信或写入前没有被调换。
官方调度与覆盖检查仍读取子清单，重验原来源、论文失败覆盖证明、选择与覆盖门槛。
索引存在、子状态看似成功或双摘要匹配都不能替代这些门禁及人工审核；
`internal_partial` 和低于默认 85% 的正文覆盖仍不得公开导入。

### 失败与旧档边界

适用的选稿复核、子清单读取或索引写入失败时，原异常分支仍尝试把父 `status`
置为 `daily_report_failed`、登记 `daily_report_error_type` 并重抛异常；
索引不保证存在，先前绑定也可能因此失效，不能将失败产物当作成功输出。
索引由现有同目录临时文件替换方式写入，但这不把异常路径变为可发布路径。

本修复只约束新运行成功收尾。旧档不会自动补索引或恢复原摘要，既有失配继续拒绝。
不能删父字段、替换原摘要或忽略校验来迁移；正式迁移和完整来源/选择重放须另行核实。
详见[组稿输出与失败边界](../daily-report-assembly.md#输出失败与检查边界)。
