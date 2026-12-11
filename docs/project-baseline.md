# 项目基线与验收入口

> 归档分发边界：本页记录历史实验；未被测试或维护脚本使用的原始追踪与实现快照已从当前源码树移除。[当前保留材料](quality-cases/README.md)。

核查日期 2026-11-25。这里记录当前交付、待验收工作和三组交接。工作进度和新增证据在各业务 issue 登记。[后端 main `24daf3e`](https://github.com/intellistream/auto-research-report/tree/24daf3e7666f79cd594b3d8a2f67707d33f73f70) · [网站 main `571e304`](https://github.com/intellistream/auto-research-report-website/tree/571e30456b9c3ea52b5c5e30ef460a688b83208c) · [项目总览 #41](https://github.com/intellistream/auto-research-report/issues/41)

## 已交付范围

| 范围 | 已核实结果 | 仍需留意的边界 |
| --- | --- | --- |
| 两仓 GitHub 采集与日期 | [#2](https://github.com/intellistream/auto-research-report/issues/2)、[#32](https://github.com/intellistream/auto-research-report/issues/32) 已结项。日报按北京时间当天的 `merged_at` 收齐候选，同仓同 PR 聚合为一个分析主体。活动、证据和版本仍可追溯。[采集契约](contracts/collection.md) | 10 月 22 日的两仓真实运行有 132 个候选、27 个入稿。该次复读仍有漏选和指标归因问题。全候选人工标注、成本与独立日期由 #49、#54 验收。[v2.0 实测记录](daily-report-v2.0.md) |
| 初筛和一级栏目 | [#38](https://github.com/intellistream/auto-research-report/issues/38) 的六项失败回归随 [PR #77](https://github.com/intellistream/auto-research-report/pull/77) 修复。旧归档中 51 条无有效依据的排除记录隔离待重筛。[筛选恢复记录](issue38-screening-recovery-20261124.md) [#29](https://github.com/intellistream/auto-research-report/issues/29) 随 [PR #78](https://github.com/intellistream/auto-research-report/pull/78) 关闭。固定 52 条有明确标签的对照中，正确数 35→39，分类 token 增加约 4.32%。[分类评估](quality-cases/section-feedback-20261124/README.md) | 指标只覆盖各自样本、模型和运行条件。全日筛选、成本和恢复继续在 #49、#54 验收。 |
| 论文进入日报 | [#3](https://github.com/intellistream/auto-research-report/issues/3)、[#8](https://github.com/intellistream/auto-research-report/issues/8) 随 [PR #68](https://github.com/intellistream/auto-research-report/pull/68) 合入并关闭。纯论文与混合输入均用真实来源和模型走通三段稿。混合日报核对通过后包含 4 个 Ascend PR 和 1 篇论文，网站预览导入通过。 | 固定版本和日期仍需校验。独立日期应收 6 篇，实际找回 4 篇。论文与 PR 的有证据关联由 #12 实现。[检索验收](arxiv-topic-acceptance.md) · [从采集到网站的验收](integration/arxiv-production-acceptance.md) |
| Agent 环路与多格式报告 | [#9](https://github.com/intellistream/auto-research-report/issues/9)、[#10](https://github.com/intellistream/auto-research-report/issues/10)、[#11](https://github.com/intellistream/auto-research-report/issues/11) 的审查、补查、修订、复审环路已结项。[#13](https://github.com/intellistream/auto-research-report/issues/13) 的格式、报告级检查和导出已结项。正式输出使用十一章，可生成 Markdown、Word 和优化位置图。[架构与数据流](architecture.md) · [报告验收](report-acceptance.md) | 保真、修订误判、全日接缝与逐页视觉验收由 #50、#54 承接。程序检查、语义核对、人工审批和发布分别记录。 |
| 独立网站 | [#52](https://github.com/intellistream/auto-research-report/issues/52) 的日期与十一章阅读已交付。在线目录核到 34 个日期，覆盖 2026-10-22 至 11-24。11-24 版显示 29 个上游 PR、10 个 Ascend PR。[站点归档](https://github.com/intellistream/auto-research-report-website/blob/571e30456b9c3ea52b5c5e30ef460a688b83208c/README.md) · [Pages 部署](https://github.com/intellistream/auto-research-report-website/actions/runs/45554460002) · [在线入口](https://lab.sage.org.ai/auto-research-report-website/) | 生产级证据/候选视图继续 #53。日报发布责任与恢复演练继续 #55，历史迁移与版本继续 #56。 |

## 8 项待交付工作

| 业务 issue | 当前证据 | 下一份可验收产物 |
| --- | --- | --- |
| [#12 PR 与论文关联](https://github.com/intellistream/auto-research-report/issues/12) | #68 已提供独立、固定版本的论文身份，前置依赖 #3、#8 已结项。[论文接入验收](integration/arxiv-production-acceptance.md) | 带原文证据和稳定关系身份的关联与 Join。验证无关联、多 PR 同论文、歧义、重复、失败和版本隔离。 |
| [#48 三段交接](https://github.com/intellistream/auto-research-report/issues/48) | [阶段契约](contracts/stages.md)、[Agent 到报告](contracts/agent-report-handoff.md)和网站接口已有实现。[PR #63](https://github.com/intellistream/auto-research-report/pull/63) 的合成联合样例仍在评审。 | 同一用例串联采集→Agent、Agent→报告、报告/候选→网站，核对 ID、schema、各阶段状态、错误与兼容策略。记录接收方实跑和仍待确认的责任。 |
| [#49 全候选采集验收](https://github.com/intellistream/auto-research-report/issues/49) | 候选账本、筛选及失败恢复实现已在主干。已有 132/27 真实日样本和独立 arXiv 参考清单。[采集验收记录](collection-acceptance.md) · [筛选恢复记录](issue38-screening-recovery-20261124.md) | 冻结实际两仓完整候选的人工三态标签。逐项对账状态，测量首跑、缓存和恢复的分阶段成本。按 #48 的状态字段，与 #54 共用完整日运行包。 |
| [#50 成稿保真](https://github.com/intellistream/auto-research-report/issues/50) | [保真工具](writing-fidelity.md)已在主干。[PR #66](https://github.com/intellistream/auto-research-report/pull/66) 是首轮冻结样本，仍待适配当前 v2.0。 | 当前模型下重放含正常与故障的冻结集，核对数字、条件、来源、修补及复审。补 Search 已查范围回执、Review 裁决策略和逐卡成本。 |
| [#53 网站证据与候选回执](https://github.com/intellistream/auto-research-report/issues/53) | 当前生产导入及固定版本阅读已上线。旧入口有证据和运行视图。11 月 24 日线上报告、目录、流程图与索引和网站主干文件逐字节一致。[生产导入合同](https://github.com/intellistream/auto-research-report-website/blob/571e30456b9c3ea52b5c5e30ef460a688b83208c/README.md) | 把原文定位、版本、失败和全候选各阶段回执接到生产阅读路径。共用 #48 的字段映射和 #54 的真日、设备、下载验收。 |
| [#54 独立日期端到端验收](https://github.com/intellistream/auto-research-report/issues/54) | 10 月 22 日两仓真实日、11 月 23 日发布及恢复、#68 有界论文和混合运行均有证据。[v2.0 验收](daily-report-v2.0.md) · [混合日报验收](integration/arxiv-production-acceptance.md) | 用当前主干在新日期固定模型、配置、预算和产物哈希，追踪全候选直到同版网页和下载。演练故障续跑，记录成本、Word 逐页、网页手机/键盘/深链和来源核对。把结果交给 #55。 |
| [#55 发布与运维](https://github.com/intellistream/auto-research-report/issues/55) | 现有发布使用人工审核及同版摘要校验。[日报指南](daily-report-v2.0.md) [网站发布工作流](https://github.com/intellistream/auto-research-report-website/blob/571e30456b9c3ea52b5c5e30ef460a688b83208c/.github/workflows/pages.yml) 预期的 `generate-daily-web.yml` 上游产物工作流尚未出现在后端主干。 | 确定并验证跨仓产物交接方式。记录受众、证据白名单、审批、运维、成本和回滚规则，由接收方演练生成、导入、失败定位、离线回放和回退。 |
| [#56 历史与回放](https://github.com/intellistream/auto-research-report/issues/56) | [阶段契约](contracts/stages.md)保留 PR/论文版本、归档与分析检查点。线上目录有 34 个日期、37 个修订版本，可指定固定版本阅读。 | 盘点旧档缺口，制定试迁移、冲突和失败报告。覆盖创建到合入、回移植、跨仓、论文新版本及网页版本差异。保留原始归档，网页部分与 #53 衔接。 |

11 月 23 日的调度记录使用后端 v2.0 提交 `acff459`。两仓完成当日查询，分别得到 45 和 73 个候选，进入取材与最终发布的为 8 和 14 个。前两次成稿失败，后续从检查点恢复，22 条读者稿完成核对。重新下载固定版 `ba4657af` 的 JSON 和流程图，与发布回执的 SHA-256 一致。当前主干复跑和完整故障组合仍在 #54 验收。[发布 PR](https://github.com/intellistream/auto-research-report-website/pull/57) · [固定版日报](https://lab.sage.org.ai/auto-research-report-website/#/reports/2026-11-23?version=ba4657afdd16e0f65555fa94a26a0489526bf1f8211f3f4e9d07bc05814aefd4)

## 协作、验收与发布

- 采集组为明轩、世文。Agent 组为李昶吾、王子澳、张睿诚。网站组为曹哲。未登记的节点、报告生产接收与发布责任继续在 #48、#55 确认。[职责表](contributing/ownership.md)
- 日报用北京时间半开窗口采集。只明确判定且证据充分的无关项可以自动排除。来源缺失、模型失败、预算耗尽和未确认版本均保留状态和回执。
- 事实、数值、单位、比较对象、测试条件和来源保真。论文有独立来源身份。网站展示受保护正文并保留版本。运行通过、语义核对、人工审批和发布是独立状态。
- 每项验收在对应 issue 记录输入、输出、责任组、依赖和失败边界，附固定提交、命令、样本、实际结果及未验证项。单元测试、离线重放、真实模型验证与线上发布各按证据范围登记。

阶段父清单 #42–#47 已合并管理，#51 的旧网站设计已由独立网站实现接续。论文入口旧 PR #6/#22/#27/#28/#30 与研究查询 PR #76 的差异已在 #68 验收记录对照；正文样例与开放 PR 状态以各自链接为准。后端 GitHub Actions 在最近的 #68 验收时因组织付款或额度限制未启动，该次本地检查结果见相应复查记录。[#68 复查](https://github.com/intellistream/auto-research-report/pull/68#pullrequestreview-6056323860)

历史记录见[11 月 7 日原始基线](https://github.com/intellistream/auto-research-report/blob/d0c6a14d91bfe717c5c6ba8240a58a3addfb6835/docs/project-baseline.md)和 [#41 留存的阶段规划](https://github.com/intellistream/auto-research-report/issues/41)。后续更新时保留原有证据对应的日期、样本和状态。
