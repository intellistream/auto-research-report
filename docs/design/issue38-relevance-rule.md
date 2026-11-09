# Screening rule: object, action, relevance

The screen answers one question per merged pull request: **is there a mechanism here that
changes what inference costs, or that stops it from working?** It does not decide whether
the change would make a good article — that needs the material the analysis stage collects.

## The three questions

**Object** — which component the change lands in: inference runtime, scheduler or continuous
batching, KV cache or offloading, attention or kernel, communication or parallelism, model
loading or quantization execution, memory management, prefill/decode/serving. The file path
is a hint about the object and nothing more.

**Action** — what the change actually does. The vocabulary that matters: fewer
computations, fewer bytes moved, fewer synchronisations, fewer messages, a different
scheduling or caching or batching or loading mechanism, a shorter critical path, or a
failure mode (start-up failure, deadlock, hang, OOM) that stops serving.

**Relevance** — a three-way answer, and the third one is not a polite no:

| verdict | means |
|---|---|
| `relevant` | A mechanism of the kind above is stated. A missing benchmark is not a reason to say otherwise. |
| `irrelevant` | The material shows the change is outside that scope: docs, CI, tests, tooling, model registration, format or config support, numerical-correctness fixes, equivalent refactors. |
| `uncertain` | The material cannot settle it: body and file list disagree, change is mixed, the excerpt is cut, the model call failed. |

## The boundary that took a real run to find

On the 2026-11-03 capture the screen kept six pull requests that a human reading the same
material calls irrelevant. All six touch runtime files:

| PR | object | action | why it is not a performance item |
|---|---|---|---|
| vLLM #62966 | EngineCore admission, watermark config | adds an opt-in enforce flag | changes *which* requests are watermarked, not what they cost |
| vLLM #61194 | GPU sampler, speculative decode | ordinary sampling until the context is complete | numerical correctness; detection and PRF preserved |
| vLLM-ascend #20348 | AscendStore pool scheduler | extracts a base class, moves bookkeeping | body states the transfer behaviour is preserved |
| vLLM #65245 | benchmark dataset loading | stops double chat-templating | changes a measurement, not the served path |
| vLLM #64312 | ModelOpt NVFP4 loading | decodes CSF-compressed scales | adds a checkpoint format; existing path unchanged |
| vLLM #64558 | CPU KV offload admission | counts a key once per request | **relevant** — changes how much data moves to the CPU tier |

Five of six were kept as `relevant` because the model read the *object* and stopped: the file
is under `vllm/v1/…`, so the change looks like a runtime change. The rule was not wrong, it
was incomplete. Two sentences were added to the prompt:

* the `irrelevant` list now names config switches, new weight/quantization formats,
  numerical-correctness fixes and behaviour-preserving refactors explicitly, "even when those
  files sit under a runtime directory";
* the file-list paragraph now says a runtime path only locates the change, and that
  `relevant` requires pointing at the cost or the failure that the action removes.

## What this rule deliberately does not do

It does not require a benchmark. It does not exclude on keywords. It does not rank, cap, or
target a number of exclusions — the 28-of-122 rate on 2026-11-03 is a regression reference,
not a goal. And it does not let the screening verdict stand in for evidence: a reading on
material of unknown completeness is stored as `likely` and can never exclude; only a verdict
resting on a complete file listing is `judged`.

## Labelled sample

`docs/quality-cases/issue38-20261103/labels.json` holds the six disputed cases plus five clear
positives and negatives, each with object, action and basis. It is a spot-check set for
Issue #49, not a gold set, and no recall figure may be derived from it.
