"""Execute one bounded research workflow in the real SAGE local runtime.

The graph owns request dispatch and completion. Evidence collection, review,
and revision keep their existing shared deadline inside the research loop.
"""

from importlib.metadata import version
from time import monotonic
from uuid import uuid4

from sage.foundation import BatchFunction, MapFunction, SinkFunction
from sage.runtime import LocalEnvironment, StopSignal


class QueryTermsSource(BatchFunction):
    def __init__(self, terms, executed):
        super().__init__()
        self.terms = list(terms)
        self.executed = executed
        self.emitted = False

    def execute(self):
        if self.emitted:
            return StopSignal("Research request dispatched")
        self.emitted = True
        self.executed.append(type(self).__name__)
        return self.terms


class CollectEvidence(MapFunction):
    def __init__(self, workflow, executed):
        super().__init__()
        self.workflow = workflow
        self.executed = executed

    def execute(self, terms):
        self.executed.append(type(self).__name__)
        return self.workflow.collect(terms)


class InvestigateEvidence(MapFunction):
    def __init__(self, workflow, executed):
        super().__init__()
        self.workflow = workflow
        self.executed = executed

    def execute(self, terms):
        self.executed.append(type(self).__name__)
        # SAGE uses None to signal an empty stream in some execution paths.
        # Wrap it so an evidence-only result is still a completed request.
        return {"result": self.workflow.run_collected(terms)}


class SynthesizeResearch(MapFunction):
    def __init__(self, synthesis, executed):
        super().__init__()
        self.synthesis = synthesis
        self.executed = executed

    def execute(self, value):
        self.executed.append(type(self).__name__)
        return {"result": self.synthesis(value["result"])}


class CaptureResearch(SinkFunction):
    def __init__(self, results, executed):
        super().__init__()
        self.results = results
        self.executed = executed

    def execute(self, value):
        self.executed.append(type(self).__name__)
        self.results.append(value["result"])


def run_research_graph(workflow, terms, *, synthesis=None):
    """Return ``(result, runtime_receipt)``; propagate failures without fallback."""
    results, executed = [], []
    started = monotonic()
    env = LocalEnvironment(f"topic-research-{uuid4().hex[:12]}")

    def receipt(status):
        return {
            "engine": "sage-local",
            "version": version("isage"),
            "status": status,
            "nodes": list(executed),
            "elapsedSeconds": round(monotonic() - started, 3),
        }

    try:
        graph = (
            env.from_batch(QueryTermsSource, terms, executed)
            .map(CollectEvidence, workflow, executed)
            .map(InvestigateEvidence, workflow, executed)
        )
        if synthesis is not None:
            graph = graph.map(SynthesizeResearch, synthesis, executed)
        graph.sink(CaptureResearch, results, executed)
        env.submit(autostop=True)
        if len(results) != 1:
            raise RuntimeError("SAGE research graph did not complete exactly one request")
        return results[0], receipt("completed")
    except Exception as error:
        error.sage_runtime_receipt = receipt("failed")
        raise
    finally:
        env.close()
