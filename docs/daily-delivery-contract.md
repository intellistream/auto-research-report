# PR 1 交付契约

覆盖率只决定交付分级，不阻止其他合格条目写稿。领域政策、模型绑定、来源身份、旧封存协议和人工发布权限保持原规则。

`contracts/paper_screening.py` 是 `daily-disposition/1` 的唯一规则源；部署副本由 `python scripts/sync_coverage_evidence.py --write` 生成，再用 Ruff 格式化。无参数运行同步脚本按 AST 检查漂移。不得手改部署镜像。

最终条目表以唯一 ID 记录来源、keep/exclude/pending、是否应写、是否已写及分析失败。候选集合必须守恒、分组互斥，已写集合必须属于应写集合；计算结果时重新核对表与计数。页首只使用这张表的计数。待筛论文不属于正文写出分母，也不能出现在正文；入选后分析失败仍保留在应写分母。

| 字段 | 含义 |
| --- | --- |
| `screen_coverage` | eligible 中已完成 keep/exclude 的比例；无论文时 `applicable=false, ratio=null`，全部失败时为 0 |
| `written_coverage` | 完整且未命中硬性内容/事实问题的草稿 ID ÷ 冻结应写 ID；不是 verified 比例 |
| `artifact_valid` | 有可信正文并完成契约与导出检查；异常时置 false |
| `review_required` | 始终为 true |
| `publication_ready` | 机器始终为 false |
| `state` | `reviewable`、`partial_draft` 或 `failed` |

两项达标线独立配置。旧 `SAGE_DAILY_MIN_COMPLETION_RATIO` 仅兼容映射到写出线，新 `SAGE_DAILY_MIN_WRITTEN_RATIO` 优先；初筛用 `SAGE_DAILY_MIN_SCREEN_RATIO`。两者默认 0.85。

部分稿保留相同六件套及全部缺口，页首明确显示“内部部分稿”，`delivery_result.state=partial_draft`，manifest 使用独立的 `status=internal_partial`。该状态既被调度验收拒绝，也不在旧网站导入器允许的预览状态中；不能沿用旧 `partial_draft` 清单状态冒充可导入稿。零正文、错误根档或版本、台账不守恒、文件不一致只留故障信息和安全检查点。程序检查不能授予发布权。

`reader_field_assessment` 分开给出 `content_usable`、`fact_risks` 和 `style_notes`。字数、中文比例、来源内专名和标点仅为建议。两套写稿器在字段筛选前调用候选保存钩子；投影层记录各栏判断，私有清单合并提示。默认保留原稿，不因文风进入多级救稿链；可选压缩函数最多调用一次，任何实质语句、条件、数字或引用变化以及仍超限均退回原候选。独立事实审核按最终字段散列绑定，任何改字都会使旧回执不可复用。

论文取材按完整 evidence block 选入 32,000 字符预算，放不下的整块记录在 `omitted_source_blocks`；不会裁半张表。错误版本仍拒绝该材料。单条取材错误进入私有清单，定位临时失败沿用临时栏目。优先级选择器仅对限流、临时传输和服务 5xx 失败降级，记录 `priority_selection_skipped`，复用原授权普通模型和预算；鉴权、非法配置和损坏预算账依然硬停。
