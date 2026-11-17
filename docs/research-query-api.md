# 研究查询 API

查询接收自定义研究关键词和时间范围。HTML 和 PDF 报告包含检索区间、来源覆盖、论文、PR 和研究缺口。研究缺口是基于本次证据的候选问题，报告保留来源、覆盖限制和可验证的后续问题。

## 检索范围

- 时间范围按北京时间自然日计算，截至本任务开始检索的时刻。
- 论文来自公开的 arXiv 预印本。按首次提交时间读取一页，最多检查 24 篇，收录至多 12 篇，优先保留标题匹配，依据为摘要和元数据。
- PR 来自 `vllm-project/vllm` 与 `vllm-project/vllm-ascend` 的公开 GitHub 搜索。每个关键词在每仓按更新时间读取一页，最多检查 24 条。标题或描述须包含检索词，每仓收录至多 12 条。时间线记录近期创建、更新、关闭或合入事件及当前状态。GitHub 更新时间也可能来自元数据编辑。
- 报告显示实际使用的关键词和各来源的可用性。来源返回不完整、样本超限或有请求失败时，报告标注覆盖边界。模型综合每个来源使用至多 6 条摘录。

## 本地运行

在后端仓库运行。安装 `.[api,report]` 同时启用 API 和 PDF。HTML 始终可用。Linux 可用 `TOPIC_PDF_FONT` 指定中文 TrueType 字体。

```powershell
python -m pip install -e ".[api,report]"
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
3. 完成后读取 `report.html` 和可选的 `report.pdf` 字段，分别访问实际报告。将 `?download=1` 附加到报告 URL 可下载文件。也可用浏览器打印 HTML。

服务启动后可访问 `http://127.0.0.1:8765/docs` 查看接口。任务在单进程内排队，队列满时返回 HTTP 429。服务保留最多 32 个任务，完成后的保留上限为一小时。达到容量时会优先清理旧任务，重启后需要重新提交。需要长期留存时下载报告。

## 接入网站

同源部署时，将网站请求的 `/api/research/` 转发到 API 服务。GitHub Pages 提供静态前端，查询服务需单独运行。跨域接入时，将网站仓库的 Actions 变量 `VITE_RESEARCH_API_BASE` 设置为 HTTPS API 地址。在 API 服务设置 `RESEARCH_ALLOWED_ORIGINS` 为精确的网站源（协议、域名及可选端口，多个用逗号分隔）。

当前队列在服务进程内维护，运行一个 Uvicorn worker。向公开站点提供服务时，在 API 网关限制 `POST /api/research/jobs` 的请求频率，避免占满任务队列或耗尽检索和模型额度。查询请求会发送到检索服务，启用模型综合时还会发送给配置的模型服务。
