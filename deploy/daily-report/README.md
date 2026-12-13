# 日报的正式控制与部署

这里保留现有 `scheduler.py` 的单 worker、采集、初筛、分析、reader、图和导出流程。程序检查通过仍不等于来源人工审核通过。没有新 controller，也不会自动开启定时任务。

## 从明确的 main commit 部署

在目标 Linux 主机上，以能保留现有文件所有者的部署用户运行。使用仓库已合并 commit 的完整小写 40 位 SHA；分支名、HEAD 和缩写都会拒绝。已有虚拟环境及依赖由主机管理，工具不会安装软件包。

```bash
python scripts/deploy_daily_report.py \
  --repository /root/work/auto-research-report \
  --commit <40hex-merge-commit> \
  --root /root/daily-report
```

默认只暂存和校验。脚本用 `git archive` 读取该 commit 中的固定路径 `src/`、`config/`、`scripts/`、`pyproject.toml`、`README.md` 和 `deploy/daily-report/`，忽略工作区未提交修改。每个归档文件还须匹配对应 Git blob，避免换行转换、`export-subst` 等造成部署字节偏离源码。

新目录为 `/root/daily-report/releases/git-<commit>/generator/`。外层 `entrypoint.py` 与该 commit 的 `deploy/daily-report/entrypoint.py` 字节相同。新的 `release-receipt.json` 记录 `source_commit`、归档 SHA、所有运行文件 SHA 和现有模型/公告日期契约；旧 release 和旧 receipt 不覆盖。重复执行只接受完全相同的已有 release。

新代码目录为 0755，普通文件为 0644，Git 可执行文件为 0755。每次都必须以 `dailyreport` 用户实际运行 `--release-info`、`assemble-report --help` 和源码 import provenance 探针。探针必须从新 `generator/src` 加载模块；只有 root 能读取代码不算通过。探针不读取凭证或运行模型。

激活前由操作员 fetch main，并确认指定 SHA 属于 main 历史；工具可预检其他明确 commit，但不把它说成已验证 main：

```bash
git -C /root/work/auto-research-report fetch origin main
git -C /root/work/auto-research-report merge-base --is-ancestor <40hex-merge-commit> origin/main
```

确认上述结果、探针输出和当前 `scheduler.json` 的 SHA 后，才显式激活：

```bash
sha256sum /root/daily-report/config/scheduler.json
python scripts/deploy_daily_report.py \
  --repository /root/work/auto-research-report \
  --commit <40hex-merge-commit> \
  --root /root/daily-report \
  --activate --expected-config-sha256 <actual-64hex-config-sha>
```

激活读取并持有原有 `state.lock`、`generator.lock`；忙时直接拒绝，不创建或修改日数据锁。先备份 config 和现有控制文件到 `deploy/backups/`，再逐文件原子替换，最后切配置；失败时恢复已替换文件。保留原 uid、gid 和 mode。明确列入控制清单的新文件可原子创建，使用已部署 scheduler 的 owner/group 与归档文件模式；审计记此前不存在，回滚只删除本次创建且 SHA 仍相符的单文件。配置仅更新 `generator_command`、`source_dir`、`generator_commit` 三项，保留数据目录、字体、凭证位置、时区、模型配置和调度参数。不会启动/停止 daemon、服务或 timer，也不修改 secrets、日报归档、model state 或缓存。已有 daemon 不会被本工具重启；操作员应在日任务空闲时切换，并按原运行方式加载新配置。

新 commit 配置须满足对应 release 的 `source_commit`、入口布局、完整文件清单和所有 SHA。旧两个 baseline 仍可读取。schema 1 的 `state.json` 顶层旧 hash 继续作为历史 marker，不迁移；新的 attempt 才记录实际部署 commit。

## 调度拒绝与恢复前提

从已有采集/归档目录恢复（调度计划中的 `--resume-collection`，或带已有磁盘目录的 `--retry`）只适用于已登记在 `state.json` 的 `days` 中的日期。若日期既未登记又完全没有磁盘目录，裸 `--retry` 沿用人工触发首发契约，`automatic_attempts=0`；调用方应先核对登记状态。未登记日期若磁盘 `days/YYYY-MM-DD` 已存在，包括空目录、普通文件、符号链接或悬空链接，均不创建记录或启动作业。返回 `day`、绝对 `day_dir`、`source_qa=pending`，并明确标记 `status=unregistered_disk_artifacts`、`action=refused`、`reason=day_path_exists_without_state_record`。CLI 退出 **1**，stdout 为一行 JSON，stderr 为空。坏的 `days` 父目录或元数据查询错误属于配置/状态错误，退出 **2**，stderr 为 `configuration_or_state_error` JSON。

