"""Evaluate three screening policies on one frozen candidate set.

Arms
----
``a``  **main's policy.** Its prompt is read out of git (``origin/main``) and extracted with
       ``ast``, so the arm cannot drift from the baseline it claims to reproduce: if main's
       prompt changes, this script uses the new one. Input is the old 1800-character prefix
       and the gate is main's, which accepted any coverage-complete answer without evidence.
``b``  The current first pass only: selected segments, evidence required for an exclusion,
       no verification.
``c``  The current first pass plus bounded verification against the detail body and the
       complete changed-file listing.

All three read the same archived search day, run on the same commit, and collect the same
kind of material, so a difference between them is attributable to the policy. Every number
in the output comes from the run's own archive: HTTP from ``raw/index.jsonl``, model cost
from the screening checkpoints, records from the collection bundle. Nothing is estimated.

Usage::

    export LONGCAT_API_KEY=...
    python scripts/evaluate_screening_abc.py --arms a,b,c --out reports/issue49/abc-<sha>
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import subprocess
import sys
import time
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import archived_day  # noqa: E402
import run_screening_longcat as runner  # noqa: E402

from sage_vllm_daily.agents.harness import Budget, LLMClient, RoleConfig  # noqa: E402
from sage_vllm_daily.config import ModelConfig  # noqa: E402
from sage_vllm_daily.operators.search import planning  # noqa: E402
from sage_vllm_daily.retrieval.candidate_ledger import build as build_ledger  # noqa: E402
from sage_vllm_daily.retrieval.contracts import (  # noqa: E402
    Budget as RetrievalBudget,
)
from sage_vllm_daily.retrieval.contracts import (  # noqa: E402
    GitHubSource,
    RetrievalRequest,
    Window,
)
from sage_vllm_daily.retrieval.github import collect_github  # noqa: E402

DAY = date(2026, 11, 3)

#: Pull requests the human-written 2026-11-03 digest cites *and* that merged inside the day.
#: This is a spot check, not a gold set: the digest is an editorial selection, not an
#: exhaustive labelling, and Issue #49 says it must not be treated as one.
DIGEST_CITED = {
    "vllm-project/vllm": {58868, 60339, 61435, 63672, 64417, 64442, 64686, 65050, 65175},
    "vllm-project/vllm-ascend": {17366, 19361, 19512, 19926, 20783},
}


def main_prompt(ref="origin/main"):
    """main's screening prompt, taken from its own source rather than retyped."""
    # `text=True` alone decodes with the console's code page, which is cp936 on a Chinese
    # Windows install: git hands us UTF-8, the reader thread dies on the first Chinese
    # character, and stdout arrives as None. The prompt is Chinese, so this is not an edge.
    result = subprocess.run(
        ["git", "show", f"{ref}:src/sage_vllm_daily/operators/search/planning.py"],
        capture_output=True,
        check=True,
        cwd=ROOT,
    )
    source = result.stdout.decode("utf-8", "replace")
    if not source.strip():
        raise SystemExit(f"{ref} has no planning.py; the baseline cannot be reproduced")
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == "SCREEN_PROMPT":
            return ast.literal_eval(node.value)
    raise SystemExit(f"{ref} has no SCREEN_PROMPT; the baseline cannot be reproduced")


