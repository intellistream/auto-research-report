"""Decide, from a search result alone, whether a pull request is worth deep retrieval.

The expensive part of collection is not discovery: four paginated searches find every
candidate cheaply. It is the per-pull-request fan-out — detail, timeline, comments,
reviews, review comments, commits and optionally the file list — which costs six or
seven requests and the bulk of the archive budget. Most of that work is spent on pull
requests that cannot appear in a performance report.

This module is the gate in front of that fan-out. It reads only the bytes the search
response already returned (title, body, labels, state, timestamps) and decides:

* ``relevant``    — the title names a change to an inference-performance mechanism, or
  the author declares performance intent (``[Perf]`` tag, "optimize", "speedup");
* ``uncertain``   — something is there but not enough to call it a performance change:
  a mechanism mentioned only in the body, a model-intake title, a scope that conflicts
  with a performance claim;
* ``irrelevant``  — the author declared a non-runtime scope (docs / CI / tests /
  packaging), or the change is confined to a peripheral subsystem with no mechanism
  term anywhere.

Only ``irrelevant`` is skipped, and ``uncertain`` is kept, because a missed optimization
costs more than a wasted fetch. The rules are a vocabulary and a fixed order of
application, not a score: every verdict carries the terms that produced it, so a
reviewer can argue with the reason string instead of the number.

Two structural facts about these repositories shape the rules (audited 2026-11-05):

* both templates embed large fixed blocks — HTML comments with prompts, an unchecked
  checklist, and in ``vllm-ascend`` a literal ``**Performance impact**`` item — so the
  body has to be cleaned before any word in it means anything;
* ``vllm`` labels most pull requests automatically from changed paths, and its
  ``performance`` label is applied to changes under ``benchmarks/``, not to
  optimizations. A label is therefore a hint, never a decision.

Nothing here may depend on network state or on other candidates; replay has to reach
the same verdicts from the same archived bytes, otherwise budgets and archives drift.
"""

import re
from typing import Literal, NamedTuple

# Bumped whenever a rule changes, so an archived skip can be explained later: the
# string is written into the collection's `coverage_limitations` next to the counts.
RULE_VERSION = "relevance/3"

VERDICTS = ("relevant", "irrelevant", "uncertain")

Verdict = Literal["relevant", "irrelevant", "uncertain"]

# Title tags that declare the kind of change. These are the only tags that can decide a
# skip: `[Kernel]` says where, `[Doc]` says what.
NON_RUNTIME_TAGS = {
    "doc": "docs",
    "docs": "docs",
    "documentation": "docs",
    "ci": "ci",
    "ci build": "ci",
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

# Title tags that declare performance intent outright. `[Perf]` is a type tag in the
# vLLM contributing guide, so it is the author's own claim about the change.
PERFORMANCE_TAGS = {"perf", "performance", "optimization", "optimisation", "speedup"}

# Labels that hint at performance. Deliberately weak: vLLM's `performance` label is
# applied by changed path (`benchmarks/`, `.buildkite/performance-benchmarks/`), so it
# says "this touches benchmark files", which a benchmark deletion also satisfies.
PERFORMANCE_LABELS = {"perf", "performance"}

# Subsystems whose pull requests rarely touch the inference hot path. Skipping them
# needs a second condition: no mechanism term anywhere in the title or cleaned body.
PERIPHERAL_TAGS = {
    "frontend": "frontend",
    "rust frontend": "frontend",
    "tool parser": "tool parser",
    "tool calling": "tool parser",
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

# Inference-performance mechanisms, grouped by engineering area so the review of this
# file can be about areas rather than a word list. A match in the *title* means the
# author is changing that mechanism; a match in the body only means it was mentioned.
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
        "ascendc",
        "triton",
        "cutlass",
        "cute",
        "inductor",
        "torch.compile",
        "torch compile",
        "custom op",
        "custom_op",
        "cuda graph",
        "aclgraph",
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
        "kv pool",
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
        "dplb",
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
        "allgather",
        "all-gather",
        "all2all",
        "all-to-all",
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
        "grouped gemm",
    ),
}

