# Issue #8 × main 集成审计（2026-11-04）

一次性的集成兼容性审计，不是新的长期契约。结论与现场都在这里；契约本身仍由
`docs/contracts/stages.md` 与 `docs/issue8-analysis-unit-contract.md` 表述。

## 1. 范围与方法

审计对象是三条堆叠分支与当前主线的三方合并：

```
main(c3c0cbd) ──┐
                ├── 合并 ──> test/issue8-main-integration-20261104
#28(888ff49) ───┘        (含 #22、#27)
```

三条分支与 main 的共同祖先是 `c7f770d`。Issue #8 在该点之后把"事件"换成"分析主题"，
#25/#26 在 main 上独立演进同一批文件（受保护正文、栏目分类、十章日报）。两侧都从同一
起点各改一遍，所以冲突不是文档搬家，而是同一接口的两种实现。

方法：

1. 在独立 worktree 中把 `origin/feat/issue8-arxiv-input` 三方合并进 `origin/main`；
2. 逐个冲突判定类型，能"组合"的不"选边"，无法组合的记录并升级；
3. 合并后用真实归档跑完整测试与算子示例，按失败簇定位缺陷；
4. 每个缺陷先写出可复现的失败，再改最小处，并回退验证测试确实会红。

## 2. 基线

| 对象 | SHA | 说明 |
| --- | --- | --- |
| `main` | `c3c0cbd` | 已含 #25、#26 |
| PR #22 `codex/issue8-analyze-events` | `2e437aaa` | Draft；相对 main 仅剩 `2e437aa` 一个提交 |
| PR #27 `feat/issue8-analysis-unit` | `a29d0686` | Draft；已用 merge commit 吸收 #22 |
| PR #28 `feat/issue8-arxiv-input` | `888ff49` | Draft；已用 merge commit 吸收 #27 |
| 共同祖先 | `c7f770d` | #24 合入 #22 后的头 |
| 验证分支 | `test/issue8-main-integration-20261104` @ `6703d7f` | 证据与回退点 |
| 候选分支 | `feat/issue8-integrated-candidate` @ `913d4d9` | 正式 Draft PR #30（base `main`） |

环境：Windows 11 + Git Bash，conda env `auto-research`，Python 3.12.16，pytest 9.1.1，
ruff 0.14.14，依赖按 `pyproject.toml`（`markdown-it-py==4.0.0` 及 `report` extras 需另行安装，
否则 6 个测试文件在收集期即报 `ModuleNotFoundError`）。

基线（未合并的 main）：`1959 passed, 3 skipped`，`ruff check` 与 `ruff format --check` 干净。

## 3. 冲突审计

七个文件、十三个冲突块。判定标准不是"Git 能否自动合并"，而是"合并后两侧语义是否都还在"。

| 文件 | main 侧 | PR 侧 | 类型 | 处理 |
| --- | --- | --- | --- | --- |
| `contracts/stages.py` | `events: list[RawEvent]`，新增 `evidence_as_of` | `events: list[InputEvent]` + `subjects` | 兼容性新增 | 组合：保留 `subjects` 并补回 `evidence_as_of` |
| `operators/search/events.py` | `plan_evidence(ids)` + 日内 cutoff | `_subjects()` + `plan_subject_evidence()` | 同接口、不同粒度 | 组合：按 subject 取材，同时把 `cutoff = self.as_of or cutoff` 与 `evidence_as_of` 写回 |
| `operators/analysis/analyze.py` | 逐事件 + 栏目分类 + 失败携带 `report_section` | `analysis_inputs()` 循环 + `_event_card` | **行为冲突** | 组合：循环按 subject，栏目分类下沉进卡片构造，赋值经 `attempt` 传出 |
| `agents/research.py`（6 块） | 度量段落整体成片 + 内联解析 + `_analyze` 返回卡片 | 段落切分 + `_resolve_extraction` + `_check_numbers`/`_event_analysis`/`_paper_analysis` | 同接口重叠 + **行为冲突**（切片粒度） | 采用 main 的度量段落切分（更保守，且 PR 侧未刻意不同），保留 PR 的函数拆分 |
| `agents/prompts/research_system.md` | #25 强化后的质量规则（测量句式、机制核对、截断不许补全） | subject 事件列表、base/head、diff 边界 | **实质提示词冲突** | 只增不删：保留 main 全文，改写首句描述新载荷，追加 PR 的两条 diff/归属规则 |
| `reporting.py` | `report_content` 重校验 + 事实栏 | subject 标题/URL + `_legacy_source_facts` | 兼容性新增 | 组合：重校验放进读取 `report_content` 的分支，标题/URL 统一读 `card.event` |
| `docs/operators/analysis/analyze-events.md` | 示例输出与维护段 | 一句话同步要求 | 纯文档 | 保留 main 正文 + PR 的同步要求，JSON 输出按真实示例重生成 |

