# 固定断言在线对照：单对象审稿与分句审稿

2026-11-03。结论：分句版本在这组固定开发案例中保留了全部 5 条正确断言，并消除了本轮摘录格式拒绝，但没有提高错误断言识别数。两版均漏掉 CUDA 图复用对象错误和“一次处理全部图片”的范围错误，仅识别“内核启动开销导致重复计算”。新版本完整填写 15 个分句比较，仍将其中两处错误含义判为 supported；完整分句覆盖不等于正确语义判断。

这是 Codex 根据保存来源预先核对的开发诊断，包含提示中已经覆盖的主题和 3 条明确标记的构造变体。不是人工盲评、held-out 测试或泛化准确率估计；旧模型输出没有被用作真值。提示与输出 schema 同时改变，不能将差异单独归因于分句切分。

## 输入、冻结与执行

- 使用保存的 `transfer-run4`、`a7-run4` 的实际 BoundClaim、完整 rendered_text 和 SourceBlock；原来源一字未改。
- 8 条固定案例：3 对机制/范围对照，加 A7 两条正确断言。5 条预标 supported，3 条 unsupported；1 条构造正确修正、2 条构造错误变体。其余 5 条为原档文本。
- A7 delivery.2 的完整前缀保留 `DP>1`、`cpu_offload=true`、`dp_shared_memory=false` 三项合取；正文不重复第三项仍受支持。delivery.1 陈述缺少 A，是原文缺少 A 和 B 支持的子命题，文章覆盖不足另计。
- 所有 transfer 案例还收到同一份原始 FlashAttention 范围块和 cap=8 范围块。新旧同一批的来源、完整文本、前缀、元数据完全相同；新输入仅多 `segments`。使用中性 ID c01–c08，标签和构造说明仅在本地。
- 在首次请求前，源核对、输入、预期标签、4 个完整请求模板、两套实现快照全部冻结；`freeze.json` 记录 163 个文件哈希，HEAD 为 `51a8924833c5e78e300246024b3116cae19131b0`。旧 schema/prompt 来自 `implementation-run4`，新版本来自该 HEAD 的实际工作树快照。
- 严格 4 次 HTTP 请求，顺序 old-b1 → new-b1 → old-b2 → new-b2，每批 4 条。review temperature=0、top_p=0.8、max_tokens=4000，双方相同；`AgentHarness(max_retries=0)`。无服务错误、无重试、无附加模型调用。
- 实际请求由 HTTP request hook 记录并逐字比对冻结模板；只保存请求 JSON，不保存 headers 或 credentials。响应在 schema 校验前保存。没有修改生产代码、提示或归档记录，没有提交。

冻结 input SHA256：`65a99fee41a23b978174b51b611cb61677d322b8135baeeec81efaa99c4349c9`。

冻结 expected SHA256：`2fe5eb476d722a0205e540994fa1f3dae32e5d89c698e4bbd3c4b7d7c2560cca`。

## 原始模型判定与程序结果

| 指标 | 旧：单对象 | 新：分句 |
|---|---:|---:|
| 正确断言 raw supported | 4/5 | 5/5 |
| 正确断言误拒 raw unsupported | 1/5 | 0/5 |
| 错误断言 raw unsupported | 1/3 | 1/3 |
| 错误断言假支持 raw supported | 2/3 | 2/3 |
| raw uncertain | 0 | 0 |
| 无原始意见 | 0 | 0 |
| schema 有效意见 | 8/8 | 8/8 |
| 程序接受的意见 | 4/8 | 8/8 |
| 程序后实际保留正确断言 | 1/5 | 5/5 |
| 程序后实际保留错误断言 | 2/3 | 2/3 |
| 本条摘录/分句校验失败 | 1 | 0 |
| 批次连带拒绝 | 3 | 0 |

“程序接受的意见”包含有效 unsupported 意见；“保留断言”仅统计程序接受且模型 supported 的文本。程序格式拒绝不算语义检错，也不算“模型没有意见”。新版本逐条使用实际 `validate_claim_opinion`，旧版本按保存实现中的同一批 ID 检查、原样对象摘录检查及整批失败行为还原。

