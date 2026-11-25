"""Reference-bound topic evaluation; unknown labels and failed calls never become negatives."""

from typing import Literal

from pydantic import Field, StrictBool, model_validator

from sage_vllm_daily.contracts.base import Contract, NonEmptyText
from sage_vllm_daily.retrieval.contracts import ArxivSource, Window
from sage_vllm_daily.retrieval.projection import project_events


class ReferencePaper(Contract):
    identifier: str = Field(pattern=r"^\d{4}\.\d{4,5}$")
    title: NonEmptyText
    include: StrictBool | None
    reason: NonEmptyText
    provenance: list[NonEmptyText] = Field(min_length=1)


class TopicReference(Contract):
    schema_version: Literal["arxiv-topic-reference/1"] = "arxiv-topic-reference/1"
    window: Window
    queries: list[NonEmptyText] = Field(min_length=1)
    categories: list[NonEmptyText]
    inclusion_rule: NonEmptyText
    provenance: list[NonEmptyText] = Field(min_length=1)
    label_status: Literal["development", "human_reviewed"] = "development"
    reviewed_by: NonEmptyText | None = None
    exhaustive: StrictBool = False
    papers: list[ReferencePaper] = Field(min_length=1)

    @model_validator(mode="after")
    def reference_integrity(self):
        if len({p.identifier for p in self.papers}) != len(self.papers):
            raise ValueError("Duplicate reference paper identity")
        if self.label_status == "human_reviewed" and not self.reviewed_by:
            raise ValueError("Human-reviewed labels require a named reviewer")
        if self.exhaustive and any(p.include is None for p in self.papers):
            raise ValueError("An exhaustive reference cannot contain unlabelled papers")
        return self


def validate_scope(reference, bundle):
    sources = bundle.request.sources
    if (
        len(sources) != 1
        or not isinstance(sources[0], ArxivSource)
        or bundle.request.window != reference.window
        or set(sources[0].queries) != set(reference.queries)
        or set(sources[0].categories) != set(reference.categories)
    ):
        raise ValueError("Collection does not match the frozen reference evaluation scope")


def paper_candidates(bundle):
    """Select one observed version per paper, independent of query duplication."""

    def rank(event):
        return int((event.version or "v0")[1:]), event.observed_at, event.event_id

    papers = {}
    for event in project_events(bundle).events:
        identifier = getattr(event, "arxiv_id", None)
        if identifier is None:
            continue
        previous = papers.get(identifier)
        if previous is None or rank(event) > rank(previous):
            papers[identifier] = event
    return dict(sorted(papers.items()))


def evaluate_topic(reference, bundle, observations):
    validate_scope(reference, bundle)
    candidates = paper_candidates(bundle)
    if set(observations) - candidates.keys():
        raise ValueError("Analysis contains papers outside the observed candidate set")
    labels = {p.identifier: p for p in reference.papers}
    rows, matrix = [], dict(tp=0, fp=0, tn=0, fn=0)
    for identifier in sorted(labels.keys() | candidates.keys()):
        label, event = labels.get(identifier), candidates.get(identifier)
        observation = observations.get(identifier, {})
        relevant = observation.get("relevant") if observation.get("status") == "complete" else None
        if relevant is not None and type(relevant) is not bool:
            raise ValueError("Successful relevance decisions must be booleans")
        expected = label.include if label is not None else None
        if event is None:
            outcome = (
                ("missed_by_query" if expected is True else "excluded_by_query")
                if bundle.status == "complete"
                else "discovery_unconfirmed"
            )
        elif relevant is None:
            outcome = "analysis_unconfirmed"
        elif expected is None:
            outcome = "unlabelled"
        else:
            outcome = {
                (True, True): "included_relevant",
                (True, False): "rejected_relevant",
                (False, True): "included_irrelevant",
                (False, False): "rejected_irrelevant",
            }[expected, relevant]
            matrix[
                {
                    (True, True): "tp",
                    (True, False): "fn",
                    (False, True): "fp",
                    (False, False): "tn",
                }[expected, relevant]
            ] += 1
        if expected is None and event is None and bundle.status == "complete":
            outcome = "unlabelled"
        rows.append(
            {
                "identifier": identifier,
                "title": event.title if event else label.title,
                "expected": expected,
                "label_reason": label.reason if label else None,
                "label_provenance": label.provenance if label else [],
                "found": event is not None,
                "version": event.version if event else None,
                "relevant": relevant,
                "analysis_status": observation.get("status", "not_run"),
                "error_type": observation.get("error_type"),
                "program_reason": observation.get("reason"),
                "outcome": outcome,
            }
        )
    positive_rows = [r for r in rows if r["expected"] is True]
    candidate_rows = [r for r in rows if r["found"]]
    analysis_complete = all(r["relevant"] is not None for r in candidate_rows)
    labelled = all(r["expected"] is not None for r in candidate_rows)
    complete = bundle.status == "complete" and analysis_complete

    def ratio(a, b):
        return a / b if b else None

    return {
        "status": "evaluated" if complete and labelled else "needs_review",
        "scope": "observed current-version abstracts; no historical cutoff certification",
        "collection_status": bundle.status,
        "label_status": reference.label_status,
        "reference_exhaustive": reference.exhaustive,
        "general_quality_certified": False,
        "candidate_count": len(candidates),
        "unlabelled_candidates": [r["identifier"] for r in candidate_rows if r["expected"] is None],
        "unconfirmed_analysis": [r["identifier"] for r in candidate_rows if r["relevant"] is None],
        "reference_positive_count": len(positive_rows),
        "reference_discovery_recall": ratio(
            sum(r["found"] for r in positive_rows), len(positive_rows)
        )
        if bundle.status == "complete"
        else None,
        "reference_inclusion_recall": ratio(
            sum(r["relevant"] is True for r in positive_rows), len(positive_rows)
        )
        if complete
        else None,
        "candidate_precision": ratio(matrix["tp"], matrix["tp"] + matrix["fp"])
        if complete and labelled
        else None,
        "labelled_observed_confusion": matrix,
        "false_positives": [r["identifier"] for r in rows if r["outcome"] == "included_irrelevant"],
        "false_negatives": [
            r["identifier"]
            for r in rows
            if r["outcome"] in {"missed_by_query", "rejected_relevant"}
        ],
        "unresolved_scopes": [{"scope": f.scope, "code": f.code} for f in bundle.failures],
        "rows": rows,
    }
