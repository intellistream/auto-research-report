# [Feature] Add Qwen3.8-Next PLE host offload and ETP sharding

> 待语义评阅；程序检查通过不等于事实已核实。

**实验结果：**作者报告，在Ascend 910 (A3)、TP8、BF16、  - Fair A/B comparison (independent cold start, 1 warmup + 5 steady-state):条件下：Weight NPU memory/card 43.37→31.45 GiB（变化 -27.5%，按前后值计算）（每卡）；KV cache/card 9.88→21.81 GiB（变化 +120.7%，按前后值计算）（每卡）；Steady-state latency 2.48→2.55 s（变化 +2.8%，按前后值计算）；Throughput 111.8→108.5 tok/s（变化 -3.0%，按前后值计算）。 [^s1][^s2][^s3][^s4][^s5][^s6]

**结果解读：**测量记录为：Weight NPU memory/card（每卡）：43.37 → 31.45 GiB；KV cache/card（每卡）：9.88 → 21.81 GiB；Steady-state latency：2.48 → 2.55 s；Throughput：111.8 → 108.5 tok/s。这些数值只陈述所报告的测量结果。在指标定义未经单独确认时，KV cache 数值变化不等同于代价变化或并发能力变化。 [^s3][^s4][^s5][^s6]

**适用范围：**【全局材料】评审指出，[P1] `DP` and `PP` are not checked here, although the documented contract requires `DP=PP=PCP=DCP=1`. For `DP>1`, `cpu_offload=true`, and `dp_shared_memory=false`, this validation passes; later `AscendConfig.derive_and_validate()` changes `dp_shared_memory` to `true` without revalidating the Engram invariants.
【Enable offload with】作者报告，Offload remains 默认关闭. Requires Model Runner V2, BF16 PLE tables, PCP=DCP=1, ETP=TP. Shared tables, THP,   elastic EP, and ubatching are rejected.
【Enable offload with】作者报告，Yes. New opt-in cpu_offload engram config option. 默认关闭. Release note fragment included. [^s7][^s8][^s9][^s10]

**正确性检查：**【Ascend 910 (A3), TP8, BF16】作者报告，UT：- UT：126 项单测通过 (test_engram.py + test_ple_offload.py)
【Ascend 910 (A3), TP8, BF16】作者报告，E2E：- E2E: BF16 TP8 correct output, 3 条提示词 verified
【Ascend 950 (A5), TP4】作者报告，other：Host lookup, FULL graph replay, owner cleanup: 3 passed
【Ascend 950 (A5), TP4】作者报告，other：4-rank PLE all-reduce: all passed
以上仅为作者报告的有限范围检查，不能证明完整正确性；各分组结果不跨硬件或配置继承。 [^s1][^s11][^s12][^s13][^s14][^s15]

[^s1]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 20 行。

    >   Ascend 910 (A3), TP8, BF16:

[^s2]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 23 行。

    >   - Fair A/B comparison (independent cold start, 1 warmup + 5 steady-state):

[^s3]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 24 行。

    >     - Weight NPU memory/card: 43.37 GiB → 31.45 GiB, -11.92 GiB

[^s4]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 25 行。

    >     - KV cache/card: 9.88 GiB → 21.81 GiB, 2.2x

[^s5]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 26 行。

    >     - Steady-state latency: 2.48s → 2.55s, +2.8%

[^s6]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 27 行。

    >     - Throughput: 111.8 tok/s → 108.5 tok/s, -3.0%

[^s7]: [review_comment](https://github.com/vllm-project/vllm-ascend/pull/20370#discussion_r4423950465)，原文第 1 行。

    > [P1] `DP` and `PP` are not checked here, although the documented contract requires `DP=PP=PCP=DCP=1`. For `DP>1`, `cpu_offload=true`, and `dp_shared_memory=false`, this validation passes; later `AscendConfig.derive_and_validate()` changes `dp_shared_memory` to `true` without revalidating the Engram invariants.

[^s8]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 9 行。

    >   Enable offload with:

[^s9]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 12 行。

    >   Offload remains disabled by default. Requires Model Runner V2, BF16 PLE tables, PCP=DCP=1, ETP=TP. Shared tables, THP,   elastic EP, and ubatching are rejected.

[^s10]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 16 行。

    >   Yes. New opt-in cpu_offload engram config option. Disabled by default. Release note fragment included.

[^s11]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 21 行。

    >   - UT: 126 passed (test_engram.py + test_ple_offload.py)

[^s12]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 22 行。

    >   - E2E: BF16 TP8 correct output, 3 prompts verified

[^s13]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 29 行。

    >   Ascend 950 (A5), TP4:

[^s14]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 31 行。

    >   Host lookup, FULL graph replay, owner cleanup: 3 passed

[^s15]: [pr_body](https://github.com/vllm-project/vllm-ascend/pull/20370)，原文第 32 行。

    >   4-rank PLE all-reduce: all passed
