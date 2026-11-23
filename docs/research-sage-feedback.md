# 研究查询的 SAGE 反馈图

研究查询的补查、PR 审稿修订、工具选读和研究综合修订，现由 SAGE 图逐动作调度。`ReaderSession` 与 `PRSession` 保存状态并返回下一动作，不在状态方法里调用下一动作。完整查询仍保留来源归档、引用校验、部分签署和失败降级。

关键词提取在建图前完成；图内从公开证据收集开始。入口为 `topics/query.py:run_query`，图构建在 `topics/agent_runtime.py`，控制状态在 `topics/feedback_controller.py`、`pr_session.py` 和 `reader_session.py`。

## 实际拓扑

运行时调用的是 SAGE `LocalEnvironment`、`from_future("research_feedback")` 与 `fill_future()`。首次输入和 future 通过 `connect()` 汇入 `GuardAction`，按动作名经过对应 filter 进入一个业务 Map。所有业务分支合流到 `FeedbackTransition`，其输出填回 future；`complete` 则进入 `CaptureResearch` 终结。

```text
QueryTermsSource ─┐
                 ├─ GuardAction ─ Select_<action> ─ 业务 Map ─┐
research_feedback┘                                          │
       ▲                                      FeedbackTransition
       └──────────────── fill_future ───────────────────────┘

GuardAction ─ Select_complete ─ CaptureResearch
```

当前图中有 **21 个业务节点**，另有 source、guard、filter、feedback 与 sink 等结构节点。21 不是模型调用次数，也不表示每次运行都会访问所有节点。较早的真实回放记录仍保留当时的 19 节点拓扑，后续新增 `RepairPRFields` 与 `WaitModel`；不能把新配置反写为旧样本已经运行过。

| 阶段 | 业务节点 |
| --- | --- |
| 收集与补查（4） | `CollectEvidence`、`AssessEvidence`、`PlanSupplement`、`FetchSupplement` |
| PR 处理（7） | `DraftPR`、`RepairPRFields`、`ReviewPR`、`RoutePR`、`PreparePRRevision`、`RevisePR`、`FinishPR` |
| 阶段交接（1） | `PrepareResearch` |
| 阅读与综合（9） | `PrepareReaderAttempt`、`DraftResearch`、`ReadEvidence`、`ValidateResearch`、`ReviewResearch`、`RouteResearch`、`ReviseResearch`、`FinishResearch`、`WaitModel` |

动作包 `ActionEnvelope` 不可变，携带下一动作与查询词；某分支修改会话后，不会让同一包被其他兄弟 filter 再次匹配。每个业务 Map 只执行一次 `controller.step(action)`，然后把结果交回 SAGE。不是 Map 内部通过 Python while 把整段业务跑完。

## 反馈如何发生

以下是允许的业务回路；每个箭头都需经实际 feedback/guard 分发，未列出中间结构节点。

- 初始材料不足：`AssessEvidence → PlanSupplement → FetchSupplement → AssessEvidence`。
- PR 审稿缺证：`ReviewPR → RoutePR → PlanSupplement → FetchSupplement → PreparePRRevision → RevisePR → ReviewPR`。
- PR 审稿需改稿：`ReviewPR → RoutePR → PreparePRRevision → RevisePR → ReviewPR`。
- PR 字段存在程序检测出的缺口时，先走 `DraftPR/RevisePR → RepairPRFields → ReviewPR`；修补批次或有据定性回退未完成时，`RepairPRFields` 经反馈重新进入下一次动作。
- 选读和补读归档：`DraftResearch → ReadEvidence → DraftResearch`。原生批工具请求逐个经过 `ReadEvidence`，可出现 `ReadEvidence → ReadEvidence`；该动作立即更新真实读取回执。
- 综合否决后的局部修订：`ReviewResearch → RouteResearch → ReviseResearch → ValidateResearch → ReviewResearch`。
- 格式失败且未形成草稿：返回路由后启动新 attempt；已有草稿时用字段补丁修订，复用已读材料与 `spanId`。
- 阅读模型收到 429：`RouteResearch → WaitModel → 原模型动作`；长等待分段通过 `WaitModel → WaitModel` 回流，不在一个节点里等待全部时长。

