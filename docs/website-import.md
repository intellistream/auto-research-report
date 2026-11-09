# 将真实报告接入只读网站

先在仓库已有程序中生成日报，再运行导入命令。网站代码与已发布数据在独立仓库 [intellistream/auto-research-report-website](https://github.com/intellistream/auto-research-report-website)，本仓库只保留导入工具。导入只读取指定报告目录，不调用 GitHub 或模型，不更改源文件；提交并推送网站仓库后才触发部署。

## 普通当前格式报告

在 WSL Ubuntu-22.04 的仓库根目录执行：

```bash
.venv/bin/python scripts/site/import-report.py --report-dir /实际运行目录/daily-report \
  --public-dir ../auto-research-report-website/public/data
```

将参数替换为含 report.json、manifest.json 和下载产物的真实输出目录。命令使用当前 DailyReport 模型与组装完整性检查，核对文件哈希、身份、正文、章节及图号；将报告、已有 Word/Markdown/PNG 和白名单运行/来源投影写入网站仓库的 public/data，然后更新索引。本地 npm run dev 会立刻读到新报告，推送 main 后 GitHub Pages 自动更新，都不需要改前端代码。已有版本按内容绑定，相同导入不重复新增，内容冲突直接失败。

缺少可选下载文件时不生成该下载入口；未知报告版本、错误身份、缺失报告、源哈希错误或不完整图号直接失败，现有索引保持可用。不会用旧报告伪装为新日期。

## 本次接入的历史真实材料

源目录为 outputs/display-v2-pr-real-response-replay，覆盖 2026-11-03 的三个历史真实 PR：

- vllm-project/vllm #65300；
- vllm-project/vllm-ascend #20726；
- vllm-project/vllm #65310。

这三项是既有试跑，不是当天全量合入 PR，也不是今天的日报。原状态均需要人工核查，其中一项首次分析失败；网站明确保留，归纳不纳入待核查条目。

该历史交付采用旧的“待审核工程条目不填图”展示方式。常规导入会拒绝其图覆盖；本次显式执行：

```bash
.venv/bin/python scripts/site/import-report.py --report-dir outputs/display-v2-pr-real-response-replay \
  --public-dir ../auto-research-report-website/public/data --refresh-pending-layout
```

这个选项仅适用于全条目待核查、归纳为空、已有完整交付正文和分组的草稿。程序把已有交付结果作为展示输入，通过当前 run_daily_report 导出新展示版本，机械补齐章节对应的唯一图位置；不读入或修改旧模型缓存凭据，不改原始报告、Card、分类、引用、段落、分组或审核状态，不调用模型，也不生成新归纳。若正文/身份/顺序等除图位置外有变化，直接失败。

新产物保存在 outputs/site-import-prepared/<源报告哈希>/current-layout，layout-provenance.json 绑定原报告与新报告哈希，记录仅布局更新。网页、下载和图均使用这份新展示版本；来源摘录及审查、写作、分析失败仍关联原始归档。

该操作不适用于未知旧 schema、缺中文标题或其他旧分类，不能作为放宽生产验证的通用迁移。无需布局更新的正常报告不加此选项。

## 网站展示什么

- 根据 synthetic 区分真实材料与合成演示，首页优先真实交付。
- 每个条目显示原始链接、归档材料对象、原文摘要哈希、观察时间及截断情况。
- 审查升级、跳过写作、首次分析失败及分类凭据分别投影，不用一个“成功”状态替代。
- 未交付的全候选发现/筛选记录、费用、完整逐条引用绑定和人工批准保持缺口；来源对象可定位不等于每一正文断言均已核验。

## 数据和访问边界

网站仓库是 public 仓库，`public/data/` 下的内容（含 `catalog.json` 与导入的 `r-*` 目录）会随提交公开可见，导入前需确认材料可以公开。默认样例索引同时保存在 `catalog.example.json`；npm dev/test/build 启动前只在缺少索引时复制默认模板，保留已经导入的版本。重新导出合成样例也保留已有真实索引项。

只复制 report.json、现有 report.docx/report.md/flow.png，以及显式白名单的源材料、状态和安全错误代码。不把 cards.jsonl、trace、模型完整提示词、原始异常或其他归档整包放入网页。来源文本作为数据转义；下载核对版本哈希。整个网站仍只在本机预览，没有对外发布或新增账号权限。

测试入口：本仓库 tests/test_website_import.py，网站仓库 src/data.test.ts。真实来源导入不等于上游质量、完整日链或发布验收通过。