无 `--date` 时，`skipped_days` 按日期顺序列出全部拒绝对象，并继续扫描后续合法到期日；跳过信息不写入台账。若找到可运行的新日，顶层描述该新日；若只遇到孤儿日期，顶层描述最早拒绝日并附完整列表。已登记日期的重试生命周期保持，任何已登记运行中作业仍优先返回。

调用方必须先核对返回 `day` 与请求日期，再判断 `status/action`。退出 0 的 `running/review_ready/published/not_due` 不单独证明本轮新启动，必要时比较前后 `job_id` 或 attempt 身份；退出 1 还包括 `failed/review_blocked`，不可统一当成可重试故障。孤儿拒绝禁止自动改用 `--retry`、挪走旧目录或伪造台账；保留原盘和台账，只读核对可信历史证据后交操作员处置。`--internal-worker` 也只接受与当前 `running` 登记精确匹配、尚无执行回执的作业，不能手工重放旧 `job.json`。

单用户锁模型下，本防护确定性覆盖既有未登记孤儿目录、坏父目录、元数据 I/O 异常、预提交失败撤销及脱离台账的内部作业重放，并在提交前、提交后启动前和 worker 认领前复核全新日目录洁净性。它不承诺对忽略 `state.lock` / `generator.lock`、在内核系统调用微秒间隙替换目录的同 UID 对手提供内核级隔离。线上运行约束为单个 `07:05` `dailyreport` 调度器，关闭远端 daemon。

## 原初分析检查点恢复

原 `run --analysis-checkpoint PATH` 在正式 `--daily-report --direct-reader-writing` 的 targeted live 模式下，还会核对该 INITIAL 同一次运行旁已经封存的终态、审查日志与库存。日期、完整来源包 SHA、策略指纹、逐项输入、原 INITIAL、终态和费用均匹配时，精确复用的旧 INITIAL 对应终态沿现有 `TerminalCards` 支路交回汇总；缺卡仍由原 `AnalyzeEvents` 和卡片审查处理。独立 INITIAL 检查点继续使用原初分析复用行为。

新结果保留复用卡片和审查记录的原始行，并在 `initial-terminal-reuse.json` 与 `analysis-checkpoint-parent/` 中封存父文件 SHA、复用范围、历史失败及 prior/attempt/cumulative 实耗。原 `reused` INITIAL 回执保持原状态；后续来源审核通过这条真实血缘追溯初分析费用。原失败文件、同日模型账本及缓存保持；终态复用不新增审查调用，也不重置原预算。

同一 scheduler 对已登记日期明确 `--retry`，已发现完整 collection、INITIAL 和 reader 检查点时，会转发原 `--reader-checkpoint`。因此可先用下文原 preparer 写入来源核实后的字段修订，保留其余有效正文，再从这个入口补缺失分析。来源审核仍在原 Cards 和完整 INITIAL 可用于 `assemble-report` 时接入。若补 INITIAL 前已有真实通过来源与主题检查的 Kimi 概览，下面的原 `overview_checkpoint` 也可随同一 guidance seed 接入这条恢复路径，保留其每日预算。

## 有源恢复

`assemble_current_guidance.py SEED <原 entrypoint 参数>` 保留原接口。`entrypoint` 和 `generator_src` 必须来自同一已校验 release；`placement_guidance`、`request_guidance` 是 **exact task ID → text** 的直接映射，不能再包一层同名对象。注入提示仍要求原 Flash 独立验证。

原调度入口也可对已登记日期在明确重试时接入同一 JSON 指导，无须更换 controller；先确认上述日期及返回状态契约：

```bash
/root/daily-report/venv/bin/python -I -B /root/daily-report/deploy/scheduler.py \
  --config /root/daily-report/config/scheduler.json run-once \
  --date YYYY-MM-DD --retry --reader-checkpoint PREVIOUS_CHECKPOINT \
  --guidance-seed /root/daily-report/data/production/days/YYYY-MM-DD/guidance.json
```

