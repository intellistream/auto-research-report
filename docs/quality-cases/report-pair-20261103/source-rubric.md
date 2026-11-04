# 八个冻结 PR 的来源事实评阅参考

环路前的来源事实评阅参考；后续逐命题核对初稿与环路稿，不是运行时规则或自动验收器。

Codex 对冻结 PR 正文的独立阅读；不是人工金标，也不是对 PR 作者实验结果的独立复现。

未读取模型输出、人工 report-content 或远程链接。本清单不写入模型提示词，不新增生产规则。

共 8 个 PR，96 条来源断言，138 处逐字引文；已核验全部正文 SHA-256。

引文行号均为 PR 正文内部行号；完整引文、字符区间及哈希见 [source-rubric.json](F:/博士工作/工作/vllm性能更新日报/research/2026-11-03-report-pair/source-rubric.json)。

- 以下事实均是冻结来源所陈述的内容。测试通过、测量结果与兼容性等保留作者报告的归因，不升级为独立确认。
- 每条记录的 source_spans 为该 PR 正文中的逐字引句；line_start/line_end 是正文内部从 1 开始的行号，不是外层 JSON 的行号。
- 关键误读示例只供人工比较，不参与模型提示词或生产校验。不得根据它们修改本轮样本、提示词或规则。
- 数值、单位、适用配置、实验版本及未测边界应成组理解；算子级或启动容量结果不能自动升级为端到端收益。

## 2026-10-28 · vllm-project/vllm #63819

[MRV2][Spec Decode] Close DFlash/DSpark and adaptive-verification JIT warmup gaps

