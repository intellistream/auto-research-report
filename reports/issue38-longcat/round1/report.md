# Search screening — real LongCat run

- generated: 2026-11-08T14:34:43+00:00
- window: 2026-11-03 (Asia/Shanghai)

## Funnel

| metric | value |
|---|---:|
| discovered | 31 |
| initial_relevant | 18 |
| initial_likely_irrelevant | 10 |
| initial_judged_irrelevant | 0 |
| initial_uncertain | 3 |
| reviewed | 10 |
| verified_irrelevant | 4 |
| retained | 27 |
| review_requests | 20 |
| review_skipped | 0 |
| review_errors | 0 |
| fanout_requests | 0 |
| llm_calls | 4 |
| llm_calls_initial | 2 |
| llm_calls_verify | 2 |
| prompt_tokens | 26810 |
| completion_tokens | 7513 |
| usage_estimated | False |
| failed_checkpoints | 1 |
| records_collected | 0 |
| screen_seconds | 145.3 |

## Every candidate

| repo | PR | title | object | action | initial | final | decision | reason |
|---|---:|---|---|---|---|---|---|---|
| vllm | 56076 | [KV Offload] Refactor cpu offloading - calculate gpu pointer | KV Cache / kv-connector offloading worke | 重构 worker 接口，device pointer resolution h | relevant | relevant | selected | 重构 KV offload worker 接口，把逻辑 block ID 到设备指针的解析统一提前做一次，属真实执行路径 |
| vllm | 56102 | [Bugfix][Kernel] Fix cooperative top-k dispatch on SM110 | Kernel / Attention top-k dispatcher | Exclude SM110 from the cooperative path  | relevant | relevant | selected | 修复 SM110 上 cooperative top-k kernel 因 cluster 尺寸超限导致 warmup  |
| vllm | 56996 | [Perf][Attention] Source Triton metadata builder geometry fr | Attention / TritonAttentionMetadataBuild | reads both from the group's `kv_cache_sp | relevant | relevant | selected | 修正 Triton attention metadata builder 按 KV-cache group 的 spec |
| vllm | 57245 | [LoRA] Add DeepSeek V4.1 language-model adapter support | 权重与显存加载（LoRA 适配层）、Attention（grouped outp | 注册语言模型 LoRA 投影映射、将 LoRA 贡献应用到 grouped ou | irrelevant(likely) | relevant | selected | 为 DeepSeek V4.1 新增 LoRA 支持并修改真实推理路径中的投影计算与 GEMM 行为，涉及运行时执行路径 |
| vllm | 57474 | [Perf][KV Offload] Publish async lookup results per request  | 调度 / KV offload AsyncLookupManager | publishes a request group's result as so | relevant | relevant | selected | 让 AsyncLookupManager 按 request group 提前发布已完成的 lookup 结果，属调度/ |
| vllm | 57519 | [Bugfix][Benchmark] Fail streams that end in a server error  | Serving（benchmark 客户端） | 将收到 error event 的流标记为失败而非成功，保留部分 generat | irrelevant(likely) | irrelevant | excluded | 仅修改 benchmark 客户端对响应流的成功/失败分类逻辑，不触及模型推理、服务引擎或 kernel 路径。 |
| vllm | 58868 | [Perf][Model Loader] Fault in mmap'd weight pages before hos | 权重与显存加载 / model loader | adds `copy_weight_(dst, src)`… On an int | relevant | relevant | selected | 在集成 GPU 上先把 mmap 权重页在 CPU 上 fault 一遍再做 H2D copy，属权重加载路径的性能优化 |
| vllm | 60177 | [Bugfix][Benchmark] Preserve Rust SSE payloads across chunks | Serving（benchmark 客户端） | 保留跨 HTTP chunk 边界的 SSE 文本与 usage、规范化 CRL | irrelevant(likely) | irrelevant | excluded | 仅修复 Rust benchmark 客户端的 SSE 数据丢失问题，不触及模型推理、服务引擎或 kernel 路径。 |
| vllm | 60213 | [Metrics][Frontend] Expose request render duration metric | Serving（OnlineRenderer 前端渲染路径） | 新增 vllm:request_render_duration_seconds  | irrelevant(likely) | relevant | selected | 在真实服务路径的 OnlineRenderer 边界新增渲染阶段耗时指标，虽为纯观测性改动但落在运行时执行路径上。 |
| vllm | 60339 | [Spec Decode][MRV2] Suffix decoding speculator for Model Run | Spec Decode / Model Runner V2 speculator | it runs on Model Runner V2 with a GPU sp | relevant | relevant | selected | 把 suffix speculator 迁到 MRV2 并用 GPU speculator，去掉 host sync、支 |
| vllm | 61162 | [Bugfix][MRV2][LoRA] Disable KV-sharing fast prefill for LoR | MRV2 / KV-sharing fast prefill + LoRA | batches containing LoRA use regular pref | relevant | relevant | selected | 修复 MRV2 KV-sharing fast prefill 在 LoRA batch 下导致错误输出/非法内存访问， |
| vllm | 61194 | [Bugfix][Watermarking] Skip incomplete opening contexts | Watermarking 采样与投机解码路径（gpu_sampler、spec_ | 跳过不完整开头上下文的水印，将不完整上下文掩码与现有采样掩码合并 | irrelevant(likely) | relevant | selected | 改动落在真实采样与投机解码执行路径，跳过不完整开头上下文会改变生成与采样行为，可能影响推理输出与检测可用性。 |
| vllm | 61435 | [ROCm][Perf][Kimi-K3] Specialized decode on MI355X: K1/K2 +  | Kernel / 调度 / Kimi-K3 specialized decode | runs each MoE decoder layer on persisten | relevant | relevant | selected | 为 Kimi-K3 在 MI355X 提供 specialized decode，用 persistent FlyDSL |
| vllm | 61609 | [Attention][DCP] Support DCP on the FlashMLA sparse bf16 KV  | Attention / KV Cache / DCP | Enables decode context parallelism (DCP) | relevant | relevant | selected | 为 FLASHMLA_SPARSE 的 bf16 KV 路径开启 DCP，属 attention/KV cache 执行 |
| vllm | 61755 | [Bugfix][Kernel] Fill K-padded output in silu_and_mul_nvfp4_ | Kernel / 量化融合算子 | `silu_and_mul_nvfp4_quant` writes a K-pa | relevant | relevant | selected | 修复 silu_and_mul_nvfp4_quant 在 K-padded 输出上的 row pitch 错误，属 k |
| vllm | 61795 | [UMBP][7/10] Add standalone mode backed by a node-local serv | KV Cache / kv-connector (UMBP store) | Add the node-local UMBP server runtime a | relevant | relevant | selected | 新增 node-local UMBP server runtime，共享 DRAM pool、KV 走 HIP IPC、 |
| vllm | 62097 | [Bugfix][LoRA] Account for CLIP CLS rows in LLaVA-NeXT-Video | LoRA / 多模态 tower mapping | adds `tower_tokens_per_frame` in `__init | relevant | relevant | selected | 修正 LLaVA-NeXT-Video tower LoRA token 计数少算 CLS 行，导致 encoder p |
| vllm | 62275 | [Bugfix] Disable CUTLASS FP4 MoE backend on sm_110 | Kernel / MoE 后端选择 | Disable CUTLASS FP4 MoE backend on sm_11 | relevant | relevant | selected | 禁用 sm_110 上会 fault 的 CUTLASS FP4 MoE 后端，使其回退到可用后端，属 kernel 选 |
| vllm | 62367 | [Feature] Support batch invariance for ShortConv (LFM2) mode | Attention / SHORT_CONV_ATTN + batch inva | This PR lets `SHORT_CONV_ATTN` declare b | uncertain | uncertain | selected | 让 SHORT_CONV_ATTN 支持 batch-invariant 模式，机制上更像功能/确定性支持，是否影响推理 |
| vllm | 62470 | [Bugfix][LoRA] Scale embedding LoRA deltas by the base layer | LoRA 权重与显存加载 / 嵌入层（VocabParallelEmbeddin | 在 set_lora 中将 lora_b 按 embed_scale 缩放，匹配 | irrelevant(likely) | relevant | selected | 改动落在 LoRA 权重加载与嵌入层执行路径，修正 embed_scale 缩放会改变模型输出，且声称无逐步开销。 |
| vllm | 62802 | [EPD] Support DeepSeek-V4.1 image metadata-only inputs | EPD 多模态图像预处理 / 调度（P/D 跳过重复图像预处理） | 发布 llm_grid 元数据并在消费端重建图像占位 span，接受图像 emb | relevant | relevant | selected | 在真实执行路径上支持仅元数据图像输入，跳过重复图像预处理，并有基准数据支撑。 |
| vllm | 62966 | [Core] Add watermark_config.enforce to override request opt- | EngineCore 请求准入 / 调度器 / 水印配置 | 新增 WatermarkConfig.enforce，在请求准入阶段覆盖请求级水 | irrelevant(likely) | relevant | selected | 改动落在 EngineCore 请求准入与调度器执行路径，新增 enforce 覆盖请求级水印开关，影响服务可用性与水印 |
| vllm | 63123 | [Bugfix][Distributed] Gate FlashInfer all-reduce on 16-byte  | 通信 / Kernel（FlashInfer fused all-reduce） | 为 should_use_fi_ar 增加 16 字节行宽校验，不满足时回退 N | relevant | relevant | selected | 修复 FlashInfer all-reduce 行宽校验缺失导致的 worker 崩溃或静默错误结果，属真实执行路径上 |
| vllm | 63204 | [Refactor][ROCm][MoE] Let each AiterExperts subclass own its | Kernel / MoE（ROCm AiterExperts） | 把各量化方案的 AITER 调用参数移入叶子类，共享函数改为接收 quant_m | uncertain | uncertain | selected | 将各量化方案的 AITER 调用参数移入子类、去掉共享函数分支，属重构；正文称无数值变化，未说明对推理耗时/吞吐/显存的 |
| vllm | 63420 | [Mooncake] Support selective leases for prefix lookups | KV Cache / MooncakeStoreConnector 前缀查找 | 新增 VLLM_MOONCAKE_STORE_SELECTIVE_LEASE 模 | relevant | relevant | selected | 在真实 KV 缓存查找路径上改为选择性租约，避免无关键被续租而挤占热数据，影响缓存命中与后续请求加载。 |
| vllm | 63641 | [XPU][Test] Use current platform device in test_compile_rang | Tests / CI 构建配置 | 测试中使用 current_platform.device_type 替代硬编码 | irrelevant(likely) | irrelevant | excluded | 仅修改测试文件与 CI 配置，把硬编码 cuda 改为当前平台设备类型，未触及运行时执行路径。 |
| vllm | 64096 | [KV Connector][Spec Decode] Support lookahead block hashes i | KV Cache / KV Connector（NIXL、Mooncake、Of | 为支持的连接器启用 lookahead block hash，传播 num_ha | relevant | relevant | selected | 在 KV 连接器中支持 lookahead block hash，使兼容连接器可复用含 lookahead token  |
| vllm | 64312 | [Quantization] Support CSF-compressed NVFP4 block scales in  | 权重与显存加载 / 量化（ModelOpt NVFP4） | ModelOptNvFp4FusedMoE 接收 CSF 流参数，在所有流到达后 | relevant | relevant | selected | 在权重加载路径上支持 CSF 压缩的 NVFP4 block scales 解码，属真实执行路径上的加载改动。 |
| vllm | 64974 | [Refactor][DSv4.1] Remove duplicated code | Runtime（DeepSeek V4/V4.1 模型、Triton 内核、Fl | 移除 deepseek_v41 对 deepseek_v4 的逐字节重复代码并改 | irrelevant(likely) | relevant | selected | 改动删除了运行时模型与算子中的重复实现并调整了预热配置读取，属于真实执行路径上的重构。 |
| vllm | 64993 | [Test][KV Offload] Update stale partial-tail scheduler expec | Tests（KV connector offloading scheduler  | 更新 Mamba checkpoint 事件的 block size 与父哈希断 | irrelevant(likely) | irrelevant | excluded | 仅更新 KV offloading 调度器测试中的过期断言，未改动运行时执行路径。 |
| vllm-ascend | 20426 | [Misc]feat: adapt to vLLM main (24420b7a) | 权重与显存加载 / KV Cache（vllm-ascend 适配层） | 适配上游 WeightSource.iter_full、submit_load  | uncertain | uncertain | selected | 适配 vLLM main 的接口变更，涉及 NPU IPC 权重发送、OffloadingWorker.submit_l |

## Excluded, with the evidence

- **vllm-project/vllm#57519** [Bugfix][Benchmark] Fail streams that end in a server error event
  - reason: 仅修改 benchmark 客户端对响应流的成功/失败分类逻辑，不触及模型推理、服务引擎或 kernel 路径。
  - quote: `Benchmark client only: no model, kernel or serving path is touched.`
  - files: `benchmarks/backend_request_func.py`, `tests/benchmarks/test_endpoint_request_func_timing.py`, `vllm/benchmarks/lib/endpoint_request_func.py`
- **vllm-project/vllm#60177** [Bugfix][Benchmark] Preserve Rust SSE payloads across chunks and comments
  - reason: 仅修复 Rust benchmark 客户端的 SSE 数据丢失问题，不触及模型推理、服务引擎或 kernel 路径。
  - quote: `This modifies benchmark response clients, not model inference or the serving engine.`
  - files: `rust/src/bench/src/backends/openai_chat.rs`, `rust/src/bench/src/backends/openai_completions.rs`, `rust/src/bench/src/backends/streaming.rs`
- **vllm-project/vllm#63641** [XPU][Test] Use current platform device in test_compile_ranges
  - reason: 仅修改测试文件与 CI 配置，把硬编码 cuda 改为当前平台设备类型，未触及运行时执行路径。
  - quote: `Use `current_platform.device_type` instead of hardcoded `"cuda"` in `tests/compile/test_compile_ranges.py`, and run it in the Intel CI `Fusion Unit Tests` step.`
  - files: `.buildkite/intel_jobs/misc_intel.yaml`, `tests/compile/test_compile_ranges.py`
- **vllm-project/vllm#64993** [Test][KV Offload] Update stale partial-tail scheduler expectations
  - reason: 仅更新 KV offloading 调度器测试中的过期断言，未改动运行时执行路径。
  - quote: `This PR updates those stale expectations.`
  - files: `tests/v1/kv_connector/unit/offloading_connector/test_scheduler.py`
