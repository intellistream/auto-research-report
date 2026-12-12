# 论文高价值选择记录

## 本地恢复的完整性与安全边界

`journal-index` 的摘要、请求前 `.started.json` 标记和 `decision_from_reply` 确定性重建共同用于防止崩溃后重复付费、防止单文件或半落盘损坏，以及防止 decision 偏离原 reply。新模型调用的 trace 还记录经过安全检查、实际交给判断器的回复文本的 SHA-256；只改 `reply + decision + index` 而保留原 trace 会被拒绝。历史 trace 未记录该摘要时只能提供原有的完整性检查，不能凭空补出响应真实性凭据。

这些文件都是本地明文 JSON，不是独立可信的签名锚点。没有外部 HSM、受保护签名服务或只追加远程日志时，对拥有同一数据目录完整读写权限、能同时伪造 journal、trace、index 及其他本地记录的特权修改者，单机文件不能提供密码学不可伪造证明。原子发布和 SHA-256 校验不等于抵抗此类联合伪造；本合同不作该承诺。

历史 journal 在来源刷新后使用其旧指纹对应、由 SHA 绑定的旧 inputs/candidate 重放；旧记录没有 `reply_context` 也不改用补抓后的 candidate。旧正文和旧费用保持原记录。

2026-12-09 核对：正常筛选遇到缺少 `reply_context` 的旧 v1 日志时，可用固定 v1 策略、当前候选全文、历史及模型配置重算指纹；只有与旧日志完整一致才绑定本轮封存的 inputs 引用及真实 v1 策略 SHA，作为 `superseded_usage_refs` 重放原决定并累计费用。该引用不把旧待核/排除变成 v2 缓存，新判断按当前指纹另存。无法证明历史输入一致时仍拒绝，不以新来源猜测旧上下文；同指纹篡改和旧模型回复/决定失配仍严格拒绝。

真实 HTTP 请求的 DNS 在独立、可终止的标准库子进程中解析，超时或取消后终止并等待回收；数值地址交给请求内的连接后端，连接多地址、TLS、池等待、响应头和正文共用 monotonic 绝对截止。原始 URL、Host、TLS SNI、证书主机名校验及 HTTPX 代理路由保留，解析的是实际连接端点（直连目标或代理）。受限调用使用串行专用客户端；不支持与其他线程同时共享该客户端。MockTransport 继续使用原离线注入路径。解析子进程不导入应用代码，测试慢 DNS 应替换子进程解析程序，不能用父进程的 `getaddrinfo` monkeypatch 代替。截止异常不重发模型请求，未收到服务端账单时仍记未知费用，绝不推定为零费用。

执行定义在 `contracts/paper_screening.py`，纯标准库校验器供原生成器和隔离部署验收共用。选择记录是独立发表取材凭据，原 Card、相关性和事实审核凭据继续保留。

## 单次增量补筛（仍为 `/1`）

`resolve-paper-screen-once` 接收旧 `selection.json` 及精确 SHA，仅处理原 pending 的唯一子集。未传 `--card-id` 时按 ID 排序处理全部 pending；已裁决候选和未点名 pending 的 candidate、decision、历史费用及引用逐字段保留。输出必须是 data root 内的新目录，所有输入引用及父路径均禁止符号链接，并使用原 scheduler 的 `data-root/generator.lock` 锁域。

每篇最多一个模型请求，显式关闭 429 重试，来源、PDF 子进程和模型共用有限正数的总预算（默认 300 秒，上限 600 秒）。每篇先原子封存 journal，再发布汇总。中断操作的 journal 从同日操作状态恢复，不再次付费；正常完成后再次补筛须显式指定新输出目录。来源未变时旧 journal 进入 `cache_lineage`；补抓改变指纹时进入 `superseded_usage_refs`，引用不得重复。

`selection.json` 继续保存整份档案的历史总账；不能把继承行的 attempt 用量清零来表示本轮费用。独立 `resolve-paper-screen-once.json` 绑定旧/新 selection SHA、目标及实际处理集合、保留行摘要、deadline、`new_request_count`、`new_billing` 和 `new_http_requests`。`validate_resolve_receipt` 检查继承零漂移及新增账本。剩余 pending 合法封存但 CLI 返回 2；只有 pending 为空才 complete 并返回 0。此命令不会生成 Reader 或日报。

显式 `--refresh-sources missing` 只补缺实质正文的目标：先精确版本 HTML，缺失或无正文再取同版 PDF；每篇最多 6 次来源请求、至少 3 秒节流和 8 MB 总字节上限。PDF 用现有 `arxiv_pdf.read_pages` 在受限子进程解析全部物理页（最多 200 页、最多 20 秒且不超过剩余预算），超时杀死并回收子进程。URL、重定向、版本戳、标题、正文、receipt 和 parser 均核验；来源错误版本、跳转或标题不符硬拒绝。