`FinishPR` 只交付已签署部分；`PrepareResearch` 将可用论文摘要与已签署 PR 来源交给阅读会话。`FinishResearch` 合并批准的综合与 PR 结果，再转 `complete`。没有通过的综合不冒充已完成稿件。

## 客户端与业务反馈的边界

阅读会话的 `DraftResearch`、`ReviewResearch`、`ReviseResearch` 各只调用一次 `LLMClient.complete`，且关闭客户端 429 自动重试；协议失败、原生工具降级、校验失败与修订均返回图调度。`ReadEvidence` 每次只执行一个实际工具调用。会话复用既有 harness 的来源隔离、参数检查、密钥检查、schema 校验与 trace。

429 不再耗掉新一次语义 attempt。`WaitModel` 每次只等待最多 5 秒，按 Retry-After（缺失时默认 2 秒）分段回流，等待结束后重试原动作。一个阅读会话最多允许 2 次限流重试；消息、草稿与当前阶段预算都保留，审稿和修订也不能重新建预算。过长 Retry-After、全局或阶段预算不足、持续限流或 5 次首次生成 HTTP 步骤耗尽时诚实收尾。`rateLimitRetries`、`modelRateLimits` 和等待原因保存在综合回执中。

PR 阶段仍复用原有分批处理和有限的 JSON/schema、引用合同校正；一个 PR 业务节点可处理多个批次，局部客户端也可能按既有预算做格式或限流重试。因此不能宣称整个图每个节点都严格只有一个 HTTP 请求。这里移入 SAGE 的是补证、审稿否决和业务修订的反馈控制，格式校正不被当成新一次业务审稿。

## 预算与模型

- 默认全查询总时限 **360 秒**，包括建图前关键词提取；PR/取证阶段有独立上限 `360×0.60=216` 秒，并受全局截止时间约束。阅读阶段只能使用剩余时间。
- 图最多调度 **160 个业务动作**。所有节点配置在图内不消耗这项次数，实际 dispatch 才计数。
- 首次取证和 PR 审稿触发的补查共用最多 **2 轮**；有 PR 判定时最多 **2 次**业务修订。
- 研究综合最多 **3 次**生成/修订 attempt，首次工具生成最多 **5 次**模型请求。首次阅读、定向修订、单次综合审稿分别上限 **85/65/35 秒**，均受剩余全局时间与 token 预算限制。
- 单个 `read_sources` 最多 **6 项**，同一阅读器累计最多 **12 项**。已有草稿的局部修订复用已读来源；不能凭摘要预览冒充实际工具阅读。

OpenCode Go 默认写作使用 `deepseek-v4.1-flash`，PR 与研究综合的独立审稿均默认使用 `deepseek-v4-pro`。`RESEARCH_MODEL` 控制写作模型，`RESEARCH_REVIEW_MODEL` 覆盖两阶段审稿模型；其他提供商的审稿默认沿用其配置模型。PR 审稿的选择顺序是环境变量、调用方显式设置的 `review` 角色模型、提供商默认值。阅读综合沿用原有环境变量/提供商默认选择，不额外提供该显式角色覆盖接口。审稿使用实际所选客户端配置与独立上下文，同时共享安全审计 trace；“独立”不是人工审稿或独立实验复现。

超时、步骤超限和工具预算耗尽会保留诊断并转入收尾；全局时间耗尽不能借新 attempt 刷新预算。`abort()` 标记终止，不再调用模型。

## 可核对的运行记录

`researchProcess.runtime` 的 `topology` 来自构建好的 SAGE transformations：包含节点、边和 `futureBinding`。`visits` 记录实际访问次数，`transitions` 在每个动作后记录下一动作及补查轮数、PR 修订轮数、reader attempt 和真实已读来源。`nativeFeedback: true` 是标记；真正证明反馈的是 future 绑定、回边与实际 transition/状态变化的组合。

