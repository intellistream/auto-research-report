"""Measure the screening funnel on the captured 2026-11-03 day, offline.

What this answers, and what it cannot.

It answers **cost and accounting**: how many candidates the plan had, what material the
screen actually saw, how many exclusions were possible, how many HTTP requests each arm
spent and on which endpoint, and how many records reached the collection. Those numbers are
properties of the code path, not of the model's quality.

It cannot answer **quality**: the "screen" here is a fixed, deterministic surrogate, not a
model. It exists so the three arms receive identical answers for identical material and the
difference in cost can be attributed to the pipeline. Its verdicts mean nothing about
accuracy, and no recall number is derived from it.

Usage::

    python scripts/measure_screening_funnel.py --arm b --surrogate mixed
    python scripts/measure_screening_funnel.py --arm all --json out.json
"""

from __future__ import annotations

import argparse
import collections
import json
import re
import sys
import tempfile
import time
from datetime import date, datetime, timezone
from pathlib import Path

import httpx

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.search import planning
from sage_vllm_daily.retrieval.contracts import Budget, GitHubSource, RetrievalRequest, Window
from sage_vllm_daily.retrieval.github import collect_github

DAY = date(2026, 11, 3)
NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "github"
# The fixture driver paginates and per-qualifier filters exactly like the real API; reusing
# it keeps this measurement honest about what a search request returns.
sys.path.insert(0, str(ROOT / "tests"))
from github_day import FrozenDay, pr_payload  # noqa: E402

CASES = {
    "vllm-project/vllm": "candidates-20261103.json",
    "vllm-project/vllm-ascend": "candidates-20261103-ascend.json",
}

#: A blunt lexical surrogate. Runtime-ish terms count as evidence of a mechanism; docs-ish
#: terms count as evidence of scope. It is deliberately simple and deliberately NOT a model.
RUNTIME = (
    "kernel",
    "cuda",
    "attention",
    "scheduler",
    "kv cache",
    "throughput",
    "latency",
    "prefill",
    "decode",
    "quantiz",
    "memory",
    "worker",
    "engine",
    "tensor",
    "parallel",
    "compile",
    "dispatch",
    "graph",
    "batch",
)
DOCS = ("docs", "documentation", "readme", "typo", "changelog", ".md", "comment")


def classify(text):
    low = text.lower()
    runtime = sum(1 for word in RUNTIME if word in low)
    docs = sum(1 for word in DOCS if word in low)
    if runtime >= 1:
        return "relevant", "runtime"
    if docs:
        return "irrelevant", "docs"
    return "uncertain", "unclear"


class Day(FrozenDay):
    """FrozenDay (real paging and per-qualifier sets) plus a file listing per pull request."""

    def files_for(self, number):
        body = (self.items.get(number, {}).get("body") or "").lower()
        if any(word in body for word in DOCS):
            return [
                {
                    "filename": "docs/benchmarks/README.md",
                    "status": "modified",
                    "additions": 4,
                    "deletions": 1,
                }
            ]
        return [
            {
                "filename": "csrc/attention/kernel.cu",
                "status": "modified",
                "additions": 42,
                "deletions": 8,
            }
        ]

    def _pull(self, path):
        if path.endswith("/files"):
            self.calls["list"] += 1
            number = int(path.split("/pulls/")[1].split("/")[0])
            return httpx.Response(200, json=self.files_for(number))
        tail = path.rsplit("/", 1)[-1]
        if not tail.isdigit():
            self.calls["list"] += 1
            return httpx.Response(200, json=[])
        number = int(tail)
        if number in self.items:
            payload = pr_payload(self.items[number])
            payload["changed_files"] = len(self.files_for(number))
            self.calls["pull"] += 1
            return httpx.Response(200, json=payload)
        return super()._pull(path)


class LegacyScreen:
    """Old main's screen: a verdict and a reason, no evidence, over the 1800-char prefix.

    Injected through the custom-screen extension point, which is the only place the current
    contract still allows an uncited decision to exist. It exists to measure the baseline,
    not to be used.
    """

    mode = "mixed"
    calls = 0
    input_chars = 0
    rows_seen = 0

    def __call__(self, rows):
        LegacyScreen.calls += 1
        LegacyScreen.rows_seen += len(rows)
        answers = []
        for row in rows:
            body = row.get("body", "")
            LegacyScreen.input_chars += len(body)
            if LegacyScreen.mode == "all-irrelevant":
                kind, why = "irrelevant", "forced"
            else:
                kind, why = classify(body)
            answers.append(
                {"record_id": row["record_id"], "verdict": kind, "reason": f"surrogate:{why}"}
            )
        return answers


