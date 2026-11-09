# 社区研报网站 · 本地预览

负责人：曹哲 / @xmdhb。对应 issue #45、#51—#53。当前是本地网站与显式报告导入，不代表三组设计评审、生产接入或发布验收已完成。

## 启动

检出本分支后，需要 Node.js 22。在仓库根目录运行以下命令即可查看随代码提供的合成阅读样例，不需要模型密钥或 Python 环境：

```bash
cd web
npm ci
npm run dev -- --host 127.0.0.1
```

访问终端打印的 http://127.0.0.1:5173/。首页仅统计真实报告，因此**全新检出时首页显示“尚未接入真实报告”**；点击“日报档案”可查看完整、待核查及其他状态样例。本机真实历史材料和索引不随代码提交，导入方法见下文。师兄审阅时可先查看 [桌面效果](../docs/images/website/optimization-desktop.png) 与 [手机效果](../docs/images/website/optimization-mobile.png)，截图来自已接入三个历史真实 PR 的本地页面。

如需从仓库离线输入重新生成合成样例，在已安装项目报告依赖的 WSL 环境中运行：

```bash
.venv/bin/sage-daily assemble-report --input examples/daily-report/input.json --responses examples/daily-report/responses.json --output outputs/site-preview/normal
.venv/bin/sage-daily assemble-report --input examples/daily-report/pending-input.json --responses examples/daily-report/pending-responses.json --output outputs/site-preview/pending
.venv/bin/python web/scripts/export-preview.py
```

现有输出目录不可直接重放覆盖；重新生成时保留旧产物，选择新目录并调整导出配置。默认合成文件及其下载已随代码提供，无需为了首次预览重新生成。

`npm test` 验证版本、日期、正文、身份、图覆盖、安全链接、产物哈希和运行身份；`npm run build` 执行 TypeScript 检查及静态构建。静态结果在 web/dist，使用 `npm run preview -- --host 127.0.0.1` 预览，不能双击 index.html 代替 HTTP 服务。使用 HashRouter，刷新与深链接无需额外服务器回退配置。

## 页面

- /#/：首屏用请求排队、Prefill、Decode 和结果返回串起推理主路径，模型加载位于起点上方，P/D 缓存交接与推测解码使用虚线分支，资源回收沿底部回流。PR 沿用日报位置，受来源和日期筛选控制，点击可查看条目与证据；同环节的更多 PR 可展开，待分类与分类不一致的 PR 单列。窄屏可横向滚动完整流程，减少动态效果偏好会停止流动动画。图下提供累计占比、各方向数量与占比趋势。
- /#/reports：日期档案；保留真实与合成记录，搜索标题/日期/PR，按来源、状态、章节和日期筛选。
- /#/reports/normal：完整合成报告，十一章目录、八位置图、正文、来源入口和同版本下载。
- /#/reports/pending：待核查和临时位置混合样例。
- /#/items/:reportId/:encodedWorkId：对应报告版本内的条目与来源，显示证据及核验信息的缺口。
- /#/runs/:reportId：交付条目和可用程序检查；没有执行的发现/分析不显示为成功。
- /#/reports/empty、not-generated、failed：明确标记为合成的其他状态演示。

## 数据与安全

export-preview.py 只读取指定的两套合成组装输出，先用当前 Python DailyReport 模型校验 report.json，核对 manifest 的文件哈希，只输出报告、Markdown、Word、PNG 以及少量白名单运行/摘录字段。不得把这个示例导出脚本当成已经完成的生产导入器。

前端直接复用 examples/daily-report/DailyReport.schema.json，额外校验日期、合成标志、章节顺序、唯一身份和编号、正文完整性及图位置覆盖。展示内容通过 React 转义；不启用来源 HTML 或自动加载外部图片。来源链接只允许无凭据的 HTTP(S)，下载只允许交付清单中 /data/<report>/<file> 下的文件，SHA-256 校验成功后下载。

已展示工程条目（含 needs_review）按上游章节填图一次，论文不填图。临时位置沿用 location_basis 并标明仍待分类核验。条目位置、正文交付、人工核查及发布状态分别显示。原始报告文件不被重写。

导出数据不包含模型提示词、完整归档、密钥或原始异常。当前支持显式导入的真实历史试跑与合成样例；新生产数据的范围、完整证据定位及回执交接仍须按实际产物核对。

## 已知范围

本版已经实现统计首页、四类阅读/档案页面、下载和显式真实报告导入；已经接入三条历史真实 PR 试跑。此次没有新增采集/模型调用，没有创建后端、账号、任务触发、在线编辑或审批，也没有对外部署。浏览器 UI 检查和具体命令结果见本地任务工作记录。

## 真实数据接入

在仓库根目录运行 `.venv/bin/python web/scripts/import-report.py --report-dir /实际运行目录/daily-report` 后刷新网页。导入细节、历史布局刷新和数据边界见 [网站导入说明](../docs/website-import.md)。真实导出和当前索引不进入 Git；默认示例索引在 catalog.example.json，由 npm 前置脚本在缺少索引时初始化。

日报档案按日期从新到旧排列；同一天真实材料在合成样例之前，同类按版本和稳定 ID 排列。统计首页仅统计真实交付，示例继续保留在档案及其详情页。

使用方式：无需账号，直接只读浏览；页面不显示个人头像或登录入口。

## 统计口径

统计实现位于 src/statistics.ts 和 src/optimization.ts，页面在 src/Dashboard.tsx，SVG 图表在 src/OptimizationCharts.tsx。仅读取 synthetic=false 的索引和报告，工程正文条目及待处理 PR 清单均计入，按 work_id（仓库+PR 编号）去重；同一 PR 的多版本只计一次。论文不并入 PR 总量。待核查和分析失败都不排除；未标记待核查不等于审核通过，多版本审核标记冲突单列。

优化方向直接沿用研报第三至第十章的一级标题：服务启动与模型准备、请求接入与调度、Prefill 输入上下文处理、P/D 分离部署的缓存交接、Decode 常规生成、推测解码、输出返回与状态更新、资源回收与缓存保留。前两章概览和位置图不作为方向，论文另列。临时分类仍计入交付章节并标记待核实；没有章节的待处理 PR 计入“待分类”，同一 PR 多版本章节冲突计入“分类不一致”，两者均保留在占比分母中。网页不按标题关键词重新分类。

环图显示当前来源/日期范围内累计 PR 的去重占比。趋势图按每个已交付报告日期内去重，同一 PR 跨日可以分别出现；支持数量和占比切换、图例显隐以及来源和起止日期筛选。点击环图或方向一览可筛选下方 PR 明细，但不改变图表占比分母。只有一个日期时只显示真实数据点；缺少日报的日期不补零，折线断开。真正空报告的数量为零，占比分母为零时显示未知。方向一览仅比较最近两个连续报告日期，占比变化使用百分点。

运行数据不完整时失败数量显示未知，报告加载失败时显示统计不完整，不以示例兜底。首页不加载合成报告，档案及示例详情保留。点击左侧品牌或顶栏“社区研报”均返回首页。
