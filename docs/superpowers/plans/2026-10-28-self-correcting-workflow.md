# 自纠错研究流水线实施计划

> 执行方式：按任务逐项实现与验证；本会话已获用户授权开始实施，无需再次逐段确认。沿用 writing-plans 的任务拆分方法。

**Goal:** 建立有来源证据、可回放、有界纠错、经评测更新的 SAGE 研究日报系统。

**Architecture:** 统一业务流水线使用采集、研究任务、分析版本、核验结果、补查请求五类核心契约。一次任务的纠错由确定性控制器管理；跨运行的策略更新经过固定材料回放和独立验收集。原始材料与各轮结果保存为不可变版本。

**Tech Stack:** Python 3.11–3.13、Pydantic 2、httpx、isage 0.3.2.4、pytest。

## 项目阶段与验收

| 阶段 | 交付 | 依赖 | 验收与完成边界 |
|---|---|---|---|
| P0 契约与运行基础 | 全部算子 I/O 模板、JSON Schema、示例、版本规范 | 无 | 示例全部通过校验；错误引用、时间与状态被拒绝 |
| P1 真实采集 | GitHub 适配器、SAGE 采集入口、归档、离线重放 | P0 | 分页/截断/限流/预算测试；两仓库真实采样可核对；历史覆盖限制可见 |
| P2 研究纠错 | 任务聚合、研究、双层核验、有界控制器、定向补查 | P0/P1 | 算子收益误写成端到端收益的案例可发现并收窄；缺实验条件可补查；无进展会停止 |
| P3 日报联调 | 统一图构建器、v2 报告、报告级检查、旧版兼容 | P2、arXiv #3 | 实时/回放/演示共用下游；局部失败可解释；人工审核状态明确 |
| P4 评测与更新 | 失败案例库、候选策略版本、回放比较、晋升/回滚 | P2/P3 | 保留集不参与调优；质量与成本同时比较；旧版本可恢复 |

P0/P1 是本次第一实施批次。P2–P4 在表中是后续交付，不能因为定义了类型就宣称已实现模型核验或自动更新。arXiv 实际检索属于 #3；公共数据类型和可注入采集器由本批次提供，完整适配器注册器后续接入。

### 本批次实际进度

- [x] P0：14 个算子的类型、JSON Schema 与可解析模板；结论绑定、版本和路由校验。
- [x] P1 基础：GitHub 搜索/分页/拆分、事件核实、归档、SAGE 采集前缀、CLI 与规范化回放。
- [x] P2 先行基础：按工作聚合任务、确定性纠错决策函数。尚未接入模型闭环。
- [x] 两仓库有限真实采样及原始页面核对；归档重放一致。
- [ ] P1 完整验收：两个仓库足额预算的完整日期采集、arXiv 负责人接口确认与联调。采样中的 partial 不算完成该项。
- [ ] P2 模型研究、双层核验与定向补查子图。
- [ ] P3 v2 报告及统一 daily 命令。
- [ ] P4 评测执行器、候选试运行与版本晋升/回滚。

实现期间将扩展点先落为 SourceRetrieval 的 collector 注入参数；生产入口当前固定 GitHub，arXiv 配置显式报告 adapter_not_installed，未宣称已实现完整多来源适配器注册器。

## 文件边界

- `src/sage_vllm_daily/retrieval/contracts.py`：检索、材料、事件、查询覆盖和归档契约。
- `src/sage_vllm_daily/retrieval/http.py`：有预算的 HTTP、响应归档、限流与离线传输。
- `src/sage_vllm_daily/retrieval/github.py`：Search 候选发现、详情抓取和纯规范化。
- `src/sage_vllm_daily/retrieval/storage.py`：原子产物保存、哈希验证和回放。
- `src/sage_vllm_daily/retrieval/pipeline.py`：真实 SAGE 来源与持久化检查点。
- `src/sage_vllm_daily/workflow/contracts.py`：研究与核验各算子的固定模板。
- `src/sage_vllm_daily/workflow/routing.py`：根据问题、预算和进展执行确定性路由。
- `src/sage_vllm_daily/cli.py`：新增 collect、replay-collection、export-workflow-contracts 命令。
- `docs/operator-contracts.md`：逐算子字段、时间/版本语义及状态表。
- `examples/workflow/`：可执行输入和契约模板导出。
- `tests/test_retrieval_contracts.py`、`tests/test_github_retrieval.py`、`tests/test_retrieval_pipeline.py`、`tests/test_workflow_contracts.py`：离线验证。