需要负责人判断、本轮只记录不改的语义点：

1. **提示词合并**：`research_system.md` 现在同时承载 #25 的质量规则与 #28 的 subject/diff 规则。
   文本本身没有冲突主张，但它是 #9/#25 提示词负责人的资产，合并后的措辞应由其复核。
2. **主链粒度**：`PreparedInput` 同时保留 `events`（当天发生了什么）与 `subjects`（分析什么）。
   两套信息都在，但 `subjects` 才是卡片单位；若 Report/Review 仍按 `events` 计数，会重复计数。
3. **合并顺序建议已过期**：#28 说明里的"#22 → #27 → #28，#25 在此后 rebase"已经不成立——
   #25/#26 已在 main。可执行的顺序只有两种：按 #22→#27→#28 依次合并后解决与 main 的冲突
   （即本分支的成果），或直接合并 #28（其已包含前两者），再单独关闭 #22/#27。

## 4. 合并后暴露的缺陷

五个缺陷都不是任何单侧分支上的既有 bug：D1–D4 只在两侧合并后互相触达，D5 只在主题卡第一次
进入生产日报入口时出现。

### D1 论文材料在证据排序处崩溃

- 失败：`KeyError: 'paper_abstract'`（`_sort_key`），任何含 arXiv 材料的采集包在
  `SearchEvents` 即中断。
- 根因：main 为"提案/评论优先"加入 `_sort_key`，其分组表只覆盖当时的四种材料；
  #28 之后把 `paper_abstract` 加进 `EVIDENCE_KINDS` 白名单。白名单与顺序表各写一份，必然漂移。
- 修复：分组表补 `paper_abstract: 0`（与 `pr_body` 同组：都是主题自身的正文），
  并注明该表必须对 `EVIDENCE_KINDS` 全域成立。

### D2 v1 论文卡无法携带论文栏目

- 失败：`Value error, Classification conflicts with source kind`。
- 根因：`ReviewState.check_review_references` 只用 `origin.kind == "paper"` 判断来源，
  而 `origin` 只有 v2 卡才有；#28 的论文卡是 v1 卡 + `PaperSubject`。
- 修复：同时接受 `event` 为 `PaperEvent`/`PaperSubject`。这条规则的原意就是"栏目必须与来源相符"，
  不改判定方向，只让它对 v1 论文卡真正生效。

### D3 已发布卡片的受保护正文全部失效

- 失败：`report_content is stale for this event, analysis or evidence`
  （`examples/card-report/live/cards.jsonl` 三张归档卡全部无法加载）。
- 根因：`RawEvent` 新增 `source_type: Literal["github"] = "github"`。字段本身无害，但
  `report_input_digest` 对 `event` 整体做规范化 JSON 哈希，多一个键就换一个摘要，
  于是历史上所有带正文的卡片都被判为"正文与卡片不符"。
- 修复：摘要计算排除该兼容标签（对类型恒定、不含任何被保护的事实）。
  另一种"删字段"的修法会破坏依赖 `event.source_type` 的调用方，未采用。

### D4 失败检查点丢失已提出的栏目

- 失败：`test_body_failure_keeps_classification_in_durable_checkpoint[False/True]`，
  `failure["report_section"]` 为 `None`。
- 根因：合并时把 main 的内联循环抽成 `_event_card` 后，`assignment` 变成函数局部变量，
  分析阶段抛错时调用方拿不到它。
- 修复：由调用方传入 `attempt` 容器，卡片构造一旦提出栏目即写入，失败记录照旧取用。

### D5 主题卡无法进入十章日报

- 失败：`daily report failed at input (KeyError)`；`assemble-report` 无法读取任何
  Issue #8 卡片。
