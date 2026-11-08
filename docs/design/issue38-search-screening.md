# Issue #38 设计（v2 · 定向修订）

状态：**设计待评审**。本轮只解决 Design Review 的 9 个阻塞项，不重开方案，不进入生产代码。
基线：`main` = `e0a4054`；PR #34 = `b0a768a`；PR #58 = `fbcd5c1`（PR #34 + 1 commit）。
PR #58 树 `pytest` = **2235 passed / 5 skipped**（本地复现）。

## 0. 修订对照

| # | 阻塞项 | 裁决 | 落在 |
| --- | --- | --- | --- |
| 1 | 日报统计口径 | 改为 **143 / 52 / 91 / 9**；七章降级为"历史报道的参考分类" | §1 |
| 2 | 日期状态无法表达"索引在内、详情未取" | 拆成 **索引轴 × 详情轴**，派生 5 个互斥状态；写明两条路径的成本取舍 | §2.1 |
| 3 | Ledger 不足以证明 Replay 完整性 | Ledger 进 staging → 进 manifest 哈希 → `rename` 原子提交 → 回放重算比对 | §2.2 |
| 4 | 范围外候选混入日报 pending | **Audit Inventory 与 Report Inventory 分离**，范围外项永不进入 `PROutcome` | §3.2 |
| 5 | Citation 由模型给 offsets | 模型只给 **segment id + exact quote**；Locator/Offsets/Hash 由代码生成；来源截断 ≠ 预算截断 | §2.4 |
| 6 | 旧回执迁移语义 | `outcome` 默认 **`legacy_unknown`**，不默认 judged；failed 不得计入 retained | §2.3 |
| 7 | 复核请求未接入预算/归档/回放 | 全部走同一 `ArchivedHTTP`（预算 + RawRecorder + `raw/sha256`），分页/缺 patch/版本/截止日各有规则 | §4 |
| 8 | 评估集来源不成立 | 明确 A/B/C 三臂、独立样本、分母；159 项在**本克隆**不存在，给出获取与验收流程 | §6 |
| 9 | 公共 Schema 变更未对齐 | 全案只有 **1 处**公共变更（`ScreeningReceipt`），列兼容与上下游回归 | §7 |

---

## 1. 口径更正与定位（阻塞项 1）

### 1.1 统计更正

上一版写 51/92，是解析错误：论文条目的「效果与边界」被错误挂到了前一个 V 条目上（未在任何非 A/V 标题处重置当前条目）。按"任一标题即结束当前条目"重算，与评审一致：

| 日期 | 工程条目 | 已合入 | 未合入 | 论文 |
| --- | ---: | ---: | ---: | ---: |
| 10-30 | 24 | 7 | 17 | 0 |
| 10-31 | 25 | 8 | 17 | 0 |
| 11-01 | 26 | 7 | 19 | 0 |
| 11-02 | 33 | 11 | 22 | 3 |
| 11-03 | 35 | 19 | 16 | 4 |
| **合计** | **143** | **52 (36.4%)** | **91 (63.6%)** | **9** |

### 1.2 七章的定位，降级

七章（启动/调度/Prefill/P-D/Decode/推测解码/输出回收）是**历史编辑在成稿时对已选条目的组织方式**，是结果不是判据。因此：

- **不构成 Relevant 的必要条件**：可用性修复、配置层阻塞、构建/加载路径修复可能不属于任何一章。
- **不构成 Relevant 的充分条件**：`[Doc]` 改的是 Decode 章节的文档、或只动 benchmark 脚本，仍属 irrelevant。

它的唯一用途：作为 `object` 字段的**推荐词表**写进 prompt，帮模型描述"改的是哪一环"；判定依据仍必须是正文里的实际动作。§3.3 的校验不检查章节归属。

---

## 2. Data Contract（阻塞项 2/3/5/6/9）

### 2.1 日期：双轴 + 派生状态

单一枚举无法同时表达"索引怎么说"和"详情证了什么"。拆成两轴，**都写进 Ledger**：

```python
index_date:  Literal["in_window", "out_window", "unknown"]   # 搜索页 pull_request.merged_at
detail_date: Literal["verified_in", "verified_out", "invalid", "not_fetched"]
```

派生（互斥，写盘前校验）：

| index_date | detail_date | date_status | 含义 | 可否进日报 |
| --- | --- | --- | --- | --- |
| in_window | verified_in | `confirmed_in` | 详情证实当窗合入 | ✅ 可 |
| in_window | verified_out | `confirmed_out` | 详情推翻索引 | ❌ 排除 |
| in_window | invalid | `unresolved` | 详情时间缺失/无时区 | ❌ 待核查 |
| **in_window** | **not_fetched** | **`index_only_in`** | **索引说在内，未验证** | ❌ 不得声称已合入 |
| out_window | not_fetched | `index_only_out` | 索引说在外，未验证 | ❌ 排除 |
| out_window | verified_out | `confirmed_out` | 详情同样在外 | ❌ 排除 |
| unknown | any | `unresolved` | 无时间依据 | ❌ 待核查 |

对账等式（`assert` 在写盘前）：

```
全部唯一候选 = confirmed_in + confirmed_out + index_only_in + index_only_out + unresolved
confirmed_in = irrelevant + relevant + uncertain + not_screened
```

`index_only_out` **永不并入** `confirmed_out`；归档里能看出"这是索引观察"。这正是 #38 §3 的要求，也修掉 `github_normalize.py:145-181` 现在只留一个计数的做法。

### 2.2 两条路径的取舍（必须写明，不能默认选贵的）

