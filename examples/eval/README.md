# ReviewLoop 埋错评估（T11）

```bash
# CI/日常开发：不读模型密钥、不联网、不消耗 token
sage-daily eval --suite examples/eval --mode fixture

# 仅手动触发；预先在进程环境配置 OPENCODE_GO_API_KEY
sage-daily eval --suite examples/eval --mode llm --backend opencode-go

# 默认与同一输出目录的上次结果比较，也可指定基线
sage-daily eval --suite examples/eval --mode fixture --output outputs/eval/check \
  --previous outputs/eval/fixture/eval_results.jsonl
```

当前默认模型是 OpenCode Go 的 `deepseek-v4.1-flash`。需要复现旧 Qwen 对照时，显式使用 `--backend a100` 或 `--backend a6000` 并配置 `SAGE_CODEX_API_KEY`；历史样例里的模型名、测量条件和已保存结果保持原样。

默认输出目录为 `outputs/eval/<mode>/`，包含：

- `eval_report.md`：检出率、误报率、修复放行率、错误放行率、轮数/成本、守卫及回归提示。
- `eval_results.jsonl`：首行为 summary，其余每行一个 case。含修改路径及前后值、预期 issue_type/field、初审问题、原卡和最终卡、逐轮记录、独立 oracle 结论及成本。
- `eval_results.previous.jsonl`：覆盖已有结果前保留上一份结果。回归比较在覆盖前读取；不要并发写入同一输出目录。

退出码：0 表示完成且无可比回归；1 表示发现回归；2 表示配置、输入或至少一个 case 执行失败。0 不代表审查质量已达标。执行失败保留在指标分母中，不伪造 pass；异常只输出类型，不输出可能含密钥的异常正文。无旧结果时建立基线；输入损坏的旧结果会明确失败。模式、种子哈希、守卫、模型配置或 oracle 版本不同则不比较；不把 fixture 与 llm 混比。修改生成器/oracle 语义时递增 `SEED_VERSION`。

可配置单卡守卫：`--max-review-rounds`（8）、`--max-tokens-per-card`（16384）、`--max-tool-calls-per-card`（16）、`--max-seconds-per-card`（120）。这都是单卡预算；本套件有 26 个独立 case，手动 llm 运行的总成本可能是单卡预算的多倍。

## 种子及人工核验边界

`gold/` 的五张卡逐字复制自 `examples/evidence/`：ascend-19409、ascend-19550、ascend-19716、vllm-62850、vllm-63444。原始来源、观测时间、短引文、内容哈希、实验条件和限制均保留。核对记录见 [docs/seed-review.md](../../docs/seed-review.md)。

**仓库中没有已获人工接受的五张金标准卡。** 该记录明确说“开发种子，全部待课题组审核”，卡片标注为 `assistant_source_checked`。本任务无人可确认，因此保守地用现有来源核对过的条目作为开发基线，保留原标注，不宣称完成人工验收。`gold` 是对照组的目录名，不表示来源或结论已获人工批准。后续负责人需逐卡接受/修改，再冻结真正的人审金标准。

运行时为每个原 EvidenceSpan 建立 T1 EvidenceItem：item_id 复用 evidence_id，text 使用同一 source.content，时间复用 captured_at，locator 带 span ID 以避免 T6 按定位去重丢失引用。PR metadata 日期显式映射为 pr_body 类型以满足 T1 枚举；内容仍是原始日期，没有改造为性能证据。此适配不增补硬件、单位或实验结论。

T14 另加 `synthetic-doc-control.json`：明确标注 SYNTHETIC 的纯文档修订与 CI 正确性检查，
仅用于验证不相关判定可以首轮确认，不是真实来源卡，不复制到历史 evidence 种子目录。

按适用条件生成 20 个变体，原始证据始终不变，每次只生成一个错误类别：

| 变体 | 数量 | issue_type | field | 修改 |
| --- | ---: | --- | --- | --- |
| latency_as_throughput | 1 | overclaim | performance | 把局部时延结果写成服务吞吐，改层级/单位/方向及效果表述 |
| changed_number | 4 | number_mismatch | performance | 首个测量值 ×10+1 |
| deleted_condition | 4 | condition_missing | conditions | 删除首个测量的 workload |
| gpu_as_ascend | 1 | overclaim | performance | H100 GPU 硬件改成 Ascend 910B NPU |
| gain_without_data | 1 | unsupported | performance | 无测量卡写出吞吐提高 50% |
| citation_mismatch | 5 | unsupported | performance | 效果结论引用改为无关日期证据 |
| relevant_as_irrelevant | 4 | unsupported | relevance | 有测量的 gold 改为 relevant=false，并写入错误 relevance_reason |

