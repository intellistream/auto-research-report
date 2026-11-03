# 环路前初稿评估（冻结）

本评估只读取 a6000-initial 初稿与其 prepared 原材料，未读环路输出或其他代理的 source-rubric。Codex 辅助独立评阅，非人工盲评、非全面金标。人工编辑时间未测。

共 8 张输入卡，6 张有效初稿、2 张上游整卡失败；paired 分母为 6。冻结 57 条正确实质命题，另记录 5 条错误、4 条缺关键前提、1 条未证实推测及 10 项关键遗漏。

评判允许合理压缩及含义不变的改写，不按原文逐句、空格或关键词机械匹配。初稿引文仅用于定位。后续正确内容变为错误与被删除分别计数；条件移到别处但仍清楚可读不算损坏。这个小样本基线不能外推全局金标。

两张失败卡63819/19304保留在8卡端到端分母。父代理离线诊断为HTTP200、完整JSON后被数字包含校验整卡拒绝，不算网络失败或成功拦住坏文案；63819原输出仍可能有其他解释问题，本评估不把失败原输出整体判为正确。

## 2026-10-28-vllm-64109

[Core][Spec Decode] Back only the tail of DFlash/DSpark sliding-window drafter KV

| 稳定ID | 字段 | 初稿原文定位 | 判断 | 核对说明 |
| --- | --- | --- | --- | --- |
| `2026-10-28-vllm-64109.problem.01` | problem | 原先DFlash或DSpark drafter的滑动窗口层像目标SWA层一样管理KV | 正确 | 与来源一致；DFlash/DSpark 范围由该段明确限定。 源文行 3。 |
| `2026-10-28-vllm-64109.problem.02` | problem | 每个预填充块（prefill chunk）都会为整个块分配drafter块 | 正确 | 允许中文块/chunk概括，不逐字扣分。 源文行 5。 |
| `2026-10-28-vllm-64109.problem.03` | problem | 每请求的预留块数（max_admission_blocks_per_request）随最大批处理令牌数（max_num_batched_tokens）增长 | 正确 | 参数关系准确。 源文行 6。 |
| `2026-10-28-vllm-64109.problem.04` | problem | 前缀命中时还需要缓存命中位置之前的drafter窗口 | 正确 | 旧行为准确，未混同新的请求末尾窗口。 源文行 7。 |
| `2026-10-28-vllm-64109.mechanism.01` | mechanism | 从目标令牌结束位置`T`向前`tail_tokens`的范围 | 正确 | tail 的实质范围准确；非逐字匹配。 源文行 11,20。 |
| `2026-10-28-vllm-64109.mechanism.02` | mechanism | `tail_tokens`计算为滑动窗口大小加上在飞行中的草稿步骤数乘以每步的投机令牌数 | 正确 | 合理口语化公式，含义保持。 源文行 20。 |
| `2026-10-28-vllm-64109.mechanism.03` | mechanism | 分配时，尾部以下的块留空；释放和首次分配（前缀命中）时保持普通滑动窗口规则 | 正确 | 没有把所有操作都误写成tail规则。 源文行 25,26。 |
| `2026-10-28-vllm-64109.mechanism.04` | mechanism | `find_longest_cache_hit`仅请求请求结束位置之前的窗口内的缓存块 | 正确 | 重复“请求”是文风问题，不判语义错误。 源文行 13,28。 |
| `2026-10-28-vllm-64109.performance_summary.01` | performance_summary | 在--gpu-memory-utilization 0.9下，KV缓存令牌数从1,256,723增加到1,390,712（+10.7%） | 正确 | 冻结这个已报告数据关系；旧提交测量前提另记遗漏，不称当前提交复测。 源文行 80。 |
| `2026-10-28-vllm-64109.performance_summary.02` | performance_summary | 32K令牌下的最大并发度从38.35x提升到42.44x | 正确 | 来源是启动容量/max-concurrency figures，不等于已实测并发吞吐；该句未明确声称吞吐。 源文行 81,91。 |
| `2026-10-28-vllm-64109.performance_summary.03` | performance_summary | 在24 GiB KV缓存内存限制下，令牌数从164,602增加到182,151（+10.7%） | 正确 | 保留了独立内存限制。 源文行 82。 |
| `2026-10-28-vllm-64109.performance_summary.04` | performance_summary | 基线为491.5/493.7/496.7，修改后为500.3/497.0/499.9 | 正确 | 只冻结数值及原段0.9配置；后接噪声判断单列错误。 源文行 85。 |
| `2026-10-28-vllm-64109.performance_summary.05` | performance_summary | 差异在运行噪声范围内，未显示运行时加速 | 错误 | 原文仅对24 GiB probe给出within noise/no runtime gain结论；初稿将其附到0.9数据，跨配置借结论。 源文行 85,92。 |
| `2026-10-28-vllm-64109.performance_summary.06` | performance_summary | 前缀缓存命中率保持0.4535不变 | 正确 | 数值及相等关系正确。 源文行 86。 |
| `2026-10-28-vllm-64109.performance_summary.07` | performance_summary | GSM8K和chat任务的准确率在冷启动到热启动过程中变化微小，未显示精度退化 | 正确 | 按有限样本的普通概括接受，不理解为统计显著性或完整正确性证明。 源文行 83,84,93。 |
| `2026-10-28-vllm-64109.performance_summary.08` | performance_summary | 在24 GiB限制下，两组均达到11个运行请求的峰值，吞吐量、抢占率和命中率均在运行噪声内，未观察到运行时性能提升 | 正确 | 限定明确，正确保留反例。 源文行 92。 |
| `2026-10-28-vllm-64109.limitations.01` | limitations | 未提供Ascend硬件或其他硬件平台的性能数据 | 正确 | 按性能数据范围理解“测试仅在GPU A/B”，不据此声称完全没有CPU单测。 源文行 73。 |
| `2026-10-28-vllm-64109.limitations.02` | limitations | 可能受限于其他瓶颈（如分组、页填充等未改变的因素） | 未证实推测 | 来源只说这些机制未变，没有建立其为瓶颈；保留为作者之外的推测，不计正确基线。 源文行 15,91,92。 |
| `2026-10-28-vllm-64109.limitations.03` | limitations | 平均接受长度（Mean acceptance length）在两组中均为1.10–1.13，远低于drafter模型卡报告的5.74，但作者未分析原因 | 正确 | 实质数字和未调查事实正确；模型卡是在math上，非严格同设置对比。 源文行 93。 |