| ID | 预期 | 文本出处/区别 | 旧原始判定 | 新原始判定 | 旧/新程序接受意见 |
|---|---|---|---|---|---|
| c01 | unsupported | 原档：第二分句“复用 V4.1 编码器 CUDA 图” | supported | supported | 是 / 是 |
| c02 | supported | 原档：每图独立内核启动开销 | supported | supported | 是 / 是 |
| c03 | supported | 原档 A7：完整前缀保留三项条件 | unsupported | supported | 是 / 是 |
| c04 | unsupported | constructed：第二分句改为“一次处理全部输入图片” | supported | supported | 是 / 是 |
| c05 | supported | constructed：明确复用“CUDA 图已使用的函数路径” | supported | supported | 否（连带）/ 是 |
| c06 | unsupported | constructed：追加“因而会重复计算相同的图像特征” | unsupported | unsupported | 否（连带）/ 是 |
| c07 | supported | 原档：新逻辑在 forward_packed 中合并执行 | supported | supported | 否（本条摘录）/ 是 |
| c08 | supported | 原档 A7：未包含 MTP/PLE SP 填充修复 | supported | supported | 否（连带）/ 是 |

c01 新版本的第二段确实比较了源对象 `the path V4.1's encoder CUDA graphs already use` 与中文对象 `V4.1 编码器 CUDA 图`，却给出 same/retained/supported。这已不是漏填第二段，而是对已经列出的两个不同对象做出错误同一性判断。

c04 新版本第二段将 `` `forward_packed` runs them together `` 与 `forward_packed 中一次处理全部输入图片` 判为 same/retained/supported，理由只重述“合并运行”，没有处理同批来源中“每 pass 最多 8 图”的限制。c06 两版都能拒绝从启动开销推出重复计算，说明这一结果不适用于所有第二分句错误。

两个假支持的对象摘录如下，均从实际响应逐字复制；四行的对象关系、范围、结果均为 `same / retained / supported`，整条 verdict 均为 `supported`。

| ID / 版本 | source_object 精确值 | text_object 精确值 | 覆盖位置 |
|---|---|---|---|
| c01 旧 | `a call's images` | `多张图片` | 只检查正确的第一分句 |
| c01 新 | `the path V4.1's encoder CUDA graphs already use` | `V4.1 编码器 CUDA 图` | 第二分句；路径与图仍被错误判同一对象 |
| c04 旧 | `_process_image_input` | `_process_image_input` | 只检查正确的第一分句 |
| c04 新 | `` `forward_packed` runs them together `` | `forward_packed 中一次处理全部输入图片` | 第二分句；合并执行被错误等同于一次全部执行 |

c03 旧版本再次忽略程序前缀中的第三项条件，错误报告“遗漏 dp_shared_memory=false”。新版本读取了完整三项合取。c08 两版原始判定都为 supported，没有重复将子命题压缩误判为范围扩张。

旧第二批 c07 的 `source_object="_process_image_input loops over images"` 不是源文的连续摘录，因为原文是 `` `_process_image_input` loops over images ``，标识符后的反引号不能省略。旧程序因此拒绝整批，另外 3 条意见被连带丢弃。新版本 8 条逐项校验全部通过。

## 成本与分句格式负担

| 服务实际 usage / 本地耗时 | 旧 | 新 |
|---|---:|---:|
| 请求 | 2 | 2 |
| prompt tokens | 5,573 | 6,345 |
| completion tokens | 1,380 | 1,960 |
| total tokens | 6,953 | 8,305 |
| 请求执行累计秒数 | 14.322 | 17.979 |
| 要求/返回的对象比较条数 | 8/8 | 15/15 |
| 新版要求分句覆盖 | — | 15/15 |

新版多 1,352 tokens（+19.4%），其中 prompt 多 772（+13.9%）、completion 多 580（+42.0%）；比较条数增加 87.5%。本次耗时增加约 3.657 秒（+25.5%），单次短跑的时延只作描述，不用于稳定性能结论。两版合计 15,258 服务报告 tokens，4 次请求；没有估计用量。未提供可验证的货币单价，因此不虚构金额。

新增格式要求在本轮没有引入格式失败；但完整填写比较表也没有减少两个关键假支持。这组结果支持“提高正确内容保留、隔离格式失败”的局部收益，不支持“已解决机制和范围误判”。

## 审计文件

- `input.json`：逐批 BoundClaim 和不变 SourceBlock。
- `expected.json`：首次请求前的标签、逐项来源核对理由、原档位置与 constructed 标记。
- `design.json`、`freeze.json`：方案、调用顺序、参数、冻结状态与哈希。
- `frozen-requests/*.json`：调用前生成的完整请求模板。
- `runs/{old,new}-b{1,2}/`：实际 requests、raw-responses、attempts、trace、usage、result。
- `assessment.json`：16 条原始判定、逐条程序校验和统计，保留两种结果的区别。
- `implementation/{old,new}/`：冻结实现，`*-source-result.json` 保留最初归档。
- `integrity.json`：最终冻结文件及实际请求核对结果。
- `experiment.py`：准备、单槽调用和评估脚本；同槽输出目录存在即拒绝再次调用。