新快照显式记录任意 `source_version=vN`，验证只重放已封存字节。相同正文/parser/选择库存复用零 HTTP；相同版本 URL 的正文漂移保留两代快照并硬报 source drift。全部可读节、表或页构成库存，预算只选择整段；未展示库存及旧 supplement 的未选节/物理页必须保留在 omitted 中。`omitted_source_count>0` 时禁止 insufficient，仍允许 pending；逐字引文、8 键 schema 及原 v1 source-review 规则均保持。

初筛显式启用 `screening_identity=True` 时，缺少标准正文标题的长完整标题还可核对开篇相邻标题块。从 `body` 开始（无 `body` 则从根节点），按文档顺序连续遍历，跳过 head/nav/script/style/noscript 子树；容器及行内节点共用最多256个访问节点的总预算，进入 main/article 不重置。标题块必须在预算内完整遍历后才能加入候选，累积最多4个段落/标题块、2048字符。遇 section、h2–h6、table、figure、摘要/致谢/参考文献语义区或页脚（footer、contentinfo、ltx_page_footer/ltx_footer、doc-pagefooter/doc-footer、page-footer/document-footer）即停止；ltx_section/ltx_subsection/ltx_subsubsection、ltx_table/ltx_tabular/ltx_figure及heading/table/figure语义标记也不能作为布局包装。以独立单词 Abstract 或“摘要”开头的普通标题/段落同样终止搜索。至多进入首个开篇 article，允许它到 body/根节点之间仅由纯布局 div/main 祖先链包裹（包括 LaTeXML 的 ltx_page_main/ltx_page_content）；这些祖先仍须依次经过同一停止检查，包装不重置任何预算、已收集标题或停止状态。aside等非布局包装、article内嵌套或第二个article立即停止，不另起搜索。只比较从首块开始顺序拼接的完整候选，沿用严格标题排版比较，不从正文或参考文献找标题。无法识别标题仍可按 `html_title_unavailable` 获取同版 PDF；已识别的标题冲突或版本冲突硬拒绝，不回退 PDF，也不能由普通段落覆盖标准标题冲突。共享及专题读取器不启用此回退。

新封存库存另写 `extraction_parser=paper-screen-body-inventory/1`，继续从章节中拆出表格，并排除摘要、致谢和参考文献。旧 `parser=lookup.arxiv.ArxivClient.paper_sections`（或早期 `/1` 快照省略 `parser`）且无 `extraction_parser` 的快照则按 `754a19a1` 的默认章节语义重放：保留内嵌表格/公式的原始文本、原定位及顺序，不补入新默认章节兜底；显式空值或未知 `parser`、旧快照携带非空 `extraction_parser` 均拒绝。版本标记只选择原解析语义，所有原 SHA、逐项提取与逐字引用核验照常执行；即使重算快照和条目哈希，伪造提取仍须因与原字节回放不符而拒绝。

## 集合与版本

完成补筛后的 `/1` normal 检查点可由 `run --collection ARCHIVE --daily-report --direct-reader-writing --paper-high-value-screen --paper-selection-checkpoint PATH --paper-selection-sha256 HEX` 只读消费。路径与 SHA 成对且精确绑定，拒绝新采集、snapshot/synthetic、旧分析或 Reader 检查点；要求 `mode=normal`、无 Reader ref、`status=complete`、`pending_card_ids=[]`。离线验证全部引用并比较当前 PreparedInput 的全部 analysis_inputs 与原 parent 的内容和顺序，包含每个 PR，之后才筛出 keep 论文；不重做来源 HTTP 或筛选 LLM。

scheduler 的新日早停恢复要求 `resume={}`、同一 collection 和 state 中可信原 pending 证明；新旧档全部验证，仅原 pending 子集可改变，其他 candidate/decision 原样继承。已有 Cards+Reader 则继续 `assemble-report` recovery 路径，原字节、相关性与 required_native_ids 语义保持。两种恢复都要求显式日期重试，拒绝半残指针及 parent-cards 冒充已分析 Cards；job、worker、SAGE、组稿和收尾持续复验真实路径与 SHA。新日首次分析、审核与 Reader 的费用另计，消费 checkpoint 零筛选调用不表示整个生成过程零费用。

记录保存 `day`、`mode`、`status`，以及 `eligible_card_ids`、`archive_paper_ids`、`required_native_ids`、`selected_card_ids`、`excluded_card_ids` 和 `pending_card_ids`。候选必须逐篇覆盖、互斥、无重复，入选/排除/待核三集合恰好覆盖候选。版本、归档证据、策略、模型和历史上下文均参与指纹绑定。

常规模式在首次分析前接收真实 `PaperSubject`，因此被筛掉的论文可能没有 INITIAL Card。已有卡片恢复模式从当前真实候选接续，保留全部原 Card 和父 reader 文件。两种输入适配复用同一判定实现，不能制造 Card 补齐接口。

## 逐篇判断

每篇包含实质影响、证据支持和独立增量三维判断、中文取材理由、明确机制和边界、同版本直接原文引用及定位、原材料 SHA、真实本次费用与累计/复用记录。论文提出的改变与它引用的已有方法分开描述。指标本身、质量提升或发生在推理阶段不足以单独证明高价值；微基准、理论和仿真证据如实记录成熟度。

