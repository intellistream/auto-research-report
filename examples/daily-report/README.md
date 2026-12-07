# 可运行的日报交付样例

全部是合成离线材料，不代表真实采集、性能结果或完整论文 Card。`input.json` 是完整目标批次：7 个工程条目保留 v1 event/analysis，论文用现有 v2 origin 的最小身份投影；各项增加暂定 report_content。接口假设见[契约](../../docs/contracts/daily-report.md)。

`responses.json` 是手工构造的离线模型替身，故意倒置组序和成员序，程序必须恢复稳定身份顺序；不作为固定类别目录或语义标准答案。8 项恰好一次；启动2项、调度2项、Prefill1项、输出/回收2项、论文1项。Prefill 只映射到自身位置，论文不填执行图；返回与回收分别一项，各占唯一位置。其他空章仍保留并显示空章说明；多图位置不再向其他正文章节追加引用列表。各非空章的 intro 是本批合成条目的动态导语测试替身，不是永久章节文案。

```bash
python -m pip install -e ".[dev,report]"
sage-daily assemble-report --input examples/daily-report/input.json --responses examples/daily-report/responses.json --output outputs/daily-report-example
python -m pytest tests/test_daily_report.py
```

期望：退出码0，manifest.status=completed_program_checks、semantic_quality=not_assessed，生成十一章、24段正文、A1—A3/V1—V4/P1、flow.svg/png 和 report.md/docx。五个非空工程章的分组响应同时带章首导语；论文章另一次只取导语，仍直接列 P 条目。默认示例完全离线，不读取密钥。

各 *.schema.json 从同名 Pydantic 类型导出；测试核对源码与 Schema 同步。新增入口不是 SAGE 算子类，因此不冒充 examples/operators/CASES 的额外节点；20个已有节点案例另行完整运行。

真实模型运行将 --responses 改为 --model，默认使用 OpenCode Go 的 `deepseek-v4.1-flash`，先配置 `OPENCODE_GO_API_KEY`；也可显式加 `--backend opencode-go`，覆盖旧终端的后端设置。网络需要时显式 --model-proxy。已完成运行的 responses.json 可在同输入下显式重放到新目录，输入哈希变化则拒绝；不覆盖旧目录，不永久缓存单张 Card 的组名。冻结响应及历史卡片记录的模型名仍代表原始来源，不因当前默认模型变化而改写。

[report.expected.md](report.expected.md) 与 [flow.example.png](flow.example.png) 是本离线响应的实际示例产物；[numbers.expected.json](numbers.expected.json) 是统一编号清单。它们只描述这一批冻结输入，不是固定分类标准。示例Markdown的图片路径指向同目录flow.example.png；运行输出仍使用flow.png。

当前响应文件版本daily-report-responses/0.3：summary为完整正文字符串，不含支持身份；报告版本daily-report/0.4。分章响应新增 intro，输入为0.2；旧0.1/0.2响应不作自动迁移。

Word 导出统一使用 Microsoft YaHei（微软雅黑），标题、正文与来源链接不继承主题字体；manifest.checks.word_font_settings=passed 表示字体声明检查通过，阅读端仍需安装该字体。这不等于实际页面渲染已检查。

Word中的流程图与图题均在正文区域水平居中，manifest.checks.word_figure_alignment记录机械检查结果。冻结响应保持原样，用于程序回归；修改生成提示词不会改变重放文本，不能用重放声称新版导语或归纳已变短。

当前真实实测输出已于2026-11-03被用户确认为初版：26项、17组、6条导语，第一章315字符，Word12页。其输入与原始回复留在本地，不复制进本目录。这里的8项合成输入、冻结响应和预期Markdown已于2026-11-06同步新版章节与唯一图号，继续用于程序回归，与确认初版的真实模型结果明确区分。

实时组稿会核对章首导语与归纳，有原始证据的待核查条目另做来源事实提取与字段核对。当前冻结响应 daily-report-responses/0.3 的可选 pending_prose 保存最终字段替换，重放时按本批输入哈希恢复展示修正。此目录的合成样例用于验证当前格式的组稿和导出。

## 待审核条目共同填图的离线样例

`pending-input.json` 和 `pending-responses.json` 是固定合成输入及模型替身，不调用网络或真实模型：

```bash
sage-daily assemble-report --input examples/daily-report/pending-input.json --responses examples/daily-report/pending-responses.json --output outputs/pending-display-offline
```

四项分别为一项普通工程、一项按标题暂列启动章的待核查工程、一项缺少分类与标题线索而暂列调度章的待核查工程，以及一项待核查论文。三个工程编号全部恰好填图一次，论文 P1 不填图；三项待核查正文均保留末尾核查标记。图下明确说明两项临时位置，不把填图当作分类确认或审查放行。正文不再追加环节定位第四行。冻结响应只验证程序交接及排版，不验证语义质量。

## 单次 Reader 复审的完整离线样例

