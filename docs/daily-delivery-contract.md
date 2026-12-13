# PR 1 交付契约

覆盖率只决定交付分级，不阻止其他合格条目写稿。领域政策、模型绑定、来源身份、旧封存协议和人工发布权限保持原规则。

`contracts/paper_screening.py` 是 `daily-disposition/1` 的唯一规则源；部署副本由 `python scripts/sync_coverage_evidence.py --write` 生成，再用 Ruff 格式化。无参数运行同步脚本按 AST 检查漂移。不得手改部署镜像。

最终条目表以唯一 ID 记录来源、keep/exclude/pending、是否应写、是否已写及分析失败。候选集合必须守恒、分组互斥，已写集合必须属于应写集合；计算结果时重新核对表与计数。页首只使用这张表的计数。待筛论文不属于正文写出分母，也不能出现在正文；入选后分析失败仍保留在应写分母。

失败项须有明确归属：入选后失败仍应写，失败后补写同一 ID 只计一次；旧流程未筛失败只有在原生档案确认同版身份后才记为 pending，`analysis_failed=true`、`expected=false`，由 `unselected_failed` 独立计数，不能伪造 keep。无法绑定原生来源或已验证筛选集合的失败 ID 拒绝。工程与论文的应写、已写、待写分项分别等于总数。

无 `paper-selection.json` 的旧流程在构建展示卡和应写集合前，用 `contracts/paper_failures.py` 核对封存采集、原生成功卡、`events.jsonl` 与 `analysis-failures.json`。缺成功卡的同版论文须同时有准确的事件和失败依据，才归为未筛失败；失败占位卡不能成为 keep，也不进入正文发布决策组。原生输出封存 `legacy-paper-failure-scope.json`，绑定原采集清单 SHA；免模型续装从封存记录重算归属，部署端另从真实采集及台账独立复算。该纯规则同样由同步脚本做 AST 防漂移检查。

| 字段 | 含义 |
| --- | --- |
| `screen_coverage` | eligible 中已完成 keep/exclude 的比例；无论文时 `applicable=false, ratio=null`，全部失败时为 0 |
| `written_coverage` | 完整且未命中硬性内容/事实问题的草稿 ID ÷ 冻结应写 ID；不是 verified 比例 |
| `artifact_valid` | 有可信正文并完成契约与导出检查；异常时置 false |
| `review_required` | 始终为 true |
| `publication_ready` | 机器始终为 false |
| `state` | `reviewable`、`partial_draft` 或 `failed` |

两项达标线独立配置。旧 `SAGE_DAILY_MIN_COMPLETION_RATIO` 仅兼容映射到写出线，新 `SAGE_DAILY_MIN_WRITTEN_RATIO` 优先；初筛用 `SAGE_DAILY_MIN_SCREEN_RATIO`。两者默认 0.85。

历史封存的兼容字段保留原值：无论文时 `selection_readiness.decided_ratio=1.0`，而通用 `completion_readiness(0, 0).decided_ratio=0.0`。这些字段仅供历史协议回放，不代表当前初筛完成率；当前展示、分级与验收统一以 `screen_coverage.applicable=false`、`screen_coverage.ratio=null` 表示不适用，不按空集合通过。

部分稿保留相同六件套及全部缺口，页首明确显示“内部部分稿”，`delivery_result.state=partial_draft`，manifest 使用独立的 `status=internal_partial`。该状态被公开导入验收拒绝，旧网站导入器也不接受；不能沿用旧 `partial_draft` 清单状态冒充可导入稿。零正文、错误根档或版本、台账不守恒、文件不一致只留故障信息和安全检查点。程序检查不能授予发布权。

`reader_field_assessment` 分开给出 `content_usable`、`fact_risks` 和 `style_notes`。字数、中文比例、来源内专名和标点仅为建议。两套写稿器在字段筛选前调用候选保存钩子；投影层记录各栏判断，私有清单合并提示。默认保留原稿，不因文风进入多级救稿链；可选压缩函数最多调用一次，任何实质语句、条件、数字或引用变化以及仍超限均退回原候选。独立事实审核按最终字段散列绑定，任何改字都会使旧回执不可复用。

论文取材使用 `contracts/reader_sources.py` 的完整块选择规则，原生与部署镜像共同按来源 ID 加正文计入 32,000 字符预算，放不下的整块记录在 `omitted_source_blocks`；不会裁半张表，完整档案仍检查版本及摘要。同步脚本同时检查选材与覆盖规则的 AST。单条取材错误进入私有清单，定位临时失败沿用临时栏目。优先级选择器仅凭明确未发送的连接失败，或已明确计费状态的 429/5xx 拒绝收据降级，记录 `priority_selection_skipped` 和发送/费用依据，复用原授权普通模型和预算；发送后超时、未知费用、鉴权、非法配置和损坏预算账依然硬停，重载不改变结论。