保留数没有配额，零篇保留也是合法的明确结果。策略v2区分来源缺失与研究自身验证不足：`support=partial` 表示材料缺失或判断仍未知；`support=insufficient` 表示已给同版方法、实验及局限足以判断研究缺少支撑其核心贡献的验证或收益归因，可按高价值不足排除并给具体理由。模型失败、来源缺失或不确定不能改作排除来通过完整性门。

保留仍要求 `material/direct/independent` 和真实非摘要证据。排除须有明确的 `local`、`repeated` 或 `insufficient` 依据；另一维未知不会抹掉已经成立的排除依据。`insufficient` 还要求实质来源、非摘要引用且组包无遗漏。理论、仿真、小规模实验、沿用基础工具或没有覆盖未声称的场景，均不单独构成验证不足；应按实际主张及适用边界判断。

模型原回复的理由、机制与边界各至多600字符，引文至多3条，须逐字绑定原段落。结构失败的原调用日志可附 `validation_details`，仅存有界的允许字段位置、错误类型和固定约束说明；旧日志不要求该附加字段。此诊断不替代真实回复、决定、引用或用量，不改变选择schema或取材政策指纹。

来源编号失配的失败调用也可在 `validation_details` 保存安全诊断：仅已知短编号、引用位置、引文SHA、逐字命中的已提供来源编号（最多8个）及总数/截断标记。它不含正文或未知模型输入，不自动修正原引用；只有模型的新回复再次通过原逐字绑定和决定校验，才可产生有效决定。未知来源、没有字面命中的引文继续拒绝，旧日志仍兼容。

第二次请求的用户材料可另带 `retry_citations`，补全失败引用所指的文字上下文。仅已完成结构校验、所选编号已知、原句在本次来源中逐字命中且通过原保密检查时，提供引用序号、已知编号、原句与有界匹配编号及计数。整个用户材料仍由原 `untrusted_source` 转义包装，系统提示不放正文；不附旧理由、结论或整份回复。未知、无命中或敏感内容不加入该上下文。它不保证模型遵从，原第二次回复仍须完整通过逐字绑定与决定校验。

## 校验与复用

```python
validate_selection(
    audit_or_path, cards_or_path, *, day, collection_path,
    reader_checkpoint=None, evidence_packet=None, history=None,
    source_snapshot_replay=None,
) -> dict
```

原集合、来源版本与引用位置、父档字节、策略/模型/历史指纹必须匹配。输入和策略未变可复用原决定；单篇变化只使该篇缓存失效。使用排队检查点时同时验证其 SHA，最终报告另外保存原选择字节并纳入 artifacts 清单。

策略v2更新真实策略版本与SHA，不把旧结果改标成新政策下的模型调用。由于保留标准不变，只允许复用固定v1策略下的合法 `keep`：先核当前策略缓存；其不存在时，才按当前相同的来源、模型和历史重算固定v1指纹，核原 `keep`、原final、日志、引用及累计费用。审计行显式保存 `decision_policy_sha256` 为真实旧策略SHA，输入指纹仍是原值，旧文件完全保留。校验器仅在 `cache_hit=true` 且 `keep` 时接受这条明确兼容路径；旧待核和排除不走此兼容，不能用任意策略SHA复用。

选择恢复可用正式入口的 `--paper-screen-evidence` 补充独立同版材料。scheduler仅在显式日期重试的选择停点接受，向组稿入口传入路径及SHA并再次核验；底层仍使用已有 evidence packet 与原补充来源读取器。packet的候选集合必须完整，未补证的候选保持原材料和指纹；补证仅失效相应论文，旧指纹费用仍计入累计用量，不重跑采集、INITIAL或来源审核。

独立 HTML/PDF 提取快照需调用方注入真实离线回放函数：校验器先核全部原文件的作用域与 SHA，再把已核原字节交给原解析器，逐项比较类型、定位和文本。缺少回放函数时拒绝此类快照。正式组稿和部署验收从明确的 active 源码加载该适配器并核模块来源；回放不联网、不请求模型。直接来自已绑定原 Card 的证据继续按原字节核对。

## 组稿和发布

仅 `complete` 且待核为空的选择可用于正式发表投影。新 active 正文和 reader 集合必须严格等于原 PR 集合加上高价值入选且通过原相关性与来源审核的论文集合。常规前置筛选的 keep 不覆盖后续 native 相关性结论；高价值入选数、相关性排除数和实际发表数分别记录。已知相关但被高价值筛选排除的论文不进入 reader 待处理；它们原稿和回执在绑定的完整父档中保留。选中论文的原 reader 未通过时，仍按原审核门阻止成稿。

原官方采集总数、原相关性排除数和新发表排除数分别记录。组稿只重算数量、目录、导语、概览引用与图等受集合变化影响的派生产物；原 INITIAL、来源审核、费用、缓存和失败历史不重跑或重置。
