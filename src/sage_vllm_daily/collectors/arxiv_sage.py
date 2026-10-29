"""Minimal SAGE collector smoke pipeline, independent of research/report stages.

The shared cross-source `SourceRetrieval` belongs to Issue #2 and is not yet on
main. This provisional bridge exercises a real SAGE BatchFunction -> SinkFunction
with the same pure arXiv collector; it does not replace Issue #2 integration.
"""

from datetime import date
from pathlib import Path
from uuid import uuid4

from sage.foundation import BatchFunction, SinkFunction
from sage.runtime import LocalEnvironment, StopSignal

from sage_vllm_daily.collectors.arxiv_collect import collect_arxiv
from sage_vllm_daily.collectors.arxiv_replay import replay_arxiv_collection


class ArxivCollectionSource(BatchFunction):
    def __init__(self, day, keywords, categories, output, budgets):
        super().__init__()
        self.day = day
        self.keywords = keywords
        self.categories = categories
        self.output = output
        self.budgets = budgets
        self.done = False

    def execute(self):
        if self.done:
            return StopSignal("arxiv-collection-complete")
        self.done = True
        manifest = collect_arxiv(
            self.day, self.keywords, self.categories, self.output, **self.budgets
        )
        return {"path": str(self.output), "status": manifest["status"]}


class VerifyCollectionSink(SinkFunction):
    def execute(self, result):
        verified = replay_arxiv_collection(Path(result["path"]))
        expected = "verified" if result["status"] == "complete" else f"verified_{result['status']}"
        if verified["status"] != expected:
            raise ValueError("SAGE collection receipt status mismatch")


def run_sage_arxiv(
    day: date,
    keywords: tuple[str, ...],
    categories: tuple[str, ...],
    output_root: Path,
    **budgets,
) -> tuple[Path, dict]:
    """Run real SAGE and return a durable archive path plus replay receipt."""
    run_id = uuid4().hex[:12]
    path = Path(output_root).resolve() / day.isoformat() / f"arxiv-{run_id}"
    env = LocalEnvironment(f"arxiv-collect-{run_id}")
    (
        env.from_batch(ArxivCollectionSource, day, keywords, categories, path, budgets).sink(
            VerifyCollectionSink
        )
    )
    try:
        env.submit(autostop=True)
    finally:
        env.close()
    return path, replay_arxiv_collection(path)
