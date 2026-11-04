"""Manual targeted GitHub -> SearchEvents -> AnalyzeEvents -> live review pilot.

Not discovery coverage or a full daily report. Real HTTP bodies and intermediate
handoffs stay in the supplied local directory. CI must never invoke this script.
"""

import argparse
import hashlib
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def capture(args):
    import httpx

    from sage_vllm_daily.github_urls import base_repository_id
    from sage_vllm_daily.retrieval.contracts import (
        Budget,
        CollectionBundle,
        GitHubSource,
        RetrievalRequest,
        Window,
    )
    from sage_vllm_daily.retrieval.github_normalize import normalize_pr
    from sage_vllm_daily.retrieval.http import ArchivedHTTP, next_link

    if (args.output / "collection.json").exists():
        raise ValueError("Capture already exists")
    request = RetrievalRequest(
        window=Window.for_day(args.day),
        sources=[
            GitHubSource(
                repositories=[args.repo],
                archive_pull_files=True,
            )
        ],
        budget=Budget(max_requests=50, max_elapsed_seconds=180),
    )
    started = datetime.now(timezone.utc)
    records, materials, events = [], [], []
    with httpx.Client(trust_env=False, follow_redirects=False) as client:
        archive = ArchivedHTTP(request, args.output, client=client)
        for number in args.prs:
            pull = f"/repos/{args.repo}/pulls/{number}"
            issue = f"/repos/{args.repo}/issues/{number}"
            payload, detail = archive.get(pull)
            paths = {pull: [detail]}
            for endpoint in (
                pull + "/comments",
                issue + "/comments",
                pull + "/reviews",
                pull + "/commits",
                issue + "/timeline",
                pull + "/files",
            ):
                target, params = endpoint, {"per_page": 100}
                pages = []
                while target:
                    _, raw = archive.get(target, params)
                    pages.append(raw)
                    target, params = (
                        next_link(
                            raw,
                            endpoint,
                            repository_id=base_repository_id(payload, args.repo),
                        ),
                        None,
                    )
                    if target and len(pages) >= 3:
                        raise ValueError("Pilot pagination bound reached; capture incomplete")
                paths[endpoint] = pages
            record, mats, evs = normalize_pr(
                request.window, args.output, args.repo, number, detail, paths
            )
            records.append(record)
            materials.extend(mats)
            events.extend(evs)
    bundle = CollectionBundle(
        run_id="targeted-live-handoff",
        request=request,
        started_at=started,
        finished_at=datetime.now(timezone.utc),
        status="complete",
        records=records,
        materials=materials,
        events=events,
        raw_responses=archive.responses,
        authentication_mode=archive.authentication_mode,
        coverage_limitations=[
            "Only the explicitly selected PRs and endpoints were fetched; no exhaustive discovery claim."
        ],
    )
    write(args.output / "collection.json", bundle.model_dump(mode="json"))
    print(
        json.dumps(
            {"captured_prs": args.prs, "events": len(events), "requests": len(archive.responses)}
        ),
        flush=True,
    )


