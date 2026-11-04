# 作者报告：为Qwen3.8-Next在Ascend上添加BF16 PLE/ngram嵌入主机卸载及ETP分片。

> 待语义评阅；程序检查通过不等于事实已核实。

标题依据：[^s1]

**定位：**作者报告：PLE表驻留在CANN注册的主机内存中，NPU通过Triton内核直接获取行。 [^s2]

**方法：**作者报告：构建ETP组对PLE嵌入表分片，通过EDP成员排序测试锁定Ascend置换不变性。
通过--engram-config参数指定配置，设置cpu_offload为true且dp_shared_memory为false。 [^s3][^s4]

**实验结果：**作者报告，在Ascend 910 (A3)、TP8、BF16、  - Fair A/B comparison (independent cold start, 1 warmup + 5 steady-state):条件下：Weight NPU memory/card 43.37→31.45 GiB（变化 -27.5%，按前后值计算）（每卡）；KV cache/card 9.88→21.81 GiB（变化 +120.7%，按前后值计算）（每卡）；Steady-state latency 2.48→2.55 s（变化 +2.8%，按前后值计算）；Throughput 111.8→108.5 tok/s（变化 -3.0%，按前后值计算）。 [^s5][^s6][^s7][^s8][^s9][^s10]

**结果解读：**测量记录为：Weight NPU memory/card（每卡）：43.37 → 31.45 GiB；KV cache/card（每卡）：9.88 → 21.81 GiB；Steady-state latency：2.48 → 2.55 s；Throughput：111.8 → 108.5 tok/s。这些数值只陈述所报告的测量结果。在指标定义未经单独确认时，KV cache 数值变化不等同于代价变化或并发能力变化。 [^s7][^s8][^s9][^s10]

**适用范围：**【全局材料】评审指出，[P1] `DP` and `PP` are not checked here, although the documented contract requires `DP=PP=PCP=DCP=1`. For `DP>1`, `cpu_offload=true`, and `dp_shared_memory=false`, this validation passes; later `AscendConfig.derive_and_validate()` changes `dp_shared_memory` to `true` without revalidating the Engram invariants.
【Enable offload with】作者报告，Offload remains 默认关闭. Requires Model Runner V2, BF16 PLE tables, PCP=DCP=1, ETP=TP. Shared tables, THP,   elastic EP, and ubatching are rejected.
【Enable offload with】作者报告，Yes. New opt-in cpu_offload engram config option. 默认关闭. Release note fragment included. [^s11][^s12][^s13][^s14]

**交付状态：**审阅者指出：PR 移除了 HC-SP 门控，但未包含对应的 MTP/PLE SP 填充修复。
在 `DP>1`、`cpu_offload=true` 且 `dp_shared_memory=false` 条件下，在 DP>1 且 cpu_offload=true 时验证通过，但后续将 dp_shared_memory 改为 true 且未重新验证。 [^s15][^s11]

**归因边界：**审阅者指出：测试独立重建排列，未调用 init_ascend_model_parallel()。〔见 C1，限定关系待核验〕
因 ETP == TP，该分支从未被实际执行。〔见 C2，限定关系待核验〕 [^s16]

**来源上下文 C1（限定关系待核验）：**

> [P2] For the validated Qwen PLE configuration, `ETP == TP`, so this branch is never exercised. The added tests reconstruct the permutation independently rather than invoking `init_ascend_model_parallel()`.

**来源上下文 C2（限定关系待核验）：**

> [P2] For the validated Qwen PLE configuration, `ETP == TP`, so this branch is never exercised.

**正确性检查：**【Ascend 910 (A3), TP8, BF16】作者报告，UT：- UT：126 项单测通过 (test_engram.py + test_ple_offload.py)
【Ascend 910 (A3), TP8, BF16】作者报告，E2E：- E2E: BF16 TP8 correct output, 3 条提示词 verified
【Ascend 950 (A5), TP4】作者报告，other：Host lookup, FULL graph replay, owner cleanup: 3 passed
【Ascend 950 (A5), TP4】作者报告，other：4-rank PLE all-reduce: all passed
以上仅为作者报告的有限范围检查，不能证明完整正确性；各分组结果不跨硬件或配置继承。 [^s5][^s17][^s18][^s19][^s20][^s21]

