# Screening policy comparison — 2026-11-03

generated: 2026-11-10T14:19:47+00:00

| arm | candidates | relevant | irrelevant | uncertain | likely | failed | excluded | retained | review req | cache | collect req | records | LLM calls | prompt tok | completion tok | seconds |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| a | 122 | 69 | 51 | 2 | 0 | 0 | 51 | 71 | 0 | 0 | 432 | 71 | 7 | 52635 | 8263 | 233.3 |
| b | 122 | 72 | 48 | 2 | 48 | 0 | 0 | 122 | 0 | 0 | 741 | 122 | 15 | 84471 | 27379 | 477.4 |
| c | 122 | 82 | 37 | 3 | 0 | 0 | 37 | 85 | 108 | 0 | 500 | 85 | 29 | 159819 | 39032 | 862.2 |

`likely` is a reading that was verified; `uncertain` counts failed and judged-uncertain.

**arm a** date states: {'confirmed_in': 71, 'confirmed_out': 0, 'index_only_in': 51, 'index_only_out': 31, 'unresolved': 0}

**arm a** dispositions: {'confirmed_out': 0, 'index_out_unverified': 31, 'failed': 0, 'screened_out': 51, 'budget_stopped': 0, 'retained': 71, 'not_screened': 0, 'date_unconfirmed': 0}

**arm a** keeps every digest-cited candidate

<details><summary>arm a: 51 exclusions</summary>

- vllm#57245 [LoRA] Add DeepSeek V4.1 language-model adapter support
  - 新增 DeepSeek V4.1 LoRA 适配器支持，属于功能注册，未说明实际性能机制或服务阻塞修复。
  - files: —
- vllm#57519 [Bugfix][Benchmark] Fail streams that end in a server error event
  - 修复 benchmark 客户端将带错误事件的流计为成功的问题，仅影响基准测试报告准确性，不涉及实际推理或服务路径。
  - files: —
- vllm#60177 [Bugfix][Benchmark] Preserve Rust SSE payloads across chunks and comme
  - 修复 Rust benchmark 客户端 SSE 分块解析问题，仅影响基准测试工具，不涉及实际推理或服务路径。
  - files: —
- vllm#61194 [Bugfix][Watermarking] Skip incomplete opening contexts
  - 修复 watermarking 在 speculative decoding 下跳过不完整 opening context 的问题，属于功能正确性修复，未说明性能机制或服务阻塞。
  - files: —
- vllm#62367 [Feature] Support batch invariance for ShortConv (LFM2) models
  - 为 ShortConv (LFM2) 模型启用 batch invariance 模式，属于功能支持，未说明实际性能机制或服务阻塞修复。
  - files: —
- vllm#62470 [Bugfix][LoRA] Scale embedding LoRA deltas by the base layer's embed_s
  - 修复 embedding LoRA delta 未乘以 embed_scale 的数值错误，属于功能正确性修复，未说明性能机制或服务阻塞。
  - files: —
- vllm#62966 [Core] Add watermark_config.enforce to override request opt-outs in En
  - 仅添加watermark配置开关，未涉及推理性能或服务可用性
  - files: —
- vllm#63204 [Refactor][ROCm][MoE] Let each AiterExperts subclass own its AITER cal
  - 重构AITER调用参数归属，无数值变化，未说明性能机制
  - files: —
- vllm#63434 [Bugfix][Frontend] Pass the caller's prompt_token_ids to the chat dere
  - 修复chat derender解析器prompt_token_ids传递，未涉及推理性能
  - files: —
- vllm#63641 [XPU][Test] Use current platform device in test_compile_ranges
  - 仅修改测试文件使用当前平台设备，CI测试维护
  - files: —
- vllm#63902 [Rust Frontend] Add the stateless Responses API (streaming and non-str
  - 添加Rust前端Responses API功能，未说明性能机制
  - files: —
- vllm#64396 [CI][XPU] Extend batch-invariance tests in Intel CI
  - 扩展Intel CI batch-invariance测试覆盖，CI测试维护
  - files: —