已完成的 QuantFlashMLA 冻结回放：当时 19 节点配置的 SAGE 图运行 **55.676 秒、15 个业务步骤**；`DraftResearch` 访问 2 次，`ReadEvidence` 1 次，`FeedbackTransition` 15 次，`GuardAction` 16 次，sink 1 次。实际出现 `draft_research → read_evidence → draft_research`，已读来源由空变为两条 PR。首次综合审稿即通过，本样本没有触发补查或否决修订，不能用它宣称所有回路都已在真实模型运行中走过。

独立质量审查确认两条冻结来源与旧 `b893dcd` 阶段完全一致，关键机制、BF16/C8 比较臂、候选版本和未执行单测范围准确，阅读价值未实质退化；通过并保留 P3 实验细化建议。该次时长是运行观察，不是新旧速度提升的受控基准。

宽主题 KV Cache 冻结回放也已完成：当时 19 节点配置运行 **286.944 秒、29 个业务步骤**。实际有 1 轮补查、`ReviewPR` 3 次与 `RevisePR` 2 次；两个独立 `ReadEvidence` 动作把已读来源从 6 项增加到 11 项；首个综合被程序引用校验拒绝，经过 `ReviseResearch → ValidateResearch` 再审通过。24 项 PR 全部筛选，15 项直接相关中 13 项签署，另两项诚实标为仅材料、效果待核查。独立审查认为主要机制和阅读价值未退化，可交付，保留局部范围措辞等 P3 建议。

此前 ACL Graph 联网样本虽实际经过 PR 补查与修订，但阅读模型连续 429 导致综合未完成；这不是质量通过。它促成了 `WaitModel` 修复，该失败仍单列保留。

在量化方向修复前的 feedback-v2 中，ACL Graph 新联网查询以 **21 节点**配置完成：整项查询 **198.656 秒**，其中 SAGE 图 **198.466 秒、31 个业务步骤**。真实访问 `RepairPRFields` 6 次、`ReviewPR` 3 次、`RevisePR` 2 次，另有 1 轮补查；`DraftResearch` 2 次、`ReadEvidence` 1 次。13 项 PR 全部筛选，10 项直接相关中 7 项签署，另外 3 项保留材料并明确待核查。独立审查确认阅读综合只用了已签署来源，能指导作用域、ABI 与预算裁剪的阅读和验证，可交付。该样本的 PR 审稿仍使用旧版 Flash 配置，不能冒充 v3 的 Pro PR 审稿或操作方向检查已被验证。

该最终联网运行没有遇到 429，因此不能声称真实 API 的限流恢复已验证。分段等待、重入原模型动作及预算不刷新的验证来自 `MockTransport` 加真实 SAGE 图的测试；两类证据明确分开。

本机产物：QuantFlashMLA [报告](../outputs/feedback-validation/quantflashmla-replay/report.json)与[独立质量审查](../outputs/feedback-validation/quantflashmla-replay/quality-audit.json)；KV Cache [报告](../outputs/feedback-validation/kv-cache-replay/report.json)与[独立质量审查](../outputs/feedback-validation/kv-cache-replay/quality-audit.json)；ACL Graph 最终联网[报告](../outputs/feedback-validation/acl-graph-live-final/report.json)与[独立质量审查](../outputs/feedback-validation/acl-graph-live-final/quality-audit.json)。可提交的简洁[验证回执](quality-cases/research-sage-feedback-20261124/validation.json)只收录摘要、SHA、访问与关键边，不打包原始大篇输入。

首次公开 QuantFlashMLA 查询基于 `58b9563` 部署，21 节点图正常完成，真实读过两条已签署 PR，研究综合与比较臂抽查可用。但 PR #22115 的优化段把原文“量化完整 MLA query”写成“去量化”，因此该公开 v2 产物的功能验证通过，内容存在 P2，不能算可交付质量通过。