2026-12-07 对照 PR #118 / `7633398`。`reader-once/` 是独立的合成 PR 检查点，不与上方组稿 `input.json / responses.json` 混用。Card 保留合成上游分析及 `escalated` 历史；冻结审核仅演示来源绑定、最小问题字段修订、逐告警解决及独立发表决定，不代表真实 PR 或模型语义质量。完整输入如下：

| 文件 | 内容 |
| --- | --- |
| [cards.jsonl](reader-once/cards.jsonl) | 一张完整合成 Card，ID 为 `github:pull:vllm-project/vllm:67000` |
| [checkpoint/reader-entries.json](reader-once/checkpoint/reader-entries.json) | 原始 draft 及 source hash |
| [checkpoint/reader-delivery.json](reader-once/checkpoint/reader-delivery.json) | 先前 final、needs_revision 原生回执；final 优先于 draft |
| [sources.json](reader-once/sources.json) | Card ID → source ID → 精确合成原文；离线模式无需采集包 |
| [corrections.json](reader-once/corrections.json) | 该目标的旧 source/fields hash 及仅修改 problem 的补丁 |
| [responses.json](reader-once/responses.json) | `validate-reader-once-responses/1` 回复，绑定原 cards 字节、来源及修订后四字段 |
| [responses-budget.json](reader-once/responses-budget.json) | 同输入的冻结预算耗尽，演示不放行与退出码 2 |

先创建 `outputs` 父目录；各输出目录必须不存在。在仓库根目录运行：

```bash
sage-daily validate-reader-once --input examples/daily-report/reader-once/cards.jsonl --reader-checkpoint examples/daily-report/reader-once/checkpoint --targets github:pull:vllm-project/vllm:67000 --corrections examples/daily-report/reader-once/corrections.json --sources examples/daily-report/reader-once/sources.json --responses examples/daily-report/reader-once/responses.json --output outputs/reader-once-ready
sage-daily validate-reader-once --input examples/daily-report/reader-once/cards.jsonl --reader-checkpoint examples/daily-report/reader-once/checkpoint --targets github:pull:vllm-project/vllm:67000 --corrections examples/daily-report/reader-once/corrections.json --sources examples/daily-report/reader-once/sources.json --responses examples/daily-report/reader-once/responses-budget.json --output outputs/reader-once-budget
```

第一条期望退出码 **0**，单项从 `expert_required` 到 `ready`、Reader 从 `needs_revision` 到 `verified`，`patch_count=1`、`validation_calls=1`、`model_calls=0`、`replay_calls=1`。第二条期望退出码 **2**，单项 `retryable`、整批 `blocked`，`exit_reason=budget_exhausted`，历史告警仍未解决。两条均无网络/模型调用，原 Card 的 escalated 状态保持。每条成功落档都恰有 8 个文件：

- `cards.jsonl`：输入原字节；`reader-entries.json`、`reader-delivery.json`：新检查点。
- `reader-receipts.json`：`reader-receipt/1` 独立不可变回执；`publication-decisions.json`：`publication-decision/1` 整批和单项决定。
- `source-review-corrections.json`：本次补丁；`validate-reader-once.json`：`validate-reader-once/1` 次数/哈希/状态审计；`responses.json`：该工具专用冻结回复。

Python API 使用另一个新输出目录，直接返回上述审计：

```python
import json
from pathlib import Path
from sage_vllm_daily.daily_report.reader_once import validate_reader_once

fixture = Path("examples/daily-report/reader-once")
result = validate_reader_once(
    fixture / "cards.jsonl", Path("outputs/reader-once-api"),
    reader_checkpoint=fixture / "checkpoint",
    targets=["github:pull:vllm-project/vllm:67000"],
    corrections=fixture / "corrections.json",
    sources_by_id=json.loads((fixture / "sources.json").read_text(encoding="utf-8")),
    responses=fixture / "responses.json",
)
assert result["publication"]["status"] == "ready"
assert result["items"]["github:pull:vllm-project/vllm:67000"]["model_calls"] == 0
```

空补丁 `fields={}` 可显式只复审；完整字段名、实时归档/模型模式、预算和输入互斥规则见[调用指南](../../docs/daily-report-assembly.md#单次-pr-reader-复审)。CLI 只有整批 ready 返回 0，其余决定和输入错误均返回 2；预检错误可能没有输出。非目标缺 delivery/receipt 且无独立回执时按缺记录阻止放行，不新增调用；现有回归见 `tests/test_validate_reader_once.py`，覆盖 missing/blocked 与输入原字节保留。此工具不生成 Word、概览或图，不加入 `examples/operators/run_examples.py` 的 `CASES`，也不增加 SAGE 节点。

复核这些示例可运行 `python -m pytest tests/test_validate_reader_once.py tests/test_reader_publication.py tests/test_reader_multispan.py`；上述 CLI/API 也须实际执行，不能用测试通过替代示例验证。
