# 研究查询 API

查询接收自定义研究关键词和时间范围。HTML 和 PDF 报告包含检索区间、来源覆盖、论文、PR 和研究缺口。研究缺口是基于本次证据的候选问题，报告保留来源、覆盖限制和可验证的后续问题。

## 检索范围

- 时间范围按北京时间自然日计算，截至本任务开始检索的时刻。
- 论文来自公开的 arXiv 预印本。按首次提交时间读取一页，最多检查 24 篇，收录至多 12 篇，优先保留标题匹配，依据为摘要和元数据。
- PR 来自 `vllm-project/vllm` 与 `vllm-project/vllm-ascend` 的公开 GitHub 搜索。每个关键词在每仓按更新时间读取一页，最多检查 24 条。标题或描述须包含检索词，每仓收录至多 12 条。时间线记录近期创建、更新、关闭或合入事件及当前状态。GitHub 更新时间也可能来自元数据编辑。
- 报告显示实际使用的关键词和各来源的可用性。来源返回不完整、样本超限或有请求失败时，报告标注覆盖边界。模型综合每个来源使用至多 6 条摘录。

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
2. `GET /api/research/jobs/{id}` 返回 `queued`、`running`、`complete` 或 `failed`。运行时随状态返回检索、综合或渲染阶段。失败时通过 `error` 返回简要原因。
3. 完成后读取 `report.html`、可选的 `report.pdf` 和 `report.json` 字段。将 `?download=1` 附加到报告 URL 可下载文件。JSON 保留检索范围、证据摘录、来源引用和生成模型。
4. `GET /api/research/jobs?limit=20&offset=0` 分页查看组内查询历史。`DELETE /api/research/jobs/{id}` 删除已结束任务及其报告，成功返回 HTTP 204。
5. `GET /healthz` 检查 HTTP 服务，`GET /readyz` 检查数据库和任务处理线程。

服务启动后可访问 `http://127.0.0.1:8765/docs` 查看接口。队列最多接收 4 项未结束任务，每小时最多创建 30 项新任务，超出时返回 HTTP 429 和 `Retry-After`。通过 `RESEARCH_DATA_DIR` 指定持久目录。默认保留报告 30 天、最多 1,000 项，清理时只移除已结束任务。服务重启后可继续查看已完成的报告，尚未运行的任务继续排队，被中断的任务标为可重新提交。

提交时可带 `Idempotency-Key` 请求头。相同键与参数复用原任务，相同键与不同参数返回 HTTP 409。同日、相同研究方向与模型配置、来源均可用的成功报告可在一小时内复用，响应的 `cached` 显示是否命中。需要重新取材时提交 `"force_refresh":true`。报告展示原始检索时间。

## 接入网站

同源部署时，将网站请求的 `/api/research/` 转发到 API 服务。GitHub Pages 提供静态前端，查询服务需单独运行。跨域接入时，将网站仓库的 Actions 变量 `VITE_RESEARCH_API_BASE` 设置为 HTTPS API 地址。在 API 服务设置 `RESEARCH_ALLOWED_ORIGINS` 为精确的网站源（协议、域名及可选端口，多个用逗号分隔）。

单个服务进程中的工作线程处理持久队列，运行一个 Uvicorn worker。向公开站点提供服务时，在 API 网关限制 `POST /api/research/jobs` 的请求频率，避免占满任务队列或耗尽检索和模型额度。查询请求会发送到检索服务，启用模型综合时还会发送给配置的模型服务。

组内服务器的安装、进程守护和恢复步骤见[服务器部署与研究记忆](research-query-server.md)。
