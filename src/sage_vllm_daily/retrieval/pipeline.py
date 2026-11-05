"""The collection prefix of the unified workflow, executable on real SAGE."""

import hashlib
from datetime import timedelta, timezone
from pathlib import Path
from uuid import uuid4

from sage.foundation import BatchFunction, MapFunction, SinkFunction
from sage.runtime import LocalEnvironment, StopSignal

from sage_vllm_daily.contracts.research import CollectionCheckpoint
from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
from sage_vllm_daily.retrieval.dispatch import collect_sources
from sage_vllm_daily.retrieval.github import make_github_adapter
from sage_vllm_daily.retrieval.storage import save_collection


def make_default_collector(
    *, cache_dir=None, cache_ttl_seconds=3600.0, offline=False, page_size=100, reuse_roots=()
):
    """Bind both source adapters to one shared ledger and blob store."""

    def collect(request, root):
        adapters = {
            "github": make_github_adapter(reuse_roots=reuse_roots),
            "arxiv": make_arxiv_adapter(
                cache_dir=cache_dir,
                cache_ttl_seconds=cache_ttl_seconds,
                offline=offline,
                page_size=page_size,
            ),
        }
        return collect_sources(request, root, adapters=adapters)

    return collect


class SourceRetrieval(BatchFunction):
    def __init__(self, request, staging: Path, collector=None, run_id=None):
        super().__init__()
        self.request, self.staging, self.collector = request, staging, collector
        self.done = False
        self.run_id = run_id

    def execute(self):
        if self.done:
            return StopSignal("retrieval-complete")
        self.done = True
        collector = self.collector or make_default_collector()
        bundle = collector(self.request, self.staging)
        return bundle.model_copy(update={"run_id": self.run_id}) if self.run_id else bundle


class PersistCollectionCheckpoint(MapFunction):
    def __init__(self, staging: Path, destination: Path):
        super().__init__()
        self.staging, self.destination = staging, destination

    def execute(self, bundle):
        path = save_collection(bundle, self.staging, self.destination)
        return CollectionCheckpoint(
            collection=bundle,
            artifact_directory=str(path),
            manifest_sha256=hashlib.sha256((path / "manifest.json").read_bytes()).hexdigest(),
        )


class CollectionReceipt(SinkFunction):
    def execute(self, checkpoint):
        # This sink ends collect-only mode. A future daily graph continues from the same checkpoint.
        path = Path(checkpoint.artifact_directory) / "manifest.json"
        if hashlib.sha256(path.read_bytes()).hexdigest() != checkpoint.manifest_sha256:
            raise RuntimeError("Collection checkpoint changed before receipt")


class RequireComplete(MapFunction):
    def execute(self, checkpoint):
        if checkpoint.collection.status != "complete":
            raise ValueError("Collection is incomplete; checkpoint saved, research blocked")
        return checkpoint


def run_collection(
    request,
    output_root: Path,
    *,
    collector=None,
    cache_dir=None,
    cache_ttl_seconds: float = 3600.0,
    offline: bool = False,
    page_size: int = 100,
) -> Path:
    """Run the three-node graph; `collector=None` binds the default adapters.

    An injected collector is used as-is: the CLI must not silently replace it,
    otherwise offline tests would exercise the live transport.
    """
    if collector is None:
        collector = make_default_collector(
            cache_dir=cache_dir,
            cache_ttl_seconds=cache_ttl_seconds,
            offline=offline,
            page_size=page_size,
        )
    job_id = uuid4().hex[:12]
    zone = timezone.utc if request.window.timezone == "UTC" else timezone(timedelta(hours=8))
    destination = (
        output_root.resolve()
        / request.window.start.astimezone(zone).date().isoformat()
        / f"collect-{job_id}"
    )
    staging = destination.with_name(destination.name + ".pending")
    staging.mkdir(parents=True, exist_ok=False)
    env = LocalEnvironment(f"sage-collection-{job_id}")
    (
        env.from_batch(SourceRetrieval, request, staging, collector, job_id)
        .map(PersistCollectionCheckpoint, staging, destination)
        .sink(CollectionReceipt)
    )
    try:
        env.submit(autostop=True)
    finally:
        env.close()
    if not (destination / "manifest.json").is_file():
        raise RuntimeError("SAGE finished without a durable collection checkpoint")
    return destination