seed 文件须位于配置的持久数据目录内。通常仅当原 Cards、完整 collection 和 reader checkpoint 已可用于 `assemble-report` 恢复时接受；另允许同时具备完整 collection、真实失败 INITIAL 和 reader checkpoint 的原 `run --daily-report` 恢复，但这条路径必须绑定既有 `overview_checkpoint`。冷采集、初筛或没有这组检查点的分析仍拒绝此参数。`--reader-checkpoint` 可省略以沿用该日已有检查点。JSON 的最小内容如下；两个 release 路径必须精确属于当前 active release，不能指向其他版本或 Python 脚本：

```json
{
  "entrypoint": "/root/daily-report/releases/git-<commit>/entrypoint.py",
  "generator_src": "/root/daily-report/releases/git-<commit>/generator/src",
  "placement_guidance": {
    "reader-placement:<exact-card-id>": "原来源与位置依据；仍须原 Flash 独立确认"
  }
}
```

原 `request_guidance`、`summary_context`、`overview_checkpoint` 可选契约保持不变。调度记录 seed 的路径和 SHA，并由入口再次校验排队后的字节；不把该 SHA 当审核回执。正文、来源和位置仍执行原 native 检查；未传 seed 的行为不变，仍使用同日持久模型账本、缓存和原 12/2/3 上限。

原生报告明确列出的待核 Cards，可在同一命令另传 `--source-review SOURCE_REVIEW_JSON`。它也只允许显式重试和合法 reader 组装恢复，文件须在持久数据目录内，调度记录并绑定其 SHA。`source-review-recovery/1` JSON 绑定原 Cards、原 initial checkpoint、原 live 报告与完整 source archive，并明确目标和补充来源；与仅提供提示的 guidance seed 分开。核心先验证这些绑定，再只对明确待核目标执行原 source review，沿用历史源审核的 1536 输出上限；reader 仍为 8192。

补充全文的标题比较把 ASCII `'` 与右弯撇号 `’` 视为同一字形；不改变原文件、原 SHA、arXiv 版本、词语和数字，其他标题差异仍按原校验拒绝。它只解决同版源的排版差异，不写入来源审核通过回执。

补充来源仍使用 `body`、`http_receipts`、`locators` 三项。HTML 绑定同版本官方 `/html/` 原件和完整章节/表格；若该版本只能提供 PDF，可绑定对应官方 `/pdf/` 原件，文件名以 `.pdf` 结尾，定位为 `page=8` 这样的完整物理页。PDF 由 `[report]` 中固定版本的 pypdf 直接从原始字节重放，读取第一页所有文字方向中的 arXiv 版本水印并核对标题，不能用手工转录文本替代。两种格式都要求真实同版 HTTP 200、无重定向、原字节和取得记录 SHA、一致的版本与标题、唯一完整定位，总源文本仍不超过 16000 字符；解析失败或不存在的页保持失败。部署该 PDF 能力前，现有虚拟环境须安装 main 对应的 `[report]` 依赖；部署工具不会代为安装依赖。

若原生运行在 `reader_projection` 以 `direct_reader_verification_incomplete` 失败，尚未生成 `daily-report/report.json`，可显式设置 `parent_report.mode: "failed_reader"`。该模式绑定原 live 根目录、完整 native Cards/INITIAL/终态日志，以及失败 manifest 声明的全部 artifacts（含 reader drafts、delivery、diagnostics）的原文件 SHA，不补造报告或覆盖父档。`targets` 必须恰为原 pending 列表中上游真正 escalated 的论文；已通过源审核、仅缺 reader 字段的论文须有原 diagnostics 与同源 draft 证明，仍由 reader checkpoint 修复，不纳入源复审。未指定此模式时仍执行原完整报告合同；其他失败阶段或缺少证明均拒绝。

结果先封存于 report 输出旁的 `.source-review` stage。任一目标仍待核时，返回 2 并输出 `source_review` / `pending` JSON，停止 reader 和 summary，不视为发布成功。全部目标真实通过后，才将新合并 Cards 交回原组装。再次从同一入口恢复时，可在 seed 中绑定已封存检查点：

```json
{
  "previous_source_review": {
    "path": "/absolute/path/to/previous.source-review",
    "sha256": "<SHA256 of merged/source-review-lineage.json>"
  }
}
```