后续 `be1cecb` 修复增加同对象操作方向的保守检查。使用原公开错稿与原来源进行真实 SAGE 定向回放，未预改输入或注入人工修正：首次 Pro 仍错批通过，程序以 `pr_operation_direction_conflict` 拒绝后，图实际经过 `RoutePR → PreparePRRevision → RevisePR → ReviewPR`，Flash 将其改为“用共享 per-token/head descale 对完整 MLA 查询做量化”，Pro 再审通过。共 **13.753 秒、3 次真实 HTTP、9 个业务步骤**，有效检查为 false→true；独立定向审查确认该 P2 已清除。另一个仅加强提示的真实 Pro probe 仍漏检，故不能宣称纯模型解决了问题。

定向修复[记录](../outputs/feedback-validation/quant-direction-sage-repair-v3/result.json)与[独立审查](../outputs/feedback-validation/quant-direction-sage-repair-v3/quality-audit.json)，以及保留漏检的 [Pro probe](../outputs/feedback-validation/quant-direction-review-probe/result.json)均可核对。该回放只验证 PR 修复链，不替代新的公开全流程运行。修复版 `be1cecb` 已通过 Linux 检查并上线，新命名空间 ready/isolated，部署前已有 9 份报告哈希保持不变。旧 `58b9563` 是历史部署。

修复版首次公开 v3 查询耗时 **35.812 秒**，初稿 schema 校验失败后，格式校正耗尽同一单批预算；两条 PR 均保留为 pending/metadata_only，阅读器返回 `insufficient_evidence`，没有真实工具阅读或已批准综合。该次记录为 `bounded_model_schema_timeout`，不能算输出质量通过，也不是新方向检查触发。

随后未改报告或验收标准的公开重试成功：研究处理 **118.209 秒**（连同 HTTP 下载共 125.943 秒），SAGE 图 **118.163 秒、26 个步骤**，两条 PR 与研究综合均批准。`DraftResearch` 6 次、`ReadEvidence` 3 次、`PrepareReaderAttempt` 3 次，格式失败在图中路由后至第三次 attempt 才成功，不能说全部初稿一次通过。限定独立复查确认旧量化方向 P2 已消失，BF16/C8 的 28/30 对 29/30 及 167.2521 对 170.4117 tokens/s 比较臂正确；#21569 的 576 宽缓存和未执行运行时单测边界也准确。两项真实读取来源的长度与 SHA、8 条逐字引用均核对通过。此公开样本没有触发方向 guard，检测修复能力仍由前述真实错稿回放证明。仅保留局部重复“量化”的 P3 表达建议，可交付。查询后只读检查确认原有 9 份报告全部哈希不变，队列 11 项 complete、无 active，当前发布为 `be1cecb`。

公开重试[报告](../outputs/feedback-validation/public-quantflashmla-v3-retry-final/report.json)及[限定质量审查](../outputs/feedback-validation/public-quantflashmla-v3-retry-final/quality-audit.json)与首个 v3 失败样本分开保留。

修复版本地回归总计 **616 项：609 通过、7 跳过**（30.258 秒）；全仓 Ruff 通过，检查 372 文件。`be1cecb` Linux 检查 **820 项：817 通过、3 跳过**（24.921 秒），部署归档 SHA 见简洁回执。先前 `58b9563` 的 Linux 791 项检查单列为历史结果，不能冒充本次公开验收。

## 来源范围

公开检索范围仍为 arXiv 论文摘要，以及 vLLM/vLLM-Ascend PR 元数据和作者描述的有界摘录。工具读取的是本次归档材料，不是论文全文、代码 diff、评论或复现实验。`spanId` 绑定逐字原文；程序额外检查引用、特定大写标识、模型层数及常见测量数字口径。

新增 `operation_evidence` 只在 PR 审稿阶段覆核：来源明确写出操作方向，且来源与摘要能识别为同一 query、权重、KV、key 或 value 对象时，拦截肯定句中的量化/去量化反向表述；来源同时出现双向操作、对象不明或未提及时不作这一判定，否定表述也需区别。它不覆盖所有机制或整篇研究综合，不能证明技术解释总体正确。现有程序检查与模型审稿仍不能替代完整科学判断；反馈图的真实性与研究结论的证据强度需分别核对。
