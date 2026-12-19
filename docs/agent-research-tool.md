# 给外部 Agent 的独立研究 Tool

这个接口让孙磊团队的 RSI Agent 提交一个研究问题，拿到任务 ID，稍后下载带来源和限制说明的 Markdown。它使用现有公开材料研究引擎：工程材料以 vLLM/vLLM Ascend 为主，结合推理系统论文；不是任意领域的全网搜索服务。

它独立于人类科研工作台，不使用工作台的 GitHub 登录、Cookie、个人数据库或钱包。**本说明随离线实现交付，尚未配置或宣布任何生产 HTTPS 地址。** 部署者确认入口后，将其填入宿主配置；不要把工作台地址当成机器 API。

## 最短用法

只需 Python 3.11+ 和一个文件 `clients/sage_research_tool.py`，客户端不依赖本仓库、FastAPI、httpx 或模型 SDK。将文件放到你的 Python 模块搜索路径中：

```python
import asyncio
import os
from sage_research_tool import ResearchToolClient

async def main():
    client = ResearchToolClient(os.environ['SAGE_RESEARCH_BASE_URL'])
    # token 默认从 SAGE_RESEARCH_API_TOKEN 读取；通过团队自己的私密配置提供。
    job = await client.submit_research(
        '混合 prefill/decode 如何降低 decode 等待？',
        days=30,
        idempotency_key='rsi-workflow-001-research-01',
    )
    print(job['id'])
    path = await client.wait_and_download_markdown(
        job['id'], 'report.md', timeout=900, poll_interval=3,
    )
    print(path)

asyncio.run(main())
```

每个 asyncio 循环使用自己的客户端。异步方法通过 `asyncio.to_thread` 执行有截止时间的标准库 HTTP；默认最多并发 2 个请求。停止等待或取消协程不等于取消服务器研究；保留 job_id 后可继续查询。

长等待放在团队调度器或上面的本地函数中，不占着一次模型 Tool 调用几分钟。Tool 只提供提交、查状态和下载三个短调用。

## API 与错误处理

| 请求 | 返回/边界 |
| --- | --- |
| `POST /api/agent/research/jobs` | JSON query 2–120 字符、days 7–365（默认 30）、可选登记 webhook_id；Bearer 和稳定 Idempotency-Key；202 含 id/status/statusUrl/limits |
| `GET /api/agent/research/jobs/{id}` | queued/running/complete/failed；完成后有 reports.markdown/json；quality 原样保留 |
| `GET …/{id}/report.md` | UTF-8 Markdown；未完成 409；同 owner 的 Bearer 才可下载 |
| `GET …/{id}/report.json` | 服务器另提供无损 JSON；本版轻客户端的下载方法聚焦 Markdown |

提交体仍只有 2 KiB。服务端的 1 MiB 模型请求体门禁是另一层限制；客户端 Markdown 默认下载上限为 **16 MiB**，可用 `max_download_bytes` 调整。状态 JSON 上限为 64 KiB，网络不会无界读入内存。下载检查 Content-Type/UTF-8，用同目录临时文件，全部成功后原子替换；目标父目录应预先存在。

```python
from sage_research_tool import ResearchFailed, ResearchTimeout, ResearchToolError

try:
    status = await client.get_status(job_id)
except ResearchFailed as error:
    # error.errorCode、error.retryable、error.job_id；仅供调度器判断/人工查看。
    # 即使 retryable=True，也不会自动创建新研究任务。
    record_failure(error.as_dict())
except ResearchTimeout as error:
    save_for_later(error.job_id)
except ResearchToolError as error:
    record_failure(error.as_dict())
```

| 情况 | 客户端行为 |
| --- | --- |
| 401 / 403 | 立即报错；修正凭据或授权，不反复重试 |
| 404 | 任务不存在、过期或 owner 不符；不自动另建任务 |
| 409 | 幂等键与参数冲突，或报告尚未就绪；不换键重试付费提交 |
| 422 | 参数或 webhook_id 未登记；立即报错 |
| 408 / 429 / 500 / 502 / 503 / 504、网络瞬断 | GET 可有限重试；POST 只用原幂等键重试，默认最多重试 2 次，遵守 Retry-After 和总截止时间 |
| 3xx | 拒绝，不跟随；Bearer 不转发给 Location |
| 任务 failed | 抛 ResearchFailed，保留 errorCode/retryable；绝不自动重新付费提交 |
| 超时 | 已知任务携带 job_id；提交未收到 ID 时 job_id 可能未知，保留同一个 idempotency_key 重放提交取回 ID |

