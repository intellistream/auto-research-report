# 自纠错工作流：固定算子输入输出协议 v1.0

当前类型定义为 [contracts/research.py](../src/sage_vllm_daily/contracts/research.py)、[contracts/improvement.py](../src/sage_vllm_daily/contracts/improvement.py)；任务生成在 [retrieval/tasks.py](../src/sage_vllm_daily/retrieval/tasks.py)，决策参考实现在 [review/decision.py](../src/sage_vllm_daily/review/decision.py)，导出工具在 [devtools/export_contracts.py](../src/sage_vllm_daily/devtools/export_contracts.py)。旧 `workflow/` 只保留兼容导入；当前日报的实际阶段交接另见 [stages](contracts/stages.md)，不要将下表目标协议视作全部接入主链。

本协议依据 2026-10-28 已确认的架构。类型定义是唯一可执行真值；下表区分已实现能力和已冻结接口。固定模板意味着字段、语义和引用关系固定，示例内容不是生产数据。模型输出必须经过类型校验后才能进入下一算子。

项目实施顺序见 [项目计划](superpowers/plans/2026-10-28-self-correcting-workflow.md)。所有算子的输入/输出 JSON Schema 与可解析示例见 [模板索引](../examples/workflow/index.json)。可重新生成：

```bash
sage-daily export-workflow-contracts --output examples/workflow
```

## 算子总表

| 算子 | 固定输入 | 固定输出 | 本批次状态 |
|---|---|---|---|
| SourceRetrieval | RetrievalRequest | CollectionBundle | GitHub / arXiv 采集及 SAGE 独立链已实现；`run --collect` / `run --collection` 已把 GitHub PR 与版本化 arXiv 摘要接入首次分析 |
| PersistCollectionCheckpoint | CollectionBundle | CollectionCheckpoint | SAGE Map 已实现，保存后继续传递 |
| RequireComplete | CollectionCheckpoint | CollectionCheckpoint | SAGE Map 已实现；不完整时抛错，采集文件已保存 |
| BuildResearchTasks | CollectionBundle | TaskBatch | 聚合函数已实现；P2 接入研究子图 |
| Research | ResearchInput | AnalysisRevision | 类型与示例已实现；P2 接入模型 |
| Verify | VerifyInput | VerificationResult | 类型与示例已实现；P2 实现程序及语义核验 |
| DecideNextAction | DecisionInput | Decision | 确定性函数已实现；P2 接入循环 |
| PlanSupplement | SupplementInput | RetrievalTask | 类型与示例已实现；P2 实现计划生成 |
| TargetedRetrieval | RetrievalTask | SupplementResult | 类型与示例已实现；P2 接入定向材料获取 |
| ComposeReport | ReportInput | ReportDraft | 新协议已定义；P3 接入 v2，原 v1 渲染仍可运行 |
| ReportCheck | ReportCheckInput | ReportCheckResult | 类型与示例已实现；P3 实现汇总核查 |
| ProposeImprovement | FeedbackBatch | ChangeCandidate | P4 协议；不自动修改代码或提示词 |
| EvaluateCandidate | EvaluationInput | EvaluationResult | P4 协议；不宣称已有评测引擎 |
| PlanPromotion | PromotionInput | PromotionDecision | P4 协议；没有自动部署行为 |

CollectionReceipt 只结束 collect 模式、核对检查点哈希，没有业务输出，不属于研究协议算子。

## 公共规则

1. JSON 使用 UTF-8；列表产物使用 JSONL。所有类型禁止额外字段；未知字段必须升级协议，不能静默吞掉。
2. 请求、研究任务和分析版本使用 `schema_version=1.0`；采集包支持 `1.0` 和 `1.1`；嵌套的 `EvidenceCardV2.schema_version` 仍为 `2.0`。协议版本与内容 revision 是不同维度。
3. 时间必须带时区。Window 统一转换为 UTC 序列化；timezone 保留用户的日界解释。第一批次支持 UTC 和现代 Asia/Shanghai（UTC+8）。窗口为 `[start,end_exclusive)`。
4. PR/论文是 record；某次活动是 event；可变文本的一个抓取版本是 material。稳定对象 ID 不包含运行 ID，材料 ID 包含对象身份和内容 SHA-256。
5. 原文是数据，不能覆盖工作流配置、工具权限、预算、审核规则。凭据只从环境变量获取，不进入契约。
6. 核验通过表示本轮检查通过，最终报告仍为 `needs_review`。人工审核状态与模型核验状态分别记录。
7. 各轮版本追加保存；同一任务的 claim_id 保持语义身份，替换结论应记录 change_reason。不能靠重新编号隐藏原来的核验问题。

## SourceRetrieval：请求与采集包

`RetrievalRequest` 必填 window；sources 默认两个 GitHub 仓库。来源是判别联合类型：github 配置 repositories/credential_env，arxiv 配置 queries/categories。不能将论文塞进 PR 元数据。

