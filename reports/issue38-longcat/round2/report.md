# Search screening — real LongCat run

- generated: 2026-11-08T14:52:52+00:00
- window: 2026-11-03 (Asia/Shanghai)

## Funnel

| metric | value |
|---|---:|
| discovered | 122 |
| initial_relevant | 77 |
| initial_likely_irrelevant | 42 |
| initial_judged_irrelevant | 0 |
| initial_uncertain | 3 |
| reviewed | 42 |
| verified_irrelevant | 29 |
| retained | 93 |
| review_requests | 84 |
| review_skipped | 0 |
| review_errors | 0 |
| fanout_requests | 553 |
| llm_calls | 16 |
| llm_calls_initial | 6 |
| llm_calls_verify | 10 |
| prompt_tokens | 69510 |
| completion_tokens | 17408 |
| usage_estimated | False |
| failed_checkpoints | 6 |
| records_collected | 93 |
| screen_seconds | 579.7 |

Requests by endpoint: `detail`=80, `fanout:comments`=186, `fanout:commits`=93, `fanout:reviews`=93, `fanout:timeline`=101

## Every candidate

| repo | PR | title | object | action | initial | final | decision | reason |
|---|---:|---|---|---|---|---|---|---|
| vllm | 56076 | [KV Offload] Refactor cpu offloading - calculate gpu pointer | KV Cache / KV offload connector | 重构 worker 接口，预解析 device pointer，引入 FSOff | relevant | relevant | selected | 重构 KV offload worker 接口，使设备指针解析一次完成并引入文件系统 offload 抽象基类，属真实执 |
| vllm | 56102 | [Bugfix][Kernel] Fix cooperative top-k dispatch on SM110 | Kernel / Attention top-k dispatch | 将 SM110 排除出 cooperative 路径，回退到 persisten | relevant | relevant | selected | 修复 SM110 上 cooperative top-k 因 cluster 维度超限导致 warmup 失败，属内核调 |
| vllm | 56996 | [Perf][Attention] Source Triton metadata builder geometry fr | Attention / Kernel 选择 | 从 group 的 kv_cache_spec 读取 num_kv_heads  | relevant | relevant | selected | 让 Triton attention metadata builder 从 kv_cache_spec 读取 head  |
| vllm | 57245 | [LoRA] Add DeepSeek V4.1 language-model adapter support | LoRA / 模型适配 | 注册语言模型 packed projections 与多模态映射，对 group | relevant | relevant | selected | 为 DeepSeek V4.1 语言模型启用 LoRA 并修正多模态投影绕过 adapter 的问题，属执行路径改动。 |
| vllm | 57474 | [Perf][KV Offload] Publish async lookup results per request  | KV Cache / KV offload 调度 | 每组 lookup 完成后立即发布结果，不再等待后续组 | relevant | relevant | selected | 让 AsyncLookupManager 按请求组尽早发布 lookup 结果，属 KV offload 调度路径优化。 |
| vllm | 57519 | [Bugfix][Benchmark] Fail streams that end in a server error  | Benchmark 客户端（endpoint_request_func.py / | 将先收到 token 再收到 error 事件的流判定为失败，而非成功 | irrelevant(likely) | irrelevant | excluded | 仅修改 benchmark 客户端对错误流的成功判定，不触及模型推理或服务执行路径。 |
| vllm | 58868 | [Perf][Model Loader] Fault in mmap'd weight pages before hos | 权重与显存加载 | 新增 copy_weight_，在集成 GPU 上逐页 touch src 后再 | relevant | relevant | selected | 在集成 GPU 上先触碰 mmap 权重页再拷贝，避免 page fault 发生在驱动拷贝内，属权重加载路径优化。 |
| vllm | 60177 | [Bugfix][Benchmark] Preserve Rust SSE payloads across chunks | Rust benchmark 客户端（openai_chat.rs / open | 保留跨 HTTP 分块与 CRLF/CR 帧的 SSE 文本与 usage，跳过 | irrelevant(likely) | irrelevant | excluded | 仅修复 Rust benchmark 客户端 SSE 分块与注释解析导致的数据丢失，不触及推理或服务路径。 |
| vllm | 60213 | [Metrics][Frontend] Expose request render duration metric | Serving / Frontend（OnlineRenderer 边界） | 新增 request_render_duration_seconds 直方图，用 | irrelevant(likely) | irrelevant | excluded | 纯新增 Prometheus 观测指标，不改变请求处理行为或模型输出。 |
| vllm | 60339 | [Spec Decode][MRV2] Suffix decoding speculator for Model Run | Spec Decode / Model Runner V2 | suffix 方法迁移到 MRV2，GPU speculator、无 host  | relevant | relevant | selected | 让 suffix speculator 在 MRV2 上以 GPU 运行并支持 async scheduling，属投机 |
| vllm | 61162 | [Bugfix][MRV2][LoRA] Disable KV-sharing fast prefill for LoR | MRV2 / KV-sharing prefill / LoRA | 含 LoRA 的批次回退到常规 prefill，base-only 保留 fas | relevant | relevant | selected | 修复 MRV2 KV-sharing fast prefill 与 LoRA 批次不匹配导致的错误输出/非法内存访问，属 |
| vllm | 61194 | [Bugfix][Watermarking] Skip incomplete opening contexts | Watermarking / 采样 | 在凑满 context_width 前使用普通采样，跳过水印 | relevant | relevant | selected | 跳过不完整 opening context 的水印，影响投机采样下的生成路径，属执行路径行为改动。 |
| vllm | 61435 | [ROCm][Perf][Kimi-K3] Specialized decode on MI355X: K1/K2 +  | Kernel / 调度（专用 decode 后端） | spec-verify decode 步骤在持久化 FlyDSL kernel  | relevant | relevant | selected | 为 Kimi-K3 在 MI355X 上启用专用 decode 后端，用持久化 FlyDSL kernel 替代逐算子启 |
| vllm | 61609 | [Attention][DCP] Support DCP on the FlashMLA sparse bf16 KV  | Attention / KV Cache（DCP） | 解除 FLASHMLA_SPARSE bf16 路径在 DCP 下的 NotIm | relevant | relevant | selected | 为 FlashMLA sparse bf16 KV 路径启用 DCP，属 attention/KV 执行路径扩展。 |
| vllm | 61755 | [Bugfix][Kernel] Fill K-padded output in silu_and_mul_nvfp4_ | Kernel / 量化融合 | 按输出宽度写入 K-padded 行距与 scale tile，padding  | relevant | relevant | selected | 修复 silu_and_mul_nvfp4_quant 在 K-padded 输出上的行距错误，属内核正确性修复。 |
| vllm | 61795 | [UMBP][7/10] Add standalone mode backed by a node-local serv | KV Cache / KV connector（UMBP） | 新增 node-local server、共享 DRAM pool、HIP IP | relevant | relevant | selected | 新增 node-local UMBP server 运行时与共享 DRAM pool，属 KV connector/服务 |
| vllm | 62097 | [Bugfix][LoRA] Account for CLIP CLS rows in LLaVA-NeXT-Video | LoRA / 多模态 tower | 用 get_num_image_tokens() 计算 tower_tokens | relevant | relevant | selected | 修正 LLaVA-NeXT-Video tower LoRA 的 token 计数，修复引擎启动失败与运行时映射错位。 |
| vllm | 62275 | [Bugfix] Disable CUTLASS FP4 MoE backend on sm_110 | Kernel / MoE 后端选择 | 将 sm_110 排除出 CutlassExpertsFp4 支持谓词 | relevant | relevant | selected | 禁用 sm_110 上会 fault 的 CUTLASS FP4 MoE 后端，属内核后端选择修复。 |
| vllm | 62367 | [Feature] Support batch invariance for ShortConv (LFM2) mode | Attention / batch invariance | 允许 SHORT_CONV_ATTN 声明 batch invariance，解 | relevant | relevant | selected | 让 SHORT_CONV_ATTN 支持 batch-invariant 模式，属注意力/确定性执行路径改动。 |
| vllm | 62470 | [Bugfix][LoRA] Scale embedding LoRA deltas by the base layer | LoRA / embedding | 在 set_lora 中按 embed_scale 缩放 embed_token | relevant | relevant | selected | 修正 embedding LoRA delta 未乘 embed_scale 的问题，属 LoRA 执行路径修复。 |
| vllm | 62802 | [EPD] Support DeepSeek-V4.1 image metadata-only inputs | EPD（Prefill/Decode 分离）与多模态图像预处理 | 支持 metadata-only 图像输入，P/D 跳过重复图像预处理，通过 E | relevant | relevant | selected | EPD 路径上跳过重复图像预处理，有 benchmark 显示吞吐提升、延迟下降 |
| vllm | 62966 | [Core] Add watermark_config.enforce to override request opt- | 调度 / EngineCore（vllm/v1/core/sched/sched | 新增 WatermarkConfig.enforce，在请求准入阶段覆盖请求级  | irrelevant(likely) | relevant | selected | 在 EngineCore 请求准入处新增 watermark 强制覆盖，改动落在调度器与引擎核心执行路径。 |
| vllm | 63076 | [ROCm][Perf] Triton sigmoid+bias top-k when MoE grouping eli | MoE 路由 / ROCm AITER 内核 | 当 topk_group >= num_expert_group 时用寄存器驻留 | relevant | relevant | selected | 在真实路由算子上替换为更快的 Triton sigmoid+bias top-k，有性能数字 |
| vllm | 63123 | [Bugfix][Distributed] Gate FlashInfer all-reduce on 16-byte  | 分布式通信 / FlashInfer all-reduce | 在 should_use_fi_ar 中补充 16 字节行宽检查，不满足时回退  | relevant | relevant | selected | 修复 FlashInfer all-reduce 形状门控缺失，避免 worker 崩溃或静默错误结果，影响服务可用性 |
| vllm | 63204 | [Refactor][ROCm][MoE] Let each AiterExperts subclass own its | ROCm MoE / AITER experts 内核 | 把各量化方案的 AITER 调用参数下沉到叶子类，共享函数不再按量化方案分支 | uncertain | uncertain | selected | 声称无数值变化的重构，但未给出任何性能或行为验证数据，无法判断是否影响执行路径 |
| vllm | 63420 | [Mooncake] Support selective leases for prefix lookups | KV Cache / MooncakeStoreConnector 前缀查找 | 新增 VLLM_MOONCAKE_STORE_SELECTIVE_LEASE，先 | relevant | relevant | selected | 改变 KV 前缀查找的租约策略，影响缓存命中与驱逐行为，进而影响推理性能 |
| vllm | 63434 | [Bugfix][Frontend] Pass the caller's prompt_token_ids to the | Serving | 修复调用路径，将调用者的 prompt_token_ids 传递给 derend | irrelevant(likely) | relevant | selected | 修复了非流式 chat derender 解析器无法获取 prompt token IDs 的 bug，影响推理输出正确 |
| vllm | 63614 | [Bugfix][Kernel] hadacore: fix skipped wait_group on partial | Kernel / KV Cache（hadacore reshape_and_c | 修正 diff_num_chunks 计算并新增 default 分支的 cp. | relevant | relevant | selected | 修复内核中异步拷贝等待被跳过的缺陷，避免数据损坏与崩溃，影响服务可用性 |
| vllm | 63641 | [XPU][Test] Use current platform device in test_compile_rang | Tests | 将测试中的硬编码 "cuda" 改为 current_platform.devi | irrelevant(likely) | irrelevant | excluded | 仅修改测试代码中的硬编码设备类型，使其适配 XPU 平台，不涉及运行时性能 |
| vllm | 63672 | [Fast Start] Support online FP8 and CUTLASS NVFP4 weight-cac | 权重与显存加载 / 权重缓存守护进程 | 支持在线 FP8/MXFP8 线性权重与 ModelOpt NVFP4 CUTL | relevant | relevant | selected | 让权重缓存守护进程跨重启复用在线量化权重，避免重复量化，影响启动耗时 |
| vllm | 63902 | [Rust Frontend] Add the stateless Responses API (streaming a | Serving | 新增 POST /v1/responses 端点，支持流式和非流式模式 | irrelevant(likely) | irrelevant(likely) | selected | 新增 Rust 前端的 stateless Responses API 端点，属于功能新增，未说明性能优化或可用性修复 |
| vllm | 64096 | [KV Connector][Spec Decode] Support lookahead block hashes i | KV Connector / KV Cache Manager / 调度（spe | 为 NIXL P/D、Mooncake P/D、Mooncake Store、O | relevant | relevant | selected | 扩展 lookahead block hashes 到多个 KV connector，影响 KV 复用与投机解码的哈希一 |
| vllm | 64299 | [Bugfix][KV Offload][P2P] Settle buffered terminal messages  | KV Offload / NIXL P2P 通信 | 断连后仍结算已缓冲的 TransferDone 与 AbortAck 消息，仅丢 | relevant | relevant | selected | 修复断连后已完成传输被误报失败的问题，影响 KV 加载的服务可用性 |
| vllm | 64312 | [Quantization] Support CSF-compressed NVFP4 block scales in  | 权重与显存加载 / ModelOpt 量化 | 为 ModelOptNvFp4FusedMoE 增加 CSF 压缩 block  | relevant | relevant | selected | 支持加载 CSF 压缩的 NVFP4 block scales，属权重加载路径上的真实改动 |
| vllm | 64330 | [Bugfix][ROCm][MoRIIO] Wait for MoRIIO WRITE mode completion | KV Connector / MoRIIO WRITE 与 READ 屏障 | 将 MoRIIOWrapper.waiting_for_transfer_com | relevant | relevant | selected | 把一次性 wait_all 改为 10ms 间隔轮询，显著缩短 KV 传输等待，有实测数据 |
| vllm | 64396 | [CI][XPU] Extend batch-invariance tests in Intel CI | CI | 在 Intel CI 中增加 test_batch_invariance.py  | irrelevant(likely) | uncertain(failed) | selected | 扩展 CI 中的 batch-invariance 测试覆盖范围，属于测试基础设施改进 |
| vllm | 64417 | [Perf] Skip custom-op dispatch for FlashInfer dense GEMMs in | Kernel / 自定义算子分发（FlashInfer dense GEMM） | 在 eager 模式下跳过 torch.library.custom_op 分发 | relevant | relevant | selected | 削减 eager 模式下 FlashInfer dense GEMM 的每调用主机开销，有微基准数字 |
| vllm | 64442 | [Perf][DSpark][DSv4.1] Fuse the Markov sampling loop on NVID | Kernel / 采样（DSpark spec decode，NVIDIA） | 通过 sample_sequential 钩子用 bias GEMM 加两个 T | relevant | relevant | selected | 把 DSpark Markov 采样循环融合为两个 Triton 内核，有内核时间与端到端数据 |
| vllm | 64487 | [MM] Support mm_device_do_normalize for gemma3. | Kernel / 多模态输入归一化（FusedMMInputNorm） | 通过 view 将 BCHW 布局转换为 BCL，使 fused_mm_inpu | relevant | relevant | selected | 让 FusedMMInputNorm 支持 BCHW 布局以支持 gemma3 的 mm_device_do_norma |
| vllm | 64558 | [Bugfix][KV Offload] Count each key once per request toward  | KV Offload / CPUOffloadingManager 调度 | 让每个键在每个请求中只向 store_threshold 计数一次，重试与抢占后 | relevant | relevant | selected | 修正 KV offload 的 store_threshold 计数逻辑，影响 CPU 分层准入与调度行为 |
| vllm | 64626 | [Bugfix][Rust Frontend] Don't count content-free chunks as s | Runtime（基准测试工具） | 修复流式输出计数逻辑，排除无内容的 role-only chunk | relevant | relevant | selected | 修复 vllm-bench 基准测试工具中 TTFT 和 ITL 的测量错误，直接影响推理性能度量的准确性 |
| vllm | 64651 | [XPU][CI] add EPD test into intel CI | CI | 加测试 | irrelevant(likely) | irrelevant | excluded | 仅向 CI 配置添加 EPD 测试任务，不改变运行时执行路径 |
| vllm | 64686 | [Bugfix][KV Offload][P2P] Clean up both roles on request fin | KV Cache / 通信 | 在请求结束时独立清理 source 和 destination 两个角色的会话， | relevant | relevant | selected | 修复 KV Offload P2P 场景下的会话生命周期 bug，避免陈旧条目累积延迟清理 |
| vllm | 64728 | [Bugfix] Stop offline beam search at the context limit | Runtime（离线 LLM API） | 当 beam 达到上下文限制时标记为完成并返回，而非继续提交 token ste | relevant | relevant | selected | 修复离线 beam search 在达到上下文限制时的崩溃，使生成能正常完成 |
| vllm | 64797 | [Recipes Tool][CPU] Remove obsolete TP/DP NUMA binding worka | Serving / 部署配置 | 移除 --tp-dp-numa-bind-workaround CLI 选项和  | relevant | relevant | selected | 移除 Recipes 中已过时的 TP/DP NUMA 绑定 workaround，依赖原生修复 |
| vllm | 64974 | [Refactor][DSv4.1] Remove duplicated code | 模型注册 | 复用缓存 | irrelevant(likely) | irrelevant | excluded | 删除 deepseek_v41 中重复代码并改为从 deepseek_v4 导入，明确声明无行为变化 |
| vllm | 64993 | [Test][KV Offload] Update stale partial-tail scheduler expec | Tests | 加测试 | irrelevant(likely) | irrelevant | excluded | 仅更新测试断言以匹配调度器契约变化，不修改运行时调度器代码 |
| vllm | 65030 | [Perf][Model] DeepSeek V4/V4.1 Vision: encode a call's image | Attention / Kernel（Vision 编码器） | 将多次 per-image ViT+aligner 调用合并为一次 forwar | relevant | relevant | selected | 将多图编码从逐图改为打包单次通过，显著提升 ViT 编码速度和 TTFT |
| vllm | 65033 | [Mamba][MRV2] Plan Triton ReplaySSM decode on the GPU and su | Runtime / 调度 / Kernel（Mamba） | 将 per-step CPU 规划替换为每 KV-cache group 每步一 | relevant | relevant | selected | 将 ReplaySSM 的每步 CPU 规划移至 GPU，消除 H2D 拷贝并启用 MRV2 |
| vllm | 65036 | [Bugfix][Frontend] Report the prompt cache split in the firs | Serving | 修启动阻塞 | irrelevant(likely) | irrelevant | excluded | 修复流式响应首块缺少 prompt_tokens_details 的 bug，属功能正确性修复，与推理性能无关 |
| vllm | 65041 | [Bugfix][MRV2][Spec Decode] Keep P/D prompt tails on FULL gr | 调度 / Runtime（Spec Decode + KV Connector） | 修改 graph 拒绝条件，仅在 batch 不是 decode_graph_e | relevant | relevant | selected | 修复 P/D decode 实例上 adaptive verification 导致 FULL graph 被错误拒绝的 |
| vllm | 65047 | [XPU] update triton-xpu 3.9.0 shim layer | Kernel（shim 层） | 更新 triton-xpu 3.9.0 shim layer 以支持 torch | uncertain | uncertain | selected | 标题和正文仅说明更新 triton-xpu shim layer，无具体改动内容，无法判断是否影响运行时 |
| vllm | 65050 | [Kernel] Enable CuteDSL GDN prefill on SM110 | Kernel（Mamba GDN prefill） | 允许 cutedsl GDN prefill 在 SM110 上运行，修复 SM | relevant | relevant | selected | 启用 CuteDSL GDN prefill 在 SM110 上运行，并修复 kernel launch 配置，有 TT |
| vllm | 65051 | [Bugfix][LoRA] Skip MoE-LoRA shrink/expand when no LoRA is a | Kernel（LoRA MoE） | 当 num_active_loras == 0 时跳过 _fused_moe_l | relevant | relevant | selected | 修复 MoE-LoRA 在无活跃 LoRA 时启动零维度 Triton grid 导致的段错误 |
| vllm | 65060 | [Bugfix][KV Connector] Fix KV role detection for MultiConnec | KV Cache / 调度 | 让 is_kv_producer 和 is_kv_consumer 跟随子 co | relevant | relevant | selected | 修复 MultiConnector 的 KV role 检测，使 scheduler 正确延迟释放 block，避免 K |
| vllm | 65091 | [Bugfix][CI/Build] Use compilation config to control breakab | Runtime / 构建配置 | 使用 compilation config 控制 breakable cuda  | uncertain | uncertain | selected | 标题说明用 compilation config 控制 breakable cuda graph，但正文几乎为空，无法判 |
| vllm | 65093 | [Bugfix][Pooling] Fix scoring token limits with MistralToken | Pooling 评分入口的文本截断工具（vllm/entrypoints/poo | 对 MistralTokenizer 改用编码后解码前缀确定截断点，替代 ret | irrelevant(likely) | relevant | selected | 修复 MistralTokenizer 下截断逻辑的 TypeError，使带 token 上限的评分请求从失败变为可用 |
| vllm | 65097 | [XPU][CI]Increase memory for Quantization test and deselect  | CI 构建配置（.buildkite/intel_jobs） | 提高量化测试的内存请求并取消一个超时用例 | irrelevant(likely) | irrelevant | excluded | 仅调整 CI 构建资源与用例选择，未触及运行时执行路径。 |
| vllm | 65127 | [Bugfix] Validate global model seed range | Runtime（配置验证） | 将 ModelConfig.seed 限制在 [0, 2**32-1] 范围内， | relevant | relevant | selected | 在配置时验证 model seed 范围，避免 EngineCore 启动后才失败 |
| vllm | 65152 | [Kernel] Enable Step5 SwiGLU in TRTLLM MoE | Kernel（MoE） | 启用 Step5 SwiGLU 在 TRTLLM MoE 路径中 | relevant | relevant | selected | 启用 Step5 SwiGLU 在 TRTLLM MoE 中，有显著 decode 和 prefill 性能提升数据 |
| vllm | 65153 | [Bugfix][Step5] Size the KV block to the CSA tail ring | KV Cache | 修启动阻塞，自动选择足够大的 block size | relevant | relevant | selected | 修复启动崩溃，使 FP8 KV cache 无需手动指定 block-size 即可启动，直接影响服务可用性 |
| vllm | 65174 | [Bugfix][Kimi-VL] Set pad_token_id explicitly in KimiVLConfi | 模型配置加载（vllm/transformers_utils/configs/k | 在调用 super().__init__ 前显式赋值 pad_token_id， | irrelevant(likely) | relevant | selected | 修复 KimiVLConfig 构造时的 TypeError，属模型配置加载路径上的可用性修复。 |
| vllm | 65175 | [Spec Decode] Support XPress + Acceptance Estimator | 调度 | 改调度机制，将 XPress 接入接受度估计器 | relevant | relevant | selected | 将 XPress 接入接受度估计器，修复 AV 开启后性能下降 3 倍的问题，有 benchmark 数据 |
| vllm | 65185 | [Compile] Fix compile warning topk `csrc/topk_histogram_4096 | CUDA kernel 源码（csrc/topk_histogram_4096* | 移除函数模板重声明中的默认参数以消除编译告警 | irrelevant(likely) | irrelevant | excluded | 仅消除 CUDA 编译告警，未改变 kernel 行为或执行路径。 |
| vllm | 65199 | [Docs] List the Nemotron-3-Diarization plugin | Docs（模型支持文档） | 列出 Nemotron-3-Diarization 插件，并说明模型位于插件而非 | irrelevant(likely) | irrelevant | excluded | 改动仅在支持模型文档中新增插件条目，未改变 vLLM 执行路径。 |
| vllm | 65225 | [Bugfix] Pad extensible KV cache segments instead of roundin | KV Cache | 修启动阻塞，改用 padding 替代块数舍入 | relevant | relevant | selected | 修复 KV cache 块数舍入问题，避免启动失败和显存浪费，直接影响服务可用性与显存 |
| vllm | 65226 | [Bugfix][Multimodal] Pad MiniMax-M3 encoder graph cu_seqlens | Attention | 融合计算，用零长度序列填充替代额外注意力序列 | relevant | relevant | selected | 修复多模态编码器图 cu_seqlens 填充方式，避免对填充行执行完整自注意力，提升推理速度 |
| vllm | 65238 | [CI/Build] Add batch-invariance auto-label rule | CI/构建与开发工具（GitHub 标签自动化） | 为 batch-invariance 标签添加 Mergify 与 issue  | irrelevant(likely) | irrelevant | excluded | 仅新增 CI 自动标签规则，不触及运行时或性能执行路径。 |
| vllm | 65245 | [Bugfix][Benchmark] Skip the client-side chat template on ch | Benchmark/Serving 客户端（vllm/benchmarks 数据 | 对 chat 后端默认跳过客户端 chat template，避免服务端二次套用 | irrelevant(likely) | relevant | selected | 修复基准客户端对 chat 后端重复套用 chat template 的问题，直接改变发送的输入 token 数。 |
| vllm-ascend | 17366 | [Performance][RFork] Deduplicate tensor scans and reuse layo | 权重与显存加载 | 复用缓存，去重张量扫描，复用注册清单与布局摘要 | relevant | relevant | selected | 减少 RFork 加载开销，去重张量扫描并复用布局摘要，影响权重加载性能 |
| vllm-ascend | 18459 | [Feature][EPLB] Fix w4a8 mxfp eplb main | Kernel | 改权重处理与 GMM 执行路径，支持专家权重列表 | relevant | relevant | selected | 启用 W4A8-MXFP 量化的 EPLB 支持，修复运行时错误，涉及专家权重加载与 GMM 执行路径 |
| vllm-ascend | 18546 | [Refactor][Ops] Replace custom MoeGatingTopK with CANN nativ | Kernel | 融合计算，用原生算子替换自定义实现 | relevant | relevant | selected | 用 CANN 原生算子替换自定义 MoeGatingTopK，移除重复实现，影响 MoE 推理执行路径 |
| vllm-ascend | 18642 | [v0.30.0][BugFix][Model] Apply DeepSeek-V4 attention sinks t | 权重与显存加载 | 修权重加载路径，通过 weight_loader 写入 | relevant | relevant | selected | 修复 DeepSeek-V4 attention sink 加载绕过 weight_loader 的问题，影响在线权重更 |
| vllm-ascend | 19361 | [Feature][KVCache] Support PCP for Mooncake layerwise poolin | KV Cache | 改调度机制，为每个 PCP rank 分配独立会话 | relevant | relevant | selected | 支持 Mooncake layerwise pooling 的 PCP，修复连接器初始化失败，影响 KV cache 服 |
| vllm-ascend | 19512 | [Feature][SpecDecode] Enable DFlash2 full ACL graph drafting | Runtime | 改执行模式，支持完整图捕获与重放 | relevant | relevant | selected | 启用 DFlash2 完整 ACL 图捕获与重放，减少 eager 执行开销，影响推理性能 |
| vllm-ascend | 19926 |  [Performance][DSv4.1][no piecewise] Trim the last KV-source | Runtime | 减少计算，修剪无效层执行，注册自定义算子 | relevant | relevant | selected | 修剪解码器重放中最后一个 KV-source 层的无效计算，并修复 torch.compile 下的分支问题，提升推理速 |
| vllm-ascend | 20275 | [Doc][Misc] Update GLM5.3-Flash tutorial with SSD offloading | Docs（GLM5.3-Flash 教程）与 KV Cache 池 worker | 更新 A2 部署配置、启用 Mooncake SSD offloading，并声 | irrelevant(likely) | uncertain | selected | 主体是教程文档，但同时声称修复了 LayerwiseKVPoolWorker 的类型错误，而改动文件清单只列出 Mark |
| vllm-ascend | 20348 | [Refactor] Separate AscendStore pool scheduler modes | KV Cache（AscendStore pool scheduler、in-f | 抽取共享调度请求跟踪、元数据与缓存生命周期到 BaseKVPoolSchedul | irrelevant(likely) | relevant | selected | 改动落在 KV Cache 池调度器的真实执行路径，虽声明为内部重构且无 benchmark，仍可能影响传输/调度行为。 |
| vllm-ascend | 20407 | [BugFix] Fix native MLA Q_B packing for padded heads | Kernel | 修权重准备，用 clone 替代 contiguous | relevant | relevant | selected | 修复原生 MLA Q_B 权重填充头打包错误，恢复正确的投影输出，影响推理正确性与性能 |
| vllm-ascend | 20409 | [Doc][Misc] Fix TITO setup and response examples in the RL g | Docs | 修正 TITO 环境变量、serving 模式说明与请求/响应示例 | irrelevant(likely) | irrelevant | excluded | 仅修改 RL 指南文档，无运行时代码改动。 |
| vllm-ascend | 20426 | [Misc]feat: adapt to vLLM main (24420b7a) | 权重与显存加载、KV Cache、NPU IPC 打包发送 | 适配 vLLM main 的 WeightSource/ParamMeta 接口 | relevant | relevant | selected | 改动落在权重加载与 KV Cache 协调器等真实执行路径组件，适配上游接口变更并新增参数转发，可能影响加载与缓存管理行 |
| vllm-ascend | 20433 | [Performance] Shard GLM-5.3-Flash KPool indexer prefill quer | Attention、Kernel、调度 | 将 prefill query 行按 TP rank 分片，仅计算本 rank  | relevant | relevant | selected | 在真实执行路径上把 KPool indexer 的 prefill query 行按 TP 分片，消除冗余计算，直接减少 |
| vllm-ascend | 20446 | [BugFix] Apply draft post-processing for DFlash2 on Model Ru | Serving、权重与显存加载 | 在加载 draft 模型并恢复 target 配置后调用可选的 post_pro | relevant | relevant | selected | 修复 Model Runner V2 下 DFlash2 draft 加载跳过 post_process 钩子导致 dr |
| vllm-ascend | 20448 | [Doc] Remove forced eager mode from GLM W4A4 single-node exa | Docs | 移除示例命令中的 --enforce-eager 及其参数说明 | irrelevant(likely) | irrelevant | excluded | 仅删除文档示例中的 --enforce-eager 参数，未改动运行时代码或测试。 |
| vllm-ascend | 20450 | [Feature][v0.32.0rc] Enable GLM-5.3-Flash NoPE MLA Prolog V3 | Kernel、Attention | 对符合条件的 GLM-5.3-Flash NoPE 层自动选择 torch_np | relevant | relevant | selected | 在真实执行路径上为 GLM-5.3-Flash NoPE 层自动选择 Prolog V3 kernel，属于算子/内核层 |
| vllm-ascend | 20487 | [CI] Make the gitleaks secret scan effective in CI | CI | 把 CI 下被跳过的 gitleaks 扫描替换为对 PR 新增提交的真实扫描 | irrelevant(likely) | irrelevant | excluded | 仅修复 CI 中的 gitleaks 密钥扫描脚本，属 CI/工具基础设施。 |
| vllm-ascend | 20509 | [CI][Model] Add Qwen3.8 Flash Next performance nightly cases | CI/测试基础设施（Nightly 性能用例、模型与数据集注册） | 新增 YAML 性能回归用例并注册模型工件与数据集 | irrelevant(likely) | irrelevant(likely) | selected | 仅新增 Nightly 性能回归用例与模型/数据集注册，未改动服务实现或执行路径。 |
| vllm-ascend | 20534 | [Doc] Translated Doc files 2026-11-01 | Docs | 翻译 66 个文档文件 | irrelevant(likely) | irrelevant(likely) | selected | 纯文档翻译，未触及任何运行时代码。 |
| vllm-ascend | 20567 | [Feature] Add INT8 GLM5.3-Flash KPool indexer with managed s | KV Cache、Attention、Kernel | 新增 INT8 PoolKeyIndexer 路径，量化压缩键和查询为 INT8 | relevant | relevant | selected | 为 GLM-5.3-Flash 在 A3 上新增 opt-in INT8 KPool indexer 路径，量化压缩键和 |
| vllm-ascend | 20601 | [releases/v0.32.0rc][Feature] Add INT8 GLM5.3-Flash KPool in | KV Cache、Attention、Kernel | 回移 INT8 KPool indexer 集成，存储 INT8 压缩键并带 m | relevant | relevant | selected | 将 #20567 的 INT8 GLM-5.3-Flash KPool indexer 集成回移至 v0.32.0rc  |
| vllm-ascend | 20605 | [BugFix][KV Pool] Ack unallocated Mooncake V2 prefills and r | KV Cache / 调度（pull_scheduler.py、base_sch | 对未分配的远端预填充发送 DONE_RECVING 并清标志；截断后清空并重建  | relevant | relevant | selected | 修复远端预填充未确认与截断哈希重建，直接影响 KV 池复用和请求完成路径。 |
| vllm-ascend | 20617 | [BugFix][Attention] Identify V2 EAGLE MLA drafts from upstre | Attention / 模型配置（MLA 构造） | 识别 upstream backends.model_tag == "eagle | relevant | relevant | selected | 修复 V2 EAGLE MLA 草稿识别，避免合法宽输入进入不支持的 MLAPO 路径，影响启动与生成。 |
| vllm-ascend | 20647 | [Doc] Remove obsolete mooncake LD_LIBRARY_PATH in AscendStor | Docs | 删除文档中过时的 LD_LIBRARY_PATH 导出行 | irrelevant(likely) | irrelevant | excluded | 仅从 KV cache pool 指南中移除过时的 LD_LIBRARY_PATH 导出说明，属文档更新。 |
| vllm-ascend | 20667 | [BugFix][Platform] Accept int8/mxfp8 kv-cache-dtype on the K | 权重与显存加载 / 配置校验（CacheConfig、KV_CACHE_DTYP | 向 KV_CACHE_DTYPES 追加 int8/mxfp8，并从当前上游成员 | relevant | relevant | selected | 修复启动期 KV cache dtype 校验拒绝 int8/mxfp8，使相关引擎配置可启动。 |
| vllm-ascend | 20680 | [Ops][BugFix] Adjust PLE block size and update Triton PLE te | Kernel / Ops（PLE prefill tile） | 将 PLE prefill tile 从 2048 通道改为 BLOCK_C=5 | relevant | relevant | selected | 调整 PLE prefill 的 Triton tile 块大小以适配 UB 容量，属真实算子执行路径改动。 |
| vllm-ascend | 20686 | [BugFix] Fix DFlash sampler test configuration and RoPE fall | Kernel/算子（rotary_embedding 的 RoPE 后端） | 将 npu_mrope 的 rotary_mode 由 "interleaved | irrelevant(likely) | relevant | selected | 修复非 Triton GPT-J 风格 RoPE 路径的 rotary_mode 取值，使该执行路径不再抛出校验错误，属 |
| vllm-ascend | 20689 | [BugFix][Attention] Defer MXFP8 and INT8 MLA projection NZ c | 权重与显存加载, Attention | 延迟 NZ 转换至 Q/KV 拆分后，避免 MXFP8/INT8 MLA 投影过 | relevant | relevant | selected | 修改 MLA 投影 NZ 转换时机，影响权重加载与推理执行路径 |
| vllm-ascend | 20691 | [Feature][Model][v0.32.0rc] Backport MiniMax M3.1 Flash DSpa | 模型注册, Attention, Kernel | 移植 MiniMax M3.1 Flash DSpark 支持，含 fused  | relevant | relevant | selected | 新增模型支持并包含 fused sparse preparation 等运行时优化 |
| vllm-ascend | 20694 | [BugFix] Restore Ascend FP8 worker dtype when registration l | KV Cache, 权重与显存加载 | 将 fp8→torch.uint8 映射改为 fp8→torch.float8_ | relevant | relevant | selected | 修复 FP8 worker 启动时 dtype 解析，影响 KV Cache 初始化与推理可用性 |
| vllm-ascend | 20697 | [Ops][BugFix] Adjust PLE block size and update Triton PLE te | Kernel | 将 Qwen4Exp PLE prefill channel tile 从 20 | relevant | relevant | selected | 调整 PLE prefill Triton tile 大小以修复编译失败，影响算子执行 |
| vllm-ascend | 20701 | [CI][Feature] Publish image build information for downstream | CI/构建与开发工具 | 采集镜像构建元数据并发布到 OBS，序列化工作流并发 | irrelevant(likely) | irrelevant | excluded | 仅新增 CI 镜像构建信息采集与 OBS 发布，未改动应用运行时或执行路径。 |
| vllm-ascend | 20706 | [Doc][Model] Remove jemalloc and LD_PRELOAD overrides from m | Docs | 删除模型指南中的 jemalloc 预加载与 LD_PRELOAD 清理命令 | irrelevant(likely) | irrelevant | excluded | 仅从模型指南删除 jemalloc/LD_PRELOAD 示例，文档改动未触及运行时实现。 |
| vllm-ascend | 20707 | [Doc][v0.32] Remove jemalloc and LD_PRELOAD overrides from m | Docs | 删除模型指南中的 jemalloc 预加载与 LD_PRELOAD 清理命令 | irrelevant(likely) | irrelevant | excluded | 与 p2 相同的文档删除改动，仅目标分支为 v0.32，未改运行时。 |
| vllm-ascend | 20708 | [Doc][v0.30] Remove jemalloc and LD_PRELOAD overrides from m | Docs | 删除模型指南中的 jemalloc 预加载与 LD_PRELOAD 清理命令 | irrelevant(likely) | irrelevant | excluded | 与 p2 相同的文档删除改动，仅目标分支为 v0.30，未改运行时。 |
| vllm-ascend | 20710 | [Cherry-pick][releases/v0.32.0rc][Feature][MRV2] Enable V2 M | Runtime/模型运行器、Attention、KV Cache | 将 pooling 模型移出 V2 黑名单；新增 encoder-only/hy | relevant | relevant | selected | 启用 MRv2 默认支持 pooling/encoder 模型，并优化 GDN prefill 以避免整缓存拷贝导致的  |
| vllm-ascend | 20718 | [BugFix] Fix GLM-5.3-Flash EPLB initialization | 权重与显存加载、调度（EPLB） | 初始化 GLM-5.3-Flash MoE 元数据使 EPLB 注册模型并绑定  | relevant | relevant | selected | 修复 EPLB 启动失败并复用已准备的专家权重/缩放列表，属真实执行路径修复。 |
| vllm-ascend | 20720 | [BugFix][v0.32.0rc] Fix GLM-5.3-Flash EPLB initialization | 权重与显存加载、调度（EPLB） | 初始化 GLM-5.3-Flash MoE 元数据使 EPLB 注册模型并绑定  | relevant | relevant | selected | p6 的 backport，修复同一 EPLB 启动失败问题。 |
| vllm-ascend | 20723 | [BugFix] Fix GLM RecoverSSM metadata on PCP prefill producer | Runtime、调度、KV Cache | 保留原始 PCP 上下文到 KDA 元数据，并在返回前用 RecoverSSM  | relevant | relevant | selected | 修复 PCP prefill producer 上 RecoverSSM 元数据与 step 注册，属真实执行路径修复。 |
| vllm-ascend | 20731 | [CI] Disable static kernels for GLM-5.3-Flash A3 PD nightly | 测试配置（Decode 模板） | 移除 enable_static_kernel: true 设置 | irrelevant(likely) | uncertain | selected | 改动落在 Decode 测试配置，移除了 static kernel 开关，但未说明该配置变化对推理性能的影响，且无 b |
| vllm-ascend | 20732 | [BugFix][Attention] Fix DCP Q replication fallback for SFA a | Attention、Runtime | use_dcp_q_replicate 在 SFA 或 LoRA 启用时不再抛  | relevant | relevant | selected | 将 DCP Q replication 在 SFA/LoRA 下由抛错改为告警并回退，属运行时行为修复。 |
| vllm-ascend | 20735 | [BugFix][v0.32.0rc] Fix GLM RecoverSSM metadata on PCP produ | Runtime、调度、KV Cache | 允许 TP1/PCP>1 GLM RecoverSSM Mooncake pre | relevant | relevant | selected | p8 的 backport，修复 PCP producer 上 RecoverSSM 元数据与 step 注册。 |
| vllm-ascend | 20745 | [v0.30.0][Doc] Translated Doc files 2026-11-03 | Docs | 翻译文档文件 | irrelevant(likely) | irrelevant | excluded | 仅翻译文档 .po 文件，无运行时代码改动。 |
| vllm-ascend | 20749 | [CI] Fix proxy support for recipe preview dispatch | CI | 修复 recipe preview dispatch 的代理支持 | irrelevant(likely) | irrelevant | excluded | 仅修改 CI workflow 的代理与容器配置，无运行时代码改动。 |
| vllm-ascend | 20753 | [Doc][Misc] Update GLM5.3-Flash disaggregated prefill deploy | Docs | 更新 GLM5.3-Flash 分离式 prefill 部署指南 | irrelevant(likely) | irrelevant | excluded | 仅更新部署文档与模板参数说明，无运行时代码改动。 |
| vllm-ascend | 20762 | [Doc][BugFix] Fix --served-model-name flag in Qwen3-30B-A3B  | Docs（Qwen3-30B-A3B 教程） | 将无效的 --served_model_name 改为 --served-mod | irrelevant(likely) | irrelevant | excluded | 仅修正教程中的 CLI 参数拼写，未触及运行时代码或执行路径。 |
| vllm-ascend | 20768 | [v0.32.0][Doc] Remove forced eager mode from GLM W4A4 single | Docs（GLM5.2 教程） | 移除 950DT 单节点 W4A4C8 示例中的 --enforce-eager | irrelevant(likely) | irrelevant | excluded | 仅从文档示例中删除 --enforce-eager，未改动运行时执行路径。 |
| vllm-ascend | 20770 | [BugFix][v0.32.0rc] Fix rotary mode in the non-Triton RoPE b | Kernel/算子（RoPE） | 将非 Triton GPT-J 风格 RoPE 路径传入的 rotary_mod | relevant | relevant | selected | 修复非 Triton RoPE 路径的 rotary_mode 参数错误，属真实执行路径修复。 |
| vllm-ascend | 20775 | [CI] Sunset the legacy A5 model test cases in the nightly CI | Tests / CI（nightly 配置与 e2e 用例） | 移除三个 A5 模型测试 yaml 及 nightly_config.yaml  | irrelevant(likely) | irrelevant | excluded | 仅删除 nightly CI 中的 A5 测试用例与配置，未触及运行时执行路径。 |
| vllm-ascend | 20779 | [CI][BugFix] Run build information collector in Python conta | CI / 构建工具（.github/workflows/_collect_bui | 将采集器改在 Ubuntu Actions 容器中运行并使用 python3 | irrelevant(likely) | irrelevant | excluded | 仅修复 CI 构建信息采集器在容器中的运行方式，未触及运行时执行路径。 |
| vllm-ascend | 20780 | [CI] Fix recipe dispatch payloads for older GitHub CLI versi | CI | 修复 recipe dispatch 的请求体与 Content-Type | irrelevant(likely) | irrelevant | excluded | 该 PR 仅修复 CI 工作流中 GitHub CLI 请求载荷格式，不涉及模型推理执行路径。 |
| vllm-ascend | 20783 | [BugFix] Revert INT8 GLM-5.3-Flash KPool support from main ( | KV Cache / Attention（KPool、PoolKeyIndexe | 回退 #20567 引入的 INT8 KPool 支持，移除 INT8 代码、测 | relevant | relevant | selected | 回退在真实执行路径上引入且测试失败的 INT8 KPool 支持，恢复可用的 BF16/FP8 路径并移除故障算子代码。 |
| vllm-ascend | 20794 | [CI][BugFix] Use Bash and workspace paths for build informat | CI | 将作业默认 shell 设为 Bash 并使用工作区相对目录 | irrelevant(likely) | irrelevant | excluded | 该 PR 仅修复 CI 构建信息采集器的默认 shell 与工作区路径，不涉及模型推理执行路径。 |

## Excluded, with the evidence

- **vllm-project/vllm#57519** [Bugfix][Benchmark] Fail streams that end in a server error event
  - reason: 仅修改 benchmark 客户端对错误流的成功判定，不触及模型推理或服务执行路径。
  - quote: `Benchmark client only: no model, kernel or serving path is touched.`
  - files: `benchmarks/backend_request_func.py`, `tests/benchmarks/test_endpoint_request_func_timing.py`, `vllm/benchmarks/lib/endpoint_request_func.py`
- **vllm-project/vllm#60177** [Bugfix][Benchmark] Preserve Rust SSE payloads across chunks and comments
  - reason: 仅修复 Rust benchmark 客户端 SSE 分块与注释解析导致的数据丢失，不触及推理或服务路径。
  - quote: `This modifies benchmark response clients, not model inference or the serving engine.`
  - files: `rust/src/bench/src/backends/openai_chat.rs`, `rust/src/bench/src/backends/openai_completions.rs`, `rust/src/bench/src/backends/streaming.rs`
- **vllm-project/vllm#60213** [Metrics][Frontend] Expose request render duration metric
  - reason: 纯新增 Prometheus 观测指标，不改变请求处理行为或模型输出。
  - quote: `Purely additive: +140/−0 lines; no change to request handling behavior or model outputs.`
  - files: `tests/entrypoints/openai/chat_completion/test_chat_error.py`, `tests/entrypoints/openai/chat_completion/test_serving_chat.py`, `tests/entrypoints/openai/completion/test_completion_error.py`, `tests/entrypoints/openai/completion/test_lora_resolvers.py`, `tests/entrypoints/openai/test_render_parity.py`, `tests/entrypoints/scale_out/token_in_token_out/test_generate_stream.py`, `tests/entrypoints/serve/tokenize/test_serving_tokenization.py`, `tests/renderers/test_metrics.py`, `vllm/renderers/metrics.py`, `vllm/renderers/online_renderer.py`
- **vllm-project/vllm#63641** [XPU][Test] Use current platform device in test_compile_ranges
  - reason: 仅修改测试代码中的硬编码设备类型，使其适配 XPU 平台，不涉及运行时性能
  - quote: `Use `current_platform.device_type` instead of hardcoded `"cuda"` in `tests/compile/test_compile_ranges.py``
  - files: `.buildkite/intel_jobs/misc_intel.yaml`, `tests/compile/test_compile_ranges.py`
- **vllm-project/vllm#64651** [XPU][CI] add EPD test into intel CI
  - reason: 仅向 CI 配置添加 EPD 测试任务，不改变运行时执行路径
  - quote: `add EPD test into intel CI`
  - files: `.buildkite/intel_jobs/misc_intel.yaml`
- **vllm-project/vllm#64974** [Refactor][DSv4.1] Remove duplicated code
  - reason: 删除 deepseek_v41 中重复代码并改为从 deepseek_v4 导入，明确声明无行为变化
  - quote: `Remove code that `deepseek_v41` duplicates from `deepseek_v4`. No behavior change.`
  - files: `tests/v1/attention/test_flashinfer_sparse_mla_sm120_api.py`, `vllm/models/deepseek_v4/attention.py`, `vllm/models/deepseek_v4/common/ops/cache_utils.py`, `vllm/models/deepseek_v4/nvidia/flashinfer_sparse.py`, `vllm/models/deepseek_v41/attention.py`, `vllm/models/deepseek_v41/common/ops/cache_utils.py`, `vllm/models/deepseek_v41/nvidia/flashinfer_sparse.py`, `vllm/models/deepseek_v41/nvidia/model.py`, `vllm/models/deepseek_v41/nvidia/specialized_decode/attention/sparse_mla.py`
- **vllm-project/vllm#64993** [Test][KV Offload] Update stale partial-tail scheduler expectations
  - reason: 仅更新测试断言以匹配调度器契约变化，不修改运行时调度器代码
  - quote: `This PR changes test assertions only; it does not change CI configuration or test markers.`
  - files: `tests/v1/kv_connector/unit/offloading_connector/test_scheduler.py`
- **vllm-project/vllm#65036** [Bugfix][Frontend] Report the prompt cache split in the first streamed usage
  - reason: 修复流式响应首块缺少 prompt_tokens_details 的 bug，属功能正确性修复，与推理性能无关
  - quote: `The first continuous-usage chunk of a Chat Completions stream now carries `prompt_tokens_details``
  - files: `tests/entrypoints/anthropic/test_messages.py`, `tests/entrypoints/openai/chat_completion/test_serving_chat.py`, `vllm/entrypoints/openai/chat_completion/serving.py`
- **vllm-project/vllm#65097** [XPU][CI]Increase memory for Quantization test and deselect timeout case in v1/shutdown
  - reason: 仅调整 CI 构建资源与用例选择，未触及运行时执行路径。
  - quote: `increase the memory request to run them on B70`
  - files: `.buildkite/intel_jobs/distributed_intel.yaml`, `.buildkite/intel_jobs/quantization_intel.yaml`
- **vllm-project/vllm#65185** [Compile] Fix compile warning topk `csrc/topk_histogram_4096_overflow.cuh`
  - reason: 仅消除 CUDA 编译告警，未改变 kernel 行为或执行路径。
  - quote: `warning #802-D: specifying a default argument when redeclaring an unreferenced function template is nonstandard`
  - files: `csrc/topk_histogram_4096.cuh`, `csrc/topk_histogram_4096_overflow.cuh`
- **vllm-project/vllm#65199** [Docs] List the Nemotron-3-Diarization plugin
  - reason: 改动仅在支持模型文档中新增插件条目，未改变 vLLM 执行路径。
  - quote: `One row in the plugin table in `supported_models.md`.`
  - files: `docs/models/supported_models.md`
- **vllm-project/vllm#65238** [CI/Build] Add batch-invariance auto-label rule
  - reason: 仅新增 CI 自动标签规则，不触及运行时或性能执行路径。
  - quote: `Add auto-label rules for the new `batch-invariance` label`
  - files: `.github/mergify.yml`, `.github/workflows/issue_autolabel.yml`
- **vllm-project/vllm-ascend#20409** [Doc][Misc] Fix TITO setup and response examples in the RL guide
  - reason: 仅修改 RL 指南文档，无运行时代码改动。
  - quote: `Documentation-only update.`
  - files: `docs/source/user_guide/feature_guide/rl.md`
- **vllm-project/vllm-ascend#20448** [Doc] Remove forced eager mode from GLM W4A4 single-node example
  - reason: 仅删除文档示例中的 --enforce-eager 参数，未改动运行时代码或测试。
  - quote: `Documentation only. The example uses the runtime's default execution mode instead of forcing eager execution.`
  - files: `docs/source/tutorials/models/GLM5.2.md`
- **vllm-project/vllm-ascend#20487** [CI] Make the gitleaks secret scan effective in CI
  - reason: 仅修复 CI 中的 gitleaks 密钥扫描脚本，属 CI/工具基础设施。
  - quote: `This is a CI/tooling fix, so no release note fragment is required.`
  - files: `.github/workflows/scripts/gitleaks.sh`
- **vllm-project/vllm-ascend#20647** [Doc] Remove obsolete mooncake LD_LIBRARY_PATH in AscendStore KV cache pool guide
  - reason: 仅从 KV cache pool 指南中移除过时的 LD_LIBRARY_PATH 导出说明，属文档更新。
  - quote: `No. Documentation-only update.`
  - files: `docs/source/user_guide/feature_guide/kv_cache_pool_ascend_store.md`
- **vllm-project/vllm-ascend#20701** [CI][Feature] Publish image build information for downstream consumers
  - reason: 仅新增 CI 镜像构建信息采集与 OBS 发布，未改动应用运行时或执行路径。
  - quote: `No application runtime or public API change.`
  - files: `.github/workflows/_collect_build_info.yaml`, `.github/workflows/_nightly_image_build.yaml`, `.github/workflows/_schedule_image_build.yaml`, `.github/workflows/schedule_image_build_and_push.yaml`, `.github/workflows/schedule_nightly_image_build_with_base.yaml`, `.github/workflows/scripts/collect_build_info.py`, `.pre-commit-config.yaml`
- **vllm-project/vllm-ascend#20706** [Doc][Model] Remove jemalloc and LD_PRELOAD overrides from model guides
  - reason: 仅从模型指南删除 jemalloc/LD_PRELOAD 示例，文档改动未触及运行时实现。
  - quote: `Documentation-only update; no runtime implementation changes.`
  - files: `docs/source/tutorials/models/DeepSeek-V4-Pro.md`, `docs/source/tutorials/models/DeepSeek-V4.1-Flash.md`, `docs/source/tutorials/models/Kimi-K3.md`, `docs/source/tutorials/models/Qwen3.5-397B-A17B.md`
- **vllm-project/vllm-ascend#20707** [Doc][v0.32] Remove jemalloc and LD_PRELOAD overrides from model guides
  - reason: 与 p2 相同的文档删除改动，仅目标分支为 v0.32，未改运行时。
  - quote: `Documentation-only update; no runtime implementation changes.`
  - files: `docs/source/tutorials/models/DeepSeek-V4-Pro.md`, `docs/source/tutorials/models/DeepSeek-V4.1-Flash.md`, `docs/source/tutorials/models/Kimi-K3.md`, `docs/source/tutorials/models/Qwen3.5-397B-A17B.md`
- **vllm-project/vllm-ascend#20708** [Doc][v0.30] Remove jemalloc and LD_PRELOAD overrides from model guides
  - reason: 与 p2 相同的文档删除改动，仅目标分支为 v0.30，未改运行时。
  - quote: `Documentation-only update; no runtime implementation changes.`
  - files: `docs/source/tutorials/models/DeepSeek-V4-Pro.md`, `docs/source/tutorials/models/DeepSeek-V4.1-Flash.md`, `docs/source/tutorials/models/Kimi-K3.md`, `docs/source/tutorials/models/Qwen3.5-397B-A17B.md`
- **vllm-project/vllm-ascend#20745** [v0.30.0][Doc] Translated Doc files 2026-11-03
  - reason: 仅翻译文档 .po 文件，无运行时代码改动。
  - quote: `Translated **4** file(s):`
  - files: `docs/source/locale/zh_CN/LC_MESSAGES/getting_started/installation.po`, `docs/source/locale/zh_CN/LC_MESSAGES/getting_started/installation/install_vllm_ascend.inc.po`, `docs/source/locale/zh_CN/LC_MESSAGES/tutorials/models/DeepSeek-V4-Pro.po`, `docs/source/locale/zh_CN/LC_MESSAGES/tutorials/models/Kimi-K3.po`
- **vllm-project/vllm-ascend#20749** [CI] Fix proxy support for recipe preview dispatch
  - reason: 仅修改 CI workflow 的代理与容器配置，无运行时代码改动。
  - quote: `The PR changes only `.github/workflows/recipes-preview.yml`; the original dispatch commands, payloads, permissions, triggers, and comment behavior are preserved`
  - files: `.github/workflows/recipes-preview.yml`
- **vllm-project/vllm-ascend#20753** [Doc][Misc] Update GLM5.3-Flash disaggregated prefill deployment guide for A2 series
  - reason: 仅更新部署文档与模板参数说明，无运行时代码改动。
  - quote: `This pull request updates the GLM5.3-Flash disaggregated prefill deployment documentation for the A2 series.`
  - files: `docs/source/tutorials/models/GLM5.3-Flash.md`
- **vllm-project/vllm-ascend#20762** [Doc][BugFix] Fix --served-model-name flag in Qwen3-30B-A3B tutorial
  - reason: 仅修正教程中的 CLI 参数拼写，未触及运行时代码或执行路径。
  - quote: `Documentation-only update.`
  - files: `docs/source/tutorials/models/Qwen3-30B-A3B.md`
- **vllm-project/vllm-ascend#20768** [v0.32.0][Doc] Remove forced eager mode from GLM W4A4 single-node example
  - reason: 仅从文档示例中删除 --enforce-eager，未改动运行时执行路径。
  - quote: `Remove `--enforce-eager` from the 950DT single-node GLM-5.2/GLM-5.3 W4A4C8 example`
  - files: `docs/source/tutorials/models/GLM5.2.md`
- **vllm-project/vllm-ascend#20775** [CI] Sunset the legacy A5 model test cases in the nightly CI
  - reason: 仅删除 nightly CI 中的 A5 测试用例与配置，未触及运行时执行路径。
  - quote: `Remove the following nightly A5 test case yamls`
  - files: `.github/workflows/configs/nightly_config.yaml`, `tests/e2e/cases/models/configs/DeepSeek/DeepSeek_V31_Terminus_w4a8_w8a8_A5.yaml`, `tests/e2e/cases/models/configs/DeepSeek/DeepSeek_V31_W4A4C8_A5.yaml`, `tests/e2e/cases/models/configs/Qwen/Qwen3_235b_w8a8_A5.yaml`
- **vllm-project/vllm-ascend#20779** [CI][BugFix] Run build information collector in Python container
  - reason: 仅修复 CI 构建信息采集器在容器中的运行方式，未触及运行时执行路径。
  - quote: `Run the collector in the Ubuntu Actions container already used by this repository and invoke `python3``
  - files: `.github/workflows/_collect_build_info.yaml`
- **vllm-project/vllm-ascend#20780** [CI] Fix recipe dispatch payloads for older GitHub CLI versions
  - reason: 该 PR 仅修复 CI 工作流中 GitHub CLI 请求载荷格式，不涉及模型推理执行路径。
  - quote: `No runtime or public API changes. This fixes the existing recipe preview/production dispatch CI.`
  - files: `.github/workflows/recipes-preview.yml`
- **vllm-project/vllm-ascend#20794** [CI][BugFix] Use Bash and workspace paths for build information collector
  - reason: 该 PR 仅修复 CI 构建信息采集器的默认 shell 与工作区路径，不涉及模型推理执行路径。
  - quote: `No. This fixes CI build-information publication.`
  - files: `.github/workflows/_collect_build_info.yaml`
