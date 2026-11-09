# Screening policy comparison — 2026-11-03

generated: 2026-11-09T11:59:38+00:00

| arm | candidates | relevant | irrelevant | uncertain | likely | failed | excluded | retained | review req | cache | collect req | records | LLM calls | prompt tok | completion tok | seconds |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| a | 122 | 72 | 49 | 1 | 0 | 0 | 49 | 73 | 0 | 0 | 445 | 73 | 0 | 0 | 0 | 161.7 |
| b | 122 | 81 | 35 | 6 | 35 | 0 | 0 | 122 | 0 | 0 | 741 | 122 | 10 | 48460 | 16037 | 505.2 |
| c | 122 | 93 | 28 | 1 | 0 | 0 | 28 | 94 | 84 | 0 | 560 | 94 | 16 | 72371 | 14386 | 584.8 |

`likely` is a reading that was verified; `uncertain` counts failed and judged-uncertain.

**arm a** date states: {'confirmed_in': 73, 'confirmed_out': 0, 'index_only_in': 49, 'index_only_out': 31, 'unresolved': 0}

**arm a** dispositions: {'confirmed_out': 0, 'index_out_unverified': 31, 'failed': 0, 'screened_out': 49, 'budget_stopped': 0, 'retained': 73, 'not_screened': 0, 'date_unconfirmed': 0}

**arm a** keeps every digest-cited candidate

<details><summary>arm a: 49 exclusions</summary>

- vllm#57245 [LoRA] Add DeepSeek V4.1 language-model adapter support
  - 新增DeepSeek V4.1 LoRA adapter支持，属于功能注册/新模型支持，未说明实际性能机制或服务阻塞修复。
  - files: —
- vllm#57519 [Bugfix][Benchmark] Fail streams that end in a server error event
  - 修复benchmark客户端将server error event误计为成功的问题，仅影响基准测试报告准确性，不涉及模型推理/加载/调度/服务路径。
  - files: —
- vllm#60177 [Bugfix][Benchmark] Preserve Rust SSE payloads across chunks and comme
  - 修复Rust benchmark客户端SSE payload跨chunk丢失问题，属于基准测试工具修复，不涉及模型推理/加载/调度/服务路径。
  - files: —
- vllm#60213 [Metrics][Frontend] Expose request render duration metric
  - 新增request render duration Prometheus指标，纯监控可观测性添加，不改变推理/加载/调度/缓存/通信/算子/输出路径的耗时或吞吐。
  - files: —
- vllm#61194 [Bugfix][Watermarking] Skip incomplete opening contexts
  - 修复watermarking在speculative decoding下跳过不完整opening context的逻辑，属于功能正确性修复，未涉及推理性能或服务阻塞。
  - files: —
- vllm#62367 [Feature] Support batch invariance for ShortConv (LFM2) models
  - 为LFM2 ShortConv模型启用batch invariance支持，属于功能支持/确定性保证，未涉及推理性能或服务阻塞修复。
  - files: —
- vllm#62470 [Bugfix][LoRA] Scale embedding LoRA deltas by the base layer's embed_s
  - 修复embedding LoRA delta未乘以embed_scale的正确性问题，scale在set_lora中一次性应用无per-step开销，不涉及推理性能。
  - files: —
- vllm#62966 [Core] Add watermark_config.enforce to override request opt-outs in En
  - 仅新增watermark配置项及覆盖请求级opt-out，属功能/配置扩展，未涉及推理性能或服务可用性机制。
  - files: —
- vllm#63204 [Refactor][ROCm][MoE] Let each AiterExperts subclass own its AITER cal
  - 重构AiterExperts子类各自持有AITER调用参数，消除共享函数分支，未说明实际性能机制变化，属代码结构优化。
  - files: —
- vllm#63434 [Bugfix][Frontend] Pass the caller's prompt_token_ids to the chat dere
  - 修复chat derender解析器未收到prompt_token_ids导致reasoning误分类，属功能正确性修复，未涉及推理性能或服务可用性。
  - files: —
