# 待审核条目填图与定位字段去重维护清单

核对日期：2026-11-07。基线为 PR39 合并后的 main@66bdad4。用户明确的新规则取代旧的“待处理不填执行图”；仅使用当前 inference-v2 / stage-role-v5、输入0.2和报告0.4，不恢复旧分类兼容。

全部展示工程条目按所在章填唯一图号，论文无图号；needs_review 保持核查标记及归纳排除，不改变真实 Card 审查、分类凭据或写作凭据。正文取消渲染器附加的环节定位行；正文里的有效文字原样保留，不做全局字符串删除。上游分类和投影 chapter 继续用于分章及填图。

| 检查项 | 实际文件路径 | 结论与依据 |
| --- | --- | --- |
| 算子页及上下游 | docs/operators/analysis/analyze-events.md；docs/operators/report/{render-draft,report-review-loop,save-run,write-report-cards}.md | 已更新最终展示规则；算子签名与接线不变。WriteReportCards 的真实放行条件及失败凭据不变 |
| 审查算子 | docs/operators/card-review/{research-agent-node,review-agent-node,search-agent-node}.md | 已核对无变化：展示不参与这些算子的输入输出、真实判定、预算或检索 |
| 公共契约及实现 | contracts/daily_report.py；daily_report/{production,preview,adapter,assembly,render}.py；orchestration/daily_report.py；docs/contracts/{daily-report,agent-report-handoff}.md | 已更新节点约束、location_basis、图号覆盖、临时位置公开说明和诊断。titles.py 核对无变化，补标题仍保持位置及正文 |
| 原选卡与报告接口 | reporting.py；docs/contracts/report-and-artifacts.md | 已核对无变化：compose_report 的放行、事件链去重及待处理审计不变，修改只作用于独立展示投影；五章报告不变 |
| Schema与公共引用 | examples/daily-report/{DailyReport,DailyReportInput,ReportContent}.schema.json | 已按实际类型重导出；GroupReply.schema.json 无变化。schemas/{evidence-card-v1,evidence-card-v2,reviewed-batch-v1,report-section-v2}.schema.json 无变化：location_basis 是日报投影字段，不加入原 Card |
| 完整离线案例 | examples/daily-report/{pending-input,pending-responses}.json；README.md；report.expected.md | 新增普通工程、待核查工程、缺少分类及待核查论文共同导出的固定响应例；原样例的图说明同步。所有原始输入、来源、编号及母版保留 |
| 既有算子案例及登记 | examples/operators/{run_examples.py,README.md}；examples/card-report/{demo.py,README.md} | 已核对无变化：20个公共算子案例及原五章/十一章结构报告交接接口未变；新展示案例位于 daily-report，新增覆盖由专项测试验证，不新增算子或CASES |
| 模板与说明 | docs/templates/daily-report/{fields-and-assembly.md,flow/README.md}；docs/daily-report-assembly.md；docs/agent-loop-quality.md；docs/daily-display-v2-maintenance.md；README.md | 已更新三段正文、全部工程条目填图规则及旧约定替代说明；report-template.md、模板README及两份 master.svg 无结构变化，母版不重画 |
| 索引、计数与执行图 | docs/operators/README.md；docs/contracts/README.md；docs/architecture.md；README.md当前算子图；docs/images/current-operator-graph.svg | 已核对无变化：节点、连接、调用方与数量不变；新元数据只属于既有日报投影，不新增公共阶段，不触发执行图重绘 |
| 主责、模板和维护规则 | docs/contributing/ownership.md；docs/operators/maintenance.md；docs/templates/operator.md | 已核对无变化：没有增加算子或调整负责人，不改变维护义务 |
| 历史资料 | docs/quality-cases/**、docs/superpowers/plans/**、examples/eval/** | 历史事实及冻结实验保留，不批量改写历史定位字段或旧结论 |

## 失败及未覆盖边界

- 有可用上游一级类的待核查条目直接沿用，即使类别尚未确认，不生成核验凭据。
- 缺少分类的待处理条目复用已有标题提示规则；未命中时暂列调度。分别以 title_hint/default_scheduling 记录，并在图下列出具体编号、临时章及原因；manifest.provisional_locations 和 diagnostics.diagram_locations 同步可查。填图不声称全部位置已确认。
- 结构化输入缺失 chapter、节点与章节不一致、重复身份或清单覆盖不一致直接失败并保留 manifest/diagnostics；不调用额外分类模型，不静默过滤。
- 未审核预览缺少一级分类时仍留 unclassified 明细及覆盖说明；只对已展示条目填图。
- 原始 body 作为不透明交付正文保留，不通过关键字删行。生产三段投影本身不生成定位行；本轮删除的重复行来自 render.blocks。问题/方法里的“定位环节”“环节定位”作为正文可保留。

## 验证

实际验证结果：
- `.venv/bin/python -m pytest -o addopts='' -q`：2259 passed、3 skipped、2条既有Decimal序列化警告，92.74秒。专项179项通过，其中本轮新增23项；全量包含最终源码与测试修改。
- `.venv/bin/ruff check .`、`.venv/bin/ruff format --check .`：通过，249个Python文件格式一致。
- `.venv/bin/python examples/operators/run_examples.py --all`：20个命名案例通过；`sage-daily demo --date 2026-10-24`及`examples/card-report/demo.py --report-layout inference-v2`通过，输出另存独立目录。
- 两份`assemble-report --responses`固定离线样例导出通过：原8项样例、新4项混合样例；新样例3个工程图号恰好一次，待核查论文无执行图号。
- 16份变更Markdown相对链接无缺失；两份SVG母版与HEAD字节一致；`git diff --check`通过。
- documents技能的打包LibreOffice仍缺失。按用户指定方法使用WPS只读导出并逐页查看两份样例：基准5页、混合3页，字体为微软雅黑，无乱码、重叠、裁切或多余空白页。保留既有章首导语与首组可跨页的现象，不改无关分页。原DOCX哈希不变；这是WPS结果，不是Microsoft Word跨软件验收。全部使用 WSL Ubuntu-22.04 的唯一开发检出 /home/xmdhb/projects/auto-research-report；本轮验证未调用真实模型、全量采集或Search，也未建立自动化。后续按用户明确授权提交并创建PR。真实成功链及同章多条聚类语义质量继续等待 Search；机械检查不替代语义验收。Word 页面检查另行区分 WPS 与 Microsoft Word，不修改运行时 not_checked_by_runtime 的历史清单。