# Words that stay out of the groups above on purpose. Each appears in ordinary prose of
# unrelated pull requests — `regression` is in the vllm-ascend checklist, `expert` is in
# every MoE description, `router` names a component — so a body match says nothing about
# performance. They are still recorded, as `weak`, so a verdict can explain itself.
WEAK_TERMS = (
    "memory",
    "cache",
    "compile",
    "dispatch",
    "pipeline",
    "stream",
    "router",
    "routers",
    "expert",
    "experts",
    "regression",
    "benchmark",
    "benchmarks",
    "performance",
    "perf",
    "overhead",
    "efficiency",
    "utilization",
    "scaling",
    "oom",
    "out of memory",
)

# Performance intent expressed in the title in words rather than tags.
_TITLE_INTENT = re.compile(
    r"(?<![a-z0-9])(optimiz\w*|speed\s?up|speed-up|faster|accelerat\w*|"
    r"latency|throughput|perf)(?![a-z0-9])"
)

# Titles that announce intake rather than a change to a mechanism. `[Model] Add X
# support` mentions attention because the model has attention, not because the pull
# request makes attention faster.
_INTAKE_VERB = re.compile(
    r"^\s*(?:\[[^\]]{1,40}\]\s*)*(add|adds|support|supports|implement|implements|"
    r"introduce|introduces|enable|enables|integrate|integrates|adapt|adapts|"
    r"backport|backports|align|aligns|migrate|migrates|bump|bumps|update|updates)\b",
    re.IGNORECASE,
)
# "Add X support", "Support Y", "Implement Z" are intake; "Enable Step5 SwiGLU in
# TRTLLM MoE" is not, and treating every verb as intake would demote real work.
_SUPPORT = re.compile(r"(?<![a-z0-9])supports?(?:ed|ing)?(?![a-z0-9])", re.IGNORECASE)


def _is_intake(title: str) -> bool:
    return bool(_INTAKE_VERB.match(title) and _SUPPORT.search(title))


# A claim of measured improvement: a ratio, or a percentage tied to a direction. Kept
# narrow on purpose — "improves clarity" must not qualify.
_CLAIM = re.compile(
    r"(\d+(?:\.\d+)?\s*[x×]\s*(?:faster|speedup|speed-up|less|more)|"
    r"(?:speedup|speed-up|speed up|speedups)\s*(?:of|by|up to)?\s*\d|"
    r"\d+(?:\.\d+)?\s*%\s*(?:faster|higher|lower|less|fewer|improvement|reduction|"
    r"speedup|gain)|"
    r"(?:reduc|lower|cut|drop|shrink|decreas)\w*[^.\n]{0,40}\bby\s+\d+(?:\.\d+)?\s*%|"
    r"(?:increas|improv)\w*[^.\n]{0,40}\bby\s+\d+(?:\.\d+)?\s*%)",
    re.IGNORECASE,
)

# Terms that, on their own, do not identify a mechanism but do say the author is
# talking about speed or resources. Used only to stop a peripheral skip: a `[Frontend]`
# pull request that discusses overhead is not the same as one that discusses auth.
_PERF_WORDS = re.compile(
    r"(?<![a-z0-9])(overhead|latency|throughput|efficiency|utilization|utilisation|"
    r"benchmark|faster|memory|oom|scaling)(?![a-z0-9])",
    re.IGNORECASE,
)

_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_UNTERMINATED_COMMENT = re.compile(r"<!--.*\Z", re.DOTALL)
_DETAILS = re.compile(r"<details\b.*?</details\s*>", re.DOTALL | re.IGNORECASE)
_CHECKBOX = re.compile(r"^\s*[-*]\s*\[[ xX]\]")
_FENCE = re.compile(r"```.*?```", re.DOTALL)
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
_WEAK_PATTERN = _patterns(WEAK_TERMS)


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