`path` 是 stage 根目录；仅在原父档、来源及目标提案完全相同时复用其中真实 pass，未决目标仍执行原生复审。保留累计成本，不重置预算。原 reader checkpoint、同日模型账本与缓存继续复用，未标条目不变，不产生人工伪造的 pass。

若最新正常封存的 `previous_source_review` 已产生真实 false/escalated，且同阶段原生 relevance 子判决为 supported、仅余一条 generic 测量规则，可显式指定 `rule_applicability_parent: {mode: "previous_pending", lineage_sha256: "...", native_cards_sha256: "...", native_manifest_sha256: "..."}`。三个 SHA 必须指向该最新 stage 的 lineage、`native/cards.jsonl` 和 `native/manifest.json`；授权的 `parent_cards_sha256`、`parent_line_sha256` 与 `parent_report_manifest_sha256` 分别绑定这些真实 native Cards、当前未决行和 native manifest，不冒用最初 true 父档。所有原目标提案和来源仍须完全相同，只允许当前 active pending；已通过项、祖先或 failed-native stage、无同阶段真实 T7 支持/摘要与全文引用、或原父存在 cannot_fix 均拒绝。这里只更换有明确血缘的授权上下文；仍须再次由同次真实 T7 按原 signal/context 双引要求裁定，其他审核门不变。最初父档、已通过回执和累计成本仍保留。

若恢复的是失败 native 的原 `.pending` 归档，须在 `previous_source_review` 中显式使用 `mode: "failed_native"`：`path` 指向该原归档根目录，`files_sha256` 是全部原文件的相对路径 → SHA256 完整映射，`sha256` 则绑定该映射 canonical JSON 的 SHA256。不能用普通 stage 的 lineage SHA 代替此完整文件绑定。验证父档、来源与目标提案后，只复用其中真实 pass；未决或 `node_error` 不视为通过，仍交原生复审。旧文件和回执保持不变，所有失败成本继续累计，不清空模型预算，也不扩大未标条目的处理范围。

`reuse_kimi_overview.py` 只复用实际既有 Kimi 响应及其 manifest、state、routing 和来源绑定。只允许按已 hash 绑定的原 native review，机械派生 examples 和 source_ids 的精确有序子集；保留的例子和 lead_parts 所需引用不能删。lead、正文和每个保留例子的字节不变，不能新增来源或例子、调换顺序或删除整段。原响应 SHA 保留，另记派生 SHA 与逐项删除记录；后续重排仅重绑结构化 source alias，仍须真实 fresh Flash 审核，不增加 Kimi 概览调用或清空计数。新增正文条目不自动证明概览可复用，实际选中来源的 source hash、定性字段和方法引文仍须匹配。

在上述 INITIAL 恢复路径中，overview 对象仍使用原来的 `day`、`report_dir`、`response_file`、`state_file` 及对应的 `manifest_sha256`、`response_sha256`、`state_sha256`，**省略 `current_report_dir`**。原 pipeline 的 `live-<随机运行ID>` 不能预先猜定；入口从原 `--output` 得到本次计划根目录，原报告阶段在任何报告模型调用和本次 `daily-report` 输出目录创建前，把实际 `日期/live-*/daily-report` 路径一次性绑定给同一个复用 helper。错日期、越出计划目录、手写输出路径、重复绑定或没有实际输出上下文均拒绝。`assemble-report` 的原精确 `current_report_dir` 用法不变；没有 seed 的运行行为不变。

INITIAL 恢复仍使用原 SAGE 图、缺失项分析和有效终态/reader 检查点。新增通过的论文可以重排 source alias，但不会扩写旧概览；原概览选中的每一份来源仍须唯一匹配且保持源哈希、标题、问题、做法和方法引文，才进入原 fresh Flash 复审。任何不匹配都会拒绝复用，不改为另发 Kimi 概览。原 `identical_request` 缓存只有完整提示、参数和模型配置完全相同时才命中；补卡、重排或指导变化后不能预设命中。

既有合法 state 总调用可为 1–12，summary 仍最多 2。当前真实计数不得低于绑定的旧 snapshot，也不得超过上限。复用期间不能新增 Kimi 调用或改变计数，仍须真实、非 cache 的 Flash 来源审核，并保留原概览文字。完整 reader checkpoint 继续按原 source hash、正文和来源引用重放；无法重放不代表可以伪写 verified receipt。

一次性的特定 PR/日期取证补丁不在正式工具中。原 `source_evidence_63002` seed flag 明确拒绝。