class Stub:
    """Deterministic surrogate screen, instrumented for calls and input size."""

    mode = "mixed"
    calls = 0
    input_chars = 0
    rows_seen = 0

    def __init__(self, *args, **kwargs):
        self.trace = type("T", (), {"records": []})()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


class StubHarness:
    def __init__(self, *args, **kwargs):
        pass

    def run_structured(self, role, prompt, user, schema, budget):
        from types import SimpleNamespace

        wire = json.loads(user)
        Stub.calls += 1
        Stub.input_chars += len(user)
        Stub.rows_seen += len(wire)
        answers = []
        for entry in wire:
            text = "\n".join(segment["text"] for segment in entry.get("segments") or [])
            if Stub.mode == "all-irrelevant":
                kind, why = "irrelevant", "forced"
            else:
                kind, why = classify(text or entry.get("body", ""))
            segments = entry.get("segments") or []
            citations = (
                [{"segment": segments[0]["id"], "quote": segments[0]["text"][:20]}]
                if segments
                else []
            )
            answers.append(
                SimpleNamespace(
                    record_id=entry["record_id"],
                    model_dump=lambda kind=kind, why=why, citations=citations: {
                        "record_id": "p1",
                        "verdict": kind,
                        "reason": f"surrogate:{why}",
                        "object": "decode path" if kind == "relevant" else "",
                        "action": "merge loop into one launch" if kind == "relevant" else "",
                        "consequence": "",
                        # The surrogate does not know what it is missing; the pipeline
                        # decides that, which is exactly what the funnel is measuring.
                        "gap": "",
                        "citations": citations,
                    },
                )
            )
        return SimpleNamespace(verdicts=answers)


def endpoint(url):
    path = httpx.URL(str(url)).path
    if path == "/search/issues":
        return "search"
    if path.endswith("/files"):
        return "files"
    if re.search(r"/pulls/\d+$", path):
        return "detail"
    for tail in ("timeline", "comments", "reviews", "commits"):
        if path.endswith(tail):
            return f"fanout:{tail}"
    return "other"


