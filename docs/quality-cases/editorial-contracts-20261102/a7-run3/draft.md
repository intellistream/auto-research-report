# [Feature] Add Qwen3.8-Next PLE host offload and ETP sharding

> 待语义评阅；程序检查通过不等于事实已核实。

**定位：**在Ascend 910 (A3) 硬件上，针对Qwen3.8-Next模型，定位了BF16 PLE/ngram嵌入表的主机卸载动作，涉及CANN注册的DDR内存及Triton内核的数据收集。

**问题：**旧做法受限于NPU显存容量，无法在保持检查点加载和TP归约的同时，将PLE表完整驻留于NPU，导致大模型在特定并行配置下显存资源受限。

**方法：**通过新增opt-in的cpu_offload配置，将PLE表保留在主机DDR内存，由NPU通过掩码Triton内核直接收集行数据，同时保留了检查点加载、TP归约及主机所有权。

**实验结果：**作者报告，在Ascend 910 (A3)、TP8、BF16、Fair A/B comparison (independent cold start, 1 warmup + 5 steady-state)条件下：Weight NPU memory/card 43.37→31.45 GiB/卡（变化 -27.5%，按前后值计算）；KV cache/card 9.88→21.81 GiB/卡（变化 +120.7%，按前后值计算）；Steady-state latency 2.48→2.55 s（变化 +2.8%，按前后值计算）；Throughput 111.8→108.5 tok/s（变化 -3.0%，按前后值计算）。

**结果解读：**代表实验表明，启用 BF16 PLE 主机卸载在降低单卡权重显存占用的同时，以轻微增加稳态延迟和降低吞吐量为代价，换取了 KV 缓存容量的显著提升。

**适用范围：**默认关闭，需启用 Model Runner V2、BF16 PLE 表、PCP=DCP=1 且 ETP=TP；文档明确拒绝共享表、THP、弹性 EP 及 ubatching；同时要求 DP=PP=PCP=DCP=1。

**交付状态：**评审指出当前 PR 移除了 HC-SP 门控但未包含对应的 MTP/PLE SP 填充及 Ascend MoE 归约修复，且未验证 DP 或 PP 不为 1 的场景。

**归因边界：**被测条件中 ETP 等于 TP，导致 Engram Tensor Parallel 组构建分支未被实际执行，该独立分支收益未归因于当前测试覆盖。

**正确性检查：**作者报告在 Ascend 910 (A3)、TP8、BF16 配置下进行了验证，包含 126 个单元测试通过，以及 3 个提示词（prompts）的端到端正确性检查。该实验规模仅能证明在指定硬件与并行策略下的功能正确性，无法证明在共享表、THP、弹性 EP 或 ubatching 等被明确拒绝场景下的行为。
