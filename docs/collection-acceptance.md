# Issues #2 / #3 联合采集：实现与验收

本文件记录本轮统一采集链的实现边界、可复现命令与逐条验收状态。归档目录（`collections/`）已被 gitignore，仓库内不提交原始缓存与运行日志；下文的归档路径是本地证据位置。

## 命令

```bash
# GitHub 双仓（无 token 时匿名 60 req/h）
sage-daily collect --date 2026-10-26 --repository vllm-project/vllm \
  --repository vllm-project/vllm-ascend --max-requests 45 --max-pages 30 --max-records 3 \
  --output collections

# arXiv 按日发现（--keyword 是短语；--query 是原样 API 表达式，二者不可混用）
sage-daily collect --date 2026-10-21 --source arxiv --keyword "KV cache" \
  --category cs.DC --max-requests 3 --max-pages 3 --output collections

# 双来源同一次运行
sage-daily collect --config config/retrieval-both.example.json --output collections

# 离线回放（校验每个 blob 的 SHA-256，并按来源重建记录与覆盖率）
sage-daily replay-collection --input collections/<date>/collect-<run_id>
```

## 协议要点

- 正式采集链仍为 `SourceRetrieval → PersistCollectionCheckpoint → CollectionReceipt`；来源适配器在该算子内部串行分派，不新增算子。
- 一次运行一个 `BudgetLedger`：请求、逻辑页、唯一记录、归档字节、总耗时。重试计请求不计页；`pages_reserved` 与 `outcome.pages` 不是同一指标。
- `CollectionBundle` 1.1：`queries` 按 `source_type` 判别，`source_outcomes` 每个请求来源恰一份，`complete` 必须 `completed_scopes == planned_scopes`；聚合为全 complete → complete、全 failed → failed、其余 partial。
- 原始响应统一经 `RawRecorder` 落盘：`raw/sha256/<sha256>.{json,atom.xml}` + 追加式 `raw/index.jsonl`，响应 ID 带来源前缀。失败与截断响应同样归档并校验哈希。
- arXiv 缓存只存成功且可解析的 Atom；命中保留原始 `captured_at`、另记 `reused_at`，不计网络请求但计页数与字节；`--offline-cache` 未命中即失败。
- 回放分来源重建：`replay_github` 从归档搜索 URL 与响应体重建查询树与覆盖，`replay_arxiv` 重新解析 Atom 并重算页状态、时窗与冲突；`SourceOutcome` 必须由重建得出，不接受保存值。
- 重试语义：失败的 attempt 会归档，但不被查询引用；回放按页偏移取最终 attempt，并要求查询的 `response_ids` 与实际消费的成功响应按顺序完全一致，因此「429 后重试成功」不会把完成的查询降级为 `partial`，也不能删减或重排已消费响应引用。
- 预算与停止语义：单来源运行按 `max_records` 复现记录预算的停止位置（停止的查询为 `partial`，其后查询保持 `pending`）；混合来源共享预算时，用归档记录前缀判定停止点。无网络 attempt 的 `partial` 查询必须由自身的终止型 `Failure` 行支撑，且该失败之后的查询不得再出现响应。

## 严格复审的修复（2026-10-29 至 2026-10-30）

对 PR #7 的第一版提交做了逐条反例复现，以下问题已修复并固化为断言式回归（`tests/test_replay_strictness.py`）：