def label_names(item) -> set[str]:
    """Label names from either shape GitHub hands out.

    The search API returns ``[{"id": …, "name": "performance"}]``; normalized fixtures
    and older archives carry ``["performance"]``. Reading only one of the two silently
    dropped every label on a live run.
    """
    names = set()
    for label in item.get("labels") or []:
        if isinstance(label, str):
            names.add(label.strip().lower())
        elif isinstance(label, dict):
            name = label.get("name")
            if isinstance(name, str):
                names.add(name.strip().lower())
    return names


def _normalize_tag(tag: str) -> str:
    """`[ToolParser]`, `[tool_parser]` and `[Tool Parser]` are the same scope."""
    text = re.sub(r"[_\-/]+", " ", tag)
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def _tags(title: str):
    """Scopes declared in the title: bracketed tags plus a conventional-commit scope."""
    found = []
    match = _TAG.match(title)
    if match:
        for tag in re.findall(r"\[([^\]]{1,40})\]", match.group(0)):
            found.append(_normalize_tag(tag))
    conventional = _CONVENTIONAL.match(title)
    if conventional:
        found.append(_normalize_tag(conventional.group("kind")))
        if conventional.group("scope"):
            found.append(_normalize_tag(conventional.group("scope")))
    return found


def clean_body(text: str) -> str:
    """Strip the fixed template so only author-written text is left.

    Both templates ship blocks that would otherwise decide verdicts: HTML comments with
    instructions, a ``<details>`` checklist, unchecked ``- [ ]`` items — and in
    ``vllm-ascend`` a literal "**Performance impact**" bullet. Without this, every
    ``vllm-ascend`` pull request that leaves the template untouched looks like it makes
    a performance claim.
    """
    if not isinstance(text, str) or not text:
        return ""
    text = _DETAILS.sub(" ", text)
    text = _COMMENT.sub(" ", text)
    text = _UNTERMINATED_COMMENT.sub(" ", text)

    kept, continuation = [], False
    for line in text.splitlines():
        if "BEFORE SUBMITTING" in line.upper():
            # Everything after this marker is template tail, not the description.
            break
        if _CHECKBOX.match(line):
            continuation = True
            continue
        if continuation and line.startswith((" ", "\t")) and line.strip():
            continue
        continuation = False
        kept.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


def _mechanisms(text: str):
    hits = []
    for name, pattern in _MECHANISM_PATTERNS.items():
        for match in pattern.finditer(text):
            hits.append(Signal(name, match.group(1)))
    return hits


def _weak(text: str):
    return [Signal("weak", match.group(1)) for match in _WEAK_PATTERN.finditer(text)]


