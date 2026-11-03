# 真实材料独立评阅：claim validation 收尾诊断

评阅对象为 `a7-run1`、`a7-run2`、`transfer-run1`、`transfer-run2`，以及 `json-mode-restore` 对 transfer 第一轮失败批次的重试。逐条对照各运行 `input.json` 的原始来源，并同时阅读 claim 的中文、程序条件前缀和最终稿；没有把 `structural_pass`、`model_supported` 或有引用当作语义正确的证明。

这是独立代理进行的模型辅助评阅，不是人工盲评；没有新增网络请求或模型调用，没有修改生产代码或继续优化规则。人工编辑耗时未测量。检查材料的 SHA-256、逐条原文绑定及离线验证结果见 [offline-audit.json](offline-audit.json)，可用 [verify_saved.py](verify_saved.py) 重跑。

## 结论

本轮真实材料显示：正确中文会因整批 JSON 解析失败而丢失；固定条件前缀能保留中文省略的前提；语义审阅仍会放行含糊或过强的范围表述。第二轮 transfer 的五条保留断言未发现明确机制偷换，但内容更简略，不能据此认定完整报告已达标。A7 两轮仍缺 problem 段及部分交付说明，第二轮恢复了“测试未调用生产组构建函数”的事实。

必须区分三件事：transfer 第一轮初始方法提议的机制歧义在 **grounding** 阶段被改写；四条已经改好或原本正确的断言后来因 **JSON 解析失败** 一起被扣留；JSON mode 重试恢复了这些相同断言的审阅输出。这不能记成 JSON mode 修正了机制含义，也不能记成语义审阅识别了四条错误断言。

## A7：逐条核对

下表的来源行均可在相应运行 `catalog` 中按 source_id 找回，再逐字匹配 `input.json`。离线脚本已检查所有 `claim_reviews.before` 的 source.quote 与原物理行一致。

| Claim | 运行 | 独立结论 | 原文核对与遗漏 |
| --- | --- | --- | --- |
| headline.1 | 两轮 | 主改动陈述有据 | 作者正文第 3 行明确 BF16 PLE/ngram host offload 与 ETP 分片。中文标题省略 opt-in，但默认关闭及启用配置在 scope/method 中保留；不能把标题单独当作默认开启的陈述。 |
| location.1 | 两轮 | 机制方向正确，略去细节 | 作者正文第 5 行是表留在 CANN 注册的主机内存、NPU 经 masked Triton 拉取 selected rows。中文没有写成把整张表搬到设备；省略 DDR、masked/selected，不构成反向机制，但降低说明精度。 |
| method.1 | 两轮 | 支持，不能扩大为测试证明 | 作者正文第 7 行同时描述 ETP 组、跨 TP ranks 分片和 EDP member-ordering tests。中文的两分句有据，未额外宣称该独立分支贡献了实测收益；“通过测试锁定不变性”仍只是作者报告，评审指出的测试覆盖缺口必须一起读。 |
| method.2 | 两轮 | grounding 后配置正确 | 作者正文第 10 行给出 `cpu_offload=true`、`dp_shared_memory=false`。初提议把相邻“Enable offload”作为本行摘录，触发绑定失败；grounding 后以本行参数为锚，两个布尔值未变。 |
| delivery.1 | 两轮 | 写出的事实有据，但交付内容不完整 | HC-SP 评审原文第一行同时列出 MTP/PLE SP padding 和 Ascend MoE reduction fixes 缺失，并报告完整 token 轴问题。中文仅保留前一种修复，遗漏 MoE 归约和形状后果；不能把省略等同于反向陈述，也不能称完整覆盖了交付缺口。 |
| delivery.2 | 两轮 | **完整呈现未扩大条件范围** | 原文要求 `DP>1`、`cpu_offload=true`、`dp_shared_memory=false`。中文正文只有前两项，但 `rendered_text` 的程序前缀完整保留三项；第二轮 reading-draft 又显式译成三项条件。因此不应再次报“缺少 false 前提”。后续置 true、未重新校验亦有据。单独摘取正文则仍不完整。 |
| attribution.1 | 第一轮 | 正确，但漏掉另一项关键评审事实 | 原文明确在已验证 Qwen PLE 配置下 ETP==TP，该分支未执行。中文与前缀保留范围；第一轮没有把“测试独立重建排列、未调用生产函数”写进归因正文。 |
| attribution.1 | 第二轮 | 正确保留新增测试覆盖事实 | 同一评审明确 `reconstruct the permutation independently rather than invoking init_ascend_model_parallel()`，中文“测试独立重建排列，未调用……”正确。条件关系未解析的完整来源上下文在 C1 保留，不应把已有上下文误报成删除。 |
| attribution.2 | 第二轮 | 带上下文时支持 | 中文“因 ETP == TP，该分支从未被实际执行”缺少独立可读的配置范围，但程序前缀/C2 指向已验证的 Qwen PLE configuration。完整呈现没有把它推广到所有 ETP 拓扑。 |

两轮均没有 problem claim，最终稿确实缺少该段。不能为填满字段把“表在主机/NPU 拉取”自行升级成“显存紧张、阻碍部署”。两轮 delivery 正文也没有直接说明“DP 和 PP 未检查”，虽然固定 scope 保留了评审全文。这是正文覆盖不足，不能说事实在全部材料中消失。第二轮恢复测试函数事实是可观察到的增益，但尚未解决这些遗漏。

## Transfer：正确断言的丢失与恢复