| 编号 | 问题 | 修复 |
| --- | --- | --- |
| F1 | 查询局部失败（无效 Atom、页偏移/计数异常）被回放当成来源整体停止 | 回放按归档的 Failure 码区分局部与终止；局部失败只结束该查询，后续查询继续 |
| F2 | GitHub 回放凭 `total>1000` 推断已拆分；非法 shape 的 200 响应不算页 | 拆分只由子查询存在证明；每个被消费的 200 都计一页；其余情形按 partial |
| F3 | 混合预算回放用「保存的记录」反推接纳前缀 | 记录预算按来源顺序与 `max_records` 重算，adapter 回报本来源实际占用数，供下一来源使用 |
| F4 | 回放不校验请求、查询计划与请求 URL | 从 `RetrievalRequest` 重建查询计划并比对 query id/表达式/窗口/页大小；每个 attempt 校验 canonical URL 与重试序号 |
| F5 | 流式过程中超时/读错误会丢掉已发生的 attempt 或已收字节 | 已发出的 attempt 一律归档状态与已收前缀，再抛出来源错误（两个 transport 同步修复） |
| F6 | CLI 显式传 `collector=DEFAULT_COLLECTOR` 覆盖测试注入，离线测试实际走 live transport | 改为 `collector=None` 才绑定默认适配器；`tests/conftest.py` 增加断网守卫，真实 host 直接失败 |
| F7 | 第二页起的 Atom locator 用跨页偏移，指向不存在的 entry | locator 使用页内下标；分页偏移只留在 `page_offset` |
| F8 | `--page-size` 被静默忽略 | 从 CLI 传到 adapter 并校验 1–2000，测试断言实际 `max_results` |
| F9 | 被分页校验拒绝的响应仍进入成功 cache | 缓存提升推迟到 `PageState.accept` 通过之后，拒绝时显式失效 |
| F10 | 提交的公开 schema 仍是 1.0、且无 `source_outcomes` | 重新导出 schema；新增 1.1 单源/混合示例与 `protocol-examples.json`，并加「提交物 == 当前导出」测试 |
| F15 | arXiv 回放只校验保存的 `response_ids` 是重建结果的子集，删除已消费响应引用仍可通过 | 改为按顺序完全相等；新增删除响应引用的篡改反例 |
| F16 | arXiv 无 attempt 的终止型失败没有真正关闭来源，后续查询仍可带响应并通过回放 | 终止失败立即进入 stopped 状态；仅允许其后保留无响应的 `pending` 查询 |

`index.json` 的键集仍严格等于算子名，1.1 示例索引单独放在 `examples/workflow/protocol-examples.json`。

## 验收状态

| Issue | 验收项 | 状态 | 证据 |
| --- | --- | --- | --- |
| #2.1 | 单次覆盖两个仓库 | PASS | `collections/2026-10-26/collect-44d7e3f44764`：一次运行内 `vllm` 149 条 + `vllm-ascend` 149 条记录，同一 manifest、一份 source outcome |
| #2.2 | 双仓真实有界样例 | PASS | 同上：每仓均有可核验 PR（含 opened/merged/review/commit 事件），如 `vllm-ascend:18431`、`vllm-ascend:16881` |
| #2.3 | 日期与历史限制 | PASS | 每个事件带 `time_basis`/`locator`；commit 时间标 uncertain；正文标记 captured_state |
| #2.4 | 离线重放/稳定身份 | PASS | 1.1 合成及五份真实归档校验 blob 并重建，包含旧查询顺序；1.0 无真实存量验证 |
| #2.5 | 异常与边界 | PASS | `tests/test_github_retrieval.py`：拆分、1000 上限、count 漂移、`incomplete_results`、429/403、超时、字节上限、空结果 |
| #2.6 | SAGE 实际执行 | PASS | `sage-daily collect` 在真实 `isage` 运行时执行三算子作业并落盘（见上表归档） |
| #2.7 | 共同契约 | PASS | 混合来源、来源隔离、ID 冲突与悬空引用均有测试；schema/示例/README 已同步 |
| #3.1 | 参数化调用 | PASS | `--date/--start/--keyword/--query/--category/--config/--output` 与预算参数 |
| #3.2 | 真实窗口 | PASS | `collections/2026-10-21/collect-6383f4a30cd8`：1 查询 / 1 响应 / 4 篇，raw Atom + manifest + 规范化记录齐全 |
| #3.3 | 预选 known items | PARTIAL | 该窗口 4 篇均为 KV cache 主题；未预先固定目标论文清单，不能称为 recall |
| #3.4 | 去重/版本 | PASS | 跨查询合并保留全部 `query_ids`；`arxiv:2610.29873` 观察到 v2 与 `updated` 晚于 `published`，事件仍基于 `published` |
| #3.5 | 字段可核验 | PASS | 记录字段逐项来自归档 Atom；公告日期与历史版本明确标为未知 |
| #3.6 | 离线故障矩阵 | PASS | `tests/test_arxiv_adapter.py`：跨页重复、total 漂移、record 预算、429→成功、Retry-After 超时、冲突、cache 命中/未命中 |
| #3.7 | 统一 SAGE 联调 | PARTIAL | arXiv 已通过共享 `CollectionBundle` 落盘；双来源混合的真实运行尚未同时完成 |
| #3.8 | 完整交付 | PARTIAL | 本文档 + 字段映射 + 回归测试齐全；双仓真实样例与混合样例待补 |

## 真实证据摘要

