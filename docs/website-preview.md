# 只读研报网站：原型与交接

当前是曹哲 / @xmdhb 负责的只读网站，对应 #45、#51—#53；它不属于 SAGE 算子，也不加入当前算子图。代码已拆到独立仓库 [intellistream/auto-research-report-website](https://github.com/intellistream/auto-research-report-website)，本仓库只保留数据导入工具与本文档。档案保留合成样例，首页只使用已接入的真实交付；不表示真实全日采集或语义质量已经验收。

## 实际代码和入口

- 页面和样式：[auto-research-report-website/src](https://github.com/intellistream/auto-research-report-website/tree/main/src)。
- 数据边界：[src/data.ts](https://github.com/intellistream/auto-research-report-website/blob/main/src/data.ts)，复用 [DailyReport.schema.json](https://github.com/intellistream/auto-research-report-website/blob/main/schemas/DailyReport.schema.json)（本仓库 [examples/daily-report/DailyReport.schema.json](../examples/daily-report/DailyReport.schema.json) 的副本），不另建 Python 事实模型。
- 数据导入：[import-report.py](../scripts/site/import-report.py)，校验后写入网站仓库的 `public/data`；合成数据导出：[export-preview.py](../scripts/site/export-preview.py)。
- 启动、测试、构建、部署、路由和已知范围：[网站仓库 README](https://github.com/intellistream/auto-research-report-website#readme)。
- 浏览器单元验证：网站仓库 [src/data.test.ts](https://github.com/intellistream/auto-research-report-website/blob/main/src/data.test.ts)，检查错误版本、日期、身份、正文、图号、来源安全及文件哈希；导入边界测试在本仓库 [tests/test_website_import.py](../tests/test_website_import.py)。
- 上游展示契约：[daily-report.md](contracts/daily-report.md)，上游正常和待核查样例入口保持 [examples/daily-report](../examples/daily-report/README.md)。

## 本版行为

日期档案提供查询和来源/状态/章节/日期筛选；读者进入报告后阅读十一章、查看图号和完整条目，再进入对应版本的条目来源或运行记录。下载先验证清单中的 SHA-256。工程条目含 needs_review 按交付位置填图一次，论文不填图；网页保留核查标记和临时位置说明，不修改上游原始报告字节。

空候选、尚未生成、生成失败是三种明确标注为合成的状态演示，不用失败结果冒充当天没有更新。当前网站支持显式导入 synthetic=false 的真实交付；已经接入三个历史真实 PR 试跑，流程与来源限制见 [导入说明](website-import.md)。上游未交付的来源版本、逐条 locator、分类/人工审核凭据、候选各阶段历史及费用不编造。

界面内没有触发模型、重跑、编辑、审批或发布操作。网站没有在线发布、账号或自动任务。

## 跨组待评审

网页字段、静态导出、展示状态和路由是可运行的实施提案，仍需以 #51 同一固定样例评审。上游报告和候选回执提供方需确认生产版白名单、稳定身份及版本关联、证据定位、失败/未处理记录与导出位置。访问范围、部署和最终审核发布责任按 #55 决定，不从技术演示推定。

## 文档与示例维护核对

| 项目 | 文件 | 结论及依据 |
| --- | --- | --- |
| 算子页与字段 | docs/operators/ 各现有页面 | 已核对无变化：网页是独立只读消费者，没有修改算子、消息或模型签名 |
| 案例与 CASES | examples/operators/run_examples.py | 已核对无变化：没有新增算子；新增网站检查使用网站仓库的 src/data.test.ts 与本仓库 tests/test_website_import.py |
| 公共结构及样例 | docs/contracts/daily-report.md、examples/daily-report/README.md、DailyReport.schema.json | 已核对无变化：直接消费 daily-report/0.4，复用现有正常/待核查冻结样例；原文件未修改 |
| 总索引、图与计数 | README.md、docs/README.md、docs/operators/README.md、docs/architecture.md | README 和文档索引新增网站入口；算子数量、连接与图未改变，不将独立网页画成生产节点 |
| 主责与接收方 | docs/contributing/ownership.md | 新增网站范围说明，主责曹哲；上游采集/Agent 提供方评审交接，生产细分责任仍按 issue 登记 |

验证时分别记录前端单元测试、构建、浏览器检查和仓库既有检查，不以离线组装或页面可打开冒充真实主链验收。

- [真实报告导入与历史展示版本刷新](website-import.md)：当前严格契约、白名单投影、幂等导入和源文件不变验证；不代表全天采集验收。

## 2026-11-08 优化方向首页

首页 /#/ 以研报第三至第十章的一级标题分类，主要展示累计 PR 方向占比和各方向的数量/占比趋势，支持来源、起止日期和方向筛选，并能回到对应 PR。累计按仓库与编号去重，待审核及失败记录计入；临时分类保留标记，无分类和分类不一致也保留在占比分母中。只有一个真实日期时只画点，不补造趋势；日期缺失则断线，连续日期才计算最近升降。

审核和运行信息折叠在“数据范围与状态”。日报档案位于 /#/reports，真实与合成资料均保留；详情入口不变。统计逻辑和边界见[网站仓库 README 的统计口径](https://github.com/intellistream/auto-research-report-website#统计口径)。左侧品牌和顶栏“社区研报”均回到首页。当前真实范围为 2026-11-03 三个历史 PR，并非全天或当天社区采集。

## 审阅页面效果

截图来自本机导入的 2026-11-03 三个历史真实 PR；一个日期只显示真实点，截图不代表完整日采集。全新检出网站仓库时首页为空，日报档案有五项合成示例。独立运行步骤见[网站仓库 README](https://github.com/intellistream/auto-research-report-website#启动)；`main` 推送后由 GitHub Actions 构建并部署到 GitHub Pages。

![桌面优化方向首页](images/website/optimization-desktop.png)

[查看手机截图](images/website/optimization-mobile.png)