- vllm#63641 [XPU][Test] Use current platform device in test_compile_ranges
  - 将测试中硬编码的cuda改为current_platform.device_type并加入Intel CI，属测试维护，未涉及实际性能机制。
  - files: —
- vllm#63902 [Rust Frontend] Add the stateless Responses API (streaming and non-str
  - 为Rust前端新增stateless Responses API，属新功能/API支持，未说明实际性能机制或服务阻塞修复。
  - files: —
- vllm#64312 [Quantization] Support CSF-compressed NVFP4 block scales in ModelOpt
  - 支持加载CSF压缩的NVFP4 block scales，属新模型/量化格式加载支持，未说明实际性能机制变化。
  - files: —
- vllm#64396 [CI][XPU] Extend batch-invariance tests in Intel CI
  - 扩展Intel CI中batch-invariance测试覆盖范围，属测试维护/CI，未涉及实际性能机制。
  - files: —
- vllm#64487 [MM] Support mm_device_do_normalize for gemma3.
  - 为gemma3支持mm_device_do_normalize的BCHW布局，属新功能/模型支持，未说明实际性能机制。
  - files: —
- vllm#64558 [Bugfix][KV Offload] Count each key once per request toward store_thre
  - 修复store_threshold计数逻辑使每个key每请求只计一次，属功能正确性修复，未涉及推理性能或服务可用性。
  - files: —
- vllm#64651 [XPU][CI] add EPD test into intel CI
  - 仅添加EPD测试到Intel CI，属于CI测试维护，未涉及实际推理性能或服务可用性机制。
  - files: —
- vllm#64974 [Refactor][DSv4.1] Remove duplicated code
  - 仅移除deepseek_v41中重复代码并改为导入，明确声明无行为变化，未涉及性能机制。
  - files: —
- vllm#64993 [Test][KV Offload] Update stale partial-tail scheduler expectations
  - 仅更新KV offload测试中过时的期望值以匹配已有行为变更，属于测试维护，未改变实际性能或服务路径。
  - files: —
- vllm#65036 [Bugfix][Frontend] Report the prompt cache split in the first streamed
  - 修复首个流式usage chunk中prompt cache拆分字段的报告，属于API输出字段正确性修复，未涉及推理耗时、吞吐或内存。
  - files: —
- vllm#65047 [XPU] update triton-xpu 3.9.0 shim layer
  - 仅更新triton-xpu shim层以适配torch升级，属于依赖/构建维护，未说明实际性能机制或服务阻塞修复。
  - files: —
- vllm#65093 [Bugfix][Pooling] Fix scoring token limits with MistralTokenizer
  - 修复MistralTokenizer下scoring token限制的类型错误，属于tokenization功能正确性修复，未涉及推理耗时、吞吐或内存。
  - files: —
- vllm#65097 [XPU][CI]Increase memory for Quantization test and deselect timeout ca
  - 增加CI内存配额并deselect超时测试用例，属于CI资源与测试维护，未涉及实际推理性能或服务可用性。
  - files: —
- vllm#65127 [Bugfix] Validate global model seed range
  - 在配置时校验model seed范围，避免EngineCore启动失败，属于配置验证，未涉及推理耗时、吞吐或内存。
  - files: —
- vllm#65174 [Bugfix][Kimi-VL] Set pad_token_id explicitly in KimiVLConfig
  - 修复KimiVLConfig构造时的TypeError，属于模型配置兼容性bug，不涉及推理性能或服务阻塞。
  - files: —
- vllm#65185 [Compile] Fix compile warning topk `csrc/topk_histogram_4096_overflow.
  - 仅修复CUDA编译警告，不涉及运行时性能或服务可用性。
  - files: —
