# Issue #8 联合验收记录（2026-11-03）

本记录区分“代码与归档可复验”“真实外部来源成功”和“模型质量人工签收”。`complete` 只表示声明的采集计划完成，不表示来源历史绝对完整；失败或 partial 运行不得当作无更新。

## 真实 GitHub 与 patch

- 完整采集：`collections/live-issue8-github-current/20261103T044737Z`。10 分钟窗口内得到 11 个 PR、14 个事件、53 份材料，其中 11 份为 GitHub files API 返回的 code diff；无 failure，保存后通过离线 replay。
- 单卡/Qwen 样本：`collections/live-issue8-qwen-sample/20261103T044410Z`。只包含 vLLM PR #65036 的 merged 事件，归档一份 3 文件 patch；同批次只生成 `github:pull:vllm-project/vllm:65036` 一张卡。
- 样本分析版本：base `b2a9480dc7aa2e8e6aacd09df1a375c34c55f5b5`，head `ed6d358003702fda8ffb7fdcf7dec36176ce840f`，选择规则 `latest_admissible_archived_diff`。
- 完整采集 manifest SHA-256：`af0b2b0e4bf09a78f35ca9435c58b14bc16701e89ed24eb5e6e3ca2edbcc28b8`；Qwen 样本 manifest SHA-256：`7bf984e67a5414b736ddacee35266dea459290d114897ad0dcb96317182b2321`。

历史 cutoff 另有一份 partial 归档 `collections/live-issue8-github/2026-10-22/complete`：两个 PR 的当前响应包含 cutoff 之后的变化，被规范化器以 `invalid_source_shape` 拒绝。该结果作为失败路径，不作为历史证据成功样本。

## 真实 arXiv 与混合来源

- 官方 Atom 接口实跑归档：`collections/live-issue8-arxiv/20261103T044852Z`，查询真实论文 `2610.31034`，结果为 `failed/rate_limited`，0 record。manifest SHA-256：`68752611f06fd9d362cb14cbc64a3ee8b7879f9d18bc8e9828a8ca1a29d28853`。
- 此前双来源实跑 `collections/live-issue8-mixed/2026-10-22/collect-383b370f789c` 为 partial，不能签收为真实 mixed success。
- 因此本轮不声称“真实 arXiv 成功”或“真实双来源 complete”。arXiv 成功、混合来源、更新晚于 cutoff、未固定版本、旧快照兼容均由真实适配器配合归档 Atom/JSON 字节的自动化测试覆盖；待限流解除后仍需复跑一份真实 complete 归档。

## Qwen 输出与人工对照

- 模型：`Qwen/Qwen3.5-35B-A3B`，A100 endpoint；成功运行目录：`outputs/live-issue8-qwen-github/2026-11-03/live-aa2e4eb40795`，manifest SHA-256：`36465a3093b755bc37c791e69288639564f91e1704270db66003ba529d1976d8`。
- 首次真实运行暴露自由抄写的 quote 不能逐字定位。与 PR #25 commit `558d7dd` 的共享方案对齐后，模型只选择 evidence span ID，程序回填原始引用；公开 `Analysis` 契约不增加第二套引用模型。
- 第二次运行暴露整段 diff 引用中的 SHA 被数字扫描误当成模型声明。数字边界现只扫描模型生成的事实字段，逐字引用继续单独校验；性能数字仍必须来自证据正文，arXiv ID、版本和时间戳仍不能证明性能。

人工逐项核对成功输出：

| 项目 | 结论 | 对照依据 |
| --- | --- | --- |
| 问题 | 通过 | 正确识别首个 streaming usage chunk 缺少 prompt cache split；未把 PR 状态当机制。 |
| 机制 | 通过 | 与 `serving.py` hunk 一致：首块调用 `_make_prompt_tokens_details` 并传入 cache read/create 计数。 |
| 测量数值 | 通过 | `performance_summary=null`；没有把测试常量、行号或 SHA 写成性能收益。 |
| 实验条件 | 通过但待 Review | 明确只有 correctness/diff 证据，未声称端到端复现；局限项偏保守。 |
| 引用 | 通过 | 卡片引用由程序从已交付 diff span 回填，逐字存在于 material；未引用 ID/时间戳。 |

本次以 `--no-review` 验证首次分析边界，所以成功草稿保持 `needs_review`，不得视为团队放行。真实 arXiv 的模型质量人工对照仍待官方接口成功后补签。

## 合并与签收边界

- PR #22：PR 聚合、明确 base/head 与真实 patch。
- PR #27：统一 `PullRequestSubject` / `PaperSubject`，移除 `AnalysisUnit`、`card.unit`、`card.events` 平行模型。
- PR #28：arXiv、混合输入、Review/Report 统一主链及本记录中的事实边界修复。
- 正确合并顺序为 #22 → #27 → #28。PR #25 与 Research/Review/Prompt 有共享代码，已同步其 span-ID 初次分析方案；其余编辑链改动应在上述主链合并后 rebase，不应整包并入 #28。
- Review/Report 负责人签收、真实 arXiv complete 复跑、最终 CI 和 Issue #8 清单更新仍是合并 main 前的外部 gate；本分支不能代替负责人确认。


## 2026-11-04 有界补充验证

当前进程、用户及机器环境均未设置 `SAGE_CODEX_API_KEY`；没有执行认证、模型可用性、结构化输出或真实模型调用，`LOCAL_API_READY=BLOCKED`。未记录或输出密钥。

执行一次 arXiv 来源 SAGE 采集：`--date 2026-10-21 --query 'id:2610.31034' --page-size 1 --max-requests 1 --max-pages 1 --max-records 1 --max-elapsed-seconds 30`。归档 `collections/live-issue8-feasibility-20261104/2026-10-21/collect-15210f8811ab`：2026-11-04 14:38:21 UTC 一次请求 HTTP 200，查询 total=0，0 record/0 event，来源与采集状态 complete；完整归档离线回放通过。这只证明本查询范围成功返回空结果，不证明 ID 查询规划正确、论文样本存在、真实论文分析或双来源 complete。未进行第二次请求。此前文中指定的真实 GitHub 和 arXiv 归档在本 worktree 与主工作区未找到。

该真实请求的采集开始和结束时间分别为 `2026-11-04T14:38:20.467534Z` 和 `2026-11-04T14:38:21.720303Z`，共 1 次请求、1 页、801 raw bytes；manifest SHA-256 `2b4ed09df33e3f073f8a9e0044e3cf8512e330776c78f4462e3943da42e488b7`。这次没有模型调用，故无模型 token 数。

另用仓库记录的真实 Atom fixture `tests/fixtures/arxiv/2407.08608v2.atom.xml`，通过 MockTransport 运行正式来源适配器、保存并回放，得到 1 record / 1 event、`arxiv:2407.08608@v2`，状态 complete；归档 `collections/offline-real-atom-20261104/81a6a67a9596`，manifest SHA-256 `4d4ce3bbf9e814c99c2999906608ee3090f8343af3c9ffe8523a58e4f7034dd2`。这是**离线夹具回放**，请求 URL 是本次模拟采集生成的，不能称为在线检索成功或历史首版摘要。

仓库内 `docs/quality-cases/agent-report-integration-20261104/artifacts.json.gz` 的压缩包哈希及 49 个所列文件哈希在本轮逐项核对通过，包含历史 snapshot、Card、Markdown 和 Word；它们是之前的真实运行产物，不是本轮真实模型执行，也不代表新增事实核验。