- vllm#64487 [MM] Support mm_device_do_normalize for gemma3.
  - 支持gemma3的mm_device_do_normalize BCHW布局，功能支持未说明性能机制
  - files: —
- vllm#64651 [XPU][CI] add EPD test into intel CI
  - 仅添加 CI 测试配置，未涉及推理性能机制或服务可用性修复。
  - files: —
- vllm#64797 [Recipes Tool][CPU] Remove obsolete TP/DP NUMA binding workaround
  - 移除已废弃的 NUMA 绑定 workaround，依赖上游已修复的原生功能，未说明本次修改直接改变性能机制。
  - files: —
- vllm#64974 [Refactor][DSv4.1] Remove duplicated code
  - 纯代码重构去除重复实现，明确声明无行为变化，不涉及性能或可用性。
  - files: —
- vllm#64993 [Test][KV Offload] Update stale partial-tail scheduler expectations
  - 更新测试期望值以匹配已有行为变更，属于测试维护，不涉及性能机制。
  - files: —
- vllm#65036 [Bugfix][Frontend] Report the prompt cache split in the first streamed
  - 修复流式响应首块缺少 prompt_tokens_details 字段，属于 API 输出格式修复，不涉及推理性能或可用性阻塞。
  - files: —
- vllm#65047 [XPU] update triton-xpu 3.9.0 shim layer
  - 更新 triton-xpu shim 层以适配 torch 版本升级，属于依赖/构建维护，未说明性能机制变更。
  - files: —
- vllm#65093 [Bugfix][Pooling] Fix scoring token limits with MistralTokenizer
  - 修复 MistralTokenizer 下 token 截断的 TypeError，属于功能 bug 修复，不涉及推理性能或可用性阻塞。
  - files: —
- vllm#65097 [XPU][CI]Increase memory for Quantization test and deselect timeout ca
  - 增加 CI 内存配置和取消超时测试，属于 CI 资源调整，不涉及推理性能机制。
  - files: —
- vllm#65127 [Bugfix] Validate global model seed range
  - 在配置阶段验证 seed 范围，避免启动时 ValueError，属于输入校验增强，不涉及推理性能或可用性阻塞修复。
  - files: —
- vllm#65174 [Bugfix][Kimi-VL] Set pad_token_id explicitly in KimiVLConfig
  - 修复配置类构造函数的参数传递问题，不涉及推理性能或服务可用性。
  - files: —
- vllm#65185 [Compile] Fix compile warning topk `csrc/topk_histogram_4096_overflow.
  - 仅修复编译警告，不改变运行时性能或服务可用性。
  - files: —
- vllm#65199 [Docs] List the Nemotron-3-Diarization plugin
  - 文档更新，列出插件支持，不涉及性能机制。
  - files: —
- vllm#65238 [CI/Build] Add batch-invariance auto-label rule
  - CI自动标签规则，不涉及推理性能或服务可用性。
  - files: —
- vllm-ascend#18459 [Feature][EPLB] Fix w4a8 mxfp eplb main
  - 为W4A8-MXFP量化添加EPLB支持，属于功能启用，未说明实际性能机制。
  - files: —
- vllm-ascend#20275 [Doc][Misc] Update GLM5.3-Flash tutorial with SSD offloading and confi
  - 文档更新，配置优化建议，不涉及代码性能机制。
  - files: —
- vllm-ascend#20348 [Refactor] Separate AscendStore pool scheduler modes
  - 内部重构，提取共享调度器逻辑，明确保留现有传输行为。
  - files: —
- vllm-ascend#20407 [BugFix] Fix native MLA Q_B packing for padded heads
  - 修复权重打包正确性问题，不涉及性能或服务可用性。
  - files: —
- vllm-ascend#20409 [Doc][Misc] Fix TITO setup and response examples in the RL guide
  - 文档修复，更新RL指南示例，不涉及性能机制。
  - files: —
- vllm-ascend#20448 [Doc] Remove forced eager mode from GLM W4A4 single-node example
  - 仅修改文档示例，移除强制eager参数说明，未改变代码性能路径。
  - files: —