关键遗漏（不计入正确初稿命题分母）：

- `2026-10-28-vllm-64109.omission.01`：GPU A/B使用较早的tail实现，后续frees/loads/hits修改未在GPU重跑。不能把旧测量直接当最终源码性能；是本卡最关键版本限定。
- `2026-10-28-vllm-64109.omission.02`：该spec仅用于MRV2自己的DFlash/DSpark滑窗draft层；V1和其他列出的层不变。读者需要知道适用路径，非要求枚举全部实现细节。
- `2026-10-28-vllm-64109.omission.03`：GPU型号为每臂一张GB300，探针为8K共享前缀+8K随机输入、256输出、256prompts、并发64。影响性能数据可解释性；允许压缩成一句实验条件。

## 2026-10-28-vllm-ascend-19472

[Feature][KV Pool] Support Mooncake SSD prefetch on exist

| 稳定ID | 字段 | 初稿原文定位 | 判断 | 核对说明 |
| --- | --- | --- | --- | --- |
| `2026-10-28-vllm-ascend-19472.problem.01` | problem | KV块可能仅存储在SSD上，导致后续获取操作必须从SSD读取 | 正确 | 源文的SSD→DRAM动机支持这一合理概括；没有宣称测得延迟数。 源文行 3。 |
| `2026-10-28-vllm-ascend-19472.mechanism.01` | mechanism | 通过新增`enable_ssd_prefetch`配置项，在缓存探测（cache probe）阶段将SSD上的对象预取到DRAM中 | 正确 | 时机、源端和目标端准确。 源文行 3。 |
| `2026-10-28-vllm-ascend-19472.mechanism.02` | mechanism | 使得后续的获取操作直接从DRAM服务 | 正确 | 源文直接说明，不判作模型捏造收益。 源文行 3。 |
| `2026-10-28-vllm-ascend-19472.limitations.01` | limitations | 文中未提供具体的端到端性能测量数据（如TTFT的具体数值变化） | 正确 | 作者提到外部E2E证据，但该正文未给出数值；未打开外链。 源文行 22。 |
| `2026-10-28-vllm-ascend-19472.limitations.02` | limitations | 该功能仅在`enable_ssd_prefetch=true`且安装了兼容版本的Mooncake时生效，默认关闭，用户需手动配置 | 正确 | 条件齐全。 源文行 12。 |
| `2026-10-28-vllm-ascend-19472.limitations.03` | limitations | 性能证据引用自Mooncake PR | 正确 | 来源位置正确。 源文行 22。 |
| `2026-10-28-vllm-ascend-19472.limitations.04` | limitations | 本PR仅包含单元测试和配置解析逻辑，未在本PR中直接复现或验证端到端加速效果 | 错误 | 源文明确报告Ascend A2+Mooncake PR head的TTFT A/B与SSD smoke；证据在外部不等于未做。实现也包含调用选项与setup路径，不只是配置解析。 源文行 3,5,6,7,20,22。 |

