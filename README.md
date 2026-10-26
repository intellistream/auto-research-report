# Auto Research Report

基于 SAGE 的 vLLM / vLLM-Ascend 性能优化情报日报流水线。当前版本是可运行脚手架，目标是让三位同学在共同的数据接口上推进采集、分析和交付。

## 当前能力

- 使用真实的 `SAGE LocalEnvironment` 执行输入、日期筛选、分析、渲染和保存。
- 无密钥、无网络的合成样例回放；样例报告显著标注“合成样例”。
- 读取标准化 GitHub 快照，通过 OpenAI 兼容接口生成证据卡。
- 校验结构、原文引用、北京时间边界和重复事件；采集不完整或模型异常时退出失败。
- 每次运行生成 `events.jsonl`、`cards.jsonl`、`report.md` 和 `manifest.json`。报告均为待审核草稿。

**尚未实现：GitHub 自动采集、PR 跨日进展合并、重要性排序、自动重试与备用切换、定时调度、Word 导出和发布。** 完整性标记由快照生产者提供，本项目尚不核验仓库事件是否全量抓取。精确引用校验不能替代人工事实审核。

## 快速开始

需要 Python 3.11–3.13。SAGE 核心固定为 `isage==0.3.2.4`，不安装推理引擎，不需要 GPU/NPU。

```bash
git clone https://github.com/intellistream/auto-research-report.git
cd auto-research-report
python -m venv .venv
```

Linux/macOS 激活：`source .venv/bin/activate`。PowerShell 激活：`.\.venv\Scripts\Activate.ps1`。

```bash
python -m pip install -e ".[dev]"
sage-daily demo --date 2026-10-24
```

在仓库根目录运行。预期：5 条合成输入中，3 条属于目标日，2 条进入正文。终端输出本次草稿路径。无需 API key，也不会联网。

## 使用模型接口

默认模型：`Qwen/Qwen3.5-35B-A3B`。默认 A100：`https://a100-engine.sage.org.ai/v1`；备用 A6000：`https://a6000-engine.sage.org.ai/v1`。

由开发者将自己的个人密钥放入当前进程的 `SAGE_CODEX_API_KEY` 环境变量。密钥不得进入 Git、命令参数、样例或日志。`.env.example` 仅说明变量，CLI 不会自动加载 `.env`。

```bash
# 使用真实模型分析合成输入，输出仍标注合成样例。
sage-daily demo --date 2026-10-24 --analyzer llm --backend a100

# 分析采集同学提供的真实快照。
sage-daily run --input data/snapshot.json --date 2026-10-24 --backend a100

# 手动切换备用；不会自动重复请求。
sage-daily run --input data/snapshot.json --date 2026-10-24 --backend a6000
```

`SAGE_DAILY_BASE_URL` 如已设置，会覆盖 `--backend` 对应地址；切换备用前需清除该覆盖。只向你信任的 HTTPS 服务发送个人密钥。

默认每次最多分析 20 个窗口内事件，每个模型请求最多 1536 输出 token；超过条目数会明确失败，不会悄悄截断。确认调用预算后可设置 `--max-events`。当前逐条串行调用、关闭思考模式，拒绝截断、非 JSON、未正常完成或证据引用不匹配的输出。

## 开发检查

```bash
python -m pytest
ruff check .
ruff format --check .
```

CI 只使用合成样例和模拟 HTTP 响应，不需要个人密钥，不调用共享推理服务。手动 Demo 工作流可生成报告 artifact；尚未设置定时任务。

## 分工与资料

| 模块 | 负责人角色 | 首批任务 |
| --- | --- | --- |
| `collectors/` | 同学 A | GitHub 采集、事件归一化、完整性和回放 |
| `analyzers/`、`schemas.py` | 同学 B | 筛选、证据卡、人工标注和质量评估 |
| `pipeline.py`、`reporting.py`、工作流 | 同学 C | SAGE 集成、运行记录、异常处理和交付 |
| 内容口径、接口变更、验收 | 项目负责人 | 确认样例与关键事实，审查 PR |

参见 [架构与接口](docs/architecture.md)、[两周任务书](docs/student-tasks.md)、[协作规则](CONTRIBUTING.md)。

## 上游参考

- [SAGE](https://github.com/RIDE-Lab/SAGE)：数据流运行时。
- [vLLM](https://github.com/vllm-project/vllm) 与 [vLLM-Ascend](https://github.com/vllm-project/vllm-ascend)：目标信息源。
- [Qwen 模型说明](https://huggingface.co/Qwen/Qwen3.5-35B-A3B)：模型接口与思考模式参数。

本仓库未收录个人密钥、群聊记录或既有研究材料。开源范围与许可证由项目负责人另行确定。