- vllm-ascend#20487 [CI] Make the gitleaks secret scan effective in CI
  - 仅修复CI密钥扫描脚本逻辑，与推理性能或服务可用性无关。
  - files: —
- vllm-ascend#20509 [CI][Model] Add Qwen3.8 Flash Next performance nightly cases for v0.32
  - 仅添加夜间性能测试用例配置，未修改实际推理或服务代码。
  - files: —
- vllm-ascend#20534 [Doc] Translated Doc files 2026-11-01
  - 仅翻译文档文件，不涉及性能或服务路径。
  - files: —
- vllm-ascend#20647 [Doc] Remove obsolete mooncake LD_LIBRARY_PATH in AscendStore KV cache
  - 仅移除文档中的环境变量导出说明，未修改代码。
  - files: —
- vllm-ascend#20691 [Feature][Model][v0.32.0rc] Backport MiniMax M3.1 Flash DSpark support
  - 新增模型支持与加载功能，未说明实际性能机制或服务阻塞修复。
  - files: —
- vllm-ascend#20701 [CI][Feature] Publish image build information for downstream consumers
  - 仅CI构建信息收集与发布，不涉及推理性能或服务可用性
  - files: —
- vllm-ascend#20706 [Doc][Model] Remove jemalloc and LD_PRELOAD overrides from model guide
  - 仅文档更新，移除jemalloc/LD_PRELOAD说明，无运行时变更
  - files: —
- vllm-ascend#20707 [Doc][v0.32] Remove jemalloc and LD_PRELOAD overrides from model guide
  - 仅文档更新，移除jemalloc/LD_PRELOAD说明，无运行时变更
  - files: —
- vllm-ascend#20708 [Doc][v0.30] Remove jemalloc and LD_PRELOAD overrides from model guide
  - 仅文档更新，移除jemalloc/LD_PRELOAD说明，无运行时变更
  - files: —
- vllm-ascend#20731 [CI] Disable static kernels for GLM-5.3-Flash A3 PD nightly
  - 仅CI nightly配置变更，禁用static kernel，不涉及生产推理路径
  - files: —
- vllm-ascend#20745 [v0.30.0][Doc] Translated Doc files 2026-11-03
  - 仅文档翻译，无运行时变更
  - files: —
- vllm-ascend#20749 [CI] Fix proxy support for recipe preview dispatch
  - 仅CI workflow修复，proxy支持与容器选择，不涉及推理性能
  - files: —
- vllm-ascend#20753 [Doc][Misc] Update GLM5.3-Flash disaggregated prefill deployment guide
  - 仅文档更新部署指南，无代码变更
  - files: —
- vllm-ascend#20762 [Doc][BugFix] Fix --served-model-name flag in Qwen3-30B-A3B tutorial
  - 仅文档修复CLI参数名，无运行时变更
  - files: —
- vllm-ascend#20768 [v0.32.0][Doc] Remove forced eager mode from GLM W4A4 single-node exam
  - 仅文档移除--enforce-eager示例，无代码变更
  - files: —
- vllm-ascend#20775 [CI] Sunset the legacy A5 model test cases in the nightly CI
  - 仅CI配置移除测试用例，不涉及生产推理路径
  - files: —
- vllm-ascend#20779 [CI][BugFix] Run build information collector in Python container
  - 仅CI修复build信息收集器运行环境，不涉及推理性能
  - files: —
- vllm-ascend#20780 [CI] Fix recipe dispatch payloads for older GitHub CLI versions
  - 仅CI修复recipe dispatch payload兼容性，不涉及推理性能
  - files: —
- vllm-ascend#20794 [CI][BugFix] Use Bash and workspace paths for build information collec
  - 仅修复CI构建信息收集器的shell与工作区路径问题，不涉及推理性能或服务可用性。
  - files: —
</details>

**arm b** date states: {'confirmed_in': 122, 'confirmed_out': 0, 'index_only_in': 0, 'index_only_out': 31, 'unresolved': 0}

**arm b** dispositions: {'confirmed_out': 0, 'index_out_unverified': 31, 'failed': 0, 'screened_out': 0, 'budget_stopped': 0, 'retained': 122, 'not_screened': 0, 'date_unconfirmed': 0}

