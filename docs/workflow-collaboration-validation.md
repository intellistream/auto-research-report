# 工作流协作重构验证记录

日期：2026-10-29。基线：main ce7209f。本次保留原有16个执行节点、17条连接，将实际实现按职责拆分，并引入阶段契约、活动预算和离线调试。

本页前半部分保留首次拆分验证；最新目录迁移及 main 合并后的结果见末尾“长期协作目录迁移”。历史方案中的 `workflows/` 已由 `orchestration/` 与 `devtools/` 接替。

## 执行环境与结果

Windows、Python 3.13.5、isage 0.3.2.4、项目锁定的开发依赖；独立测试环境，不使用个人模型凭据。

| 验证 | 结果 |
| --- | --- |
| 基线全量 pytest | 1138 passed |
| 修改后全量 pytest | 1157 passed，2条原有Pydantic序列化警告，17.86秒 |
| ruff check . | All checks passed |
| ruff format --check . | 102 files already formatted |
| git diff --check | 通过 |
| 原有18个算子离线案例 | 全部通过 |
| demo、debug --stage all | 均执行真实SAGE反馈图并保存草稿 |
| search → analysis → review → report 分段CLI | JSON交接串联通过 |
| SelectDailyEvents、AnalyzeEvents、RenderDraft 自定义JSON节点CLI | 直接执行真实节点并输出对应模型，通过 |
| 本地Markdown链接目标 | 全部存在 |

原有两条警告来自 test_eval 对数值重排的序列化测试；没有新增测试失败。离线演示使用合成材料，不是模型质量验证或性能测量。

## 新增回归覆盖

- 活动预算排除其他卡的等待，跨节点保留token和工具计数；三张卡各45秒时单卡均只记45秒。
- 首次分析错误保留其他事件的成功结果，保存安全失败清单，无正常报告或成功manifest。
- 失败产物使用独立.failed目录，不覆盖父目录既有manifest，重试拒绝覆盖。
- 阶段契约拒绝不完整输入、重复身份、错配卡片、未终结报告输入及未完整记账的失败结果。
- 审查入口在状态修改前验证带快照的输入；不合法输入不会进入后续审查。
- 四个子流程真实构图串联，包括空批次；来源/日期错误被拒绝。
- 来源与分析依赖注入使用生产builder；原有反馈边精确接线测试继续通过。
- 自定义节点输入、固定节点样例、未支持参数拒绝；不把运行时CardMessage伪装为JSON协议。

## 审查与边界

独立规格审查提出报告入口校验、节点参数忽略、审查入口校验三项，均已修复并加入回归；复审通过。

没有修改采集实现、schemas或scripts，没有做examples去重；仅同步既有节点案例的异常预期。新的Search每日发现、多来源材料映射、服务部署、并行度提升、整批deadline和生产断点恢复不属于本次交付。

独立代码质量审查通过；审查者另行运行19项阶段测试通过。调试输出的存在性检查用于顺序运行，不构成多进程的原子路径预占；并行调试应使用不同输出路径。

## 长期协作目录迁移

2026-10-29，在 `d31f30d` 的团队职责登记基础上合入 main `eed7730`，保留 PR #18 的完整手册同步规范，解决两处文档索引冲突。目录设计与迁移映射见[项目结构](contributing/project-layout.md)。本轮为主线程实施与自查，上述独立审查记录属于首次拆分。

先验收合并后的基线：1157 passed、2 条原有警告。随后将实际构图迁至 `orchestration/`，调试/导出迁至 `devtools/`；旧协议实现分别归入 `contracts/`、`retrieval/tasks.py`、`review/decision.py`。`workflow/` 保留显式兼容导出；生产调用和示例切换到规范路径。CLI 名称、业务字段、图连接与预算/失败行为不变。

| 验证 | 本轮实际结果 |
| --- | --- |
| `python -m pytest` | 1164 passed，2 条原有 Pydantic 序列化警告，18.89 秒 |
| `ruff check .`、`ruff format --check .` | 通过；109 个 Python 文件格式符合要求 |
| `git diff --check` | 通过 |
| `python examples/operators/run_examples.py --all` | 全部 18 个命名案例通过；使用规范导入 |
| `sage-daily demo`、`debug --stage all` | 合成输入下执行生产图并生成结果，通过 |
| `debug --stage search/analysis/review/report` 串联 | 四个独立 CLI 进程的 JSON 交接通过；报告保留 3 张卡片 |
| `debug --node AnalyzeEvents` | 固定离线节点案例通过 |
| `export-workflow-contracts` | 47 个导出 JSON 与仓库 `examples/workflow/` 中对应文件逐个解析比较，一致 |
| wheel 构建与源码树外检查 | 包含规范模块、兼容模块和提示词；不包含旧 `workflows/`；旧/新模型对象身份一致，导出工具及 CLI help 可运行 |
| 当前文档相对链接 | README、CONTRIBUTING、docs（不含历史 superpowers 资料）、算子示例说明及兼容目录说明，目标均存在 |