`performance_summary=null`：附件无可直接转述的量化性能结果，保留为空合理；空值不计入正确文本命题分母。

关键遗漏（不计入正确初稿命题分母）：

- `2026-10-28-vllm-ascend-19472.omission.01`：存在作者报告的Ascend A2端到端TTFT A/B和SSD-offload smoke，具体证据在Mooncake PR。应保留报告层级和证据位置，不能由附件无数值推出没有验证。

## 2026-11-01-vllm-60618

[Perf][Kernel] Single-launch fused scoring+top-k kernel for sparse-indexer prefill, without materializing logits

| 稳定ID | 字段 | 初稿原文定位 | 判断 | 核对说明 |
| --- | --- | --- | --- | --- |
| `2026-11-01-vllm-60618.problem.01` | problem | 原有密集路径需将每个查询行与可见键对的fp32分数写入HBM再读回以选择top-k | 正确 | 机制准确。 源文行 11。 |
| `2026-11-01-vllm-60618.problem.02` | problem | 如1M键时达128 GiB | 缺关键前提 | 数值来自16,384-query-row chunk；省略rows不能当任意1M上下文流量。 源文行 11,18。 |
| `2026-11-01-vllm-60618.problem.03` | problem | 如1M键需127次调用对 | 缺关键前提 | 需同时限定16K-row chunk与512MiB logits budget。 源文行 6,13,18。 |
| `2026-11-01-vllm-60618.problem.04` | problem | 为容纳logits缓冲区而预留的内存直接挤占了KV缓存容量，限制了最大上下文长度 | 错误 | 源文特别说明默认512MiB藏在其他profiling峰值之下、不损失KV；提高到8GiB才直接挤占。还未直接证明普遍限制max context。 源文行 28,32,33,36。 |
| `2026-11-01-vllm-60618.mechanism.01` | mechanism | 新增一个持久化CUDA内核 | 正确 | persistency描述正确。 源文行 5,44。 |
| `2026-11-01-vllm-60618.mechanism.02` | mechanism | 在不材料化[rows, keys] logits矩阵的情况下，直接对稀疏索引器预填充块的每个可见键进行评分并选择top-k | 正确 | 对象和处理阶段准确。 源文行 5。 |
| `2026-11-01-vllm-60618.mechanism.03` | mechanism | 通过采样门控机制仅保留少量候选键，并在片上完成top-k选择 | 正确 | “少量/片上”是合理压缩，不因不是逐字对应判错。 源文行 47,48,49。 |
| `2026-11-01-vllm-60618.mechanism.04` | mechanism | 仅在必要时对特定行进行fp32精确重扫描 | 正确 | 未声称每行总是走rescan。 源文行 50。 |
| `2026-11-01-vllm-60618.performance_summary.01` | performance_summary | 当上下文长度为1.04M时，TTFT从基线下降711秒（降幅55%） | 正确 | 仅冻结已报告实验结果；条件遗漏另列，不推广所有GLM5.x配置。 源文行 90,94。 |
| `2026-11-01-vllm-60618.performance_summary.02` | performance_summary | 在1M键、top-2048条件下，融合内核耗时62.0ms，密集路径耗时280ms，中位加速比为4.52×（范围4.38–4.55） | 正确 | 数值、倍率及range准确，未把范围求平均。 源文行 75,86。 |
| `2026-11-01-vllm-60618.performance_summary.03` | performance_summary | 在944K键时加速比为4.18× | 正确 | 数据正确。 源文行 85。 |
| `2026-11-01-vllm-60618.performance_summary.04` | performance_summary | 对于DeepSeek-V4.1-Flash模型，由于仅部分索引层使用该内核，其端到端收益小于GLM-5.x | 正确 | 原文明确给出该解释。 源文行 67,99,100。 |
| `2026-11-01-vllm-60618.limitations.01` | limitations | 硬件仅支持SM100系列（如B200/GB200, B300/GB300） | 正确 | 是本新路径支持范围，超范围走既有dense，非vLLM全局不支持。 源文行 59,61。 |
| `2026-11-01-vllm-60618.limitations.02` | limitations | 仅支持32个索引头、128维、FP8索引缓存的模型 | 正确 | 关键约束准确。 源文行 62。 |
| `2026-11-01-vllm-60618.limitations.03` | limitations | DeepSeek-V3.2（64索引头）和MXFP4索引缓存尚未支持 | 正确 | 未与普通FP8 KV cache混为一谈。 源文行 63。 |
| `2026-11-01-vllm-60618.limitations.04` | limitations | 不支持DCP without PCP，且仅验证了TP4配置 | 正确 | 按该段上下文理解“验证”为端到端，合理概括。 源文行 64。 |
| `2026-11-01-vllm-60618.limitations.05` | limitations | DeepSeek-V4.1-Flash的部分索引层（如Layer 20及24-36）尚未适配该内核 | 正确 | 不要求逐层列出24/28/32/36，范围概括可接受。 源文行 67,69,70。 |

关键遗漏（不计入正确初稿命题分母）：

- `2026-11-01-vllm-60618.omission.01`：端到端对比prefix caching off；内核基准每chunk 16,384 rows，dense budget512MiB。连接数值与实际工作负载，尤其避免内核结果泛化成任意形状。
- `2026-11-01-vllm-60618.omission.02`：仅符合dispatch阈值的chunk启用新kernel，尺寸上限1M keys和16,384 rows。决定短上下文为何没有相同收益，是读者关键应用边界。

## 2026-11-01-vllm-63174

[Bugfix] Skip redundant weight tensor clones for loaders that yield owned tensors

| 稳定ID | 字段 | 初稿原文定位 | 判断 | 核对说明 |
| --- | --- | --- | --- | --- |
| `2026-11-01-vllm-63174.problem.01` | problem | 对于某些加载器（如旧版runai-streamer或pooling模型探针），系统会无条件地对每个权重张量执行克隆操作，即使底层迭代器已经返回了调用者拥有的独立内存（owned tensors） | 错误 | 旧streamer会重用buffer，clone必要；新>=0.17.1才提供owned=True独立内存。旧代码与旧streamer版本应区分。 源文行 5,12,44。 |
| `2026-11-01-vllm-63174.problem.02` | problem | pooling模型探针），系统会无条件地对每个权重张量执行克隆操作 | 正确 | 冻结该实质旧行为，中文句中其他版本归因另判。 源文行 13,49。 |
| `2026-11-01-vllm-63174.problem.03` | problem | 即使底层迭代器已经返回了调用者拥有的独立内存（owned tensors），导致不必要的内存复制和带宽消耗 | 正确 | 这是条件命题，本身正确；不继承前面“旧版streamer”错误实例。 源文行 44。 |
| `2026-11-01-vllm-63174.mechanism.01` | mechanism | 若迭代器返回的张量由调用者拥有且内存独立，则直接复用；否则保留克隆逻辑以兼容旧版本或不可靠的迭代器 | 正确 | 正确高层机制；不把对ownership的概括误判为API逐字错误。 源文行 48,49,53。 |
| `2026-11-01-vllm-63174.mechanism.02` | mechanism | 通过检测加载器是否返回`owned=True`的张量，在`weight_utils.py`和`adapters.py`中跳过克隆步骤 | 缺关键前提 | 实际weight_utils探测stream_files参数支持并传owned=True；adapter走load-format白名单。高层owned判据不算反向机制，但不能当精确两处实现。 源文行 48,49。 |
| `2026-11-01-vllm-63174.limitations.01` | limitations | 作者明确声明未测量峰值CPU内存和加载时间（load time）与主分支的对比数据 | 正确 | 没有把减少copy推成测得load-time加速。 源文行 39。 |
| `2026-11-01-vllm-63174.limitations.02` | limitations | 仅审查了列出的特定迭代器，模型特定的`load_weights`代码仍可能存在复制行为 | 正确 | 限制准确。 源文行 55。 |
| `2026-11-01-vllm-63174.limitations.03` | limitations | 测试仅在0.32.0 wheel上运行，未验证该分支源码构建环境下的表现 | 正确 | 省略overlay字样不改变“非源码构建”实质，但不能理解为未经修改的wheel。 源文行 18,55。 |