```json
{
  "schema_version": "1.0",
  "window": {
    "start": "2026-10-23T16:00:00Z",
    "end_exclusive": "2026-10-24T16:00:00Z",
    "timezone": "Asia/Shanghai"
  },
  "sources": [{
    "source_type": "github",
    "repositories": ["vllm-project/vllm", "vllm-project/vllm-ascend"],
    "credential_env": "GITHUB_TOKEN"
  }],
  "budget": {
    "max_requests": 500,
    "max_pages": 200,
    "max_records": 1000,
    "max_raw_bytes": 104857600,
    "max_query_splits": 32,
    "max_elapsed_seconds": 900
  },
  "retry": {"max_attempts": 3, "timeout_seconds": 30, "base_delay_seconds": 1, "max_delay_seconds": 60}
}
```

第一批次固定采集全部支持的事件类型，没有标题关键词筛除或 event_kinds 子集配置；配置文件遇到不支持的字段会报错。标签无需进入运行真值，目录按窗口在指定时区的开始日期组织。

CollectionBundle 固定携带 request、run_id、started_at、finished_at、status、records、events、materials、discoveries、queries、raw_responses、failures、coverage_limitations、statistics、authentication_mode、collector_version。

- SourceRecord：record_id、source_type、canonical_url、title、content、content_temporality、observed_at、material_ids、判别联合 metadata。正文允许空字符串。
- SourceEvent：event_id、record_id、source_type、event_type、occurred_at、date_membership、time_basis、response_id、locator、material_ids、date_note。locator 为响应内 JSON pointer。第一批次只生成精确对象时间或带 uncertain 的提交候选；不编造缺失时间。
- Material：material_id、record_id、object_id、kind、url、created_at、updated_at、captured_at、content、sha256、response_id、locator、temporality。同一对象同一更新时间下的内容冲突导致 partial。
- Discovery：record_id、query_ids、resolution。未成功抓取的候选允许只有 record_id；成功候选必须能引用 records。
- 查询 trace 由 source_type 区分：GitHub 保存仓库、限定符、窗口、拆分树及分页；arXiv 保存表达式、偏移、总数和窗口外计数。1.1 的 SourceOutcome 逐来源记录状态、范围和预算使用。
- RawResponse：response_id（请求尝试身份）、method、url、captured_at、status_code、允许列表内的响应头、body_sha256、body_bytes、error。相同正文只保存一个 blob，但请求尝试不合并。
- Failure：source_type、scope、code、message、response_id。scope 可以是查询 ID、对象 ID 或具体端点，支持定位失败范围。

`complete` 表示指定计划无已检测到的缺页、错误或预算截断；不能证明历史绝对全量。`partial` 表示有可靠完成的范围或有效记录但仍有失败；`failed` 表示没有可靠完成范围。发现结果为空与没有窗口内可证实事件也必须分别表达。

历史补采的 updated 查询从窗口开始扩展至采集开始；created/merged/closed 查询覆盖目标范围。本地按半开区间过滤。Search 同一次分页 total_count 变化、去重条数与总数不符都会记为 partial。查询超过 1000 条或 incomplete_results 会按秒拆分，无法拆分则保留失败范围。

有日期依据的 opened、merged、closed、reopened、评论创建/编辑、评审提交及 review comment 创建/编辑可进入研究任务。commit author/committer 时间只能证明 commit 自身时间，默认 `uncertain`，不视作 PR 的准确推送时间。timeline 提供精确强推事件时另行保留。合并引起的同一时刻关闭不重复计入。

## 检查点与研究任务

CollectionCheckpoint = collection + artifact_directory + manifest_sha256。归档按 `.pending` 写入，完成后改名；业务 partial 也形成完整审计包。磁盘错误或进程被中断可能留下 `.pending`，不能视作完成。

TaskBatch = collection_run_id + tasks + excluded_record_ids。ResearchTask = task_id + record_id + event_ids + material_ids + window + questions + max_rounds。task_id 由 record_id 和规范化窗口生成，同一 PR 的多项活动聚合成一项任务。只有 uncertain 活动的实体保留在采集包，不进入当天正常研究任务。

当前日报没有接入上述 `BuildResearchTasks` 协议，而是在 [stages](contracts/stages.md) 中由 `SearchEvents` 生成等价粒度的 `PullRequestSubject`：同批次同PR一张卡，保留event_ids并明确base/head与patch覆盖。两套结构不得互称已经完全替换。

P2 将通过 `RequireComplete → BuildResearchTasks` 接线。不完整采集的材料可人工排查，但不直接生成正常日报。

## Research 与 Verify

ResearchInput = task + materials + previous（可空）+ feedback（可空）。previous 与 feedback 必须属于本任务和同一分析版本。

AnalysisRevision = task_id + revision + previous_revision + card + claim_ids + change_reason。card 直接使用 v2 证据契约；claim_ids 将 `/problem`、`/mechanism/0`、`/effects/0` 等路径映射到稳定结论 ID。第二轮及以后必须指向上一 revision 并给出修改原因。

VerifyInput = task + analysis + materials。核验器必须同时读取原文与分析，不只复述摘要。程序核验先检查引用/哈希、日期、指标方向及算术；语义审查检查推论范围和实验条件。

