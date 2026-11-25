"""Use the real collection/normalization path; only HTTP and analysis are offline fakes."""

import argparse
import json

import httpx
import pytest
from pydantic import ValidationError
from test_arxiv_adapter import collect, entry, feed, request

from sage_vllm_daily.agents.research import _PaperExtraction
from sage_vllm_daily.devtools.arxiv_audit import run_topic_audit
from sage_vllm_daily.eval.arxiv_relevance import TopicReference, evaluate_topic, paper_candidates
from sage_vllm_daily.retrieval.arxiv_topics import INFERENCE_CATEGORIES, INFERENCE_QUERIES
from sage_vllm_daily.retrieval.cli import add_commands, collection_request


def test_inference_query_preset_uses_same_parameters_for_collect_and_run():
    from sage_vllm_daily.cli import collection_request_for_run

    parser = argparse.ArgumentParser()
    add_commands(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["collect", "--arxiv-inference", "--date", "2025-02-11"])
    source = collection_request(args).sources
    assert len(source) == 1
    assert source[0].queries == list(INFERENCE_QUERIES)
    assert source[0].categories == list(INFERENCE_CATEGORIES)

    args.collect = True
    assert collection_request_for_run(args).sources == source
    args.category = ["cs.AI"]
    assert collection_request_for_run(args).sources[0].categories == ["cs.AI"]
    args.query = ['ti:"custom"']
    with pytest.raises(ValueError, match="cannot be combined"):
        collection_request_for_run(args)
    with pytest.raises(ValueError, match="cannot be combined"):
        collection_request(args)


def test_excluded_paper_keeps_relevance_reason_and_drops_unneeded_numbers():
    payload = {
        "relevant": False,
        "relevance_reason": "这是通用回归求解器，论文未研究生成。",
        "category": "memory",
        "problem": "为什么需要 1000 个变量？",
        "mechanism": "单个更新步报告 999 倍加速。",
        "evidence_level": "end_to_end",
        "performance_summary": "提高 90%。",
        "limitations": [],
        "evidence_quotes": [],
    }
    excluded = _PaperExtraction.model_validate(payload)
    assert excluded.relevance_reason == payload["relevance_reason"]
    assert excluded.problem == excluded.mechanism == ""
    assert excluded.evidence_level == "none"
    assert excluded.performance_summary is None
    with pytest.raises(ValidationError, match="paper mechanism requires"):
        _PaperExtraction.model_validate({**payload, "relevant": True})


def reference(bundle, labels):
    return TopicReference(
        window=bundle.request.window,
        queries=bundle.request.sources[0].queries,
        categories=bundle.request.sources[0].categories,
        inclusion_rule="Directly studies LLM inference serving; exclude general object caches.",
        provenance=["Independent synthetic reference pool frozen before tested queries"],
        papers=[
            {
                "identifier": identifier,
                "title": identifier,
                "include": label,
                "reason": "Synthetic independent label",
                "provenance": ["manual fixture"],
            }
            for identifier, label in labels.items()
        ],
    )


def bundle_of(tmp_path, identifiers):
    return collect(
        tmp_path,
        lambda _: httpx.Response(
            200,
            content=feed(
                "".join(entry(i + "v1") for i in identifiers),
                len(identifiers),
                0,
                size=len(identifiers) or 1,
            ),
        ),
        page_size=100,
    )


def decisions(**values):
    return {key: {"status": "complete", "relevant": value} for key, value in values.items()}