| | A 先验证后筛选 | B 先筛选后验证（建议） |
| --- | --- | --- |
| 详情请求 | 每个 `index_date=in_window` 都取：11-03 为 **117+54=171** 次 | 只对判为 relevant/uncertain 的取（11-03 量级 ~50–60 次） |
| 筛选输入 | 可用详情正文（更全） | 用搜索页正文（已足够，见 §1） |
| 日期确定性 | 全部 `confirmed_in/out` | 未保留者停留在 `index_only_in` |
| 代价 | 多 ~110 次详情 + 页面字节 | 被排除项的日期未核实 |

**裁决：走 B。** 理由：筛选不需要日期证明；日报只需要为**要写进报告**的 PR 证明合并。规则写成硬不变量：

- `index_only_in` + `irrelevant` → `excluded`，`date_status` 保持未核实，不进报告。
- `index_only_in` + `relevant|uncertain` → **必须**在分析前取详情转 `confirmed_in`；取不到则转 `unresolved`，以 pending 记录出现且**不得**声称已合入。
- **`complete_merge_discovery` 的定义保持不变（评审裁决）。** 它继续表示"合并集合完整发现"，不随本方案的筛选路径收窄。`index_only_in` 因此不得影响该属性；它只影响**报告**里能否声称某个 PR 已合入。S2 实现时必须保证：收紧的是报告口径，不是 collection 的完整性判定。

**额外裁决（本轮记录，S2–S6 执行）**

1. `complete_merge_discovery` 保留原定义，见上。
2. **失败或预算停止的候选不得被 `selected-v1` 静默排除。** 这类候选的 `outcome ∈ {failed, budget_stopped}`，必须进入显式的"待处理/待核查"集合，并带 gap 与下一步；不得因为 `selected_records` 里没有它就从下游消失。S4 的契约收紧（retained 需 `outcome == "judged"`）与 S3 的台账都要覆盖这一点。
3. **历史可见性不能仅用 PR 创建时间证明。** `planning.py:date_scope` 目前用 `created_at >= window.end_exclusive` 直接判 `outside`，这只能说明"创建于窗口之后"，不能说明"本日不可见"。S3 必须把它降级为 `index` 证据的一种，并与其他时间依据并列记录，不得单独构成排除结论。

### 2.3 Candidate Ledger（阻塞项 3）

**不做**新的顶层文件格式，复用归档纪律。Ledger 是 `CollectionBundle` 的**纯派生视图**：

```python
def build_candidate_ledger(bundle, root) -> list[CandidateRow]  # 纯函数，只读 raw + request
```

`CandidateRow`（按 `(repository, number)` 唯一，顺序按 `repository, number` 稳定排序）：

| 字段 | 来源 |
| --- | --- |
| `record_id` / `repository` / `number` / `url` / `title` | 搜索页 item |
| `query_ids` | 命中它的全部 query（多限定符不合并计数） |
| `index_date` / `index_evidence{timestamp, response_id, locator}` | 搜索页 |
| `detail_date` / `detail_evidence{timestamp, response_id}` | `/repos/{r}/pulls/{n}` 原始响应 |
| `date_status` | 派生 |
| `material_state` | `absent` / `template_only` / `budget_truncated` / `complete` |
| `screening{verdict, outcome, policy_version, prompt_sha256, input_sha256}` | `screening_receipts`（无则 null） |
| `attempts[]` | 每次判断的 receipt 摘要，只追加 |

**持久化与证明链**（这是原设计缺的部分）：

1. `collect_sources` 组装 bundle 后，`save_collection` 在 **staging 目录**写 `candidate-ledger.json`，格式规范化（`sort_keys`、`\n` 结尾、行内不换行）。
2. `save_collection` 随后遍历 staging 计算 `files` 哈希 → `candidate-ledger.json` **自动进入 `manifest.json`**（`storage.py:94-117`）。篡改即 `Artifact hash mismatch`。
3. `staging.rename(destination)`（`storage.py:119`）是同一文件系统的目录原子替换；`destination` 已存在即拒绝（`:79-80`）。**manifest 最后写入**，其存在即表示提交完成。
4. `replay_collection`（`storage.py:123-152`）除现有校验外，追加：`build_candidate_ledger(bundle, root)` 重算 → 与磁盘文件逐字节比对 → 不一致即 `ValueError("Candidate ledger replay mismatch")`。
5. Plan 侧同一纪律：`prepare_daily_collection` 仍可增量写 `inventory.json` 便于断点，但最后写 `plan-manifest.json`（temp + rename），其存在即"plan 已提交"；读取方无 manifest 一律拒绝。

于是 Ledger 的完整性不依赖"我们写了一个文件"，而依赖：**manifest 哈希 → 原子提交 → 回放重算**三重。

### 2.4 ScreeningReceipt v2（阻塞项 6/9）

唯一公共契约变更。全部新字段带**非利好默认值**：

```python
class ScreenCitation(Contract):
    segment: Text          # 输入里的 s1..sn
    quote: Text            # 模型逐字复制
    start: int             # 以下三项由代码填，模型不得提供
    end: int
    sha256: Digest

class ScreeningReceipt(Contract):
    ...原有字段...
    stage: Literal["initial", "bounded_review"] = "initial"
    outcome: Literal["judged", "failed", "budget_stopped", "legacy_unknown"] = "legacy_unknown"
    attempt: int = 1
    object: str = ""
    action: str = ""
    citations: list[ScreenCitation] = []
    gap: str | None = None
    input_chars: int = 0
    input_rule_version: str = "unknown"
    material_state: Literal["absent","template_only","budget_truncated","complete"] = "absent"
```

**迁移语义**（不得默认 judged）：

