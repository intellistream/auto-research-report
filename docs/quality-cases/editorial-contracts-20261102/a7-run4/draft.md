# [Feature] Add Qwen3.8-Next PLE host offload and ETP sharding

> 待语义评阅；程序检查通过不等于事实已核实。

**定位：**在Qwen3.8-Next模型运行中，将PLE表驻留于CANN注册的DDR主机内存，通过掩码Triton核从NPU直接抓取行，保留检查点加载、TP归约及图销毁时的主机所有权

**问题：**旧方案中PLE表占用NPU显存，导致单卡权重内存预算较高，限制了在特定硬件配置下的模型驻留能力

**方法：**作者报告通过新增opt-in的cpu_offload配置选项，启用BF16 PLE表主机卸载与ETP分片，在保持检查点加载和TP归约的同时，将PLE表数据移至DDR，但需满足PCP=DCP=1且ETP=TP等条件

**实验结果：**作者报告，在Ascend 910 (A3)、TP8、BF16、Fair A/B comparison (independent cold start, 1 warmup + 5 steady-state)条件下：Weight NPU memory/card 43.37→31.45 GiB/卡（变化 -27.5%，按前后值计算）；KV cache/card 9.88→21.81 GiB/卡（变化 +120.7%，按前后值计算）；Steady-state latency 2.48→2.55 s（变化 +2.8%，按前后值计算）；Throughput 111.8→108.5 tok/s（变化 -3.0%，按前后值计算）。

**结果解读：**代表实验显示该改动在稳态下以约 2.8% 的延迟增加和 3.0% 的吞吐下降为代价，换取了单卡权重显存约 11.92 GiB 的压缩，同时 KV 缓存占用增加至 2.2 倍。

**适用范围：**默认关闭，需启用 Model Runner V2、BF16、PCP=DCP=1 且 ETP=TP；不支持共享表、THP、弹性 EP 及 ubatching；要求 DP=PP=PCP=DCP=1。

**交付状态：**评审指出代码未检查 DP 和 PP 是否均为 1，且未包含 HC-SP 对应的 MTP/PLE 填充与 Ascend MoE 归约修复，需补充测试或移除覆盖。

**归因边界：**当前验证未覆盖 ETP 与 TP 不等时的独立分支，该分支在 Qwen PLE 配置下因 ETP==TP 从未被实际执行。

**正确性检查：**作者报告在 Ascend 910 (A3)、TP8、BF16 配置下，通过 Fair A/B 对比（独立冷启动、1 次预热 +5 个稳态）验证了 3 个提示词的输出正确性，该规模仅能代表当前配置下的功能正确性，不能证明其他配置或场景的精度边界。