`prepare_reader_checkpoint.py` 是原有三参数数据操作，把查源修订写入一个新检查点。用本次 active 源码提供同一组字段限制：

```bash
/root/daily-report/venv/bin/python -I -B /root/daily-report/deploy/prepare_reader_checkpoint.py \
  SOURCE_CHECKPOINT NEW_CHECKPOINT CORRECTIONS_JSON \
  --generator-src /root/daily-report/releases/git-<commit>/generator/src
```

只对指定卡片的旧正文回执失效，保留其他卡片和可复用的位置证据，再交原 reader 真正审核。它不生成 verified 回执，不改原目录、预算或筛选范围。

缺字段草稿须补全并通过原四字段检查才接受；显式 `retry_error_code` 必须精确匹配原草稿的实际失败码，只清新检查点的失败标记且对应正文回执仍失效，原失败记录、审计及其余有效稿保留。

若真实失败草稿的 `fields` 是空对象 `{}`，只有精确匹配 `retry_error_code` 且一次提供全部四个有效字段时才允许恢复；缺失、非对象或未知字段的旧 baseline 仍拒绝。补写内容不产生正文批准，后续仍走原来源绑定、字段与论文关系审核。

论文选证或关系引用绑定失败时，可查看 `reader-binding-failures.json` 的有界候选字段、原回复 SHA256 与长度、截断标记及所引来源定位摘要。该文件用于定位真实绑定失败，不是审核回执；原稿、失败状态及重试上限保持。

2026-12-07 对照 PR #118：当前 main 允许关键事实通过 `display_refs / display_bindings` 绑定多个独立 `DisplayAnchor`；合法跨栏边界或不相邻片段不再一律拒绝，具体顺序、结果字段、同来源及数值/设备约束见 [Reader 合同](../../docs/contracts/daily-report.md#展示多-span-与原文重绑)。非法选择仍可报 `reader_review_disjoint_display_spans`，可查看 `reader-delivery.json` 中的有界 `display_span_diagnostics` 和 Trace 的 `reader_display_span_binding`。诊断不记录正文或模型解释，不构成通过凭据，也不增加重试预算。