- 根因两处：`adapt_cards` 用 `raw.get("card_id", event["event_id"])` 取身份，而默认参数会被
  **急切求值**，即使 `card_id` 存在也会读 `event["event_id"]`；同时论文身份只从 v2 的
  `origin` 识别，`PaperSubject` 既无 `event_id` 也无 `repository/pr_number`。
- 修复：身份显式读取（论文按 `subject_type` 取 arXiv ID，PR 取仓库与编号），v2 分支未动。

D1–D3、D5 已用"先回退、再运行"确认对应测试确实变红（`KeyError: 'paper_abstract'`、
`source kind`、摘要不等、`failed at input (KeyError)`），D4 由 main 自带的两条测试在修复前直接失败。

## 5. 验证矩阵

三个测试文件、20 项。归档一律由真实适配器经 `save_collection` / `replay_collection` 产生，
断言对象是生产算子（含真实 Review 图与 `assemble-report`），不是复刻逻辑。

| 场景 | 覆盖测试 | 关键断言 |
| --- | --- | --- |
| GitHub 多事件 PR | `test_a_multi_event_pull_request_becomes_one_card_with_every_activity` | 一个 `PullRequestSubject`、活动事件与入选事件逐一对应、`base/head` 与选择原因明确、只出一张卡 |
| arXiv 论文 | `test_two_papers_become_two_pinned_subjects` | 两个独立 subject、版本固定为 `@v1`、不伪造 PR 字段 |
| Search → Analyze → Review | `test_a_subject_gap_blocks_review_once_and_clears_only_with_same_pr_evidence` | subject 级缺口按主题阻塞一次，不按活动重复 |
| Card → 十章日报 | `test_the_ten_chapter_report_places_a_paper_card_in_the_papers_section` | 论文进"十 论文"章，事实栏保留标识/版本/限制，不含 PR 措辞 |
| Failed / Escalated | `test_a_failed_subject_never_becomes_a_card_and_stays_out_of_the_report`、`test_an_escalated_subject_card_carries_no_verified_prose` | 失败不产卡、只落检查点；escalated 卡不进正文，`body is None` |
| 缺陷回归 | `test_every_evidence_kind_has_an_order_group`、`test_a_paper_card_may_only_carry_the_paper_placement`、`test_a_published_card_digest_ignores_the_compatibility_discriminator`、`test_a_paper_subject_uses_the_paper_classification_input` | D1–D3 与栏目载荷 |

`tests/test_issue8_gap_lifecycle.py`（6 项）把缺口送进真实 Review 图：

| 断言 | 测试 |
| --- | --- |
| 缺口卡的放行被拒，节点同时记录自己的证据判定 | `test_an_ungrounded_card_is_recorded_as_a_gap_and_never_auto_passed` |
| 同论文补查经真实 search 轮进入卡片，节点在**重分析后的卡**上重新判定，证据类意见消失 | `test_the_same_paper_backfill_is_re_judged_by_the_node_not_just_the_predicate` |
| 别的论文的证据被保留，但不会解除阻塞 | `test_another_papers_evidence_is_kept_but_never_clears_the_gap` |
| 空搜索不造证据、状态如实保留 | `test_a_search_that_finds_nothing_keeps_the_gap_and_its_real_outcome` |
| 预算耗尽以自己的 guard 原因终止 | `test_budget_exhaustion_stops_the_loop_with_its_own_reason` |
| 解除条件是"同 ID 且同归档版本"，比模块 docstring 的"同一论文 ID"更严格 | `test_the_clearing_rule_is_the_same_paper_at_the_same_archived_version` |

`tests/test_issue8_daily_report_chain.py`（4 项）把主题卡送进 `assemble-report`：

| 断言 | 测试 |
| --- | --- |
| PR 与论文各自进入所属章节，产出 Markdown + Word，work 身份、受保护正文、测量条件与限制保留 | `test_both_subject_kinds_reach_their_own_chapter_with_markdown_and_word` |
| escalated 卡只出现在 pending 与"待核实"，正文无其内容 | `test_an_escalated_card_is_reported_as_pending_and_kept_out_of_the_body` |
| 未确认栏目不被交付（不是静默丢弃） | `test_an_unconfirmed_placement_is_not_delivered` |
| 同一路径经 CLI `assemble-report` 得到相同结果 | `test_the_cli_entry_reports_the_same_result` |

一事一议的两条工程决议（都在本轮落地，不是待办）：