def test_all_candidates_are_scored_and_missing_reference_is_separate(tmp_path):
    bundle = bundle_of(tmp_path, ["2610.00001", "2610.00002", "2610.00003"])
    labels = reference(
        bundle,
        {
            "2610.00001": True,
            "2610.00002": False,
            "2610.00003": None,
            "2610.00004": True,
            "2610.00005": False,
        },
    )
    report = evaluate_topic(
        labels, bundle, decisions(**{"2610.00001": False, "2610.00002": True, "2610.00003": True})
    )
    assert report["false_positives"] == ["2610.00002"]
    assert report["false_negatives"] == ["2610.00001", "2610.00004"]
    assert report["reference_discovery_recall"] == 0.5
    assert report["reference_inclusion_recall"] == 0
    assert report["candidate_precision"] is None
    assert report["unlabelled_candidates"] == ["2610.00003"]
    assert report["labelled_observed_confusion"] == dict(tp=0, fp=1, tn=0, fn=1)
    assert (
        next(r for r in report["rows"] if r["identifier"] == "2610.00005")["outcome"]
        == "excluded_by_query"
    )
    assert report["general_quality_certified"] is False


@pytest.mark.parametrize("mode", ["empty", "failed", "partial"])
def test_incomplete_discovery_does_not_manufacture_false_negatives(tmp_path, mode):
    def handle(req):
        if mode == "failed" or mode == "partial" and "two" in req.url.params["search_query"]:
            raise httpx.ReadTimeout("Synthetic failure")
        return httpx.Response(200, content=feed("", 0, 0))

    bundle = collect(tmp_path, handle, request(queries=('all:"one"', 'all:"two"')))
    report = evaluate_topic(reference(bundle, {"2610.00001": True}), bundle, {})
    if mode == "empty":
        assert report["false_negatives"] == ["2610.00001"]
        assert report["reference_discovery_recall"] == 0
    else:
        assert report["status"] == "needs_review"
        assert report["false_negatives"] == []
        assert report["reference_discovery_recall"] is None
        assert report["rows"][0]["outcome"] == "discovery_unconfirmed"


def test_failed_analysis_and_unknown_labels_do_not_count_as_rejections(tmp_path):
    bundle = bundle_of(tmp_path, ["2610.00001", "2610.00002"])
    report = evaluate_topic(
        reference(bundle, {"2610.00001": True}),
        bundle,
        {
            "2610.00001": {"status": "failed", "relevant": False},
            "2610.00002": {"status": "complete", "relevant": False},
        },
    )
    assert report["false_negatives"] == []
    assert report["unconfirmed_analysis"] == ["2610.00001"]
    assert report["unlabelled_candidates"] == ["2610.00002"]
    assert report["candidate_precision"] is report["reference_inclusion_recall"] is None


def test_duplicated_query_hits_are_analyzed_once_and_checkpoint_resumes_budget(tmp_path):
    bundle = collect(
        tmp_path / "raw",
        lambda _: httpx.Response(
            200, content=feed(entry("2610.00001v1") + entry("2610.00002v1"), 2, 0, 2)
        ),
        request(queries=('all:"KV cache"', 'all:"attention"')),
        page_size=100,
    )
    assert len(paper_candidates(bundle)) == 2
    labels = reference(bundle, {"2610.00001": True, "2610.00002": False})
    calls = []

    def analyze(event):
        calls.append(event.arxiv_id)
        return {"relevant": event.arxiv_id == "2610.00001", "reason": "Synthetic analysis"}

    first = run_topic_audit(
        labels,
        tmp_path / "first",
        collect=lambda _: bundle,
        analyze=analyze,
        model_identity={"model": "fake"},
        max_papers=1,
    )
    assert len(json.loads((tmp_path / "first" / "candidates.json").read_text("utf-8"))) == 2
    assert first["status"] == "needs_review"
    assert first["unconfirmed_analysis"] == ["2610.00002"]
    second = run_topic_audit(
        labels,
        tmp_path / "second",
        collect=lambda _: bundle,
        analyze=analyze,
        model_identity={"model": "fake"},
        max_papers=1,
        resume=tmp_path / "first",
    )
    assert calls == ["2610.00001", "2610.00002"]
    assert second["analysis_attempts"] == second["reused_analyses"] == 1
    assert second["candidate_precision"] == second["reference_inclusion_recall"] == 1


