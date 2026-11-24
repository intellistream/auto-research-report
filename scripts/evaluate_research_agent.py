"""Replay public source evidence through the production SAGE research graph."""

import argparse
import json
import os
import subprocess
import time
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import Lock
from unittest.mock import patch

import httpx

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import query
from sage_vllm_daily.topics.pdf import render_pdf
from sage_vllm_daily.topics.reports import digest, html_report
from sage_vllm_daily.topics.research_agent import synthesize_research
from sage_vllm_daily.topics.verification import Deadline


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--source-report", type=Path)
    source.add_argument("--query")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--author-evidence", type=Path)
    parser.add_argument("--model", default="deepseek-v4-pro")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reader-only", action="store_true")
    args = parser.parse_args()
    if args.query and args.reader_only:
        parser.error("--reader-only requires --source-report")
    original = (
        json.loads(args.source_report.read_text(encoding="utf-8"))
        if args.source_report
        else {"query": args.query, "requestedDays": args.days, "papers": [], "pullRequests": []}
    )
    args.output.mkdir(parents=True, exist_ok=False)
    key = os.getenv("OPENCODE_GO_API_KEY", "")
    if not key:
        auth = json.loads(
            (Path.home() / ".local/share/opencode/auth.json").read_text(encoding="utf-8")
        )
        key = auth["opencode-go"]["key"]
    prs = deepcopy(original["pullRequests"])
    if args.author_evidence:
        for filename in args.author_evidence.glob("author-pr-*.json"):
            author = json.loads(filename.read_text(encoding="utf-8"))
            for pr in prs:
                if pr["url"] == author.get("html_url"):
                    pr["summary"] = query.pr_excerpt(
                        author["body"], lambda _: True, limit=query.QUERY_PR_EXCERPT_LIMIT
                    )

    def coverage(kind, count, repository=None):
        return {
            "source": kind,
            "status": "complete",
            "returned": count,
            "note": "冻结公开证据回放，未重新联网检索。",
            **({"repository": repository} if repository else {}),
            "queries": [],
        }

    def frozen_prs(_client, repository, *_args):
        selected = [pr for pr in prs if pr["repository"] == repository]
        return selected, coverage("GitHub", len(selected), repository)

    def no_network(_request):
        raise AssertionError("Frozen evidence replay attempted source retrieval")

    config = replace(
        ModelConfig.for_research("opencode-go"),
        model=args.model,
        max_tokens=6500,
        timeout_seconds=65,
    )
    with (
        LLMClient(config, api_key=key) as model,
        ExitStack() as patches,
    ):
        if args.source_report:
            # A frozen report is a source replay, not a fresh arXiv discovery
            # run. Existing paper cards/passages remain part of the input.
            patches.enter_context(patch.object(query, "_make_paper_session", return_value=None))
            patches.enter_context(
                patch.object(
                    query,
                    "_search_papers",
                    return_value=(original["papers"], coverage("arXiv", len(original["papers"]))),
                )
            )
            patches.enter_context(patch.object(query, "_search_prs", side_effect=frozen_prs))

        response_lock = Lock()
        response_count = 0

        def record_response(response):
            nonlocal response_count
            response.read()
            if response.status_code == 200:
                data = model.trace.clean(response.json())
                with response_lock:
                    response_count += 1
                    index = response_count
                (args.output / f"model-response-{index:03}.json").write_text(
                    json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
                )

        model._client.event_hooks["response"] = [record_response]
        captured = original.get("generation", {}).get("capturedAt")
        if args.reader_only:
            started = time.monotonic()
            selected = {
                row["sourceId"] for row in original["prProgress"] if row.get("status") == "reviewed"
            }
            sources = [*original["papers"], *(pr for pr in prs if pr["id"] in selected)]
            overview, receipt = synthesize_research(
                original["query"],
                original["coverage"],
                sources,
                model,
                Deadline(240),
                progress=lambda stage: print("STAGE", stage, flush=True),
            )
            result = {**deepcopy(original), **overview, "researchSynthesis": receipt}
            result["researchProcess"] = {
                "runtime": {"engine": "reader-only-tuning", "status": "completed"},
                "elapsedSeconds": round(time.monotonic() - started, 3),
                "modelCalls": [
                    {
                        "role": call["role"],
                        "status": call["status"],
                        "tokens": call["tokens"],
                        "elapsedSeconds": call["elapsed_seconds"],
                    }
                    for call in model.trace.records
                    if call.get("kind") == "llm"
                ],
                "supplementRounds": [],
            }
            result["generation"]["model"] = args.model
            result["version"] = digest(
                {key: value for key, value in result.items() if key != "version"}
            )
        else:
            github_token = os.getenv("GITHUB_TOKEN", "")
            if args.query and not github_token:
                auth = subprocess.run(
                    ["gh", "auth", "token", "--hostname", "github.com"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if auth.returncode == 0:
                    github_token = auth.stdout.strip()
            result = query.run_query(
                original["query"],
                days=original["requestedDays"],
                model=model,
                github_token=github_token if args.query else "",
                now=datetime.fromisoformat(captured) if captured else None,
                transport=httpx.MockTransport(no_network) if args.source_report else None,
                progress=lambda stage: print("STAGE", stage, flush=True),
            )
    (args.output / "report.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (args.output / "report.html").write_text(html_report(result), encoding="utf-8")
    render_pdf(result, args.output / "report.pdf")
    summary = {
        "kind": "live-query"
        if args.query
        else "reader-only-tuning"
        if args.reader_only
        else "frozen-public-evidence-replay",
        "model": args.model,
        "query": result["query"],
        "reviewStatus": result["review"]["status"],
        "researchSynthesis": result["researchSynthesis"],
        "runtime": result["researchProcess"]["runtime"],
        "prCoverage": result["prCoverage"],
        "paperCoverage": result.get("paperCoverage"),
        "paperReviewStatus": result.get("paperReview", {}).get("status"),
        "elapsedSeconds": result["researchProcess"]["elapsedSeconds"],
        "modelCalls": len(result["researchProcess"]["modelCalls"]),
        "tokens": sum(call["tokens"] for call in result["researchProcess"]["modelCalls"]),
    }
    (args.output / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    concise = {key: value for key, value in summary.items() if key != "researchSynthesis"}
    runtime = summary["runtime"]
    if concise.get("paperCoverage"):
        concise["paperCoverage"] = {
            key: summary["paperCoverage"][key]
            for key in ("status", "recent", "background", "selectedFullTextIds", "stopReason")
            if key in summary["paperCoverage"]
        }
    concise["runtime"] = {
        key: runtime[key]
        for key in ("engine", "status", "graphVersion", "nativeFeedback", "steps", "visits")
        if key in runtime
    }
    print(
        "RESULT",
        json.dumps(
            concise,
            ensure_ascii=False,
        ),
        flush=True,
    )
    print("SYNTHESIS", result["researchSynthesis"]["status"], flush=True)


if __name__ == "__main__":
    main()