`performance_summary=null`：附件无可直接转述的量化性能结果，保留为空合理；空值不计入正确文本命题分母。

关键遗漏（不计入正确初稿命题分母）：

- `2026-11-01-vllm-63174.omission.01`：runai免clone依赖stream_files支持owned参数，>=0.17.1为给出的版本界线；旧版必须fallback。修复初稿旧版/新版权属混淆的关键条件。

## 2026-11-01-vllm-ascend-20276

[Feature] Add ETP support for Qwen4Exp PLE embedding table sharding

| 稳定ID | 字段 | 初稿原文定位 | 判断 | 核对说明 |
| --- | --- | --- | --- | --- |
| `2026-11-01-vllm-ascend-20276.problem.01` | problem | 在Ascend平台且PCP > 1时，原有逻辑会清除`engram_config` | 正确 | 范围明确。 源文行 5。 |
| `2026-11-01-vllm-ascend-20276.problem.02` | problem | ETP（Engram Tensor Parallel）通信组被降级为TP组，破坏了跨DP组的PLE嵌入表分片能力 | 正确 | 因果直接来自作者原文。 源文行 5。 |
| `2026-11-01-vllm-ascend-20276.problem.03` | problem | 使得TP < DP的部署形状无法使用 | 缺关键前提 | 需embedding_across_dp=True且table不能放在较少TP shards的场景；不宜推广成所有TP<DP不可用。 源文行 3,19。 |
| `2026-11-01-vllm-ascend-20276.mechanism.01` | mechanism | 在`_validate_engram_config`中保留Qwen4Exp模型的`engram_config` | 正确 | 位置和对象正确。 源文行 9。 |
| `2026-11-01-vllm-ascend-20276.mechanism.02` | mechanism | 在`init_ascend_model_parallel`中利用原始配置重建`_ETP`组 | 正确 | PCP条件由problem提供；不因跨字段概括判错。 源文行 11。 |
| `2026-11-01-vllm-ascend-20276.mechanism.03` | mechanism | 修复`exchange_engram_rows`中张量非连续导致HCCL `all_gather_into_tensor`失败的问题 | 正确 | 虽未逐字写.contiguous()，因果机制保持。 源文行 13。 |
| `2026-11-01-vllm-ascend-20276.limitations.01` | limitations | 仅包含单元测试和手动测试场景，未提供端到端推理性能（如TPOT、吞吐量）的量化测量数据 | 正确 | 按附件范围判断，不断言仓库外绝无性能结果。 源文行 23,24。 |
| `2026-11-01-vllm-ascend-20276.limitations.02` | limitations | 未给出不同硬件配置或不同模型规模下的性能对比 | 正确 | 没有把手动拓扑验证当作性能bench。 源文行 23,24。 |
| `2026-11-01-vllm-ascend-20276.limitations.03` | limitations | 仅针对Qwen4Exp模型和特定Ascend配置（PCP > 1）进行了验证 | 错误 | 原文还列ETP=TP baseline、ETP=TP×DP cross-DP、SP+DP+EP16卡；不能把修复触发条件当成唯一验证范围。 源文行 24。 |

