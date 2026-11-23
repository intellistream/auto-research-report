# 研究查询 API

查询接收自定义研究关键词和时间范围。HTML 和 PDF 先介绍近期 PR，按日报的「问题、优化方法、效果与边界」组织。随后列出相关论文和有据可查的 Research Gap。报告注明日期范围、来源和影响结论的局限。研究缺口是本次证据下的待验证问题。

## 检索范围

- 时间范围按北京时间自然日计算，截至本任务开始检索的时刻。
- 论文来自公开的 arXiv 预印本。每轮按首次提交时间读取一页，最多检查 24 篇，优先保留标题匹配，依据为摘要和元数据。
- PR 来自 `vllm-project/vllm` 与 `vllm-project/vllm-ascend` 的公开 GitHub 搜索。每个关键词在每仓按更新时间读取一页，最多检查 24 条。每轮每仓保留最多 12 条匹配候选，补查结果会合并去重。标题或描述须包含检索词。时间线记录近期创建、更新、关闭或合入事件及当前状态。GitHub 更新时间也可能来自元数据编辑。
- 审计 JSON 保留实际使用的关键词和各来源的可用性。来源返回不完整、样本超限或有请求失败时，报告简要标注覆盖边界。进入报告的全部 PR 逐条筛选，论文综合最多使用 6 篇摘要。

## PR 筛选和总结

每条检索样本保留一个相关性判定及理由。直接改变或明确验证查询方向相关机制的 PR 按日报的三段写法总结。只在背景、既有能力或测试配置中提到关键词的 PR 附简短理由。同仓两个候选均直接相关，且后续 PR 标题明确说明承接旧 PR 时，同一变更只总结一次。PR 长描述按查询匹配和作者测试结果选取摘录，原文链接随条目提供。没有测量依据时，在「效果与边界」标注实际测试覆盖与待验证范围。

`prCoverage` 报告已收录、已筛选、直接相关、已总结和待处理的数量。筛选和 PR 审稿均分批执行，共享该任务的总时限。相关性筛选或审稿未完成的条目显式列为待处理。这类报告可供查看，后续相同查询会重新处理。

## 补查和审稿

首次检索找到可用的 PR 摘录后即可开始写稿。确需补证时，补查模型用尚未搜过的简短机制名或技术别名查找证据，程序继续查询同一组公开来源并去重。审稿发现实质证据缺口时才使用剩余的补查额度，两处共用最多两轮。原 PR 未报告的效果直接标注在边界中。系统先检查引用 ID，再用单独的审稿调用核对 PR 总结和 Research Gap 与摘录之间的关系；有 PR 判定时最多修订两次。随后通过工具选读归档材料，生成机制解释、借鉴前提和阅读路线，研究综合最多生成或修订三次，须通过独立审稿才交付。模型未完成核查时，报告提供已签署内容、原始材料和相应的覆盖局限。

补查、字段修复、阅读、审稿、修订和限流等待分别由 SAGE 节点执行，反馈通过原生 future 回边调度。JSON 的 `researchProcess.runtime` 保留实际拓扑、节点访问次数和逐步转移，`researchSynthesis` 保留已读来源和研究综合的审稿结果。算法架构和预算详见 [SAGE 反馈图](research-sage-feedback.md)。

JSON 报告的 `prProgress` 包含 PR 来源和三段总结。检索与生成记录在 JSON 中保留。`researchProcess` 记录关键词、实际请求、新增来源和终止原因。`review.checks` 按轮记录逐条 PR、引用和 Research Gap 的审查结果，`review.publicationCitationCheck` 对交付内容记录最后一次引用核对。单条 PR 的数值核对和审稿结果独立处理，已确认的内容可以在部分完成的报告中交付。写稿和审稿响应校验失败时，可在该步骤的时间预算内校正一次，`review.diagnostics` 只保留错误类型和校验位置。只有本次来源可用、筛选与直接相关摘要齐全且审稿通过的报告才参与一小时复用。

## 本地运行

在后端仓库运行。安装 `.[api]` 启用 API 和 PDF 渲染依赖。Linux 可用 `TOPIC_PDF_FONT` 指定中文 TrueType 字体。

```powershell
python -m pip install -e ".[api]"
python -m uvicorn sage_vllm_daily.topics.api:app --host 127.0.0.1 --port 8765
```

通过环境变量设置 `GITHUB_TOKEN` 可提高 GitHub 搜索配额。配置 `LONGCAT_API_KEY` 启用模型综合。已有 OpenCode Go 配置也可设置 `RESEARCH_MODEL_BACKEND=opencode-go` 和 `OPENCODE_GO_API_KEY`。凭据仅在服务端读取。来源或模型暂不可用时，报告保留已成功收集的材料并说明缺失。缺少中文 PDF 字体或 PDF 生成失败时，任务仍可提供 HTML。

