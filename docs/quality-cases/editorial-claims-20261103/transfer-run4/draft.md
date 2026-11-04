# 作者陈述（来源上下文（条件关系未解析）：DeepSeek V4 and V4.1 Vision run the ViT and aligner once per image, even when a call carries several images. This PR packs a call's images into shared passes through `forward_packed`, the path V4.1's encoder CUDA graphs already use. No new flag.）：将单次调用中的多张图片打包进共享路径 forward_packed，复用 V4.1 编码器 CUDA 图。

> 待语义评阅；程序检查通过不等于事实已核实。

标题依据：[^s1]

**定位：**作者陈述（来源上下文（条件关系未解析）：DeepSeek V4 and V4.1 Vision run the ViT and aligner once per image, even when a call carries several images.）：处理对象为 DeepSeek V4 和 V4.1 Vision 模型中的 ViT 和 aligner 组件。
作者陈述：原逻辑在_process_image_input 中逐图循环，新逻辑在 forward_packed 中合并执行。 [^s1][^s2]

**问题：**作者陈述（来源上下文（条件关系未解析）：DeepSeek V4 and V4.1 Vision run the ViT and aligner once per image, even when a call carries several images.）：旧路径下单次调用含多张图片时，ViT 和 aligner 需对每张图片单独运行一次。
作者陈述：原路径中每张图片都需独立承担内核启动开销。 [^s1][^s2]

**方法：**作者陈述（来源上下文（条件关系未解析）：DeepSeek V4 and V4.1 Vision run the ViT and aligner once per image, even when a call carries several images. This PR packs a call's images into shared passes through `forward_packed`, the path V4.1's encoder CUDA graphs already use. No new flag.）：通过 forward_packed 将多张图片打包进共享路径执行。
作者陈述（原文条件/范围：- **Scope.** Packing applies only to FlashAttention with two or more images.）：打包机制仅适用于 FlashAttention 且图片数量大于等于 2 的场景。 [^s1][^s3]

