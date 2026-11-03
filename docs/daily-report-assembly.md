# Card 动态聚类与日报组装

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

复用已有 ModelConfig、个人环境变量 SAGE_CODEX_API_KEY、LLMClient 和安全 trace。LLMClient.complete新增require_json参数，默认True保持所有原有Agent调用；仅整报归纳传False，接收完整正文，并继续检查正常结束、截断、凭据和预算。密钥不进入参数、源代码、报告或日志。默认 a100，可用 `--backend a6000`；仍遵循现有 SAGE_DAILY_BASE_URL/MODEL 配置。每个非空工程章一次调用，整报归纳另一次；没有审核调用、工具调用或模型重试。响应错误或超时明确结束，不等待人工，也不切换到旧报告冒充成功。

网络确实需要已配置代理时，可显式增加 `--model-proxy http://127.0.0.1:7890`；该选项只作用于本次模型客户端，不继承任意环境代理，不改全局网络设置。无凭据代理 URL 才被接受。个人端点/代理不作为共享 CI 运行条件。

## 程序执行顺序

CLI 读取参数，调用 [orchestration/daily_report.py](../src/sage_vllm_daily/orchestration/daily_report.py)。该入口读取信封与适配器投影，按工作身份稳定排序，程序分章；分组模型仅读取当前章，生成动态关系和组名。验证当前章身份集合的覆盖、唯一性与引用后，程序整理组序、取回原文、编号，并把最终整报条目交给归纳生成。最后填固定母版、输出图像与两种格式，核对机械一致性并写终态。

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

通过的检查包括 Card 集合恰好一次、章归属、原文及来源保留、稳定排序、编号连续、跨章引用、归纳正文非空与基本输出格式、图位置与母版固定结构、Word 文本/链接/图片字节与 Markdown 一致性。Word 的正文、各级标题、关联字符样式和来源链接均显式指定 Microsoft YaHei（微软雅黑）的中英文字体，移除模板残留的主题字体覆盖；程序同时检查字体设置。阅读端需要安装该字体，未内嵌或分发系统字体。程序检查不验证事实、分组优劣、近义标题、归纳句意、设备性能或 Word 所有页面的视觉排版。运行清单明确标记页面检查未执行；开发阶段另做渲染检查，不把人工逐页查看加入日常运行。

## 验证记录

2026-11-03，Ubuntu-22.04 WSL，Python 3.12 独立 venv，基线 main=6a564973，复用 PR26 的母版提交 b4ce6e5：

- 8 张合成 Card 覆盖多章、空章、单项组、多成员组、跨位置、第九章两位置和论文，离线完整链成功。
- 针对性测试覆盖模型错配、漏项、重复、非法 JSON/字段、排序、原文/来源/引用变更、图区域超限、导出失败和失败终态；43个针对性测试及1282个全量测试通过（2条既有Pydantic serializer warnings）；18个旧算子案例、ruff检查与格式检查通过。
- 真实模型 Qwen/Qwen3.5-35B-A3B，a100 端点通过显式本机代理：4 次单章分组 + 1 次归纳，5969 token，整链约 7.48 秒；使用相同合成 Card，证明调用及导出接线，不代表真实上游已交付或语义质量获验证。两次无代理运行各在 60 秒限制结束为失败，未掩盖为成功。
- Word 开发渲染发现并修复图中文字体、Title 默认边框及条目三段分页问题。宿主无打包 LibreOffice，标准 render_docx.py 明确失败后，使用本机 Word 兼容 COM 导出 PDF、打包 Poppler 转页图，逐页人工查看仅属于开发 QA，不进入生产链。

原 `needs_review`/发布约束继续适用于旧链；本阶段新入口遵循用户已确认的全自动与仅程序验证边界，不要求人工签字，不新增发布。开放 PR25 的写作结果和 PR27/28 的论文接口仍是尚未合并的上游开发，不伪装成当前生产交接。

接口、示例、索引、原图与主责逐项核对见[同步清单](daily-report-assembly-sync.md)。

## 2026年11月3日提示词与完整归纳调整

删除分组提示词中“上游已审核、输入已限定同章”等程序流程背景；直接说明具体共同点、整组适用、合并拆分、唯一归属及标题范围。归纳改为按当天内容组织必要自然段的完整正文，不固定段数和字数，不逐项报编号，不返回支持身份或JSON；程序不承担二次写作。归纳输入保留每项自身的上游章节和三段原文，去掉生成的组名、card_id/work_id、来源链接和图位置等元数据，避免组标题进一步影响归纳。

报告及重放响应升为0.2，示例和Schema同步；旧0.1实跑目录只读保留。所有模型调用仍各执行一次，无语义自评或修订循环。两份提示词直接用作system消息，不再追加通用英文JSON指令或完整JSON Schema。完整JSON仍由分组接收程序验证。

归纳因果修订：输入改为每项的上游章节、标题及三段原文，不再发送生成组标题。输出聚焦主要做法与已明确边界，具体性能指标、数值和实验结论保留在各条正文；程序不增加语义复核或在线修订循环。

## 草稿实现PR范围与已知限制

本PR #26（docs/daily-report-templates）同时包含固定模板与本阶段实现，目标Card文件到完整日报的独立入口已实现；上游生产字段仍待接通。旧主链与18个SAGE算子不换线，未增加自动发布。当前归纳提示词已按讨论取消固定两段和字数要求，正文由模型一次直接生成，程序整体拼接。

保留Draft的原因：分组与归纳仍会出现语义归因不准、组标题不能覆盖所有成员等问题；单批测试不能证明语义质量。旧日报反构Card正文中已有A/V编号引用，在重新编号后可能错指，当前契约未提供这种内嵌引用的稳定身份映射；不能把原文保留或图号检查等同于内嵌引用已解决。当前报告不声称可直接生产发布。

人工提供的26项日报反构测试、模型响应、失败日志、调用trace与本机路径材料只保存在本地outputs和Windows任务目录，不纳入Git。仓库内仅提交明确的合成离线fixture和示例产物。
