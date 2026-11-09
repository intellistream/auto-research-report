"""Run the real screen over the archived 2026-11-03 candidates.

What this is for
----------------
Every number this repository has produced about screening so far came from a deterministic
surrogate standing in for a model, which can measure *cost* but says nothing about whether the
screen can tell a runtime optimisation from a documentation fix. This script runs the actual
pipeline against the actual model and reports what it decided, per pull request, so the answer
can be checked by reading titles rather than by trusting a count.

Inputs
------
* **Candidates** come from the archived search responses for 2026-11-03
  (``tests/fixtures/github/candidates-20261103*.json``): 69 vLLM and 53 vLLM-Ascend merged
  pull requests. No search request is repeated.
* **Detail and file listings** come from the live GitHub API, because the archive does not
  contain them and because the file listing is the evidence an exclusion has to rest on.
  A token is taken from ``GITHUB_TOKEN`` or from ``gh auth token``.
* **Judgments** come from LongCat through the project's own ``ModelConfig``/``LLMClient``,
  reading ``LONGCAT_API_KEY`` (or ``SAGE_CODEX_API_KEY`` for another backend).

Usage
-----
    export LONGCAT_API_KEY=...                # never echoed by this script
    python scripts/run_screening_longcat.py --limit 40 --out reports/issue38-longcat/round1
    python scripts/run_screening_longcat.py            --out reports/issue38-longcat/round2

``--limit`` restricts the *archived search response* to a stratified sample before anything is
screened. The strata are a debugging aid — they make sure the sample contains documentation, CI,
model-registration and runtime changes — and they are computed from titles and labels only. They
are not part of the screen, and the screen never sees them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from github_day import FrozenDay  # noqa: E402

from sage_vllm_daily.config import ModelConfig  # noqa: E402
from sage_vllm_daily.operators.search import bounded_review, planning  # noqa: E402
from sage_vllm_daily.retrieval.contracts import (  # noqa: E402
    Budget,
    GitHubSource,
    RawResponse,
    RetrievalRequest,
    Window,
)
from sage_vllm_daily.retrieval.github import collect_github  # noqa: E402
from sage_vllm_daily.retrieval.github_normalize import read_body  # noqa: E402

DAY = date(2026, 11, 3)
NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)
FIXTURES = ROOT / "tests" / "fixtures" / "github"
CASES = {
    "vllm-project/vllm": "candidates-20261103.json",
    "vllm-project/vllm-ascend": "candidates-20261103-ascend.json",
}


# --- transport ----------------------------------------------------------------


class ArchivedSearch(httpx.BaseTransport):
    """Search answers from the archive; everything else from GitHub, unchanged.

    The collector signs its own requests from ``GITHUB_TOKEN``, so this only decides *where*
    a request goes. Replaying the search keeps the candidate set identical between rounds and
    makes the run reproducible; fetching detail and listings live is what gives a verification
    decision evidence that the archive never held.
    """

    def __init__(self, days, *, live=True):
        self.days = days
        self.live = live
        self._http = httpx.HTTPTransport(retries=1)
        self.routed = Counter()

    def handle_request(self, request):
        if request.url.path == "/search/issues":
            query = request.url.params.get("q", "")
            # Match the repository as a whole qualifier. `repo:vllm-project/vllm` is a prefix
            # of `repo:vllm-project/vllm-ascend`, so a substring test serves one repository's
            # archival to the other and invents candidates that do not exist.
            tokens = {
                token.split(":", 1)[1] for token in query.split() if token.startswith("repo:")
            }
            for repository, day in self.days.items():
                if repository in tokens:
                    self.routed["search"] += 1
                    return day(request)
            return httpx.Response(422, json={"message": "unarchived repository"})
        self.routed["live"] += 1
        if not self.live:
            return httpx.Response(503, json={"message": "network disabled"})
        return self._http.handle_request(request)


def github_token():
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if token:
        return token
    try:
        return subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, timeout=20, check=True
        ).stdout.strip()
    except Exception:  # noqa: BLE001 - an unauthenticated run is slow, not wrong
        return ""


# --- sampling -----------------------------------------------------------------


def stratum(item):
    """Which kind of change a title/label suggests. Sampling only; never shown to the screen."""
    text = " ".join([item.get("title") or "", *(item.get("labels") or [])]).lower()
    if "doc" in text or "readme" in text:
        return "docs"
    if any(word in text for word in ("ci", "build", "lint", "style", "pre-commit")):
        return "ci"
    if "test" in text:
        return "tests"
    if any(word in text for word in ("support", "register", "new model", "model support")):
        return "model"
    if any(
        word in text
        for word in (
            "perf",
            "kernel",
            "fuse",
            "speed",
            "latency",
            "throughput",
            "optimi",
            "cache",
            "schedul",
            "memory",
        )
    ):
        return "runtime"
    if "fix" in text or "bug" in text:
        return "bugfix"
    return "other"


def sample(payloads, limit):
    """Keep at most ``limit`` candidates, round-robin over strata, smallest number first.

    Deterministic and stated: the same archive always yields the same sample, so a round can
    be re-run and compared. It is a *debugging* sample, not a filter — the real run uses
    everything.
    """
    by_stratum = defaultdict(list)
    for repository, payload in payloads.items():
        # Only the merged sweep defines this day's candidates; sampling from the whole item
        # list would pick pull requests the plan then filters out, and the round would screen
        # fewer than asked without saying so.
        in_scope = set(payload.get("queries", {}).get("merged", []))
        for item in payload["items"]:
            if int(item["number"]) in in_scope:
                by_stratum[stratum(item)].append((repository, int(item["number"])))
    for bucket in by_stratum.values():
        bucket.sort(key=lambda pair: (pair[0], pair[1]))
    order = ["runtime", "docs", "ci", "tests", "model", "bugfix", "other"]
    picked, index = [], 0
    while len(picked) < limit and any(by_stratum[name] for name in order):
        name = order[index % len(order)]
        if by_stratum[name]:
            picked.append(by_stratum[name].pop(0))
        index += 1
    keep = defaultdict(set)
    for repository, number in picked:
        keep[repository].add(number)
    filtered = {}
    for repository, payload in payloads.items():
        numbers = keep[repository]
        filtered[repository] = {
            **payload,
            "items": [item for item in payload["items"] if int(item["number"]) in numbers],
            "queries": {
                qualifier: [n for n in values if n in numbers]
                for qualifier, values in payload.get("queries", {}).items()
            },
        }
    return filtered, picked


# --- accounting ---------------------------------------------------------------


def archived_raws(directory):
    path = Path(directory) / "raw" / "index.jsonl"
    if not path.exists():
        return []
    return [
        RawResponse.model_validate_json(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def endpoint(url):
    path = httpx.URL(str(url)).path
    if path == "/search/issues":
        return "search"
    if path.endswith("/files"):
        return "files"
    if path.rsplit("/", 1)[-1].isdigit():
        return "detail"
    for tail in ("timeline", "comments", "reviews", "review-comments", "commits"):
        if path.endswith(tail):
            return f"fanout:{tail}"
    return "other"


def screen_cost(directory):
    """Every screening call this run made, split into first pass and verification.

    The checkpoints are the record: each one stores the rows it answered and the trace-derived
    cost, so the totals come off disk rather than from a guess. Verification rows are the ones
    whose material carries a file listing.
    """
    total = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "estimated": False}
    per_stage = {"initial": dict(total), "verify": dict(total)}
    failed_files = 0
    for path in sorted(Path(directory).glob("screen-*.json")):
        if path.name.endswith(".failed.json") or ".invalid-" in path.name:
            continue
        saved = json.loads(path.read_text(encoding="utf-8"))
        cost = saved.get("cost") or {}
        stage = "verify" if _is_verification(saved.get("input") or []) else "initial"
        for bucket in (total, per_stage[stage]):
            bucket["calls"] += int(cost.get("calls") or 0)
            bucket["prompt_tokens"] += int(cost.get("prompt_tokens") or 0)
            bucket["completion_tokens"] += int(cost.get("completion_tokens") or 0)
            bucket["estimated"] = bucket["estimated"] or bool(cost.get("estimated"))
    failed_files = len(list(Path(directory).glob("screen-*.failed.json")))
    return total, per_stage, failed_files


def _is_verification(rows):
    return any(isinstance(row, dict) and row.get("input_kind") for row in rows)


def file_scope(directory, record_id, raws):
    """The changed-file names this candidate's verification actually saw."""
    _, _, tail = record_id.partition("github:pull:")
    repository, _, number = tail.rpartition(":")
    wanted = f"/repos/{repository}/pulls/{number}/files".rstrip("/")
    names = []
    for raw in raws:
        if raw.status_code != 200 or raw.error:
            continue
        if httpx.URL(str(raw.url)).path.rstrip("/") != wanted:
            continue
        page = read_body(directory, raw)
        if isinstance(page, list):
            names.extend(item.get("filename") for item in page if isinstance(item, dict))
    return [name for name in names if name]