def classify(item: dict) -> Classification:
    """Decide one candidate from its search result; never raises on odd payloads."""
    title = item.get("title") if isinstance(item.get("title"), str) else ""
    body = clean_body(item.get("body"))
    labels = label_names(item)
    tags = _tags(title)
    tag_set = set(tags)
    lowered_title = title.lower()

    # 1. The author declared the change is performance work. In vLLM `[Perf]` is a type
    #    tag, so this is the strongest thing a title can say.
    perf_tags = sorted(tag_set & PERFORMANCE_TAGS)
    if perf_tags:
        return Classification("relevant", (f"performance-intent:{perf_tags[0]}",))

    # 2. A declared non-runtime scope. Area tags (`[KV Cache]`) do not contradict it —
    #    they say where the change is, not what kind it is — but a performance claim
    #    does, and a conflict is kept rather than resolved by guessing.
    declared = sorted({NON_RUNTIME_TAGS[tag] for tag in tags if tag in NON_RUNTIME_TAGS})
    if declared:
        claim = _CLAIM.search(body) or _CLAIM.search(title)
        intent = _TITLE_INTENT.search(title)
        if claim or intent:
            return Classification(
                "uncertain",
                (
                    f"scope-conflict:{declared[0]}",
                    f"intent:{(claim or intent).group(0).strip()[:40]}",
                ),
            )
        return Classification("irrelevant", (f"scope:{declared[0]}",))

    # 3. The title declares performance intent in words: "KV-projection optimization",
    #    "remove redundant ... to speed up". Explicit, so it outranks the intake check
    #    below — "add an optimized kernel" is still an optimization.
    intent = _TITLE_INTENT.search(title)
    if intent:
        return Classification("relevant", (f"performance-intent:{intent.group(0).strip()}",))

    # 4. The title names a mechanism. That is the author saying what the change is
    #    about, which is as close to "modifies" as a search result can get.
    title_mechanisms = _mechanisms(lowered_title)
    if title_mechanisms:
        best = sorted(title_mechanisms)[0]
        if _is_intake(title):
            # "Add support for X attention" is model intake, not a faster attention.
            return Classification("uncertain", (f"intake:{best.kind}:{best.value}",))
        return Classification("relevant", (f"mechanism:{best.kind}:{best.value}",))

    # 5. No mechanism in the title, but the description claims a measured gain.
    claim = _CLAIM.search(body)
    if claim:
        return Classification("relevant", (f"claim:{claim.group(0).strip()[:40]}",))

    # 6. Confined to a peripheral subsystem, and nothing anywhere says speed or
    #    resources. A `[Frontend]` pull request that talks about overhead is not the
    #    same as one that talks about auth, so the skip needs both conditions.
    peripheral = sorted({PERIPHERAL_TAGS[tag] for tag in tags if tag in PERIPHERAL_TAGS})
    if peripheral:
        # Reproduction commands and pasted logs live in fenced blocks; a term there is
        # not the author saying anything about performance.
        prose = _FENCE.sub(" ", body).lower()
        signal = _mechanisms(f"{lowered_title}\n{prose}") or _PERF_WORDS.search(
            f"{lowered_title}\n{prose}"
        )
        if not signal:
            return Classification("irrelevant", (f"peripheral:{peripheral[0]}",))
        term = signal[0].value if isinstance(signal, list) else signal.group(0)
        return Classification("uncertain", (f"peripheral:{peripheral[0]}", f"signal:{term}"))

    # 7. Intake title: mentions a mechanism somewhere, but announces support.
    if _is_intake(title):
        return Classification("uncertain", ("intake-title",))

    # 8. A mechanism is mentioned but not changed. Keep it — a body-only mention is
    #    how an implicit optimization usually reads.
    body_mechanisms = _mechanisms(f"{lowered_title}\n{body.lower()}")
    if body_mechanisms:
        best = sorted(body_mechanisms)[0]
        return Classification("uncertain", (f"body-mention:{best.kind}:{best.value}",))

    weak = _weak(f"{lowered_title}\n{body.lower()}")
    if weak:
        return Classification("uncertain", (f"weak:{sorted(weak)[0].value}",))

    if labels & PERFORMANCE_LABELS:
        # Recorded, but not decisive: in this repository the label follows changed
        # benchmark paths, so it is evidence about files, not about the change.
        return Classification("uncertain", (f"label:{sorted(labels & PERFORMANCE_LABELS)[0]}",))

    return Classification("uncertain", ("no-signal",))


def classify_all(items) -> dict:
    """Stable key → classification, so callers agree on the same decision."""
    return {key: classify(item) for key, item in items.items()}


def gate_decision(request, item) -> tuple[str, ...]:
    """Reasons to skip this candidate under the request's profile; empty means keep.

    One entry point for the collector, the normalizer and replay: all three have to reach
    the same decision from the same bytes, so none of them may re-implement the rule.
    """
    if performance_profile(request) != "performance":
        return ()
    result = classify(item)
    return result.reasons if result.skip else ()


def performance_profile(request) -> str:
    """The gate requested by a request, if any; replay reads the same field."""
    for source in getattr(request, "sources", ()) or ():
        if getattr(source, "source_type", None) == "github":
            return getattr(source, "performance_profile", "off")
    return "off"
