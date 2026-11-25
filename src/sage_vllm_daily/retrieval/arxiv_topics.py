"""Auditable topic preset for daily inference-performance papers."""

INFERENCE_CATEGORIES = ("cs.DC", "cs.LG", "cs.PF")

INFERENCE_QUERIES = (
    'all:"KV cache"',
    'all:"LLM serving"',
    'all:"attention"',
    '((ti:"large language model" OR ti:"large language models" OR abs:"large models" '
    'OR abs:"LLM" OR abs:"LLMs") AND (abs:"inference" OR abs:"serving" OR abs:"accelerators"))',
    '((abs:"inference" OR abs:"generation" OR abs:"synthesis" OR abs:"synthesize") '
    'AND (abs:"memory" OR abs:"throughput" OR abs:"real-time" OR abs:"real time"))',
    # Cover algorithms whose abstracts describe execution as sampling or decoding,
    # and compact deployments that may omit the words "LLM inference" altogether.
    "(((abs:diffusion OR abs:diffusions OR abs:generative OR abs:autoencoder OR abs:sampler) "
    'AND (abs:"sampling steps" OR abs:"single step" OR abs:"fast sampler" '
    'OR abs:"inference time" OR abs:"runtime efficiency" OR abs:"conditional sampling" '
    'OR abs:"decoding order" OR abs:"function evaluations")) '
    'OR ((abs:"state space models" OR abs:Mamba) AND (abs:NPU OR abs:NPUs)) '
    'OR abs:"edge language models" OR ti:"speculative decoding" '
    'OR abs:"speculative decoding" OR abs:vLLM)',
    # Model compression and dynamic computation can name a mechanism without
    # using inference/serving terminology. Keep the model qualifiers explicit.
    "(((ti:compression OR ti:quantization OR ti:pruning) "
    'AND (ti:LLM OR ti:"language model" OR ti:"language models" '
    'OR abs:"large language models" OR abs:Transformer)) '
    'OR (ti:inference AND (ti:"low precision" OR ti:"low bit widths")) '
    'OR ((ti:MoE OR ti:"mixture of experts" OR abs:"mixture of experts") '
    'AND (ti:routing OR abs:"inference" OR abs:"conditional computation")) '
    'OR ti:"conditional computation")',
)
