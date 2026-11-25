# 论文接入日报生产验收（#3 与 #8）

## 合入路径

对照主干 `54b462a`，逐个查看了以下 PR 的提交和改动。PR #68 用主干现有的采集归档、SAGE 阶段契约和日报生产入口接入论文。旧 PR 保留可追溯的历史实现和测试。本次按下表采用一条合入路径。

| PR 与核对提交 | 独有改动及依赖 | 本次承接 |
|---|---|---|
| [#6](https://github.com/intellistream/auto-research-report/pull/6) `3ac8db6` | 独立 arXiv 采集、查询、回放与 collect-only SAGE 示例 | 主干 #7 已统一 GitHub 与 arXiv 归档。#68 沿用已有收集器和 Atom 解析，在共享归档上补 topic 评估和论文交接。 |
| [#22](https://github.com/intellistream/auto-research-report/pull/22) `2e437aa` | 归档材料进入 SearchEvents 和首次分析、同一 PR 聚合为一张带版本卡片 | 主干 #33 承接 GitHub 主链和 patch 证据。#68 继续使用这一套阶段与失败回执。 |
| [#27](https://github.com/intellistream/auto-research-report/pull/27) `a29d068` | 依赖 #22，提出独立于活动事件的分析单元，同一单元携带确切版本和证据归属 | #68 在现有 `PreparedInput` 中加入原生论文主题，并保留 `events`、材料时间与兼容回放。 |
| [#28](https://github.com/intellistream/auto-research-report/pull/28) `888ff49` | 依赖 #27，把论文接入事件投影、取材、首次分析和卡片 | #68 使用相同的论文 ID 与版本边界，增加日期、证据归属、失败回执和三段写作路径。 |
| [#30](https://github.com/intellistream/auto-research-report/pull/30) `3a97a74` | 旧主干整合上面三条分支，解决论文摘要排序、论文栏目、旧卡摘要、失败栏目继承、论文主题到报告五处接缝，严格核对补取论文版本 | 在 #68 的现有实现和测试上复核这五处行为。正式入口回归检查新版原生论文卡和混合输入，继续用显式同版本的证据解除审查缺口。 |
| [#68](https://github.com/intellistream/auto-research-report/pull/68) `a6fff44`（修订起点） | 在统一归档之上提供原生 `PaperSubject`、固定版本补证据、论文栏目和写作、真实主题评估和失败边界 | 作为两个 issue 的合入 PR，更新到 `54b462a` 后重测。 |
| [#76](https://github.com/intellistream/auto-research-report/pull/76) `f54bad8` | 依赖 #75 的独立研究查询。增加长文阅读、原文段落以及交互式研究报告 | 研究查询与日报按日期接收来源、审查和出版的职责独立。日报复用主干采集、此 PR 的版本化论文取材和报告入口。 |

历史 PR 的原始设计和测试来自各个分支，实际合入以 #68 的主线结果和这份验收记录为准。旧分支无需按当时的堆叠顺序合入。#12 的 PR 与论文关联仍由该 issue 跟踪。

## 联合交接

| 阶段 | 生产字段与依据 | 边界 |
|---|---|---|
| arXiv 与 GitHub 归档 | `request.json`、`records.jsonl`、`discoveries.jsonl`、`materials.jsonl`、原始响应与校验清单 | arXiv 使用北京时间半开窗口内的首次投稿时间。记录观察到的版本和时间。完整空结果、查询失败、范围不完整各有状态。 |
| SearchEvents → AnalyzeEvents | 论文主题 ID 为 `arxiv:<id>@vN`。首次分析使用同一论文和同一版本的原始材料，携带 `evidence_as_of` 与缺失说明 | 历史日报拒绝使用无法归属于当日截止时间的新版材料。分析失败按原身份落盘。 |
| Review → 日报 | 先检查相关性，再核对作者的方法、测试条件和结果。论文落入 `papers` 正文章。正文保留研究问题、优化方法、效果与边界和固定版本来源 | 补查与整稿失败都保留待处理状态。同一篇论文不会因多个查询或材料条目变成多张卡。 |
| 日报 → 网站 | 日报清单、`report.json`、报告校验；网站导入展示编号、来源链接和三段正文 | 仅检索到标题、失败、待核查、已通过和已发布是不同状态。 |

## 实跑与复现

冻结归档含实际请求返回的 GitHub、arXiv 数据和源响应，保留请求参数、唯一记录、版本化材料和 SHA-256。解压 [collections.zip](../quality-cases/arxiv-production-acceptance/collections.zip) 后可直接用 `run --collection` 回放。

| 子目录 | 日期（北京时间） | 采集结果 | 清单 SHA-256 |
|---|---|---|---|
| `paper-only` | 2025-02-11 | 1 篇 MoETuner `2502.06643v1`，复用完整 Atom 响应 | `e31dc94db1a20369b9ae4839d051e71f71c2cbd441d5f44e717be1ad9e19cdc0` |
| `mixed` | 2025-02-11 | 同版论文和 8 个 vLLM-Ascend 当日合并 PR | `e9c7ca115e0838949f4be3e0d937657984b828b16acd371d8ee4e1c7bde36888` |
| `no-matches` | 2025-02-11 | arXiv 成功返回 0 条，日报记录为 `no_cards` | `7381e55e43f61279868d348eaf9681bdbd04201fdb108eeba8c67e663745f7ed` |
| `music2latent` | 2024-08-13 | 1 篇 Music2Latent `2408.06500v1`，可核对论文表 2 | `c9ab1cd2cbea9679092bc90c159404164ecc6ff82bf5205ab8c89fda974c05cb` |
| `transport-failed` | 2025-02-11 | SHARP 查询 3 次传输失败，CLI 报未确认并列出范围，退出码为 2 | `a6deb45ad45af13e031b74a0ca02d6c4b214324daa9c4391c725cf98106b260b` |

可用以下命令重跑。历史窗口查询使用指定时区。在线模型需要已配置的 OpenCode Go 凭据，GitHub 采集还需要相应令牌。

```sh
python -m zipfile -e docs/quality-cases/arxiv-production-acceptance/collections.zip saved
sage-daily run --collection saved/paper-only --date 2025-02-11 --daily-report --direct-reader-writing --backend opencode-go --output outputs/acceptance
sage-daily run --collection saved/mixed --date 2025-02-11 --daily-report --direct-reader-writing --backend opencode-go --output outputs/acceptance
sage-daily run --collection saved/no-matches --date 2025-02-11 --daily-report --direct-reader-writing --backend opencode-go --output outputs/acceptance
sage-daily run --collection saved/music2latent --date 2024-08-13 --daily-report --direct-reader-writing --backend opencode-go --output outputs/acceptance
```

正式采集时可用 `run --collect --arxiv-inference`，也可通过 `--query` 指定查询。混合日报再加 `--repository vllm-project/vllm-ascend`。生产日报仍保留候选上限，候选超出时落盘完整名单和实际数量供复跑。

## 原文与交付核对

- MoETuner 从真实纯论文归档走正式命令，首次分析缺实验模型和基线，补查后完成卡片核对，最后进入第十一章论文。Markdown、Word 和 JSON 的程序检查通过，三段正文对原文的核对通过。方法先分组平衡专家负载，再把专家组映射到 GPU，减少跨设备词元传输。正文保留 Mixtral-8x7B 与 Megatron-LM 的对照，8 张 H100 单机提速 9.3%，双机 16 张 H200 提速 17.5%。单机和双机的词元处理尾时延降幅另外给出，分别为 36% 和 27%。对照原文第 10 页、图 9 与第 11 页、图 11，实验配置以表 2、3 和第 5.1 节为准。[MoETuner 原文](https://arxiv.org/pdf/2502.06643v1)
- 同份日报 JSON 经网站主干 `571e304` 的导入器验证，浏览器显示论文编号、研究问题、优化方法、效果与边界和 v1 原文链接。导入使用本地预览。报告审核状态仍然要求发布人签收。成功产物保留了日报、三段原文审查回执和网站数据。[MoETuner 日报及核对记录](../quality-cases/arxiv-production-acceptance/moetuner-report.zip)
- Music2Latent 经正式入口搜到表 2、通过卡片核对。写作遇到重音字母的基线名称被错误拆分。修复后，用正式 `assemble-report --reader-checkpoint` 从同一来源卡继续写作，交付了完整三段稿并通过原文核对。方法写清编码器产出的潜向量经解码器上采样，再逐层注入一致性模型。结果段正确填写四个指标，保留 DAC 比较边界，未把质量读数当成速度。[Music2Latent 日报及核对记录](../quality-cases/arxiv-production-acceptance/music2latent-report.zip) · [原文表 2](https://arxiv.org/html/2408.06500v1#S5.T2)
- DCFormer 使用观察时点的固定 v2 做证据链诊断，补取表 6 后通过卡片审查。结果段仍在写作检查处转待核。历史日报无法将 v2 作为首次投稿日的材料。该例用于保留仍需人工编辑的边界。[DCFormer 原文表 6](https://arxiv.org/html/2405.08553v2#S4.T6)
- 完整空结果和一次实际传输故障均保留原始采集状态。读者稿缺字段时清单记录具体卡片和缺失栏位。混合输入的回归还覆盖单篇证据计划失败、只写两段、关系审查拒绝，验证论文转待核、通过核对的 PR 仍能交付。
- 真实混合归档的九个分析单元均完成首次分析。论文经过补查通过卡片审查，第一次三段写作仍缺优化方法。程序生成了带有四个已验证 PR 的 Word、Markdown 和 JSON，论文单列待核，日报标为 `complete_with_pending`。通过 `assemble-report --reader-checkpoint` 续写时，复用了这四份 PR 核对结果和论文的三项已写字段。针对中间稿误把总 GPU 数写成专家并行度，增加原文关系回归。最终核对后的日报含 4 个 PR 和 1 篇论文，候选账本另外记录 4 个排除项，网站导入验证计数一致。[混合日报、检查点及网站数据](../quality-cases/arxiv-production-acceptance/mixed-report.zip)

主题查询的冻结参考清单、逐篇结果、费用和仍漏的论文见[真实检索验收](../arxiv-topic-acceptance.md)。