**arm b** keeps every digest-cited candidate

**arm c** date states: {'confirmed_in': 122, 'confirmed_out': 0, 'index_only_in': 0, 'index_only_out': 31, 'unresolved': 0}

**arm c** dispositions: {'confirmed_out': 0, 'index_out_unverified': 31, 'failed': 0, 'screened_out': 37, 'budget_stopped': 0, 'retained': 85, 'not_screened': 0, 'date_unconfirmed': 0}

**arm c** keeps every digest-cited candidate

<details><summary>arm c: 37 exclusions</summary>

- vllm#57519 [Bugfix][Benchmark] Fail streams that end in a server error event
  - 仅修改 benchmark 客户端对 SSE error 事件的成败分类与统计口径，未触及模型、kernel 或 serving 执行路径。
  - files: benchmarks/backend_request_func.py, tests/benchmarks/test_endpoint_request_func_timing.py, vllm/benchmarks/lib/endpoint_request_func.py
- vllm#60177 [Bugfix][Benchmark] Preserve Rust SSE payloads across chunks and comme
  - 仅修复 Rust benchmark 客户端在 HTTP 分块、换行 framing 与注释行下丢失 SSE 响应数据的问题，不改变模型推理或 serving 引擎。
  - files: rust/src/bench/src/backends/openai_chat.rs, rust/src/bench/src/backends/openai_completions.rs, rust/src/bench/src/backends/streaming.rs
- vllm#60213 [Metrics][Frontend] Expose request render duration metric
  - 仅在渲染边界新增 Prometheus 直方图观测，不改变请求处理、计算、同步或调度行为。
  - files: tests/entrypoints/openai/chat_completion/test_chat_error.py, tests/entrypoints/openai/chat_completion/test_serving_chat.py, tests/entrypoints/openai/completion/test_completion_error.py, tests/entrypoints/openai/completion/test_lora_resolvers.py, tests/entrypoints/openai/test_render_parity.py, tests/entrypoints/scale_out/token_in_token_out/test_generate_stream.py, tests/entrypoints/serve/tokenize/test_serving_tokenization.py, tests/renderers/test_metrics.py
- vllm#62966 [Core] Add watermark_config.enforce to override request opt-outs in En
  - 新增配置开关以覆盖请求级水印退出，未改变计算量、访存、同步、通信、调度或服务可用性。
  - files: .buildkite/test_areas/lm_eval.yaml, docs/features/watermarking.md, tests/engine/test_arg_utils.py, tests/samplers/test_beam_search_online.py, tests/v1/core/test_scheduler.py, tests/v1/metrics/test_stats.py, tests/watermarking/golden_candidates.py, tests/watermarking/test_compatibility.py
- vllm#63204 [Refactor][ROCm][MoE] Let each AiterExperts subclass own its AITER cal
  - 将 AITER 调用参数下沉到各叶子类并消除共享函数的分支，属声明不改变行为的等价重构。
  - files: tests/kernels/moe/test_modular_kernel_combinations.py, tests/kernels/moe/test_mori_moe.py, tests/kernels/moe/test_muse_spark_rocm_bf16_moe.py, tests/kernels/moe/test_rocm_aiter_moe.py, vllm/model_executor/layers/fused_moe/experts/rocm_aiter_moe.py, vllm/model_executor/layers/quantization/quark/quark_moe.py, vllm/models/deepseek_v4/amd/model.py, vllm/models/muse_spark/amd/muse_moe_runner.py
- vllm#63434 [Bugfix][Frontend] Pass the caller's prompt_token_ids to the chat dere
  - 修复非流式 chat derender 未向解析器传入 prompt_token_ids 导致推理/内容分类错误，属解析正确性修复，不影响性能或可用性。
  - files: docs/serving/online_serving/derenderer.md, tests/entrypoints/scale_out/derender/test_derender.py, tests/parser/test_response_template.py, vllm/entrypoints/scale_out/token_in_token_out/protocol.py, vllm/renderers/online_derenderer.py