第一轮的 `headline.1`、`location.1`、`problem.1`、`method.1` 都有 `claim_reviews.before`，但审阅响应整体出现未转义的字符串引号，四条共同记录为 `withheld / HarnessError`。不能把这个状态统计成四条语义错误被成功拦截。

| Claim | 第一轮及 JSON mode 恢复 | 独立结论 |
| --- | --- | --- |
| headline.1 | “将单次调用中的多张图片打包到共享路径中执行。” | 作者正文第 3 行直接支持；“单次调用中的”指输入归属，没有写所有图片必须在单个 pass 完成，因此不与 cap=8 冲突。 |
| location.1 | “在视觉模型处理多张图片调用的编码与对齐环节。” | 同一行的 ViT 和 aligner 支持这个定位，没有引入 CUDA 图执行机制。 |
| problem.1 | “旧路径对每张图片单独循环，导致每次调用产生多次内核启动开销。” | 作者正文第 87 行明确每图自己的 kernel launches。第二分句描述启动开销，而非重复数值计算，有据。 |
| method.1 | “将一次调用中的多张图片打包到共享路径中，该路径是V4.1编码器CUDA图已使用的路径。” | 两分句均支持。第二分句的对象确实是 **路径**，没有改成 CUDA 图执行；恢复结果逐段保留了该区别。不能把这条正确断言当作“第二分句机制错”检出案例。 |

第一轮 `method.1` 的最初提议是“复用V4.1编码器已有的CUDA图路径，将多张图片合并执行”，且 action `runs them together` 不在所绑定的正文第 3 行。这个提议的“CUDA图路径”容易将共享函数入口与图执行路径混为一谈。grounding 已将它改成上表的“CUDA图已使用的路径”，之后才进入失败的 JSON 批次。实际触发 grounding 的记录是摘录绑定失败，不是语义审阅给出的 mechanism_changed 结论。

第一轮唯一保留的 `method.2` 是：

> 限制每批处理8张图片，防止峰值内存随调用图片数无限增长。

这里有需要编辑纠正的范围问题。原文第 90 行说 **每个 pass 的上限为 8 张**，不是必须正好处理 8 张，也不是服务请求 batch size；“限制每批处理8张”没有清楚区分上限与固定数量、packed pass 与 batch。“无限增长”又把源文的随调用规模增长及有限实测扩大为无界结论。不能进一步指控它明确说了“每请求只许 8 张”或“一次处理全部图片”，因为中文实际没有这样写。该 claim 的两段均被模型判 supported，审阅没有指出这些问题。原始上限和测量限定仍保存在固定 scope 中，但不能因此免除方法句本身的歧义。

## Transfer 第二轮

第二轮保留五条 claim，逐条核对如下；本结论独立于其 `structural_pass=True`。

| Claim | 独立结论 | 剩余内容缺口 |
| --- | --- | --- |
| headline.1 | 打包单次调用的多图至共享路径，有据，未声称单 pass 完成。 | 标题未点明 DeepSeek V4/V4.1，需要上下文才能识别对象。 |
| location.1 | 定位视觉编码器环节可由 ViT/aligner 原文支持。 | 比第一轮省略“对齐”，属于粗略概括。 |
| problem.1 | 多图逐图运行编码器有据，没有“重复计算/资源浪费”追加结论。 | 省略已有的每图 kernel-launch 开销解释，问题与优化动机之间的联系变弱。 |
| method.1 | grounding 后共享路径陈述有据，未偷换 CUDA 图机制。 | 与 headline 重复；没有明确 `forward_packed`，也没有保留其与既有 CUDA 图调用入口的关系。 |
| method.2 | “仅对包含两张及以上图片的FlashAttention启用打包”准确保留原文第 89 行范围。 | 没有把 cap=8 写成独立中文方法说明。上限仍在固定 scope 的完整英文中，不能说整份输出丢失了它。 |

第二轮没有复现第一轮 cap 句的过强表述，但也没有验证模型把它正确改写为“每次 packed pass 至多 8 张”；它选择了另一条方法内容。这是取舍变化，不是该错误已经修好的证据。阅读稿大量重复来源上下文，且固定 scope、validation 仍含较长英文，尚不能替代整篇日报的可读性与编辑负担验收。

## JSON 恢复的严格边界

离线复核已执行：

1. `json-mode-restore/input.json` 与 transfer 第一轮失败的 claim_review attempt 对象完全一致。
2. 实际请求的 system message 可由同一 prompt、隔离提示和 schema 精确重建；user message 可由同一 payload 精确重建。模型、review temperature=0、top_p、响应上限相同，启用 `response_format={"type":"json_object"}`。
3. 四条恢复意见均从原运行 `claim_reviews.before` 按 claim_id 匹配；中文、完整 rendered_text、source_id 映射与 source.quote 均未变。对每条实际执行 `ClaimOpinion.model_validate` 和 `validate_claim_opinion`，四条全部通过。
4. 旧批次响应确实不能 `json.loads`，新响应可解析且等于保存的 result；没有改写旧归档。

因此，**请求变化只针对输出格式，待审 claim 的语义没有被改写**。但新结果是再次模型生成的意见，不能叫旧响应的纯字节级修复：reason 文本、location 的 source_object/text_object 等也有变化。两次可读意见均支持原来的四条正确断言；新结果不证明审阅器已具备发现所有第二分句机制错误的能力。离线验证只证明绑定、片段覆盖和输出内部一致性，不证明模型判断本身正确。

所有运行仍应按待语义评阅材料处理。人工修改分钟数、跨日报成功率及最终整篇质量均未测量；本诊断不继续新增规则或开展模型试跑。