| 归档情形 | 读入 | 后果 |
| --- | --- | --- |
| 无 `screening_receipts`（#58 之前的快照/归档） | 无筛选记录 | `PreparedInput.screening` 为空；不补造、不计入任何统计分子 |
| 有回执但缺 `outcome` | `legacy_unknown` | 统计里单列"历史未核验"；**不得**算作 judged |
| `outcome=judged` | 按 `verdict` 三态 | 正常 |
| `outcome=failed` / `budget_stopped` | 保留 `verdict=uncertain` 但**不计入 retained** | 见下 |

`GitHubSource.unique` 现有校验是 `retained = {r for r in receipts if r.verdict != "irrelevant"}` 必须等于 `selected_records`（`retrieval/contracts.py:128-135`）。加入 `outcome` 后必须收紧为：

```python
retained = {r.record_id for r in receipts if r.verdict != "irrelevant" and r.outcome == "judged"}
```

否则一次模型失败的 `uncertain` 会被当成"已判定的保留项"进入分析——这正是"把模型失败伪装成正常 uncertain"。同步修 `planning.py:132-173`：失败只写 `.failed.json`，**不写 `screen-{digest}.json`**，下次同输入重试。

### 2.5 Citation 协议（阻塞项 5）

模型**不产出坐标**。输入构造把每个候选切成带 ID 的 segment：

```python
ScreenInput{ segments:[{id:"s1", kind:"change", text:"…", span:(start,end), sha256:"…"}],
             source_complete: bool, omitted:[{span, reason}], rule_version:"screen-input-v1" }
```

模型每条只回 `{"segment": "s3", "quote": "把逐层 Python 循环换成单次 kernel 启动"}`。

确定性解析（`resolve_citation`）：

| 情形 | 处理 |
| --- | --- |
| quote 是该 segment 的子串，唯一 | 通过，生成 `start/end/sha256` |
| 出现多次 | 取首次，`occurrences>1` 记入理由 |
| 不在该 segment，但在别的 segment | `citation_wrong_segment` → 该条 `failed` |
| 任何 segment 都找不到 | `citation_not_found` → 该条 `failed` |

**来源截断 vs 预算截断**（原设计混淆了）：

| 概念 | 字段 | 判定 |
| --- | --- | --- |
| 来源不完整 | `material_state=absent`（body 为空/缺失） | 我们拿不到正文 |
| 来源已够用 | `source_complete=true` | 全文已进入 segment 划分 |
| 预算截断 | `omitted[]` 非空 → `budget_truncated` | 我们主动丢了一部分，可复原 |
| 仅剩模板 | `template_only` | 去噪后无实质内容 |

`ScreenInput.truncated` 只表示"预算截断"，不再用来表示来源缺失。

**去噪不得粗暴删除**（评审第 5 条后半）：不再"删掉整个 `<details>`"。规则改为**逐行分类**：

1. 已知模板签名行（`- [ ] **…**`、checklist 提示语集合）→ 丢弃并计入 `omitted`。
2. 模板块内与之不匹配的行（作者自己补的说明、勾选后填的数字）→ 保留为 `kind="template_residual"` 段。
3. 仅在"一个 `<details>` 块内 100% 行都命中模板签名"时才整块丢弃。

这样 vLLM 的 41 项 checklist（实测平均占 1800 窗口 579 字符）仍被清掉，但作者写在里面的实质内容不会被一起删。

### 2.6 关键状态转换表

单候选的状态机（`date_status` × `screening` × `terminal`）：

| 当前 | 事件 | 下一状态 | 写入 |
| --- | --- | --- | --- |
| （发现） | 搜索页有 item | `index_date` 定值；`date_status` 派生 | registry |
| `index_only_in` | 判 irrelevant（judged） | `excluded_by_screening` | receipt(judged) |
| `index_only_in` | 判 relevant/uncertain（judged） | 待验证 | receipt(judged) |
| 待验证 | 取详情成功且在窗 | `confirmed_in` | detail raw + ledger |
| 待验证 | 详情在窗外 | `confirmed_out` | detail raw + ledger |
| 待验证 | 详情缺时间/非法 | `unresolved` | Failure(`invalid_merged_at`) |
| 待验证 | 详情请求失败/预算停 | `unresolved` | Failure + `gap` |
| `index_only_out` | 未取详情 | 终态：排除（索引观察） | ledger 计数，不进报告 |
| `uncertain` | 复核 L0–L5 后 judged | 三态之一，`stage=bounded_review` | 新 receipt，旧入 `attempts[]` |
| `uncertain` | 复核预算耗尽 | 保持 `uncertain` + `pending_human` | receipt(`budget_stopped`) |
| 任一 | 模型/解析失败 | `failed`，verdict 保持 uncertain | 只写 `.failed.json` |

不变量：每个候选**恰好一个**当前状态；`attempts[]` 只追加；`failed` 不进 `selected_records`。

---

## 3. 真实调用链（阻塞项 2/4）

### 3.1 现有链路（带行号）

```
run --collect --daily-report
 ├ daily.py:120  SearchEvents.prepare_collection
 │   └ planning.py:177 prepare_daily_collection
 │       :218-225 collector.search（每仓一条 merged）
 │       :226-236 discovery.json（仅 queries+failures）
 │       :246-252 query_items ← 已按索引过滤，范围外项在此消失
 │       :252-310 inventory.json ← 同上
 │       :321-327 ModelScreen 每批 20
 │       :339-348 ScreeningReceipt
 │       :352-364 selection-plan.json（无 manifest、非原子）
 ├ collect_github → github.py:198 run
 │   :220-221 scan_candidates → select_candidates
 │   :254-277 详情 + 五点扇出
 │   :279-306 normalize + coverage_limitations
 └ storage.save_collection:78-120（manifest + rename 原子）
     └ replay_collection:123-152 → verify_reconstruction
 ├ daily.py:153 merged_pr_inventory（query_items 再过滤一次）
 └ production._pr_outcomes:264-310 → PROutcome{included|excluded|pending}
```