- vllm#63641 [XPU][Test] Use current platform device in test_compile_ranges
  - 仅将测试中硬编码的 cuda 设备改为当前平台设备并纳入 Intel CI，属测试基础设施改动。
  - files: .buildkite/intel_jobs/misc_intel.yaml, tests/compile/test_compile_ranges.py
- vllm#63902 [Rust Frontend] Add the stateless Responses API (streaming and non-str
  - 新增 Responses API 端点与流式/非流式功能，属一般功能新增，未改变计算量、访存、同步、通信、调度或服务可用性
  - files: rust/src/chat/src/lib.rs, rust/src/chat/src/stream.rs, rust/src/server/src/middleware/offload.rs, rust/src/server/src/routes.rs, rust/src/server/src/routes/http_client_tests.rs, rust/src/server/src/routes/openai/chat_completions/convert.rs, rust/src/server/src/routes/openai/mod.rs, rust/src/server/src/routes/openai/responses.rs
- vllm#64396 [CI][XPU] Extend batch-invariance tests in Intel CI
  - 仅扩展 CI 测试覆盖范围，添加 batch-invariance 测试到 Intel CI job，不改变运行时执行路径
  - files: .buildkite/intel_jobs/misc_intel.yaml
- vllm#64651 [XPU][CI] add EPD test into intel CI
  - 仅向 Intel CI 增加 EPD 测试，未改动推理执行路径或运行时机制。
  - files: .buildkite/intel_jobs/misc_intel.yaml
- vllm#64974 [Refactor][DSv4.1] Remove duplicated code
  - 仅删除 deepseek_v41 中与 deepseek_v4 重复的代码并改为导入，声明无行为变化。
  - files: tests/v1/attention/test_flashinfer_sparse_mla_sm120_api.py, vllm/models/deepseek_v4/attention.py, vllm/models/deepseek_v4/common/ops/cache_utils.py, vllm/models/deepseek_v4/nvidia/flashinfer_sparse.py, vllm/models/deepseek_v41/attention.py, vllm/models/deepseek_v41/common/ops/cache_utils.py, vllm/models/deepseek_v41/nvidia/flashinfer_sparse.py, vllm/models/deepseek_v41/nvidia/model.py
- vllm#64993 [Test][KV Offload] Update stale partial-tail scheduler expectations
  - 仅更新 KV offload 调度器测试中的过期断言，未改动运行时行为。
  - files: tests/v1/kv_connector/unit/offloading_connector/test_scheduler.py
- vllm#65036 [Bugfix][Frontend] Report the prompt cache split in the first streamed
  - 仅在流式首个 usage chunk 中补报 prompt cache 拆分字段，不改变计算量、访存、同步、调度或服务可用性。
  - files: tests/entrypoints/anthropic/test_messages.py, tests/entrypoints/openai/chat_completion/test_serving_chat.py, vllm/entrypoints/openai/chat_completion/serving.py
- vllm#65047 [XPU] update triton-xpu 3.9.0 shim layer
  - 仅更新 XPU triton shim 发布脚本，属构建/CI 维护，未触及运行时执行路径。
  - files: .buildkite/scripts/xpu/publish-triton-shim.sh
- vllm#65185 [Compile] Fix compile warning topk `csrc/topk_histogram_4096_overflow.
  - 仅修复编译警告，不改变 kernel 计算逻辑或性能
  - files: csrc/topk_histogram_4096.cuh, csrc/topk_histogram_4096_overflow.cuh
- vllm#65199 [Docs] List the Nemotron-3-Diarization plugin
  - 仅文档改动，在 supported_models.md 中新增一行插件列表，无 vLLM 代码变更，执行路径未变。
  - files: docs/models/supported_models.md
- vllm#65238 [CI/Build] Add batch-invariance auto-label rule
  - 仅 CI/自动标签规则改动，修改 mergify 与 issue 工作流，不涉及运行时执行路径。
  - files: .github/mergify.yml, .github/workflows/issue_autolabel.yml
- vllm-ascend#20275 [Doc][Misc] Update GLM5.3-Flash tutorial with SSD offloading and confi
  - 仅文档改动，更新 GLM5.3-Flash 教程，虽涉及 SSD offloading 与配置建议，但改动落在 docs 文件，执行路径未变。
  - files: docs/source/tutorials/models/GLM5.3-Flash.md