- vllm#65199 [Docs] List the Nemotron-3-Diarization plugin
  - 文档更新，列出插件支持，不涉及性能机制。
  - files: —
- vllm#65238 [CI/Build] Add batch-invariance auto-label rule
  - CI自动标签规则，属于开发流程工具，不涉及推理性能或服务可用性。
  - files: —
- vllm-ascend#20275 [Doc][Misc] Update GLM5.3-Flash tutorial with SSD offloading and confi
  - 文档更新，调整GLM5.3-Flash部署配置和SSD offloading说明，不涉及代码性能机制。
  - files: —
- vllm-ascend#20348 [Refactor] Separate AscendStore pool scheduler modes
  - 内部重构，提取基类并移动调度逻辑，明确保留现有传输行为，不涉及性能变化。
  - files: —
- vllm-ascend#20409 [Doc][Misc] Fix TITO setup and response examples in the RL guide
  - 文档修复，更新RL指南中的TITO设置和示例，不涉及性能或服务可用性。
  - files: —
- vllm-ascend#20487 [CI] Make the gitleaks secret scan effective in CI
  - 修复CI密钥扫描脚本逻辑，不涉及推理性能或服务可用性。
  - files: —
- vllm-ascend#20509 [CI][Model] Add Qwen3.8 Flash Next performance nightly cases for v0.32
  - 添加性能测试nightly用例配置，属于测试基础设施，不改变实际推理机制。
  - files: —
- vllm-ascend#20534 [Doc] Translated Doc files 2026-11-01
  - 文档翻译，不涉及推理性能或服务可用性。
  - files: —
- vllm-ascend#20647 [Doc] Remove obsolete mooncake LD_LIBRARY_PATH in AscendStore KV cache
  - 移除文档中过时的LD_LIBRARY_PATH说明，不涉及推理性能或服务可用性。
  - files: —
- vllm-ascend#20701 [CI][Feature] Publish image build information for downstream consumers
  - 仅CI镜像构建信息收集与OBS发布，不涉及推理性能或服务可用性。
  - files: —
- vllm-ascend#20706 [Doc][Model] Remove jemalloc and LD_PRELOAD overrides from model guide
  - 纯文档删除jemalloc和LD_PRELOAD说明，无运行时实现变更。
  - files: —
- vllm-ascend#20707 [Doc][v0.32] Remove jemalloc and LD_PRELOAD overrides from model guide
  - 纯文档删除jemalloc和LD_PRELOAD说明，无运行时实现变更。
  - files: —
- vllm-ascend#20708 [Doc][v0.30] Remove jemalloc and LD_PRELOAD overrides from model guide
  - 纯文档删除jemalloc和LD_PRELOAD说明，无运行时实现变更。
  - files: —
- vllm-ascend#20731 [CI] Disable static kernels for GLM-5.3-Flash A3 PD nightly
  - 仅CI nightly配置禁用static kernel以绕过算子缺陷，未说明实际性能机制或服务阻塞修复。
  - files: —
- vllm-ascend#20745 [v0.30.0][Doc] Translated Doc files 2026-11-03
  - 纯文档翻译，无运行时变更。
  - files: —
- vllm-ascend#20749 [CI] Fix proxy support for recipe preview dispatch
  - 仅CI workflow代理与容器修复，不涉及推理性能或服务可用性。
  - files: —
- vllm-ascend#20753 [Doc][Misc] Update GLM5.3-Flash disaggregated prefill deployment guide
  - 纯部署文档更新，未说明实际性能机制。
  - files: —
- vllm-ascend#20762 [Doc][BugFix] Fix --served-model-name flag in Qwen3-30B-A3B tutorial
  - 纯文档修正CLI参数名，无运行时变更。
  - files: —
- vllm-ascend#20768 [v0.32.0][Doc] Remove forced eager mode from GLM W4A4 single-node exam
  - 纯文档移除enforce-eager示例，未说明实际性能机制。
  - files: —