HTTP 单次默认最长 10 秒，一个普通操作默认总截止时间 30 秒。可通过 `request_timeout` / `operation_timeout` 配置；wait 的 timeout 是整个轮询加下载的截止时间。不要在外层捕获失败后重新生成幂等键。

## CLI

下面 URL 需要替换成部署者确认的真实入口；占位符不是已经上线的服务。仅支持环境变量名或 0600 私有文件，不提供明文 `--token` 参数：

```sh
python clients/sage_research_tool.py submit --base-url 'https://<确认后的机器入口>' --token-env 'SAGE_RESEARCH_API_TOKEN' --query '混合批次如何降低 decode 等待？' --days '30' --idempotency-key 'rsi-workflow-001-research-01'
python clients/sage_research_tool.py status --base-url 'https://<确认后的机器入口>' --token-file '/private/config/research-token' --job-id '<提交所得 UUID>'
python clients/sage_research_tool.py wait --base-url 'https://<确认后的机器入口>' --token-env 'SAGE_RESEARCH_API_TOKEN' --job-id '<提交所得 UUID>' --output 'report.md' --timeout '900'
python clients/sage_research_tool.py download --base-url 'https://<确认后的机器入口>' --token-env 'SAGE_RESEARCH_API_TOKEN' --job-id '<提交所得 UUID>' --output 'report.md'
```

stdout 是小 JSON，失败返回非零退出码，stderr 只写通用提示，不打印查询、请求体、Token 或服务端异常详情。默认只接受无凭据的 HTTPS 根地址；仅本地测试时显式使用 `allow_insecure_loopback=True` / `--allow-insecure-loopback`，才允许 HTTP 的 127.0.0.1、localhost 或 ::1。环境变量代理被禁用，服务端下载链接必须严格匹配该任务的固定相对 API 路径。

## 注册进 OpenAI / MCP / LangChain / Codex

`clients/sage_research_tool.schema.json` 中的 tools 是三项 MCP 形状定义（name/description/inputSchema）。密钥、base_url、费用上限和输出路径都由宿主固定，不属于模型参数。

先在宿主绑定三个函数；幂等键由调度器为研究请求稳定分配，模型重试不得改变。输出目录由宿主选择，模型只传规范 UUID：

```python
import json
from pathlib import Path
from uuid import UUID

definitions = json.loads(Path('sage_research_tool.schema.json').read_text())['tools']
output_root = Path('research-output')
output_root.mkdir(exist_ok=True)

async def tool_download(job_id):
    if str(UUID(job_id)) != job_id:
        raise ValueError('invalid job ID')
    path = await client.download_markdown(job_id, output_root / f'{job_id}.md')
    return {'job_id': job_id, 'artifact': str(path)}

handlers = {
    'sage_submit_research': client.submit_research,
    'sage_get_status': client.get_status,
    'sage_download_markdown': tool_download,
}
```

**OpenAI**：Chat Completions 的工具包装如下；Responses 的 function 对象把 name/description/parameters 放在同一层。拿到调用结果后，交给上面的 async handlers 并回传 JSON；此代码不自行调用任何付费模型。

```python
chat_tools = [
    {'type': 'function', 'function': {
        'name': d['name'], 'description': d['description'], 'parameters': d['inputSchema']
    }} for d in definitions
]
responses_tools = [
    {'type': 'function', 'name': d['name'], 'description': d['description'],
     'parameters': d['inputSchema']} for d in definitions
]
```

**MCP**：在团队已有 MCP host 中，tools/list 返回 `definitions`，tools/call 按 name 调用 `await handlers[name](**arguments)`，将结构化结果放到 MCP result。输入校验由 host 与 SDK 共同完成。**这个 JSON 文件不是一个已运行的 stdio MCP server**；如需单独 server，应另加受审的薄适配器。

