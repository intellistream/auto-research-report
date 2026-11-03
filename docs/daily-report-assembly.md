# Card 动态聚类与日报组装初版

本页描述2026-11-03的初版：目标Card交付文件到固定十章日报的独立入口已实现，保持Draft供接口和输出评审。当前输入为0.1，报告及冻结响应为0.3；真实上游字段尚未接通。

本阶段新增实际可执行入口 `sage-daily assemble-report`，将已交付的 Card 按上游章节归集，章内动态分组，程序组装固定十章并导出 Markdown、Word 与复用母版的 SVG/PNG。输入目标结构及依据见[接口说明](contracts/daily-report.md)。它直接调用生产领域实现，不是只生成一份展示计划。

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

复用已有 ModelConfig、个人环境变量 SAGE_CODEX_API_KEY、LLMClient 和安全 trace。LLMClient.complete新增require_json参数，默认True保持所有原有Agent调用；仅整报归纳传False，接收完整正文，并继续检查正常结束、截断、凭据和预算。密钥不进入参数、源代码、报告或日志。默认 a100，可用 `--backend a6000`；仍遵循现有 SAGE_DAILY_BASE_URL/MODEL 配置。每个非空工程章一次调用，同时生成当天章首导语、分组和二级标题；非空论文章另一次只生成导语，仍直接列 P 条目；整报归纳另一次；没有审核调用、工具调用或模型重试。响应错误或超时明确结束，不等待人工，也不切换到旧报告冒充成功。

网络确实需要已配置代理时，可显式增加 `--model-proxy http://127.0.0.1:7890`；该选项只作用于本次模型客户端，不继承任意环境代理，不改全局网络设置。无凭据代理 URL 才被接受。个人端点/代理不作为共享 CI 运行条件。

## 程序执行顺序

CLI 读取参数，调用 [orchestration/daily_report.py](../src/sage_vllm_daily/orchestration/daily_report.py)。该入口读取信封与适配器投影，按工作身份稳定排序，程序分章；分组模型仅读取当前章，生成动态关系、组名和当天的简短章首导语。验证当前章身份集合的覆盖、唯一性与引用后，程序整理组序、取回原文、编号，并把最终整报条目交给归纳生成。最后填固定母版、输出图像与两种格式，核对机械一致性并写终态。

实现分别在 daily_report/adapter.py、assembly.py、generation.py、diagram.py、render.py；公共模型在 contracts/daily_report.py。分组仅请求关系与标题JSON；归纳请求每项的上游章节与三段原文，直接输出完整中文正文，程序整体插入第一章。生成提示词作为包资源分发，母版与 PR26 的原始 SVG 字节一致；文档编号工具委托同一个运行实现，避免两份算法漂移。

旧 `demo/run → RenderDraft → ReportReviewLoopOperator → SaveRun` 仍接旧 Card 和旧报告契约。新入口不会从旧 Card 虚构章节与三段正文，也不会先进入旧报告复核链。已有上游生产者尚未输出 report_content，因此本次接通的是“目标 Card 交付文件 → 新报告完整链”，不是声称旧采集到新报告的生产全链已经接通。待真实生产者增加这个对象后即可直接交付；不以重构 Research/Review/Search、论文分析或 harness 为前提。

## 输出、失败与检查边界

| 文件 | 用途 |
| --- | --- |
| input.json / normalized-cards.json | 原始 Card 全量与只用于组装的集中投影 |
| responses.json | 已生成的规范化分组、归纳和输入哈希；可用 --responses 显式重放 |
| report.json / numbers.json | 冻结报告结构与统一编号图位置映射 |
| report.md / report.docx | 相同顺序与正文的 Markdown、原生可编辑 Word 段落和来源超链接 |
| flow.svg / flow.png | 固定母版填号，2200×2100；多位置重复同号，空位置清空 |
| model.trace.jsonl | 仅真实/注入模型模式产生的安全调用元数据和用量，无凭据或模型正文 |
| manifest.json | 终态、执行阶段、检查结果、耗时、输入及产物哈希 |