- vllm-ascend#20775 [CI] Sunset the legacy A5 model test cases in the nightly CI
  - 仅CI移除nightly测试用例，不涉及推理性能或服务可用性。
  - files: —
- vllm-ascend#20779 [CI][BugFix] Run build information collector in Python container
  - 仅CI构建信息收集器容器修复，不涉及推理性能或服务可用性。
  - files: —
- vllm-ascend#20780 [CI] Fix recipe dispatch payloads for older GitHub CLI versions
  - 仅CI recipe dispatch payload修复，不涉及推理性能或服务可用性。
  - files: —
- vllm-ascend#20794 [CI][BugFix] Use Bash and workspace paths for build information collec
  - 仅修复CI构建信息收集器的shell与路径，不涉及推理性能或服务可用性。
  - files: —
</details>

**arm b** date states: {'confirmed_in': 122, 'confirmed_out': 0, 'index_only_in': 0, 'index_only_out': 31, 'unresolved': 0}

**arm b** dispositions: {'confirmed_out': 0, 'index_out_unverified': 31, 'failed': 0, 'screened_out': 0, 'budget_stopped': 0, 'retained': 122, 'not_screened': 0, 'date_unconfirmed': 0}

**arm b** keeps every digest-cited candidate

**arm c** date states: {'confirmed_in': 122, 'confirmed_out': 0, 'index_only_in': 0, 'index_only_out': 31, 'unresolved': 0}

**arm c** dispositions: {'confirmed_out': 0, 'index_out_unverified': 31, 'failed': 0, 'screened_out': 28, 'budget_stopped': 0, 'retained': 94, 'not_screened': 0, 'date_unconfirmed': 0}

**arm c** keeps every digest-cited candidate

<details><summary>arm c: 28 exclusions</summary>

- vllm#63641 [XPU][Test] Use current platform device in test_compile_ranges
  - 仅修改测试文件中的硬编码设备类型并调整 CI 配置，不涉及运行时执行路径。
  - files: .buildkite/intel_jobs/misc_intel.yaml, tests/compile/test_compile_ranges.py
- vllm#63902 [Rust Frontend] Add the stateless Responses API (streaming and non-str
  - 为 Rust 前端新增 stateless Responses API 端点，属于功能新增与接口扩展，与推理性能、吞吐、显存无直接关系。
  - files: rust/src/chat/src/lib.rs, rust/src/chat/src/stream.rs, rust/src/server/src/middleware/offload.rs, rust/src/server/src/routes.rs, rust/src/server/src/routes/http_client_tests.rs, rust/src/server/src/routes/openai/chat_completions/convert.rs, rust/src/server/src/routes/openai/mod.rs, rust/src/server/src/routes/openai/responses.rs
- vllm#64396 [CI][XPU] Extend batch-invariance tests in Intel CI
  - 仅扩展 Intel CI 的批量不变性测试覆盖，未改动运行时执行路径。
  - files: .buildkite/intel_jobs/misc_intel.yaml
- vllm#64651 [XPU][CI] add EPD test into intel CI
  - 仅向 Intel CI 添加 EPD 测试，改动为 CI 配置文件，无运行时行为变化。
  - files: .buildkite/intel_jobs/misc_intel.yaml
- vllm#64974 [Refactor][DSv4.1] Remove duplicated code
  - 删除 deepseek_v41 中从 deepseek_v4 复制的重复代码并改为导入，正文明确说明无行为变化。
  - files: tests/v1/attention/test_flashinfer_sparse_mla_sm120_api.py, vllm/models/deepseek_v4/attention.py, vllm/models/deepseek_v4/common/ops/cache_utils.py, vllm/models/deepseek_v4/nvidia/flashinfer_sparse.py, vllm/models/deepseek_v41/attention.py, vllm/models/deepseek_v41/common/ops/cache_utils.py, vllm/models/deepseek_v41/nvidia/flashinfer_sparse.py, vllm/models/deepseek_v41/nvidia/model.py
