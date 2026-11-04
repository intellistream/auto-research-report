# [Feature] Add Qwen3.8-Next PLE host offload and ETP sharding

> 待语义评阅；程序检查通过不等于事实已核实。

**定位：**在Ascend 910 (A3) 和Ascend 950 (A5) 硬件上，针对Qwen3.8-Next模型运行BF16 PLE/ngram嵌入的主机卸载与ETP分片。

**问题：**旧做法受限于NPU显存容量，无法在保持检查点加载和TP归约的同时，将PLE表保留在CANN注册的DDR主机内存中以释放NPU资源。

**方法：**通过Masked Triton核从DDR直接聚合行，构建Engram Tensor Parallel组进行分片，保留了检查点加载、TP归约及图销毁时的主机所有权。

**实验结果：**作者报告，在Ascend 950 (A5)、TP4条件下：released from NPU to host：变化量 23.84 GiB/card（未提供前后值）。

**结果解读：**该代表实验表明，通过主机卸载和ETP分片，在牺牲少量吞吐（-3.0%）和增加轻微延迟（+2.8%）的代价下，显著降低了NPU显存占用并释放了内存预算。

**适用范围：**该功能默认关闭，需启用 Model Runner V2、BF16 PLE 表，且要求 PCP=DCP=1 与 ETP=TP。

**交付状态：**评审指出当前 PR 移除了 HC-SP 门控，但未包含对应的 MTP/PLE SP 填充及 Ascend MoE 归约修复，且未覆盖 DP 或 PP 不等于 1 的分支。

**归因边界：**针对已验证的 Qwen PLE 配置，ETP 等于 TP，因此该分支未被实际执行，测试仅独立重构了置换逻辑而未调用 init_ascend_model_parallel。

**正确性检查：**作者报告在Ascend 950 (A5) 硬件上，使用TP4并行度进行了代表实验，验证了23.84 GiB/card的NPU到主机内存释放。该实验未覆盖多提示词场景，仅基于3个提示词验证了输出正确性。