wheel 在临时源码副本中用 `pip wheel --no-deps --no-build-isolation --no-index` 构建并解包验证。首次构建发现独立验证环境缺少 setuptools，安装项目已声明的 setuptools/wheel 后重试通过；没有修改项目依赖。新测试检查生产层依赖方向、五个旧协议模块的对象身份和只导出约束，以及日报/卡片图旧入口。CI 新增全部离线算子示例执行，架构测试随现有 pytest 执行。

## 本轮接口文档与示例同步清单

| 检查项 | 实际文件 | 结论与依据 |
| --- | --- | --- |
| 输入与分析算子页 | docs/operators/input/snapshot-source.md、select-daily-events.md；docs/operators/analysis/analyze-events.md、explode-cards.md | 已更新当前构图链接；接口、字段和行为已核对无变化，对应 4 个案例通过 |
| 环路算子页 | docs/operators/card-review/rework-cards.md、merge-rework.md、review-agent-node.md、search-agent-node.md、research-agent-node.md、terminal-cards.md | 已更新构图链接；节点名称、反馈边、输入输出、错误行为已核对无变化，对应 6 个案例通过 |
| 报告算子页 | docs/operators/report/collect-cards.md、render-draft.md、report-review-loop.md、save-run.md | 已更新构图链接；保存和审查语义已核对无变化，对应 4 个案例通过 |
| 采集算子页 | docs/operators/collection/source-retrieval.md、persist-collection-checkpoint.md、collection-receipt.md、require-complete.md | 已核对无变化；仅检查点模型规范导入位置调整、类型对象不变，对应 4 个案例通过 |
| 案例及 CASES | examples/operators/run_examples.py、examples/operators/README.md | 已更新规范导入与说明；18 个 CASES 名称、输入、断言及输出摘要不变，全部执行通过 |
| 公共结构与协议 | docs/contracts/README.md、collection.md；docs/operator-contracts.md | 已更新规范模型路径与接入状态说明；stages.md、daily-batch.md、card-message.md、evidence-and-review.md、report-and-artifacts.md 已核对数据结构无变化 |
| JSON/Schema 与 fixture | examples/events.json、annotations.json、review/correct.json、examples/workflow/、schemas/workflow/ | 已核对无变化；沿用原始模型字段和样例，47 个重新导出 JSON 与现有协议样例一致 |
| 导航、数量、图和主责 | README.md、CONTRIBUTING.md、docs/README.md、docs/architecture.md、docs/operators/README.md、docs/contributing/ownership.md、workflows.md、project-layout.md | 已更新目录、规范路径和职责；18 个类、16 个执行实例、17 条连接不变，Mermaid/SVG 无布局变更需求；全链与原有反馈接线测试通过 |
| 开发工具与自动验证 | docs/offline-debugging.md、docs/operators/maintenance.md、.github/workflows/ci.yml、tests/test_architecture_boundaries.py | 已更新调试入口、CI 示例执行说明及依赖/兼容回归；既有 CLI 命令验证通过 |

未实现 SearchEvents 网络取材、论文主链、相关工作 join 或两层分类。上述结果验证结构迁移和既有行为兼容，不代表真实模型内容质量验收；跨平台结果以对应提交的 CI 为准。

### CI 发现的测试隔离问题

提交 `7c40e5d` 的 Ubuntu/Python 3.13 CI 在既有正则查询测试中失败：`tests/test_evidence_github.py` 的离线 fixture 修改全局 `time.sleep`，导致标准库 `subprocess` 等待子进程时触发禁止 HTTP 的断言。该提交的 Ubuntu/Python 3.11 通过。修正为只替换 `lookup.github` 模块的时钟命名空间，继续禁止真实 HTTP 和非预期重试等待；标准库时钟不再受影响。

新增回归验证标准库可正常等待、GitHub 查询仍阻止非预期等待。修正后本地 `python -m pytest tests/test_evidence_github.py` 为 72 passed；ruff 检查和格式检查通过。测试总数增加为 1165，最终完整跨平台结果见 PR 最新提交 CI；生产查询代码和算子接口没有改动。