指定 PR 的最小补丁及一次原 Reader 复审可用 [validate-reader-once CLI/API](../../docs/daily-report-assembly.md#单次-pr-reader-复审)，直接产生新检查点、`validate-reader-once.json`、`reader-receipts.json` 和 `publication-decisions.json` 等审计，不必为核实阻塞项重跑完整 `assemble-report`。该 CLI 只接受明确 PR Card 白名单，不处理论文或位置重判，不自动导出或发布。正式 release 须包含 PR #118 并先以服务用户检查命令可用；本文同步不表示服务器已升级，旧 release 能力以其实际源码和回执为准。

正文已正确、但同来源的缓存位置需要重新核实时，可单独提交 `{"retry_placement_sha256": "<当前 placement 的 canonical JSON SHA256>"}`。摘要使用 UTF-8、`ensure_ascii=False`、排序键及紧凑分隔符计算；旧 placement 必须通过同来源摘要与位置字段完整性检查，引用仍由原 runtime 重放核验。该请求不能与 `fields`（含空值或无变化正文）或 `retry_error_code` 混用，只从新检查点移除匹配的位置缓存，保留原正文、正文审核和 draft SHA；纯位置批次还保留 `reader-entries.json` 原字节。未知卡片、错误摘要、无效或跨来源位置在写输出前拒绝。它不写入目标栏目或位置批准；后续仍由原 guidance 和 Flash 独立确认。已经 unconfirmed 的位置沿原恢复自然重试，不需要此请求。

## CPU 校验

```bash
python -m pytest tests/test_daily_report_deployment.py \
  tests/test_daily_report_guidance.py tests/test_kimi_overview_checkpoint.py \
  tests/test_daily_guidance_entrypoint.py tests/test_source_review_cli.py
```

测试使用临时 Git 仓库与明确标注的 mock native packet，不引用工作区历史运行数据，也不调用远端模型。uid/gid、原子激活及原锁的 Linux 测试应在 Linux 上执行。

## 论文高价值筛选与日报恢复

论文检查点恢复有两条互斥路径，均仅适用于已登记日期，须明确 `run-once --date YYYY-MM-DD --retry --paper-selection-checkpoint PATH`。检查点必须完整封存且与同一份完整 collection 绑定；允许保留 pending，但这些论文只能进入私有清单，不能进正文。仅日期相同不够。

- 已有 retained Cards 和 Reader（例如 12/3）：继续原 `assemble-report`，使用 `mode=recovery` 检查点，保留原 Cards/Reader 字节和 SHA、相关性、Reader 缓存及 `required_native_ids`；不重跑 INITIAL/Reader。
- 尚未进入分析、`resume={}`（例如 12/7、12/4）：state 必须有原正常初筛 pending 证明。完成单次或多批 `resolve-paper-screen-once` 后，scheduler 完整验证原档与新档的继承关系，只允许原 pending 子集收敛，其他 candidate/decision 零漂移，然后执行 `run --collection ARCHIVE --daily-report --direct-reader-writing --one-event-per-work --paper-high-value-screen --paper-selection-checkpoint PATH --paper-selection-sha256 HEX`。不带 `--collect`，不伪造分析结果。

`run` 的 checkpoint 与 SHA 必须成对提供，且必须搭配上述原生 collection、日报、直接 Reader 和论文筛选标志；拒绝 snapshot/demo、新采集、采集恢复、旧 analysis/Reader 检查点。SAGE 只读重放 SearchEvents，逐项核对全部分析输入的内容与顺序，包括完整 PR，再保留 keep 论文和全部 PR。normal 检查点不得夹带 Reader ref；半残 resume、parent-cards 冒充 retained Cards、筛选完成率不足配置门槛、来源残缺或缺原 pending 证明均硬拒绝。`paper-screen-only` 仍要求旧 Cards/Reader，不扩大 guidance、source-review 或 reader override 权限。

job.json 保存精确 selection 路径与 SHA，worker 启动、SAGE 消费、组稿及收尾再次复验。所有文件必须在 data_dir 内，普通文件及全部父路径不得为 symlink/junction；排队后替换字节立即阻断。成功重试也复验原档、输入和引用；normal 原档的 parent 是分析输入证明，不能当作已分析 Cards。

费用分阶段披露：原初筛历史费用保留；补筛新增模型/来源 HTTP 费用见 `resolve-paper-screen-once.json` 的 `new_request_count/new_billing/new_http_requests`；消费已验 checkpoint 的论文筛选 HTTP=0、LLM=0。新日随后首次 INITIAL、审核、Reader 和写作正常计费，不能宣称整个日报生成零模型费。日期窗口、双锁、每日 07:00 调度及原模型额度保持。

若待核原因是已归档同版本方法或实验段落未进入筛选材料，可用同一入口补充证据（不是重做来源审核）：

```bash
python -I -B deploy/scheduler.py --config config/scheduler.json run-once \
  --date YYYY-MM-DD --retry --reader-checkpoint EXISTING_READER \
  --paper-screen-only --paper-screen-evidence EVIDENCE_PACKET
```

补充packet沿用 `paper-screen-evidence/1`：覆盖完整候选集合，仅给确需补证的条目填写 `supplements`，原HTML/PDF与HTTP回执必须在 `data_dir` 内且逐文件SHA绑定。scheduler封存并传递packet路径与SHA，worker启动前和组稿筛选入口再次校验；实际解析仍走原同版补充来源读取器。此参数仅限显式日期重试的 `--paper-screen-only`，不能与 `--source-review` 或 `--paper-selection-checkpoint` 混用。无变化的合法筛选缓存继续复用，单篇补证仅失效该篇，原指纹费用累计保留；不新增采集、INITIAL或来源模型审核。

模型首次请求明确10键（首先必答 domain_relevant/domain_reason）、3条引文及文本长度限制；原第二次请求只接收有界安全结构诊断，不回显模型输入或任意额外字段。两次调用、原预算、逐字引用和三维门槛保持，格式失败和价值待核仍分别记录，不截断原回复制造通过。

启用 arxiv_inference 的正式调度计划增加 --paper-high-value-screen：正常新日报在 SearchEvents 后、AnalyzeEvents 前筛选；PR 筛选、官方公告日、原模型角色与 Kimi 12/概览2/priority3 上限保持。已有卡片用 run-once --date YYYY-MM-DD --retry --paper-screen-only，在原 worker 内经同一 SAGE 算子封存相邻 .paper-screen/selection.json，状态仍为 review_blocked，原 cards/reader/analysis 续跑指针保留。主会话交付逐篇清单后，再以 --retry --paper-selection-checkpoint PATH 沿原 assemble 继续；选择路径须在 data_dir 内，排队和入口均验证 SHA。少数筛选待核按下述完成率进入待审成稿；版本或源漂移、集合不完整仍拒绝；新筛选费用追加，不清原缓存/计数，不改变每日07:00调度。原最终正文/Word/图和网站上线验收仍须完成。


## 领域第一关与 85% 自动化交付

`paper-high-value-v4-domain` 只收录 LLM、VLM/MLLM 的推理执行、在线服务与系统/硬件加速；扩散语言模型须有明确语言推理解码或服务贡献。纯图像/视频生成、VLA、应用评测与纯训练不在收录范围。明确跑题的标题与摘要先确定性排除，不下载全文、不请求模型；相关但缺全文仍 pending。policy 与模型指纹保持冻结，历史 /1 记录按其原协议只读回放。

`SAGE_DAILY_MIN_SCREEN_RATIO` 与 `SAGE_DAILY_MIN_WRITTEN_RATIO` 分别控制初筛和写出达标线，默认均为 `0.85`，必须为有限数且在 `(0, 1]`。旧 `SAGE_DAILY_MIN_COMPLETION_RATIO` 兼容映射到写出线（独立新配置优先），不会同时放松初筛线。scheduler 透传这三个配置。初筛分母固定为 eligible；无论文为 N/A，有论文但全失败为 0%。写出分母冻结为入选工程、入选论文和应写失败 ID 的并集；写出不等于事实核验通过。

低于任一达标线仍继续写出全部合格工程及合法 keep 论文，pending 论文只进入置顶的私有审稿清单。最终 `disposition_table`（`daily-disposition/1`）驱动页首总数、分路数、保留、排除、待筛与待写，部署算法由 `scripts/sync_coverage_evidence.py` 从原生契约生成并校验同步。版本、根档、台账、零可信正文或导出一致性错误继续 fail-closed。

产出六件套 `report.json/report.md/report.docx/numbers.json/flow.svg/flow.png`，另存 manifest 与私有 `review-checklist.json`。`delivery_result` 分开记录 `artifact_valid/screen_coverage/written_coverage/review_required/publication_ready`。达标为 `reviewable`（旧 status 可为 `complete_with_pending`）；有正文但覆盖不足或整路缺稿为 `delivery_result.state=partial_draft`，清单使用 `status=internal_partial`，页首明确标为内部部分稿。公开导入验收与旧版网站导入器都拒绝；调度收尾仅在完整校验后保留为 `review_blocked`，不自动重跑，缺退出回执如实记录。无可信正文或契约损坏为 `failed`。三态都不代替人工签字，机器始终写 `publication_ready=false`。文风建议单列，完整模型候选先存 `reader-candidates.json`；来源型号、数字、版本和独立事实回执校验不放松。

`resolve-paper-screen-once` 保持旧退出码：封存 complete 返回 0，封存后仍有 pending 或预检拒绝返回 2。stdout 的 `paper-screen-resolution/1` 收据用 `sealed=true/state=sealed_pending` 与 `sealed=false/state=preflight_rejected` 明确区分；调用方应验证收据及封存散列，不能只看退出码。

上线并核验新 release、只读确认 12/08 已在台账中登记后，原地重筛使用已有 complete collection，保留原 attempt 与同日 model-routing 目录：

```bash
SAGE_DAILY_MIN_COMPLETION_RATIO=0.85 /root/daily-report/venv/bin/python -I -B \
  /root/daily-report/deploy/scheduler.py \
  --config /root/daily-report/config/scheduler.json run-once \
  --date 2026-12-08 --retry
```

该日期原状态为空 resume 的初筛失败，调度 `_plan` 自动选择现存 `collect-7d59cd8fba22`，传 `--collection` 和 `--paper-high-value-screen`，不传 `--collect` 或旧 selection checkpoint；新建 attempt，复用同日 `model-routing` 中的原文缓存与预算，不覆盖 108 篇原档。没有完整缓存的相关论文仍可能需要既有来源恢复逻辑，不能承诺缺失原文凭空出现。网站 `import-pipeline-report.py RUN_DIR --inspect` 接受 `complete_with_pending` 并只读校验 schema/哈希；导入预览后仍须对本次 `bundle_sha256` 人工审稿签字，才使用网站既有发布入口。