def run(args):
    from sage_vllm_daily.agents import LLMClient
    from sage_vllm_daily.agents.research import ResearchAgent
    from sage_vllm_daily.agents.search import SearchAgent
    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.contracts.stages import PreparedInput
    from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents, InitialAnalysisFailed
    from sage_vllm_daily.operators.search.events import SearchEvents
    from sage_vllm_daily.retrieval.contracts import CollectionBundle
    from sage_vllm_daily.review.llm_reviewer import LLMReviewer
    from sage_vllm_daily.review.loop import CompositeReviewer, run_review_loop
    from sage_vllm_daily.schemas import LoopGuardConfig

    if (args.output / "manifest.json").exists():
        raise ValueError("Experiment output already exists")
    raw = args.collection.read_bytes()
    bundle = CollectionBundle.model_validate_json(raw)
    # Check actual archived bytes, not only the in-memory contract.
    for response in bundle.raw_responses:
        if response.body_sha256:
            blob = args.collection.parent / "raw/sha256" / (response.body_sha256 + ".json")
            if hashlib.sha256(blob.read_bytes()).hexdigest() != response.body_sha256:
                raise ValueError("Archived response hash mismatch")
    cutoff = (
        bundle.started_at
        if args.intraday
        else bundle.request.window.end_exclusive - timedelta(microseconds=1)
    )
    options = {"as_of": cutoff} if args.intraday else {}
    batch = (
        json.loads(args.prepared.read_text("utf-8"))
        if args.prepared
        else SearchEvents(
            bundle, args.day, max_events=100, max_chars_per_event=args.initial_chars, **options
        ).execute()
    )
    prepared = PreparedInput.from_batch(batch)
    write(args.output / "prepared.json", prepared.model_dump(mode="json"))
    # One event per PR keeps repeated comments from masquerading as independent cases.
    selected = {}
    for event in prepared.events:
        if event.pr_number in args.prs:
            selected.setdefault(event.pr_number, event)
    guard = LoopGuardConfig(
        max_rounds=3, max_tokens_per_card=80000, max_tool_calls_per_card=8, max_seconds_per_card=180
    )
    config = ModelConfig.from_env("a100")
    write(
        args.output / "manifest.json",
        {
            "collection_sha256": hashlib.sha256(raw).hexdigest(),
            "selected_events": [e.event_id for e in selected.values()],
            "available_events": len(prepared.events),
            "initial_chars": args.initial_chars,
            "as_of": cutoff.isoformat(),
            "intraday": args.intraday,
            "guard": guard.model_dump(),
            "model": config.model,
            "source_fingerprints": {
                str(p.relative_to(args.source)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted((args.source / "src").rglob("*"))
                if p.suffix in {".py", ".md"}
            },
            "scope": "targeted current-observation integration pilot; not a full daily report",
        },
    )
    for number, event in selected.items():
        one = prepared.model_copy(
            update={
                "events": [event],
                "evidence": [a for a in prepared.evidence if a.event_id == event.event_id],
                "evidence_gaps": [
                    a for a in prepared.evidence_gaps if a.event_id == event.event_id
                ],
                "omitted": [a for a in prepared.omitted if a.event_id == event.event_id],
            }
        )
        record = {"pr": number, "error": None, "review_log": []}
        initial = None
        one_batch = one.apply_to({})

        class ObservedResearch(ResearchAgent):
            def _run(self, *positional, **kw):
                result = super()._run(*positional, **kw)
                record.setdefault("initial_candidates", []).append(result.model_dump(mode="json"))
                return result

        try:
            analyzed = AnalyzeEvents(None, config, guard, agent_factory=ObservedResearch).execute(
                one_batch
            )
            initial = analyzed["cards"][0]
            record["initial_card"] = initial.model_dump(mode="json")
            budget, trace = analyzed["budgets"][event.event_id], analyzed["trace"]
            with (
                budget.processing(),
                LLMClient(config, trace=trace) as client,
                SearchAgent(
                    config,
                    budget=budget,
                    trace=trace,
                    as_of=cutoff,
                ) as search,
            ):
                reviewer = LLMReviewer(client)

                def review(card, round):
                    budget.round = round
                    return reviewer.review(card, budget=budget)

                final = run_review_loop(
                    initial,
                    CompositeReviewer(SimpleNamespace(review=review)),
                    search,
                    ResearchAgent(config, budget=budget, trace=trace),
                    guard,
                    budget,
                    review_log=record["review_log"],
                )
                record["final_card"] = final.model_dump(mode="json")
            record.update(usage=budget.used, trace=trace.records)
        except InitialAnalysisFailed as exc:
            record["error"] = "InitialAnalysisFailed"
            record["checkpoint"] = exc.checkpoint.model_dump(mode="json")
        except Exception as exc:
            record["error"] = type(exc).__name__
        if "trace" in one_batch:
            record["trace"] = one_batch["trace"].records
            if event.event_id in one_batch.get("budgets", {}):
                record["usage"] = one_batch["budgets"][event.event_id].used
            record = one_batch["trace"].clean(record)
        write(args.output / f"result-{number}.json", record)
        print(
            json.dumps(
                {
                    "pr": number,
                    "error": record["error"],
                    "status": record.get("final_card", {}).get("final_status"),
                    "tokens": record.get("usage", {}).get("tokens"),
                }
            ),
            flush=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("capture", "run"))
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--prs", nargs="+", type=int, default=[61025, 63440, 64522])
    parser.add_argument(
        "--repo",
        choices=("vllm-project/vllm", "vllm-project/vllm-ascend"),
        default="vllm-project/vllm",
    )
    parser.add_argument("--collection", type=Path)
    parser.add_argument("--prepared", type=Path)
    parser.add_argument("--initial-chars", type=int, default=8000)
    parser.add_argument("--intraday", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.source / "src"))
    (capture if args.phase == "capture" else run)(args)