[^s1]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 3 行。

    >   Add opt-in BF16 PLE/ngram embedding host offload for Qwen3.8-Next (Qwen4Exp) on Ascend, plus Engram Tensor Parallel   (ETP) sharding.

[^s2]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 5 行。

    >   PLE host offload: PLE tables stay in CANN-registered host memory (DDR); the NPU gathers selected rows directly via a   masked Triton kernel. Preserves checkpoint loading and TP reduction. Retains host owners across graph teardown.

[^s3]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 7 行。

    >   ETP sharding: Engram Tensor Parallel group construction for sharding the PLE embedding table across TP ranks, with EDP   member-ordering tests that lock the Ascend permute invariant ensuring collision-free shard assignments.

[^s4]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 10 行。

    >   --engram-config '{"cpu_offload":true,"dp_shared_memory":false}'

[^s5]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 20 行。

    >   Ascend 910 (A3), TP8, BF16:

[^s6]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 23 行。

    >   - Fair A/B comparison (independent cold start, 1 warmup + 5 steady-state):

[^s7]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 24 行。

    >     - Weight NPU memory/card: 43.37 GiB → 31.45 GiB, -11.92 GiB

[^s8]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 25 行。

    >     - KV cache/card: 9.88 GiB → 21.81 GiB, 2.2x

[^s9]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 26 行。

    >     - Steady-state latency: 2.48s → 2.55s, +2.8%

[^s10]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 27 行。

    >     - Throughput: 111.8 tok/s → 108.5 tok/s, -3.0%

[^s11]: [review_comment](https://github.com/vllm-project/vllm-ascend/pull/20370#discussion_r4423950465)，原文第 1 行。

    > [P1] `DP` and `PP` are not checked here, although the documented contract requires `DP=PP=PCP=DCP=1`. For `DP>1`, `cpu_offload=true`, and `dp_shared_memory=false`, this validation passes; later `AscendConfig.derive_and_validate()` changes `dp_shared_memory` to `true` without revalidating the Engram invariants.

[^s12]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 9 行。

    >   Enable offload with:

[^s13]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 12 行。

    >   Offload remains disabled by default. Requires Model Runner V2, BF16 PLE tables, PCP=DCP=1, ETP=TP. Shared tables, THP,   elastic EP, and ubatching are rejected.

[^s14]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 16 行。

    >   Yes. New opt-in cpu_offload engram config option. Disabled by default. Release note fragment included.

[^s15]: [review_comment](https://github.com/vllm-project/vllm-ascend/pull/20370#discussion_r4423950453)，原文第 1 行。

    > [P1] This lifts the HC-SP gate, but the PR does not include the corresponding MTP/PLE SP padding and Ascend MoE reduction fixes. The current Ascend MTP forward still passes the full token axis to the decoder; a 4-token probe reaches it as `[4, 8]` instead of the TP-local `[2, 8]`.

[^s16]: [review_comment](https://github.com/vllm-project/vllm-ascend/pull/20370#discussion_r4423950474)，原文第 1 行。

    > [P2] For the validated Qwen PLE configuration, `ETP == TP`, so this branch is never exercised. The added tests reconstruct the permutation independently rather than invoking `init_ascend_model_parallel()`.

[^s17]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 21 行。

    >   - UT: 126 passed (test_engram.py + test_ple_offload.py)

[^s18]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 22 行。

    >   - E2E: BF16 TP8 correct output, 3 prompts verified

[^s19]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 29 行。

    >   Ascend 950 (A5), TP4:

[^s20]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 31 行。

    >   Host lookup, FULL graph replay, owner cleanup: 3 passed

[^s21]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 32 行。

    >   4-rank PLE all-reduce: all passed