缺口定位：`index_only_out` 在 `query_items` 处被丢弃 → 不进 inventory、不进 ledger、只在 `coverage_limitations` 留一个数；`event_id=None` 的候选在 `production.py:303-307` 落进 `pending`。

### 3.2 Audit Inventory 与 Report Inventory 分离（阻塞项 4）

```python
# 新增两个纯函数，替换 merged_pr_inventory 的单一出口
audit_inventory(collection, root, snapshot, screening) -> list[CandidateRow]   # 全部唯一候选
report_inventory(audit_rows) -> list[CandidateRow]                              # 仅 date_status=="confirmed_in"
```

| 用途 | 输入 | 去向 |
| --- | --- | --- |
| Audit | `audit_inventory`（含 `index_only_out` / `index_only_in` / `unresolved`） | `candidate-ledger.json`、诊断清单、统计对账。**永不渲染成 PR 条目** |
| Report | `report_inventory`（仅 `confirmed_in`） | `_pr_outcomes` → `PROutcome` |

`PRCandidate` 增加 `date_status: Literal[...]` 字段。`_pr_outcomes` 增加前置断言：`date_status != "confirmed_in"` 的行不得进入（若进入直接 `ValueError`），从结构上堵住"范围外候选变 pending"。

`production.py:303-307` 的兜底 `pending` 保留，但仅对 `confirmed_in` 生效（例如分析失败、缺卡片）。

---

## 4. 有界复核的接线（阻塞项 7）

复核**不新建 HTTP 通道**，全部复用 `planning.py:215` 已构造的 `GitHubCollector`：

| 关注点 | 做法 |
| --- | --- |
| 预算 | `collector.page()` → `ledger.reserve_page()`；`collector.http.get()` → `ledger.before_request()`。新增 `ScreenBudget{max_review_candidates=24, max_review_requests=40}` 作为 plan 参数，不动 `Budget` 公共契约 |
| 归档 | `RawRecorder` 自动写 `raw/sha256` + `raw/index.jsonl`；`query_id=None`，`page_offset=序号` |
| 缓存 | `ArchivedHTTP.get` 先查 `ResponseArchive`（`reuse.py:26-32`），命中即 `origin="cache"`，不消耗请求 |
| 分页 | 一律用 `collector.lists(path)`（`github.py:148-163`）走 `Link`，不手拼 `page=`；`/commits` 仍有 250 上限保护 |
| Patch 缺失 | `/files` 的 `patch` 为空/缺失 → 记 `patch_status ∈ {empty_patch, binary_or_unavailable}`，gap 保持，**不得**当成"没有改动" |
| 版本 | 取详情与 files 各记一次 `head_sha`；两次不一致 → `version_changed`，本次补材作废、保留 gap，避免跨版本拼接证据 |
| 截止日 | 评论/评审按 `created_at <= evidence_as_of` 过滤；`/timeline` 同 `planning.py:280-293` 的口径。超截止日的一律丢弃并计入 `omitted` |
| 回放 | 复核产生的 raw 与采集 raw 同构；`normalize` 的 `by_path` 会消费它们，`verify_reconstruction` 照常重算。**不得**把复核结果写进 `normalize` 的输入，否则回放会重复计入 |

一条硬约束：复核**只能**增加 `ScreeningReceipt` 与 raw 响应，不得修改 `CollectionBundle` 的 records/events，否则会破坏 #34 的"一次详情、一次扇出"预算模型。

---

## 5. 回归矩阵（阻塞项 9 的一部分）

| 层 | 变更 | 必跑 | 判据 |
| --- | --- | --- | --- |
| 归档 | Ledger 入 manifest | `test_replay_strictness`、`test_issue32_two_communities` | 增/删/改 ledger 均触发 hash mismatch；正常归档 `replay_collection` 重算一致 |
| 归档 | 日期双轴 | 新增 `test_candidate_ledger` | 5 态互斥；两条等式；`index_only_in` 不被算作 confirmed |
| 计划 | plan manifest | `test_daily_search_plan` | 无 manifest 的 plan 被拒绝；`scope_uncertain` 口径改为 `unresolved` |
| 契约 | `ScreeningReceipt` v2 | `test_workflow_stages`、`test_pipeline` | 旧回执（无 outcome）读入为 `legacy_unknown`；failed 不进 retained |
| 导出 | 8 个生成产物 | `test_committed_contracts_match_export` | 重新生成后逐字节一致 |
| 分析 | digest 变化 | `test_analysis_reuse` | 旧 checkpoint 因 fingerprint 变化**显式报错**，不静默复用 |
| 报告 | 双 inventory | `test_production_daily_report` | 范围外候选不出现在 `PROutcome`，也不出现在渲染条目 |
| 复核 | 预算/回放 | 新增 `test_bounded_review` | 请求数不超 `max_review_requests`；缺 patch 不改判定；超截止日评论被丢弃；回放一致 |

---

## 6. 评估方案（阻塞项 8）

### 6.1 冻结集：状态与正确表述

我在**本克隆**（全部分支 + 4 个 worktree + `D:\Workspace` 5 层）检索 `selection-plan.json` / `inventory.json` / `collection.json`，只找到一份 arXiv 离线归档。因此：

- **准确表述**：2026-11-04 的 159 项归档**不在本克隆里**，不等于它不存在——它可能在执行该次日报的机器、或未提交的 `collections/` 目录、或 CI artifact 中。
- **不能做的事**：据"没找到"宣布样本缺失并换日，也不能据 Issue 描述编造 159 项结果。
- **正确动作**：向执行 11-04 日报的人索取归档，用下列验收再决定用不用。