读取、分组、归纳、填图或导出异常时终态为 failed，保留已经产生的部分文件和安全错误类型；适用时附结构错误位置或固定错误原因。部分 Markdown 成功不算整报成功。配置错误或目标目录已存在在运行前返回退出码 2，不覆盖历史目录。失败没有人工接管节点。

通过的检查包括 Card 集合恰好一次、章归属、原文及来源保留、稳定排序、编号连续、章首导语非空与单段格式、归纳正文非空与基本输出格式、图位置与母版固定结构、Word 文本/链接/图片字节与 Markdown 一致性。Word 的正文、各级标题、关联字符样式和来源链接均显式指定 Microsoft YaHei（微软雅黑）的中英文字体，移除模板残留的主题字体覆盖；程序同时检查字体设置。阅读端需要安装该字体，未内嵌或分发系统字体。程序检查不验证事实、分组优劣、近义标题、归纳句意、设备性能或 Word 所有页面的视觉排版。运行清单明确标记页面检查未执行；开发阶段另做渲染检查，不把人工逐页查看加入日常运行。

## 初版验证与限制

合成离线样例覆盖工程章、论文章、空章、多成员组、跨图位置、Markdown/Word导出、冻结响应重放与失败终态。当前62项报告测试覆盖章节隔离、成员恰好一次、动态导语、PR引用在重新编号后保持不变、论文无二级组、图中多位置不复制正文、字体设置、中文编码、Schema及导出一致性。提交前统一执行全量pytest、ruff检查、18个旧算子示例与旧fixture demo；实际结果记录在PR中，不用旧提交的CI结果代替本提交。

开发实测使用从日报整理的26项测试Card，一轮7次实际模型调用完成导语、分组和归纳；输入不是实际上游交付，未重新核验PR事实。最新样本的18个组及6条章首导语是原始输出，没有人工重写或反复生成挑选结果。原Word、真实样本、响应、trace和本机路径材料留本地，不纳入仓库。

当前已知问题：

- 部分组只是把几种操作用“与”连接，共同方法或问题不够明确；二级标题曾把显存写回误称为“落盘”。
- 部分导语偏长、偏逐项罗列，个别问题原因概括不准。导语需要随当天内容生成，不能用固定文案替代；这些质量问题后续通过提示词与样本改进。
- 本日归纳仍可能混写不同条目的作用、条件或验证层级，不能将算子结果统一扩大成服务层收益。
- 真实Card生产者尚未输出本接口全部字段；不宣称旧抓取到新日报的生产全链已接通。程序通过不代表语义验收通过；运行时也不检查办公软件实际分页和字体替代。

## 正文归属和稳定引用

各条正文只按Card.chapter收录一次。diagram_nodes仅用于流程图多位置填同号，不再向其他正文段落生成“V9见第七章”列表。非空章在章标题与二级标题之间显示当天动态intro；论文只有导语及P条目，空章使用无条目说明。

上游正文引用其他工作时保留仓库/PR身份，不提前写日报A/V/P编号。旧日报反构测试输入中仅一处已确认的“V9”被改为“vLLM PR #64980”，并另存新输入版本；其他字段及历史输入不改。程序保留这种稳定引用，不猜测任意自由文本旧编号，也不重新改写上游三段。

## 版本和兼容

- 输入仍为daily-report-input/0.1；未改动原始事实模型或旧阶段契约。
- 当前输出daily-report/0.3：DailyChapter新增intro，删除旧references；summary仍为完整正文字符串。
- 冻结响应daily-report-responses/0.3：每个非空章保存intro和groups；论文groups为空。旧0.1/0.2响应保留，不自动转换或冒充当前响应重放。
- 每个非空工程章一次模型调用，同时生成导语、动态组和标题；非空论文章一次只生成导语；非空批次另一次生成完整本日归纳。26项无论文测试批次合计7次。没有额外语义复核、自动重试、人工审批或自动发布。

本初版的接口、模板、合成案例和Schema已同步。提示词继续迭代，暂不作为生产发布或语义质量保证。
