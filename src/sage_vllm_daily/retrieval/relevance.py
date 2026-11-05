"""Decide, from a search result alone, whether a pull request is worth deep retrieval.

The expensive part of collection is not discovery: four paginated searches find every
candidate cheaply. It is the per-pull-request fan-out — detail, timeline, comments,
reviews, review comments, commits and optionally the file list — which costs six or
seven requests and the bulk of the archive budget. Most of that work is spent on pull
requests that cannot appear in a performance report.

This module is the gate in front of that fan-out. It reads only the bytes the search
response already returned (title, body, labels, state, timestamps) and decides:

* ``relevant``    — an inference-performance mechanism is named;
* ``uncertain``   — nothing decisive either way;
* ``irrelevant``  — the author declared a scope that changes no runtime behaviour.

Only ``irrelevant`` is skipped, and ``uncertain`` is kept by default, because a
missed optimization costs more than a wasted fetch. The rules are a vocabulary and a
fixed order of application, not a score: every verdict carries the terms that
produced it, so a reviewer can argue with the reason string instead of the number.

Nothing here may depend on network state or on other candidates; replay has to reach
the same verdicts from the same archived bytes, otherwise budgets and archives drift.
"""

import re
from typing import Literal, NamedTuple

VERDICTS = ("relevant", "irrelevant", "uncertain")

Verdict = Literal["relevant", "irrelevant", "uncertain"]

# Labels that state a performance intent. They are the author's own claim, so they win
# over every other signal.
PERFORMANCE_LABELS = frozenset({"performance", "perf"})

# Labels are not used to decide that a change is out of scope. In this repository
# `documentation` is applied to kernel work as a catch-all, so a label-based skip
# silently drops real optimizations. Only the scope an author declares in the title
# counts, and labels can only ever promote a candidate.

# Conventional-commit and bracketed scope spellings that mean the same thing.
NON_RUNTIME_TAGS = {
    "doc": "docs",
    "docs": "docs",
    "documentation": "docs",
    "ci": "ci",
    "build": "build",
    "docker": "docker",
    "test": "tests",
    "tests": "tests",
    "testing": "tests",
    "chore": "chore",
    "style": "style",
    "lint": "lint",
    "release": "release",
    "typo": "typo",
}

# Subsystems whose pull requests rarely touch the inference hot path. Skipping them
# needs a second condition below: no mechanism term anywhere in the title or body.
PERIPHERAL_TAGS = {
    "frontend": "frontend",
    "rust frontend": "frontend",
    "tool parser": "tool_parser",
    "tool calling": "tool_parser",
    "openai api": "api",
    "responses api": "api",
    "audio": "audio",
    "asr": "audio",
    "transcription": "audio",
    "watermarking": "watermark",
    "metrics": "observability",
    "logging": "observability",
    "tracing": "observability",
    "telemetry": "observability",
}

# Inference-performance mechanisms. Grouped so a verdict can say which family matched
# and so the review of this file can be about engineering areas, not a word list.
MECHANISM_GROUPS = {
    "attention": (
        "attention",
        "attn",
        "flash attention",
        "flash_attn",
        "flashinfer",
        "flashmla",
        "mla",
        "mha",
        "gdna",
        "gdn",
        "chunked prefill",
        "prefix caching",
        "prefill",
    ),
    "kernel": (
        "kernel",
        "kernels",
        "triton",
        "cutlass",
        "cute",
        "inductor",
        "torch.compile",
        "torch compile",
        "custom op",
        "custom_op",
        "cuda graph",
        "graph capture",
        "cudagraph",
        "aiter",
        "flydsl",
        "gemm",
        "gemv",
        "wgmma",
        "tma",
    ),
    "memory": (
        "kv cache",
        "kv-cache",
        "kv connector",
        "kv offload",
        "allocator",
        "cumem",
        "vram",
        "hbm",
        "memory footprint",
        "paged",
        "offload",
        "prefetch",
        "zero-copy",
        "copy engine",
    ),
    "scheduling": (
        "scheduler",
        "scheduling",
        "continuous batching",
        "batching",
        "preempt",
        "load balancing",
        "load-balancing",
        "eplb",
        "priority queue",
        "waiting queue",
    ),
    "quantization": (
        "quantization",
        "quantized",
        "quant",
        "fp8",
        "fp4",
        "nvfp4",
        "mxfp8",
        "mxfp4",
        "int8",
        "int4",
        "w4a8",
        "wna16",
        "marlin",
        "compressed-tensors",
        "gptq",
        "awq",
    ),
    "speculative": (
        "speculative",
        "spec decode",
        "speculator",
        "eagle",
        "medusa",
        "suffix decoding",
        "mtp",
        "draft model",
    ),
    "distributed": (
        "all-reduce",
        "allreduce",
        "all gather",
        "all-gather",
        "nccl",
        "ccl",
        "expert parallel",
        "tensor parallel",
        "pipeline parallel",
        "parallelism",
        "tp",
        "pp",
        "ep",
        "p2p",
        "sharding",
        "communication",
    ),
    "moe": (
        "moe",
        "fused moe",
        "expert",
        "experts",
        "router",
        "top-k",
        "topk",
        "grouped gemm",
    ),
    "runtime": (
        "throughput",
        "latency",
        "ttft",
        "tpot",
        "tokens/s",
        "tokens per second",
        "qps",
        "benchmark",
        "performance",
        "perf",
        "regression",
        "speedup",
        "optimize",
        "optimization",
        "optimized",
        "overhead",
        "scaling",
        "utilization",
        "efficiency",
        "oom",
        "out of memory",
    ),
}

