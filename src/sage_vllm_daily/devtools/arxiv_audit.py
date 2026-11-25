"""Bounded, resumable all-candidate audit using the production collection and analysis paths."""

import hashlib
import json
from pathlib import Path

from sage_vllm_daily.eval.arxiv_relevance import evaluate_topic, paper_candidates, validate_scope


def _write(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _identity(event, model_identity):
    raw = json.dumps(
        {"event": event.model_dump(mode="json"), "model": model_identity},
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def run_topic_audit(
    reference, output, *, collect, analyze, model_identity, max_papers=20, resume=None
):
    if type(max_papers) is not int or max_papers < 1:
        raise ValueError("Analysis budget must be a positive integer")
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    _write(
        output / "plan.json",
        {
            "reference": reference.model_dump(mode="json"),
            "model": model_identity,
            "max_papers": max_papers,
        },
    )
    bundle = collect(output / "collection")
    validate_scope(reference, bundle)
    candidates = paper_candidates(bundle)
    _write(
        output / "candidates.json", [event.model_dump(mode="json") for event in candidates.values()]
    )
    saved = {}
    if resume is not None:
        saved = json.loads((Path(resume) / "analysis.json").read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            raise ValueError("Invalid analysis checkpoint")
    observations, calls, reused = {}, 0, 0
    # Write a complete pending roster first: interruption never hides later candidates.
    for identifier, event in candidates.items():
        fingerprint = _identity(event, model_identity)
        previous = saved.get(identifier)
        if (
            isinstance(previous, dict)
            and previous.get("input_sha256") == fingerprint
            and previous.get("status") == "complete"
            and type(previous.get("relevant")) is bool
        ):
            observations[identifier] = previous
            reused += 1
        else:
            observations[identifier] = {"status": "not_run", "input_sha256": fingerprint}
    _write(output / "analysis.json", observations)

    def checkpoint():
        _write(output / "analysis.json", observations)
        report = evaluate_topic(reference, bundle, observations)
        report.update(analysis_attempts=calls, reused_analyses=reused)
        _write(output / "results.json", report)
        return report

    checkpoint()
    for identifier, event in candidates.items():
        row = observations[identifier]
        if row["status"] == "complete":
            continue
        if calls >= max_papers:
            row["status"] = "budget_exhausted"
            continue
        if event.version is None:
            row["status"] = "unversioned"
            continue
        calls += 1
        try:
            result = analyze(event)
            if type(result.get("relevant")) is not bool:
                raise ValueError("Analysis did not produce a boolean relevance decision")
            row.update(status="complete", relevant=result["relevant"], reason=result.get("reason"))
        except Exception as error:
            row.update(status="failed", error_type=type(error).__name__)
        checkpoint()
    return checkpoint()