- vllm#64993 [Test][KV Offload] Update stale partial-tail scheduler expectations
  - 仅更新 KV offloading 调度器测试中过期的断言期望，正文说明只改测试断言。
  - files: tests/v1/kv_connector/unit/offloading_connector/test_scheduler.py
- vllm#65047 [XPU] update triton-xpu 3.9.0 shim layer
  - 仅更新 CI 构建脚本中的 triton-xpu shim 版本号，不改变运行时行为
  - files: .buildkite/scripts/xpu/publish-triton-shim.sh
- vllm#65185 [Compile] Fix compile warning topk `csrc/topk_histogram_4096_overflow.
  - 仅消除 CUDA 编译告警，未改变运行时行为，且清单与正文一致。
  - files: csrc/topk_histogram_4096.cuh, csrc/topk_histogram_4096_overflow.cuh
- vllm#65199 [Docs] List the Nemotron-3-Diarization plugin
  - 仅文档新增一行插件表格，无 vLLM 代码改动，执行路径未变。
  - files: docs/models/supported_models.md
- vllm#65238 [CI/Build] Add batch-invariance auto-label rule
  - 仅新增 CI 自动打标签规则，不涉及运行时执行路径。
  - files: .github/mergify.yml, .github/workflows/issue_autolabel.yml
- vllm-ascend#20409 [Doc][Misc] Fix TITO setup and response examples in the RL guide
  - 纯文档更新，仅修改 RL 指南中的环境变量与示例，无运行时代码改动。
  - files: docs/source/user_guide/feature_guide/rl.md
- vllm-ascend#20487 [CI] Make the gitleaks secret scan effective in CI
  - 改动仅修复 CI 密钥扫描脚本，不涉及运行时执行路径。
  - files: .github/workflows/scripts/gitleaks.sh
- vllm-ascend#20509 [CI][Model] Add Qwen3.8 Flash Next performance nightly cases for v0.32
  - 仅新增 Nightly 性能测试用例与基线配置，未改动服务实现或执行路径。
  - files: .github/workflows/configs/nightly_config.yaml, .github/workflows/misc/model_dataset_list.json, tests/e2e/cases/models/configs/Qwen/Qwen3.8-Flash-Next-w8a8-mtp-A3.yaml, tests/e2e/cases/models/configs/Qwen/Qwen3.8-Flash-Next-w8a8-mxfp8-mtp-A5.yaml
- vllm-ascend#20534 [Doc] Translated Doc files 2026-11-01
  - 纯文档翻译，仅改动 .po 文件，不涉及运行时。
  - files: docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/Design_Documents/context_parallel.po, docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/Design_Documents/dynamic_chunked_pipeline_parallel.po, docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/Design_Documents/kvpp.po, docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/Design_Documents/model_runner_v1_eplb.po, docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/Design_Documents/model_runner_v2_eplb.po, docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/Design_Documents/persistent_csrc_build_cache.po, docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/contribution/nightly_ci_test.po, docs/source/locale/zh_CN/LC_MESSAGES/developer_guide/contribution/testing.po
- vllm-ascend#20647 [Doc] Remove obsolete mooncake LD_LIBRARY_PATH in AscendStore KV cache
  - 仅从文档中移除过时的 LD_LIBRARY_PATH 导出说明，无运行时代码改动。
  - files: docs/source/user_guide/feature_guide/kv_cache_pool_ascend_store.md
- vllm-ascend#20701 [CI][Feature] Publish image build information for downstream consumers
  - 仅新增 CI 镜像构建信息收集与 OBS 发布，不改变应用运行时或推理服务行为。
  - files: .github/workflows/_collect_build_info.yaml, .github/workflows/_nightly_image_build.yaml, .github/workflows/_schedule_image_build.yaml, .github/workflows/schedule_image_build_and_push.yaml, .github/workflows/schedule_nightly_image_build_with_base.yaml, .github/workflows/scripts/collect_build_info.py, .pre-commit-config.yaml