| 验收项 | 判据 |
| --- | --- |
| 完整性 | `manifest.json` 存在；`collection.json` 的 `window` 为 11-04 Asia/Shanghai；`status` 与 `source_outcomes` 一致 |
| 身份 | 唯一 `(repo, number)` 计数 = 122 + 37 = 159；无重复 `record_id` |
| 可回放 | `replay_collection(path)` 通过（含新加的 ledger 重算） |
| 正文可用 | `body` 非 1200 截断（抽样 20 条比对长度分布，排除夹具式裁剪） |
| 若不可用 | 明确记为 Infra/data gap，重采 11-04 或另选冻结日，**不降级为"用旧夹具凑"** |

### 6.2 三臂对照

| 臂 | 内容 | 目的 |
| --- | --- | --- |
| **A** | 当前 main 的 `ModelScreen`（原样） | 基线 |
| **B** | 新输入构造 + 结构化三态 + 校验（不含复核） | 隔离"输入与判断"的收益 |
| **C** | B + 有界复核（L0–L5） | 隔离"补材"的边际收益 |

同输入、同模型、同参数、同预算；B 与 C 的差异只能来自复核。

### 6.3 标签与分母

- **正例**：143 条中**已合入的 52 条**可作候选正例（需按当前规则复核是否仍属相关）；91 条未合入**既不是正例也不是负例**，它们是"新口径下的日期范围外"，混进负例会毒化标签。
- **负例来源**：日报没有排除清单（已核实：全文检索无"排除/未收录/候选数"段落）。负例只能来自 (a) 冻结日上人工标注的文档/CI/注册类 PR，(b) 构造的对抗样例。
- **独立样本**：冻结集内固定种子抽 12 例，只在验收时看一次，不参与调规则。
- **分母**：所有比例都写清分母是"A 臂保留集 / B 臂保留集 / 人工标注全量"。未完成全量标注前，只报"该样本内"的保留率，不报召回。

---

## 7. 唯一公共变更与 PR #58 对接（阻塞项 9）

**全案只有 1 处公共 Schema 变更**：`ScreeningReceipt`（新增 `ScreenCitation`、6 个可选字段、1 个枚举扩展）。

| 项 | 内容 |
| --- | --- |
| 改的文件 | `src/sage_vllm_daily/retrieval/contracts.py:30-46`（唯一） |
| 连带生成物 | `examples/workflow/` 7 个 + `schemas/reviewed-batch-v1.schema.json` |
| 兼容策略 | 新字段全部可选且默认非利好（`outcome="legacy_unknown"`, `material_state="absent"`, `input_rule_version="unknown"`）；旧 JSON 原样通过 |
| 收紧的校验 | `GitHubSource.unique` 的 retained 需加 `outcome == "judged"`（§2.4），属行为变更，必须与 #58 同步 |
| 必须同步的信号 | `analyze.py` 的 `ANALYSIS_POLICY_VERSION` 升版，使旧 checkpoint 明确报错而非静默重算 |
| 不改的部分 | `PreparedInput.screening_accounted`、`AnalysisReceipt`、`AnalysisCheckpoint`、`events.py` 的拼装逻辑 |
| 对方确认项 | ① 字段清单 ② retained 收紧 ③ `ANALYSIS_POLICY_VERSION` 升版时机 ④ 8 个生成物由同一生成器重出 |

依赖顺序：先与 #58 负责人对齐字段 → 再改契约 → 再重生成产物 → 再改 `planning.py`。字段未确认前不动 `retrieval/contracts.py`。

---

## 8. 最小实施顺序

| 步 | 内容 | 依赖 | 可回退 |
| --- | --- | --- | --- |
| **S0** | 与 #58 对齐字段清单（仅文档/对话） | — | — |
| **S1** | `screen_input.py` 纯函数原型：segment 切分、逐行去噪、`source_complete`/`omitted`、citation 解析（`resolve_citation`） | 无（不改公共接口） | 整文件删除 |
| **S2** | Ledger：`build_candidate_ledger` + `save_collection` 写盘 + `replay_collection` 重算比对 + plan-manifest | S1 不需要 | 关掉写盘即回退 |
| **S3** | 日期双轴与 `scan_candidates` 改造；`audit_inventory`/`report_inventory` 分离；`PRCandidate.date_status` | S2 | 保留旧 `merged_pr_inventory` 一天 |
| **S4** | `ScreeningReceipt` v2 + 校验收紧 + 失败语义（`.failed.json` only） | S0 | 契约回滚 + 重生成 |
| **S5** | 有界复核 L0–L5 接入 `ArchivedHTTP` | S4 | 关闭 `max_review_candidates=0` |
| **S6** | 三臂对照与验收 | S5 + 冻结集 | — |

本轮**只授权 S1 的纯函数原型**验证可行性；S2 起需设计评审通过后接入生产代码。S1 期间不改任何公共接口、不改 `planning.py` 的调用点、不声称 Issue #38 完成。

---

## 9. 仍需评审裁决

1. 走 B 路径后，"被排除项日期未核实"是否需要向读者披露（报告脚注 vs 仅内部 ledger）。
2. 冻结集若确认不可得，是否接受"另选一天 + 重采"，以及谁负责人工标注 52 条正例。

已裁决、不再讨论：`complete_merge_discovery` 保留原定义；失败/预算停止不得被 `selected-v1` 静默排除；历史可见性不得仅用创建时间证明（见 §2.2 末尾）。

---

## 10. S1 交付记录（纯函数原型，已实现于 `feat/issue38-s1-screen-input`）

### 10.1 接口