- vllm-ascend#20409 [Doc][Misc] Fix TITO setup and response examples in the RL guide
  - 仅修改 RL 指南文档中的环境变量与示例，未触及运行时执行路径。
  - files: docs/source/user_guide/feature_guide/rl.md
- vllm-ascend#20448 [Doc] Remove forced eager mode from GLM W4A4 single-node example
  - 仅从文档示例中移除 --enforce-eager 参数，未改动运行时实现或测试。
  - files: docs/source/tutorials/models/GLM5.2.md
- vllm-ascend#20487 [CI] Make the gitleaks secret scan effective in CI
  - 仅修复 CI 中 gitleaks 密钥扫描脚本，属于测试基础设施，不影响运行时性能或可用性。
  - files: .github/workflows/scripts/gitleaks.sh
- vllm-ascend#20509 [CI][Model] Add Qwen3.8 Flash Next performance nightly cases for v0.32
  - 仅新增 Nightly 性能测试用例与基线配置，未改动运行时执行路径。
  - files: .github/workflows/configs/nightly_config.yaml, .github/workflows/misc/model_dataset_list.json, tests/e2e/cases/models/configs/Qwen/Qwen3.8-Flash-Next-w8a8-mtp-A3.yaml, tests/e2e/cases/models/configs/Qwen/Qwen3.8-Flash-Next-w8a8-mxfp8-mtp-A5.yaml
- vllm-ascend#20534 [Doc] Translated Doc files 2026-11-01
  - 纯文档翻译，仅改动 .po 语言文件，不涉及运行时。
  - files: docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/Design_Documents/context_parallel.po, docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/Design_Documents/dynamic_chunked_pipeline_parallel.po, docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/Design_Documents/kvpp.po, docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/Design_Documents/model_runner_v1_eplb.po, docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/Design_Documents/model_runner_v2_eplb.po, docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/Design_Documents/persistent_csrc_build_cache.po, docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/contribution/nightly_ci_test.po, docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/contribution/testing.po
- vllm-ascend#20647 [Doc] Remove obsolete mooncake LD_LIBRARY_PATH in AscendStore KV cache
  - 仅从文档示例中移除 LD_LIBRARY_PATH 导出行，属文档改动。
  - files: docs/source/user_guide/feature_guide/kv_cache_pool_ascend_store.md
- vllm-ascend#20701 [CI][Feature] Publish image build information for downstream consumers
  - 仅 CI 镜像构建信息收集与 OBS 发布，不触及运行时执行路径。
  - files: .github/workflows/_collect_build_info.yaml, .github/workflows/_nightly_image_build.yaml, .github/workflows/_schedule_image_build.yaml, .github/workflows/schedule_image_build_and_push.yaml, .github/workflows/schedule_nightly_image_build_with_base.yaml, .github/workflows/scripts/collect_build_info.py, .pre-commit-config.yaml
- vllm-ascend#20706 [Doc][Model] Remove jemalloc and LD_PRELOAD overrides from model guide
  - 仅从模型指南中删除 jemalloc 与 LD_PRELOAD 命令，文档改动无运行时实现。
  - files: docs/source/tutorials/models/DeepSeek-V4-Pro.md, docs/source/tutorials/models/DeepSeek-V4.1-Flash.md, docs/source/tutorials/models/Kimi-K3.md, docs/source/tutorials/models/Qwen3.5-397B-A17B.md
- vllm-ascend#20707 [Doc][v0.32] Remove jemalloc and LD_PRELOAD overrides from model guide
  - 与 p2 相同的文档删除，仅目标分支不同，无运行时改动。
  - files: docs/source/tutorials/models/DeepSeek-V4-Pro.md, docs/source/tutorials/models/DeepSeek-V4.1-Flash.md, docs/source/tutorials/models/Kimi-K3.md, docs/source/tutorials/models/Qwen3.5-397B-A17B.md