# --- reporting ----------------------------------------------------------------


def verdict_label(verdict):
    outcome = verdict.get("outcome")
    return verdict["verdict"] if outcome == "judged" else f"{verdict['verdict']}({outcome})"


def build_rows(plan, directory):
    inventory = {row["record_id"]: row for row in plan["inventory"]}
    receipts = {receipt["record_id"]: receipt for receipt in plan.get("receipts", [])}
    raws = archived_raws(directory)
    rows = []
    for verdict in plan["verdicts"]:
        record_id = verdict["record_id"]
        row = inventory.get(record_id, {})
        history = plan["history"].get(record_id, [])
        initial = history[0] if history else verdict
        stage = verdict.get("stage", "initial")
        excluded = verdict["verdict"] == "irrelevant" and verdict["outcome"] == "judged"
        rows.append(
            {
                "record_id": record_id,
                "repo": record_id.removeprefix("github:pull:").rpartition(":")[0],
                "number": record_id.rpartition(":")[2],
                "title": row.get("title", ""),
                "object": verdict.get("object", ""),
                "action": verdict.get("action", ""),
                "consequence": verdict.get("consequence", ""),
                "initial": verdict_label(initial),
                "final": verdict_label(verdict),
                "stage": stage,
                "decision": "excluded" if excluded else "selected",
                "reason": verdict.get("reason", ""),
                "gap": verdict.get("gap", "") or "",
                "quote": (verdict.get("citations") or [{}])[0].get("quote", ""),
                "scope": file_scope(directory, record_id, raws) if stage != "initial" else [],
                # The completeness of the material this judgment saw lives on the
                # receipt, not on the verdict: the verdict says what was decided.
                "material": (receipts.get(record_id) or {}).get("material_state", ""),
            }
        )
    return rows


