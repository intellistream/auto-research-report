# research-agent-core v1

共享执行契约，运行时仅依赖 Python ≥3.11 标准库。此包只定义数据与确定性检查，
不执行工具、模型请求、持久化、SAGE 调度或业务循环。

- 所有 DTO 均为 frozen dataclass；构造即校验，嵌套 JSON 复制后冻结。
  `to_dict()` 返回独立 JSON 数据，`from_dict()` 拒绝未知字段、非法类型和版本。
- `RunEnvelope` 按 run 冻结。适配器在续跑入口调用
  `validate_run_continuation()`，恢复入口调用 `validate_resume()`。
  此纯数据包无法代替宿主账本的 CAS、发送栅栏或权限校验。
- 执行状态与费用状态独立；执行失败/取消仍可费用待核对。
  HTTP 发送前用 `record_call_outcome(..., state="sent_unknown")` 记录意图；
  未知负债阻止新发送，只能由携带实际 `receipt_id` 的 settled 回执结算。
  相同记录幂等，终态不可改写。`not_sent` 必须显式传入可信证明，不能从异常名推断。
  回执真实性由现有授权传输层保证，本包只验证契约，不能验签供应商回执。
  超额真实账单如实保留并阻止新增发送，不能为满足预算而丢失负债。
- `BudgetState` / `RunEvent` 与逐调用账本显式携带 `provider`、白名单
  `FailoverReason`。自有 `gennova-9470` 的 settled 回执保留真实
  `input_tokens` / `output_tokens`，允许 `actual_units=None`、`cost_nusd=None/0`，
  不要求或伪造 OpenCode 的 `list_cost` / Go 来源字段；未知发送仍保留完整预留，
  不能因自有服务零外部现金策略而直接转成零费用。`opencode_fallback` 必须附明确原因；
  未知调用不允许切供应商重发。是否真正“未发送”和容灾鉴权由传输层证明。
- `BudgetState` 的钱包整数单位由调用方冻结；token 窗口、UTF-8 HTTP 字节上限
  （128 KiB / 1 MiB）和钱包单位各自独立。`advance_budget()` 检查步骤/工具/截止时间。
- `RunEvent.diagnostic` 与其他诊断仅允许固定元数据键、短 ASCII 标识、数字与布尔值；
  适配器不得传入凭据、正文或任意异常文本。键名黑名单只检查键名，不识别字符串中的秘密。
  checkpoint 必须附齐全部逐调用费用记录，
  未结算付费调用禁止自动恢复重放；checkpoint 不充当原文或权限来源。
- checkpoint 的 run_id、workflow_version、input_hash、completed_steps、billing_call_ids，
  以及费用记录的 call_id、receipt_id、provider，均限定为 1–96 字符 ASCII 机器标识符：
  首字符为字母或数字，其余只允许字母、数字、`_ . : -`，禁止空白、换行、自由正文和超长值。
  版本/后端/费用状态/容灾原因使用固定值或枚举，artifact_revision 等计数仍只接受非负整数。
  `validate_resume()` 会重新校验快照及嵌套费用记录，不能靠旧对象绕过构造检查。
  格式校验不验证 ID 的真实来源，也不能识别符合格式的密钥或编码正文；
  适配器必须提供受控机器 ID，将原文和原始回执保存在授权工件中，通过受控 ID 引用。
- 工具 schema/参数/预览始终是数据，`ToolResult.data_only` 固定为 true；
  预览按 UTF-8 字节限定为 12000，长内容通过原文引用、范围、hash、cursor 回读。
  此标记是适配协议，不宣称能靠 DTO 本身阻止提示词注入。

普通对话 A/B 的每个 `(case_id, sample_id)` 必须同时有 Python/SAGE 测量。
`evaluate_sage_chat_gate()` 使用 nearest-rank P95；新增调度为
`max(0, B.dispatch_overhead_ms-A.dispatch_overhead_ms)`，比例分母为 A.total_ms。
额外 RSS 保守取 `max(B.delta_rss_mib, B.rss_mib-A.rss_mib, 0)`。
门限均包含边界：500 ms、10%、256 MiB、单 run 1024 MiB；取消 2 秒后发送为零、
逐对语义 hash 相同。TTFT 单独记录；样本量、真实语义审查和生产性能验收仍由外部实验负责，
合成测试通过不表示已测得 SAGE 性能达标。`ChatBenchmarkCase` 只允许公开材料。

本地验证（不修改根项目配置）：

```sh
PYTHONPATH=packages/research-agent-core/src pytest -q packages/research-agent-core/tests
ruff check packages/research-agent-core
ruff format --check packages/research-agent-core
```

`golden_vectors.json` 包含五轨九组完整合同快照：日报局部修稿、Personal Agent
A/B、深研、精读/问题定义/方法设计/审稿诊断四技能、8776 机器通道。