# Words that name a mechanism but are too common in unrelated prose to decide alone.
# They still count, because a pull request that mentions them usually touches the
# hot path; they are listed separately so the reason string can say "weak".
WEAK_MECHANISMS = ("memory", "compile", "dispatch", "pipeline", "cache", "stream")

_TAG = re.compile(r"^\s*(?:\[(?P<tag>[^\]]{1,40})\]\s*)+")
_CONVENTIONAL = re.compile(r"^\s*(?P<kind>[a-z]+)(?:\((?P<scope>[^)]{1,40})\))?!?:")


def _patterns(words):
    # Longest first so "flash attention" is matched before "attention"; the boundary
    # keeps "tp" from matching inside "input".
    ordered = sorted({word.lower() for word in words}, key=len, reverse=True)
    return re.compile(
        r"(?<![a-z0-9])(" + "|".join(re.escape(word) for word in ordered) + r")(?![a-z0-9])"
    )


_MECHANISM_PATTERNS = {name: _patterns(words) for name, words in MECHANISM_GROUPS.items()}
_WEAK_PATTERN = _patterns(WEAK_MECHANISMS)


class Signal(NamedTuple):
    """One matched term and where it came from."""

    kind: str
    value: str


class Classification(NamedTuple):
    verdict: Verdict
    reasons: tuple[str, ...]

    @property
    def skip(self):
        return self.verdict == "irrelevant"


def _tags(title: str):
    """Scopes declared in the title: bracketed tags plus a conventional-commit scope."""
    found = []
    match = _TAG.match(title)
    if match:
        for tag in re.findall(r"\[([^\]]{1,40})\]", match.group(0)):
            found.append(tag.strip().lower())
    conventional = _CONVENTIONAL.match(title)
    if conventional:
        found.append(conventional.group("kind"))
        if conventional.group("scope"):
            found.append(conventional.group("scope").strip().lower())
    return found


def _mechanisms(text: str):
    hits = []
    for name, pattern in _MECHANISM_PATTERNS.items():
        for match in pattern.finditer(text):
            hits.append(Signal(name, match.group(1)))
    for match in _WEAK_PATTERN.finditer(text):
        hits.append(Signal("weak", match.group(1)))
    return hits


def classify(item: dict) -> Classification:
    """Decide one candidate from its search result; never raises on odd payloads."""
    title = item.get("title") if isinstance(item.get("title"), str) else ""
    body = item.get("body") if isinstance(item.get("body"), str) else ""
    labels = {label.lower() for label in item.get("labels") or [] if isinstance(label, str)}
    tags = _tags(title)
    tag_set = set(tags)

    if labels & PERFORMANCE_LABELS or tag_set & {"perf", "performance", "optimization"}:
        matched = sorted(labels & PERFORMANCE_LABELS) or sorted(
            tag_set & {"perf", "performance", "optimization"}
        )
        return Classification("relevant", (f"performance-intent:{matched[0]}",))

    # The author declared a scope in the title that cannot change runtime behaviour.
    # That declaration is decisive: a mechanism word in the prose of a CI pull request
    # does not make the pull request a performance change.
    declared = {NON_RUNTIME_TAGS[tag] for tag in tags if tag in NON_RUNTIME_TAGS}
    if declared:
        return Classification("irrelevant", (f"scope:{sorted(declared)[0]}",))

    peripheral = {PERIPHERAL_TAGS[tag] for tag in tags if tag in PERIPHERAL_TAGS}
    mechanisms = _mechanisms(f"{title}\n{body}".lower())
    if mechanisms:
        strong = [hit for hit in mechanisms if hit.kind != "weak"]
        best = sorted(strong or mechanisms)[0]
        if peripheral:
            return Classification(
                "relevant",
                (f"mechanism:{best.kind}:{best.value}", f"peripheral:{sorted(peripheral)[0]}"),
            )
        return Classification(
            "relevant" if strong else "uncertain", (f"mechanism:{best.kind}:{best.value}",)
        )

    if peripheral:
        return Classification("irrelevant", (f"peripheral:{sorted(peripheral)[0]}",))
    return Classification("uncertain", ("no-signal",))


def classify_all(items) -> dict:
    """Stable key → classification, so callers agree on the same decision."""
    return {key: classify(item) for key, item in items.items()}


def performance_profile(request) -> str:
    """The gate requested by a request, if any; replay reads the same field."""
    for source in getattr(request, "sources", ()) or ():
        if getattr(source, "source_type", None) == "github":
            return getattr(source, "performance_profile", "off")
    return "off"