**LangChain**：有该 SDK 的团队可在宿主使用 `StructuredTool.from_function(name=..., description=..., coroutine=handlers[name], args_schema=definition['inputSchema'], infer_schema=False)`，逐项注册。LangChain 不加入轻客户端依赖，具体 SDK 版本的包装由团队已有适配层负责。

**Codex**：可直接调用上面的 CLI 并解析 stdout JSON；或在已有 MCP host 中注册这三项工具，再由 Codex 连接该 host。没有自动修改用户的 Codex 配置，也不宣称已经完成 MCP 安装。

## 可选 HMAC 回调与持久防重放

部署者先在机器服务的 0600 配置中为团队 owner 登记 endpoint ID、HTTPS URL 和独立签名密钥。请求只能传 `webhook_id='rsi'`；不能传 URL、headers 或 secret。未登记/其他 owner 的 ID 返回 422。注册 URL 不支持 userinfo、query 或 fragment，签名密钥不得复用 Bearer。

同一个逻辑任务只有一个持久 eventId；投递最多 4 次，重试刷新时间戳及签名。同 endpoint 的缓存命中和幂等重放复用原任务/事件，不保证每次 HTTP 提交都再次通知，因此调度器仍应能直接查状态。

接收方必须保留原始 body bytes，不可先解析再重新编码后验签：

```python
import os
from sage_research_tool import ReplayStore, verify_webhook

def apply_in_same_transaction(db, event):
    db.execute('CREATE TABLE IF NOT EXISTS notices(event_id TEXT PRIMARY KEY, job_id TEXT)')
    db.execute('INSERT INTO notices VALUES (?, ?)', (event['eventId'], event['jobId']))

inbox = ReplayStore(
    'private-receipts.sqlite3', owner=os.environ['SAGE_RESEARCH_OWNER'],
    handler=apply_in_same_transaction,
)
result = verify_webhook(
    raw_body_bytes, request_headers,
    secret=os.environ['SAGE_RESEARCH_WEBHOOK_SECRET'], replay_store=inbox,
)
# 成功/重复均可回应 2xx；异常拒绝。重复不会再调用 handler。
```

算法为 HMAC-SHA256，输入是时间戳、一个点号和原始 body；常量时间比较，±300 秒窗口，16 KiB body 上限。eventId、service、owner、jobId、终态及固定相对下载路径均被签名并校验，SQLite 按 service/owner/eventId 原子持久去重；重启不忘记。同库 handler 和 receipt 可以一起回滚；跨其他服务的副作用仍需业务幂等，不能据此承诺跨系统恰好执行一次。收到通知后，使用 `client.download_markdown(event['jobId'], host_chosen_path)` 下载，别跟随任意链接。

## 独立部署与回退清单

1. B3 独立审计通过，B4 PR/CI 按授权合入后，另棒部署；本文不等于已授权或已上线。
2. 为 8776 配独立进程、用户/目录/凭据/资源与 HTTPS Tunnel；确认域名和路由，不借用工作台登录、私库、钱包或 Tunnel token。
3. 用 `scripts/run_agent_research_server.py` 的 0600 私有配置启动；显式确认单任务/日美元、token 上限、真实价格版本及各模型窗口。保持未知消费预留；本版执行路由仍是 Go 阶段策略，9470 未因交付客户端而自动启用。
4. 回调登记只在机器服务配置；分开提供 Bearer、模型凭据与签名密钥，绝不写入仓库/群聊或 CLI argv。先用离线资料验活，真实付费研究另经授权。
5. 上线前用 SQLite backup 或停写快照备份机器库/钱包，保留 WAL 一致性及权限；确认旧 8766、工作台、07:05 日报不受影响。
6. 回退前停止新提交、处理或暂停回调在途任务；回退软件时保留钱包未知占位及 outbox/receipt，不以恢复旧快照方式抹掉真实开销。旧版本不认识 outbox 时，不能直接让它继续完成已登记回调的任务。
7. 固定 HTTPS/匿名 401/跨 owner 404、下载与签名去重验活后再向团队提供入口及私密凭据；有质量限制的报告照实保留，客户端不再用模型改写“洗绿”。
