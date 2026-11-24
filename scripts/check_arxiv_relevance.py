"""Fixed seed audit. For all candidates and a frozen reference, use evaluate_arxiv_topic.py."""

import argparse
import json
from datetime import date
from pathlib import Path

from sage_vllm_daily.agents import HarnessError
from sage_vllm_daily.agents.research import ResearchAgent
from sage_vllm_daily.config import BACKENDS, ModelConfig
from sage_vllm_daily.retrieval.contracts import ArxivSource, RetrievalRequest, Window
from sage_vllm_daily.retrieval.pipeline import make_default_collector
from sage_vllm_daily.retrieval.projection import project_events
from sage_vllm_daily.schemas import EvidenceItem

# Freeze expectations before invoking retrieval or models. These are agent-reviewed
# development labels, not a maintainer-approved holdout or exhaustive relevance set.
CASES = [
    (
        "2407.00079",
        "2024-06-24",
        True,
        "Mooncake: A KVCache-centric Disaggregated Architecture for LLM Serving",
        "LLM serving KV cache storage and scheduling",
    ),
    (
        "2405.16444",
        "2024-05-26",
        True,
        "CacheBlend: Fast Large Language Model Serving for RAG with Cached Knowledge Fusion",
        "LLM inference KV reuse",
    ),
    (
        "2610.21035",
        "2026-10-15",
        False,
        "Caching Policies based on Object Sizes",
        "General object cache eviction, no LLM inference contribution",
    ),
]


def main():
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--backend", choices=tuple(BACKENDS), default=None)
    parser.add_argument(
        "--theme-suite",
        action="store_true",
        help="Use topic queries and reviewer-supplied independent paper seeds",
    )
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    queries = ['all:"cache"', 'all:"KV cache"']
    cases = list(CASES)
    if args.theme_suite:
        queries = ['all:"KV cache"', 'all:"LLM serving"', 'all:"attention"']
        cases += [
            (
                "2407.08608",
                "2024-07-11",
                True,
                "FlashAttention-3: Fast and Accurate Attention with Asynchrony and Low-precision",
                "Reviewer-supplied independent seed: attention computation",
            ),
            (
                "2401.09670",
                "2024-01-18",
                True,
                "DistServe: Disaggregating Prefill and Decoding for Goodput-optimized Large Language Model Serving",
                "Reviewer-supplied independent seed: LLM serving",
            ),
        ]
    categories = ["cs.DC", "cs.LG", "cs.PF"]
    plan = {
        "queries": queries,
        "categories": categories,
        "cases": cases,
        "label_author": "agent-reviewed; maintainer confirmation pending",
        "scope": "archived abstracts only",
    }
    (args.output / "plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    rows = []
    for identifier, day, expected, title, reason in cases:
        row = dict(
            identifier=identifier, day=day, title=title, expected=expected, label_reason=reason
        )
        try:
            request = RetrievalRequest(
                window=Window.for_day(date.fromisoformat(day)),
                sources=[ArxivSource(queries=queries, categories=categories)],
            )
            bundle = make_default_collector(cache_dir=args.output / "cache")(
                request, args.output / identifier
            )
            row["collection_status"] = bundle.status
            row["failures"] = [f.code for f in bundle.failures]
            row["candidates"] = [
                {"id": r.metadata.identifier, "title": r.title} for r in bundle.records
            ]
            row["duplicate_ids"] = len(bundle.records) - len({r.record_id for r in bundle.records})
            event = next(
                (
                    e
                    for e in project_events(bundle).events
                    if getattr(e, "arxiv_id", None) == identifier
                ),
                None,
            )
            row["found"] = event is not None
            if event is not None:
                row["version"] = event.version
                # Relevance uses the observed abstract, NOT a historical first-version
                # reconstruction. This does not certify historical cutoff eligibility.
                evidence = EvidenceItem(
                    item_id=identifier + ":abstract",
                    source_type="arxiv_abstract",
                    locator=str(event.url),
                    text=event.abstract,
                    retrieved_at=event.observed_at,
                    retrieved_round=0,
                )
                agent = ResearchAgent(ModelConfig.from_env(args.backend))
                card = agent.analyze(event, [evidence], body_fallback=False)
                row["relevant"] = card.analysis.relevant
                row["program_reason"] = card.analysis.relevance_reason
                row["analysis"] = card.analysis.model_dump(mode="json", exclude={"evidence_quotes"})
        except Exception as error:
            row["error"] = type(error).__name__
            if isinstance(error, HarnessError):
                row["error_reason"] = str(error)
        rows.append(row)
        (args.output / "results.json").write_text(
            json.dumps({"plan": plan, "rows": rows}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(
            identifier,
            {
                k: row.get(k)
                for k in ["collection_status", "found", "relevant", "program_reason", "error"]
            },
            flush=True,
        )


if __name__ == "__main__":
    main()