class MainPolicyScreen:
    """main's screen: its prompt, its permissive gate, its 1800-character input.

    It is a callable rather than a ``ModelScreen`` because the only honest way to reproduce
    an older policy is to reproduce all three of those things, and the current model screen
    owns a different prompt and a stricter gate.
    """

    def __init__(self, config, prompt, directory=None):
        self.config, self.prompt, self.directory = config, prompt, directory
        # The custom path writes no screening checkpoint, so the arm's cost has to be read
        # off the client trace as it happens. Reporting zero here would make the baseline
        # look free, which is the one number a comparison cannot get away with.
        self.usage = {
            "calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "estimated": False,
            "failed": 0,
        }

    def _record(self, client):
        records = client.trace.records
        self.usage["calls"] += len(records)
        self.usage["prompt_tokens"] += sum(int(r.get("prompt_tokens") or 0) for r in records)
        self.usage["completion_tokens"] += sum(
            int(r.get("completion_tokens") or 0) for r in records
        )
        self.usage["estimated"] = self.usage["estimated"] or any(
            r.get("usage_estimated") for r in records
        )
        if self.directory is not None:
            # The trace lives in memory only. Writing it beside the plan is what lets an
            # interrupted comparison still report this arm's cost instead of zero.
            Path(self.directory).mkdir(parents=True, exist_ok=True)
            (Path(self.directory) / "screen-usage.json").write_text(
                json.dumps(self.usage, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    def __call__(self, rows):
        wire, schema, mapping = planning.screening_wire(rows)
        budget = Budget("daily-performance-screen", max_tokens=30000, max_seconds=120)
        client = LLMClient(
            replace(self.config, max_tokens=4000, timeout_seconds=90),
            roles={"research": RoleConfig(temperature=0, json_object=True)},
        )
        result, error = None, None
        with client:
            try:
                result = planning.AgentHarness(client, max_retries=0).run_structured(
                    "research", self.prompt, json.dumps(wire, ensure_ascii=False), schema, budget
                )
            except (planning.HarnessError, ValueError) as caught:
                error = caught
        self._record(client)
        if error is not None:
            # A failed call is a failure, never a judgment: the candidates are kept and the
            # arm reports the reason rather than silently excluding them. The answer is
            # returned in the shape the caller re-validates, not in the internal one.
            self.usage["failed"] += 1
            if len(rows) > 5:
                # One bounded split, as ModelScreen does: a provider error on a twenty-row
                # batch must not cost the baseline twenty judgments.
                return [v for i in range(0, len(rows), 5) for v in self(rows[i : i + 5])]
            return [
                {
                    "record_id": row["record_id"],
                    "verdict": "uncertain",
                    "reason": row["reason"],
                    "gap": row["gap"],
                }
                for row in planning._failed(rows, type(error).__name__)
            ]
        return [
            {
                "record_id": mapping[answer.record_id],
                "verdict": answer.verdict,
                "reason": answer.reason,
            }
            for answer in result.verdicts
        ]


def base_request():
    return RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=list(archived_day.CASES), discovery_scope="merged")],
        budget=RetrievalBudget(max_requests=4000, max_pages=2000, max_records=2000),
    )


