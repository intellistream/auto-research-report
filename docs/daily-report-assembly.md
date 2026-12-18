# Card 动态聚类与日报组装初版

2026-11-24：论文关系审查及选证修订进展见 [PR68后续核对](pr68-followup-20261124.md)。独立交付检查会拒绝已知的步骤反转、全系统收益局部归因和模拟/实测比较对象错误；该规则覆盖有限，发布前仍需人工核对。选证失败只局部重试一次，最终manifest保留needs_review、具体绑定错误及next_action=repair_evidence_plan。

本页描述2026-11-03用户确认的初版基准：包含图片与图题居中、当天动态章首导语和精简的第一章归纳。目标Card交付文件到固定十一章日报的入口已实现。2026-11-04 已接通生产 EvidenceCard，详见[生产链集成接口与命令](contracts/agent-report-handoff.md#2026-11-04-生产链集成)。当前输入为0.2，报告为0.4，冻结响应保持0.3；只接受当前输入和报告版本。

本阶段新增实际可执行入口 `sage-daily assemble-report`，将已交付的 Card 按上游章节归集，章内动态分组，程序组装固定十一章并导出 Markdown、Word 与复用母版的 SVG/PNG。输入目标结构及依据见[接口说明](contracts/daily-report.md)。它直接调用生产领域实现，不是只生成一份展示计划。

第九章为输出返回与状态更新，第十章为资源回收与缓存保留，第十一章为论文。标题的沿用、生成和失败状态记录在 `titles.json`。采集范围、归档说明和上游复核状态保存在诊断与台账。生产读者稿使用来自归档的具体中文内容。章节仍由上游分类决定，分组模型负责章内归类与导语。

## 安装与离线运行

在仓库根目录运行，Python 3.11 及以上：

```bash
python -m pip install -e ".[dev,report]"
sage-daily assemble-report --input examples/daily-report/input.json --responses examples/daily-report/responses.json --output outputs/daily-report-offline
```

输出目录必须不存在，防止覆盖旧版本。图需要中文字体：Windows/WSL 自动检查系统微软雅黑路径，Linux 检查 Noto CJK 标准路径；其他部署使用 `--font-file /path/to/CJK-font.ttc`，可重复指定。不修改固定母版，不捆绑系统字体。CI 在 Linux 安装 Noto CJK。

## 真实模型入口

```bash
sage-daily assemble-report --input delivered-cards.json --model --output outputs/daily-report-model
```

组稿默认使用 OpenCode Go 的 `deepseek-v4.1-flash`，通过环境变量 `OPENCODE_GO_API_KEY` 配置凭据。Word 条目使用「问题」「优化方法」「效果与边界」三段式。生产组稿可直接从同批归档为上游待审条目写出实际内容，分析和核对失败原因写入运行台账。归档不足以生成可用正文时，运行结束在读者稿阶段并保留诊断。已生成内容仍有待核对的事实时，运行清单记录待审状态。

章首导语和本日归纳对照实际展示正文核对。首章读取当天全部展示条目，按共同问题和代表做法组织。测量读数留在条目正文。首章用词与正文沿用同一份术语转换，并在核对前作用于实际展示文字。

网络确实需要已配置代理时，可显式增加 `--model-proxy http://127.0.0.1:7890`；该选项优先于SAGE_DAILY_MODEL_PROXY，只作用于本次模型客户端；完整生产链可在当前进程配置SAGE_DAILY_MODEL_PROXY统一各阶段模型连接。不继承任意环境代理，不改全局网络设置。无凭据代理 URL 才被接受。个人端点/代理不作为共享 CI 运行条件。

## 程序执行顺序

启用论文高价值筛选后，已有日报先用 `--paper-screen-only` 沿真实 SAGE 筛选阶段封存相邻 `.paper-screen/selection.json`，停止在正文与归纳前。逐篇选择清单交付后，显式用 `--paper-selection-checkpoint PATH` 及调度器绑定的 SHA 恢复。组稿校验完整候选、同版来源、父 Card 和 reader 字节，只对 PR 加入选论文生成 active 正文、目录和概览引用；全部原 Card 和完整父 reader 归档保留。存在待核选择或入选正文未通过时仍阻止成稿。零篇论文入选时，论文导语说明本轮高价值取材为空，原采集/相关性数量另行保留。[完整选择契约](contracts/paper-screening.md)

CLI 读取参数，调用 [orchestration/daily_report.py](../src/sage_vllm_daily/orchestration/daily_report.py)。该入口读取信封与适配器投影，按工作身份稳定排序，程序分章；分组模型仅读取当前章，生成动态关系、组名和当天的简短章首导语。验证当前章身份集合的覆盖、唯一性与引用后，程序整理组序、取回原文、编号，并把最终整报条目交给归纳生成。最后填固定母版、输出图像与两种格式，核对机械一致性并写终态。

实现分别在 daily_report/adapter.py、assembly.py、generation.py、diagram.py、render.py；公共模型在 contracts/daily_report.py。分章响应包含当天导语intro、动态分组关系与标题groups；归纳请求每项的上游章节与三段原文，直接输出完整中文正文，程序整体插入第一章。生成提示词作为包资源分发，母版与 PR26 的原始 SVG 字节一致；文档编号工具委托同一个运行实现，避免两份算法漂移。

生产路径为 `run --daily-report`。卡片审查结束后由 WriteReportCards 写入正文和凭据，SaveRun 保存交付文件后再调用十一章组稿。也可以用 `assemble-report --input cards.jsonl --date YYYY-MM-DD --model` 从已有卡片及相邻写作凭据开始。独立入口的旧分析兼容需要显式指定 `--allow-legacy-analysis`。

使用 `--verify-reader` 对照归档核对实际展示的标题和三栏，逐条结果见 `reader-delivery.json`。所有入稿 PR 使用「问题、优化方法、效果与边界」三个段落，首章使用实际展示文字。旧命令的 `--compact-report` 作为 `--verify-reader` 的兼容写法，已有压缩回执仍可通过 `responses.json` 重放，导出时按三段展示。

首章核对分别检查主题句和对应单条正文的例子。如果例子通过而主题句未通过，先只修主题句。局部修订仍未通过时保留已核对的完整段落，从全日展示条目重新选择能说明同一工程问题的例子，追加一次写作和独立核对。

首章复核会标出对应条目中明确的可选开关及旧故障未复现等句子。复核按该句允许引用的正文判断适用范围。读者稿引用与归档服务日志冲突的吞吐比例时，程序仅对明确配对的同指标、同负载读数核算。能定位到稿件里的单项比例时直接改用原始读数，再执行独立核对。旧回执续跑也会重新检查。

正文明确区分了某架构或模式下的新旧路径时，首章核对也带上这两种路径的原句。方法中的轮询间隔或超时若可唯一绑定到合入代码的定义和同路径使用处，核对该参数与代码是否一致。实测仍按原试验设置归因。冒烟测试使用的替代权重或模拟传输只限定该次观察结果。

新稿的方法栏末尾如果重复了效果栏同条件的完整实测句，程序删去重复句后再独立核对。效果段若在紧接的下一句明确交代同组数据的测量版本，复核以该句限定范围。Word 和 Markdown 均用粗体标出三栏标签。

效果栏中的两项百分比若可唯一对应到同一组归档表格，核对该句是否交代了对应的并发数、批大小或词元上限。允许沿用明确指向同一组试验的限定。若能定位缺少条件的唯一稿句，先补入条件再独立复核。原稿回执续跑及短讯核对也检查条件是否属于该组读数。

同一组服务读数和配置表可唯一配对时，明确写成固定并发的配置上限会改为并发上限，再独立核对。其他试验的设置不能用来限定这组读数。标题明确写出迁到设备或主机时，方法须解释实际迁移的处理。标题已有来源支持而方法只交代了另一项设置时，带上标题引文修订方法。

短讯压缩从已有引文的全文里保留明确的输入范围、开关、拒绝条件及回退路径。把这些原句片段留在对应栏，再缩短其余步骤和重复说明。程序先检查这些片段仍在，再独立核对短稿。篇幅不够或复核未通过时沿用完整三栏。

效果栏若逐句出现在优化方法中，且没有独立的实测或验证结果，退回效果栏。改写应使用当前原文给出可确认的开销变化、适用范围或失败边界，再独立核对。只有一个段落的来源组可按其唯一段落绑定，含多个段落的来源组仍要求具体段落编号。

紧凑模式提供版本化取材包时，对实际显示的标题和三栏另做一次独立原文核对。`reader-delivery.json` 保存逐栏引文位置、关键结果和边界对应的稿件原句，以及修订前后的判定。首章按段核对，并在 `reader-overview-review.json` 中记录段落对应的正文条目。卡片审查与读者稿审查分别计入清单。

读者稿核对同时给原始证据段和实际稿件句子编号，程序依据回执中的编号回填精确文字，保留旧回执的逐字引文读取能力。首章读取全体展示条目，一次起草一到两个共同主题，再逐句核对主题和代表做法的来源。每个代表做法只使用其指定条目，主题可跨推理阶段归纳共同开销。重试保留已核对的完整段落，只修订和复核其余内容。重试后主题仍未通过时，保留已独立核对的做法及各自的来源，回执以 `lead_verified: false` 标明该段缺少通过的主题句。读者稿与逐条核对结果在每项完成后保存，运行中的 manifest 记录当前阶段。

使用 `--reader-checkpoint` 指向上次组稿目录可继续读者稿核对，该选项同时启用 `--verify-reader`。程序逐条核对当前完整来源包和稿件摘要，再校验旧回执的原文及稿件定位。有效回执直接复用，回执失配时重新核对，来源变化时重新起草。`reader_reused_drafts` 和 `reader_reused_reviews` 分别记录复用数量。首章按本轮实际展示文字重新生成。模型服务重试后仍返回 HTTP 429 时，已启用读者稿核对的组稿会结束本轮并保留已有稿件和回执。运行清单记录 `model_rate_limited` 与服务返回的可用重试间隔，可从这次目录继续。

代码补证纳入的条目会把已引用的差异片段重新定位到本次采集的版本后优先送稿。没有符合截止时间的 PR 正文、且所有代码引文均能重新定位时，读者稿使用该版本的代码说明机制和边界。

`run --daily-report --direct-reader-writing` 从来源包直接写读者稿，初析和卡片审查照常执行。已有卡片也可以用 `assemble-report --direct-reader-writing --source-collection` 续跑。PR 输入需要保留卡片旁边原有的 `pr-inventory.json`；全部输入都是已通过独立审查的论文时，只需原始采集包，无需 PR 清单。论文先从固定版本原文选定代表结果和关键边界，再围绕同一组证据写“研究问题、优化方法、效果与边界”，最后独立核对三段与标题；不再先拆成代码 PR 的大量中间事实。论文来源总量限 32,000 字符，超限明确报错，不会静默丢掉后面的实验章节。所有展示条目须通过独立原文核对才进入组稿。复核区分代码实现、测试覆盖、作者报告的实验和本项目实际复现。旧回执的结果若只引用测试代码差异，会重新核对。仍需修订时保存逐条回执和候选台账，可用 `--reader-checkpoint` 继续。

论文直接写作在原有稿件审查通过后，额外请求一次独立关系核对，分别检查方法步骤、效果归属、比较双方。模型指定完整栏位，程序绑定该栏全部文字、原文精确引文及两侧哈希；三个维度均支持才能继续。矛盾或证据不足保留 `paper_relations` 回执并停止导出，manifest 的下一动作为 `review_paper_relations`。旧检查点缺少关系回执时保留合格草稿并重新核对；显式冻结响应重放不能跳过该要求。回执有效时可直接复用，不重复请求。该检查使用 review 角色的独立请求，不保证与写作模型相互独立，仍需人工发布审核。

2026-12-07（PR #118）核对：直接写作在既有组稿阶段新增独立 Reader 放行守卫，最终按真实展示字段、来源、版本及上游历史计算 `PublicationDecision`，不是仅凭 Card 或 Reader 的状态放行。Python API `run_daily_report(..., direct_reader_writing=True, isolate_reader_failures=True)` 可只将 ready 项用于正文、概览和图，并明示其他缺项；隔离默认关闭，只是 API 参数，没有对应 CLI 开关。候选台账仍保留 pending，原 Card/历史/费用不变；部分就绪不代表整期可发布。单段和独立多段共用数值、设备对源核验，详见[Reader 合同](contracts/daily-report.md#展示多-span-与原文重绑)。新增的是组稿内部守卫与独立工具，不新增 SAGE 节点或连接，职责沿用[原登记](contributing/ownership.md)。

证据计划若仅缺数字条件引用，第二次请求改为只选择缺口事实的引用补丁；事实、scope、原有引文和未报错项保留。程序只合并模型明确选择的引文并重新校验全部事实，每项仍限八条。模型不能删掉硬件条件来使检查通过。一次补引后仍缺证据、补丁越界或引用超限，保留 `needs_review` 和 `repair_evidence_plan`，不重跑整条写作流程。

数字缺口的候选提示优先覆盖不同缺失值，再参考硬件等英文名称的重合，避免前五段都命中同一个常见数字。提示仍至多五段；未覆盖数字列入 `unhinted_numbers`，不自动选择引用或放宽绑定。`scripts/check_paper_citations.py --case fa3|mooncake` 可以用归档的固定版本HTML复跑两种受控漏引场景，仍属于开发检查。

首章从全部展示条目提炼主题。每句复核只读取该句允许引用的正文。例子都通过时只重写未通过的主题句。主题已通过且修订仍使用该主题的来源时，保留已核对的例句，单独复核补写的例子。主题未完成来源核对时，运行清单将 Word 标为验收稿。

直接写作时，已有确认的栏目继续复用。上游只有提案或缺少栏目时，组稿根据匹配版本的原文独立复核。归类确认后，正文、流程图和条目编号一起更新。未确认的栏目记在验收台账，回放保留同样的质量状态。

初稿和修订稿的核对回执均检查引文编号、稿件定位及字段结构。仅有附加字段时，取原合同字段并继续核对。必要字段或引文无效时，对同一稿件做一次定向重核。保留原表读数时，在对应结果处注明会改变判断的被测版本、部分缓存口径或替代权重条件。相邻的独立试验按各自条件核对。旧回执也复放这些检查，条件缺失时进入定向修订。修订稿通过复核后才替换原稿，修订和复核的记录见 `reader-delivery.json`。

默认后端与 `--backend opencode-go` 均固定请求 OpenCode Go 的付费 `deepseek-v4.1-flash`，发送关闭思考的请求参数，凭据为 `OPENCODE_GO_API_KEY`。需要保留旧模型对照时显式选择 `--backend longcat`。若工作区限制了 DeepSeek，在 OpenCode Console 的 Settings › Privacy 中检查 Regions 是否允许 Global。若希望只消耗 Go 套餐额度，在 Go 页面关闭 Extra Usage。参见 [OpenCode Go 文档](https://opencode.ai/docs/console/go/)。

## 单次 PR Reader 复审

本节针对包含 PR #118 的当前 main，历史发布标签不因此增加此命令。`validate-reader-once` 对每个显式 PR Card 最多应用一次字段补丁、执行一次原 Reader 审核；不调用 writer、位置重判、章节分组、概览或 Word/图导出，也不自动循环修复。每目标默认总 token 预算 16384、时间预算 120 秒、工具调用为 0；模型请求禁用 rate-limit 自动重试。

下面命令在仓库根目录执行，完整合成 fixture 位于 [examples/daily-report/reader-once](../examples/daily-report/README.md#单次-reader-复审的完整离线样例)，全程离线：

```bash
sage-daily validate-reader-once --input examples/daily-report/reader-once/cards.jsonl --reader-checkpoint examples/daily-report/reader-once/checkpoint --targets github:pull:vllm-project/vllm:67000 --corrections examples/daily-report/reader-once/corrections.json --sources examples/daily-report/reader-once/sources.json --responses examples/daily-report/reader-once/responses.json --output outputs/reader-once-ready
```

先创建 `outputs` 父目录，输出目录本身必须不存在且与所有输入目录分离。`--targets` 是非空、唯一的**完整 Card ID**列表，只接受 PR，不是裸 PR 编号或论文 ID。`corrections.json` 恰好覆盖这些目标，每项只能有 `source_hash`、`fields_hash`、`fields`：前者绑定当前完整来源包，后者绑定检查点 `final`（没有时取 draft）四字段；`fields` 只列实际变化的合法字段，空对象表示只复审。示例里的哈希均为真实 fixture 计算值，不能手填占位哈希用于生产。

Python API 等价调用（返回审计 manifest，不返回报告路径）：

```python
import json
from pathlib import Path
from sage_vllm_daily.daily_report.reader_once import validate_reader_once

fixture = Path("examples/daily-report/reader-once")
manifest = validate_reader_once(
    fixture / "cards.jsonl",
    Path("outputs/reader-once-api"),
    reader_checkpoint=fixture / "checkpoint",
    targets=["github:pull:vllm-project/vllm:67000"],
    corrections=fixture / "corrections.json",
    sources_by_id=json.loads((fixture / "sources.json").read_text(encoding="utf-8")),
    responses=fixture / "responses.json",
)
assert manifest["publication"]["status"] == "ready"
assert manifest["model_calls"] == 0  # 冻结回复重放；每目标 replay_calls=1
```

真实归档模式用 `--source-collection COLLECTION --date YYYY-MM-DD` 替换 `--sources FILE`，用 `--model` 替换 `--responses FILE`，按需显式 `--backend opencode-go`，仍须沿用同批次 source hash。API 对应用 `source_collection=Path(...), day=date(...)` 代替 `sources_by_id`；`responses / client / config` 必须三选一，实时模式提供已有 `LLMClient` 或 `ModelConfig.for_report("opencode-go")`。来源集合与预冻结 sources 也必须二选一。旧检查点若按无限制上下文生成，才显式使用 `--no-limit-context` / `keep_limit_context=False` 匹配原来源，不借此掩盖哈希失配。模型参数不能与冻结响应混用。

| 最小输入 | 要求 |
| --- | --- |
| `cards.jsonl` | 原始完整 v1/v2 Card，每张唯一；按原字节 SHA 绑定并复制到新档 |
| `reader-entries.json`、`reader-delivery.json` | 检查点目录中的 JSON 对象；draft 带 `source_sha256` 与完整四字段，已有 final 优先；`reader-receipts.json` 可选 |
| `corrections.json`、`--targets` | 明确的目标白名单、旧来源/字段哈希及最小补丁 |
| 来源 | 完整、哈希验证的采集包及日期，或全部 checkpoint 条目的 `card_id → source_id → 原文` JSON |
| 审核方式 | 实时模型，或独立 `validate-reader-once-responses/1` 冻结回复；不是组稿的 responses 格式 |

成功写出新目录时固定有 8 个文件：`cards.jsonl`、`reader-entries.json`、`reader-delivery.json`、`reader-receipts.json`、`publication-decisions.json`、`source-review-corrections.json`、`validate-reader-once.json`、`responses.json`。其中审计为 `validate-reader-once/1`，记录每项旧/新 Reader 与发布状态、补丁数、审核/模型/重放次数、耗时和退出原因；发布决定与不可变回执另存。旧输入和检查点不覆盖；非目标保留，不新增审核调用，旧回执仍按当前来源和最终文字重新判定可否放行。

每项审计的 `normalizations` 记录三种机械兼容：无历史断言时将空 `prior_claim_reviews` 数组转为对象、删除输入回声 `review_scope`、仅将完整且无冲突的四个平铺栏位装入 `fields`。其他未知键、冲突、缺栏及不合法的历史告警消解仍严格拒绝；所有兼容结果继续经过完整合同与事实绑定门禁。`responses.json` 保留原始返回，便于重放核对。`validation_errors` 只记录脱敏的结构路径 `loc` 和错误类型 `type`，任意未知键名隐藏为 `<unknown>`；`exit_reason=invalid_review` 表示协议形状失败，事实或绑定失败保留各自原因。新建 `unverified` 回执携带当前校验器版本和真实失败原因，仍不获得发布资格；历史缺版本回执仍由 `validator_version_mismatch` 阻断。

CLI 在**整批** publication 为 `ready` 时返回 **0**；`partial / blocked` 返回 **2**，仍会保存上述完整审计。配置、输入、哈希或路径预检失败也返回 **2**，但不保证有输出目录，需同时查看 stderr 和产物是否存在。API 对运行后未就绪返回 manifest，对输入/路径错误抛 `ValueError / OSError` 等异常。缺记录的非目标项不会自动通过：审计可为 `old_reader_status=missing`、`new_reader_status=unverified`、`new_status=blocked`；详见[缺记录合同](contracts/daily-report.md#单次复审与缺记录)。取得 ready 只更新检查点，之后确需最终排版时再显式组稿；该命令不发布日报。

## 输出、失败与检查边界

下表中的 `manifest.json` 是组稿输出目录内的**子清单**。
完整 `run --daily-report` 成功收尾还会在其上一级运行目录写 `daily-report-result.json`，
并把原父级四项收尾字段迁入该索引，父分析清单不再为登记成功结果而改写。
两个固定相对路径、完整字节摘要、局部合成示例与只读核对方法见
[结果索引契约](contracts/report-and-artifacts.md#daily-report-result)。

独立 `assemble-report` 不写这份父级索引。索引仅供定位结果，不取代子清单或原发布门禁；
旧档不自动改写，失败路径仍可能改父状态并抛出异常，不能据索引缺失推定可重跑或可发布。

| 文件 | 用途 |
| --- | --- |
| input.json / normalized-cards.json | 原始 Card 全量与只用于组装的集中投影 |
| responses.json | 已核对的当天导语、规范化分组、归纳、可选的待核查字段替换和输入哈希。可用 --responses 显式重放 |
| report.json / numbers.json | 冻结报告结构与统一编号图位置映射 |
| report.md / report.docx | 相同顺序与正文的 Markdown、原生可编辑 Word 段落和来源超链接 |
| flow.svg / flow.png | 固定母版填号，2200×2100；全部展示工程条目唯一位置，待审核工程条目同样有唯一图号，论文无图号，空位置清空 |
| model.trace.jsonl | 仅真实/注入模型模式产生的安全调用元数据和用量，无凭据或模型正文 |
| reader-binding-failures.json | 仅选证或论文关系绑定失败时保存的有界结构化候选、原回复 SHA256/长度、截断标记与所选来源定位摘要；不是审核回执，不含完整模型回复、提示或 HTTP 内容 |
| reader-receipts.json / publication-decisions.json | 启用 Reader 交付核对的组稿保存独立证据回执与单项/整批放行决定；不能用诊断替代 |
| validate-reader-once.json | 仅单次复审工具产生的审计；该工具的 8 文件清单见上节，不产生 report.docx 或 flow |
| titles.json | 每项原题、最终中文标题、完成状态与安全失败代码 |
| manifest.json | 终态、执行阶段、检查结果、耗时、输入及产物哈希 |

读取、分组、归纳、填图或导出异常时终态为 failed，保留已经产生的部分文件和安全错误类型；适用时附结构错误位置或固定错误原因。部分 Markdown 成功不算整报成功。配置错误或目标目录已存在在运行前返回退出码 2，不覆盖历史目录。失败没有人工接管节点。

通过的检查包括 Card 集合恰好一次、章归属、原文及来源保留、稳定排序、编号连续、章首导语非空与单段格式、归纳正文非空与基本输出格式、图位置与母版固定结构、Word 文本/链接/图片字节与 Markdown 一致性。Word 的正文、各级标题、关联字符样式和来源链接均显式指定 Microsoft YaHei（微软雅黑）的中英文字体，移除模板残留的主题字体覆盖；程序同时检查字体设置。流程图和图题段落在正文区域水平居中，导出检查同时验证这两个段落的居中设置。阅读端需要安装该字体，未内嵌或分发系统字体。程序检查不验证事实、分组优劣、近义标题、归纳句意、设备性能或 Word 所有页面的视觉排版。运行清单明确标记页面检查未执行；开发阶段另做渲染检查，不把人工逐页查看加入日常运行。

## PR26 独立入口的历史验证与限制（2026-11-03）

合成离线样例覆盖工程章、论文章、空章、多成员组、跨图位置、Markdown/Word导出、冻结响应重放与失败终态。当前64项报告测试覆盖章节隔离、成员恰好一次、动态导语、PR引用在重新编号后保持不变、论文无二级组、图中多位置不复制正文、字体设置、中文编码、Schema及导出一致性。本次提交前统一验证：全量1303项pytest通过（含64项报告针对性测试，2条既有warnings），ruff、格式和diff检查、18个旧算子示例及旧fixture demo均通过。提交阶段没有追加模型调用；远端CI以本提交的实际结果为准。

开发实测使用从日报整理的26项测试Card，一轮7次实际模型调用完成导语、分组和归纳；输入不是实际上游交付，未重新核验PR事实。当前确认样本包含26项、17个二级组和6条章首导语，7次模型调用、20694 token、43.393897秒。第一章由上轮841减至315个字符；Word12页，图片和图题居中，已逐页查看。用户确认其作为初版，保留模型首轮原始输出，没有人工重写或反复生成挑选结果。原Word、真实样本、响应、trace和本机路径材料留本地，不纳入仓库。

当前已知问题：

- 部分组只是把几种操作用“与”连接，共同方法或问题不够明确；二级标题曾把显存写回误称为“落盘”。
- 导语重复分类和篇幅问题已通过任务说明调整，并以当前实测效果纳入初版；个别原因、作用或条件概括不准仍归入模型能力待改进项。导语继续按当天条目生成，不使用固定文案。
- 本日归纳仍可能混写不同条目的作用、条件或验证层级，不能将算子结果统一扩大成服务层收益。
- 当时真实 Card 尚未接入；2026-11-04 已增加生产适配与主链调用，见[集成实测](agent-report-integration-20261104.md)。程序通过仍不代表语义验收通过；运行时不检查办公软件实际分页和字体替代。

## 正文归属和稳定引用

各条正文只按Card.chapter收录一次。当前diagram_nodes由新一级分类确定唯一位置，不再接受旧多位置声明，不再向其他正文段落生成“V9见第七章”列表。非空章在章标题与二级标题之间显示当天动态intro；论文只有导语及P条目，空章使用无条目说明。

上游正文引用其他工作时保留仓库/PR身份，不提前写日报A/V/P编号。旧日报反构测试输入中仅一处已确认的“V9”被改为“vLLM PR #64980”，并另存新输入版本；其他字段及历史输入不改。程序保留这种稳定引用，不猜测任意自由文本旧编号，也不重新改写上游三段。

## 当前版本

- 输入仅接受daily-report-input/0.2；分类仅接受inference-v2，不保留旧分类读取、升级和历史记录字段。
- 输出仅接受daily-report/0.4：DailyChapter新增intro，删除旧references；summary仍为完整正文字符串。
- 冻结响应daily-report-responses/0.3：每个非空章保存intro和groups；论文groups为空。旧0.1/0.2响应保留，不自动转换或冒充当前响应重放。
- 每个非空章生成导语后再做一次独立事实核对。工程章同次生成二级分组及组名，论文章只生成导语。有已核实条目时生成并核对本日归纳。26 项无论文测试批次合计 7 次是早期版本的记录。中文标题缺项走单独补全，原 Card 审查状态保留。

本初版的接口、模板、合成案例和Schema已同步。提示词继续迭代，暂不作为生产发布或语义质量保证。


## 已纳入初版的三项调整

按用户确认，先处理图片/图题居中、章首导语重复标题且偏长、第一章本日归纳过长三项。图片和图题由导出器统一居中并加入机械检查；分章提示词明确导语负责引入章节关注点，二级标题负责区分具体类别，禁止把分类目录串成一句话；归纳提示词改为开篇提要，只取少数重要主线，具体机制、数据和大部分条件留后文，不恢复固定段数或字数限制。

其他分组合理性、术语、因果及结论归属问题，按本轮要求归入模型能力问题暂缓。本次不扩大修改这些部分，也不新增模型复核、自动重试、文本截断或模型调用。新版提示词已完成用户授权的单轮真实实测，当前效果经用户确认为初版。冻结响应重放只验证排版与程序行为；本次确认不代表在更多日期或负载上已验证语义稳定性。

## 2026-11-07 事实核对维护记录

| 检查项 | 实际文件 | 结论与依据 |
| --- | --- | --- |
| 算子说明及上下游边界 | docs/operators/analysis/analyze-events.md；docs/operators/report/report-review-loop.md；docs/contracts/agent-report-handoff.md | 已更新首次分类时序及独立组稿事实核对边界。RenderDraft、SaveRun、WriteReportCards 的算子签名与原 Card 交接无变化，已核对对应页面 |
| 案例、登记及运行 | examples/operators/run_examples.py；examples/operators/README.md；tests/test_daily_report.py；tests/test_production_daily_report.py；tests/test_section_classifier.py | 20 个案例及 CASES 无变化且全部执行通过。新增来源方向修正、字段保留、无锚点拒绝、量级转述拦截及 Word/冻结重放回归 |
| 公共契约与引用样例 | docs/contracts/daily-report.md；examples/daily-report/README.md；examples/daily-report/{input,responses}.json | 已更新可选 pending_prose 与来源核对行为。Card、报告公共模型及 Schema 不增字段，已核对当前格式的冻结样例及离线导出 |
| 总索引、图中位置和总览 | docs/operators/README.md；README.md；docs/architecture.md | 算子索引、计数、执行图节点和连接已核对无变化。总览补充独立组稿内部核对及展示响应行为，新增的是生成器内部调用 |
| 主责与接收评审方 | docs/contributing/ownership.md | 已核对无变化，现有分析与组稿负责人边界保持原样 |

本轮真实模型验证固定使用既有 PR 与 Card，未执行搜索发现。历史原始输入及旧输出保留，展示替换不改变原 Card 的审查状态。小批验证用于检查已发现的事实错误，仍需跨日期与更大样本语义验收。

实际离线验证完成于 2026-11-07，pytest 2243 passed、3 skipped，另有两项既有序列化 warning；ruff check、ruff format --check、20 个算子示例及当前格式的冻结响应导出通过。新版展示替换的 Markdown、报告 JSON、编号、标题和规范化输入已完成同输入精确重放。Word 完成文本、来源和图像等程序检查，原生 Word 逐页预览本轮超时，视觉验收尚未完成。

真实固定卡回归中，旧 #59383 的相反顺序在新字段复核中被拒绝，最后单卡组稿自动重写并复核通过；归纳样例 #65423 保持定性概括，正文分别保留子模块与整个配置模块的实测范围。四卡批次仍有字段无法确认而使用待核对说明。重复实测也显示简短布尔核查会漏错，本轮改为先展开来源关系与草稿关系，再裁定；单例通过不能推定整体准确率。

2026-11-08 同步到 main@e0a4054 后，按当前十一章契约完成离线验证。全量 pytest 2268 项通过、3 项跳过，保留两项既有序列化警告。Ruff 和 20 个算子示例通过。普通及待核查混合样例均导出十一章，旧日报输入 0.1 在 CLI 入口被拒绝。

2026-11-08 待核查正文回归。固定使用相同的四张历史 PR 卡片重新组稿，#62647、Ascend #20857 和 #59383 的问题段均恢复具体描述，#59383 的淘汰方向与来源一致。四条保留原核查状态，原始 Card 文件逐字节一致。冻结重放恢复相同的报告、展示投影、编号和标题。全量 pytest 2272 项通过、3 项跳过，Ruff 和 20 个算子示例通过。此结果覆盖固定样本的组稿环节。
# 从读者检查点离线续装

`sage-daily assemble-from-checkpoint` 只读取已封存的 `live-*/daily-report` 检查点，在新目录导出四件套和复核清单，不创建模型客户端，也不重跑采集、初始分析或审读。

```powershell
sage-daily assemble-from-checkpoint --checkpoint <attempt-0003/generate/2026-12-08/live-bb5fce853f00> --date 2026-12-08 --output <new-live-directory/daily-report> --font-file <CJK-font-file>
```

部署后也可通过已有 `entrypoint.py assemble-from-checkpoint` 使用相同参数。输出目录必须尚不存在，且必须在源检查点目录之外。命令校验源 manifest 声明的全部文件哈希，保留原草稿和审读文件原字节，并写出 `source-checkpoint.json`；新 manifest 记录 `generation_mode=checkpoint_assembly`、`model_calls=0`。旧检查点没有 `projection-input.json` 时，使用封存的原生 Cards、合入清单和论文选稿记录重建显示位置。

直接读者写作按“完整草稿数 / 应写条目数”判断交付门槛，默认 85%，由 `SAGE_DAILY_MIN_COMPLETION_RATIO` 调整；零草稿或低于门槛仍报 `report_completion_below_minimum`。分母包含选中论文、应写 PR 和初始分析失败项，已筛除论文和初筛 pending 独立留痕。`automation_readiness.basis=written_drafts` 及其身份列表使调度器能重核计数；自动审读通过比例不再阻断预览出稿。

所有完整草稿均保留在正文，包括 `unverified`、`needs_revision`、缺收据以及发布决策 `expert_required`、`blocked` 的条目。原始收据和发布决定不升级，待审正文有 `needs_review` 标记。`review-checklist.json` 按条目合并筛选待核、分析失败、写作缺项、读者审读和发布告警，保留各原因、原状态、标题及人工核对提示。

有待核项时正常返回 0，交付状态为 `complete_with_pending`、`review_status=needs_review`、`publication_ready=false`。四件套为 `report.md`、`flow.png`、`report.docx`、`report.json`，另有 `manifest.json` 和复核清单。离线续装优先沿用条目集合、栏目和四字段完全相同的既有成稿归纳与分组；未保存或覆盖范围不同则使用数量说明和固定导语，并要求人工编写、核对本日归纳。`checkpoint_synthesis=reused/inventory_only` 如实区分两种情况，不冒充新生成的研究结论。网站 `import-pipeline-report.py <output> --inspect --expected-day 2026-12-08` 可以只读验收，调度 `review_ready` 仍仅代表交付待人工审稿。