- vllm-ascend#20706 [Doc][Model] Remove jemalloc and LD_PRELOAD overrides from model guide
  - 仅从模型指南中删除 jemalloc 与 LD_PRELOAD 示例，属于纯文档改动。
  - files: docs/source/tutorials/models/DeepSeek-V4-Pro.md, docs/source/tutorials/models/DeepSeek-V4.1-Flash.md, docs/source/tutorials/models/Kimi-K3.md, docs/source/tutorials/models/Qwen3.5-397B-A17B.md
- vllm-ascend#20707 [Doc][v0.32] Remove jemalloc and LD_PRELOAD overrides from model guide
  - 与 p2 内容相同，仅针对 v0.32 文档分支删除 jemalloc 与 LD_PRELOAD 示例。
  - files: docs/source/tutorials/models/DeepSeek-V4-Pro.md, docs/source/tutorials/models/DeepSeek-V4.1-Flash.md, docs/source/tutorials/models/Kimi-K3.md, docs/source/tutorials/models/Qwen3.5-397B-A17B.md
- vllm-ascend#20708 [Doc][v0.30] Remove jemalloc and LD_PRELOAD overrides from model guide
  - 与 p2 内容相同，仅针对 v0.30 文档分支删除 jemalloc 与 LD_PRELOAD 示例。
  - files: docs/source/tutorials/models/DeepSeek-V4-Pro.md, docs/source/tutorials/models/DeepSeek-V4.1-Flash.md, docs/source/tutorials/models/Kimi-K3.md, docs/source/tutorials/models/Qwen3.5-397B-A17B.md
- vllm-ascend#20745 [v0.30.0][Doc] Translated Doc files 2026-11-03
  - 仅翻译文档文件，不涉及运行时或性能
  - files: docs/source/locale/zh_CN/LC_MESSAGES/getting_started/installation.po, docs/source/locale/zh_CN/LC_MESSAGES/getting_started/installation/install_vllm_ascend.inc.po, docs/source/locale/zh_CN/LC_MESSAGES/tutorials/models/DeepSeek-V4-Pro.po, docs/source/locale/zh_CN/LC_MESSAGES/tutorials/models/Kimi-K3.po
- vllm-ascend#20749 [CI] Fix proxy support for recipe preview dispatch
  - 仅修复 CI 工作流代理支持，不涉及运行时
  - files: .github/workflows/recipes-preview.yml
- vllm-ascend#20753 [Doc][Misc] Update GLM5.3-Flash disaggregated prefill deployment guide
  - 仅更新部署文档，不涉及代码执行路径
  - files: docs/source/tutorials/models/GLM5.3-Flash.md
- vllm-ascend#20762 [Doc][BugFix] Fix --served-model-name flag in Qwen3-30B-A3B tutorial
  - 仅修正教程中的 CLI 参数拼写，属文档改动，不影响运行时行为。
  - files: docs/source/tutorials/models/Qwen3-30B-A3B.md
- vllm-ascend#20768 [v0.32.0][Doc] Remove forced eager mode from GLM W4A4 single-node exam
  - 仅从文档示例中移除 --enforce-eager 参数，属文档改动，未触及运行时代码。
  - files: docs/source/tutorials/models/GLM5.2.md
- vllm-ascend#20775 [CI] Sunset the legacy A5 model test cases in the nightly CI
  - 仅删除 nightly CI 中的 A5 测试用例 yaml 及配置项，属测试基础设施改动。
  - files: .github/workflows/configs/nightly_config.yaml, tests/e2e/cases/models/configs/DeepSeek/DeepSeek_V31_Terminus_w4a8_w8a8_A5.yaml, tests/e2e/cases/models/configs/DeepSeek/DeepSeek_V31_W4A4C8_A5.yaml, tests/e2e/cases/models/configs/Qwen/Qwen3_235b_w8a8_A5.yaml