- vllm-ascend#20708 [Doc][v0.30] Remove jemalloc and LD_PRELOAD overrides from model guide
  - 与 p2 相同的文档删除，仅目标分支不同，无运行时改动。
  - files: docs/source/tutorials/models/DeepSeek-V4-Pro.md, docs/source/tutorials/models/DeepSeek-V4.1-Flash.md, docs/source/tutorials/models/Kimi-K3.md, docs/source/tutorials/models/Qwen3.5-397B-A17B.md
- vllm-ascend#20745 [v0.30.0][Doc] Translated Doc files 2026-11-03
  - 仅翻译文档 po 文件，未触及运行时执行路径。
  - files: docs/source/locale/zh_CN/LC_MESSAGES/getting_started/installation.po, docs/source/locale/zh_CN/LC_MESSAGES/getting_started/installation/install_vllm_ascend.inc.po, docs/source/locale/zh_CN/LC_MESSAGES/tutorials/models/DeepSeek-V4-Pro.po, docs/source/locale/zh_CN/LC_MESSAGES/tutorials/models/Kimi-K3.po
- vllm-ascend#20749 [CI] Fix proxy support for recipe preview dispatch
  - 仅修改 CI workflow 的代理与容器执行环境，属测试基础设施，不涉及运行时。
  - files: .github/workflows/recipes-preview.yml
- vllm-ascend#20753 [Doc][Misc] Update GLM5.3-Flash disaggregated prefill deployment guide
  - 仅更新部署文档与模板参数说明，未改动运行时代码或实际配置执行路径。
  - files: docs/source/tutorials/models/GLM5.3-Flash.md
- vllm-ascend#20762 [Doc][BugFix] Fix --served-model-name flag in Qwen3-30B-A3B tutorial
  - 仅修正教程文档中的 CLI 参数拼写，不触及运行时代码。
  - files: docs/source/tutorials/models/Qwen3-30B-A3B.md
- vllm-ascend#20768 [v0.32.0][Doc] Remove forced eager mode from GLM W4A4 single-node exam
  - 仅从文档示例中移除 --enforce-eager，属文档同步，未改运行时执行路径。
  - files: docs/source/tutorials/models/GLM5.2.md
- vllm-ascend#20775 [CI] Sunset the legacy A5 model test cases in the nightly CI
  - 仅删除 nightly CI 中的 A5 测试用例与配置条目，属测试基础设施维护。
  - files: .github/workflows/configs/nightly_config.yaml, tests/e2e/cases/models/configs/DeepSeek/DeepSeek_V31_Terminus_w4a8_w8a8_A5.yaml, tests/e2e/cases/models/configs/DeepSeek/DeepSeek_V31_W4A4C8_A5.yaml, tests/e2e/cases/models/configs/Qwen/Qwen3_235b_w8a8_A5.yaml
- vllm-ascend#20779 [CI][BugFix] Run build information collector in Python container
  - 仅修复 CI 构建信息采集器在容器中的 python3 调用，属 CI 基础设施修复。
  - files: .github/workflows/_collect_build_info.yaml
- vllm-ascend#20780 [CI] Fix recipe dispatch payloads for older GitHub CLI versions
  - 仅修复 CI 中 GitHub CLI 请求载荷格式，不涉及运行时执行路径。
  - files: .github/workflows/recipes-preview.yml
- vllm-ascend#20794 [CI][BugFix] Use Bash and workspace paths for build information collec
  - 仅修复 CI 构建信息采集器的 shell 与工作区路径，不涉及运行时执行路径。
  - files: .github/workflows/_collect_build_info.yaml
</details>

## Net HTTP cost, by stage

| arm | discovery | screening | review | collection | total |
|---|---:|---:|---:|---:|---:|
| a | 2 | 0 | 0 | 432 | 434 |
| b | 2 | 0 | 0 | 741 | 743 |
| c | 2 | 0 | 0 | 108 | 500 | 610 |

c vs b: **−133 requests (−17.9%)**. The review pays 108 requests (54 details + 54 listings);
the collection pays 500 instead of 605 because 17 of the 85 retained candidates already had
their detail fetched during the review, and a cache hit is not a request.

## Model cost