来源：[PR](https://github.com/vllm-project/vllm/pull/63819)；归档版本：`2026-10-26T20:02:39Z`（`current-before-cutoff`）。

正文 SHA-256：`1ec0ad12fccb07a65b11e8b2fe66291a456b677a6f4ed481f9ec47250b379403`。

### 机制

- **M1** 针对 MRV2 speculative decode 暖机后仍在服务期间触发 JIT 的三个 Triton kernel；根因是来自实时 batch 的 constexpr 只在暖机中覆盖了少数取值。（L5–L5；L76–L80）
- **M2** _prepare_dflash_inputs_kernel 将动态 BLOCK_SIZE 改为固定 128，以可变 num_blocks 网格覆盖跨度；既消除按 prefill chunk 桶编译，也缓解 decode padding loop 以 8/16 元素步长遍历的性能问题。（L48–L48；L78–L78）
- **M3** _accumulate_kernel 的 BLOCK_R 改为从 max_num_reqs 一次计算；_refit_kernel 在 estimator warmup 中清空统计并执行 refit，不再等服务第 100 步首次触发。零统计使 Newton 步为零，系数不移动。（L79–L80）

### 数值与单位

- **N1** B300、CUPTI、CUDA graph、cold L2、k=7、sample-from-anchor、block-table stride 4096 的 _prepare_dflash_inputs_kernel 微基准：max reqs/tokens=256/8192 时 decode bs1 为 19.7→7.5 us、bs256 为 14.3→5.3 us；1024/16384 时分别 38.1→12.5 us、33.4→9.6 us。这是 kernel GPU time，不是整请求耗时。（L46–L57）
- **N2** 并非所有形状均加速：1024/16384 的 prefill 1×8192 为 13.0→13.1 us。固定 128 与 256 的差别约在 0.5 us 内；固定 512 在每行都更慢。（L54–L59）
- **N3** _accumulate_kernel 的固定 BLOCK_R=1024、num_warps=4 对 bs1–1024 的差异在约 4 us kernel 上的 ±0.5 us 噪声内；累积统计最大相对差 1.6e-7。被否决的固定 256 tiled loop 在 bs1024 可慢至 2×。（L61–L61）
- **N4** 作者报告 14 个测试通过；B300 MRV2 的两组服务验证未再观察到所列 kernel 的 runtime JIT，第二组限定为 these kernels。未进行 model eval。（L16–L21；L65–L72）

### 范围与验证边界

- **S1** 输入准备的验证输出 bitwise identical；estimator 统计仅有 FP32 求和顺序差异。暖机清空统计还会避免 dummy observations 进入首个真实 refit round，正文明确承认这是一个小的行为变化。（L12–L12；L61–L61；L80–L80）
- **S2** estimator 仅在启用 adaptive verification 且 drafter 没有 confidence head 时活跃；启用 enable_confidence_head 的 DSpark checkpoint 会禁用它。（L82–L82）
- **S3** _gumbel_sample_kernel 的非融合采样路径首次请求 JIT 缺口仍未解决；触发条件包括无 top-k/top-p、显式 seed 或 processed logprobs。（L89–L89）

### 易误读点

- **X1** 不能将约 3× decode kernel GPU-time 改善写成模型端到端吞吐提高 3×，也不能声称全部形状加速。（L9–L9；L46–L57）
- **X2** 不能写成 MRV2 全部 runtime JIT 已消除；应保留未覆盖 _gumbel_sample_kernel 的边界。（L21–L21；L89–L89）
- **X3** 不能把所有 estimator 行为说成逐位完全不变，或把源码层面检查当成已完成模型准确率评估。（L12–L12；L72–L72；L80–L80）

<details>
<summary>核对本条引用原文</summary>

**M1**

正文 L5–L5：

> Three Triton kernels on the MRV2 spec-decode path still JIT-compile during serving after warmup, triggering `Triton kernel JIT compilation during inference: ...` from the JIT monitor and a latency spike on that step (and a hard failure under `--jit-monitor-mode=error`). Seen while serving Muse-Spark-Open with a DSpark drafter; reproduced on small models.

正文 L76–L80：

> **Root cause.** Each kernel had a `tl.constexpr` derived from the live batch, and warmup only reaches a few of its values:
> 
> - `prepare_dflash_inputs` set `BLOCK_SIZE = min(256, next_power_of_2(max_query_len + num_query_per_req))`. Warmup prefill/decode steps are tiny, so 128/256 (and, depending on config, smaller buckets) first compile on a real prefill chunk. A fixed `BLOCK_SIZE` with a variable `num_blocks` grid covers every span with one variant. It also fixes a perf cliff: the padding loops at the end of the kernel stride by `BLOCK_SIZE`, so at decode (`BLOCK_SIZE` 8/16) they walked `max_num_tokens` in 8- or 16-element steps.
> - `_accumulate_kernel` used `BLOCK_R = max(256, next_power_of_2(num_reqs))`. Warmup reaches 256 and `max_num_seqs`, not the buckets in between. `BLOCK_R` is now computed once from `max_num_reqs`.
> - `_refit_kernel` runs every `REFIT_INTERVAL` (100) steps. `OnlineAcceptanceEstimator.warmup()`, called at the end of `warmup_kernels`, clears the per-round statistics and runs a refit. With zero statistics the Newton step is exactly zero, so the coefficients don't move. This also stops dummy warmup observations from leaking into the first real refit round, which is a small behavior change.

**M2**

正文 L48–L48：

> | max reqs / tokens | case | before (dynamic) | fixed 128 (this PR) | fixed 256 |

正文 L78–L78：

> - `prepare_dflash_inputs` set `BLOCK_SIZE = min(256, next_power_of_2(max_query_len + num_query_per_req))`. Warmup prefill/decode steps are tiny, so 128/256 (and, depending on config, smaller buckets) first compile on a real prefill chunk. A fixed `BLOCK_SIZE` with a variable `num_blocks` grid covers every span with one variant. It also fixes a perf cliff: the padding loops at the end of the kernel stride by `BLOCK_SIZE`, so at decode (`BLOCK_SIZE` 8/16) they walked `max_num_tokens` in 8- or 16-element steps.

**M3**

正文 L79–L80：

> - `_accumulate_kernel` used `BLOCK_R = max(256, next_power_of_2(num_reqs))`. Warmup reaches 256 and `max_num_seqs`, not the buckets in between. `BLOCK_R` is now computed once from `max_num_reqs`.
> - `_refit_kernel` runs every `REFIT_INTERVAL` (100) steps. `OnlineAcceptanceEstimator.warmup()`, called at the end of `warmup_kernels`, clears the per-round statistics and runs a refit. With zero statistics the Newton step is exactly zero, so the coefficients don't move. This also stops dummy warmup observations from leaking into the first real refit round, which is a small behavior change.

**N1**

正文 L46–L57：

> **Kernel GPU time, `_prepare_dflash_inputs_kernel`** (CUPTI, CUDA graph, cold L2, B300; k=7, sample-from-anchor, block-table stride 4096). All block-size policies produce bitwise-identical outputs on every case.
> 
> | max reqs / tokens | case | before (dynamic) | fixed 128 (this PR) | fixed 256 |
> |---|---|---:|---:|---:|
> | 256 / 8192 | decode bs1 | 19.7 us | 7.5 | 7.8 |
> | 256 / 8192 | decode bs256 | 14.3 | 5.3 | 5.6 |
> | 256 / 8192 | mixed 1x2048 + 63 decode | 6.8 | 6.3 | 6.8 |
> | 256 / 8192 | prefill 1x8192 | 8.0 | 7.7 | 7.9 |
> | 1024 / 16384 | decode bs1 | 38.1 | 12.5 | 12.6 |
> | 1024 / 16384 | decode bs256 | 33.4 | 9.6 | 10.1 |
> | 1024 / 16384 | mixed 1x2048 + 63 decode | 11.2 | 10.8 | 11.3 |
> | 1024 / 16384 | prefill 1x8192 | 13.0 | 13.1 | 12.9 |

**N2**

正文 L54–L59：

> | 1024 / 16384 | decode bs1 | 38.1 | 12.5 | 12.6 |
> | 1024 / 16384 | decode bs256 | 33.4 | 9.6 | 10.1 |
> | 1024 / 16384 | mixed 1x2048 + 63 decode | 11.2 | 10.8 | 11.3 |
> | 1024 / 16384 | prefill 1x8192 | 13.0 | 13.1 | 12.9 |
> 
> Fixed 512 was slower on every row. 128 vs 256 is within ~0.5 us.

**N3**

正文 L61–L61：

> **Kernel GPU time, `_accumulate_kernel`** (k=7, `max_num_reqs=1024`): pinning `BLOCK_R=1024, num_warps=4` is within run-to-run noise (~±0.5 us on a ~4 us kernel) of the old per-batch sizing for bs 1–1024; max relative difference in the accumulated statistics is 1.6e-7. A tiled loop over a fixed 256-wide block was also tried and rejected: up to 2x slower at bs 1024.

**N4**

正文 L16–L21：

> **End to end, `jit_monitor_verbose=True`, MRV2, B300** (repro script runs a battery of batch sizes / prompt lengths after warmup):
> 
> | Config | Runtime JIT before | Runtime JIT after |
> |---|---|---|
> | Qwen3-4B + `RedHatAI/Qwen3-4B-speculator.dspark`, k=7, prompts 5–3000 tokens | `_prepare_dflash_inputs_kernel` `BLOCK_SIZE=128`, `BLOCK_SIZE=256` | none |
> | Qwen3-8B + `z-lab/Qwen3-8B-DFlash-b16`, k=7, `enable_adaptive_verification`, `max_num_seqs=1024`, bs 1/200/300/600/1000, &gt;100 steps | `_refit_kernel`, `_accumulate_kernel` `BLOCK_R=512` (bs=300) | none from these kernels |

正文 L65–L72：

> ```bash
> .venv/bin/python -m pytest tests/v1/spec_decode/test_acceptance_estimator.py tests/v1/spec_decode/test_dflash_prepare_inputs.py -q
> # 14 passed
> ```
> 
> The two new compile-count tests fail on `main` and pass with this PR. `test_warmup_covers_every_batch_size_and_the_refit` also fails when only the `BLOCK_R` fix is reverted.
> 
> No model evals: the DFlash prep outputs are bitwise identical, and the estimator change only reorders an fp32 reduction.

**S1**

正文 L12–L12：

> - No output changes: `prepare_dflash_inputs` outputs are bitwise identical; estimator statistics differ only by fp32 summation order.

正文 L61–L61：

> **Kernel GPU time, `_accumulate_kernel`** (k=7, `max_num_reqs=1024`): pinning `BLOCK_R=1024, num_warps=4` is within run-to-run noise (~±0.5 us on a ~4 us kernel) of the old per-batch sizing for bs 1–1024; max relative difference in the accumulated statistics is 1.6e-7. A tiled loop over a fixed 256-wide block was also tried and rejected: up to 2x slower at bs 1024.

正文 L80–L80：

> - `_refit_kernel` runs every `REFIT_INTERVAL` (100) steps. `OnlineAcceptanceEstimator.warmup()`, called at the end of `warmup_kernels`, clears the per-round statistics and runs a refit. With zero statistics the Newton step is exactly zero, so the coefficients don't move. This also stops dummy warmup observations from leaking into the first real refit round, which is a small behavior change.

**S2**

正文 L82–L82：

> **Scope.** The estimator is only active with adaptive verification and a drafter without a confidence head (e.g. DFlash). DSpark checkpoints with `enable_confidence_head` disable it.

**S3**

正文 L89–L89：

> **Known remaining gap, not addressed here.** `_gumbel_sample_kernel` (main sampler, `APPLY_TEMPERATURE=False, IS_DRAFTING=False`) still JITs on the first request that takes the non-fused sampling path: no top-k/top-p, or explicit seed, or processed logprobs. Warmup's sampled pass uses top-k/top-p, so it takes the fused FlashInfer sampler path, and its other pass is greedy.

**X1**

正文 L9–L9：

> - `_prepare_dflash_inputs_kernel` (DFlash/DSpark) compiles once instead of once per power-of-two prefill chunk bucket; decode-time kernel GPU time drops ~3x as a side effect.

正文 L46–L57：

> **Kernel GPU time, `_prepare_dflash_inputs_kernel`** (CUPTI, CUDA graph, cold L2, B300; k=7, sample-from-anchor, block-table stride 4096). All block-size policies produce bitwise-identical outputs on every case.
> 
> | max reqs / tokens | case | before (dynamic) | fixed 128 (this PR) | fixed 256 |
> |---|---|---:|---:|---:|
> | 256 / 8192 | decode bs1 | 19.7 us | 7.5 | 7.8 |
> | 256 / 8192 | decode bs256 | 14.3 | 5.3 | 5.6 |
> | 256 / 8192 | mixed 1x2048 + 63 decode | 6.8 | 6.3 | 6.8 |
> | 256 / 8192 | prefill 1x8192 | 8.0 | 7.7 | 7.9 |
> | 1024 / 16384 | decode bs1 | 38.1 | 12.5 | 12.6 |
> | 1024 / 16384 | decode bs256 | 33.4 | 9.6 | 10.1 |
> | 1024 / 16384 | mixed 1x2048 + 63 decode | 11.2 | 10.8 | 11.3 |
> | 1024 / 16384 | prefill 1x8192 | 13.0 | 13.1 | 12.9 |

**X2**

正文 L21–L21：

> | Qwen3-8B + `z-lab/Qwen3-8B-DFlash-b16`, k=7, `enable_adaptive_verification`, `max_num_seqs=1024`, bs 1/200/300/600/1000, &gt;100 steps | `_refit_kernel`, `_accumulate_kernel` `BLOCK_R=512` (bs=300) | none from these kernels |

正文 L89–L89：

> **Known remaining gap, not addressed here.** `_gumbel_sample_kernel` (main sampler, `APPLY_TEMPERATURE=False, IS_DRAFTING=False`) still JITs on the first request that takes the non-fused sampling path: no top-k/top-p, or explicit seed, or processed logprobs. Warmup's sampled pass uses top-k/top-p, so it takes the fused FlashInfer sampler path, and its other pass is greedy.

**X3**

正文 L12–L12：

> - No output changes: `prepare_dflash_inputs` outputs are bitwise identical; estimator statistics differ only by fp32 summation order.

正文 L72–L72：

> No model evals: the DFlash prep outputs are bitwise identical, and the estimator change only reorders an fp32 reduction.

正文 L80–L80：

> - `_refit_kernel` runs every `REFIT_INTERVAL` (100) steps. `OnlineAcceptanceEstimator.warmup()`, called at the end of `warmup_kernels`, clears the per-round statistics and runs a refit. With zero statistics the Newton step is exactly zero, so the coefficients don't move. This also stops dummy warmup observations from leaking into the first real refit round, which is a small behavior change.

</details>


## 2026-10-28 · vllm-project/vllm #64109

[Core][Spec Decode] Back only the tail of DFlash/DSpark sliding-window drafter KV

来源：[PR](https://github.com/vllm-project/vllm/pull/64109)；归档版本：`2026-10-27T23:58:30Z`（`current-before-cutoff`）。

正文 SHA-256：`d2c92ec26b9eacc4f213b3695d89c4a52c6d1d35978f97630e8551608ea2e006`。

### 机制

- **M1** DFlash/DSpark drafter 的 sliding-window KV 不必像 target SWA 一样为整个 prefill chunk 分配块：drafter context KV 来自同位置 target hidden state 投影，draft attention 只运行于最后一个 target token 之后。分配仅为尾部实际需要的块提供后备。（L3–L15）
- **M2** 新增 DFlashSlidingWindowSpec，tail_tokens=sliding_window+num_speculative_tokens×max_in_flight_steps。lookahead 在 T 之上，由 allocation 和 admission cap 覆盖，而不是并入 tail。（L19–L23）
- **M3** allocation 令 tail 以下块为空；frees、首次分配和 connector load 按普通滑窗保留 processed tokens 以下的 sliding_window−1 个 token。cache hit 只要求请求末端窗口中的 drafter KV；分组与 page padding 不变，也无独立 pool。（L13–L15；L24–L37）

### 数值与单位

- **N1** GB300 单卡/臂、Qwen3.8-27B BF16+DSpark、5 个滑窗层且 window=2048、K=7、MRV2、prefix caching on、max-model-len=32768：0.9 util 的启动 KV tokens 1,256,723→1,390,712（+10.7%）；32K 标称 max concurrency 38.35×→42.44×。（L73–L81）
- **N2** 24 GiB KV 上限时启动 KV tokens 164,602→182,151（+10.7%）；probe 两臂实际均最多 11 个运行请求，KV usage 约 0.99，吞吐、preemption 与 hit rate 在运行间噪声内，因此该 probe 没有显示运行时增益。（L82–L82；L91–L93）
- **N3** 0.9 util 的三次 probe output tok/s：main 491.5/493.7/496.7，PR 500.3/497.0/499.9；prefix-cache hit rate 均为 0.4535。负载为 8K shared prefix+8K random input、256 output tokens、256 prompts、concurrency64。（L85–L88）
- **N4** CPU tests/v1/core 结果为 1223 passed、5 failed、4 errors，正文称相同环境的 main 也有这 9 个失败/错误；不能概括成全套测试通过。（L70–L72）

### 范围与验证边界

- **S1** 仅 MRV2 下 dflash/dspark drafter 自己的 SlidingWindowSpec 层；V1 保留普通 spec，因为其 kernel 会把空块位置写到 block0。target SWA、full-attention draft、SlidingWindowMLASpec、EAGLE/MTP 及无滑窗 drafter 均不在修改范围。（L30–L35）
- **S2** GPU A/B 测的是首个 commit 的 window+K+128 tail；当前 tail 与后续 frees/loads/hits 切换后没有重新跑 GPU。后续 admission bound 降低在此配置下不足一个 832-token block；不能称当前精确代码树得到全部 GPU 数值验证。（L75–L76）
- **S3** 两臂均为 15 groups、block size832；启动容量数字来自较小的 per-request reservation，而非重新分组或减少 page padding。（L91–L91）
- **S4** 作者用 GSM8K 作为端到端检查；两臂 mean acceptance length 仅 1.10–1.13，而 model card 数值为 5.74。低 acceptance 原因未调查，且相同低 acceptance 本身不能证明 drafter KV 未损坏。（L83–L84；L93–L93）

### 易误读点

- **X1** 不能把 +10.7% KV tokens 写成 +10.7% throughput、实际并发或端到端加速；还要保留固定 24 GiB probe 没有运行时增益。（L80–L82；L91–L93）
- **X2** 不能把所有分配/frees/connector loads 都说成 tail-sized；首次分配与 load 必须保持 window 规则，connector 传输本身无需改动。（L24–L37）
- **X3** 不能将 GPU 首 commit 实验直接归因于最后一次 tail/frees/hits 修订，或将 startup max-concurrency 数字当成测得的同时在跑请求数。（L76–L81；L92–L92）

<details>
<summary>核对本条引用原文</summary>

**M1**

正文 L3–L15：

> A DFlash or DSpark drafter's sliding-window layers get a plain `SlidingWindowSpec`, so their KV is managed like a target SWA layer's:
> 
> - every prefill chunk allocates drafter blocks for the whole chunk;
> - the per-request reservation (`max_admission_blocks_per_request`, which also sizes the startup check) grows with `max_num_batched_tokens`;
> - a prefix hit at `h` needs the drafter's window before `h` cached.
> 
> None of that is needed for these drafters. Their context KV at a position is a projection of the target's hidden state at that position, and draft attention only runs past the last target token. So:
> 
> - an allocation whose target tokens end at `T` only needs drafter blocks from `T - tail_tokens` on. `T` counts drafts still in flight, which is what the margin over the window is for;
> - once nothing is in flight (processed tokens, a request's first allocation, a hit lookup), the window is enough, as for plain sliding window;
> - a hit at `h` for a request of `L` tokens only needs cached drafter blocks in `[L - sliding_window + 1, h)`. Lower blocks are never read, and the target prefill from `h` rewrites the drafter context KV for the rest.
> 
> Related: RFC #59117 reports the pool collapse a DFlash drafter causes on hybrid models. This PR addresses one of the effects it measures, the per-request drafter block demand. It does not change grouping or page padding, and needs no separate pool.

**M2**

正文 L19–L23：

> - **`DFlashSlidingWindowSpec(SlidingWindowSpec)`** adds three fields: `num_speculative_tokens`, `max_in_flight_steps` and `num_lookahead_tokens`.
>   - Its `tail_tokens` is `sliding_window + num_speculative_tokens * max_in_flight_steps`. An allocation's target-token end `T` counts the drafts of every step in flight; if all of them are rejected, the next draft step still reads only the window below the accepted tokens.
>   - Lookahead slots sit above `T`, so they are covered by the allocation itself and by the admission cap, not by the tail.
> 
>   Its `max_admission_blocks_per_request` is the smaller of the sliding-window bound and the processed prefix's window plus one tail per in-flight step. The startup reservation and the admission gate therefore stop scaling with chunk size.

**M3**

正文 L13–L15：

> - a hit at `h` for a request of `L` tokens only needs cached drafter blocks in `[L - sliding_window + 1, h)`. Lower blocks are never read, and the target prefill from `h` rewrites the drafter context KV for the rest.
> 
> Related: RFC #59117 reports the pool collapse a DFlash drafter causes on hybrid models. This PR addresses one of the effects it measures, the per-request drafter block demand. It does not change grouping or page padding, and needs no separate pool.

正文 L24–L37：

> - **`DFlashSlidingWindowManager`**:
>   - allocations leave the blocks below the tail null;
>   - frees and first allocations (prefix hits, KV-connector loads) keep the plain sliding-window rule, `sliding_window - 1` tokens below the processed ones. They see no drafts in flight;
>   - frees walk past the null runs between earlier tails;
>   - `find_longest_cache_hit` takes `num_request_tokens` and requires cached blocks only in the window before the request end.
> - **`HybridKVCacheCoordinator`** passes `num_request_tokens = max_cache_hit_length + 1` to DFlash groups. Underestimating it only asks for more cached blocks.
> - **`get_global_kv_cache_groups`** gives the spec to a `dflash`/`dspark` drafter's own `SlidingWindowSpec` layers (`spec.is_draft`), only on Model Runner V2.
>   - MRV2's DFlash/DSpark context-KV writer already maps positions whose block is null to `PAD_SLOT_ID`. The V1 kernel would write them into block 0, so the V1 runner keeps the plain spec.
>   - Target SWA layers, full-attention draft layers and `SlidingWindowMLASpec` drafts are unchanged.
> - **Promotion to full attention** (hybrid manager disabled, or page sizes that cannot be unified) drops the new fields.
> 
> There is no change for EAGLE/MTP drafters, and none when no drafter layer is sliding-window.
> 
> **KV connectors need no change.** A load is a first allocation, so the drafter group holds the same blocks as plain sliding window, and a connector that moves the window (NIXL, Mooncake, MoRIIO, offloading) fills every block it holds. A tail-sized load would instead leave the blocks below the window unfilled but cached, and sizing the exchange by each side's tail would make prefill and decode lists differ whenever their in-flight steps differ.

**N1**

正文 L73–L81：

> - GPU A/B on rack4, one GB300 per arm, three runs:
>   - **Setup:** `Qwen/Qwen3.8-27B` (BF16) with `RedHatAI/Qwen3.8-27B-speculator.dspark` (5 sliding-window layers, window 2048), `method: dspark`, K = 7, MRV2, prefix caching on, `--max-model-len 32768`.
>   - **Arms:** both run upstream's precompiled wheel for the base commit `eaf1627c0`. Main uses the wheel's own Python; this PR swaps in the branch's Python files.
>   - **Tail:** measured on the first commit, where `tail_tokens` was `window + K + 128`. The current tail, `window + K × in-flight steps`, is shorter. The later switch of frees, loads and hits to the window lowers the admission bound by at most `K × steps + 1` tokens, under one 832-token block here; it was not rerun on GPU.
> 
>   | | main | this PR |
>   |---|---|---|
>   | KV cache tokens at `--gpu-memory-utilization 0.9` | 1,256,723 | 1,390,712 (+10.7%) |
>   | Max concurrency at 32K tokens | 38.35x | 42.44x |

**N2**

正文 L82–L82：

>   | KV cache tokens with `--kv-cache-memory-bytes` 24 GiB | 164,602 | 182,151 (+10.7%) |

正文 L91–L93：

>   - Grouping is unchanged: 15 groups with block size 832 in both arms. The gain comes from the drafter group's smaller per-request reservation (`max_admission_blocks_per_request`), which feeds the startup KV capacity and max-concurrency figures.
>   - Under the 24 GiB cap both arms peak at 11 running requests in the probe, at about 0.99 KV usage. Throughput, preemptions and hit rate stay within run-to-run noise, so this probe shows no runtime gain.
>   - Mean acceptance length is 1.10–1.13 in both arms for this pair, against the 5.74 on math that the drafter's model card reports. That is the same on main, so acceptance cannot show drafter-KV corruption here; GSM8K accuracy is the end-to-end check. I have not looked into why acceptance is low.

**N3**

正文 L85–L88：

>   | Probe output tok/s at 0.9 util (3 runs) | 491.5 / 493.7 / 496.7 | 500.3 / 497.0 / 499.9 |
>   | Probe prefix-cache hit rate | 0.4535 | 0.4535 |
> 
>   The probe is `vllm bench serve` with an 8K shared prefix plus 8K random input, 256 output tokens, 256 prompts at concurrency 64.

**N4**

正文 L70–L72：

> - The new tests pass. With the previous commit's tail-based frees and hits, 9 of the 15 manager and prefix-caching tests fail.
> - `tests/v1/core` on CPU: 1223 passed, 5 failed, 4 errors. The same 9 fail on main's code in this environment: the engine-starting e2e tests (no GPU, no `vllm` CLI) and 4 `test_scheduler.py` cases.
> - `pre-commit` on the changed files: passed (ruff, mypy, typos, …).

**S1**

正文 L30–L35：

> - **`get_global_kv_cache_groups`** gives the spec to a `dflash`/`dspark` drafter's own `SlidingWindowSpec` layers (`spec.is_draft`), only on Model Runner V2.
>   - MRV2's DFlash/DSpark context-KV writer already maps positions whose block is null to `PAD_SLOT_ID`. The V1 kernel would write them into block 0, so the V1 runner keeps the plain spec.
>   - Target SWA layers, full-attention draft layers and `SlidingWindowMLASpec` drafts are unchanged.
> - **Promotion to full attention** (hybrid manager disabled, or page sizes that cannot be unified) drops the new fields.
> 
> There is no change for EAGLE/MTP drafters, and none when no drafter layer is sliding-window.

**S2**

正文 L75–L76：

>   - **Arms:** both run upstream's precompiled wheel for the base commit `eaf1627c0`. Main uses the wheel's own Python; this PR swaps in the branch's Python files.
>   - **Tail:** measured on the first commit, where `tail_tokens` was `window + K + 128`. The current tail, `window + K × in-flight steps`, is shorter. The later switch of frees, loads and hits to the window lowers the admission bound by at most `K × steps + 1` tokens, under one 832-token block here; it was not rerun on GPU.

**S3**

正文 L91–L91：

>   - Grouping is unchanged: 15 groups with block size 832 in both arms. The gain comes from the drafter group's smaller per-request reservation (`max_admission_blocks_per_request`), which feeds the startup KV capacity and max-concurrency figures.

**S4**

正文 L83–L84：

>   | GSM8K 5-shot greedy, flexible, cold → warm | 0.9318 → 0.9325 | 0.9310 → 0.9310 |
>   | GSM8K chat 0-shot, flexible, cold → warm (2 runs) | 0.8658 → 0.8650, 0.8658 → 0.8658 | 0.8650 → 0.8666, 0.8620 → 0.8658 |

正文 L93–L93：

>   - Mean acceptance length is 1.10–1.13 in both arms for this pair, against the 5.74 on math that the drafter's model card reports. That is the same on main, so acceptance cannot show drafter-KV corruption here; GSM8K accuracy is the end-to-end check. I have not looked into why acceptance is low.

**X1**

正文 L80–L82：

>   | KV cache tokens at `--gpu-memory-utilization 0.9` | 1,256,723 | 1,390,712 (+10.7%) |
>   | Max concurrency at 32K tokens | 38.35x | 42.44x |
>   | KV cache tokens with `--kv-cache-memory-bytes` 24 GiB | 164,602 | 182,151 (+10.7%) |

正文 L91–L93：

>   - Grouping is unchanged: 15 groups with block size 832 in both arms. The gain comes from the drafter group's smaller per-request reservation (`max_admission_blocks_per_request`), which feeds the startup KV capacity and max-concurrency figures.
>   - Under the 24 GiB cap both arms peak at 11 running requests in the probe, at about 0.99 KV usage. Throughput, preemptions and hit rate stay within run-to-run noise, so this probe shows no runtime gain.
>   - Mean acceptance length is 1.10–1.13 in both arms for this pair, against the 5.74 on math that the drafter's model card reports. That is the same on main, so acceptance cannot show drafter-KV corruption here; GSM8K accuracy is the end-to-end check. I have not looked into why acceptance is low.

**X2**

正文 L24–L37：

> - **`DFlashSlidingWindowManager`**:
>   - allocations leave the blocks below the tail null;
>   - frees and first allocations (prefix hits, KV-connector loads) keep the plain sliding-window rule, `sliding_window - 1` tokens below the processed ones. They see no drafts in flight;
>   - frees walk past the null runs between earlier tails;
>   - `find_longest_cache_hit` takes `num_request_tokens` and requires cached blocks only in the window before the request end.
> - **`HybridKVCacheCoordinator`** passes `num_request_tokens = max_cache_hit_length + 1` to DFlash groups. Underestimating it only asks for more cached blocks.
> - **`get_global_kv_cache_groups`** gives the spec to a `dflash`/`dspark` drafter's own `SlidingWindowSpec` layers (`spec.is_draft`), only on Model Runner V2.
>   - MRV2's DFlash/DSpark context-KV writer already maps positions whose block is null to `PAD_SLOT_ID`. The V1 kernel would write them into block 0, so the V1 runner keeps the plain spec.
>   - Target SWA layers, full-attention draft layers and `SlidingWindowMLASpec` drafts are unchanged.
> - **Promotion to full attention** (hybrid manager disabled, or page sizes that cannot be unified) drops the new fields.
> 
> There is no change for EAGLE/MTP drafters, and none when no drafter layer is sliding-window.
> 
> **KV connectors need no change.** A load is a first allocation, so the drafter group holds the same blocks as plain sliding window, and a connector that moves the window (NIXL, Mooncake, MoRIIO, offloading) fills every block it holds. A tail-sized load would instead leave the blocks below the window unfilled but cached, and sizing the exchange by each side's tail would make prefill and decode lists differ whenever their in-flight steps differ.

**X3**

正文 L76–L81：

>   - **Tail:** measured on the first commit, where `tail_tokens` was `window + K + 128`. The current tail, `window + K × in-flight steps`, is shorter. The later switch of frees, loads and hits to the window lowers the admission bound by at most `K × steps + 1` tokens, under one 832-token block here; it was not rerun on GPU.
> 
>   | | main | this PR |
>   |---|---|---|
>   | KV cache tokens at `--gpu-memory-utilization 0.9` | 1,256,723 | 1,390,712 (+10.7%) |
>   | Max concurrency at 32K tokens | 38.35x | 42.44x |

正文 L92–L92：

>   - Under the 24 GiB cap both arms peak at 11 running requests in the probe, at about 0.99 KV usage. Throughput, preemptions and hit rate stay within run-to-run noise, so this probe shows no runtime gain.

</details>


## 2026-10-28 · vllm-project/vllm-ascend #19304

[Feature] Enable fused RMSNorm+cast capability for Atlas A2

来源：[PR](https://github.com/vllm-project/vllm-ascend/pull/19304)；归档版本：`2026-10-27T09:33:58Z`（`current-before-cutoff`）。

正文 SHA-256：`1efce9e0ea74c599b65c3408c0f0e51913cb34494770f3fbdb1b76fa40341ff0`。

### 机制

- **M1** 在 Atlas A2 hardware profile 暴露 RMS_NORM_CAST capability，使 A2 使用已有 npu_rms_norm_cast；kernel 已有 ascend910b 构建产物，此前 capability 限于 A3。此 PR 不修改 kernel 源码。（L3–L9；L16–L23）
- **M2** 替代路径是 RMSNorm 后 .float() 两个 kernel，并将归一化后的 BF16 张量经 HBM 往返。DSV4.1 的 MoE router 使用 FP32 normalized hidden state，因而该 fallback 每层运行一次。（L7–L12）

### 数值与单位

- **N1** Atlas800 A2/910B4（32 GB HBM）、CANN9.1.0、torch2.10.0+cpu、torch_npu2.10.0.post4；hidden5120、BF16。eager fused/fallback：T1 为 0.045/0.088 ms，T256 为 0.048/0.091 ms，T4096 为 0.269/0.281 ms。（L27–L37）
- **N2** 相同微基准 ACL graph fused/fallback：T1 为 0.0125/0.0123 ms，T256 为 0.0281/0.0324 ms，T4096 为 0.2795/0.3086 ms。作者归纳 T1 在噪声内持平、T256 约15%、T4096 约10%。（L33–L41）
- **N3** 原硬件 profile UT 12 passed；910B4 算子测试 8 passed，覆盖 FP16/BF16、hidden7168、T1/16/128 与 NPU graph。精确匹配断言 rtol=0、atol=0 针对融合 FP32 输出和规范化输出 .float() 的一致性。（L43–L50）

### 范围与验证边界

- **S1** gamma 与 x 必须同 dtype；模型 RMSNorm weight 为 BF16，因此该 A2 路径适用。FP32 gamma 路径必须转换或保留 fallback；custom ops 启用时 A2 dispatcher 才期待融合算子。（L20–L21；L54–L59）
- **S2** 更新 main 后格式检查及 17 个 CPU case 通过，使用临时 import isolation。较早 A2 算子结果先于该更新，此后没有新 NPU run。Dynamo 的本地 PyTorch2.7.0 失败也在未修改 main 复现。（L63–L77）
- **S3** 文中是算子级性能与一致性验证；DSV4.1 全模型验证仍要求文档所述 4-node A2 pool，不据此声称完成全模型端到端评估。（L30–L31；L79–L84）

### 易误读点

- **X1** 不能称新写了融合 kernel，也不能将小 T eager 约1.9×写成 DSV4.1 整模型加速。（L23–L23；L39–L40；L57–L59）
- **X2** 不能称 graph 模式所有 T 都变快；T1 的 fused 数字略高于 fallback，来源结论为噪声内持平。（L35–L40）
- **X3** 不能将更新 main 后的 CPU/static 检查描述成重新完成了 NPU 或全模型验证。（L70–L84）

<details>
<summary>核对本条引用原文</summary>

**M1**

正文 L3–L9：

> Enable the existing fused `npu_rms_norm_cast` operator on Atlas A2 by exposing
> `HardwareCapability.RMS_NORM_CAST` in the A2 hardware profile.
> 
> The kernel already has `ascend910b` build artifacts (`csrc/moe/rms_norm_cast`),
> but the capability was A3-only. As a result, A2 used the fallback
> `RMSNorm` + `.float()`, which runs two kernels and round-trips the normalized
> BF16 tensor through HBM.

正文 L16–L23：

> - `vllm_ascend/device/hardware_profile.py`: add `RMS_NORM_CAST` to the A2
>   capability set and update the capability comment.
> - `tests/ut/device/test_hardware_profile.py`: update the expected A2 capability
>   set.
> - `tests/ut/device/test_device_op.py`: expect the fused operator on A2 when
>   custom ops are enabled.
> 
> No kernel source changes.

**M2**

正文 L7–L12：

> but the capability was A3-only. As a result, A2 used the fallback
> `RMSNorm` + `.float()`, which runs two kernels and round-trips the normalized
> BF16 tensor through HBM.
> 
> DSV4.1 consumes the FP32 normalized hidden state as the MoE router input
> (`DeepseekV41DecoderLayer.rms_norm_cast`), so this fallback runs once per layer.

**N1**

正文 L27–L37：

> Hardware: Atlas 800 A2 / 910B4 (32 GB HBM), CANN 9.1.0, torch 2.10.0+cpu,
> torch_npu 2.10.0.post4.
> 
> Microbenchmark, hidden=5120, BF16 (fused `npu_rms_norm_cast` vs
> `npu_rms_norm(...).float()`):
> 
> | tokens | eager fused | eager fallback | ACL graph fused | ACL graph fallback |
> |---:|---:|---:|---:|---:|
> | 1 | 0.045 ms | 0.088 ms | 0.0125 ms | 0.0123 ms |
> | 256 | 0.048 ms | 0.091 ms | 0.0281 ms | 0.0324 ms |
> | 4096 | 0.269 ms | 0.281 ms | 0.2795 ms | 0.3086 ms |

**N2**

正文 L33–L41：

> | tokens | eager fused | eager fallback | ACL graph fused | ACL graph fallback |
> |---:|---:|---:|---:|---:|
> | 1 | 0.045 ms | 0.088 ms | 0.0125 ms | 0.0123 ms |
> | 256 | 0.048 ms | 0.091 ms | 0.0281 ms | 0.0324 ms |
> | 4096 | 0.269 ms | 0.281 ms | 0.2795 ms | 0.3086 ms |
> 
> - Eager: ~1.9x at small T, ~1.05x at T=4096.
> - ACL graph: T=1 is neutral (within noise); ~15% at T=256 and ~10% at T=4096.
> - The op is ACL-graph capturable.

**N3**

正文 L43–L50：

> Operator consistency:
> 
> - `pytest tests/ut/device/test_hardware_profile.py -q` -&gt; 12 passed.
> - `pytest tests/e2e/nightly/single_node/ops/singlecard_ops/test_rms_norm_cast.py -q`
>   -&gt; 8 passed on 910B4 (FP16/BF16, hidden=7168, T=1/16/128, including the NPU
>   graph test).
> - The fused FP32 output matches `npu_rms_norm(...).float()` exactly; the
>   existing e2e test asserts `actual_fp32 == actual.float()` with rtol=0/atol=0.

**S1**

正文 L20–L21：

> - `tests/ut/device/test_device_op.py`: expect the fused operator on A2 when
>   custom ops are enabled.

正文 L54–L59：

> - `npu_rms_norm_cast` requires `gamma` to have the same dtype as `x`; the
>   model RMSNorm weight is BF16, so the A2 path is valid. FP32 gamma paths must
>   cast or keep the fallback.
> - This PR only changes the capability gate; it does not touch the kernel.
> - The e2e coverage already exercises the fused op directly; this PR makes the
>   model path use it on A2.

**S2**

正文 L63–L77：

> The branch was updated onto main `06aac4532`. The sampling
> cleanup in #19393 removed `NPU_TOP_K_TOP_P`; this PR preserves that removal
> and adds only `RMS_NORM_CAST` to the A2 capability set and its test expectation.
> 
> - The CI checkout's `git rebase BASE_SHA` command passed locally. A forced
>   replay of the commit also passed and produced the same file tree.
> - Full `bash format.sh ci` passed.
> - 17 CPU cases for hardware profiles and RMSNorm dispatch passed with temporary
>   import isolation for the unavailable vLLM/CANN dependencies. The three Python feature
>   files are unchanged from that validation.
> - The Dynamo test fails on the local PyTorch 2.7.0 runtime because it cannot
>   trace `frozenset.__contains__`. The same failure was reproduced against
>   unmodified main; this PR does not change that path.
> - The earlier A2 operator results above predate this update. No kernel code was
>   changed and no new NPU run was performed.

**S3**

正文 L30–L31：

> Microbenchmark, hidden=5120, BF16 (fused `npu_rms_norm_cast` vs
> `npu_rms_norm(...).float()`):

正文 L79–L84：

> ## Test plan
> 
> - CI unit tests.
> - A2 e2e `test_rms_norm_cast`.
> - DSV4.1 op-level tests on A2 (full-model validation requires the documented
>   4-node A2 pool).

**X1**

正文 L23–L23：

> No kernel source changes.

正文 L39–L40：

> - Eager: ~1.9x at small T, ~1.05x at T=4096.
> - ACL graph: T=1 is neutral (within noise); ~15% at T=256 and ~10% at T=4096.

正文 L57–L59：

> - This PR only changes the capability gate; it does not touch the kernel.
> - The e2e coverage already exercises the fused op directly; this PR makes the
>   model path use it on A2.

**X2**

正文 L35–L40：

> | 1 | 0.045 ms | 0.088 ms | 0.0125 ms | 0.0123 ms |
> | 256 | 0.048 ms | 0.091 ms | 0.0281 ms | 0.0324 ms |
> | 4096 | 0.269 ms | 0.281 ms | 0.2795 ms | 0.3086 ms |
> 
> - Eager: ~1.9x at small T, ~1.05x at T=4096.
> - ACL graph: T=1 is neutral (within noise); ~15% at T=256 and ~10% at T=4096.

**X3**

正文 L70–L84：

> - 17 CPU cases for hardware profiles and RMSNorm dispatch passed with temporary
>   import isolation for the unavailable vLLM/CANN dependencies. The three Python feature
>   files are unchanged from that validation.
> - The Dynamo test fails on the local PyTorch 2.7.0 runtime because it cannot
>   trace `frozenset.__contains__`. The same failure was reproduced against
>   unmodified main; this PR does not change that path.
> - The earlier A2 operator results above predate this update. No kernel code was
>   changed and no new NPU run was performed.
> 
> ## Test plan
> 
> - CI unit tests.
> - A2 e2e `test_rms_norm_cast`.
> - DSV4.1 op-level tests on A2 (full-model validation requires the documented
>   4-node A2 pool).

</details>


## 2026-10-28 · vllm-project/vllm-ascend #19472

[Feature][KV Pool] Support Mooncake SSD prefetch on exist

来源：[PR](https://github.com/vllm-project/vllm-ascend/pull/19472)；归档版本：`2026-10-28T01:45:13Z`（`current-before-cutoff`）。

正文 SHA-256：`f4a99d897705cd29f3407104b078673465711d71185b7c4e364bc20824984f32`。

### 机制

- **M1** 可选的 SSD→DRAM 预取发生在 exist probe：enable_ssd_prefetch=true 时 batch_is_exist 传入 ExistOptions(prefetch_to_memory=True)，让 Mooncake 在缓存探测时把 SSD-only object 提升到 DRAM，使后续 get 从 DRAM 服务。（L3–L3）
- **M2** 解析 enable_ssd_prefetch、ssd_prefetch_cooldown_sec、ssd_prefetch_dedup_ttl_sec；只有显式设置的 throttle knob 才转发 store.setup。转发 knob 时走 config-dict overload，store 因此拥有自己的 TransferEngine，而非共享 global engine。（L5–L8）

### 数值与单位

- **N1** 未显式设置时保留 Mooncake 默认值：5 s backoff、30 s dedup TTL；这些是节流默认值，不是 TTFT 或预取时延。（L5–L5）
- **N2** 作者报告 148 个 unit tests 通过，覆盖配置默认/set/null、能力探测、prefetch resolve、两种 setup 路径及 engine ownership、带/不带预取选项的 exists 调用。（L16–L20）
- **N3** 正文只陈述在 Ascend A2 和 Mooncake PR head 上做了 TTFT A/B 与 SSD-offload smoke，证据放在 Mooncake PR；冻结正文没有提供 TTFT、吞吐或带宽的具体数值。（L22–L22）

### 范围与验证边界

- **S1** 行为仅在 enable_ssd_prefetch=true 且 Mooncake build 兼容时改变；默认全部关闭。老版本没有 ExistOptions 时，warning 后禁用预取，不是初始化失败。（L6–L6；L12–L12）
- **S2** 这是 exist 查询上的可选预取集成；设计与更完整实验引用外部 Mooncake PR，本清单未打开该链接，不能补充其未出现在冻结正文中的实验结果。（L3–L3；L22–L22）

### 易误读点

- **X1** 不能写成默认启用 SSD 预取、无需兼容性前提，或旧 Mooncake 会被强制要求升级才能初始化。（L6–L6；L12–L12）
- **X2** 不能把5秒/30秒写成模型性能收益，也不能编造 TTFT 改善百分比或吞吐倍数。（L5–L5；L22–L22）
- **X3** 不能将 TransferEngine ownership 变化说成所有配置一律发生；正文将其绑定到转发 knob 的 config-dict setup 路径。（L7–L7）

<details>
<summary>核对本条引用原文</summary>

**M1**

正文 L3–L3：

> Adds optional Mooncake SSD-to-DRAM prefetch on exist queries. When `enable_ssd_prefetch=true` in `mooncake.json`, `batch_is_exist` passes `ExistOptions(prefetch_to_memory=True)`, so Mooncake promotes SSD-only objects into DRAM during the cache probe, and a follow-up get is served from DRAM instead of SSD. Feature design lives in the Mooncake PR (kvcache-ai/Mooncake#4272); concept from kvcache-ai/Mooncake#2213.

**M2**

正文 L5–L8：

> - Parse `enable_ssd_prefetch`, `ssd_prefetch_cooldown_sec`, and `ssd_prefetch_dedup_ttl_sec`; forward each throttle knob to `store.setup()` only when explicitly set, so omitted fields keep Mooncake defaults (5s backoff, 30s dedup TTL).
> - Capability probes keep this safe on older Mooncake builds: without `ExistOptions`, prefetch is disabled with a warning instead of failing initialization.
> - When a knob is forwarded, setup uses the config-dict overload; the store then owns its TransferEngine instead of sharing the global one.
> - Document the new `mooncake.json` fields in the kv-pool feature guide.

**N1**

正文 L5–L5：

> - Parse `enable_ssd_prefetch`, `ssd_prefetch_cooldown_sec`, and `ssd_prefetch_dedup_ttl_sec`; forward each throttle knob to `store.setup()` only when explicitly set, so omitted fields keep Mooncake defaults (5s backoff, 30s dedup TTL).

**N2**

正文 L16–L20：

> Unit tests (148 pass):
> 
>     pytest -sv tests/ut/distributed/ascend_store/test_backend.py
> 
> Covers config parsing (defaults / set / null), capability probes, prefetch resolve logic, both setup paths (keyword vs config-dict and the TransferEngine ownership that follows), and the `exists()` call path with and without prefetch options.

**N3**

正文 L22–L22：

> End-to-end on Ascend A2 with the Mooncake PR head: TTFT A/B and SSD-offload smoke, evidence in the Mooncake PR.

**S1**

正文 L6–L6：

> - Capability probes keep this safe on older Mooncake builds: without `ExistOptions`, prefetch is disabled with a warning instead of failing initialization.

正文 L12–L12：

> Yes. New optional `mooncake.json` fields (`enable_ssd_prefetch`, `ssd_prefetch_cooldown_sec`, `ssd_prefetch_dedup_ttl_sec`). Behavior changes only when `enable_ssd_prefetch=true` and a compatible Mooncake build is installed; everything is off by default.

**S2**

正文 L3–L3：

> Adds optional Mooncake SSD-to-DRAM prefetch on exist queries. When `enable_ssd_prefetch=true` in `mooncake.json`, `batch_is_exist` passes `ExistOptions(prefetch_to_memory=True)`, so Mooncake promotes SSD-only objects into DRAM during the cache probe, and a follow-up get is served from DRAM instead of SSD. Feature design lives in the Mooncake PR (kvcache-ai/Mooncake#4272); concept from kvcache-ai/Mooncake#2213.

正文 L22–L22：

> End-to-end on Ascend A2 with the Mooncake PR head: TTFT A/B and SSD-offload smoke, evidence in the Mooncake PR.

**X1**

正文 L6–L6：

> - Capability probes keep this safe on older Mooncake builds: without `ExistOptions`, prefetch is disabled with a warning instead of failing initialization.

正文 L12–L12：

> Yes. New optional `mooncake.json` fields (`enable_ssd_prefetch`, `ssd_prefetch_cooldown_sec`, `ssd_prefetch_dedup_ttl_sec`). Behavior changes only when `enable_ssd_prefetch=true` and a compatible Mooncake build is installed; everything is off by default.

**X2**

正文 L5–L5：

> - Parse `enable_ssd_prefetch`, `ssd_prefetch_cooldown_sec`, and `ssd_prefetch_dedup_ttl_sec`; forward each throttle knob to `store.setup()` only when explicitly set, so omitted fields keep Mooncake defaults (5s backoff, 30s dedup TTL).

正文 L22–L22：

> End-to-end on Ascend A2 with the Mooncake PR head: TTFT A/B and SSD-offload smoke, evidence in the Mooncake PR.

**X3**

正文 L7–L7：

> - When a knob is forwarded, setup uses the config-dict overload; the store then owns its TransferEngine instead of sharing the global one.

</details>


## 2026-11-01 · vllm-project/vllm #60618

[Perf][Kernel] Single-launch fused scoring+top-k kernel for sparse-indexer prefill, without materializing logits

来源：[PR](https://github.com/vllm-project/vllm/pull/60618)；归档版本：`2026-10-29T10:13:43Z`（`current-before-cutoff`）。

正文 SHA-256：`1a891ca82320eac935616220d685d39289471421389d3ad96873f43955f31b64`。

### 机制

- **M1** 新增单个 persistent CUDA kernel，在 sparse-indexer prefill chunk 中融合每个可见 key 的打分和逐行 top-k，不物化 [rows,keys] logits 矩阵；一次 launch 可覆盖多请求 chunk。（L5–L7）
- **M2** 每个 SM 一个 CTA，按工作量顺序领取8-row blocks，保持连续 Q/KV/TMEM pipeline。核心包含 FP8 scoring、sampled gate、候选写出及 kernel 内 shared-memory top-k；并非只有单独 top-k 算子优化。（L44–L49）
- **M3** 候选数离开 [k,16384]、weight 不适合缩放或 scratch 容量超限时，以 FP32 精确重扫及 streaming top-k merge 兜底，不依赖 sampled gate 一定正确。普通 gated path 对24-bit score codes 排序，输出仍保留 top-k 边界 ties 限定。（L7–L7；L50–L50）

### 数值与单位

- **N1** 148-SM B300 的固定 workspace 为296 MiB，每设备在 profiling 时分配一次，计入 KV 预算；相对默认 dense512 MiB budget，KV tokens 2,603,456→2,596,928，少6,528（−0.25%）。dense8 GiB budget 则为2,458,816（−5.6%）。（L28–L36；L54–L55）
- **N2** B300、真实 GLM-5.x captures、16,384-row chunk、top2048、CUDA graph benchmark：128K keys 为13.0→8.76 ms、中位加速1.49×；512K为78.4→32.8 ms、2.40×；1M为280→62.0 ms、4.52×（范围4.38–4.55）。这是 kernel 级结果。（L75–L86）
- **N3** 端到端设置为 TP4、B300、FP8 KV、prefix caching off。正文报告1.04M时 TTFT 减少711 s（55%），另在相关工作讨论中报告本 PR 256K为1.10×、1.04M为2.05×。未读取内嵌图片，不能由图片文件名补造更细 batch 配置或绝对基线 TTFT。（L90–L99；L125–L125）
- **N4** MRCR作者结论是各context区间差异在噪声内；总797 samples，fused0.561±0.016、dense0.539±0.016，差+0.022（+1.0σ）。测量在最新重构之前，不构成显著准确率提升。（L104–L116）

### 范围与验证边界

- **S1** 仅 SM100 family（B200/GB200、B300/GB300）、32 index heads×128 dims、FP8 indexer cache、top-k512/1024/2048；不支持 DeepSeek-V3.2的64heads、MXFP4 indexer cache以及尚未适配的两级选择层。其余走原 dense。（L57–L63）
- **S2** 支持 TP、DP（±EP）、PCP（±DCP）；DCP without PCP 不支持。GLM-5.3-Flash kpool 自身不支持 PCP+DCP；只有 TP4 已做端到端验证。（L64–L64）
- **S3** 每调用至多1M keys、16,384 rows；row cap 来自尚未完成更大chunk端到端验证，不是 kernel 天然上限。最长行至少32K keys才 dispatch；top2048阈值为64K keys。（L65–L65）
- **S4** DeepSeek-V4.1-Flash只有indexer层2/8/14使用kernel；layer20的block-max第二输出与24–36的候选mask消费者尚未适配。GLM-5.3-Flash按4-token pools评分，1M tokens对应256K keys/top512，不能把tokens与keys混为一谈。（L67–L71；L98–L100）
- **S5** dense默认512MiB logits预算在本文profiling其他峰值之内，不损失KV容量；fused并不零workspace，而且仍保留dense logits profiling预算以服务阈值以下chunk。相关LiteTopK数据明确不是同环境直接对照。（L36–L38；L54–L55；L125–L125）

### 易误读点

- **X1** 不能把kernel最大约4.52×写成端到端TTFT或吞吐4.52×，也不能称全部模型、全部context与全部indexer层都走融合路径。（L75–L100）
- **X2** 不能声称无任何临时显存或增加KV容量；固定296MiB workspace计入profiling，并较默认dense少0.25% KV tokens。（L28–L36；L54–L55）
- **X3** 不能把sampled gate说成无精确回退的近似TopK，或把测试中fp32 score精确匹配写成模型准确率显著提升。（L7–L7；L50–L50；L88–L88；L104–L116）
- **X4** 不能混淆1M tokens与1M keys，也不能把非同环境的LiteTopK对比写成公平A/B胜出。（L98–L100；L125–L125）

<details>
<summary>核对本条引用原文</summary>

**M1**

正文 L5–L7：

> * Adds one persistent CUDA kernel that scores every visible key of a sparse-indexer prefill chunk and selects each row's top-k keys (k = 512, 1024 or 2048) **without materializing the `[rows, keys]` logits matrix**.
> * One launch covers a prefill chunk of up to 16,384 query rows and up to 1M keys, including multi-request chunks. The dense path needs up to 127 call pairs (`fp8_mqa_logits` + `top_k_per_row_prefill`) for the same chunk.
> * The output matches the dense path up to ties at the top-k boundary: the gated path ranks 24-bit score codes, and rows the gate cannot serve are rescanned exactly in fp32.

**M2**

正文 L44–L49：

> **Kernel** (`csrc/fused_mqa_topk/`). One CTA per SM; each CTA claims 8-row blocks from a global counter (heaviest first) and keeps one continuous Q/KV/TMEM pipeline across blocks:
> 
> * **Scoring:** the FP8 MQA-logits pipeline adapted from DeepGEMM (TMA loads, UMMA into TMEM, warp-specialized producers). Since relu(s) = (s + |s|) / 2, the weighted sum of the linear halves is a single query (the heads folded with their weights) times the key; it runs on the tensor core as extra UMMA rows, so the math warps only accumulate the |s| terms.
> * **Sampled gate:** a strided sample of the block's keys gives each row a threshold that keeps a few thousand candidates. The sample histogram is binned relative to each row's maximum over the first sample tile, so rows whose scores share a large common offset still get a tight gate.
> * **Candidate emission:** keys above the gate are buffered per warp and drained to a per-row candidate slab by two drain warps while the scan continues.
> * **Selection:** one warp per row selects the top-k from its candidates in shared memory (a sampled bracket, then histogram levels in registers), right after the block's scan, before its slot is reused.

**M3**

正文 L7–L7：

> * The output matches the dense path up to ties at the top-k boundary: the gated path ranks 24-bit score codes, and rows the gate cannot serve are rescanned exactly in fp32.

正文 L50–L50：

> * **Exact rescan:** a row whose candidate count leaves `[k, 16384]`, a row with weights unsafe to scale, or a block whose candidates exceed the selection scratch is rescanned exactly in fp32 (the dense scoring pipeline with a streaming top-k merge), so the output never depends on the gate being right.

**N1**

正文 L28–L36：

> 1. **The logits budget trades KV-cache capacity against indexer speed.** During memory profiling, `sparse_attn_indexer` allocates a dummy `VLLM_SPARSE_INDEXER_MAX_LOGITS_MB` buffer, so the logits budget is part of the  peak memory the KV cache is sized from. On GLM-5.x with an FP8 KV cache, one token costs 47.7 KB per GPU (78 MLA layers × 576 B + 21 indexer layers × 132 B;  MLA KV is replicated across TP ranks). Measured at startup (TP4, B300, `--max-model-len 1048576`):
> 
>    | Configuration | Available KV memory | KV cache tokens |
>    |---|---|---|
>    | Dense, 512 MiB budget (default) | 115.66 GiB | 2,603,456 |
>    | Dense, 8 GiB budget | 109.23 GiB | 2,458,816 (−5.6%) |
>    | Fused (this PR) | 115.37 GiB | 2,596,928 (−0.25%) |
> 
>    At the default budget the logits buffer fits under the profiling run's other peak allocations, so it costs no KV cache. The cost is speed: rows per dense call shrink as keys grow (2²⁷ / keys), so a 128K-token prefill in 16K-token steps needs 76 dense call pairs and a 1M-token prefill needs 4,217. With the fused path (top-2048), the first four steps, whose rows see fewer than 64K keys, stay dense (21 call pairs) and every later step is one fused call: 4 at 128K, 60 at 1M. Buying fewer dense calls means raising the budget, and that memory comes straight out of the KV cache: an 8 GiB budget (one dense call per 16K-row chunk at 128K keys) costs 144,640 tokens of KV cache. One dense call per chunk at 1M keys would need 64 GiB, more than the KV cache of the entire 1M-token sequence (46.6 GiB). The fused kernel serves long-context chunks in one call each with a fixed 296 MiB workspace.

正文 L54–L55：

> * Fused workspace: a pool of 2 eight-row slots per SM, fixed size, independent of rows, keys and context. It is 296 MiB on a 148-SM B300, allocated once per device during the profiling run, so it is accounted against the KV cache: −6,528 tokens (−0.25%) versus dense at the default budget (table above).
> * The profiling run still reserves the dense logits budget: chunks below the dispatch threshold take the dense path.

**N2**

正文 L75–L86：

> **Kernel.** B300, real GLM-5.x indexer inputs captured from serving (MRCR 2- and 8-needle and random prompts, layers 0, 9 and 19), one 16,384-row prefill chunk, top-2048, median of `do_bench_cudagraph(rep=200)` over captures. Dense is chunked by the 512 MiB budget exactly as in vLLM and captured in one CUDA graph.
> 
> | Keys | Captures | Dense (ms) | Fused (ms) | Speedup, median (range) | Fused exact top-k | Dense exact top-k |
> |---|---|---|---|---|---|---|
> | 32K | 9 | 2.62 | 2.43 | 1.05× (1.00–1.21) | 9/9 | 0/9 |
> | 64K | 9 | 6.12 | 4.71 | 1.29× (1.22–1.36) | 9/9 | 0/9 |
> | 128K | 9 | 13.0 | 8.76 | 1.49× (1.41–1.53) | 9/9 | 0/9 |
> | 256K | 9 | 27.8 | 16.9 | 1.63× (1.58–1.66) | 9/9 | 0/9 |
> | 448K | 9 | 62.8 | 29.0 | 2.20× (2.11–2.22) | 9/9 | 0/9 |
> | 512K | 6 | 78.4 | 32.8 | 2.40× (2.34–2.42) | 6/6 | 0/6 |
> | 944K | 3 | 246 | 58.9 | 4.18× (4.13–4.21) | 3/3 | 0/3 |
> | 1M | 3 | 280 | 62.0 | 4.52× (4.38–4.55) | 3/3 | 0/3 |

**N3**

正文 L90–L99：

> **End to end.** TP4, B300, FP8 KV cache, prefix caching off. Dense is the upstream base of this PR.
> 
> &lt;img width="1728" height="1007" alt="e2e_ttft_three_models_glm52_bs8" src="https://github.com/user-attachments/assets/45385c88-712e-457b-8a6d-51146e7347a0" /&gt;
> 
> Up to 32K every chunk stays dense (below the dispatch threshold of 64K visible keys). At 64K only the last chunk of each prompt reaches it. At 1.04M, TTFT drops by 711 s (55%). 
> 
> The two Flash models gain less in the same concurrency sweep, for different reasons:
> 
> * **GLM-5.3-Flash: every indexer layer uses the kernel, but each one gains less.** All 45 layers compute the indexer and all take the kernel. Its kpool indexer scores pools of 4 tokens and selects 512 of them, so a 1M-token prompt is 256K keys at top-512 per layer. There the kernel is 1.7× faster than dense, against 4.4× at 1M keys. The kernel's advantage grows with keys, because dense needs more logits windows and each one re-reads every key. The kernel also only starts at 128K tokens (the 32K-key top-512 threshold).
> * **DeepSeek-V4.1-Flash: only some indexer layers use the kernel at this point (see detailed explanation above in Limitations/TODOs).** 8 of its 40 layers compute the indexer (the rest reuse one). Only layers 2, 8 and 14 take the kernel, at half-length keys (ratio-2 compressed, 512K keys for 1M tokens) and top-512. **Extending this kernel to other layers is a TODO for follow-up PRs**.

正文 L125–L125：

> * **Performance:** the only B300 serving data in #48726 shows TTFT within ~1% of  stock at ~200K tokens. This PR measures 1.10× at 256K and 2.05× at 1.04M (different setups, so not like-for-like).

**N4**

正文 L104–L116：

> MRCR shows no accuracy difference: fused and dense agree within noise in every context range. Measured before the latest refactors, which keep the output exact up to ties (real-capture validation below).
> 
> Context | Samples | Fused | Dense | Difference
> -- | -- | -- | -- | --
> 0–8K | 103 | 0.394 | 0.335 | +0.059 (+0.9σ)
> 8K–16K | 98 | 0.220 | 0.148 | +0.072 (+1.5σ)
> 16K–32K | 101 | 0.416 | 0.380 | +0.036 (+0.5σ)
> 32K–64K | 98 | 0.495 | 0.484 | +0.011 (+0.2σ)
> 64K–128K | 99 | 0.789 | 0.713 | +0.076 (+1.4σ)
> 128K–256K | 101 | 0.768 | 0.791 | −0.022 (−0.5σ)
> 256K–512K | 100 | 0.724 | 0.779 | −0.054 (−1.1σ)
> 512K–1M | 97 | 0.683 | 0.683 | 0.000
> All | 797 | 0.561 ± 0.016 | 0.539 ± 0.016 | +0.022 (+1.0σ)

**S1**

正文 L57–L63：

> ### Limitations of this PR -- TODOs
> 
> Anything outside these bounds takes the existing dense path, unchanged.
> 
> * **Hardware:** SM100 family only (i.e., B200/GB200, B300/GB300). 
> * **Models:** 32 index heads × 128 dims (e.g., GLM-5.2/5.3, GLM-5.3 kpool, DeepSeek-V4.1-Flash), top-k 512/1024/2048, FP8 indexer cache. 
>     * Not supported yet: DeepSeek-V3.2 (64 index heads), MXFP4 indexer cache, and the DeepSeek-V4.1 two-level candidate selection layers (below).

**S2**

正文 L64–L64：

> * **Parallelism:** TP, DP (with or without EP) and PCP (with or without DCP) are supported. DCP without PCP is not: each rank holds only a shard of the KV cache, so it keeps the dense path. GLM-5.3-Flash's kpool indexer does not support PCP + DCP itself. Only TP4 is validated end to end.

**S3**

正文 L65–L65：

> * **Sizes:** up to 1M keys and 16,384 rows per call. The row cap is not a kernel-limitation: larger chunks are not validated end to end yet, so are excluded. Only chunks whose longest row sees ≥ 32K keys (≥ 64K for top-2048) use the kernel.

**S4**

正文 L67–L71：

> **DeepSeek-V4.1 two-level candidate selection.** DeepSeek-V4.1-Flash has 8 indexer layers (`index_source_layer_ids` 2, 8, 14, 20, 24, 28, 32, 36). Only layers 2, 8 and 14 use the kernel at this point, which is why its e2e gain is smaller than GLM-5.x (every GLM-5.x indexer layer uses the kernel). See figure below.
> 
> * **Layer 20 (candidate source)** also writes, per row, the top 2,048 blocks of 8 keys ranked by their max score. The kernel would need a second output and a second selection over block maxima, which rank far deeper than its 512-key gate.
> * **Layers 24–36 (consumers)** mask their scores to those blocks before the top-512. The kernel would need the block list as an input.
> * **`indexer_sparse_logits`** (opt-in) already speeds up the consumers by scoring only the candidate blocks, but it requires the MXFP4 indexer cache. https://github.com/vllm-project/vllm/pull/62011 addresses this.

正文 L98–L100：

> * **GLM-5.3-Flash: every indexer layer uses the kernel, but each one gains less.** All 45 layers compute the indexer and all take the kernel. Its kpool indexer scores pools of 4 tokens and selects 512 of them, so a 1M-token prompt is 256K keys at top-512 per layer. There the kernel is 1.7× faster than dense, against 4.4× at 1M keys. The kernel's advantage grows with keys, because dense needs more logits windows and each one re-reads every key. The kernel also only starts at 128K tokens (the 32K-key top-512 threshold).
> * **DeepSeek-V4.1-Flash: only some indexer layers use the kernel at this point (see detailed explanation above in Limitations/TODOs).** 8 of its 40 layers compute the indexer (the rest reuse one). Only layers 2, 8 and 14 take the kernel, at half-length keys (ratio-2 compressed, 512K keys for 1M tokens) and top-512. **Extending this kernel to other layers is a TODO for follow-up PRs**.
> * **GLM-5.2/5.3,** by comparison: 21 of 78 layers compute the indexer, all 21 take the kernel, at 1M keys and top-2048.

**S5**

正文 L36–L38：

>    At the default budget the logits buffer fits under the profiling run's other peak allocations, so it costs no KV cache. The cost is speed: rows per dense call shrink as keys grow (2²⁷ / keys), so a 128K-token prefill in 16K-token steps needs 76 dense call pairs and a 1M-token prefill needs 4,217. With the fused path (top-2048), the first four steps, whose rows see fewer than 64K keys, stay dense (21 call pairs) and every later step is one fused call: 4 at 128K, 60 at 1M. Buying fewer dense calls means raising the budget, and that memory comes straight out of the KV cache: an 8 GiB budget (one dense call per 16K-row chunk at 128K keys) costs 144,640 tokens of KV cache. One dense call per chunk at 1M keys would need 64 GiB, more than the KV cache of the entire 1M-token sequence (46.6 GiB). The fused kernel serves long-context chunks in one call each with a fixed 296 MiB workspace.
>    
> 2. **The logits round trip is pure overhead.** Only k of the `keys` scores per row are needed. The fused kernel writes only a gated candidate set, about 1K–4.5K candidates per row depending on k (median on the captures below) at 6 B each, i.e. about 0.1–0.45 GB per 16K-row chunk, against 16–128 GiB of logits traffic at 128K–1M keys.

正文 L54–L55：

> * Fused workspace: a pool of 2 eight-row slots per SM, fixed size, independent of rows, keys and context. It is 296 MiB on a 148-SM B300, allocated once per device during the profiling run, so it is accounted against the KV cache: −6,528 tokens (−0.25%) versus dense at the default budget (table above).
> * The profiling run still reserves the dense logits budget: chunks below the dispatch threshold take the dense path.

正文 L125–L125：

> * **Performance:** the only B300 serving data in #48726 shows TTFT within ~1% of  stock at ~200K tokens. This PR measures 1.10× at 256K and 2.05× at 1.04M (different setups, so not like-for-like).

**X1**

正文 L75–L100：

> **Kernel.** B300, real GLM-5.x indexer inputs captured from serving (MRCR 2- and 8-needle and random prompts, layers 0, 9 and 19), one 16,384-row prefill chunk, top-2048, median of `do_bench_cudagraph(rep=200)` over captures. Dense is chunked by the 512 MiB budget exactly as in vLLM and captured in one CUDA graph.
> 
> | Keys | Captures | Dense (ms) | Fused (ms) | Speedup, median (range) | Fused exact top-k | Dense exact top-k |
> |---|---|---|---|---|---|---|
> | 32K | 9 | 2.62 | 2.43 | 1.05× (1.00–1.21) | 9/9 | 0/9 |
> | 64K | 9 | 6.12 | 4.71 | 1.29× (1.22–1.36) | 9/9 | 0/9 |
> | 128K | 9 | 13.0 | 8.76 | 1.49× (1.41–1.53) | 9/9 | 0/9 |
> | 256K | 9 | 27.8 | 16.9 | 1.63× (1.58–1.66) | 9/9 | 0/9 |
> | 448K | 9 | 62.8 | 29.0 | 2.20× (2.11–2.22) | 9/9 | 0/9 |
> | 512K | 6 | 78.4 | 32.8 | 2.40× (2.34–2.42) | 6/6 | 0/6 |
> | 944K | 3 | 246 | 58.9 | 4.18× (4.13–4.21) | 3/3 | 0/3 |
> | 1M | 3 | 280 | 62.0 | 4.52× (4.38–4.55) | 3/3 | 0/3 |
> 
> "Exact top-k": the selected keys' scores equal the fp32 top-k scores. The current dense path rounds its logits to bf16, so it is not exact at the boundary. See https://github.com/vllm-project/vllm/pull/61149#issuecomment-6412098207
> 
> **End to end.** TP4, B300, FP8 KV cache, prefix caching off. Dense is the upstream base of this PR.
> 
> &lt;img width="1728" height="1007" alt="e2e_ttft_three_models_glm52_bs8" src="https://github.com/user-attachments/assets/45385c88-712e-457b-8a6d-51146e7347a0" /&gt;
> 
> Up to 32K every chunk stays dense (below the dispatch threshold of 64K visible keys). At 64K only the last chunk of each prompt reaches it. At 1.04M, TTFT drops by 711 s (55%). 
> 
> The two Flash models gain less in the same concurrency sweep, for different reasons:
> 
> * **GLM-5.3-Flash: every indexer layer uses the kernel, but each one gains less.** All 45 layers compute the indexer and all take the kernel. Its kpool indexer scores pools of 4 tokens and selects 512 of them, so a 1M-token prompt is 256K keys at top-512 per layer. There the kernel is 1.7× faster than dense, against 4.4× at 1M keys. The kernel's advantage grows with keys, because dense needs more logits windows and each one re-reads every key. The kernel also only starts at 128K tokens (the 32K-key top-512 threshold).
> * **DeepSeek-V4.1-Flash: only some indexer layers use the kernel at this point (see detailed explanation above in Limitations/TODOs).** 8 of its 40 layers compute the indexer (the rest reuse one). Only layers 2, 8 and 14 take the kernel, at half-length keys (ratio-2 compressed, 512K keys for 1M tokens) and top-512. **Extending this kernel to other layers is a TODO for follow-up PRs**.
> * **GLM-5.2/5.3,** by comparison: 21 of 78 layers compute the indexer, all 21 take the kernel, at 1M keys and top-2048.

**X2**

正文 L28–L36：

> 1. **The logits budget trades KV-cache capacity against indexer speed.** During memory profiling, `sparse_attn_indexer` allocates a dummy `VLLM_SPARSE_INDEXER_MAX_LOGITS_MB` buffer, so the logits budget is part of the  peak memory the KV cache is sized from. On GLM-5.x with an FP8 KV cache, one token costs 47.7 KB per GPU (78 MLA layers × 576 B + 21 indexer layers × 132 B;  MLA KV is replicated across TP ranks). Measured at startup (TP4, B300, `--max-model-len 1048576`):
> 
>    | Configuration | Available KV memory | KV cache tokens |
>    |---|---|---|
>    | Dense, 512 MiB budget (default) | 115.66 GiB | 2,603,456 |
>    | Dense, 8 GiB budget | 109.23 GiB | 2,458,816 (−5.6%) |
>    | Fused (this PR) | 115.37 GiB | 2,596,928 (−0.25%) |
> 
>    At the default budget the logits buffer fits under the profiling run's other peak allocations, so it costs no KV cache. The cost is speed: rows per dense call shrink as keys grow (2²⁷ / keys), so a 128K-token prefill in 16K-token steps needs 76 dense call pairs and a 1M-token prefill needs 4,217. With the fused path (top-2048), the first four steps, whose rows see fewer than 64K keys, stay dense (21 call pairs) and every later step is one fused call: 4 at 128K, 60 at 1M. Buying fewer dense calls means raising the budget, and that memory comes straight out of the KV cache: an 8 GiB budget (one dense call per 16K-row chunk at 128K keys) costs 144,640 tokens of KV cache. One dense call per chunk at 1M keys would need 64 GiB, more than the KV cache of the entire 1M-token sequence (46.6 GiB). The fused kernel serves long-context chunks in one call each with a fixed 296 MiB workspace.

正文 L54–L55：

> * Fused workspace: a pool of 2 eight-row slots per SM, fixed size, independent of rows, keys and context. It is 296 MiB on a 148-SM B300, allocated once per device during the profiling run, so it is accounted against the KV cache: −6,528 tokens (−0.25%) versus dense at the default budget (table above).
> * The profiling run still reserves the dense logits budget: chunks below the dispatch threshold take the dense path.

**X3**

正文 L7–L7：

> * The output matches the dense path up to ties at the top-k boundary: the gated path ranks 24-bit score codes, and rows the gate cannot serve are rescanned exactly in fp32.

正文 L50–L50：

> * **Exact rescan:** a row whose candidate count leaves `[k, 16384]`, a row with weights unsafe to scale, or a block whose candidates exceed the selection scratch is rescanned exactly in fp32 (the dense scoring pipeline with a streaming top-k merge), so the output never depends on the gate being right.

正文 L88–L88：

> "Exact top-k": the selected keys' scores equal the fp32 top-k scores. The current dense path rounds its logits to bf16, so it is not exact at the boundary. See https://github.com/vllm-project/vllm/pull/61149#issuecomment-6412098207

正文 L104–L116：

> MRCR shows no accuracy difference: fused and dense agree within noise in every context range. Measured before the latest refactors, which keep the output exact up to ties (real-capture validation below).
> 
> Context | Samples | Fused | Dense | Difference
> -- | -- | -- | -- | --
> 0–8K | 103 | 0.394 | 0.335 | +0.059 (+0.9σ)
> 8K–16K | 98 | 0.220 | 0.148 | +0.072 (+1.5σ)
> 16K–32K | 101 | 0.416 | 0.380 | +0.036 (+0.5σ)
> 32K–64K | 98 | 0.495 | 0.484 | +0.011 (+0.2σ)
> 64K–128K | 99 | 0.789 | 0.713 | +0.076 (+1.4σ)
> 128K–256K | 101 | 0.768 | 0.791 | −0.022 (−0.5σ)
> 256K–512K | 100 | 0.724 | 0.779 | −0.054 (−1.1σ)
> 512K–1M | 97 | 0.683 | 0.683 | 0.000
> All | 797 | 0.561 ± 0.016 | 0.539 ± 0.016 | +0.022 (+1.0σ)

**X4**

正文 L98–L100：

> * **GLM-5.3-Flash: every indexer layer uses the kernel, but each one gains less.** All 45 layers compute the indexer and all take the kernel. Its kpool indexer scores pools of 4 tokens and selects 512 of them, so a 1M-token prompt is 256K keys at top-512 per layer. There the kernel is 1.7× faster than dense, against 4.4× at 1M keys. The kernel's advantage grows with keys, because dense needs more logits windows and each one re-reads every key. The kernel also only starts at 128K tokens (the 32K-key top-512 threshold).
> * **DeepSeek-V4.1-Flash: only some indexer layers use the kernel at this point (see detailed explanation above in Limitations/TODOs).** 8 of its 40 layers compute the indexer (the rest reuse one). Only layers 2, 8 and 14 take the kernel, at half-length keys (ratio-2 compressed, 512K keys for 1M tokens) and top-512. **Extending this kernel to other layers is a TODO for follow-up PRs**.
> * **GLM-5.2/5.3,** by comparison: 21 of 78 layers compute the indexer, all 21 take the kernel, at 1M keys and top-2048.

正文 L125–L125：

> * **Performance:** the only B300 serving data in #48726 shows TTFT within ~1% of  stock at ~200K tokens. This PR measures 1.10× at 256K and 2.05× at 1.04M (different setups, so not like-for-like).

</details>


## 2026-11-01 · vllm-project/vllm #63174

[Bugfix] Skip redundant weight tensor clones for loaders that yield owned tensors

来源：[PR](https://github.com/vllm-project/vllm/pull/63174)；归档版本：`2026-10-29T16:06:03Z`（`current-before-cutoff`）。

正文 SHA-256：`d9022298254f32861c23ae5d0a61dae8b76d70740633190e5044705997a57916`。

### 机制

- **M1** 删除迭代器已提供 caller-owned tensors 时的冗余 clone：包括 runai_safetensors_weights_iterator 和 pooling adapter 的 ForCausalLM/Model prefix probe。旧streamer会复用read buffers，必须保留clone防止权重损坏。（L5–L14；L44–L49）
- **M2** weight_utils 根据 stream_files 是否支持 owned 参数进行能力检测，支持则传 owned=True并直接yield；不支持仍clone。检测不是比较版本字符串。pooling probe 则依 _OWNED_TENSOR_LOAD_FORMATS白名单决定是否clone。（L48–L53）

### 数值与单位

- **N1** runai-model-streamer>=0.17.1提供owned路径，extras/Docker/requirements最低版本提升为0.17.1；0.16.1仍走兼容clone fallback。版本号是兼容性边界，不是性能测量。（L11–L14；L27–L28；L44–L50）
- **N2** 在vLLM0.32.0 wheel叠加本修改、CPU和H200 pod上验证：0.17.1的adapters+weight_utils共13 passed；0.16.1仅要求no-clone的yields_owned_tensors测试预期不通过。全目录的39个共有失败源于wheel测试setup缺少被patch的符号。（L18–L35）
- **N3** 相对main的 peak CPU memory与load time尚未测量；正文不提供加载耗时、内存下降数值或加速倍率。（L39–L39）

### 范围与验证边界

- **S1** 白名单包括auto/hf/safetensors/mistral/pt/npcache、instanttensor(copy=True)、tensorizer、sharded_state、modelexpress、runai_streamer及其sharded版本。fastsafetensors被排除：允许的最低0.3.3仅在pg.size()==1时clone，不能据0.5.0文档认定所有支持版本拥有独立tensor。（L53–L53）
- **S2** 自定义或新load format未入白名单前仍clone；只审查列出的iterators，模型自己的load_weights仍可能复制。测试基于wheel+overlay，而非此分支源码构建。（L53–L55）

### 易误读点

- **X1** 不能写成所有loader零拷贝，或彻底取消旧版本clone；能力检测和兼容fallback是正确性的组成部分。（L44–L55）
- **X2** 不能虚构加载速度、CPU峰值内存收益，也不能把H200上运行测试写成测得模型推理加速。（L18–L18；L39–L39）
- **X3** 不能把全目录失败说成13项全部成功即可覆盖，也不能把两版本共有39个setup失败全部归因于本PR。（L25–L35）

<details>
<summary>核对本条引用原文</summary>

**M1**

正文 L5–L14：

> Drop the redundant weight-tensor clones for loaders whose iterators already yield caller-owned tensors: `runai_safetensors_weights_iterator` with `runai-model-streamer&gt;=0.17.1` (clone kept for older versions), and the pooling-model adapter probe for runai and the other owned-tensor load formats.
> 
> 
> 
> ## Claims
> 
> - `--load-format runai_streamer` no longer copies each weight tensor while loading, with `runai-model-streamer&gt;=0.17.1`.
> - Older streamers keep working: the iterator clones for them, so buffer reuse cannot corrupt weights.
> - Pooling models no longer clone every weight in the `*ForCausalLM` / `*Model` prefix probe for runai, default safetensors/`pt`/`npcache`, `instanttensor`, `tensorizer`, `sharded_state` and `modelexpress`.
> - Minimum `runai-model-streamer` is now 0.17.1 in the extras, Docker image and requirements.

正文 L44–L49：

> **Root cause.** Before 0.17.1 the streamer can reuse its read buffers, so each tensor had to be cloned to stay valid. From 0.17.1, `stream_files(..., owned=True)` (the default) gives every yielded tensor to the caller and never reuses its memory, so the clone is a redundant copy.
> 
> **Changes.**
> 
> - `weight_utils.py`: pass `owned=True` when `stream_files` accepts it and yield tensors directly. Otherwise stream as before and clone. Detection is by the `owned` parameter, not a version string.
> - `adapters.py`: the probe cloned every weight because the iterator "may reuse the tensor buffer". It now clones only when `load_config.load_format` is not in `_OWNED_TENSOR_LOAD_FORMATS`.

**M2**

正文 L48–L53：

> - `weight_utils.py`: pass `owned=True` when `stream_files` accepts it and yield tensors directly. Otherwise stream as before and clone. Detection is by the `owned` parameter, not a version string.
> - `adapters.py`: the probe cloned every weight because the iterator "may reuse the tensor buffer". It now clones only when `load_config.load_format` is not in `_OWNED_TENSOR_LOAD_FORMATS`.
> - Version bump to `&gt;=0.17.1` in `setup.py`, `docker/`, and `requirements/test/xpu.{in,txt}` so new installs get the fast path
> - Tests: renamed the runai iterator test (now asserts no clone), added a fake-streamer test with and without `owned`, and an adapter test that whitelisted formats do not clone.
> 
> **Whitelist.** `auto`, `hf`, `safetensors`, `mistral`, `pt`, `npcache`, `instanttensor` (`copy=True`), `tensorizer` (non-lazy deserializer caches independent tensors), `sharded_state`, `modelexpress` (delegates), `runai_streamer`, `runai_streamer_sharded`. `fastsafetensors` is excluded: 0.5.0 documents independent tensors, but 0.3.3 (the allowed minimum) only clones when `pg.size() == 1`. Custom or new load formats keep the clone until added.

**N1**

正文 L11–L14：

> - `--load-format runai_streamer` no longer copies each weight tensor while loading, with `runai-model-streamer&gt;=0.17.1`.
> - Older streamers keep working: the iterator clones for them, so buffer reuse cannot corrupt weights.
> - Pooling models no longer clone every weight in the `*ForCausalLM` / `*Model` prefix probe for runai, default safetensors/`pt`/`npcache`, `instanttensor`, `tensorizer`, `sharded_state` and `modelexpress`.
> - Minimum `runai-model-streamer` is now 0.17.1 in the extras, Docker image and requirements.

正文 L27–L28：

> | 0.17.1 | 13 passed (adapters + weight_utils, incl. `test_runai_model_loader`) | no clone, `owned=True` passed |
> | 0.16.1 | all pass except `..._yields_owned_tensors` | expected: clone fallback is used, test asserts no clone |

正文 L44–L50：

> **Root cause.** Before 0.17.1 the streamer can reuse its read buffers, so each tensor had to be cloned to stay valid. From 0.17.1, `stream_files(..., owned=True)` (the default) gives every yielded tensor to the caller and never reuses its memory, so the clone is a redundant copy.
> 
> **Changes.**
> 
> - `weight_utils.py`: pass `owned=True` when `stream_files` accepts it and yield tensors directly. Otherwise stream as before and clone. Detection is by the `owned` parameter, not a version string.
> - `adapters.py`: the probe cloned every weight because the iterator "may reuse the tensor buffer". It now clones only when `load_config.load_format` is not in `_OWNED_TENSOR_LOAD_FORMATS`.
> - Version bump to `&gt;=0.17.1` in `setup.py`, `docker/`, and `requirements/test/xpu.{in,txt}` so new installs get the fast path

**N2**

正文 L18–L35：

> Released vLLM 0.32.0 wheel with this change applied on top (no compile), on CPU and on an H200 pod.
> 
> ```bash
> pytest tests/models/test_adapters.py \
>   tests/model_executor/model_loader/runai_streamer_loader/test_weight_utils.py
> ```
> 
> | Streamer | Result | Note |
> |---|---|---|
> | 0.17.1 | 13 passed (adapters + weight_utils, incl. `test_runai_model_loader`) | no clone, `owned=True` passed |
> | 0.16.1 | all pass except `..._yields_owned_tensors` | expected: clone fallback is used, test asserts no clone |
> 
> - Mutation checks: always cloning fails `..._yields_owned_tensors`; dropping the fallback fails `..._streamer_versions`; removing `runai_streamer` from the whitelist fails the new adapter test; whitelisting `fastsafetensors` fails `test_pooling_load_weights_clones_probed_weights` and `test_pooling_prefix_probe_uses_hf_to_vllm_mapper`.
> 
> &lt;details&gt;
> &lt;summary&gt;Full &lt;code&gt;runai_streamer_loader/&lt;/code&gt; directory run on Nebius&lt;/summary&gt;
> 
> 0.16.1: 40 failed, 25 passed, 1 skipped. 0.17.1: 39 failed, 26 passed, 1 skipped. The 39 shared failures are in `test_runai_model_streamer_loader.py` and come from the test setup, not this change: the 0.32.0 wheel's `runai_streamer_loader.py` has no `runai_pull_files` or `is_unused_weight`, which those tests patch. The only difference between the two versions is `..._yields_owned_tensors`.

**N3**

正文 L39–L39：

> Not yet measured: peak CPU memory and load time vs `main` for `--load-format runai_streamer`.

**S1**

正文 L53–L53：

> **Whitelist.** `auto`, `hf`, `safetensors`, `mistral`, `pt`, `npcache`, `instanttensor` (`copy=True`), `tensorizer` (non-lazy deserializer caches independent tensors), `sharded_state`, `modelexpress` (delegates), `runai_streamer`, `runai_streamer_sharded`. `fastsafetensors` is excluded: 0.5.0 documents independent tensors, but 0.3.3 (the allowed minimum) only clones when `pg.size() == 1`. Custom or new load formats keep the clone until added.

**S2**

正文 L53–L55：

> **Whitelist.** `auto`, `hf`, `safetensors`, `mistral`, `pt`, `npcache`, `instanttensor` (`copy=True`), `tensorizer` (non-lazy deserializer caches independent tensors), `sharded_state`, `modelexpress` (delegates), `runai_streamer`, `runai_streamer_sharded`. `fastsafetensors` is excluded: 0.5.0 documents independent tensors, but 0.3.3 (the allowed minimum) only clones when `pg.size() == 1`. Custom or new load formats keep the clone until added.
> 
> **Limitations.** Only the listed iterators were reviewed; model-specific `load_weights` code may still copy. Tests ran on the 0.32.0 wheel plus overlay, not a source build of this branch.

**X1**

正文 L44–L55：

> **Root cause.** Before 0.17.1 the streamer can reuse its read buffers, so each tensor had to be cloned to stay valid. From 0.17.1, `stream_files(..., owned=True)` (the default) gives every yielded tensor to the caller and never reuses its memory, so the clone is a redundant copy.
> 
> **Changes.**
> 
> - `weight_utils.py`: pass `owned=True` when `stream_files` accepts it and yield tensors directly. Otherwise stream as before and clone. Detection is by the `owned` parameter, not a version string.
> - `adapters.py`: the probe cloned every weight because the iterator "may reuse the tensor buffer". It now clones only when `load_config.load_format` is not in `_OWNED_TENSOR_LOAD_FORMATS`.
> - Version bump to `&gt;=0.17.1` in `setup.py`, `docker/`, and `requirements/test/xpu.{in,txt}` so new installs get the fast path
> - Tests: renamed the runai iterator test (now asserts no clone), added a fake-streamer test with and without `owned`, and an adapter test that whitelisted formats do not clone.
> 
> **Whitelist.** `auto`, `hf`, `safetensors`, `mistral`, `pt`, `npcache`, `instanttensor` (`copy=True`), `tensorizer` (non-lazy deserializer caches independent tensors), `sharded_state`, `modelexpress` (delegates), `runai_streamer`, `runai_streamer_sharded`. `fastsafetensors` is excluded: 0.5.0 documents independent tensors, but 0.3.3 (the allowed minimum) only clones when `pg.size() == 1`. Custom or new load formats keep the clone until added.
> 
> **Limitations.** Only the listed iterators were reviewed; model-specific `load_weights` code may still copy. Tests ran on the 0.32.0 wheel plus overlay, not a source build of this branch.

**X2**

正文 L18–L18：

> Released vLLM 0.32.0 wheel with this change applied on top (no compile), on CPU and on an H200 pod.

正文 L39–L39：

> Not yet measured: peak CPU memory and load time vs `main` for `--load-format runai_streamer`.

**X3**

正文 L25–L35：

> | Streamer | Result | Note |
> |---|---|---|
> | 0.17.1 | 13 passed (adapters + weight_utils, incl. `test_runai_model_loader`) | no clone, `owned=True` passed |
> | 0.16.1 | all pass except `..._yields_owned_tensors` | expected: clone fallback is used, test asserts no clone |
> 
> - Mutation checks: always cloning fails `..._yields_owned_tensors`; dropping the fallback fails `..._streamer_versions`; removing `runai_streamer` from the whitelist fails the new adapter test; whitelisting `fastsafetensors` fails `test_pooling_load_weights_clones_probed_weights` and `test_pooling_prefix_probe_uses_hf_to_vllm_mapper`.
> 
> &lt;details&gt;
> &lt;summary&gt;Full &lt;code&gt;runai_streamer_loader/&lt;/code&gt; directory run on Nebius&lt;/summary&gt;
> 
> 0.16.1: 40 failed, 25 passed, 1 skipped. 0.17.1: 39 failed, 26 passed, 1 skipped. The 39 shared failures are in `test_runai_model_streamer_loader.py` and come from the test setup, not this change: the 0.32.0 wheel's `runai_streamer_loader.py` has no `runai_pull_files` or `is_unused_weight`, which those tests patch. The only difference between the two versions is `..._yields_owned_tensors`.

</details>


## 2026-11-01 · vllm-project/vllm-ascend #20276

[Feature] Add ETP support for Qwen4Exp PLE embedding table sharding

来源：[PR](https://github.com/vllm-project/vllm-ascend/pull/20276)；归档版本：`2026-10-29T13:26:16Z`（`current-before-cutoff`）。

正文 SHA-256：`3c2019fd63106a56bc56bcb0fa7c25d82f53abff4cabaa7428da1c532a92f9aa`。

### 机制

- **M1** 独立ETP通信域将PLE embedding table分片与TP size解耦；embedding_across_dp=True时ETP=TP×DP。Ascend PCP>1会为绕过与DP×PCP组冲突的上游_ENGRAM_DP组清空engram_config，副作用是_ETP退化为_TP，破坏跨DP分片。（L3–L5）
- **M2** _validate_engram_config为Qwen4Exp保留engram_config；init_ascend_model_parallel在PCP>1时用清空前的原配置和上游相同permute(0,2,3,1,4)重建_ETP。（L9–L11）
- **M3** exchange_engram_rows在permute(1,0,2,3).reshape(...)后增加.contiguous()，满足HCCL all_gather_into_tensor对物理连续张量的要求。（L13–L13）

### 数值与单位

- **N1** 3个参数化unit tests检查EDP member ordering invariant：permute(0,2,4,1,3)令每个EDP组为单个TP列，覆盖6种topology×2种slot size。不要把该排列与ETP重建排列混写。（L15–L15；L23–L23）
- **N2** 作者报告Ascend硬件4种manual场景：ETP=TP基线、ETP=TP×DP跨DP、PCP>1的ETP重建，以及SP+DP+EP的16-card配置。正文没有提供具体HBM节省、TTFT或吞吐测量。（L24–L24）

### 范围与验证边界

- **S1** 用户效果限定Qwen4Exp、embedding_across_dp=True：允许PLE表跨DP组分片，并支持此前因较少TP shards装不下表而受阻的TP<DP部署形状。不能升级为所有模型任意并行组合都已验证。（L19–L24）
- **S2** unit测试的声明范围是EDP成员次序/结构无冲突；硬件验证仅列四个场景而无详细输出/cache一致性指标。冻结正文未包含评审评论或可用的独立执行日志。（L15–L15；L21–L24）

### 易误读点

- **X1** 不能把ETP公式写成TP×DP×PCP，或将PCP>1清配置造成的退化遗漏后改写成无条件性能优化。（L3–L5；L11–L11）
- **X2** 不能交换三个permute的对象/序列：ETP重建为(0,2,3,1,4)，EDP测试为(0,2,4,1,3)，exchange行布局为(1,0,2,3)。（L11–L15）
- **X3** 不能从6×2排序测试或四个manual场景推导已完成所有实际collective正确性验证、特定显存收益或吞吐收益；也不能带入A7其他PR的评审结论。（L15–L24）

<details>
<summary>核对本条引用原文</summary>

**M1**

正文 L3–L5：

>   Upstream PR vllm-project/vllm#54371 introduced an independent ETP (Engram Tensor Parallel) communication domain for the Qwen4Exp PLE embedding table, decoupling table sharding from TP size. This allows the PLE table to be sharded across more cards  (ETP = TP × DP when `embedding_across_dp=True`), enabling smaller TP with DP deployment shapes.
> 
>   On Ascend, when PCP &gt; 1, the worker clears `engram_config` before passing it to upstream's `initialize_model_parallel` (to skip the DP-only `_ENGRAM_DP` group that conflicts with Ascend's DP×PCP group). This clearing also degrades `_ETP` to `_TP`,  breaking the cross-DP table sharding. This PR restores the correct ETP group on Ascend.

**M2**

正文 L9–L11：

>   1. **`vllm_ascend/platform.py`**: In `_validate_engram_config`, preserve `engram_config` for Qwen4Exp models so it flows to upstream's group initialization (instead of being cleared for non-DeepSeek models).
> 
>   2. **`vllm_ascend/distributed/parallel_state.py`**: In `init_ascend_model_parallel`, when PCP &gt; 1, rebuild `_ETP` using the original (pre-cleared) `engram_config` with the same `permute(0,2,3,1,4)` rank reordering as upstream, restoring the   cross-DP sharding that upstream's clearing had degraded.

**M3**

正文 L13–L13：

>   3. **`vllm_ascend/models/deepseek_v41/engram/parallel.py`**: Add `.contiguous()` after `permute(1,0,2,3).reshape(...)` in `exchange_engram_rows` — HCCL requires physically contiguous tensors for `all_gather_into_tensor`, and permute-only view is   non-contiguous.

**N1**

正文 L15–L15：

>   4. **`tests/ut/models/test_engram.py`**: Add 3 parametrized unit tests verifying the EDP member-ordering invariant — `permute(0,2,4,1,3)` makes each EDP group a single TP column, so engram head shards are structurally collision-free across 6   topologies × 2 slot sizes.

正文 L23–L23：

>   - Unit tests: `tests/ut/models/test_engram.py` (EDP ordering invariant, 6 topologies × 2 slots)

**N2**

正文 L24–L24：

>   - Manual testing: 4 scenarios on Ascend hardware (ETP=TP baseline, ETP=TP×DP cross-DP, PCP&gt;1 with ETP rebuild, SP+DP+EP 16-card)

**S1**

正文 L19–L24：

>   Yes. Qwen4Exp models with `embedding_across_dp=True` can now shard the PLE embedding table across DP groups on Ascend, enabling TP &lt; DP deployment shapes that were previously blocked by the table not fitting on fewer TP shards.
> 
>   ## How was this patch tested?
> 
>   - Unit tests: `tests/ut/models/test_engram.py` (EDP ordering invariant, 6 topologies × 2 slots)
>   - Manual testing: 4 scenarios on Ascend hardware (ETP=TP baseline, ETP=TP×DP cross-DP, PCP&gt;1 with ETP rebuild, SP+DP+EP 16-card)

**S2**

正文 L15–L15：

>   4. **`tests/ut/models/test_engram.py`**: Add 3 parametrized unit tests verifying the EDP member-ordering invariant — `permute(0,2,4,1,3)` makes each EDP group a single TP column, so engram head shards are structurally collision-free across 6   topologies × 2 slot sizes.

正文 L21–L24：

>   ## How was this patch tested?
> 
>   - Unit tests: `tests/ut/models/test_engram.py` (EDP ordering invariant, 6 topologies × 2 slots)
>   - Manual testing: 4 scenarios on Ascend hardware (ETP=TP baseline, ETP=TP×DP cross-DP, PCP&gt;1 with ETP rebuild, SP+DP+EP 16-card)

**X1**

正文 L3–L5：

>   Upstream PR vllm-project/vllm#54371 introduced an independent ETP (Engram Tensor Parallel) communication domain for the Qwen4Exp PLE embedding table, decoupling table sharding from TP size. This allows the PLE table to be sharded across more cards  (ETP = TP × DP when `embedding_across_dp=True`), enabling smaller TP with DP deployment shapes.
> 
>   On Ascend, when PCP &gt; 1, the worker clears `engram_config` before passing it to upstream's `initialize_model_parallel` (to skip the DP-only `_ENGRAM_DP` group that conflicts with Ascend's DP×PCP group). This clearing also degrades `_ETP` to `_TP`,  breaking the cross-DP table sharding. This PR restores the correct ETP group on Ascend.

正文 L11–L11：

>   2. **`vllm_ascend/distributed/parallel_state.py`**: In `init_ascend_model_parallel`, when PCP &gt; 1, rebuild `_ETP` using the original (pre-cleared) `engram_config` with the same `permute(0,2,3,1,4)` rank reordering as upstream, restoring the   cross-DP sharding that upstream's clearing had degraded.

**X2**

正文 L11–L15：

>   2. **`vllm_ascend/distributed/parallel_state.py`**: In `init_ascend_model_parallel`, when PCP &gt; 1, rebuild `_ETP` using the original (pre-cleared) `engram_config` with the same `permute(0,2,3,1,4)` rank reordering as upstream, restoring the   cross-DP sharding that upstream's clearing had degraded.
> 
>   3. **`vllm_ascend/models/deepseek_v41/engram/parallel.py`**: Add `.contiguous()` after `permute(1,0,2,3).reshape(...)` in `exchange_engram_rows` — HCCL requires physically contiguous tensors for `all_gather_into_tensor`, and permute-only view is   non-contiguous.
> 
>   4. **`tests/ut/models/test_engram.py`**: Add 3 parametrized unit tests verifying the EDP member-ordering invariant — `permute(0,2,4,1,3)` makes each EDP group a single TP column, so engram head shards are structurally collision-free across 6   topologies × 2 slot sizes.

**X3**

正文 L15–L24：

>   4. **`tests/ut/models/test_engram.py`**: Add 3 parametrized unit tests verifying the EDP member-ordering invariant — `permute(0,2,4,1,3)` makes each EDP group a single TP column, so engram head shards are structurally collision-free across 6   topologies × 2 slot sizes.
> 
>   ## Does this PR introduce _any_ user-facing change?
> 
>   Yes. Qwen4Exp models with `embedding_across_dp=True` can now shard the PLE embedding table across DP groups on Ascend, enabling TP &lt; DP deployment shapes that were previously blocked by the table not fitting on fewer TP shards.
> 
>   ## How was this patch tested?
> 
>   - Unit tests: `tests/ut/models/test_engram.py` (EDP ordering invariant, 6 topologies × 2 slots)
>   - Manual testing: 4 scenarios on Ascend hardware (ETP=TP baseline, ETP=TP×DP cross-DP, PCP&gt;1 with ETP rebuild, SP+DP+EP 16-card)

</details>


## 2026-11-01 · vllm-project/vllm-ascend #20327

[MRV2][Performance] Enable Qwen3.8 Flash Next CPU length optimization by default

来源：[PR](https://github.com/vllm-project/vllm-ascend/pull/20327)；归档版本：`2026-11-01T09:19:18Z`（`current-before-cutoff`）。

正文 SHA-256：`4ebfb07f6e45a389ed1ad94dc666607e3a5166e9786298dc56d40e9e04482363`。

### 机制

- **M1** 对审计过的Qwen3.8 Flash Next MRV2消费者，自动跳过冗余exact-count D2H复制和同步CPU mirror更新；exact positions、execution lengths、KV slots及accepted recurrent state仍使用device上的精确信息。沿用DeepSeek4.1已有的paired exemption模式。（L5–L5）
- **M2** 能力默认启用，不需additional-config或环境变量，AscendConfig不变；KV初始化后检查一次eligibility，先排空先前copy stream，再为当前初始化生命周期冻结决策。（L7–L11；L15–L15）

### 数值与单位

- **N1** 共享runner只加8行用于可选model-state初始化与capability查询；这不是性能测量。（L11–L11）
- **N2** 8个regression函数、21个参数化case覆盖自动初始化、text/普通MM、unsupported消费者、DCP/PCP、sparse offload、realtime media、empty inventory、frozen decisions、copy draining与fallback；21项在本地runtime stand-ins通过。（L19–L20）
- **N3** 正文没有default-on版本的受控性能比较数值；exact-tree NPU output/cache验证和受控性能对照仍在待完成的合入前验证中。（L25–L26）

### 范围与验证边界

- **S1** eligibility要求精确Qwen model-state/native MTP类型、解析出的Qwen target architecture，以及所有审计过的QSA/GDN/PLE target和draft backend-builder pairs。unknown consumers、context parallelism、sparse KV offload、realtime media仍保持exact CPU同步；runner PP guard优先。（L9–L9）
- **S2** text与普通非实时多模态共享该能力；其他模型原行为不变。现有D2H producer/CPU consumer方法体不改；QSA graph capture、capture-grid、sort与connector变化不属于此PR。（L9–L15）
- **S3** 本地21项结果不等于native runtime/NPU correctness。Windows无Torch导致native pytest collection不可用，无Bash导致full format.sh ci不可用；新native CI仍待提交后验证，早先green CI只覆盖旧opt-in版本。（L20–L25）
- **S4** 源码历史刷新及三个connector regression的stand-in检查不表示该feature增加了connector改动；正文明确main/release的feature delta保持一致，各base继承自己的runner差异，AscendConfig/KV connector与测试匹配各自base。（L23–L24）

### 易误读点

- **X1** 不能写成所有Qwen/所有MRV2配置无条件取消全部D2H或所有CPU同步；必须保留已审计消费者、device精确信息和guard fallback。（L5–L11）
- **X2** 不能反写成需要环境变量或opt-in开关，也不能套入该PR历史版本中的early-queue、QSA图捕获或connector机制。（L7–L15）
- **X3** 不能把21个stand-in case、静态检查或旧green CI升级成default-on精确代码树的native/NPU正确性或实测性能证明。（L19–L26）

<details>
<summary>核对本条引用原文</summary>

**M1**

正文 L5–L5：

> Audited Qwen3.8 Flash Next Model Runner V2 consumers automatically skip the redundant exact-count D2H copy and synchronized CPU mirror update. Exact positions, execution lengths, KV slots and accepted recurrent state remain device-based, following the existing paired exemption used by DeepSeek4.1.

**M2**

正文 L7–L11：

> The capability is enabled by default without an additional-config flag or environment variable. AscendConfig has no changes in this PR.
> 
> Eligibility is still checked once after KV initialization: exact Qwen model-state/native MTP types, resolved Qwen target architecture, and all audited QSA/GDN/PLE target and draft backend-builder pairs. Unknown consumers, context parallelism, sparse KV offload and realtime media retain exact CPU synchronization; the runner's PP guard still has priority. Text and ordinary non-realtime multimodal requests share this capability.
> 
> The model state drains the previous copy stream once before enabling the exemption and freezes the result for its initialized lifetime. The shared runner receives only eight added lines for optional model-state initialization and capability lookup. Existing D2H producer/CPU consumer method bodies and unrelated models remain unchanged. QSA graph capture, capture-grid, sort and connector changes are outside this PR.

正文 L15–L15：

> Yes. Eligible Qwen3.8 Flash Next MRV2 configurations use the synchronization optimization automatically, with no configuration switch. Other models keep their existing behavior. The eligibility guards and initialized-lifetime policy remain in place.

**N1**

正文 L11–L11：

> The model state drains the previous copy stream once before enabling the exemption and freezes the result for its initialized lifetime. The shared runner receives only eight added lines for optional model-state initialization and capability lookup. Existing D2H producer/CPU consumer method bodies and unrelated models remain unchanged. QSA graph capture, capture-grid, sort and connector changes are outside this PR.

**N2**

正文 L19–L20：

> - Eight regression functions, 21 parameterized cases, cover automatic initialization with no opt-in field, text/ordinary multimodal paths, unsupported model/speculator/target/draft consumers, DCP/PCP, sparse offload, realtime media, empty inventories, frozen decisions, copy draining and failure fallback.
> - All 21 cases passed against each checkout using the existing local runtime stand-ins. The new default-on initialization regression fails against the previous opt-in implementation. These are local stand-in results, not native runtime or NPU correctness results.

**N3**

正文 L25–L26：

> - Native pytest collection is unavailable on this Windows host because Torch is absent. Full `bash format.sh ci` is unavailable because Bash is absent. New native CPU/full-hook CI results are pending this push. Earlier green CI runs validate the previous opt-in revisions, not these updated commits.
> - Exact-tree NPU output/cache validation and a controlled performance comparison for the default-on revision remain pre-merge validation.

**S1**

正文 L9–L9：

> Eligibility is still checked once after KV initialization: exact Qwen model-state/native MTP types, resolved Qwen target architecture, and all audited QSA/GDN/PLE target and draft backend-builder pairs. Unknown consumers, context parallelism, sparse KV offload and realtime media retain exact CPU synchronization; the runner's PP guard still has priority. Text and ordinary non-realtime multimodal requests share this capability.

**S2**

正文 L9–L15：

> Eligibility is still checked once after KV initialization: exact Qwen model-state/native MTP types, resolved Qwen target architecture, and all audited QSA/GDN/PLE target and draft backend-builder pairs. Unknown consumers, context parallelism, sparse KV offload and realtime media retain exact CPU synchronization; the runner's PP guard still has priority. Text and ordinary non-realtime multimodal requests share this capability.
> 
> The model state drains the previous copy stream once before enabling the exemption and freezes the result for its initialized lifetime. The shared runner receives only eight added lines for optional model-state initialization and capability lookup. Existing D2H producer/CPU consumer method bodies and unrelated models remain unchanged. QSA graph capture, capture-grid, sort and connector changes are outside this PR.
> 
> ### Does this PR introduce _any_ user-facing change?
> 
> Yes. Eligible Qwen3.8 Flash Next MRV2 configurations use the synchronization optimization automatically, with no configuration switch. Other models keep their existing behavior. The eligibility guards and initialized-lifetime policy remain in place.

**S3**

正文 L20–L25：

> - All 21 cases passed against each checkout using the existing local runtime stand-ins. The new default-on initialization regression fails against the previous opt-in implementation. These are local stand-in results, not native runtime or NPU correctness results.
> - Ruff check/format, Codespell, Markdownlint CLI 0.45.0, Python compilation, whitespace, forbidden imports, boolean context managers, long-function and package-init checks passed.
> - Focused mypy checks for Python 3.10/3.11/3.12 passed for the policy, model state and regression test, with unavailable native imports skipped. The explicit missing-config fallback is retained, resolving the earlier CI union-attr error without reintroducing the opt-in flag.
> - Verified the same five-file feature additions on main and release, unchanged from the previously submitted feature delta. Existing branch-specific runner differences are inherited from each base; AscendConfig, KV connector and connector tests match their respective bases. The producer/consumer/eligibility methods and model state are preserved.
> - Refreshed the source history onto current upstream bases so CI no longer replays historical connector edits over the upstream finalize_step forwarding. The three actual connector regressions fail against the old main wrapper and pass against the refreshed wrapper with both upstream API stand-ins; the release wrapper remains passing. This is a local stand-in check, not a full native CPU run.
> - Native pytest collection is unavailable on this Windows host because Torch is absent. Full `bash format.sh ci` is unavailable because Bash is absent. New native CPU/full-hook CI results are pending this push. Earlier green CI runs validate the previous opt-in revisions, not these updated commits.

**S4**

正文 L23–L24：

> - Verified the same five-file feature additions on main and release, unchanged from the previously submitted feature delta. Existing branch-specific runner differences are inherited from each base; AscendConfig, KV connector and connector tests match their respective bases. The producer/consumer/eligibility methods and model state are preserved.
> - Refreshed the source history onto current upstream bases so CI no longer replays historical connector edits over the upstream finalize_step forwarding. The three actual connector regressions fail against the old main wrapper and pass against the refreshed wrapper with both upstream API stand-ins; the release wrapper remains passing. This is a local stand-in check, not a full native CPU run.

**X1**

正文 L5–L11：

> Audited Qwen3.8 Flash Next Model Runner V2 consumers automatically skip the redundant exact-count D2H copy and synchronized CPU mirror update. Exact positions, execution lengths, KV slots and accepted recurrent state remain device-based, following the existing paired exemption used by DeepSeek4.1.
> 
> The capability is enabled by default without an additional-config flag or environment variable. AscendConfig has no changes in this PR.
> 
> Eligibility is still checked once after KV initialization: exact Qwen model-state/native MTP types, resolved Qwen target architecture, and all audited QSA/GDN/PLE target and draft backend-builder pairs. Unknown consumers, context parallelism, sparse KV offload and realtime media retain exact CPU synchronization; the runner's PP guard still has priority. Text and ordinary non-realtime multimodal requests share this capability.
> 
> The model state drains the previous copy stream once before enabling the exemption and freezes the result for its initialized lifetime. The shared runner receives only eight added lines for optional model-state initialization and capability lookup. Existing D2H producer/CPU consumer method bodies and unrelated models remain unchanged. QSA graph capture, capture-grid, sort and connector changes are outside this PR.

**X2**

正文 L7–L15：

> The capability is enabled by default without an additional-config flag or environment variable. AscendConfig has no changes in this PR.
> 
> Eligibility is still checked once after KV initialization: exact Qwen model-state/native MTP types, resolved Qwen target architecture, and all audited QSA/GDN/PLE target and draft backend-builder pairs. Unknown consumers, context parallelism, sparse KV offload and realtime media retain exact CPU synchronization; the runner's PP guard still has priority. Text and ordinary non-realtime multimodal requests share this capability.
> 
> The model state drains the previous copy stream once before enabling the exemption and freezes the result for its initialized lifetime. The shared runner receives only eight added lines for optional model-state initialization and capability lookup. Existing D2H producer/CPU consumer method bodies and unrelated models remain unchanged. QSA graph capture, capture-grid, sort and connector changes are outside this PR.
> 
> ### Does this PR introduce _any_ user-facing change?
> 
> Yes. Eligible Qwen3.8 Flash Next MRV2 configurations use the synchronization optimization automatically, with no configuration switch. Other models keep their existing behavior. The eligibility guards and initialized-lifetime policy remain in place.

**X3**

正文 L19–L26：

> - Eight regression functions, 21 parameterized cases, cover automatic initialization with no opt-in field, text/ordinary multimodal paths, unsupported model/speculator/target/draft consumers, DCP/PCP, sparse offload, realtime media, empty inventories, frozen decisions, copy draining and failure fallback.
> - All 21 cases passed against each checkout using the existing local runtime stand-ins. The new default-on initialization regression fails against the previous opt-in implementation. These are local stand-in results, not native runtime or NPU correctness results.
> - Ruff check/format, Codespell, Markdownlint CLI 0.45.0, Python compilation, whitespace, forbidden imports, boolean context managers, long-function and package-init checks passed.
> - Focused mypy checks for Python 3.10/3.11/3.12 passed for the policy, model state and regression test, with unavailable native imports skipped. The explicit missing-config fallback is retained, resolving the earlier CI union-attr error without reintroducing the opt-in flag.
> - Verified the same five-file feature additions on main and release, unchanged from the previously submitted feature delta. Existing branch-specific runner differences are inherited from each base; AscendConfig, KV connector and connector tests match their respective bases. The producer/consumer/eligibility methods and model state are preserved.
> - Refreshed the source history onto current upstream bases so CI no longer replays historical connector edits over the upstream finalize_step forwarding. The three actual connector regressions fail against the old main wrapper and pass against the refreshed wrapper with both upstream API stand-ins; the release wrapper remains passing. This is a local stand-in check, not a full native CPU run.
> - Native pytest collection is unavailable on this Windows host because Torch is absent. Full `bash format.sh ci` is unavailable because Bash is absent. New native CPU/full-hook CI results are pending this push. Earlier green CI runs validate the previous opt-in revisions, not these updated commits.
> - Exact-tree NPU output/cache validation and a controlled performance comparison for the default-on revision remain pre-merge validation.

</details>