```python
RULE_VERSION = "screen-input-v1"
DEFAULT_BUDGET = 3000

prepare(body, repository, *, budget=DEFAULT_BUDGET, source_complete=True) -> ScreenInput
resolve_citation(screen, segment_id, quote) -> ResolvedCitation | CitationFailure
partition_ok(body, screen) -> bool
```

`ScreenInput` 暴露 `segments / omitted / material_state / truncated / selected_chars / body_sha256`。
`material_state` 的取值域：`absent / template_only / budget_truncated / source_truncated / unstructured / complete`。
无网络、无模型、无时钟、无随机；同一 `(body, repository, budget, rule)` 恒等（有测试）。

### 10.2 四条不变量（均有测试）

1. `segment.text == body[start:end]`，`sha256` 对 UTF-8 计算。
2. 保留区间与省略区间互不相交、有序、完整覆盖 `[0, len(body))` —— `partition_ok` 从外部重算。
3. 未选中的内容一律是带闭集 reason 的 `OmittedRange`。
4. `source_complete` 由调用方给，`truncated` 只表示本阶段裁剪。

### 10.3 实测（真实两仓夹具，2026-11-03 抓取，正文上限 1200）

| 夹具 | 正文 | 1800 前缀内的模板字符 | 选取后 | 状态 |
| --- | ---: | ---: | ---: | --- |
| vllm/8424 | 1200 | 1008 | 122 | source_truncated |
| vllm/9886 | 1200 | 0 | 1138 | source_truncated |
| vllm/63419 | 1200 | 325 | 845 | source_truncated |
| ascend/7057 | 1200 | 0 | 1200 | source_truncated |
| ascend/20714 | 1186 | 955 | 224 | source_truncated |
| ascend/20789 | 1118 | 955 | 156 | source_truncated |

合计 **3243 个模板字符**不再进入模型输入。8424 的正文有 84% 是 checklist。

六份正文都由 `source_complete=False` 传入，因此状态是 `source_truncated` 而不是 `complete`——上一版把它们标成 `complete` 是把"我们没裁剪"错当成"材料完整"，这一版已修：`material_state` 在调用方声明来源不完整时**永远不会**返回 `complete`。

必须说明的测量边界：真实抓取的正文在采集时已被截到 1200，**1800 的上限在这 6 份里从未触发**。因此本表只能证明"去噪"，不能证明"截断修复"。截断相关的行为只在人工长文本夹具上可测（`mechanism_in_tail` 1958 字符，机制段落在 1399 之后；`body[:400]` 不含 "capability table"，选取后包含）。

### 10.4 已知限制

1. 只认 9 个 checklist 标签（从两仓真实语料统计：Ascend 5 个、vLLM 新旧两套各 3/4 个）。作者若在**同名的**标签下写自己的结论，会被当作模板省略——可从 `omitted` 精确复原，但不会进入模型输入。
2. 段内（同一 block 内）的否定与回退**没有**特殊优先级：只有"限制/风险"独立成节时才靠自己的份额被保住。`negation_and_rollback` 在预算 250 时，段内的 "not used for padded batches" 被丢弃（已记录 `over_budget`），而独立成节的回退说明被保留。早期版本尝试过"预留额度给否定句"，实测会让机制首句被挤掉（读者拿到一个没有机制的限定），因此放弃；取舍写在 `_fit` 的 docstring 里。
3. `<details>` 内若出现 `_TEMPLATE_HTML` 未覆盖的标签（如 `<table>`），内容会保留为 `template_residual`，但语义分类可能落不到 `verification`。
4. 空段落标题（`#### Testing` 后全是模板）会留下十几字符的孤立标题，属于已知噪声，未做后处理。
5. `material_state` 的判定顺序是 `absent > template_only > budget_truncated > source_truncated > unstructured > complete`，写在同一处并有测试。`template_only` 现在只在**选取结果里没有任何 `other` 段落**时成立；只有 `other` 段落的正文（如标题全是不认识的小节）判 `unstructured`，因为它确实有内容，只是没有可识别的小节。

### 10.5 交给 S2 的接口建议

1. `ScreenInput.segments[].segment_id` 作为模型可引用的唯一 ID；模型只回 `{segment, quote}`，`resolve_citation` 生成 `start/end/sha256`，不接受模型给坐标。
2. `omitted` 直接进 `ScreeningReceipt` 的 `input_chars` 与 gap 说明；`material_state` 映射到 receipt 的同名字段。
3. `screen_input` 只依赖 `(body, repository, budget)`，因此 S2 的缓存键可以定为 `sha256(rule_version + repository + budget + body_sha256)`，无需把整个 `ScreenInput` 序列化进 receipt。
4. 预算单位是**字符**，与现有 `max_chars_per_event=8000` 同一量纲；S2 若要按 token 定量，应在调用侧换算，不在本模块内引入 tokenizer。

---

## 11. S2 / S3 交付记录（`feat/issue38-s2-candidate-ledger`）

### 11.1 S2：候选台账

`retrieval/candidate_ledger.py`（纯函数 `build(bundle, root)`），产出 `candidate-ledger.json`。

| 项 | 实现 |
| --- | --- |
| 身份 | `github:pull:<repo>:<number>`，跨仓同号不合并（有测试） |
| 来源 | `query_ids` + `index_response_ids`，同一 PR 命中多页时并集（有测试） |
| 日期双轴 | `index_date ∈ {in,out,unknown}` / `detail_date ∈ {in,out,unmerged,invalid,absent}`，`date_state` 派生 |
| 五态 | `confirmed_in / confirmed_out / index_only_in / index_only_out / unresolved` |
| 八态 disposition | `confirmed_out / index_out_unverified / failed / screened_out / budget_stopped / retained / not_screened / date_unconfirmed` |
| 守恒 | 三条轴各自求和 = 候选数，写盘前校验；`CandidateEntry` validator 重算 `date_state` 与 `disposition` |
| 完整性 | `discovery_complete`（查询全 `complete` 且无读不出的响应）+ `unreadable_responses` |
| 持久化 | 写入 staging → manifest `files` 哈希 → `staging.rename()`；`replay_collection` 重算比对 |
| 兼容 | 旧归档无该文件不校验；`activity` 范围得到空台账 + 说明 |

不改 `complete_merge_discovery`：台账新增的是 `discovery_complete`，两者回答不同问题。

**为什么不能只写 JSON 文件**：manifest 只能证明字节未变。测试里删掉一行候选 *并* 修好三条计数 *并* 重算 manifest 哈希后，`read_ledger` 仍能通过校验——只有从搜索页重新推导才会发现。这正是"独立 JSON 文件不足以证明 Replay 完整性"的具体反例。

### 11.2 S3：报告清单接线

- `audit_inventory(collection, root)` → 全部候选（含 `index_only_out`），永不渲染。
- `merged_pr_inventory(...)` → 只排除 `confirmed_out` 与 `index_out_unverified`；`failed` / `budget_stopped` / `screened_out` 保留为 pending / excluded 行。
- 合并事件没有对应的 `confirmed_in` 台账行时抛错：同一份归档推出两个结论，说明归档坏了。

### 11.3 实测

| 归档 | 候选 | `confirmed_in` | `index_only_out` | 其它 |
| --- | ---: | ---: | ---: | ---: |
| vLLM 2026-11-03 | 100 | 69 | 31 | 0 |
| vLLM-Ascend 2026-11-03 | 53 | 53 | 0 | 0 |

69/53 与 `bundle.records` 完全一致；31 条从"coverage 里的一句话"变成 31 行带 `response_id` 的记录。

### 11.4 未做

S4（`ScreeningReceipt` 公共字段 + `screen_input` 接线）、S5（有界复核）未开始。`planning.py` 仍是 `body[:1800]`。

---

## 12. S3 修正与 S4 交付记录

### 12.1 只把已核实合入当作当日 PR

`merged_pr_inventory` 只返回 `date_state == confirmed_in`。其余候选进入 `report_diagnostics`，
第一字段是 `date_state`，理由以"日期未确认"或"日期已核实"开头。`daily.py` 把诊断写进
`pr-inventory.json` 的 `diagnostics`，并给 `snapshot.collection_notes` 追加一行汇总，因此
报告正文也能看到"另有 N 个候选未进入本日清单"。

筛选理由改从归档里的 `GitHubSource.screening_receipts` 取；外部 plan 只用于核对：
候选不在台账、回执缺失、verdict 不一致都直接报错。这样 `--collection` 独立出稿与
`run --collect` 走同一条判据。

台账加两条自证：`discovery_complete` 要求每个配置仓库都被扫过（split 父查询不算叶子）；
`candidate-ledger.json`、manifest 的 `files` 条目与 `candidate_ledger` 摘要三件套必须同时
存在或同时缺失，否则回放拒绝——删文件再删条目不能把新归档伪装成旧归档。

### 12.2 S4：屏幕输入与回执

| 项 | 实现 |
| --- | --- |
| 输入 | `prepare()` 的 segments（带 id/kind/offset/digest），替换 `body[:1800]` |
| 旧策略 | `input_policy="prefix1800"`，行与 wire 与旧代码逐字节一致，可作 A/B 对照臂 |
| 来源完整性 | `proven_source()`：缓存详情相等→`True`，严格前缀→`False`，其余→`None`（`source_unknown`） |
| 模型输出 | `object/action/consequence/gap + citations[{segment,quote}]` |
| 定位 | `resolve_citation()` 算 offset 与 sha256；引用无效不得排除 |
| 失败 | `outcome="failed"`，候选保留；只写 `.failed.json`，不写成功检查点 |
| 检查点 | 存模型原始答案，加载时重新校验；摘要含 rows/prompt/inference/RULE_VERSION |
| 回执 | `outcome` 与 `verdict` 正交；唯一自动排除 `judged + irrelevant` |

### 12.3 A/B 输入覆盖（实测，非估算）

| 夹具 | 正文 | 前缀发送 | 其中模板 | 选取后发送 | 其中模板 | 前缀看不到的正文 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| vllm/8424 | 1200 | 1200 | 1008 | 122 | 0 | 0 |
| vllm/9886 | 1200 | 1200 | 0 | 1138 | 0 | 0 |
| vllm/63419 | 1200 | 1200 | 325 | 845 | 0 | 0 |
| ascend/7057 | 1200 | 1200 | 0 | 1200 | 0 | 0 |
| ascend/20714 | 1186 | 1186 | 955 | 224 | 0 | 0 |
| ascend/20789 | 1118 | 1118 | 955 | 156 | 0 | 0 |
| 六份合计 | — | 7104 | **3243** | 3685 | **0** | 0 |
| 人工 long_prose | 1824 | 1800 | 0 | 1824 | 0 | 24 |
| 人工 mechanism_in_tail | 1958 | 1800 | 0 | 1958 | 0 | 158 |

结论只能说到这里：**真实抓取的 3243 字符模板不再进入模型输入（占六份前缀的 46%），
而前缀看不到的正文只出现在人工长文本（182 字符）**。现有归档全部 ≤1200 字符，因此
本表**不能**证明召回改善——它证明的是噪声与可定位性。召回必须等完整冻结日。

---

## 13. S5：有界按需取材（`feat/issue38-bounded-review`）

### 13.1 先复现：冷启动下排除在结构上不可能