VerificationResult = task_id + analysis_revision + verdict + findings + checks_executed + reviewer_version。每个 finding 包含 finding_id、claim_id、category、severity、evidence_ids、reason、suggested_action、resolution_criteria。

verdict 为 pass / needs_revision / needs_evidence / unresolved；pass 不允许 blocking findings。severity 区分 blocking 与 warning。正文缺实验结果可以保留明确未知，不等于必须虚构数字使审查通过。

## 决策与补查

DecisionInput = review + round + max_rounds + remaining_requests + remaining_tokens + repeated_findings_without_progress。round=0 是首次分析，默认最多两轮纠错。控制器优先处理 pass、明确人工问题，然后检查轮次/预算/无进展，决定 accept / revise / retrieve / unresolved / human_review。

Decision = task_id + analysis_revision + action + finding_ids + reason。

SupplementInput = task + review + decision；只有同版本 retrieve 决策可以生成补查计划。

RetrievalTask = retrieval_id + task_id + finding_ids + record_id + question + material_kinds + target_revision + historical_cutoff + max_requests + resolution_criteria。P2 应根据对象身份构造允许的 API 请求，不执行模型随意生成的 URL 或 shell 命令。

SupplementResult = retrieval_id + task_id + status + materials + notes + requests_used。status 为 found / not_found / partial / failed。not_found 是正常结果；补证可查背景材料，但不改变原始目标事件窗口。截止时间之后材料必须保留其观察时间与用途。

## 报告

ReportInput = run_id + window + items（ReviewedAnalysis）+ coverage_limitations。ReviewedAnalysis 同时绑定 analysis、review、decision，拒绝过期审查和未知 claim_id。

ReportDraft = run_id + markdown + included_task_ids + unresolved_task_ids + review_status。ComposeReport 不得把 unresolved 事项写成确定收益。

ReportCheckInput = draft + source；ReportCheckResult = run_id + passed + issues。报告级检查负责跨条目重复、数字漂移、遗漏限制和渲染引入的无依据结论。

## 运行追踪与系统更新

StepTrace 协议包含 run/task/step 身份、operator/operator_version、policy_version、prompt_version、model、起止时间、输入输出 ArtifactRef、状态、error_code、请求/token 使用量。ArtifactRef 固定为 artifact_id + path + sha256。本批次采集使用请求账本；模型步骤追踪在 P2 写入。

FeedbackBatch 包含 baseline_version、运行 traces 和人工核验案例引用。ProposeImprovement 输出 ChangeCandidate：候选与基线版本、改动组件、补丁/配置文件引用、触发案例和改进假设。

EvaluationInput 绑定 candidate、dataset、dataset_role、evidence_manifest、rubric 和评测预算；EvaluationResult 保存相同版本/数据集、案例数、基线和候选的同名指标、阈值结果与失败项。基准、材料、评分规则都要固定版本。

PromotionInput 必须使用 holdout 评测且与当前基线和候选版本一致；开发集分数不能直接用于晋升。PromotionDecision 的动作限定 reject / needs_review / canary，并记录 rollback_version。该对象是发布建议，不能冒充已部署状态。

P4 的真实自动更新还需要评测执行器、独立保留集、试运行记录和版本切换实现。本批次仅固定边界与校验规则。

## 使用与兼容

```bash
# 默认两个仓库；无需模型密钥。GitHub token 可放 GITHUB_TOKEN。
sage-daily collect --date 2026-10-27 --output collections

# 输入精确窗口并设置预算。到达预算时保留 partial 产物，退出码 2。
sage-daily collect --start 2026-10-28T01:00:00Z --end 2026-10-28T02:00:00Z --max-requests 50 --max-records 4

# 复核清单与原始响应哈希，重新执行规范化，全程离线。
sage-daily replay-collection --input collections/2026-10-28/collect-RUN_ID

# 使用保存的精确配置重采（会重新联网，不等于离线回放）。
sage-daily collect --config examples/workflow/RetrievalRequest.example.json --output collections
```

归档目录包含 collection.json、request.json、records/events/materials/discoveries/queries/failures.jsonl、raw/index.jsonl、raw/sha256/*.json、snapshot-v1.json 和 manifest.json。原始材料默认忽略，不自动提交仓库。

`replay-collection` 是归档完整性验证 + 原始响应重新规范化，不模拟 HTTP 时延、重试调度或重新调用模型。回放保留原 observed_at/captured_at；发现规范化结果不同会失败。

归档内的 snapshot-v1.json 仍是旧兼容投影，只包含确定窗口内的 GitHub 事件；日报从完整 CollectionBundle 进入 `SearchEvents` 时使用另一层强类型投影，额外保留版本化 arXiv 论文事件。两者都不能替代原始采集包和 v2 研究协议，也不能声称所有 Material 已可无损转换成 SourceSnapshot。

## 验证命令

```bash
python -m pytest
python -m ruff check .
python -m ruff format --check .
sage-daily demo --date 2026-10-24
```

CI 全部离线。真实采样结果另见 [真实采集验证记录](retrieval-validation-20261028.md)。