- vllm-ascend#20779 [CI][BugFix] Run build information collector in Python container
  - 仅修复 CI 构建信息采集器在容器中的 python 调用，属 CI 基础设施改动。
  - files: .github/workflows/_collect_build_info.yaml
- vllm-ascend#20780 [CI] Fix recipe dispatch payloads for older GitHub CLI versions
  - 仅修复 CI 工作流中 GitHub CLI 请求载荷格式，不涉及运行时推理路径。
  - files: .github/workflows/recipes-preview.yml
- vllm-ascend#20794 [CI][BugFix] Use Bash and workspace paths for build information collec
  - 仅修复 CI 构建信息收集工作流的 shell 与路径问题，不涉及运行时推理路径。
  - files: .github/workflows/_collect_build_info.yaml
</details>

## Limitations of this run

* **arm a's model cost is not measured.** The custom screen used for the baseline does
  not write a screening checkpoint, so its calls and tokens are absent from the table
  and read as 0. That is a measurement gap, not a free baseline; the harness now reads
  usage off the client trace, and re-running arm a alone fills the column.
* `run.json` records `dirty: true` because the report directories were untracked at run
  time; the commit `03b2541` is the code that ran.
* There are no human labels. Nothing here is a recall or an accuracy figure.

## arm a minus arm c: what the evidence gate and verification buy

arm a excludes 49 candidates, arm c excludes 28, and every one of c's
exclusions is also a's (0 in c only). The 21 below are excluded
by the baseline and kept by the current policy — the material risk the strict gate
removes, listed so it can be read rather than counted.

| repo | PR | title |
|---|---:|---|
| vllm | 57245 | [LoRA] Add DeepSeek V4.1 language-model adapter support |
| vllm | 57519 | [Bugfix][Benchmark] Fail streams that end in a server error event |
| vllm | 60177 | [Bugfix][Benchmark] Preserve Rust SSE payloads across chunks and comme |
| vllm | 60213 | [Metrics][Frontend] Expose request render duration metric |
| vllm | 61194 | [Bugfix][Watermarking] Skip incomplete opening contexts |
| vllm | 62367 | [Feature] Support batch invariance for ShortConv (LFM2) models |
| vllm | 62470 | [Bugfix][LoRA] Scale embedding LoRA deltas by the base layer's embed_s |
| vllm | 62966 | [Core] Add watermark_config.enforce to override request opt-outs in En |
| vllm | 63204 | [Refactor][ROCm][MoE] Let each AiterExperts subclass own its AITER cal |
| vllm | 63434 | [Bugfix][Frontend] Pass the caller's prompt_token_ids to the chat dere |
| vllm | 64312 | [Quantization] Support CSF-compressed NVFP4 block scales in ModelOpt |
| vllm | 64487 | [MM] Support mm_device_do_normalize for gemma3. |
| vllm | 64558 | [Bugfix][KV Offload] Count each key once per request toward store_thre |
| vllm | 65036 | [Bugfix][Frontend] Report the prompt cache split in the first streamed |
| vllm | 65093 | [Bugfix][Pooling] Fix scoring token limits with MistralTokenizer |
| vllm | 65097 | [XPU][CI]Increase memory for Quantization test and deselect timeout ca |
| vllm | 65127 | [Bugfix] Validate global model seed range |
| vllm | 65174 | [Bugfix][Kimi-VL] Set pad_token_id explicitly in KimiVLConfig |
| vllm-ascend | 20275 | [Doc][Misc] Update GLM5.3-Flash tutorial with SSD offloading and confi |
| vllm-ascend | 20348 | [Refactor] Separate AscendStore pool scheduler modes |
| vllm-ascend | 20731 | [CI] Disable static kernels for GLM-5.3-Flash A3 PD nightly |