在网站仓库运行，再打开 `http://127.0.0.1:5178/#/research`。

```powershell
npm ci
$env:RESEARCH_API_PROXY = 'http://127.0.0.1:8765'
npm run dev -- --host 127.0.0.1 --port 5178
```

## 接口

1. `POST /api/research/jobs` 以 `application/json` 提交 `{"query":"KV cache","days":30}`。查询长度 2–120 字符，`days` 取 7–365，省略为 30 天。成功返回 HTTP 202、任务 ID 和状态，`Location` 指向轮询地址。
2. `GET /api/research/jobs/{id}` 返回 `queued`、`running`、`complete` 或 `failed`。运行时 `stage` 可为 `searching`、`supplementing_1`、`supplementing_2`、`synthesizing`、`reviewing`、`revising` 或 `rendering`。可选 `stageHistory` 按顺序记录实际开始的阶段，可包含审稿退回补查后的重复步骤。任务完成后可通过 `reviewStatus` 读取审稿结果。失败时通过 `error` 返回简要原因。
3. 完成后读取 `report.html`、可选的 `report.pdf` 和 `report.json` 字段。将 `?download=1` 附加到报告 URL 可下载文件。JSON 保留检索范围、证据摘录、来源引用和生成模型。
4. `GET /api/research/jobs?limit=20&offset=0` 分页查看组内查询历史。`DELETE /api/research/jobs/{id}` 删除已结束任务及其报告，成功返回 HTTP 204。
5. `GET /healthz` 检查 HTTP 服务，`GET /readyz` 检查数据库和任务处理线程。

服务启动后可访问 `http://127.0.0.1:8765/docs` 查看接口。队列最多接收 4 项未结束任务，每小时最多创建 30 项新任务，超出时返回 HTTP 429 和 `Retry-After`。通过 `RESEARCH_DATA_DIR` 指定持久目录。默认保留报告 30 天、最多 1,000 项，清理时只移除已结束任务。服务重启后可继续查看已完成的报告，尚未运行的任务继续排队，被中断的任务标为可重新提交。

提交时可带 `Idempotency-Key` 请求头。相同键与参数复用原任务，相同键与不同参数返回 HTTP 409。同日、相同研究方向与模型配置、来源均可用的成功报告可在一小时内复用，响应的 `cached` 显示是否命中。需要重新取材时提交 `"force_refresh":true`。报告展示原始检索时间。

## 接入网站

同源部署时，将网站请求的 `/api/research/` 转发到 API 服务。GitHub Pages 提供静态前端，查询服务需单独运行。跨域接入时，将网站仓库的 Actions 变量 `VITE_RESEARCH_API_BASE` 设置为 HTTPS API 地址。在 API 服务设置 `RESEARCH_ALLOWED_ORIGINS` 为精确的网站源（协议、域名及可选端口，多个用逗号分隔）。

单个服务进程中的工作线程处理持久队列，运行一个 Uvicorn worker。向公开站点提供服务时，在 API 网关限制 `POST /api/research/jobs` 的请求频率，避免占满任务队列或耗尽检索和模型额度。查询请求会发送到检索服务，启用模型综合时还会发送给配置的模型服务。

公开网站使用独立实例，设置 `RESEARCH_PUBLIC_MODE=1`，并显式配置绝对路径的 `RESEARCH_DATA_DIR`。该目录必须用于新建公开数据库，不能复制组内数据库。程序持久记录数据库的内部或公开用途，拒绝跨模式打开；已有未标记的数据库只允许以默认内部模式启动。

公开模式保留提交、UUID 单任务状态及 HTML/PDF/JSON 下载，关闭组内历史列表、删除接口和 OpenAPI 文档。每次提交建立独立任务，不共享缓存、排队任务或 `Idempotency-Key`；带该请求头返回 422。公开队列最多 2 项未结束任务，每小时全局最多创建 10 项新任务，限额保存在独立数据库中。精确 CORS 来源仍须设置为公开网站的 HTTPS 源。

随机任务链接具有查看报告的权限，持有链接的人可以读取该任务。公开网站应说明查询会交给公开检索与配置的模型服务处理。公开模式不提供账号或个人历史，报告按默认 30 天和最多 1,000 项的保留规则清理。

组内服务器的安装、进程守护和恢复步骤见[服务器部署与研究记忆](research-query-server.md)。
