# 只读研报网站：原型与交接

当前是曹哲 / @xmdhb 负责的本地交互原型，对应 #45、#51—#53；它不属于 SAGE 算子，也不加入当前算子图。档案保留仓库已有合成样例，首页只使用已接入的真实交付；不表示真实全日采集或语义质量已经验收。

## 实际代码和入口

- 页面和样式：[web/src](../web/src/)。
- 数据边界：[web/src/data.ts](../web/src/data.ts)，复用 [DailyReport.schema.json](../examples/daily-report/DailyReport.schema.json)，不另建 Python 事实模型。
- 合成数据导出：[export-preview.py](../web/scripts/export-preview.py)，从两份 assemble-report 输出中提取白名单投影、核对原文件哈希。
- 启动、测试、构建、路由和已知范围：[web/README.md](../web/README.md)。
- 浏览器单元验证：[web/src/data.test.ts](../web/src/data.test.ts)，检查错误版本、日期、身份、正文、图号、来源安全及文件哈希。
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
| 案例与 CASES | examples/operators/run_examples.py | 已核对无变化：没有新增算子；新增网站检查使用 web/src/data.test.ts |
| 公共结构及样例 | docs/contracts/daily-report.md、examples/daily-report/README.md、DailyReport.schema.json | 已核对无变化：直接消费 daily-report/0.4，复用现有正常/待核查冻结样例；原文件未修改 |
| 总索引、图与计数 | README.md、docs/README.md、docs/operators/README.md、docs/architecture.md | README 和文档索引新增网站入口；算子数量、连接与图未改变，不将独立网页画成生产节点 |
| 主责与接收方 | docs/contributing/ownership.md | 新增网站范围说明，主责曹哲；上游采集/Agent 提供方评审交接，生产细分责任仍按 issue 登记 |

验证时分别记录前端单元测试、构建、浏览器检查和仓库既有检查，不以离线组装或页面可打开冒充真实主链验收。

- [真实报告导入与历史展示版本刷新](website-import.md)：当前严格契约、白名单投影、幂等导入和源文件不变验证；不代表全天采集验收。

## 2026-11-08 优化方向首页

首页 /#/ 以研报第三至第十章的一级标题分类，主要展示累计 PR 方向占比和各方向的数量/占比趋势，支持来源、起止日期和方向筛选，并能回到对应 PR。累计按仓库与编号去重，待审核及失败记录计入；临时分类保留标记，无分类和分类不一致也保留在占比分母中。只有一个真实日期时只画点，不补造趋势；日期缺失则断线，连续日期才计算最近升降。

审核和运行信息折叠在“数据范围与状态”。日报档案位于 /#/reports，真实与合成资料均保留；详情入口不变。统计逻辑和边界见 [web/README](../web/README.md#统计口径)。左侧品牌和顶栏“社区研报”均回到首页。当前真实范围为 2026-11-03 三个历史 PR，并非全天或当天社区采集。

## 审阅页面效果

截图来自本机导入的 2026-11-03 三个历史真实 PR；一个日期只显示真实点，截图不代表完整日采集。真实导出文件不随分支提交，全新检出时首页为空，日报档案有五项合成示例。独立运行步骤见 [web/README](../web/README.md#启动)。

![桌面优化方向首页](images/website/optimization-desktop.png)

[查看手机截图](images/website/optimization-mobile.png)

## 2026-11-09 首页推理流程图原型

首屏以请求组批、Prefill 建立缓存、Decode 循环生成、结果返回串起主路径。上方展示模型加载与可选的 P/D 缓存交接、推测解码，下方连接资源回收与复用。PR 作为各环节的旁注，保留核查状态，点击进入对应报告版本的条目与证据。来源和日期筛选作用于图中 PR，同环节的更多条目可展开，待分类和分类不一致另有入口。

![首页推理流程图原型](images/website/inference-flow-prototype.png)

原型截图使用本机 2026-11-04 历史试跑中的四个 PR，分别为 vLLM #65423、#62647、#59383 和 vLLM-Ascend #20857。图位置沿用交付章节，保留待核查及分类待核实提示。这四项仅覆盖该次试跑。

运行方法见 [web/README](../web/README.md#启动)。全新检出会显示流程骨架和等待接入状态，日报档案提供原有五项合成示例。截图中的真实报告需要通过已有导入流程接入本机，数据范围和版本处理见 [导入说明](website-import.md)。手机端通过横向滑动查看完整连接关系。[查看手机截图](images/website/inference-flow-prototype-mobile.png)

请网站主责曹哲 / @xmdhb 基于这个原型分析主路径与分支表达是否准确、多 PR 和跨日期数据怎样呈现、窄屏横向浏览是否需要进一步调整，以及接入 PR #61 的实现方式。

验证包括 35 项现有前端测试、TypeScript/Vite 构建、桌面首屏和手机布局、真实条目跳转、来源筛选及空态。额外浏览器检查使用临时合成输入覆盖八个环节各两个 PR、长标题、展开列表、待处理跳转和减少动态效果偏好。完整真实日链和大规模历史数据接入仍待后续验证。

本次原型的文档与示例核对如下。

| 检查项 | 文件 | 结论及依据 |
| --- | --- | --- |
| 算子与接口 | docs/operators/report/render-draft.md、docs/operators/report/save-run.md | 已核对，改动限于网站展示，现有算子契约继续适用 |
| 案例与验证 | examples/operators/run_examples.py、web/src/data.test.ts、web/src/statistics.test.ts、web/src/optimization.test.ts | 已核对，复用现有离线输入与 35 项前端测试，浏览器另验流程图交互 |
| 公共结构与受影响页面 | docs/contracts/daily-report.md、examples/daily-report/DailyReport.schema.json、web/README.md、本页 | 公共报告结构继续适用，首页行为和截图已更新；hasEntry 为前端聚合字段，关联所选版本内的条目入口 |
| 索引与图 | README.md、docs/README.md、docs/architecture.md、docs/operators/README.md | 已核对，现有网站入口有效，原型涉及首页推理示意图，生产算子图仍适用 |
| 主责与接收方 | docs/contributing/ownership.md | 已核对，网站主责为曹哲 / @xmdhb，采集与报告端继续评审数据交接 |