def run_arm(repo, *, arm, surrogate, review_limit=40):
    Stub.mode, Stub.calls, Stub.input_chars, Stub.rows_seen = surrogate, 0, 0, 0
    planning.LLMClient, planning.AgentHarness = Stub, StubHarness
    original_validate = planning.validate_screen
    if arm == "a":
        # Old main had no material gate: its screen excluded on the model's word, over a
        # 1800-character prefix. Reproduce that by declaring every row complete.
        def ungated(rows, verdicts, **kwargs):
            # Old main checked coverage and uniqueness only: a verdict was a decision, and
            # the input was a 1800-character prefix with no citable segments at all.
            return original_validate(rows, verdicts, require_evidence=False)

        planning.validate_screen = ungated

    payload = json.loads((FIXTURES / CASES[repo]).read_text(encoding="utf-8"))
    day = Day(payload)
    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=[repo], discovery_scope="merged")],
        budget=Budget(max_requests=6000, max_pages=3000, max_records=2000),
    )
    LegacyScreen.mode = surrogate
    LegacyScreen.calls = LegacyScreen.input_chars = LegacyScreen.rows_seen = 0
    started = time.monotonic()
    try:
        with httpx.Client(transport=httpx.MockTransport(day)) as client:
            request, plan = planning.prepare_daily_collection(
                request,
                tmp_path := Path(tempfile.mkdtemp()) / "plan",
                config=ModelConfig("https://offline.invalid/v1", "surrogate"),
                client=client,
                screen=LegacyScreen() if arm == "a" else None,
                input_policy="prefix1800" if arm == "a" else "segments",
                review_limit=0 if arm in {"a", "b"} else review_limit,
                review_requests=400 if arm == "c" else 60,
            )
        with httpx.Client(transport=httpx.MockTransport(day)) as client:
            bundle = collect_github(
                request,
                tmp_path.parent / "collect",
                client=client,
                sleep=lambda _: None,
                reuse_roots=[tmp_path],
            )
    finally:
        planning.validate_screen = original_validate
    elapsed = time.monotonic() - started

    plan_calls = collections.Counter(endpoint(raw.url) for raw in plan_raws(tmp_path))
    collect_calls = collections.Counter(endpoint(raw.url) for raw in bundle.raw_responses)
    collect_network = collections.Counter(
        endpoint(raw.url) for raw in bundle.raw_responses if raw.origin == "network"
    )
    verdicts = plan["verdicts"]
    review = plan["screening"].get("review") or {}
    return {
        "arm": arm,
        "repository": repo,
        "surrogate": surrogate,
        "candidates": len(plan["inventory"]),
        "material_states": plan["screening"]["material_states"],
        "verdicts": {
            k: sum(1 for v in verdicts if v["verdict"] == k)
            for k in ("relevant", "irrelevant", "uncertain")
        },
        "outcomes": {
            k: sum(1 for v in verdicts if v["outcome"] == k) for k in ("judged", "failed")
        },
        "gated_irrelevant": sum(
            1 for v in verdicts if v.get("gap") == "material_incomplete_for_exclusion"
        ),
        "selected": len(plan["selected_records"]),
        "records": len(bundle.records),
        "review": {
            k: review.get(k)
            for k in ("considered", "reviewed", "excluded", "requests", "steps", "exhausted")
        },
        "http": {
            "plan": dict(plan_calls),
            "collect": dict(collect_calls),
            "collect_network": dict(collect_network),
            "total_responses": sum(plan_calls.values()) + sum(collect_calls.values()),
            "total_network": sum(plan_calls.values()) + sum(collect_network.values()),
        },
        "model_calls": LegacyScreen.calls if arm == "a" else Stub.calls,
        "model_input_chars": LegacyScreen.input_chars if arm == "a" else Stub.input_chars,
        "model_rows": LegacyScreen.rows_seen if arm == "a" else Stub.rows_seen,
        "seconds": round(elapsed, 2),
    }


def plan_raws(directory):
    path = Path(directory) / "raw" / "index.jsonl"
    if not path.exists():
        return []
    from sage_vllm_daily.retrieval.contracts import RawResponse

    return [
        RawResponse.model_validate_json(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm", choices=["a", "b", "c", "all"], default="all")
    parser.add_argument("--repo", choices=[*CASES, "both"], default="both")
    parser.add_argument("--surrogate", choices=["mixed", "all-irrelevant"], default="mixed")
    parser.add_argument("--json", type=Path, help="write the measurements here")
    parser.add_argument("--review-limit", type=int, default=40)
    args = parser.parse_args(argv)

    repos = list(CASES) if args.repo == "both" else [args.repo]
    arms = ["a", "b", "c"] if args.arm == "all" else [args.arm]
    rows = []
    for repo in repos:
        for arm in arms:
            rows.append(
                run_arm(repo, arm=arm, surrogate=args.surrogate, review_limit=args.review_limit)
            )

    header = (
        f"{'repo':<24}{'arm':>3}{'cand':>6}{'sel':>5}{'rec':>5}"
        f"{'rel':>5}{'irr':>5}{'unc':>5}{'gate':>5}{'rev':>5}{'excl':>5}"
        f"{'net':>6}{'planHTTP':>9}{'colHTTP':>8}{'calls':>6}{'chars':>9}{'sec':>6}"
    )
    print(header)
    print("-" * len(header))
    for row in rows:
        print(
            f"{row['repository']:<24}{row['arm']:>3}{row['candidates']:>6}{row['selected']:>5}"
            f"{row['records']:>5}{row['verdicts']['relevant']:>5}"
            f"{row['verdicts']['irrelevant']:>5}{row['verdicts']['uncertain']:>5}"
            f"{row['gated_irrelevant']:>5}{row['review']['reviewed'] or 0:>5}"
            f"{row['review']['excluded'] or 0:>5}"
            f"{row['http']['total_network']:>6}"
            f"{sum(row['http']['plan'].values()):>9}"
            f"{sum(row['http']['collect'].values()):>8}"
            f"{row['model_calls']:>6}{row['model_input_chars']:>9}{row['seconds']:>6}"
        )
    if args.json:
        args.json.write_text(
            json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