`proven_source()` 需要一份**缓存里的 PR 详情**才能把来源判为 `complete`。首次跑某一天时缓存为空，
所以每个候选都是 `source_unknown`；#64 的材料门又规定不完整材料不得自动排除，于是：

| 观测（2026-11-03 抓取，vLLM） | 数值 |
| --- | --- |
| 计划内候选 | 69 |
| `material_state = source_unknown` | **69 / 69** |
| 一个"对所有 PR 都判 irrelevant"的桩模型，实际排除数 | **0** |
| 这些"本可排除"候选的 gap | 69 × `material_incomplete_for_exclusion` |
| 最终 `selected_records` | **69 / 69** |
| 采集网络请求 | **414**（69 detail + 69 timeline + 138 comments + 69 reviews + 69 commits） |
| 进入分析的记录 | 69 |

即：初筛在当前实现里**无法减少当日任何取材**，每天都按"全部合并 PR"付费。这不是模型质量问题，
是材料可得性问题。

### 13.2 机制

`operators/search/bounded_review.py`，只处理 `uncertain + judged` 且 gap 属于材料类（4 个）的候选：

| 级 | 动作 | 请求 | 适用 |
| --- | --- | --- | --- |
| L1 | 归档里已有 detail | 0（cache） | 复用历史/本轮 |
| L2 | `GET /repos/{r}/pulls/{n}` | 1 | 默认 |
| L3 | `GET /pulls/{n}/files`（分页） | 1..n | detail 仍无法判定 |

- 分批：`REVIEW_BATCH_ROWS=6`、`REVIEW_BATCH_CHARS=48000`；初筛也改成按字数+条数分批（`batch_rows`）。
- 预算：`max_candidates`（默认 40）、`max_requests`（60）、`max_seconds`（180）。耗尽即停，未复核者保持
  `selected`（显式待处理），不排除。
- 判定仍走同一个 `ModelScreen` 与同一个 `validate_screen`：排除必须 `judged + irrelevant` 且引用可定位。
- 回执用**复核材料**描述自己：`stage=bounded_review`、`attempt=2`（detail）/`3`（files）、
  `input_rule_version=screen-input-v1+detail|+files`、`input_sha256` 是复核行。
- 计划里保留 initial 与 review 两次判断（`plan["history"]`）。

**证据进归档**：`collect_github._archive_screening_evidence()` 对被复核排除的候选重新读取
detail（必要时 files）。正常流程走 `reuse_roots` 的缓存，**0 网络**；读不到则记为失败而不是留下
无法证明的排除。台账因此能核对复核引用：`candidate-ledger.build()` 用归档的 detail body /
`files_document(pages)` 重建文本，逐条比对 `document[start:end] == quote`。

副作用是好的：被排除候选现在有了已核实日期（`confirmed_in + screened_out`），而不是 `index_only_in`。

### 13.3 A/B/C（离线、固定代理，2026-11-03 抓取）

A = 旧输入（`body[:1800]`）+ 旧判定规则（`require_evidence=False`，无引用要求）；B = 当前 S4（分段输入 + 材料门，无复核）；
C = S4 + S5（`--review-limit 40`）。代理是确定性词表，**不是模型**，两臂收到同样材料时给同样答案。

| 仓库 | 臂 | 候选 | 选中 | 记录 | rel | irr | unc | 被门拦下 | 复核 | 排除 | 网络请求 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| vllm | A | 69 | 66 | 66 | 62 | 3 | 4 | – | – | – | 397 |
| vllm | B | 69 | 69 | 69 | 62 | 0 | 7 | 1 | – | – | **415** |
| vllm | C | 69 | 66 | 66 | 66 | 3 | 0 | 0 | 7 | 3 | 406 |
| ascend | A | 53 | 47 | 47 | 37 | 6 | 10 | – | – | – | 283 |
| ascend | B | 53 | 53 | 53 | 37 | 0 | 16 | 6 | – | – | **319** |
| ascend | C | 53 | 47 | 47 | 47 | 6 | 0 | 0 | 16 | 6 | 299 |

把"全部判 irrelevant"当上界（用来测量**排除能力**，不测准确率）：

| 臂 | 排除 | 选中 | 网络请求 |
| --- | ---: | ---: | ---: |
| A（无引用、不可审计） | 69 | 0 | 1 |
| B（材料门） | **0** | 69 | 415 |
| C（复核，limit 40） | 40 | 29 | **215** |
| C（复核，limit 200） | 69 | 0 | **70** |

结论必须分开说：

1. **能力**：B 连一个纯文档 PR 都排除不了；C 能，而且排除有可定位、可回放的依据。C 的排除集合与 A 相同
   （vllm 3、ascend 6），但 A 的依据是一段 1800 字符前缀上的无引用判断——正是 #64 要禁掉的东西。
2. **成本**：收益与**真正无关的比例**成正比。代理把 91% 判为 relevant 时，C 比 A 多花 9/16 个请求
   （复核开销），因为没什么可省的；全无关上界下 C 省 48%（limit 40）到 83%（limit 200）。
3. **不能宣称**：真实模型下这个比例是多少、召回是否下降、token 与延迟——**都没有测**。

### 13.4 仍未解决

- `review_limit=40` 是拍的：vLLM 当日 69 个候选里 29 个未复核。需要真实分布后定值，或按"剩余预算/候选比"自适应。
- 全部为 `uncertain` 的候选如果进入分析，PreparedInput 仍会带上 `uncertain` 回执；S5 不改变下游语义。
- `#63` 的跨组组合夹具在本栈与 #63 分支上都不存在（该分支只有一份 README），未运行。
- 真实 API、真实模型、人工标签：均未做。本节的每个数字都来自离线 fixture + MockTransport。