- arXiv `2026-10-21`：`status=complete`，query `total=4`，`pages=1`，`outside_window=0`，4 条记录，回放 `complete`。标题含 `RISK-KV`、`UlaCache`、`HAWK` 等 KV cache 方向论文。
- GitHub `2026-10-26` 第一次运行：`requests=36`、`pages_reserved=30`、`raw_bytes≈26 MB`，`completed_scopes=3/8`；`updated` 限定符单日 2347 条导致页预算耗尽，`vllm-ascend` 未被覆盖。据此修正为「每个 repository 先跑 lifecycle 限定符」的轮转顺序。
- GitHub 第二次运行（修正后）：两仓 created/merged/closed 全部 complete；detail 阶段 403 且 `x-ratelimit-remaining: 0`，匿名额度耗尽，记录 0 条。两次运行在同一小时内消耗了 60 次额度。
- 混合来源 `2026-10-21`（`collections/2026-10-21/collect-630a7765a1e8`）：一个请求内同时声明 GitHub 与 arXiv，`max_requests=8`。GitHub 用完全部请求额度（6/8 root complete、2 个 `updated` 因额度中断），arXiv 随后得到 `request_budget` 失败而不是被静默省略；聚合 `partial`，两份 `SourceOutcome` 与各自的 `Failure` 均落盘。该次运行证明共享预算与来源隔离，但**不是**一次成功的双来源完整运行。
- GitHub `2026-10-26` 完整预算运行（`collections/2026-10-26/collect-44d7e3f44764`，`GITHUB_TOKEN` 已配置，`authentication_mode=token`）：默认预算（500 请求 / 200 页 / 1000 记录），耗时 703 秒，500 次请求中 498 次 HTTP 200、2 次 transport error；产出 298 条记录（两仓各 149）与 563 个事件，`discoveries` 2198 条（1900 条 `fetch_failed` 是预算未覆盖的候选，未伪造成空结果）。状态 `partial`：`completed_scopes=7/8`，缺口为 1322 次 `page_budget` 与 702 次 `request_budget`。回放 2.5 秒通过。

## 已知限制

- 默认预算（500 请求 / 200 页 / 1000 记录）在真实网络上约需 700 秒（实测 ~1.4 s/请求）；需要快速验证时用 `--max-requests 60 --max-pages 40 --max-records 40 --max-elapsed-seconds 180`，并把 `--created/merged/closed` 之外的 `updated` 候选视为可牺牲项。
- 无 token 时 GitHub 60 req/h；`updated` 限定符在历史日期上覆盖「窗口起点 → 当前」，候选量远大于单日新增，容易挤占预算。
- arXiv 传输按 3 秒最小间隔节流；仓库仍可能返回 429，届时该来源记为失败并停止试探，不反复探测。
- 缓存为进程外持久目录，未实现跨机器协调；`--offline-cache` 只读。
- 回放通过只证明归档自洽，不证明采集完整；`complete` 仅指计划范围执行完毕。


## 2026-10-29 架构合并后的同步核对

| 项目 | 文件 | 结论 |
| --- | --- | --- |
| 算子及接口 | `docs/operators/collection/source-retrieval.md`、`persist-collection-checkpoint.md`、`collection-receipt.md`、`require-complete.md` | 已更新来源和默认 collector；其余三个接口已核对无变化 |
| 案例 | `examples/operators/run_examples.py`、`examples/operators/README.md` | 已核对无变化；18 个合成案例运行通过 |
| 公共协议和示例 | `docs/contracts/collection.md`、`docs/operator-contracts.md`、`examples/workflow/CollectionBundle*.json`、`CollectionCheckpoint*.json`、`protocol-examples.json` | 已同步 1.0/1.1，导出一致性由 pytest 验证 |
| 总览和上下游 | `README.md`、`docs/architecture.md`、`docs/compatibility/collect.md`、`docs/operators/README.md`、`docs/operators/input/snapshot-source.md`、`docs/operators/input/select-daily-events.md` | 已更新来源说明；日报输入及图未变 |
| 职责 | `docs/contributing/ownership.md` | 已核对无变化；接口仍需共同负责人评审 |

离线回放本机五份历史采集均通过重建（1 complete，4 partial）；其中 `collections/2026-10-26/collect-a83338f58fc8` 使用历史仓库优先根查询顺序。回放从请求构造仓库优先和限定符优先两种完整计划，并校验根、窗口、深度优先拆分、预算及原始 URL；顺序本身不能证明采集器来源。合成归档回归覆盖两仓历史顺序与篡改反例；真实原始材料未提交。