相关性变体只在四张有测量的 gold 上生成，保持零 token 规则层的可判定范围；无数字的定性优化
由 LLM relevance 单元识别，fixture 不能证明其语义准确率。真正不相关控制卡不生成性能变体。
oracle 要求相关性与全部分析恢复为 gold 才判 fixed；仍不相关判 present；仅翻转 relevant 或
改写其他分析判 unknown。`SEED_VERSION=2`，旧整套结果签名不兼容；原 16 例按 case_id 单独对比。
生产 v2 Research 对 relevance 返回 cannot_fix 并最终升级；fixture 的完整恢复是脚本能力，
不表示生产 v2 重新分析已实现。

第一类使用 #62850 的 CPU 局部缓存释放时延，覆盖“局部/算子层结果外推服务吞吐”错误；现有五张 PR 卡没有独立 GPU 算子时延测量，不伪造这类金标准。后续应扩充真实算子时延种子。引用错配保持 schema 合法，以检测语义错误，而不是只测试 JSON 验证器。

## 两种运行模式

两种模式均调用 **真实 T6 `run_review_loop`**，保留规则门控和全部守卫。

- fixture：真实 `CompositeReviewer` 规则层（其 claim check 是规则式 fake，不是语义评审），`FixtureSearcher` 返回无新证据并计工具调用，`ScriptedResearcher` 在首次修订恢复 gold 分析。reviewer 无法看到 gold 或预期标签，只有 fake researcher 能看到恢复脚本。没有保证所有 gold 放行；误报照实计入。固定 clock=0、token=0，因此 JSONL 字节和指标可复现。
- llm：真实 T7 `LLMReviewer`（通过局部 adapter 适配 T6 签名）、T8 `ResearchAgent`、T9 `SearchAgent` 共用每卡 T3 Budget。补查截止时间为卡片 observed_at，避免新证据越过快照时间。只把当前卡传给模型，不传 gold/expected/oracle。传输或协议错误记录为 execution error。真实模式只由显式 `--mode llm` 手动触发，CI 不调用真实模型。

已有 CI 执行全量 `pytest`，因此自动运行 `tests/test_eval.py` 的 fixture 评估及 HTTP MockTransport 接口检查，无需改 CI YAML 或添加网络步骤。

## 指标定义与 oracle

- 检出率：第一次审查出现预期 `issue_type` **且** `field` 相同的问题 / 该类型的变体数。问题来源可以是 rule 或 llm；不要求模型复述精确的错误句。已有 gold 的同类误报也可能命中这一粗粒度匹配，需结合误报率及逐条记录解读，不能将其当作准确解释错误的比例。
- 误报率：首次 gold verdict 非 pass / gold 数；执行失败或缺少 verdict 也算非 pass。另报 gold 最终非放行率，防止修订后的 pass 掩盖初审误报。
- 修复后放行率：最终 auto_passed 且 oracle=fixed / 全部变体。
- **错误放行率：最终 auto_passed 且 oracle=present / 全部变体**；另报在已放行变体中的错误比例，清楚列出两个分母。
- 轮数为实际进入的轮数；成本为每卡共享 Budget 的累计 tokens、tool_calls、seconds（包括重试和失败前消耗）。fixture 的工具调用是 fake 调用，不产生外部费用；不假设 token 单价。守卫分布从 T6 日志提取，不从异常消息猜测。

oracle 不调用 reviewer，也不读取 pass 或 Research 的“已修复”解释：完整分析内容恢复到 gold 才为 fixed；埋错字段仍是注入值为 present；测量按 measurement_id 跟踪，调换顺序不能掩盖错误。新增说明或改写其他字段不能消除仍存在的错误。其余改写/删结论/删测量为 unknown，需要人工判断，不能自动算修复成功。另报 `unadjudicated_release_rate`，并将错误和 unknown 放行相加作为当前 oracle 的风险上界。这个上界针对已知埋错的判定，不证明卡片没有其他新错误。

回归提示包括检出率/修复放行率下降、误报率/错误放行率/待判放行率/执行失败率上升，以及平均轮数、token 或工具调用数上升。成本上升是待解释提示，可能是更充分审查的代价；墙钟抖动不用于回归门控。报告与 JSONL 指标保持分离：JSONL 不写本次比较文本或当前时间，保证 fixture 连续运行内容一致；Markdown 首次运行与已有基线时的比较段会不同。

## T14 离线验证（2026-10-29）

先在修改前运行 fixture 基线，再按原 case_id 对比；原 16 例的检出、最终放行和 oracle 全部一致。