- **计数语义**：失败清单原有 `successful_events` 存的是**分析数**，在逐事件阶段两者相等，
  PR 聚合后会读成"选了 3 个、成功 1 个"。现改为 `selected_events` + `selected_analyses` +
  `successful_analyses`，一个名字一个含义；旧路径测试同步断言 3/2 而不是假装相等
  （`test_a_failed_analysis_manifest_separates_events_from_analyses`）。
- **补证后的判定**：测试不再停在 `completeness()` 谓词，而是断言真实节点在第 2 轮对重分析后的
  卡片重新出意见（证据类意见消失、内容类意见出现）。**刻意不断言 `passed`**：合成测试的重分析
  只有两句话，规则层判它无支撑是对的；为了凑绿而放松规则不在此列。

同时有两处既有测试因口径变化做了最小调整（不是放宽事实）：

- `tests/test_search_events.py::test_inline_review_survives_long_earlier_discussion`
  原本用 `events[0].event_id` 取证据；采集包证据现按 subject 记账，改为
  `analysis_inputs()[0].event_id`。
- `tests/test_arxiv_input_chain.py` 的两条模型测试依赖"每个 subject 恰好一次模型调用"；
  合并后每张卡多一次栏目分类调用，改为按载荷类型筛选分析调用，并让假模型一并回答分类请求，
  使真实分类路径被覆盖而不是被打成失败。

## 6. 结果

```
pytest                    2025 passed, 3 skipped（合并前 main 1959）
ruff check .              All checks passed
ruff format --check .     222 files already formatted
run_examples.py --all     exit 0
sage-daily demo --date 2026-11-06     Draft ready
compileall src tests examples scripts exit 0
git diff --check          clean
```

远端 CI：PR #30 的 ubuntu 3.11 / ubuntu 3.13 / windows 3.13 三平台全部 pass，结论以 PR 检查页上
**最新一次**运行为准（本文档自身也在该分支上，钉死 SHA 会立刻过期）。此前在 `913d4d9` 的三绿记录
只说明代码树通过，不作为最终结论。

CLI smoke：

| 命令 | 结果 |
| --- | --- |
| `demo --date 2026-11-06` | exit 0，生成 `report.md` |
| `demo --daily-report --report-layout inference-v1` | 卡与 `report.md` 已生成，随后在章节写作阶段停止：`SAGE_CODEX_API_KEY is missing`。属外部服务缺口，不是装配缺陷；离线装配由 `assemble-report --responses` 覆盖（见上节） |

`schemas/evidence-card-v1.schema.json` 与 `schemas/reviewed-batch-v1.schema.json` 重新生成：
`EvidenceCard.event` 由单一 `RawEvent` 变为 `InputEvent | AnalysisSubject`。

## 7. 三条 PR 的吸收路径

**先纠正一个直觉**：五个缺陷都只在"main × #28"的合并树上存在。`contracts/base.py`、
`daily_report/`、`agents/section.py` 等模块是 main 独有，`_sort_key`、`adapt_cards` 也在 main 一侧，
所以 #28 单独运行时根本走不到这些代码。已实测：把本分支的修复导出成补丁在 #28 树上
`git apply --check` **通过**，但应用后无法导入（补丁带入了 main 独有模块）。
**因此不存在"先 cherry-pick 到 #28"的路径**，吸收方式取决于 main 与 #28 怎么相遇。

两条可行路径：

**A. 按 #22 → #27 → #28 依次合并（#28 作者建议的顺序）**

前两次合并由 GitHub 自动完成；合并 #28 时会撞上第 3 节的 7 个文件，按该节的表逐项解析。
解析完成后仍需落实五个缺陷的修复，每处只有 1–6 行，位置见第 4 节：

| 缺陷 | 文件 | 改动 |
| --- | --- | --- |
| D1 | `operators/search/_initial_evidence.py` | 分组表补 `paper_abstract: 0` |
| D2 | `schemas.py` | `is_paper` 同时识别 `PaperEvent` / `PaperSubject` |
| D3 | `contracts/card_content.py` | 摘要排除 `source_type` |
| D4 | `operators/analysis/analyze.py` | 栏目赋值经 `attempt` 传出 |
| D5 | `daily_report/adapter.py` | 身份显式读取，补论文分支 |

**B. 直接取本分支的合并结果**

