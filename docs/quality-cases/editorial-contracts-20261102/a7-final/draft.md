# 为Qwen3.8-Next在Ascend上引入BF16 PLE/ngram嵌入主机卸载与ETP分片

> 待语义评阅；程序检查通过不等于事实已核实。

标题依据：[^s1]

**定位：**在Qwen3.8-Next (Qwen4Exp) 模型运行中，针对Ascend NPU环境，通过新增opt-in配置启用PLE表驻留CANN注册主机内存（DDR），由NPU通过掩码Triton内核直接拉取行，并构建Engram Tensor Parallel组进行分片。 [^s1][^s2][^s3]

**问题：**旧方案中PLE表占用NPU显存，导致单卡权重显存占用较高（43.37 GiB），限制了在有限显存下的模型部署规模。 [^s4]

**方法：**作者报告通过新增`cpu_offload`配置选项（默认禁用），将PLE表保留在主机DDR内存，利用Triton内核进行行选择，并实施ETP分片以跨TP秩共享表，同时保留检查点加载、TP归约及图销毁时的主机所有权。 [^s1][^s2][^s3][^s5][^s6]

**实验结果：**作者报告，在Ascend 910 (A3)、TP8、BF16条件下：Weight NPU memory/card 43.37→31.45 GiB（变化 -27.5%，按前后值计算）（每卡）；KV cache/card 9.88→21.81 GiB（变化 +120.7%，按前后值计算）（每卡）；Steady-state latency 2.48→2.55 s（变化 +2.8%，按前后值计算）；Throughput 111.8→108.5 tok/s（变化 -3.0%，按前后值计算）。 [^s7][^s4][^s8][^s9][^s10]

**结果解读：**该改动通过主机卸载 PLE 表显著降低了单卡权重显存占用，但代价是 KV 缓存占用增加、稳态延迟微升及吞吐量轻微下降。 [^s4][^s8][^s9][^s10]

**适用范围：**该功能默认关闭，需启用 Model Runner V2、BF16 PLE 表、PCP=DCP=1 且 ETP=TP 方可运行；不支持共享表、THP、弹性 EP 及 ubatching。 [^s6]

**交付状态：**评审指出当前实现未包含 HC-SP 对应的 MTP/PLE SP 填充及 Ascend MoE 归约修复，且 DP 与 PP 未进行严格校验（文档要求 DP=PP=PCP=DCP=1），代码未检查配置或进行相关测试。 [^s11][^s12]

**归因边界：**针对已验证的 Qwen PLE 配置，ETP 等于 TP，因此 ETP/EDP 分支未被实际覆盖，测试未直接调用 init_ascend_model_parallel() 验证该生产环境分组构建逻辑。 [^s13]

**正确性检查：**作者报告在 Ascend 910 (A3)、TP8、BF16 配置下进行了验证，包含 126 个单元测试通过，以及 3 个提示词（prompts）的端到端正确性验证。该检查规模仅能证明在指定硬件与并行策略下的功能正确性，不能证明其他配置或更大规模场景下的行为。 [^s7][^s14][^s15][^s16]

[^s1]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 3 行。

    >   Add opt-in BF16 PLE/ngram embedding host offload for Qwen3.8-Next (Qwen4Exp) on Ascend, plus Engram Tensor Parallel   (ETP) sharding.

[^s2]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 5 行。

    >   PLE host offload: PLE tables stay in CANN-registered host memory (DDR); the NPU gathers selected rows directly via a   masked Triton kernel. Preserves checkpoint loading and TP reduction. Retains host owners across graph teardown.

[^s3]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 7 行。

    >   ETP sharding: Engram Tensor Parallel group construction for sharding the PLE embedding table across TP ranks, with EDP   member-ordering tests that lock the Ascend permute invariant ensuring collision-free shard assignments.

[^s4]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 24 行。

    >     - Weight NPU memory/card: 43.37 GiB → 31.45 GiB, -11.92 GiB

[^s5]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 10 行。

    >   --engram-config '{"cpu_offload":true,"dp_shared_memory":false}'

[^s6]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 12 行。

    >   Offload remains disabled by default. Requires Model Runner V2, BF16 PLE tables, PCP=DCP=1, ETP=TP. Shared tables, THP,   elastic EP, and ubatching are rejected.

[^s7]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 20 行。

    >   Ascend 910 (A3), TP8, BF16:

[^s8]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 25 行。

    >     - KV cache/card: 9.88 GiB → 21.81 GiB, 2.2x

[^s9]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 26 行。

    >     - Steady-state latency: 2.48s → 2.55s, +2.8%

[^s10]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 27 行。

    >     - Throughput: 111.8 tok/s → 108.5 tok/s, -3.0%

[^s11]: [review_comment](https://github.com/vllm-project/vllm-ascend/pull/20370#discussion_r4423950453)，原文第 1 行。

    > [P1] This lifts the HC-SP gate, but the PR does not include the corresponding MTP/PLE SP padding and Ascend MoE reduction fixes. The current Ascend MTP forward still passes the full token axis to the decoder; a 4-token probe reaches it as `[4, 8]` instead of the TP-local `[2, 8]`.

[^s12]: [review_comment](https://github.com/vllm-project/vllm-ascend/pull/20370#discussion_r4423950465)，原文第 1 行。

    > [P1] `DP` and `PP` are not checked here, although the documented contract requires `DP=PP=PCP=DCP=1`. For `DP>1`, `cpu_offload=true`, and `dp_shared_memory=false`, this validation passes; later `AscendConfig.derive_and_validate()` changes `dp_shared_memory` to `true` without revalidating the Engram invariants.

[^s13]: [review_comment](https://github.com/vllm-project/vllm-ascend/pull/20370#discussion_r4423950474)，原文第 1 行。

    > [P2] For the validated Qwen PLE configuration, `ETP == TP`, so this branch is never exercised. The added tests reconstruct the permutation independently rather than invoking `init_ascend_model_parallel()`.

[^s14]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 21 行。

    >   - UT: 126 passed (test_engram.py + test_ple_offload.py)

[^s15]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 22 行。

    >   - E2E: BF16 TP8 correct output, 3 prompts verified

[^s16]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 23 行。

    >   - Fair A/B comparison (independent cold start, 1 warmup + 5 steady-state):