def funnel(rows, plan, review, cost, network, failed_files):
    initial = Counter(row["initial"] for row in rows)
    return {
        "discovered": len(plan["inventory"]),
        "initial_relevant": initial["relevant"],
        "initial_likely_irrelevant": initial.get("irrelevant(likely)", 0),
        "initial_judged_irrelevant": initial.get("irrelevant", 0),
        "initial_uncertain": sum(
            count for name, count in initial.items() if name.startswith("uncertain")
        ),
        "reviewed": (review or {}).get("documents", 0),
        "verified_irrelevant": sum(1 for row in rows if row["decision"] == "excluded"),
        "retained": len(plan["selected_records"]),
        "review_requests": (review or {}).get("requests", 0),
        "review_skipped": len((review or {}).get("skipped", [])),
        "review_errors": len((review or {}).get("errors", {})),
        "fanout_requests": network.get("total", 0),
        "fanout_by_endpoint": dict(network.get("by_endpoint", {})),
        "llm_calls": cost["total"]["calls"],
        "llm_calls_initial": cost["per_stage"]["initial"]["calls"],
        "llm_calls_verify": cost["per_stage"]["verify"]["calls"],
        "prompt_tokens": cost["total"]["prompt_tokens"],
        "completion_tokens": cost["total"]["completion_tokens"],
        "usage_estimated": cost["total"]["estimated"],
        "failed_checkpoints": failed_files,
    }


