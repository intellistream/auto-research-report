# 研究查询智能体

研究查询在 PR 逐项筛选和证据审查之后，增加一轮带工具的阅读与研究综合。目标是解释机制、比较适用条件，告诉读者先读什么、可以借鉴什么、下一步怎样验证。HTML 与 PDF 在原有 PR、论文和 Research Gap 前展示研究综合。

## DSH 设计借鉴

参考 [DeepSeek Harness 官方仓库](https://github.com/deepseek-ai/deepseek-harness)，本次核对的提交为 `4b399c39a6d1479cd84ca591b4d7c88e24d38a96`（2026-11-22）。借鉴的是执行方式，没有引入 DSH 的 Node 插件系统。

- [Agent loop](https://github.com/deepseek-ai/deepseek-harness/blob/4b399c39a6d1479cd84ca591b4d7c88e24d38a96/packages/core/agent-loop/README.md)：模型请求工具，工具返回实际材料，模型据此继续或提交结果。研究阅读使用项目现有 `run_tool_loop`，限制调用步数、时间和 token。
- [工具注册与执行](https://github.com/deepseek-ai/deepseek-harness/blob/4b399c39a6d1479cd84ca591b4d7c88e24d38a96/packages/core/tools/README.md)：工具参数先校验。阅读工具只接受本次材料目录中的来源 ID，不能自行访问任意 URL、文件或命令。
- [上下文快照](https://github.com/deepseek-ai/deepseek-harness/blob/4b399c39a6d1479cd84ca591b4d7c88e24d38a96/packages/core/agent-loop/src/runtime-context.ts)与[工具结果保留](https://github.com/deepseek-ai/deepseek-harness/blob/4b399c39a6d1479cd84ca591b4d7c88e24d38a96/packages/compaction/compaction-tool-result-pruner/README.md)：将工具可见证据和运行记录分开。本实现保留已读 ID、字符数、内容 SHA-256 和逐字引文，支持核对材料身份；未实现 DSH 的通用会话压缩。

DSH 的[目标续跑机制](https://github.com/deepseek-ai/deepseek-harness/blob/4b399c39a6d1479cd84ca591b4d7c88e24d38a96/packages/goal/goal-round-driver/README.md)本身没有独立质量评估器。本实现额外安排单独的审查调用；“引用有据、机制具体、借鉴可执行、阅读有优先级”四项都通过才发布新综合。OpenCode Go 默认由 Flash 写作、Pro 在独立上下文中审稿。这仍是模型审查，不等于人工或独立复现实验。

## SAGE 执行图

`topics/agent_runtime.py` 使用真实 `sage.runtime.LocalEnvironment`，图为：

```text
QueryTermsSource → CollectEvidence → InvestigateEvidence
                 → SynthesizeResearch → CaptureResearch
```

`CollectEvidence` 执行公开来源检索；`InvestigateEvidence` 运行现有补查、PR 筛选及修订；`SynthesizeResearch` 运行选读、综合和独立审查。阅读与审查循环在该节点内部执行。使用 `env.submit(autostop=True)`，结束或失败均关闭环境。没有用普通函数执行后补写 SAGE 标记。

## 模型配置

研究任务可单独选择 OpenCode Go 模型，不改变日报的默认模型：

```powershell
$env:RESEARCH_MODEL_BACKEND = 'opencode-go'
$env:RESEARCH_MODEL = 'deepseek-v4.1-flash'
$env:RESEARCH_REVIEW_MODEL = 'deepseek-v4-pro'
# 在服务端安全配置 OPENCODE_GO_API_KEY，再启动现有研究 API。
```

不设置 `RESEARCH_MODEL` 时沿用对应后端默认模型；OpenCode Go 默认为 `deepseek-v4.1-flash`，其独立审稿默认为 `deepseek-v4-pro`，可通过 `RESEARCH_REVIEW_MODEL` 改选。审稿调用使用实际对应模型配置，报告保留 `researchSynthesis.reviewModel` 与调用记录。其他后端默认使用其自身模型审稿。

模型 ID 需在当前账户可用；服务不自动开通付费功能。模型客户端使用自有 User-Agent 和稳定的 `x-opencode-session`，符合 [OpenCode Go 接入要求](https://opencode.ai/docs/console/go/#where-can-i-use-it)。私有服务配置文件支持两个模型设置。凭据不放入报告或文档。

## 证据和执行边界

首次生成通过工具选读本次已归档材料，最多十二项，单次 `read_sources` 最多六项，可以分批读取。PR 材料是 GitHub 作者描述的有界摘录与元数据；论文材料是 arXiv 摘要。该流程不读取论文全文、提交 diff 或评论，也不运行论文实验。工具选读意味着模型收到相应摘录，不能据此声称通读原论文或完整代码。

阅读工具为归档原文返回 `spanId`。模型通过 `evidenceUses` 选择来源和对应的 `spanId`，程序填入该段连续原文，无须模型重新抄写。每个综合条目必须绑定实际已读、并有引文的来源；是否支持完整论断仍由单独审查判断。

形成草稿后，后续尝试按审查意见定向返回字段补丁，复用已读材料及其 `spanId`。未修改的字段保留，修改数组则完整返回该数组，减少整稿重写造成的新错。没有形成可校验草稿时，后续尝试可以重新进入工具阅读。读取、校验失败、审查和修订均留回执。后续实验以建议呈现，不把材料缺失写成“全领域无人解决”。新综合未通过时，保留原流程可交付的材料和审计记录。

程序另外做有限的确定性检查：正文中的专有大写技术标识（含硬件缩写）需在对应引用材料中出现；研究问题中的模型层数需有已读原文依据；常见格式的吞吐、时延与收益百分比留在已审查 PR 段落，综合重点解释机制。必要配置与有原文的填充容量例外保留。PR 数值检查也保护原文明确的 Base graph 对 MTP graph 比较臂，避免省略 MTP 启用条件。这些规则能拦截特定错写，不能替代对任意比较臂、因果归因和完整论断的语义审查。

默认整项任务时限为 360 秒，前段证据工作上限为总时限的 60%，且不能超过整项任务截止时间，为综合与审查保留时间。阅读综合最多三次生成/修订尝试；首次工具循环最多五步模型请求，已形成草稿后的修订用字段补丁。首次阅读、定向修订和单次审查分别有 85、65、35 秒上限，并共同受整项任务剩余时间和 token 上限约束。超限应留下诊断，不能伪造完成状态。

## 验收

- `tests/test_topic_agent_runtime.py`：真实 SAGE 图的单次执行、结果保留、失败传播及环境清理。
- `tests/test_topic_research_reader.py`：HTML/PDF 展示研究综合与真实来源链接，未知引用不进入展示，独立综合状态与 PR 审查状态分开。
- `tests/test_topic_research_config.py`：研究模型独立配置、API 模型身份一致性、综合未通过时不复用缓存，以及旧报告兼容。
- 真实查询还需检查：综合是否具体回答研究问题；借鉴步骤、适用条件和验证对照能否执行；引用能否回到归档摘录；审查失败是否诚实降级。模型能够返回 JSON、图能够运行，不等于研究内容已经合格。

## 本次真实验收

下列记录是 2026-11-24 本机产物；人工式复审逐段对照同报告的归档原文，不以模型自评代替核查。计时来自真实 SAGE 执行回执。ACL Graph 和 KV Cache 最终稿还经过后续定向修订与逐 PR 重审；表中秒数只对应原始联网/回放运行，不含这些修订耗时，不能理解为一次生成即得到当前最终稿。

| 查询与模式 | 执行与证据 | 独立复审结论 |
| --- | --- | --- |
| QuantFlashMLA，完整冻结回放 | 66.230 秒；2 条 PR，全部筛选和总结；真实模型及五节点 SAGE 图 | 通过，可交付作者说明范围内的研究阅读报告。机制、候选版本与测试状态区分准确；数值容差等实验细节列 P3。 |
| ACL Graph，新联网查询后定向修订 | 原始运行 201.093 秒；13 条 PR 全部筛选，9 条直接相关中 8 条完成总结；4 项来源形成综合 | 修订后通过，可交付。#22691 已明确无 MTP 基线对启用 MTP 的比较臂；综合保留宿主派发、重放输入、捕获预算与布局契约。#22675 仍未签署，诚实保留材料并标待核查。 |
| KV Cache，复杂冻结回放后定向修订 | 原始运行 171.089 秒；24 条 PR 全部筛选，14 条直接相关均完成模型审查与总结；阅读 9 项来源 | 修订后通过，可交付。#68836 删除跨草稿 TTFT 比较，#67863 将不同负载结果改为有据定性观察，#68440 只保留同口径 MTP3 块数，摘要删除无依据计数；准确的综合保持不变。 |

本机最终证据：[QuantFlashMLA 报告](../outputs/agent-evaluation/quantflashmla-production-final/report.json)及[独立审查](../outputs/agent-evaluation/quantflashmla-production-final/independent-audit.json)；[ACL Graph 修订报告](../outputs/agent-evaluation/acl-graph-reviewed-final/report.json)及[独立审查](../outputs/agent-evaluation/acl-graph-reviewed-final/independent-audit.json)；[KV Cache 修订报告](../outputs/agent-evaluation/kv-cache-reviewed-final/report.json)及[独立审查](../outputs/agent-evaluation/kv-cache-reviewed-final/independent-audit.json)。修订记录在各报告的 `researchProcess.targetedRepairs`；原始运行保留在 `acl-graph-live-1` 与 `kv-cache-production-final` 目录。

真实质量状态以产物的 `researchSynthesis`、`researchProcess.runtime`、`generation` 和对应独立审查为准。模型审查通过仍可能漏掉比较臂或归因问题，人工式抽查与程序约束各有作用。
