# 日报 Flash 自有主通道与 OpenCode 容灾

本功能只在显式开启、且存在独立 9470 Key 时生效。未满足这两个条件，继续使用原有 OpenCode Go Flash，默认后端、模型配置序列化和 Kimi 路由不变。

| 环境变量 | 默认值 / 用途 |
| --- | --- |
| `GENNOVA_9470_ENABLED` | `disabled`；`enabled` 才开启 |
| `GENNOVA_9470_API_KEY` | 无默认值；独立的 9470 凭据 |
| `GENNOVA_9470_BASE_URL` | `https://coder-9470.sage.org.ai/gennova-token/v1` |
| `GENNOVA_9470_MODEL` | `DeepSeek-V4.1-Flash-1214-W8A8` |
| `GENNOVA_9470_MAX_CONCURRENCY` | `2`；夹到 1–2，进程内所有主通道客户端合计不超过 2 |
| `GENNOVA_9470_USER_AGENT` | `SAGE-VLLM-DailyReport/1.0`；不得为空或默认 Python 客户端标识 |
| `GENNOVA_9470_FALLBACK_ENABLED` | `enabled`；`disabled` 禁止自动转 OpenCode |

仍用 `--backend opencode-go`。9470 的可配 URL 只允许上述独立 HTTPS 主机的路径，禁止跨主机、跳转或 URL 内嵌凭据。不要复用 `OPENCODE_GO_API_KEY`。主通道自建 `trust_env=False`、无代理的 HTTP 客户端，不继承环境代理或 `SAGE_DAILY_MODEL_PROXY`；备选继续使用既有 OpenCode 配置。

日报的分析、筛选、生成和审稿共享 Flash 客户端，因此本开关对这些普通 Flash 调用生效。Kimi 的 URL、Key、模型、思考参数及调用预算保持原样。`topic-` 深研请求和显式 `ResearchStagePolicy` 均绕开新路由，保留原有计费锁；本功能不接入 `packages/research-agent-core/`。

主通道只传提示词约束的 JSON，后续仍走原来的 JSON / schema / 引文检查；不传 `response_format`。工具选择保持 `auto`，没有对象式强制工具选择接口。输出参数不超过 8192，显式发送应用 User-Agent。

9470 请求体完全省略 `top_p`，不论调用者设置何值。2026-12-18 的受控对照中，显式 `0.8` 与 `1.0` 均被该服务以 HTTP 400 拒绝，省略字段才成功；不能用改为 `1.0` 代替省略。OpenCode Flash（含容灾）、Kimi 与深研继续保留各自原有参数行为。

已确认拒绝的原有策略保持不变：HTTP 401、403、404、429、500、502、503、504，响应体必须是空体、完整合法的已知 JSON 错误对象（无生成结果或 usage），或精确匹配的纯网关文本/标准 nginx HTML 拒绝。连接/DNS/连接池错误仅在 transport trace 确认尚未开始发送、也未开始读响应体时允许转备选。

自有不限量 9470 主通道另允许一个严格限定的 Cloudflare 网关故障例外：HTTP 502/503/504/520/521/522/523/524/525/526/530、明确的 `Server: cloudflare` 标识、`text/html`、完整且带 Cloudflare 错误标题或 Working/Host Error 诊断的故障页，四项须同时满足。页面含模型正文、usage/token 字段或 SSE `data:` 片段时仍禁止容灾，包括实体编码及转义的片段；不能把任意 5xx/HTML 当作该例外。匹配时记录 `cloudflare_gateway_<状态码>`，主通道所有这些尝试都保留 `http_status`、`usage_unknown=true`、`delivery_state.usage=unknown`、`retry_safe=false`，只额外标明 `fallback_safe=true`；这不是主通道已确认零消费或可安全重放的证明。原日报数值计数中的 0 在该未知回执中仅为兼容占位，不能当作实测 0 token。

截断/损坏 JSON、SSE（包括空 SSE）、非对象 JSON、未知字段、未匹配白名单的网关页或 200 响应中途断流继续保持 Fail-Closed。备选无 Key 时明确报错；每个调用最多发起一次 OpenCode 备选请求，备选自身 502/429/连接/协议失败均直接上抛，不再重试或二次容灾。备选保留原 Go 账本校验，成功时只记录其自身真实 usage；普通 Go、Kimi 与深研调用的重试策略不受影响。本版未加入断路器。

每个启用的新路由请求在原 trace 增加 `provider`（`gennova_9470` / `opencode_fallback`）、`fallback_used`、白名单 `fallback_reason`，同时保留实际模型和 token 计数。主通道标准 OpenAI usage 不需要 OpenCode 扩展；不会捏造 `billing_source=go`、货币金额或零美元账单。未知消费仍标记为未知。跨提供方的两次尝试保留两条 trace，不覆盖主通道失败记录。

调度器的 0600 私有 JSON 文件继续要求原有 `GITHUB_TOKEN` 和 `OPENCODE_GO_API_KEY`，可选增加 `GENNOVA_9470_API_KEY`；不接受其他凭据。开关等非敏感设置从调度器环境白名单传入，9470 Key 仅从私有 JSON 文件传入，不继承宿主机同名 Key。未设置开关时明早任务仍走原路由，合并代码本身不会切换生产。

离线测试请通过 `LLMClient(..., transport=httpx.MockTransport(...))` 注入。启用新路由时不接受预配置 `httpx.Client`，以免它隐含的代理、鉴权或跳转配置影响独立主通道；不启用时保留原先注入行为。