本分支就是"main + #28 + 修复"，合并提交 `30c1c41` 即合并现场；`9ba6b37`（D5 + 两组测试）
只改合并后才存在的文件，可在任何等价合并结果上 `git cherry-pick 9ba6b37`。
代价是本分支同时取代三条 Draft，需要三位负责人同意才可用。

无论哪条路径，测试文件（三个 `tests/test_issue8_*.py`）都只能在合并后的树上使用。

**需要负责人选择语义的三处**（本轮不替他们决定）：提示词合并文本、`subjects`/`events` 双计数、
已发布 schema 变宽。

## 8. 未解决与需签收

1. **已发布 schema 变宽**（上节两个文件）。消费方若按"`event` 一定是 RawEvent"取值会失败。
   需要 Review/Report 负责人确认是否接受，或要求另出 v2 schema。
2. **提示词合并**需 #9/#25 提示词负责人复核（第 3 节第 1 条）。
3. **`subjects` 与 `events` 并存**的双计数风险需 Report 组确认（第 3 节第 2 条）。
4. 真实 arXiv Atom 仍受 429 限制（#28 已记录），本轮未复测；真实 Qwen 端点本轮未调用。
5. 三条分支仍是 Draft，合并顺序与关闭策略需三位负责人共同决定（第 3 节第 3 条）。

## 9. 结论

**READY_FOR_COOPERATOR_REVIEW**：本轮补齐了两个测试缺口（Review 缺口生命周期、Subject → 卡片 →
十章日报），并发现、修复了 D5，全部有失败先行记录。集成在本地可合并、可运行、全绿；
分支不合并到 main，也不取代三条 Draft，只提供可复用的修复与测试。


## 10. 2026-11-04 P1 审查后修复

- `agents/search.py` 的 v1 `PaperEvent` / `PaperSubject` 原先被 `_origin` 提前判为 unsupported，真实 SearchAgent 无法注册论文工具。新增真实 SearchAgent + MockTransport 测试，修复前 PaperEvent 和 PaperSubject 均因没有 HTTP 请求失败；修复后固定版本 `paper_meta` 可达，包含有/无 cutoff，未固定版本在工具调用前失败。GitHub 和 v2 论文路径保持回归。
- `review/evidence_completeness.py` 原先用 `removesuffix`，无版本链接也能解除固定版本缺口。本轮先用无版本反例验证旧实现错误解除，再修复为同 arXiv ID、显式同版本、允许的 abs/pdf/html 路径及论文来源类型。无版本、异版本、异论文和伪造来源不解除。第 5 节原有“更严格”的描述只准确覆盖异版本，未覆盖无版本链接；以本节为准。
- 进一步审查发现 GitHub 补查 locator 的 PR 编号只做前缀匹配，`/pull/1extra` 会被误认为 PR 1；新增失败先行测试后加编号边界，并拒绝跨来源类型。
- 本次无 SAGE API Key，不声称真实模型、真实 Review 或最终日报验收；在线 arXiv 单次返回 HTTP 200 空结果及真实 Atom 离线回放见 `docs/issue8-live-validation-20261103.md`。合并/公共契约仍待相关负责人确认。

本轮候选树离线验证：`python -m pytest` **2033 passed / 3 skipped**；3 项跳过均因本机缺少未随仓库分发的用户日报 DOCX。`ruff check .`、`ruff format --check .`、`compileall`、`git diff --check`、全部算子示例和离线 demo 通过。`tests/test_issue8_daily_report_chain.py`、`test_issue8_main_integration.py`、`test_card_report_content.py` 合计 28 通过，覆盖合成 GitHub/论文的报告章节、Markdown/Word、待核实和 schema 兼容；不构成真实模型报告验收。最终 CI 以 PR 最新提交检查页为准。

本次算子文档与示例同步：`docs/operators/card-review/search-agent-node.md` 和 `review-agent-node.md` 已更新论文补查及缺口归属；`docs/contracts/stages.md` 与 `docs/issue8-analysis-unit-contract.md` 已更新版本语义。`examples/operators/run_examples.py` 和 `examples/operators/README.md` 的既有案例不变，全量示例通过；`docs/operators/README.md`、`docs/contributing/ownership.md`、`schemas/` 与相关 fixture 的结构未改，schema 回归通过。人员签收、真实模型/来源与报告验收仍待完成。