**实验结果：**作者报告的表格测量。以下仅展示该表首、末非汇总负载行的全部指标；不求平均，不推断序列间配对。
原文实验条件：## Validation
**Encoder.** H100, FlashAttention, real tower weights, random patches at VisionArena sizes. 54 multi-image calls, 3 rounds, shuffled call order, alternating arm order. [Benchmark script](https://gist.github.com/subhashpolisetti/0f74ea61d8c3dbd32d7e5ef49a235f85), which also produces the accuracy numbers below. ms is the median across calls and peak is the largest across calls, measured above the allocation just before the call.
An earlier run that kept all inputs on the GPU gave 1.79× and 1.47×.
【images per call=2】V4 ms：44.9 → 25.3 ms；V4 peak MiB：141 → 142 MiB；V4.1 ms：45.8 → 29.3 ms；V4.1 peak MiB：120 → 189 MiB
【images per call=32】V4 ms：723.7 → 340.1 ms；V4 peak MiB：144 → 506 MiB；V4.1 ms：734.3 → 425.9 ms；V4.1 peak MiB：190 → 670 MiB [^s4][^s5][^s6][^s7][^s8][^s9]

**适用范围：**【Claims】作者报告，- V4 serving VisionArena at concurrency 16 has about 21% lower median and p99 TTFT and 1.18× the throughput, with a 2-layer dummy language model. I did not measure the full model.
【Claims】作者报告，- Cost: peak encoder memory per call rises up to 5.4×, at most about 410 MiB on V4 and 520 MiB on V4.1. Multi-image output is no longer bit-identical to the per-image path.
【Validation】作者报告，**Accuracy.** Relative error against an FP32 per-image reference, on 3 multi-image calls per model built from 2 real photos. This is a small sample, and I did not compare generated text.
【Validation / Serving.** V4 config, H100, `--load-format dummy`, 2 language-model layers, no quantization, 0 failed requests. Values are main → PR, one value per server run. The first main server in each job started cold, so its throughput and p99 are left out.】作者报告，The 4-image gain depends on run order, so both results are shown. An earlier job showed 1 image at 47 ms on the PR against 41 / 39 ms on main. The last two rows are a rerun with a warmup and one-image runs on both sides of the 4-image run. They show no difference, so I read the earlier gap as run order.
【Details】作者报告，- **Scope.** Packing applies only to FlashAttention with two or more images. One image gains nothing from it, and I didn't measure other backends, so both keep the per-image path. `run_dp_sharded_vision_tower` and the graph manager's eager fallback are unchanged.
【Details】作者报告，- **Cap of 8 images per pass.** Without a cap, peak memory keeps growing with the call: uncapped V4 peaked about 1.7 GB higher at 32 images. With it, the increase levels off at about 0.4-0.5 GB. I didn't check how much of this the startup memory profile captures.
【Details】作者报告，- **Not tested.** Real-weights serving (the checkpoint is 167.8 GB), V4.1 serving, AMD (it shares the helper), multi-GPU. The new tests have only run on H100. [^s10][^s11][^s12][^s4][^s13][^s14][^s15][^s16][^s3][^s17][^s18]

**正确性检查：**【Validation】作者报告，accuracy：**Accuracy.** Relative error against an FP32 per-image reference, on 3 multi-image calls per model built from 2 real photos. This is a small sample, and I did not compare generated text.
【Validation】作者报告，other：The tests import the new helper, so they can't run on main. They compare packed and per-image output on seeded, distinct inputs, including across the 8-image boundary, and check that the packed path ran, the cap, one-image equality and no GPU<->CPU sync. The boundary test fails when the second pass reuses the first pass's patches:
以上仅为作者报告的有限范围检查，不能证明完整正确性；各分组结果不跨硬件或配置继承。 [^s4][^s13][^s19]

[^s1]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 3 行。

    > DeepSeek V4 and V4.1 Vision run the ViT and aligner once per image, even when a call carries several images. This PR packs a call's images into shared passes through `forward_packed`, the path V4.1's encoder CUDA graphs already use. No new flag.

[^s2]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 87 行。

    > `_process_image_input` loops over images, so each one pays for its own kernel launches through 32 blocks. `forward_packed` runs them together, with per-image attention through `cu_seqlens`.

[^s3]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 89 行。

    > - **Scope.** Packing applies only to FlashAttention with two or more images. One image gains nothing from it, and I didn't measure other backends, so both keep the per-image path. `run_dp_sharded_vision_tower` and the graph manager's eager fallback are unchanged.

[^s4]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 12 行。

    > ## Validation

[^s5]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 14 行。

    > **Encoder.** H100, FlashAttention, real tower weights, random patches at VisionArena sizes. 54 multi-image calls, 3 rounds, shuffled call order, alternating arm order. [Benchmark script](https://gist.github.com/subhashpolisetti/0f74ea61d8c3dbd32d7e5ef49a235f85), which also produces the accuracy numbers below. ms is the median across calls and peak is the largest across calls, measured above the allocation just before the call.

[^s6]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 25 行。

    > An earlier run that kept all inputs on the GPU gave 1.79× and 1.47×.

[^s7]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 18 行。

    > | 2 | 44.9 → 25.3 | 141 → 142 | 45.8 → 29.3 | 120 → 189 |

[^s8]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 16 行。

    > | images per call | V4 ms | V4 peak MiB | V4.1 ms | V4.1 peak MiB |

[^s9]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 22 行。

    > | 32 | 723.7 → 340.1 | 144 → 506 | 734.3 → 425.9 | 190 → 670 |

[^s10]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 5 行。

    > ## Claims

[^s11]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 8 行。

    > - V4 serving VisionArena at concurrency 16 has about 21% lower median and p99 TTFT and 1.18× the throughput, with a 2-layer dummy language model. I did not measure the full model.

[^s12]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 10 行。

    > - Cost: peak encoder memory per call rises up to 5.4×, at most about 410 MiB on V4 and 520 MiB on V4.1. Multi-image output is no longer bit-identical to the per-image path.

[^s13]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 27 行。

    > **Accuracy.** Relative error against an FP32 per-image reference, on 3 multi-image calls per model built from 2 real photos. This is a small sample, and I did not compare generated text.

[^s14]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 34 行。

    > **Serving.** V4 config, H100, `--load-format dummy`, 2 language-model layers, no quantization, 0 failed requests. Values are main → PR, one value per server run. The first main server in each job started cold, so its throughput and p99 are left out.

[^s15]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 44 行。

    > The 4-image gain depends on run order, so both results are shown. An earlier job showed 1 image at 47 ms on the PR against 41 / 39 ms on main. The last two rows are a rerun with a warmup and one-image runs on both sides of the 4-image run. They show no difference, so I read the earlier gap as run order.

[^s16]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 85 行。

    > ## Details

[^s17]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 90 行。

    > - **Cap of 8 images per pass.** Without a cap, peak memory keeps growing with the call: uncapped V4 peaked about 1.7 GB higher at 32 images. With it, the increase levels off at about 0.4-0.5 GB. I didn't check how much of this the startup memory profile captures.

[^s18]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 92 行。

    > - **Not tested.** Real-weights serving (the checkpoint is 167.8 GB), V4.1 serving, AMD (it shares the helper), multi-GPU. The new tests have only run on H100.

[^s19]: [pr_body](https://github.com/vllm-project/vllm/pull/65030)，原文第 52 行。

    > The tests import the new helper, so they can't run on main. They compare packed and per-image output on seeded, distinct inputs, including across the 8-image boundary, and check that the packed path ran, the cap, one-image equality and no GPU<->CPU sync. The boundary test fails when the second pass reuses the first pass's patches:
