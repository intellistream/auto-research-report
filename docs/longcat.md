# LongCat 模型接入

默认后端为 `longcat`，模型为 `LongCat-2.5`。SearchEvents 相关性筛选、AnalyzeEvents、Review/Search/Research Agent、正文写作、分类和报告生成共用此配置。旧 A100/A6000 后端仍可显式用于对照，不会在 LongCat 失败时自动回退。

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

保留显式 `SAGE_DAILY_MODEL`/`SAGE_DAILY_BASE_URL` 覆盖能力；迁移时必须清理旧 Qwen 覆盖。`--backend longcat` 优先于 `SAGE_DAILY_BACKEND`。不同服务独立读密钥：LongCat 只读 `LONGCAT_API_KEY`，旧后端只读 `SAGE_CODEX_API_KEY`。

## 协议

- HTTP 请求使用 `https://api.longcat.chat/openai/v1/chat/completions`。官方快速开始的 SDK 示例使用 `/openai`，同页 HTTP 示例及 Chat API 文档使用 `/openai/v1/chat/completions`；本项目直接使用 httpx，采用后者，并将官方主机的 `/openai` 覆盖规范化为 `/openai/v1`。
- LongCat 不发送 Qwen 专用 `chat_template_kwargs`。`LONGCAT_THINKING=disabled` 为初始默认，保留原有非思考调用方式和预算；可显式设为 `enabled`，需要另测每卡预算和延迟。
- 官方温度固定：关闭思考为 0.7、开启为 1.0。请求记录采用实际值，不能宣称 Review 的 temperature=0 仍生效或不同模型温度完全一致。
- 官方 Chat 参数页未明确列出 tools/response_format，本接入不发送这些参数。SearchAgent 使用已有 JSON 工具协议，仍由 ToolRegistry 校验参数、来源域名和工具预算；不是让模型直接访问任意网络。结构化输出仍经过 JSON、Schema、引用和事实校验；不会把格式错误当成有效结果。
- 原有超时、轮数、token、引用和正文审查不因更换模型放宽。不自动重试 HTTP 错误掩盖故障。
- SearchEvents 筛选检查点绑定输入、提示词、模型、端点和思考配置；更换模型后重新判断相关性，不把 Qwen 的旧结论冒充 LongCat 输出。原始材料缓存仍可复用。

## 验证边界

离线测试可验证请求地址、独立密钥、三种 Agent 角色、结构化响应重试、JSON 工具调用、旧后端兼容。真实密钥配置后还需进行短调用、SearchAgent 工具回路及固定真实样本对照；离线通过不证明在线可用或文案质量提高。

历史源码快照仍保留原始配置。对照工具加载旧版本时，必须确认该版本支持 LongCat；不能混用旧 Prompt 和当前适配器却称为旧版完整生产路径。此前 Qwen 评测数据不改写为 LongCat 结果。

来源：[官方快速开始](https://longcat.ai/platform/docs/)、[Chat API](https://longcat.ai/platform/docs/api/chat)、[模型参数](https://longcat.chat/platform/docs/api/model-params)。
