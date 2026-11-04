# 作者陈述：为Qwen3.8-Next在Ascend上添加BF16 PLE/ngram嵌入主机卸载及ETP分片。

> 待语义评阅；程序检查通过不等于事实已核实。

标题依据：[^s1]

**定位：**作者陈述：PLE表驻留在CANN注册的主机内存中，NPU通过Triton内核直接收集行。 [^s2]

**方法：**作者陈述：主机卸载保留检查点加载和TP归约，并在图销毁时保留主机所有者。
作者陈述：构建ETP组对PLE嵌入表进行分片，确保分片分配无冲突。 [^s2][^s3]

**实验结果：**作者报告，在Ascend 910 (A3)、TP8、BF16、  - Fair A/B comparison (independent cold start, 1 warmup + 5 steady-state):条件下：Weight NPU memory/card 43.37→31.45 GiB（变化 -27.5%，按前后值计算）（每卡）；KV cache/card 9.88→21.81 GiB（变化 +120.7%，按前后值计算）（每卡）；Steady-state latency 2.48→2.55 s（变化 +2.8%，按前后值计算）；Throughput 111.8→108.5 tok/s（变化 -3.0%，按前后值计算）。 [^s4][^s5][^s6][^s7][^s8][^s9]

**结果解读：**测量记录为：Weight NPU memory/card（每卡）：43.37 → 31.45 GiB；KV cache/card（每卡）：9.88 → 21.81 GiB；Steady-state latency：2.48 → 2.55 s；Throughput：111.8 → 108.5 tok/s。这些数值只陈述所报告的测量结果。在指标定义未经单独确认时，KV cache 数值变化不等同于代价变化或并发能力变化。 [^s6][^s7][^s8][^s9]

**适用范围：**【全局材料】评审指出，[P1] `DP` and `PP` are not checked here, although the documented contract requires `DP=PP=PCP=DCP=1`. For `DP>1`, `cpu_offload=true`, and `dp_shared_memory=false`, this validation passes; later `AscendConfig.derive_and_validate()` changes `dp_shared_memory` to `true` without revalidating the Engram invariants.
【Enable offload with】作者报告，Offload remains 默认关闭. Requires Model Runner V2, BF16 PLE tables, PCP=DCP=1, ETP=TP. Shared tables, THP,   elastic EP, and ubatching are rejected.
【Enable offload with】作者报告，Yes. New opt-in cpu_offload engram config option. 默认关闭. Release note fragment included. [^s10][^s11][^s12][^s13]

**交付状态：**审阅者指出：PR 移除了 HC-SP 门控，但未包含对应的 MTP/PLE SP 填充修复。
审阅者指出（原文条件/范围：For `DP>1`, `cpu_offload=true`, and `dp_shared_memory=false`）：当 DP>1 且 cpu_offload=true 时，验证通过但随后修改了 dp_shared_memory 而未重新验证。 [^s14][^s10]

**归因边界：**审阅者指出（原文条件/范围：[P2] For the validated Qwen PLE configuration, `ETP == TP`, so this branch is never exercised.）：对于已验证的 Qwen PLE 配置，ETP 等于 TP，导致该分支从未被执行。
审阅者指出：建议将通用的 Engram ETP/EDP 修复拆分为独立的 PR。 [^s15][^s16]

**正确性检查：**【Ascend 910 (A3), TP8, BF16】作者报告，UT：- UT：126 项单测通过 (test_engram.py + test_ple_offload.py)
【Ascend 910 (A3), TP8, BF16】作者报告，E2E：- E2E: BF16 TP8 correct output, 3 条提示词 verified
【Ascend 950 (A5), TP4】作者报告，other：Host lookup, FULL graph replay, owner cleanup: 3 passed
【Ascend 950 (A5), TP4】作者报告，other：4-rank PLE all-reduce: all passed
以上仅为作者报告的有限范围检查，不能证明完整正确性；各分组结果不跨硬件或配置继承。 [^s4][^s17][^s18][^s19][^s20][^s21]

[^s1]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 3 行。

    >   Add opt-in BF16 PLE/ngram embedding host offload for Qwen3.8-Next (Qwen4Exp) on Ascend, plus Engram Tensor Parallel   (ETP) sharding.

[^s2]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 5 行。

    >   PLE host offload: PLE tables stay in CANN-registered host memory (DDR); the NPU gathers selected rows directly via a   masked Triton kernel. Preserves checkpoint loading and TP reduction. Retains host owners across graph teardown.

[^s3]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 7 行。

    >   ETP sharding: Engram Tensor Parallel group construction for sharding the PLE embedding table across TP ranks, with EDP   member-ordering tests that lock the Ascend permute invariant ensuring collision-free shard assignments.

[^s4]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 20 行。

    >   Ascend 910 (A3), TP8, BF16:

[^s5]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 23 行。

    >   - Fair A/B comparison (independent cold start, 1 warmup + 5 steady-state):

[^s6]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 24 行。

    >     - Weight NPU memory/card: 43.37 GiB → 31.45 GiB, -11.92 GiB

[^s7]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 25 行。

    >     - KV cache/card: 9.88 GiB → 21.81 GiB, 2.2x

[^s8]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 26 行。

    >     - Steady-state latency: 2.48s → 2.55s, +2.8%

[^s9]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 27 行。

    >     - Throughput: 111.8 tok/s → 108.5 tok/s, -3.0%

[^s10]: [review_comment](https://github.com/vllm-project/vllm-ascend/pull/20370#discussion_r4423950465)，原文第 1 行。

    > [P1] `DP` and `PP` are not checked here, although the documented contract requires `DP=PP=PCP=DCP=1`. For `DP>1`, `cpu_offload=true`, and `dp_shared_memory=false`, this validation passes; later `AscendConfig.derive_and_validate()` changes `dp_shared_memory` to `true` without revalidating the Engram invariants.

[^s11]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 9 行。

    >   Enable offload with:

[^s12]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 12 行。

    >   Offload remains disabled by default. Requires Model Runner V2, BF16 PLE tables, PCP=DCP=1, ETP=TP. Shared tables, THP,   elastic EP, and ubatching are rejected.

[^s13]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 16 行。

    >   Yes. New opt-in cpu_offload engram config option. Disabled by default. Release note fragment included.

[^s14]: [review_comment](https://github.com/vllm-project/vllm-ascend/pull/20370#discussion_r4423950453)，原文第 1 行。

    > [P1] This lifts the HC-SP gate, but the PR does not include the corresponding MTP/PLE SP padding and Ascend MoE reduction fixes. The current Ascend MTP forward still passes the full token axis to the decoder; a 4-token probe reaches it as `[4, 8]` instead of the TP-local `[2, 8]`.

[^s15]: [review_comment](https://github.com/vllm-project/vllm-ascend/pull/20370#discussion_r4423950474)，原文第 1 行。

    > [P2] For the validated Qwen PLE configuration, `ETP == TP`, so this branch is never exercised. The added tests reconstruct the permutation independently rather than invoking `init_ascend_model_parallel()`.

[^s16]: [review_comment](https://github.com/vllm-project/vllm-ascend/pull/20370#discussion_r4423950474)，原文第 3 行。

    > Please either split the generic Engram ETP/EDP fix into a separate PR, or add a direct test that covers this production group-construction branch and identify the model/topology that uses it.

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