已确认事实冲突的回执即使有完整四栏，也不能计入已写；缺少回执但没有确定性事实冲突的完整草稿保留原待审规则。源码路径、原始异常和内部诊断属于硬内容问题，须改为可读说明。计入应写的失败 ID 必须属于最终入选工程或 keep 论文；已失败后补写的同一 ID 仅计一次，未筛失败独立计数，未知归属拒绝。历史页首和摘要仅保存在带日期的来源记录，当前 JSON/Markdown/Word 页首与分项统一从最终处置表及最终待核集合生成。

中文自然量词、卡数与时间读数（如“八张卡”“三分钟”“零点二秒”）按对应阿拉伯数值核对来源；换算会扫描全部来源量，避免同值百分比遮住合法时延换算。来源可证的单位换算、合理约数与非测量序号继续保留。路径和异常检测使用 ASCII 标识符边界，并同时识别半角、全角冒号，中文紧贴代码也属于硬内容问题；正常来源 URL 和合法专名仍可保留。

PR 1 不再扩展自然语言正则来判断设备型号、厂商和倍率分别属于哪项实验。同段出现设备数和时延等不同量纲时，基础数字核对无法保证每个数值都归属正确。此类跨量纲设备数和复杂语义归属由人工审稿核对，留待 PR 3 通过结构化实验声明处理。

公开导入验收始终拒绝内部部分稿。调度收尾可单独校验并保留有效完整内部稿，进入 `review_blocked`，不自动重跑；缺进程退出回执时明确记录缺失，不能推定退出码。旧版分析前 pending 停机只在验证原档继承关系后自动携带原检查点和摘要续跑，无法验证则转人工处理并给出带日期的显式恢复命令。

内部校验仍可读取论文覆盖计数。调度器保存内部部分稿时只留候选路径、诊断和退出记录等审稿信息，不保存 `candidate_coverage_proof`。保留完整交付前须验证 Word 主文档类型、非空正文和全部可达的内部部件及其关系，外部链接不访问。

旧 `state.json` 即使没有 `legacy_pending_reuse` 标记，也按原命令、attempt 的选稿记录、原 pending 证明及真实封存文件/SHA 核实继承。允许恢复的实际 job 同时携带 `--paper-selection-checkpoint` 与 `--paper-selection-sha256`。旧 `review_blocked` 记录继续等待带日期的人工 retry；不会因读取旧格式而自动改成到期重跑。

## 未筛论文失败证明的迁移

这一步只适用于没有选稿档且需要说明论文失败归属的检查点。**普通旧读者稿缺少 `assessment` 不受此迁移限制**，仍按内容与事实回执规则检查。

先打开 `legacy-paper-failure-scope.json`。早期简版和现版都标记为 `legacy-paper-failure-scope/1`，须按实际字段判断。现版至少要能核对以下三组证据。

| 证据 | 最低要求 |
| --- | --- |
| 采集与日期 | `collection_manifest_sha256` 与原采集清单、读者来源记录及存在的工程清单相符。`date_basis` 取自原请求，值为 `announcement` 或 `first_submission`。原采集清单及响应散列须能追溯到原始列表和定版摘要。 |
| 逐篇身份与摘要 | `records` 保留 `source_type`、`record_id`、`title`、原摘要正文的 `abstract_sha256`，以及 `metadata` 中的 `identifier`、`version`、`atom_id`、`published`、`announcement_date`。公告日用同日公告列表与固定版本摘要核验，Atom 可为空。首次提交须有同版 Atom 链接和相符的首次提交时刻。 |
| 归属集合 | `archive_paper_ids` 与运行清单的 `legacy_archive_paper_ids` 一致。`unscreened_failed_item_ids` 和 `selected_failed_item_ids` 可由原生卡、原始事件及失败台账逐项复算。 |

简版通常只有标题、版本和链接等身份信息，缺少日期口径或逐篇摘要散列。仅凭旧身份无法证明失败事件确属当天的同一份原文，所以拒绝直接免模型续装。**已经封存完整六件套的旧稿即使缺进程退出回执，也保留产物路径并进入 `review_blocked`，不自动重跑，不允许公开导入。** 缺回执时不推测退出码。真正中断、缺文件或文件校验失败仍走中断处理。

1. 保留原稿和状态文件。按日期找到可信的完整采集归档，验证清单、原始响应散列、日期口径和定版摘要，再核对同版成功卡、事件及失败台账。缺可信材料时保持人工阻断，不能手填证明或只改版本号。
2. 证据齐全后，在新输出目录用原采集归档和原始输入重新生成并封存完整证明。重建可能重新调用模型并产生费用，先由操作员核实预算和授权。核验新稿的失败归属、清单和内部验收结果后，再用新检查点免模型续装。保留原档供对照。

另有一种停机发生在分析前初筛仍为 pending 时。如果当天 `state.json` 中原始 `paper_selection` 证明缺失或损坏，单独指定检查点路径无法恢复该绑定。先从可信历史备份或封存档核验并恢复原始证明，核对原命令、尝试记录、路径与 SHA-256。无可信备份则保持人工阻断，不自动重跑。确认原始绑定与后继档的继承关系后，才执行 `run-once --date <day> --retry --paper-selection-checkpoint <verified-path>`。