def render(funnel_data, rows, out):
    lines = ["# Search screening — real LongCat run", ""]
    lines.append(f"- generated: {datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    lines.append(f"- window: {DAY} (Asia/Shanghai)")
    lines.append("")
    lines.append("## Funnel")
    lines.append("")
    lines.append("| metric | value |")
    lines.append("|---|---:|")
    for key, value in funnel_data.items():
        if isinstance(value, dict):
            continue
        lines.append(f"| {key} | {value} |")
    if funnel_data["fanout_by_endpoint"]:
        lines.append("")
        lines.append(
            "Requests by endpoint: "
            + ", ".join(
                f"`{name}`={count}"
                for name, count in sorted(funnel_data["fanout_by_endpoint"].items())
            )
        )
    lines.append("")
    lines.append("## Every candidate")
    lines.append("")
    lines.append("| repo | PR | title | object | action | initial | final | decision | reason |")
    lines.append("|---|---:|---|---|---|---|---|---|---|")
    for row in sorted(rows, key=lambda r: (r["repo"], int(r["number"]))):
        title = (row["title"] or "").replace("|", "/")[:60]
        lines.append(
            f"| {row['repo'].split('/')[-1]} | {row['number']} | {title} | "
            f"{(row['object'] or '—').replace('|', '/')[:40]} | "
            f"{(row['action'] or '—').replace('|', '/')[:40]} | {row['initial']} | "
            f"{row['final']} | {row['decision']} | {(row['reason'] or '').replace('|', '/')[:60]} |"
        )
    excluded = [row for row in rows if row["decision"] == "excluded"]
    if excluded:
        lines.append("")
        lines.append("## Excluded, with the evidence")
        lines.append("")
        for row in sorted(excluded, key=lambda r: (r["repo"], int(r["number"]))):
            scope = ", ".join(f"`{name}`" for name in row["scope"][:12]) or "—"
            lines.append(f"- **{row['repo']}#{row['number']}** {row['title']}")
            lines.append(f"  - reason: {row['reason']}")
            if row["quote"]:
                lines.append(f"  - quote: `{row['quote'][:160]}`")
            lines.append(f"  - files: {scope}")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --- the run ------------------------------------------------------------------


def code_state():
    """Which code, prompt and configuration produced this run.

    A report that cannot name its own commit cannot be compared with another one, and the
    numbers in it cannot be reproduced. Everything here is read, not assumed.
    """

    def git(*args):
        try:
            return subprocess.run(
                ["git", *args], capture_output=True, text=True, timeout=20, check=True
            ).stdout.strip()
        except Exception:  # noqa: BLE001 - a source export has no git metadata
            return ""

    return {
        "commit": git("rev-parse", "HEAD"),
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": bool(git("status", "--porcelain")),
    }


def run_manifest(payloads, args, config):
    """The frozen inputs and settings, written next to the results they explain."""
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "code": code_state(),
        "python": sys.version.split()[0],
        "model": config.model,
        "base_url": config.base_url,
        "thinking": config.thinking,
        "prompt_sha256": planning._digest(planning.SCREEN_PROMPT),
        "rule_version": planning.RULE_VERSION,
        "review_body_budget": bounded_review.REVIEW_BODY_BUDGET,
        "review_files_budget": bounded_review.REVIEW_FILES_BUDGET,
        "max_declared_files": bounded_review.MAX_DECLARED_FILES,
        "review_limit": None if args.no_review else args.review_limit,
        "review_requests": args.review_requests,
        "collect": not args.no_collect,
        "sample_limit": args.limit,
        "inputs": {
            repository: {
                "fixture": name,
                "items": len(payloads[repository]["items"]),
                "sha256": hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest(),
            }
            for repository, name in CASES.items()
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, help="screen only a stratified sample of this size")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--review-requests", type=int, default=400)
    parser.add_argument("--review-limit", type=int, default=None)
    parser.add_argument("--no-review", action="store_true", help="first pass only")
    parser.add_argument(
        "--no-collect",
        action="store_true",
        help="skip the full collection, i.e. do not measure the fan-out cost it would have paid",
    )
    parser.add_argument("--fresh", action="store_true", help="discard this run's checkpoints")
    args = parser.parse_args(argv)

    if args.fresh and (args.out / "plan").exists():
        import shutil

        shutil.rmtree(args.out / "plan")
    args.out.mkdir(parents=True, exist_ok=True)
    plan_dir = args.out / "plan"

    payloads = {
        repository: json.loads((FIXTURES / name).read_text(encoding="utf-8"))
        for repository, name in CASES.items()
    }
    if args.limit:
        payloads, picked = sample(payloads, args.limit)
        print(f"sample: {len(picked)} candidates from {len(payloads)} repositories", flush=True)
    days = {repository: FrozenDay(payload) for repository, payload in payloads.items()}

    token = github_token()
    if token:
        os.environ.setdefault("GITHUB_TOKEN", token)
    else:
        print("warning: no GitHub token; live requests are limited to 60/hour", flush=True)

    config = ModelConfig.for_report()
    print(f"model: {config.model} at {config.base_url}", flush=True)
    (args.out / "run.json").write_text(
        json.dumps(run_manifest(payloads, args, config), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[
            GitHubSource(repositories=list(CASES), discovery_scope="merged"),
        ],
        budget=Budget(max_requests=4000, max_pages=2000, max_records=2000),
    )
    transport = ArchivedSearch(days)
    started = time.monotonic()
    with httpx.Client(transport=transport, timeout=60) as client:
        request, plan = planning.prepare_daily_collection(
            request,
            plan_dir,
            config=config,
            client=client,
            review_limit=0 if args.no_review else args.review_limit,
            review_requests=args.review_requests,
        )
    plan_calls = Counter(endpoint(raw.url) for raw in archived_raws(plan_dir))
    elapsed = time.monotonic() - started

    network = {"total": 0, "by_endpoint": {}}
    collected = 0
    if not args.no_collect:
        with httpx.Client(transport=ArchivedSearch(days), timeout=60) as client:
            bundle = collect_github(
                request,
                args.out / "collect",
                client=client,
                sleep=lambda _: None,
                reuse_roots=[plan_dir],
            )
        collected = len(bundle.records)
        fresh = [raw for raw in bundle.raw_responses if raw.origin == "network"]
        counts = Counter(endpoint(raw.url) for raw in fresh)
        network = {"total": len(fresh), "by_endpoint": dict(counts)}

    cost = screen_cost(plan_dir)
    rows = build_rows(plan, plan_dir)
    data = funnel(
        rows,
        plan,
        plan.get("screening", {}).get("review"),
        {
            "total": cost[0],
            "per_stage": cost[1],
        },
        network,
        cost[2],
    )
    data["records_collected"] = collected
    data["screen_seconds"] = round(elapsed, 1)
    data["plan_requests"] = dict(plan_calls)

    (args.out / "funnel.json").write_text(
        json.dumps({"funnel": data, "rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    render(data, rows, args.out / "report.md")
    print(json.dumps(data, ensure_ascii=False, indent=2))
    print(f"\nwritten to {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