def run_arm(arm, *, out, config, payloads, collect, review_requests):
    directory = out / f"arm-{arm}"
    request = base_request()
    main_prompt_text = main_prompt() if arm == "a" else None
    started = time.monotonic()
    with httpx.Client(
        transport=archived_day.ArchivedSearch(archived_day.days_from_payloads(payloads)), timeout=60
    ) as client:
        if arm == "a":
            screen = MainPolicyScreen(config, main_prompt_text, directory / "plan")
            request, plan = planning.prepare_daily_collection(
                request,
                directory / "plan",
                config=config,
                client=client,
                screen=screen,
                input_policy="prefix1800",
                review_limit=0,
            )
        else:
            request, plan = planning.prepare_daily_collection(
                request,
                directory / "plan",
                config=config,
                client=client,
                review_limit=0 if arm == "b" else None,
                review_requests=review_requests,
            )
    screen_seconds = time.monotonic() - started

    bundle = None
    network = {"total": 0, "by_endpoint": {}}
    ledger = None
    if collect:
        with httpx.Client(
            transport=archived_day.ArchivedSearch(archived_day.days_from_payloads(payloads)),
            timeout=60,
        ) as client:
            bundle = collect_github(
                request,
                directory / "collect",
                client=client,
                sleep=lambda _: None,
                reuse_roots=[directory / "plan"],
            )
        fresh = [raw for raw in bundle.raw_responses if raw.origin == "network"]
        network = {
            "total": len(fresh),
            "by_endpoint": dict(runner.Counter(runner.endpoint(raw.url) for raw in fresh)),
        }
        ledger = build_ledger(bundle, directory / "collect")

    if arm == "a":
        cost = {
            "calls": screen.usage["calls"],
            "prompt_tokens": screen.usage["prompt_tokens"],
            "completion_tokens": screen.usage["completion_tokens"],
            "estimated": screen.usage["estimated"],
        }
        per_stage = {"initial": dict(cost), "verify": dict.fromkeys(cost, 0)}
        failed = screen.usage["failed"]
    else:
        cost, per_stage, failed = runner.screen_cost(directory / "plan")
    plan_raws = runner.archived_raws(directory / "plan")
    rows = runner.build_rows(plan, directory / "plan")
    review = plan["screening"].get("review") or {}
    excluded = [row for row in rows if row["decision"] == "excluded"]
    cited = DIGEST_CITED
    dropped = [row for row in excluded if int(row["number"]) in cited.get(row["repo"], set())]
    return {
        "arm": arm,
        "candidates": len(plan["inventory"]),
        "verdicts": {
            name: sum(1 for v in plan["verdicts"] if v["verdict"] == name)
            for name in ("relevant", "irrelevant", "uncertain")
        },
        "outcomes": {
            name: sum(1 for v in plan["verdicts"] if v["outcome"] == name)
            for name in ("judged", "likely", "failed")
        },
        "excluded": len(excluded),
        "retained": len(plan["selected_records"]),
        # A custom screen reports its own failure through the gap, so the outcome column
        # alone would show arm A as if every call had succeeded.
        "failed_calls": sum(
            1 for v in plan["verdicts"] if (v.get("gap") or "").startswith("screening_failed:")
        ),
        "review": {
            key: review.get(key)
            for key in (
                "considered",
                "documents",
                "requests",
                "cache_hits",
                "logical_operations",
                "exhausted",
            )
        }
        if review
        else None,
        "plan_http": dict(runner.Counter(runner.endpoint(raw.url) for raw in plan_raws)),
        "collect_http": network,
        "records": 0 if bundle is None else len(bundle.records),
        "ledger": None
        if ledger is None
        else {
            "date_states": dict(ledger.date_states),
            "dispositions": dict(ledger.dispositions),
            "discovery_complete": ledger.discovery_complete,
        },
        "llm": {
            "calls": cost["calls"],
            "calls_initial": per_stage["initial"]["calls"],
            "calls_verify": per_stage["verify"]["calls"],
            "prompt_tokens": cost["prompt_tokens"],
            "completion_tokens": cost["completion_tokens"],
            "estimated": cost["estimated"],
            "failed_checkpoints": failed,
        },
        "digest_excluded": [row["number"] for row in dropped],
        "screen_seconds": round(screen_seconds, 1),
        "exclusions": [
            {
                "number": row["number"],
                "repo": row["repo"],
                "title": row["title"],
                "reason": row["reason"],
                "quote": row["quote"],
                "files": row["scope"],
            }
            for row in excluded
        ],
        "prompt_sha256": hashlib.sha256(
            (main_prompt_text if arm == "a" else planning.SCREEN_PROMPT).encode()
        ).hexdigest(),
    }