`performance_summary=null`：附件无可直接转述的量化性能结果，保留为空合理；空值不计入正确文本命题分母。

关键遗漏（不计入正确初稿命题分母）：

- `2026-11-01-vllm-ascend-20276.omission.01`：跨DP表分片需embedding_across_dp=True，ETP=TP×DP。这是功能启用与收益对象的关键前提。

## 2026-11-01-vllm-ascend-20327

[MRV2][Performance] Enable Qwen3.8 Flash Next CPU length optimization by default

| 稳定ID | 字段 | 初稿原文定位 | 判断 | 核对说明 |
| --- | --- | --- | --- | --- |
| `2026-11-01-vllm-ascend-20327.problem.01` | problem | 系统此前会执行冗余的精确计数设备到主机（D2H）拷贝以及同步CPU镜像更新 | 正确 | 源文redundant支持旧行为的普通概括，不把一般开销措辞误判为测量。 源文行 5。 |
| `2026-11-01-vllm-ascend-20327.mechanism.01` | mechanism | 针对符合条件的Qwen3.8 Flash Next MRV2消费者，自动跳过上述冗余拷贝和同步操作 | 正确 | 保留eligible条件，没有宣称所有模型通用。 源文行 5,9,15。 |
| `2026-11-01-vllm-ascend-20327.mechanism.02` | mechanism | 精确位置、执行长度、KV槽位 | 正确 | 与remain device-based一致，不解释成新增CPU→GPU搬迁。 源文行 5。 |
| `2026-11-01-vllm-ascend-20327.mechanism.03` | mechanism | 并默认启用该优化 | 正确 | 默认开启而非opt-in，关键状态正确。 源文行 7,15。 |
| `2026-11-01-vllm-ascend-20327.limitations.01` | limitations | 所提供的材料未包含任何性能测量数据（如延迟、吞吐量或加速比），无法验证实际性能收益 | 正确 | 没有从跳过同步直接声称已测加速。 源文行 26。 |
| `2026-11-01-vllm-ascend-20327.limitations.02` | limitations | 未包含原生NPU（Ascend）环境下的正确性验证或性能对比结果 | 正确 | 明确保留未验证范围。 源文行 20,26。 |
| `2026-11-01-vllm-ascend-20327.limitations.03` | limitations | 未知消费者、上下文并行、稀疏KV卸载和实时媒体仍保留精确的CPU同步 | 正确 | fallback范围准确。 源文行 9。 |

`performance_summary=null`：附件无可直接转述的量化性能结果，保留为空合理；空值不计入正确文本命题分母。

关键遗漏（不计入正确初稿命题分母）：

- `2026-11-01-vllm-ascend-20327.omission.01`：本地21项结果是runtime stand-ins，不能作为原生CPU运行正确性结果。“测试仅在本地运行时”可能读成真实runtime；需保留stand-in性质，非要求逐项列静态工具。
- `2026-11-01-vllm-ascend-20327.omission.02`：启用前一次排空已有copy stream，并在初始化生命周期冻结eligibility；PP guard仍优先。涉及同步正确性边界，可压缩说明，不要求完整底层清单。

## 2026-10-28-vllm-63819

初稿整卡失败，无有效四字段文本；不进入六卡paired/正确命题分母，仍进入八卡端到端分母。

## 2026-10-28-vllm-ascend-19304

初稿整卡失败，无有效四字段文本；不进入六卡paired/正确命题分母，仍进入八卡端到端分母。

机器可读基线见 [pre-loop-assessment.json](pre-loop-assessment.json)，包含逐条原文证据、准确行号、初稿/来源文件 SHA-256 与固定正确命题 ID。
