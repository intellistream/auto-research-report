"""Versioned, deterministic title/label preselection from archived search pages.

This is a bounded editorial discovery scope, not a relevance verdict or a recall
claim. Bodies never influence admission. All decisions survive normalization.
"""

import re
from collections import deque

from sage_vllm_daily.retrieval.contracts import CandidateDecision

SIGNALS = {
    "explicit_performance": (
        8,
        r"\b(?:perf|performance|optimi[sz]\w*|speed\w*|latency|throughput|faster|accelerat\w*)\b",
    ),
    "kernel_compute": (
        3,
        r"\b(?:kernel\w*|attention|flash\w*|gemm|matmul|fused|fusion|quant\w*|fp8|fp4|int8|int4|moe|triton|cuda|cublas|cutlass)\b",
    ),
    "runtime_memory": (
        3,
        r"\b(?:runtime|cache|caching|memory|allocat\w*|scheduler|scheduling|batch\w*|prefill|decode|decoding|speculat\w*|serving|offload\w*|parallel\w*|collective\w*|nccl|allreduce|all_reduce|alltoall|all_to_all|graph|async\w*|overlap\w*|dispatch\w*|synchron\w*)\b",
    ),
}


def select_candidates(bundle, root, candidates):
    """Return detail-fetch order and per-candidate audit, using archived bytes only."""
    from sage_vllm_daily.retrieval.github_normalize import read_body, timestamp

    source = next(s for s in bundle.request.sources if s.source_type == "github")
    lifecycle_queries = {q.query_id for q in bundle.queries if q.qualifier != "updated"}
    if source.candidate_policy == "selected-v1":
        selected = set(source.selected_records)
        known = {f"github:pull:{repo}:{number}" for repo, number in candidates}
        if not selected <= known:
            raise ValueError("Selection plan includes undiscovered PRs")
        decisions = {
            key: CandidateDecision(
                policy="selected-v1",
                title="",
                labels=[],
                score=0,
                signals=[],
                lifecycle=bool(queries & lifecycle_queries),
                selected=f"github:pull:{key[0]}:{key[1]}" in selected,
                reason="selected"
                if f"github:pull:{key[0]}:{key[1]}" in selected
                else "not_selected",
            )
            for key, queries in candidates.items()
        }
        return sorted(key for key, d in decisions.items() if d.selected), decisions
    if source.candidate_policy == "all":

        def priority(key):
            return (not bool(candidates[key] & lifecycle_queries), -key[1])

        decisions = {}
        eligible = candidates
    else:
        raws = {r.response_id: r for r in bundle.raw_responses}
        observations = {}
        for query in bundle.queries:
            for rid in query.response_ids:
                payload = read_body(root, raws[rid])
                if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
                    continue
                for item in payload["items"]:
                    if (
                        isinstance(item, dict)
                        and (query.repository, item.get("number")) in candidates
                    ):
                        # Last consumed search observation wins; no live state is consulted.
                        observations[(query.repository, item["number"])] = item
        decisions = {}
        for key in candidates:
            item = observations.get(key, {})
            title = item.get("title") if isinstance(item.get("title"), str) else ""
            labels = sorted(
                {
                    label.get("name", "") if isinstance(label, dict) else label
                    for label in item.get("labels", [])
                    if isinstance(label, str)
                    or (isinstance(label, dict) and isinstance(label.get("name"), str))
                }
            )
            text = (title + " " + " ".join(labels)).casefold()
            signals = [name for name, (_, pattern) in SIGNALS.items() if re.search(pattern, text)]
            reason = "selected" if signals else "no_title_label_signal"
            if re.match(
                r"^\s*(?:\[(?:docs?|documentation|ci|style|lint|sync)\]|(?:docs?|ci|style|lint|chore)(?:\([^)]*\))?:|merge (?:branch|main|upstream)\b)",
                title,
                re.I,
            ):
                reason = "nonruntime_title_scope"
            try:
                if timestamp(item["created_at"]) >= bundle.request.window.end_exclusive:
                    reason = "created_after_window"
            except (KeyError, TypeError, ValueError, AttributeError):
                pass  # Missing search timestamp is not evidence of an out-of-window creation.
            decisions[key] = CandidateDecision(
                title=title,
                labels=labels,
                score=sum(SIGNALS[name][0] for name in signals),
                signals=signals,
                lifecycle=bool(candidates[key] & lifecycle_queries),
                selected=reason == "selected",
                reason=reason,
            )
        eligible = [key for key, decision in decisions.items() if decision.selected]

        def priority(key):
            return (not decisions[key].lifecycle, -decisions[key].score, -key[1])

    queues = {
        repo: deque(sorted((key for key in eligible if key[0] == repo), key=priority))
        for repo in sorted({key[0] for key in eligible})
    }
    ordered = []
    while any(queues.values()):
        for queue in queues.values():
            if queue:
                ordered.append(queue.popleft())
    if decisions:
        for rank, key in enumerate(ordered, 1):
            decisions[key].rank = rank
            if rank > source.candidate_limit:
                decisions[key].selected = False
                decisions[key].reason = "rank_limit"
        ordered = ordered[: source.candidate_limit]
    return ordered, decisions


def policy_limitations(source, discoveries):
    if source.candidate_policy == "all":
        return []
    if source.candidate_policy == "selected-v1":
        return [
            "selected-v1: explicit daily-scope and relevance plan before detail retrieval; "
            "uncertain relevance is retained; exclusions and date uncertainty are in the search plan. "
            "No top-N ranking limit. Reused responses retain their original observation time."
        ]
    selected = sum(
        bool(d.candidate_decision and d.candidate_decision.selected) for d in discoveries
    )
    return [
        f"performance-v1: title/label preselection admitted {selected} of {len(discoveries)} discovered PRs "
        f"(limit {source.candidate_limit}); remaining PRs were excluded by declared policy before detail retrieval. "
        "Per-repository round-robin ranks lifecycle queries first, then keyword score and descending PR number. "
        "Obvious docs/CI/style/sync title prefixes are excluded; labels alone never exclude a PR. This bounded sample is not exhaustive daily performance coverage; title/label screening can miss relevant work. "
        "All selection scores, reasons and omissions are recorded in discoveries."
    ]
