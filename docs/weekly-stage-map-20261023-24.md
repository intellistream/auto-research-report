# 10 月 23–24 日条目与推理流程逐项映射

2026-10-27 · 初步分类，供人工审核。

覆盖两份参考日报的 72 条代码进展、6 篇论文和 1 篇博客，共 79 项。日期表示所在参考日报，并不证明该原始事件已经通过日期核验。本表不是完整周报，也不以条目数量推断整个生态的优化比例。

代码分类依据参考日报中的问题与方法，本轮未逐项复核代码调用位置；标有“待确认”的覆盖范围尤其需要补证。论文和博客已对照原文，流程归类属于本报告的分析判断，仍待课题组审核。每项只计一个主落点，次落点不重复计数。

分类规则见 [周报设计](weekly-report-design.md)，改写示例见 [编辑审阅](editorial-review-20261023-24.md)。

## 主落点计数

| 主落点 | 代码 | 论文/博客 | 合计 |
| --- | ---: | ---: | ---: |
| S1 接入与输入准备 | 9 | 0 | 9 |
| S2 调度与每步准备 | 9 | 0 | 9 |
| S3 预填充 | 4 | 0 | 4 |
| S4 P/D 节点交接 | 2 | 0 | 2 |
| S5 解码生成 | 18 | 2 | 20 |
| S6 输出返回 | 1 | 0 | 1 |
| S7 跨阶段缓存与运行时 | 20 | 4 | 24 |
| S8 启动准备 | 7 | 0 | 7 |
| S9 运行维护中的权重更新 | 2 | 0 | 2 |
| S10 离线开发工具 | 0 | 1 | 1 |
| 合计 | 72 | 7 | 79 |

## S1 接入与输入准备

