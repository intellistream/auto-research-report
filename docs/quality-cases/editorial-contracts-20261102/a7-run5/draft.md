# 为Qwen3.8-Next在昇腾平台启用BF16 PLE/ngram嵌入主机关外卸载与ETP分片

> 待语义评阅；程序检查通过不等于事实已核实。

**定位：**在Qwen3.8-Next模型运行中，将PLE表驻留于CANN注册的DDR主机内存，通过掩码Triton核从NPU直接抓取行，保留检查点加载、TP归约及图销毁时的主机所有权。

**问题：**旧方案中PLE表驻留于NPU显存，导致单卡权重内存占用较高，压缩了可用于其他组件的显存预算。

**方法：**作者报告通过新增opt-in的cpu_offload配置选项，在BF16 PLE表、PCP=DCP=1及ETP=TP条件下，将PLE表分片至TP秩并驻留DDR，实现了权重显存占用降低，但伴随KV缓存占用增加及稳态延迟和吞吐的轻微变化。

**实验结果：**作者报告，在Ascend 910 (A3)、TP8、BF16、Fair A/B comparison (independent cold start, 1 warmup + 5 steady-state)条件下：Weight NPU memory/card 43.37→31.45 GiB/卡（变化 -27.5%，按前后值计算）；KV cache/card 9.88→21.81 GiB/卡（变化 +120.7%，按前后值计算）；Steady-state latency 2.48→2.55 s（变化 +2.8%，按前后值计算）；Throughput 111.8→108.5 tok/s（变化 -3.0%，按前后值计算）。

**结果解读：**该代表实验表明，启用 BF16 PLE 主机卸载在显著降低单卡权重显存占用的同时，带来了 KV 缓存增长、稳态延迟微增及吞吐量轻微下降的代价。

**适用范围：**默认关闭，需启用 Model Runner V2、BF16、PCP=DCP=1 且 ETP=TP；不支持共享表、THP、弹性 EP 及 ubatching；要求 DP=PP=PCP=DCP=1。

**交付状态：**评审指出代码未检查 DP 和 PP 是否均为 1，且未包含 HC-SP 对应的 MTP/PLE 填充与 Ascend MoE 归约修复。

**归因边界：**当前测试未覆盖 ETP 与 TP 不相等的独立分支，该分支的组构建逻辑未被验证。

**正确性检查：**作者报告在 Ascend 910 (A3)、TP8、BF16 配置下，通过 Fair A/B 对比（独立冷启动、1 次预热 +5 个稳态）验证了 3 个提示词的正确性；该规模仅能代表特定硬件与并行策略下的行为，不能证明其他配置或全量场景的正确性。
