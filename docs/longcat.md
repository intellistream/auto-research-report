# LongCat 模型接入

日报默认使用 OpenCode Go 的 `deepseek-v4.1-flash`，凭据为 `OPENCODE_GO_API_KEY`。首次分析、补查、审查、正文写作和组稿共用这个默认后端；缺少 Go 凭据时直接报错，不会回退到 LongCat。

本页保留显式选择 `--backend longcat` 时的配置说明，模型为 `LongCat-2.5`。只有主动选择该后端时，下面的 LongCat 配置才生效；历史对照工具仍可读取旧记录。

## 本机配置

在运行命令的进程环境中配置 `LONGCAT_API_KEY`，不要把密钥写入仓库、命令参数或聊天。CLI 不自动加载 `.env`；`.env.example` 仅为说明。

PowerShell 7 可隐藏输入密钥：

```powershell
$env:LONGCAT_API_KEY = Read-Host 'LongCat API key' -MaskInput
$env:SAGE_DAILY_BACKEND = 'longcat'
Remove-Item Env:SAGE_DAILY_MODEL -ErrorAction SilentlyContinue
Remove-Item Env:SAGE_DAILY_BASE_URL -ErrorAction SilentlyContinue
sage-daily run --help
python scripts/try_longcat.py
```

可通过 `SAGE_DAILY_MODEL` 指定 LongCat 系列模型，通过 `SAGE_DAILY_BASE_URL` 配置相应端点。迁移时清除旧 Qwen 模型覆盖。`--backend longcat` 优先于 `SAGE_DAILY_BACKEND`。生产模型凭据从 `LONGCAT_API_KEY` 读取。

## 模型请求代理

网络需要代理时，在当前进程环境设置 `SAGE_DAILY_MODEL_PROXY` 为无凭据的 HTTP(S) 代理地址。ModelConfig 将它传递给各阶段自己创建的模型客户端，覆盖筛选、分析、分类、审查、写作和日报组稿；不读取任意系统代理，不改全局网络设置。空值仍为直连。拒绝内嵌用户名/密码、路径、查询和片段。调用方注入的 httpx.Client 或离线 Transport 保持调用方所有权，不自动覆盖其路由。

独立 `assemble-report --model-proxy URL` 优先于该环境变量；没有该参数时也采用环境配置。个人代理地址不作为共享 CI 默认条件。密钥仍只经 HTTPS Authorization 发送，运行记录不保存凭据。

## 协议

- HTTP 请求使用 `https://api.longcat.chat/openai/v1/chat/completions`。官方快速开始的 SDK 示例使用 `/openai`，同页 HTTP 示例及 Chat API 文档使用 `/openai/v1/chat/completions`；本项目直接使用 httpx，采用后者，并将官方主机的 `/openai` 覆盖规范化为 `/openai/v1`。
- LongCat 不发送 Qwen 专用 `chat_template_kwargs`。`LONGCAT_THINKING=disabled` 为初始默认，保留原有非思考调用方式和预算；可显式设为 `enabled`，需要另测每卡预算和延迟。
- 官方温度固定：关闭思考为 0.7、开启为 1.0。请求记录采用实际值，不能宣称 Review 的 temperature=0 仍生效或不同模型温度完全一致。
- SearchAgent 默认使用 JSON 工具协议。Chat Completions 的原生工具调用与结果回传已通过 API 探针。设置 `LONGCAT_NATIVE_TOOLS=enabled` 可在 SearchAgent 中试用原生工具协议。两种协议共用 ToolRegistry 的参数、来源域名和预算校验。结构化输出仍经过 JSON、Schema、引用和事实校验，LongCat 请求暂不启用 `response_format`。
- 生产日报先审查，最多执行一次有证据锚点的返工并复核。相关性分歧、缺少可执行锚点、补证未取得新材料或返工无变化时转待核查。默认每卡预算包括初析与卡片审查，限 42,000 token、150 秒和 5 次工具调用。
- 组稿的格式或分组覆盖未通过时，该步骤最多补问一次。再次失败时保留通过验收的正文，并在导语、归纳或运行清单标出待核查的组稿步骤。连接或 HTTP 失败直接走此路径。
- SearchEvents 筛选检查点绑定输入、提示词、模型、端点和思考配置；更换模型后重新判断相关性，不把 Qwen 的旧结论冒充 LongCat 输出。原始材料缓存仍可复用。

## 验证边界

已验证真实短调用和 Ascend #20857 的在线 SearchAgent JSON 工具回路。原生工具模式可针对同一份补丁归档比较调用表现。技术连通性、事实质量及完整日报验收分别记录。

历史源码快照仍保留原始配置。对照工具加载旧版本时，必须确认该版本支持 LongCat；不能混用旧 Prompt 和当前适配器却称为旧版完整生产路径。此前 Qwen 评测数据不改写为 LongCat 结果。

来源：[官方快速开始](https://longcat.ai/platform/docs/)、[Chat API](https://longcat.ai/platform/docs/api/chat)、[模型参数](https://longcat.chat/platform/docs/api/model-params)。