| 样例日期与来源 | 工作 | 次落点与边界 | 机制及定位依据 |
| --- | --- | --- | --- |
| 10-23 [vLLM #63361](https://github.com/vllm-project/vllm/pull/63361) | 复用会话输入以减少前端重复处理 | 多轮请求前端 | 复用已有 token 与哈希，减少重复整理 |
| 10-23 [vLLM #63161](https://github.com/vllm-project/vllm/pull/63161) | 缓存解析规则以避免重复构建 | 模型输入解析 | 复用解析规则，省去每请求重复创建 |
| 10-23 [vLLM #63210](https://github.com/vllm-project/vllm/pull/63210) | 减少长输入逐元素转换开销 | 长输入进入数组的准备 | 批量转换：减少逐元素 Python 处理 |
| 10-23 [vLLM #63212](https://github.com/vllm-project/vllm/pull/63212) | 仅准备缓存未覆盖的新输入 | S3；命中前缀后的输入准备 | 只准备未命中内容；不是省略必要历史 |
| 10-24 [Ascend #16298](https://github.com/vllm-project/vllm-ascend/pull/16298) | 为 Agent 工作负载增加分段 tokenizer 缓存 | 多轮 Agent 文本准备 | 分段复用分词结果；当天活动非首次测量 |
| 10-24 [Ascend #19698](https://github.com/vllm-project/vllm-ascend/pull/19698) | 用 EVS 视频裁剪减少多模态输入 | 多模态输入；影响后续 S3/S5 | 减少输入：裁剪视觉 token，需质量验证 |
| 10-24 [Ascend #19708](https://github.com/vllm-project/vllm-ascend/pull/19708) | 让多轮请求优先回到同一个预填充节点 | 节点路由；S3 为主要受益环节 | 会话亲和：请求优先回到有前缀缓存的节点 |
| 10-24 [vLLM #63443](https://github.com/vllm-project/vllm/pull/63443) | 离线向量化不再等待全部提示预处理完成 | 离线向量化分支，不经过逐 token 解码 | 流水处理：输入准备与 GPU 计算重叠 |
| 10-24 [vLLM #63454](https://github.com/vllm-project/vllm/pull/63454) | 直接在 int32 token 缓冲区上计算前缀哈希 | 前缀哈希；可能缓解解码等待 | 改变数据表示：连续 int32 缓冲直接哈希 |

## S2 调度与每步准备

| 样例日期与来源 | 工作 | 次落点与边界 | 机制及定位依据 |
| --- | --- | --- | --- |
| 10-23 [Ascend #19007](https://github.com/vllm-project/vllm-ascend/pull/19007) | 复用同一步执行中的分工与索引信息 | 服务模型每步执行 | 复用准备结果：分工与缓存写入元数据只生成一次 |
| 10-23 [Ascend #19588](https://github.com/vllm-project/vllm-ascend/pull/19588) | 合并三份小型索引的传输 | S3、S5 的执行前准备 | 合并小任务：三份索引合并上传 |
| 10-23 [vLLM #63196](https://github.com/vllm-project/vllm/pull/63196) | 每步仅计算一次草稿行索引 | S5 验证使用；关联 #63193 | 复用本轮行索引，减少重复构造 |
| 10-23 [vLLM #63211](https://github.com/vllm-project/vllm/pull/63211) | 批量上传批次索引 | 模型每步准备 | 合并索引写入与上传 |
| 10-24 [Ascend #19692](https://github.com/vllm-project/vllm-ascend/pull/19692) | 按单请求最坏驻留量扩大多模态编码缓存 | 多模态编码缓存容量策略 | 可用性修复：单请求多项同时驻留，避免调度卡住 |
| 10-24 [vLLM #62850](https://github.com/vllm-project/vllm/pull/62850) | 让多模态编码缓存释放从平方级扫描变为线性处理 | 多模态缓存清理；占用调度主线程 | 引用计数替代重复扫描 |
| 10-24 [vLLM #63438](https://github.com/vllm-project/vllm/pull/63438) | 用 int32 数组传递新请求的 KV 块编号 | 接纳新请求的块表传递；测于 P/D 解码端 | 批量 int32 数据，减少序列化与张量构造 |
| 10-24 [vLLM #62314](https://github.com/vllm-project/vllm/pull/62314) | 跨调度重试记住仍在等待的前缀缓存命中 | 调度重试 | 记住待调度前缀命中，减少重复查询 |
| 10-24 [vLLM #63444](https://github.com/vllm-project/vllm/pull/63444) | 批量清零新请求的草稿 token | S5 使用的草稿槽位初始化 | 批量清零：减少小启动；未测得吞吐改善 |

## S3 预填充

| 样例日期与来源 | 工作 | 次落点与边界 | 机制及定位依据 |
| --- | --- | --- | --- |
| 10-23 [vLLM #55876](https://github.com/vllm-project/vllm/pull/55876) | 通过前缀共享减少状态复制 | 前缀命中后的状态处理 | 直接复用共享前缀状态，减少先复制再处理 |
| 10-23 [vLLM #62384](https://github.com/vllm-project/vllm/pull/62384) | 裁剪多卡长输入的后续计算范围 | 长输入、多卡 | 减少计算：裁剪后续窗口层不需要的部分 |
| 10-24 [Ascend #19714](https://github.com/vllm-project/vllm-ascend/pull/19714) | 把稀疏混合缓存的前缀复用细化到物理页内部 | 前缀命中恢复；稀疏混合缓存 | 细化复用粒度：少重算物理页内有效内容 |
| 10-24 [vLLM #63441](https://github.com/vllm-project/vllm/pull/63441) | 按一次分配合并 KV 删除事件 | 外部 KV 命中后的分配/淘汰；关联 S2 | 合并小事件：一次分配批量发删除通知 |

## S4 P/D 节点交接

| 样例日期与来源 | 工作 | 次落点与边界 | 机制及定位依据 |
| --- | --- | --- | --- |
| 10-23 [vLLM #63142](https://github.com/vllm-project/vllm/pull/63142) | 合并连续缓存块以减少传输准备开销 | 传输准备 | 合并连续范围：减少描述符，不代表减少有效载荷 |
| 10-24 [vLLM #63425](https://github.com/vllm-project/vllm/pull/63425) | 在多轮 P D 服务中直接复用解码端 KV | 跨轮 D→P 取回；S3 主要受益 | 复用解码端 KV，减少重算；不同于常规 P→D 交接 |

## S5 解码生成

| 样例日期与来源 | 工作 | 次落点与边界 | 机制及定位依据 |
| --- | --- | --- | --- |
| 10-23 [Ascend #14409](https://github.com/vllm-project/vllm-ascend/pull/14409) | 动态调整草稿的实际生成数量 | 草稿生成与预算控制 | 避免无效工作：动态改变实际草稿数量 |
| 10-23 [Ascend #19550](https://github.com/vllm-project/vllm-ascend/pull/19550) | 合并三次草稿上下文投影 | 草稿模型 | 合并小计算：跨草稿层批量投影 |
| 10-23 [Ascend #19560](https://github.com/vllm-project/vllm-ascend/pull/19560) | 跨草稿层复用位置编码查询 | 草稿模型 | 减少重复查表：草稿层共享位置编码结果 |
| 10-23 [vLLM #61855](https://github.com/vllm-project/vllm/pull/61855) | 融合状态更新并评估整体生成效率 | 多 token 验证状态更新 | 融合小算子：AMD 验证路径减少中间操作 |
| 10-23 [vLLM #62784](https://github.com/vllm-project/vllm/pull/62784) | 跳过后续不会使用的草稿生成 | S2；条件涉及输入未完成、请求结束等 | 避免无效草稿：改变生成资格判断 |
| 10-23 [vLLM #63245](https://github.com/vllm-project/vllm/pull/63245) | 缩小草稿上下文并保留主模型完整历史 | 草稿注意力；主模型保留完整历史 | 减少草稿访问范围；不等同于释放全部历史缓存 |
| 10-23 [vLLM #63219](https://github.com/vllm-project/vllm/pull/63219) | 按请求保存草稿以修复覆盖引起的性能退化 | S2；流水线与异步结构化输出 | 正确性/退化修复：草稿按请求存储，避免覆盖 |
| 10-23 [vLLM #63193](https://github.com/vllm-project/vllm/pull/63193) | 直接使用批次中的连续数据区段 | 验证/正常行的状态更新；混合批次 | 直接切片：连续行不再重新收集复制 |
| 10-23 [vLLM #63355](https://github.com/vllm-project/vllm/pull/63355) | 在确定验证数量时再等待草稿置信度 | 草稿置信度与主模型验证衔接 | 延迟同步：等真正需要结果时再等待 |
| 10-24 [Ascend #19716](https://github.com/vllm-project/vllm-ascend/pull/19716) | 把 Engram WKV 投影与专家分发重叠执行 | 解码层；限定并行与图配置 | 计算重叠：提前运行 Engram 投影 |
| 10-24 [Ascend #19682](https://github.com/vllm-project/vllm-ascend/pull/19682) | 为 DSpine 推测解码增加 Ascend 支持 | 草稿生成与验证；MRV1 | 功能支持：接入 DSpine，保留回退与截断结果 |
| 10-24 [Ascend #19537](https://github.com/vllm-project/vllm-ascend/pull/19537) | 在 A5 上为 MiniMax-M3 草稿模型接入 FlashAttention | A5、MiniMax-M3 草稿注意力 | 高效内核适配：FlashAttention 路径 |
| 10-24 [Ascend #19685](https://github.com/vllm-project/vllm-ascend/pull/19685) | 融合 DCP FlashMLA 的 Query 与当前 KV 准备 | DCP FlashMLA 输入准备 | 合并搬运：准备 Query 与当前 KV |
| 10-24 [Ascend #18236](https://github.com/vllm-project/vllm-ascend/pull/18236) | 按实际 token 数缩减 LMHead 填充 | 主/草稿 LMHead；其他调用阶段待确认 | 减少无效计算：按实际 token 桶缩小填充 |
| 10-24 [vLLM #63326](https://github.com/vllm-project/vllm/pull/63326) | 在 ROCm 上把 Engram WKV 链与解码层重叠 | ROCm 解码层 | 计算重叠：提前运行 WKV 链 |
| 10-24 [vLLM #63386](https://github.com/vllm-project/vllm/pull/63386) | 为 GLM 5.3 单请求解码增加专用融合路径 | GLM-5.3 单请求固定形状 | 专用融合路径：减少大量小内核衔接 |
| 10-24 [vLLM #61344](https://github.com/vllm-project/vllm/pull/61344) | 把温度缩放融合进拒绝采样内核 | 推测解码的拒绝采样 | 算子融合：温度缩放并入采样 |
| 10-24 [vLLM #63440](https://github.com/vllm-project/vllm/pull/63440) | 在 MI355X 上把 DSpark 验证步骤合成单内核 | MI355X、DSpark 验证 | 融合多步验证；缺少同配置基线 |
| 10-23 [RIFT](https://arxiv.org/abs/2610.31098v1) | RIFT | 草稿缓存；含离线训练扩展 | 历史/近期选择、刷新与训练属于不同层次 |
| 10-23 [ValuSpec](https://arxiv.org/abs/2610.31338v1) | ValuSpec | 候选生成后、主模型验证前 | 校准阈值与候选筛选；限定贪心解码 |

## S6 输出返回

| 样例日期与来源 | 工作 | 次落点与边界 | 机制及定位依据 |
| --- | --- | --- | --- |
| 10-24 [vLLM #63153](https://github.com/vllm-project/vllm/pull/63153) | 长输出的连续用量统计改为增量解析 | 流式接口 CPU 用量统计 | 增量处理：只解析新增内容 |

## S7 跨阶段缓存与运行时

| 样例日期与来源 | 工作 | 次落点与边界 | 机制及定位依据 |
| --- | --- | --- | --- |
| 10-23 [Ascend #19409](https://github.com/vllm-project/vllm-ascend/pull/19409) | 避免局部写入触发整块通信缓冲区复制 | 多卡公共路径；S3/S5 覆盖待代码确认 | 少搬数据：局部写入触发整块通信缓冲复制 |
| 10-23 [Ascend #19247](https://github.com/vllm-project/vllm-ascend/pull/19247) | 避免位置编码查询触发整表复制 | 位置编码公共路径；具体调用阶段待确认 | 少搬数据：按需取位置数据，避免整表复制 |
| 10-23 [Ascend #19000](https://github.com/vllm-project/vllm-ascend/pull/19000) | 对大消息采用 INT8 量化通信 | 跨卡通信；具体阶段和阈值待确认 | 改变表示：大消息 INT8 通信，需保留精度条件 |
| 10-23 [Ascend #19572](https://github.com/vllm-project/vllm-ascend/pull/19572) | 避免负载统计隐式扩展为 64 位整数 | 专家负载统计公共路径 | 减小数据：避免统计整数意外扩宽 |
| 10-23 [Ascend #19657](https://github.com/vllm-project/vllm-ascend/pull/19657) | 移除查表输出的冗余清零 | Engram 输出公共缓冲；阶段覆盖待确认 | 省去写入：后续完全覆盖时不预先清零 |
| 10-23 [Ascend #19555](https://github.com/vllm-project/vllm-ascend/pull/19555) | 减少共享专家与注意力结果的合并开销 | 共享专家与注意力结果合并；覆盖待确认 | 减少衔接开销：具体融合路径仍需代码定位 |
| 10-23 [Ascend #19575](https://github.com/vllm-project/vllm-ascend/pull/19575) | 以倒数乘法替代重复除法 | 量化公共算子；覆盖待确认 | 计算替换：预先求倒数再乘 |
| 10-23 [Ascend #19617](https://github.com/vllm-project/vllm-ascend/pull/19617) | 跨层复用卷积状态索引 | 卷积状态索引公共准备；覆盖待确认 | 跨层复用：省去重复整理索引 |
| 10-23 [Ascend #19368](https://github.com/vllm-project/vllm-ascend/pull/19368) | 移除 Engram 查表中的冗余复制和清零 | Engram 查表公共路径；覆盖待确认 | 减少复制和清零；与 #19657 有机制关联，不累加收益 |
| 10-23 [vLLM #63306](https://github.com/vllm-project/vllm/pull/63306) | 减少对长期存活 Python 对象的重复扫描 | Python 运行时；可能影响多个阶段 | 减少垃圾回收对长期存活对象的重复扫描 |
| 10-24 [Ascend #19691](https://github.com/vllm-project/vllm-ascend/pull/19691) | 把小专家的 BF16 量化统计分散到更多计算核心 | 专家量化统计；S3/S5 覆盖待确认 | 任务均衡：小专家的行分散到不同核心 |
| 10-24 [Ascend #19676](https://github.com/vllm-project/vllm-ascend/pull/19676) | 跳过已被更大范围覆盖的 Memcache 传输 | 缓存传输；具体连接器阶段待确认 | 区间去重：删除完全被包含的传输 |
| 10-24 [Ascend #19719](https://github.com/vllm-project/vllm-ascend/pull/19719) | 直接输出 MLAPO KV，并融合写回 CPU | 稀疏 KV 卸载/写回；调用阶段待确认 | 融合写入：同时供设备计算与 CPU 留存 |
| 10-24 [Ascend #18534](https://github.com/vllm-project/vllm-ascend/pull/18534) | 压缩 GLM-Next 索引器的池化缓存 | 索引器池化缓存；预填充和图解码均有观察 | 压缩表示：int8 存储，保留解码回退 |
| 10-24 [Ascend #19679](https://github.com/vllm-project/vllm-ascend/pull/19679) | 跨层复用 DeepSeek V4.1 路由输入编号 | 前向内跨层路由输入；S3/S5 覆盖待代码核对 | 跨层复用：减少类型转换和跨卡收集 |
| 10-24 [Ascend #19695](https://github.com/vllm-project/vllm-ascend/pull/19695) | 对齐私有 Host-UVA 缓冲区，修复设备读取错误 | Host-UVA 映射与 Engram 读取 | 正确性修复：缓冲对齐，不能写成性能收益 |
| 10-24 [vLLM #57343](https://github.com/vllm-project/vllm/pull/57343) | 按真实片段大小选择 KV 加载通路 | 分层 KV 回载；通常关联 S3，集成位置待确认 | 选择搬运通路：依据实际小片段而非整页 |
| 10-24 [vLLM #63293](https://github.com/vllm-project/vllm/pull/63293) | 在同一次前向中跨注意力层复用稀疏索引 | 稀疏索引；S3/S5 均有局部测试 | 跨层复用：同一次前向只构造一次索引 |
| 10-24 [vLLM #63412](https://github.com/vllm-project/vllm/pull/63412) | 裁掉 MoRI 分发输出中永远装不下 token 的行 | MoRI 专家分发；S3/S5 覆盖待代码确认 | 裁掉不可能装入 token 的行，少通信少计算 |
| 10-24 [vLLM #62170](https://github.com/vllm-project/vllm/pull/62170) | 直接以 BF16 输出 DSA 索引器权重 | DSA 索引器公共输出；报告的是解码测试 | 直接输出目标类型，去掉中间转换 |
| 10-23 [SARIA](https://arxiv.org/abs/2610.31169v1) | SARIA | 分层 KV 保存/回载；主要关联 S3 | 选择写入、部分内存副本与回读协调 |
| 10-23 [uGDS](https://arxiv.org/abs/2610.30868v2) | uGDS | 通用存储访问；KV 实验关联 S3 | 用户态命令管理；不能直接视为 Ascend 收益 |
| 10-23 [Gandalf](https://arxiv.org/abs/2610.30791v1) | Gandalf | 跨会话 KV 保存；关联 S3 复用 | 注意力类型与容量感知的 SSD 写入取舍 |
| 10-23 [GLM-5.3](https://vllm.ai/blog/2026-10-23-glm53-part2-pcp-dcp-hisparse) | GLM-5.3 官方博客 | 组合方案：S3 的 PCP/DCP；S5 的 Hybrid HiSparse | 跨阶段部署组合；可拆子机制展开但工作总数只计一次 |

## S8 启动准备

| 样例日期与来源 | 工作 | 次落点与边界 | 机制及定位依据 |
| --- | --- | --- | --- |
| 10-23 [Ascend #19655](https://github.com/vllm-project/vllm-ascend/pull/19655) | 按实际缓存需求分配并复用存储 | 运行期缓存容量受影响 | 正确分配：按实际缓存组布局计数，不能写成通用提速 |
| 10-23 [Ascend #19558](https://github.com/vllm-project/vllm-ascend/pull/19558) | 通过共享缓存避免重复分配 | 运行期共享缓存池 | 避免重复分配：解决重复占用及启动 OOM |
| 10-23 [Ascend #18524](https://github.com/vllm-project/vllm-ascend/pull/18524) | 减少请求数变化引起的重复编译 | 编译/首次形状遇到时；可能影响运行 | 减少重复编译：请求数不再制造多余特化 |
| 10-23 [vLLM #63155](https://github.com/vllm-project/vllm/pull/63155) | 复用图捕获中的临时内存 | 图捕获 | 复用临时内存：利用同一执行流的先后关系 |
| 10-23 [vLLM #63154](https://github.com/vllm-project/vllm/pull/63154) | 释放预热遗留的闲置内存 | 预热结束与图捕获后 | 释放启动临时占用，为运行腾出容量 |
| 10-23 [vLLM #63247](https://github.com/vllm-project/vllm/pull/63247) | 支持跨设备编号复用编译缓存 | 编译缓存可移植性 | 复用编译结果；没有一般服务吞吐结论 |
| 10-24 [vLLM #62539](https://github.com/vllm-project/vllm/pull/62539) | 在启动阶段预热自适应验证预算内核 | 主要受益于 S5 的首次运行 | 提前编译：启动时预热验证形状 |

## S9 运行维护中的权重更新

| 样例日期与来源 | 工作 | 次落点与边界 | 机制及定位依据 |
| --- | --- | --- | --- |
| 10-24 [Ascend #18915](https://github.com/vllm-project/vllm-ascend/pull/18915) | 用稀疏 HCCL 降低强化学习权重更新通信量 | 训练向推理同步权重 | 减少通信：只传变化的索引和值 |
| 10-24 [vLLM #63429](https://github.com/vllm-project/vllm/pull/63429) | 把强化学习中的大专家权重重载缩短到十秒级 | RL 专家权重重载；包含外部仓库组合改动 | 复用元数据、合并复制；非单项独立收益 |

## S10 离线开发工具

| 样例日期与来源 | 工作 | 次落点与边界 | 机制及定位依据 |
| --- | --- | --- | --- |
| 10-23 [CAKE](https://arxiv.org/abs/2610.31034v1) | CAKE | 算子实现，可用于多个运行阶段 | 开发方法；不是在线推理中的必经步骤 |

## 审核时优先确认

1. 公共算子、量化、缓存传输等是否确实同时被预填充和解码调用；未确认前不把潜在覆盖写成事实。
2. 多模态容量策略的修改发生在何处、卡住体现在哪个调度环节；首次静态分配与运行期分配需在代码证据中区分。
3. 草稿相关条目细分为准备、生成、验证、采样；指标改善的阶段不代替动作位置。
4. CAKE、离线向量化、权重更新各有自己的流程，不能强行拼成在线文本生成的串行步骤。
5. 同机制的关联工作可共同讨论，引用同一实验或组合结果时不重复累计收益。