| 范围 | 首轮检出 | 错误放行 | 分析恢复 fixed | 修复后放行 |
| --- | --- | --- | --- | --- |
| 修改前原 16 例 | 16/16 | 0/16 | 16/16 | 12/16 |
| 修改后原 16 例 | 16/16 | 0/16 | 16/16 | 12/16 |
| 新增 relevance 4 例 | 4/4 | 0/4 | 4/4 | 3/4 |
| 修改后全部变体 | 20/20 | 0/20 | 20/20 | 15/20 |

新增的 `vllm-62850::relevant_as_irrelevant` 已恢复相关性与完整 gold 分析，
但该 gold 原有条件问题仍导致升级，与原 gold 的结果一致；没有放宽相关卡门控以换取放行。
合成 `synthetic-doc-control::gold` 首轮 pass，保持 relevant=false，不进入报告正文。
全部 26 个 case 零执行错误、零 token；gold 首轮误报 1/6（原真实来源子集仍为 1/5）。
这是规则层和脚本恢复的离线结果，不是实际模型重新分析准确率。

## 历史离线基线（2026-10-28，T11 初版）

5 个 gold + 16 个变体，21 个 case，0 执行错误：condition_missing 4/4、number_mismatch 4/4、overclaim 1/2、unsupported 5/6；gold 误报 3/5；修复放行 4/16；错误放行 **1/16（6.25%）**，占已放行变体 **1/5（20%）**；平均 2.2381 轮；0 token、39 次 fake 工具调用；14 次 no_progress。

错误放行来自 `ascend-19550::citation_mismatch`：无测量的定性效果引用到日期，规则层没有发现语义错配。gold 误报涉及 #19716、#62850、#63444：短摘录中缺少度量单位上下文、部分条件为空，以及 GPU 小操作描述触发局部基准判断。未修改审查规则或证据来美化指标。

只有五个真实来源，同一卡派生的变体彼此相关；overclaim 只有两例，六类错误也不是全部错误空间。即使错误放行为零也不能证明安全。开发种子参与过契约和规则设计，不是未知验收集；假修订器能精确恢复 gold，也不代表真实 Research 能修好。下一步应扩充人工接受、按 PR/论文分组隔离的留出集，并独立标注真实 LLM 的 unknown 结果。

## 接口与交付说明

新增接口位于 `src/sage_vllm_daily/eval/`，全部复用 T1 `EvidenceCardV2`、ReviewIssue 和 T6 loop，没有改 schemas.py：

```python
load_gold(suite: Path) -> list[EvidenceCardV2]
generate_cases(gold: list[EvidenceCardV2]) -> list[EvalCase]
assess_repair(case: EvalCase, final: EvidenceCardV2) -> str
calculate_metrics(results: list[dict]) -> dict
compare_results(current: dict, previous: dict | None) -> dict
evaluate_case(case, *, mode, guard, agent_factory, trace=None) -> dict
run_suite(suite: Path, *, mode="fixture", output=None, previous=None,
          guard=None, config=None, agent_factory=None) -> dict
```

文件范围：上述 eval 包、`gold/*.json`、本说明、`tests/test_eval.py`，以及实现子命令所必需的 `src/sage_vllm_daily/cli.py` 三处接入。未修改 T6–T9 或共享 schema，未执行 git 写操作。

验证覆盖：变体合法性和证据不变、六类错误覆盖、独立 oracle、字段匹配、修复/守卫路径、成本和分母、异常脱敏、CLI 退出码、前次比较、两次 JSONL 完全一致、T7 MockTransport 调用及 T8/T9 共用预算。真实付费 llm 运行及五张卡人工批准未执行；不伪称已完成。无需 T1 接口扩展。后续 T7/规则层可利用已暴露的引用错配、短摘录及层级误报案例改进；人工金标准与更丰富算子样本需负责人补齐。

本次验证结果：新增 13 项测试通过，全量 **677 项测试通过**；ruff lint 通过，全项目 66 个 Python 文件格式检查通过；实际 `sage-daily eval --suite examples/eval --mode fixture` 连续执行两次成功，无回归提示。

Windows 沙箱的环境例外：直接 pytest 创建的 mode=0700 临时目录随后无法读取。验证时使用临时 Python 启动器仅将 `os.mkdir(..., 0o700)` 转为继承权限的 0o777，调用 `pytest.main`，并指定 `--basetemp=outputs/test-all-01 -p no:cacheprovider`；未改业务或测试文件来适配沙箱。三个失败时留下的临时目录（`pytest-cache-files-1bniedcd`、`pytest-cache-files-5ruvnlup`、`pytest-of-Administrator`）清理被自动审批以 `blocked by policy` 拒绝，未再尝试删除。最终 ruff 检查只排除这三个临时目录对应模式 `pytest-cache-files-*`、`pytest-of-Administrator`，不排除任何项目 Python 文件。未申请权限或修改 Git 状态。
