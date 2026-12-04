# PaperHighValueScreen：论文高价值取材与独立发表选择

## 基本信息与图中位置

| 项目 | 内容 |
| --- | --- |
| 分类与基类 | 输入与筛选；SAGE `MapFunction` |
| 生产图实例 | `PaperValue`，上游 `SearchEvents`，新日报下游 `AnalyzeEvents` |
| 恢复入口 | `assemble-report --paper-screen-only`，已有版本化 Card → 同一算子 → 独立选择记录；审核选稿后显式续跑组稿 |
| 源码 | `operators/search/paper_high_value.py`、`orchestration/paper_screening.py` |
| 契约 | [论文选择记录](../../contracts/paper-screening.md)，`contracts/paper_screening.py` |
| 核对日期 | 2026-12-04；对应本次功能分支的实际实现与测试 |
| 责任交接 | 搜索与取材阶段提供，首次分析和组稿阶段接收，见[负责人表](../../contributing/ownership.md) |

## 职责与判断依据

按实质影响、证据支持和独立增量判断论文是否进入发表集合。需要说明具体的推理计算、缓存、通信、调度或部署对象，改变了什么工作，以及规模和取舍。同版本方法、实现和实验材料支撑判断；相关性、宣传性摘要或单独一个加速数字不能证明价值。

微基准、理论、仿真和质量—成本权衡按自身证据成熟度记录，不机械要求端到端跑分。模型范围沿用原取材范围，不限定为 LLM，不设置保留数量配额。论文自身贡献与它复用的既有方法分开归因。

## 接口与配置

```python
PaperHighValueScreen(
    config, *, day, collection_path, output_dir,
    state_dir=None, history_path=None, evidence_packet=None,
    source_supplement_reader=None, title_normalizer=None,
)
execute(batch)
```

`day` 是固定报告日；`collection_path` 指向完整版本化归档；`output_dir` 是本轮独立筛选目录；`state_dir` 提供同日持久缓存和新增筛选用量。可选历史和补充证据都参与指纹绑定。模型配置沿用正式 Flash 角色，原 Kimi 日限额、优先条目和概览缓存继续由原机制管理。

构图层注入原同版本补充来源读取器和标题比较函数，沿用 `orchestration → operators` 的依赖方向。缺少依赖时遇到相应取材需求显式拒绝或待核，不能跳过原来源或标题检查。

## 输入与输出

常规输入为完整 `PreparedInput`，论文单元是真实 `PaperSubject`。算子按保留集合同步过滤 `subjects`、`events` 和对应附件、缺口、遗漏记录；原 Snapshot 和 PR 对象及其 screening 回执保留。论文首次分析附件继续只含归档摘要，方法和实验材料走独立筛选证据。

已有日报恢复使用真实 Card 和已封存 reader 检查点；`screen_cards()` 建立真实 SAGE 筛选子阶段，使用同一算子和判定实现，跳过采集、INITIAL 和来源重审。它返回 `output_dir/selection.json` 的路径。

选择记录覆盖全部候选且互斥，逐篇包含保留、排除或待核、三维判断、中文理由、机制与边界、直接原文引用和位置、源版本及 SHA、策略和模型指纹、真实用量及复用来源。`_paper_screen_selection` 运行消息字段只携带选择文件路径与 SHA，不进入原 PR screening 字段。

保留与排除属于发表取材决定。原相关性、来源审核、Card 和旧 reader 回执保持原义。组稿只对入选集合做 active 投影，选择记录绑定完整父档；被排除论文的稿件仍可从不可变父档追溯。

## 异常、状态与副作用

未知或重复身份、版本或来源漂移、缺少决定、引用失配、策略或历史指纹不符均拒绝复用。证据不足及模型失败显式进入待核，保留真实成本和失败记录。存在待核时不进入正式组稿；变更一篇输入只失效对应缓存。

筛选写独立审计、缓存及费用，必要证据读取绑定同版本材料。恢复不覆盖旧档。`--paper-screen-only` 封存选择后停在调度器的 `review_blocked`，待主会话交付逐篇清单后，显式用 `--paper-selection-checkpoint` 继续；选择完成不等于日报成稿或上线。

## 示例与验证

完整合成输入与固定模型替身由 `tests/test_paper_high_value_screen.py` 及相关筛选测试提供，覆盖真实 SAGE 接线、混合 PR/论文、引用和版本绑定、保留/排除/待核、缓存与成本、模型失败。公共案例函数为 `examples/operators/run_examples.py::paper_high_value_screen`，登记为 `PaperHighValueScreen`，可执行 `python examples/operators/run_examples.py --case PaperHighValueScreen`。CLI 的独立停点见 `tests/test_paper_screening_cli.py`，发表投影和调度恢复测试另覆盖全排论文、选中未审核论文、选择篡改及入选数量一致性。

所有离线案例使用固定替身，不代表真实模型筛选质量。正式 D3 的逐篇决定必须来自实际部署算子及绑定材料，不能用 fixture、代码测试或旧来源通过回执代替。

提交前执行完整 pytest、Ruff、格式检查及全部算子案例，记录实际结果后再合并部署。维护清单见[规范](../maintenance.md)。