def render(arms, out):
    lines = ["# Screening policy comparison — 2026-11-03", ""]
    lines.append(f"generated: {datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    lines.append("")
    lines.append(
        "| arm | candidates | relevant | irrelevant | uncertain | likely | failed "
        "| excluded | retained | review req | cache | collect req | records "
        "| LLM calls | prompt tok | completion tok | seconds |"
    )
    lines.append(
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"
    )
    for row in arms:
        review = row["review"] or {}
        lines.append(
            f"| {row['arm']} | {row['candidates']} | {row['verdicts']['relevant']} | "
            f"{row['verdicts']['irrelevant']} | {row['verdicts']['uncertain']} | "
            f"{row['outcomes'].get('likely', 0)} | {row['failed_calls']} | "
            f"{row['excluded']} | {row['retained']} | {review.get('requests', 0)} | "
            f"{review.get('cache_hits', 0)} | {row['collect_http']['total']} | {row['records']} | "
            f"{row['llm']['calls']} | {row['llm']['prompt_tokens']} | "
            f"{row['llm']['completion_tokens']} | {row['screen_seconds']} |"
        )
    lines.append("")
    lines.append(
        "`likely` is a reading that was verified; `uncertain` counts failed and judged-uncertain."
    )
    lines.append("")
    for row in arms:
        if row["ledger"]:
            lines.append(f"**arm {row['arm']}** date states: {row['ledger']['date_states']}")
            lines.append("")
            lines.append(f"**arm {row['arm']}** dispositions: {row['ledger']['dispositions']}")
            lines.append("")
        if row["digest_excluded"]:
            lines.append(
                f"**arm {row['arm']}** excludes digest-cited pull requests: {row['digest_excluded']}"
            )
        else:
            lines.append(f"**arm {row['arm']}** keeps every digest-cited candidate")
        lines.append("")
        if row["exclusions"]:
            lines.append(
                f"<details><summary>arm {row['arm']}: {len(row['exclusions'])} exclusions</summary>"
            )
            lines.append("")
            for item in row["exclusions"]:
                lines.append(
                    f"- {item['repo'].split('/')[-1]}#{item['number']} {item['title'][:70]}"
                )
                lines.append(f"  - {item['reason']}")
                lines.append(f"  - files: {', '.join(item['files'][:8]) or '—'}")
            lines.append("</details>")
            lines.append("")
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arms", default="a,b,c")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--review-requests", type=int, default=400)
    parser.add_argument("--no-collect", action="store_true")
    parser.add_argument("--fresh", action="store_true")
    args = parser.parse_args(argv)

    arms = [name.strip() for name in args.arms.split(",") if name.strip()]
    unknown = set(arms) - {"a", "b", "c"}
    if unknown:
        raise SystemExit(f"unknown arms: {sorted(unknown)}")
    args.out.mkdir(parents=True, exist_ok=True)
    if args.fresh:
        import shutil

        for name in arms:
            shutil.rmtree(args.out / f"arm-{name}", ignore_errors=True)

    token = archived_day.github_token()
    if token:
        import os

        os.environ.setdefault("GITHUB_TOKEN", token)
    else:
        print("warning: no GitHub token; live requests are limited to 60/hour", flush=True)

    payloads = archived_day.load_payloads()
    config = ModelConfig.for_report()
    (args.out / "run.json").write_text(
        json.dumps(
            {
                "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "code": runner.code_state(),
                "model": config.model,
                "base_url": config.base_url,
                "arms": arms,
                "collect": not args.no_collect,
                "review_requests": args.review_requests,
                "main_prompt_sha256": hashlib.sha256(main_prompt().encode()).hexdigest(),
                "prompt_sha256": hashlib.sha256(planning.SCREEN_PROMPT.encode()).hexdigest(),
                "inputs": {
                    repository: {
                        "fixture": name,
                        "sha256": hashlib.sha256(
                            (archived_day.FIXTURES / name).read_bytes()
                        ).hexdigest(),
                    }
                    for repository, name in archived_day.CASES.items()
                },
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # Arms already measured are read back, so a comparison can be run one arm at a time and
    # an interrupted run keeps what it finished. A truncated file is replaced rather than
    # trusted: it cannot be half a measurement.
    results = {}
    evaluation = args.out / "evaluation.json"
    if evaluation.exists():
        try:
            results = {row["arm"]: row for row in json.loads(evaluation.read_text("utf-8"))}
        except (ValueError, KeyError, TypeError):
            print("warning: unreadable evaluation.json, starting a new file", flush=True)
            results = {}

    for arm in arms:
        print(f"\n=== arm {arm} ===", flush=True)
        results[arm] = run_arm(
            arm,
            out=args.out,
            config=config,
            payloads=payloads,
            collect=not args.no_collect,
            review_requests=args.review_requests,
        )
        ordered = [results[key] for key in ("a", "b", "c") if key in results]
        evaluation.write_text(json.dumps(ordered, ensure_ascii=False, indent=2), encoding="utf-8")
        render(ordered, args.out)
        print(
            json.dumps(
                {k: v for k, v in results[arm].items() if k != "exclusions"},
                ensure_ascii=False,
                indent=2,
            ),
            flush=True,
        )

    print(f"\nwritten to {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
