"""Evaluate every candidate against an independently frozen topic reference manifest."""

import argparse
import hashlib
import json
from pathlib import Path

from sage_vllm_daily import schemas
from sage_vllm_daily.agents import research
from sage_vllm_daily.agents.research import PAPER_PROMPT, ResearchAgent
from sage_vllm_daily.config import BACKENDS, ModelConfig
from sage_vllm_daily.devtools.arxiv_audit import run_topic_audit
from sage_vllm_daily.eval.arxiv_relevance import TopicReference
from sage_vllm_daily.retrieval.contracts import ArxivSource, RetrievalRequest
from sage_vllm_daily.retrieval.pipeline import run_collection
from sage_vllm_daily.retrieval.storage import replay_collection
from sage_vllm_daily.schemas import EvidenceItem


def main():
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--cache-dir", type=Path, help="Reuse fresh, validated arXiv responses across evaluations"
    )
    parser.add_argument(
        "--collection", type=Path, help="Reuse a verified production collection archive"
    )
    parser.add_argument("--resume-from", type=Path)
    parser.add_argument("--max-papers", type=int, default=20)
    parser.add_argument("--backend", choices=tuple(BACKENDS))
    args = parser.parse_args()
    reference = TopicReference.model_validate_json(args.reference.read_text(encoding="utf-8"))
    config = ModelConfig.from_env(args.backend)
    agent = ResearchAgent(config)
    request = RetrievalRequest(
        window=reference.window,
        sources=[ArxivSource(queries=reference.queries, categories=reference.categories)],
    )

    def collect(path):
        archive = args.collection
        if archive is None and args.resume_from:
            location = json.loads(
                (args.resume_from / "collection-location.json").read_text(encoding="utf-8")
            )
            archive = Path(location["path"])
            if (
                hashlib.sha256((archive / "manifest.json").read_bytes()).hexdigest()
                != location["manifest_sha256"]
            ):
                raise ValueError("Resume collection manifest changed")
        if archive is None:
            archive = run_collection(
                request, path, cache_dir=args.cache_dir or args.output / "cache"
            )
        location = {
            "path": str(archive.resolve()),
            "manifest_sha256": hashlib.sha256((archive / "manifest.json").read_bytes()).hexdigest(),
        }
        bundle = replay_collection(archive)
        (args.output / "collection-location.json").write_text(
            json.dumps(location, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return bundle

    def analyze(event):
        evidence = EvidenceItem(
            item_id=event.arxiv_id + ":abstract",
            source_type="arxiv_abstract",
            locator=str(event.url),
            text=event.abstract,
            retrieved_at=event.observed_at,
            retrieved_round=0,
        )
        card = agent.analyze(event, [evidence], body_fallback=False)
        return {"relevant": card.analysis.relevant, "reason": card.analysis.relevance_reason}

    model_identity = {
        "provider": config.provider,
        "model": config.model,
        "base_url": config.base_url,
        "prompt_sha256": hashlib.sha256(PAPER_PROMPT.encode()).hexdigest(),
        "research_sha256": hashlib.sha256(Path(research.__file__).read_bytes()).hexdigest(),
        "schemas_sha256": hashlib.sha256(Path(schemas.__file__).read_bytes()).hexdigest(),
        "policy": "abstract-relevance/1",
    }
    try:
        report = run_topic_audit(
            reference,
            args.output,
            collect=collect,
            analyze=analyze,
            model_identity=model_identity,
            max_papers=args.max_papers,
            resume=args.resume_from,
        )
    finally:
        if agent.trace.records and args.output.is_dir():
            agent.trace.write_jsonl(args.output / "model.trace.jsonl")
    print(
        {
            key: report[key]
            for key in (
                "status",
                "collection_status",
                "candidate_count",
                "false_positives",
                "false_negatives",
                "unlabelled_candidates",
                "unconfirmed_analysis",
                "analysis_attempts",
                "reused_analyses",
            )
        }
    )
    return (
        0
        if report["status"] == "evaluated"
        and not (report["false_positives"] or report["false_negatives"])
        else 2
    )


if __name__ == "__main__":
    raise SystemExit(main())