## 第一批次执行清单

### 任务 1：固定公共契约

- [x] 写入日期边界、空正文、GitHub/arXiv 判别字段、材料哈希、引用一致性测试。
- [x] 运行测试并确认尚无功能时失败。
- [x] 定义契约及确定性身份；对象身份和材料版本分开；提供 JSON Schema 导出。
- [x] 运行新测试；检查模板 round-trip。

验证：`python -m pytest tests/test_retrieval_contracts.py tests/test_workflow_contracts.py`。
例如边界测试：

```python
window = Window.for_day(date(2026, 10, 24))
assert window.contains(datetime.fromisoformat("2026-10-23T16:00:00+00:00"))
assert not window.contains(datetime.fromisoformat("2026-10-24T16:00:00+00:00"))
```

### 任务 2：HTTP 与归档

- [x] 测试 429/403、Retry-After、超时、有限重试、总请求/字节预算和禁止外域分页。
- [x] 实现固定 GitHub API 基址、环境变量凭据读取、请求账本和按哈希归档。
- [x] 对成功、失败、重试都记录独立 attempt_id；响应正文哈希不是请求身份。
- [x] 检查日志与归档不包含认证头或配置令牌。

验证：`python -m pytest tests/test_github_retrieval.py`。所有 HTTP 测试使用 httpx MockTransport，禁止访问真实网络。

### 任务 3：GitHub 发现与规范化

- [x] 测试窗口边界、合并不重复算关闭、历史 PR 后续更新、评论编辑、重复命中和不确定提交时间。
- [x] 实现 created/merged/closed 查询及从目标开始到采集开始的 updated 查询。
- [x] 按 Search 上限拆分时间段；每仓库单独记账；失败候选与缺页显式输出。
- [x] 获取详情、timeline、comments、reviews、review comments、commits；记录时间字段和 JSON pointer。
- [x] current commit 时间只作候选证据，默认不成为准确 PR 推送事件；当前正文标明 captured_state_only。

验证：同一保存响应重新规范化的 records/events/materials/discoveries 一致。所有窗口判断在本地执行。

### 任务 4：SAGE 与 CLI

- [x] 测试 BatchFunction 真正执行、仅输出一次、检查点位于结果检查之前。
- [x] 新增 collect；部分失败保存完整审计目录并返回非零。
- [x] 新增 replay-collection，验证原始文件哈希后离线重新解析。
- [x] 保持现有 demo/run/validate-evidence 可执行。

验证：`python -m pytest tests/test_retrieval_pipeline.py tests/test_pipeline.py`。

### 任务 5：文档与真实验证

- [x] 导出机器可读 Schema 和每个算子的模板；更新 README 当前算子图与架构说明。
- [x] 在不调用模型的情况下运行两个仓库的有界真实采样；明确采样不能代表整日完整验收。
- [x] 保存可回放采集清单；核对原始页面链接、事件时间及观测时间。
- [x] 执行 `python -m pytest`、`python -m ruff check .`、`python -m ruff format --check .`。

## 后续批次的明确入口

P2 首个测试固定一条“算子时延降低 30%，却写成服务吞吐提高 30%”的错误结论。Verify 输出 claim_id 对应的 blocking finding；DecideNextAction 输出 revise，修订后重新核验。第二个测试缺少硬件条件，输出 RetrievalTask，适配器只读取指定 PR 的实验评论。两次相同缺口且没有新增证据时停止，保留 unresolved findings。

P3 使用已通过/已收窄且无阻断问题的分析版本构建报告。未解决条目单列疑点，不渲染成确定效果。实时采集与回放进入相同的研究子图；原始 demo 保持兼容。

P4 固定 baseline/candidate 版本及相同证据快照，分别运行开发集与独立验收集，记录漏报、无依据结论、审查漏检/误拦截、人工修改量、费用与时延。候选版本不得自行改写验收集或阈值。初期代码和图结构通过 PR 发布；策略配置达到固定门槛后才引入自动晋升。

## 设计修订与限制

- Search 的 updated 是当前最后修改时间；历史补采扩大到采集开始，不能只查目标日。
- complete 表示指定计划已执行完毕，不保证 GitHub 历史绝对全量；删除对象、搜索索引延迟、分页漂移和不可恢复历史版本必须有 coverage limitations。
- 查询执行状态、事件日期确定性、证据充分性、研究审查状态分别存储。
- 一次运行固定代码/契约/策略版本。新策略在后续运行生效。
- 现有用户的未提交 v2 修改保留，不自动打包提交。
