# 三组共用离线交接样例

按[三组交接约定 v1.0](../../docs/contracts/cross-team-handoff.md)运行[夹具](../../tests/test_cross_team_handoff.py)。归档中的 GitHub 响应、PR、模型输出和审查结论都是合成数据。样例使用真实回放、首次分析接口、写作和组稿校验，HTTP 和模型调用均用离线替身。归档的 `github` 字段是模拟协议值，日报明确标记为 `synthetic`。

在仓库根目录执行。为 `--basetemp` 选一个全新的测试输出目录，pytest 会清理该路径。

```bash
python -m pip install -e ".[dev,report]"
mkdir -p outputs
python -m pytest tests/test_cross_team_handoff.py --basetemp=outputs/issue48-fixtures
```

本次专项检查 5 项通过。主样例在 `test_candidate_to_report0/`，另外四项覆盖日期冲突、真实空集、发现不完整、论文占位及未知版本。

| 合成样例 | 交接断言 |
| --- | --- |
| vLLM #1 正常 | `plan/selection-plan.json` → `collection/manifest.json` → `prepared-input.json` → `cards.jsonl` / `writing-audit.json` → `daily-report/report.json`。以同一 PR 主键、subject ID 和 Card ID 串接，结果引用可回溯到输入证据。 |
| vLLM #2 不确定，分类未确认 | `uncertain` 仍在选中集合并产出 Card。`report_section.status=proposed`，报告归为 `pending`。 |
| vLLM #3 首次分析失败 | `failed-analysis/analysis.json` 保留安全错误类型及已完成初始卡。失败行和成功 Card 分别交付；该 PR 无成功 Card，在报告中为 `pending`。 |
| vLLM #4 写作失败 | 有初始 Card 和审查状态，但初始材料截断，写作回执为 `failed`，报告保留待核查。 |
| vLLM #5 文档变更 | 主干合成筛选器选择排除。带原 plan 时报告为 `excluded`，仅归档回放时理由缺失，留待核查。该用例记录现行兼容行为。 |
| vLLM #6 详情失败 | 发现完整而详情未取到，归档为 `partial`，无分析输入，主干合并清单留下待核查行。 |
| 日期冲突 | 搜索索引与详情给出同一天内的不同合并时间。主干拒绝组稿投影。 |
| 真实空结果 | 合并查询完成、候选为零，无模型调用。报告 manifest 的候选计数均为零。 |
| 发现不完整 | 同为零行，但搜索未完成，首次分析拒绝消费。 |
| 论文占位 | 复用[日报待核查合成输入](../daily-report/pending-input.json)，身份为 `paper:<identifier>`，无工程图位置。 |
| 错配或缺失 | 拒绝未知日报输入版本、缺少已选 Card 的写作凭据、与清单哈希不匹配的 Card 文件。 |

采集组核对归档与 plan，Agent 组核对 `prepared-input.json`、失败 checkpoint、Card 和写作回执，网站组核对 `daily-report/report.json`、`candidate-outcomes.json` 和子 manifest。主样例的候选计数为 6 项（1 收录、4 待核查、1 排除）。日报产物包括 Word、Markdown 与定位图。示例产物可用于受控预览，原始归档和诊断保留在服务侧。

回执增量留在 #58 / #60，主干样例覆盖当前字段。另有主干 [筛选模型故障用例](../../tests/test_daily_search_plan.py)验证模型失败后候选保留。可同时运行现有回归：

```bash
python -m pytest tests/test_daily_search_plan.py tests/test_production_daily_report.py
python examples/operators/run_examples.py --all
```

## 接口与示例同步核对

| 检查项 | 路径 | 核对结果 |
| --- | --- | --- |
| 算子说明页与接口 | `docs/operators/input/search-events.md`、`docs/operators/analysis/analyze-events.md`、`docs/operators/report/write-report-cards.md`、`docs/operators/report/save-run.md` | 已核对无变化。此次代码改动在独立组稿展示适配器，输入兼容 PR subject 和历史事件，算子契约一致。 |
| 案例、CASES 和运行结果 | `examples/operators/run_examples.py`、`tests/test_cross_team_handoff.py` | 新增跨组专项夹具，既有算子案例与 CASES 无变化，`--all` 通过。 |
| 公共结构、fixture 和 Schema | `docs/contracts/cross-team-handoff.md`、`docs/contracts/daily-report.md`、`examples/daily-report/pending-input.json` | 新增字段映射与状态矩阵，展示契约补身份来源，原 Schema 与冻结样例沿用。 |
| 索引、计数及算子图 | `docs/contracts/README.md`、`docs/README.md`、`README.md`、`docs/operators/README.md`、`docs/architecture.md` | 文档索引更新。算子数、图和接线核对无变化。 |
| 提供方和接收方 | `docs/contracts/cross-team-handoff.md`、`docs/contributing/ownership.md` | #48 评审沿用 #41 分组，签收责任和个人节点登记见待确认表。既有职责表的修订由 #40 草案承载。 |