@pytest.mark.parametrize("changed", ["model", "source", "labels"])
def test_cached_decision_is_bound_to_inputs_but_not_expected_labels(tmp_path, changed):
    bundle = bundle_of(tmp_path / "raw", ["2610.00001"])
    labels = reference(bundle, {"2610.00001": True})

    def analyze(event):
        return {"relevant": True, "reason": "Synthetic analysis"}

    run_topic_audit(
        labels,
        tmp_path / "first",
        collect=lambda _: bundle,
        analyze=analyze,
        model_identity={"model": "old"},
    )
    model = {"model": "new" if changed == "model" else "old"}
    if changed == "source":
        bundle.records[0].content = "A changed observed abstract."
    elif changed == "labels":
        labels.papers[0].include = False
    report = run_topic_audit(
        labels,
        tmp_path / "second",
        collect=lambda _: bundle,
        analyze=analyze,
        model_identity=model,
        resume=tmp_path / "first",
    )
    assert report["reused_analyses"] == (1 if changed == "labels" else 0)
    if changed == "labels":
        assert report["false_positives"] == ["2610.00001"]


def test_reference_validation_and_scope_rejection_happen_before_model_calls(tmp_path):
    bundle = bundle_of(tmp_path / "raw", ["2610.00001"])
    labels = reference(bundle, {"2610.00001": True})
    duplicate = labels.model_dump()
    duplicate["papers"] *= 2
    with pytest.raises(ValueError, match="Duplicate reference"):
        TopicReference.model_validate(duplicate)
    labels.queries = ['all:"different scope"']
    with pytest.raises(ValueError, match="scope"):
        run_topic_audit(
            labels,
            tmp_path / "wrong",
            collect=lambda _: bundle,
            analyze=lambda e: pytest.fail("must not call model"),
            model_identity={"model": "fake"},
        )


def test_default_analysis_budget_preserves_twenty_one_candidates(tmp_path):
    identifiers = [f"2610.{index:05d}" for index in range(1, 22)]
    bundle = bundle_of(tmp_path / "raw", identifiers)
    labels = reference(
        bundle, {identifier: identifier == identifiers[0] for identifier in identifiers}
    )
    calls = []

    def analyze(event):
        calls.append(event.arxiv_id)
        return {"relevant": event.arxiv_id == identifiers[0]}

    report = run_topic_audit(
        labels,
        tmp_path / "audit",
        collect=lambda _: bundle,
        analyze=analyze,
        model_identity={"model": "fake"},
    )
    assert len(calls) == report["analysis_attempts"] == 20
    assert report["candidate_count"] == 21
    assert len(json.loads((tmp_path / "audit" / "candidates.json").read_text("utf-8"))) == 21
    assert report["unconfirmed_analysis"] == [identifiers[-1]]
    assert report["candidate_precision"] is None


def test_resumption_retries_only_failed_analysis_and_keeps_success(tmp_path):
    bundle = bundle_of(tmp_path / "raw", ["2610.00001", "2610.00002"])
    labels = reference(bundle, {"2610.00001": True, "2610.00002": False})
    calls = []

    def analyze(event):
        calls.append(event.arxiv_id)
        if len(calls) == 1:
            raise RuntimeError("Synthetic provider failure")
        return {"relevant": event.arxiv_id == "2610.00001"}

    first = run_topic_audit(
        labels,
        tmp_path / "first",
        collect=lambda _: bundle,
        analyze=analyze,
        model_identity={"model": "fake"},
    )
    assert first["unconfirmed_analysis"] == ["2610.00001"]
    second = run_topic_audit(
        labels,
        tmp_path / "second",
        collect=lambda _: bundle,
        analyze=analyze,
        model_identity={"model": "fake"},
        resume=tmp_path / "first",
    )
    assert second["reused_analyses"] == second["analysis_attempts"] == 1
    assert calls == ["2610.00001", "2610.00002", "2610.00001"]
    assert second["status"] == "evaluated"