| arm | calls | prompt | completion | total tokens | wall |
|---|---:|---:|---:|---:|---:|
| a | 7 | 52,635 | 8,263 | 60,898 | 233 s |
| b | 15 | 84,471 | 27,379 | 111,850 | 477 s |
| c | 29 | 159,819 | 39,032 | 198,851 | 862 s |

c vs b: **+87,001 tokens (+78%)**, 2× wall clock. These totals include failed calls, which
were paid for; an earlier version of `screening_cost` skipped them and under-reported arm b
by 63,806 tokens.

This is the trade the verification stage makes: it spends model tokens to remove 37 pull
requests before the expensive fan-out, and it costs 133 fewer HTTP requests doing it. The
downstream analysis it avoids (37 analyses for 122 candidates never run) is not measured here.

## What the 54 verifications decided

The first pass of arm c answered 68 `relevant`, 48 `irrelevant` and 6 `uncertain` for the
122 candidates. All 54 non-`relevant` rows went to verification — the 48 readings and
the 6 doubts alike.

| outcome | count | effect |
|---|---:|---|
| `relevant` | 14 | the reading is overturned; candidate kept |
| `irrelevant` + `judged` | 37 | the only path to an exclusion |
| `uncertain` + `judged` | 2 | kept, gap recorded |
| `failed` (citation not found) | 1 | kept |

53 of the 54 were read on complete material (body plus complete listing); one
(`vllm-ascend#20426`) came back `budget_truncated` and was kept, because a truncated listing
cannot prove a scope.

## The labelled cases

| PR | label | a | b | c |
|---|---|---|---|---|
| 62966 | irrelevant | excluded | kept | **excluded** |
| 61194 | irrelevant | excluded | kept | kept |
| 20348 | irrelevant | excluded | kept | kept |
| 65245 | irrelevant | kept | kept | kept |
| 64312 | irrelevant | kept | kept | kept |
| 64558 | relevant | kept | kept | **kept** |
| 57519 | irrelevant | excluded | kept | **excluded** |
| 64417 / 64442 / 56996 / 63076 | relevant | kept | kept | kept |
| 20275 | uncertain | excluded | kept | excluded |

* **0 false exclusions** among the five labelled relevant, in every arm. The 14 candidates
  of that day's digest are also kept by all three arms.
* c excludes 2 of the 6 labelled irrelevant and retains 4. All four retentions are the
  intended direction of the error: `61194` (sampling correctness), `65245` (benchmark client),
  `64312` (new quantisation format), `20348` (KV pool refactor whose body claims unchanged
  transfer behaviour while the files are in the scheduler).
* `20275` is excluded on complete material with a quote: the body turns out to describe a
  tutorial plus service configuration and the listing is a single `.md`. The `uncertain`
  label was the conservative call; the exclusion is defensible against the evidence.
* `64558` came back to `relevant`, which is what the added sentence is for: a counting fix
  that changes which chunks reach the CPU tier changes the offloaded volume.

## False retention, scanned rather than counted

3 of the 85 retained candidates carry a Docs/CI/Test title:

* `65097 [XPU][CI] Increase memory for Quantization test` — the model answered `irrelevant`
  but its quote was not found in the text, so the row is `failed` and kept. Fail-closed
  working as designed, at the cost of one retention.
* `65091 [Bugfix][CI/Build] Use compilation config to control breakable cuda graph` —
  `uncertain`: the change touches a runtime path and the body does not say what it changes.
* `20731 [CI] Disable static kernels for GLM-5.3-Flash A3 PD nightly` — a genuine miss. CI
  configuration, kept.

## Not measured

* No gold set for all 122 candidates, so **no recall and no accuracy figure** is reported.
  The six disputed cases and six controls are a spot check, not a sample.
* The analysis stage was not run, so the downstream saving of 37 fewer inputs is counted in
  candidates, not in tokens.
* `temperature` is 0.7 for this model (enforced by the client), so a rerun moves a few rows:
  arm a produced 49 exclusions in the interrupted run and 51 here, on main's unchanged prompt.
  The 28 → 37 change in arm c is the rule change plus that variance, not the rule alone.
