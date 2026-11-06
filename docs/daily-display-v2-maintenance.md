# 中文展示标题与一级分类 v2 维护清单

核对日期：2026-11-06；基线 e270edd（PR35）。本轮实现源于最新主线，不套用已丢弃的本地接口补丁。程序及测试在 WSL Ubuntu-22.04 的 /home/xmdhb/projects/auto-research-report 中处理。未提交、推送或发布评论。

| 检查项 | 实际文件 | 结论与依据 |
| --- | --- | --- |
| 算子说明及字段 | docs/operators/analysis/analyze-events.md；docs/operators/report/{render-draft,report-review-loop,save-run,write-report-cards}.md；docs/operators/card-review/{review-agent-node,research-agent-node}.md | 已更新分类、展示投影及上下游边界；节点签名、接线及正文写作职责无变化 |
| 案例与登记 | examples/operators/run_examples.py；examples/operators/README.md | 已核对无接口变化，既有20类案例不增减；本轮共享结构影响要求统一运行 --all，结果另记验证记录 |
| 当前公共结构 | docs/contracts/{daily-report,agent-report-handoff,report-and-artifacts,README}.md；schemas/{report-section-v2,evidence-card-v1,reviewed-batch-v1}.schema.json | 已更新；report-section-v1.schema.json保留历史；evidence-card-v2.schema.json为未带审查字段的事实模型，已核对无变化；事实Card版本与taxonomy版本独立 |
| 当前交付样例 | examples/daily-report/input.json、responses.json、各Schema、report.expected.md、numbers.expected.json、flow.example.png、README.md | 已更新目标为十一章、两个新类别、唯一图号和原题/标题状态；实际生成及验证结果另记 |
| 固定模板 | docs/templates/daily-report/{report-template,fields-and-assembly,README}.md | 已更新章节及标题语义；master.svg原已有两个节点，不重画 |
| 总索引、计数、图及链接 | README.md；docs/operators/README.md；docs/contracts/README.md；docs/daily-report-assembly.md | 已更新报告章节计数和当前协议。执行算子数量、连接及执行图标签未变，README算子图、docs/architecture.md与SVG不需重绘 |
| 主责及接收评审方 | docs/contributing/ownership.md | 已核对无变化：没有新增节点或改变责任归属 |
| 历史输入及实测记录 | docs/quality-cases/**；examples/eval/report-sections-20261102.json及旧裁定 | 已核对保留原始分类和数据，不将历史v1评估偷换成v2。prepare_section_evaluation兼容读取旧、新标题；新分类评估必须使用匹配版本的标签 |
| 技能及模板规范 | docs/operators/maintenance.md；docs/templates/operator.md | 已核对无变化，未调整维护规则本身 |

本轮测试覆盖标题生成/失败/局部拒绝/中文沿用、只补标题保留原文和审查、无Card待处理、旧分类读取及显式升级、两种新类与证据不足、新入口与独立入口、跨图唯一编号、论文无图号和导出一致性。运行清单的page_layout仍仅说明运行时不检查；开发阶段使用文档技能渲染样例并逐页查看，结果及限制另记。


## 本轮实际验证结果

环境为 WSL Ubuntu-22.04、Python 3.12；保留的 .venv 依赖版本与 pyproject 固定版本一致，没有安装新依赖。

| 命令 | 实际结果 |
| --- | --- |
| .venv/bin/python -m pytest | 2210 passed、3 skipped、2 warnings，88.26秒；warnings为既有Decimal序列化测试警告 |
| .venv/bin/ruff check . | 通过 |
| .venv/bin/ruff format --check . | 248个文件格式通过 |
| .venv/bin/python examples/operators/run_examples.py --all | 20个命名案例全部通过，固定fake/fixture，无真实HTTP |
| .venv/bin/sage-daily demo --date 2026-10-24 | 离线fixture演示通过，未启用真实日报模型或抓取 |
| git diff --check | 通过 |
| sage-daily assemble-report --input examples/daily-report/input.json --responses examples/daily-report/responses.json --output outputs/display-v2-offline-20261106 | 8项合成输入，十一章、7项工程编号全图恰好一次、论文不填图；completed_program_checks、title_failures=0、semantic_quality=not_assessed |

新增 tests/test_daily_display_v2.py 的29项离线测试及既有完整流水线测试覆盖两个新类别、上游升级成功/失败/证据不足、旧凭据失效、旧合并类不猜测映射、已有中文保留、标题单独被拒后的补全、无Card待处理、独立JSON及cards.jsonl、正常清单入口、标题与导出/归纳一致性和冻结重放。原Card及正文保持不变。第一轮发现的8项失败已修正，最终全量无失败。

Word文本、来源超链接、图片字节、字体声明及居中设置的程序检查通过。开发阶段调用 documents 技能的 render_docx.py，当前Windows打包依赖没有LibreOffice，报 FileNotFoundError: LibreOffice soffice.exe was not found on PATH，未产生页面PNG，逐页视觉检查未完成；没有使用用户桌面LibreOffice替代。flow.png已单独查看、显示正常，但不能代替Word分页检查。未调用真实模型，不宣称标题翻译、分类或分组语义质量已通过线上验收。

完整检查日志位于 outputs/display-v2-final-*.log，机器摘要位于 outputs/display-v2-final-validation.json；独立样例及图在 outputs/display-v2-offline-20261106/。未提交或推送。


## 真实API测试发现的连接配置补充

2026-11-06，WSL直连的真实模型请求失败；通过已有本地代理的最小请求成功返回LongCat-2.5，18 tokens、1.493秒。为保证整条真实生产链使用一致路由，ModelConfig新增可选proxy字段，对应SAGE_DAILY_MODEL_PROXY；LLMClient仅在自建网络连接时应用，调用方注入的客户端/离线Transport不被覆盖。独立assemble-report的--model-proxy优先于环境配置。

已更新src/sage_vllm_daily/{config.py,agents/harness.py,daily_report/cli.py}、.env.example、docs/longcat.md、docs/daily-report-assembly.md及tests/test_longcat.py。未改变算子、接线、正文或审查门槛；docs/operators/README.md、docs/contributing/ownership.md和Card/日报Schema核对无接口变化。该字段是进程模型连接配置，不是业务Card字段。实际网络地址仅放本机启动配置，不改系统连接设置，不将个人代理作为CI条件。离线回归和后续真实样本结果另补。


真实API补充验证已完成：3条历史真实PR、LongCat-2.5、当前模型代理配置；API与标题生成及导出通过，但3条均待核查（1条首次分析ValueError、2条Card审查升级），没有正常已放行正文写作或归纳。26次实际样本调用、83991 tokens，状态partial_draft。两条待处理效果措辞把已有测量误写为未提供，且采样范围未进入最终coverage_notice，已明确列为未解决问题，不手工改原始输出、不降低审查门槛。细节见本机outputs/display-v2-live-longcat-20261106/测试结果.md。

连接配置补充后实际重跑：2221 passed、3 skipped、2条既有warnings（90.62秒），ruff、格式、20个算子离线案例、fixture demo及diff检查均通过。Word页面视觉检查仍受打包LibreOffice缺失限制。
