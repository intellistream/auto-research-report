# Ascend PLE 主机卸载引入内存权衡与配置限制

> 归档分发边界：本页记录历史实验；未被测试或维护脚本使用的原始追踪与实现快照已从当前源码树移除。[当前保留材料](../README.md)。

**定位：**PLE 表保留在 CANN 注册的 DDR 主机内存中，NPU 通过掩码 Triton 内核直接收集行，保留检查点加载和 TP 归约，并在图销毁期间保留主机所有者。 [F01]

**问题：**文档合同要求 DP=PP=PCP=DCP=1，但当前验证未检查 DP 和 PP，且当 dp_shared_memory 被推导修改后未重新验证 Engram 不变量。 [F04]

**方法：**引入新的 opt-in cpu_offload 配置选项，默认禁用，要求 Model Runner V2、BF16 PLE 表、PCP=DCP=1 且 ETP=TP。 [F07] 通过 Engram Tensor Parallel 组构建对 PLE 嵌入表进行 TP 分片，利用 EDP 成员顺序测试锁定 Ascend 置换不变量以确保无冲突分片分配。 [F02]

**效果与边界：**在 Ascend 910 (A3)、TP8、BF16 条件下进行公平 A/B 比较（独立冷启动，1 次预热 +5 次稳态），单卡权重 NPU 内存从 43.37 GiB 降至 31.45 GiB，减少 11.92 GiB。 [F16,F17] 单卡 KV 缓存占用从 9.88 GiB 增至 21.81 GiB，变为原来的 2.2 倍；稳态延迟从 2.48s 增至 2.55s，增加 2.8%。 [F18,F19] 吞吐量从 111.8 tok/s 降至 108.5 tok/s，减少 3.0%。 [F20] 默认关闭，需显式启用，仅支持 Model Runner V2、BF16 PLE 表、PCP=DCP=1、ETP=TP，拒绝共享表、THP、弹性 EP 和 ubatching。 [F05] 截至 2026-10-30 尚未合入，评审指出需拒绝 DP!=1 和 PP!=1 以符合当前范围，并清除 Qwen 配置中的无关 Engram 组初始化。 [F21,F08] 评审指出该 PR 移除了 HC-SP 门控但未包含对应的 MTP/PLE SP 填充和 Ascend MoE 归约修复，当前 MTP 前向仍传递完整 token 轴，需恢复运行时更改和回归测试或移除覆盖。 [F09,F10] 在已验证的 Qwen PLE 配置中 ETP 等于 TP，因此相关分支从未被实际执行，新增测试独立重构置换而非调用 init_ascend_model_parallel()。 [F11] 单元测试 126 个全部通过（test_engram.py + test_ple_offload.py），主机查找、全图重放、所有者清理测试 3 个通过，4 卡 PLE all-reduce 全部通过。 [F12,F14,F15]
