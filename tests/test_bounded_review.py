"""S5: bounded re-decision — what it spends, what it may conclude, what it may not.

The point of the stage is narrow and testable: a candidate the first screen could not decide
gets *material*, not a second opinion. These tests pin the three things that can go wrong:

* it decides with the same rules as the first screen (an exclusion still needs a located
  citation on material that can be proved complete);
* it spends a bounded amount (requests, candidates) and leaves the rest explicitly open;
* the evidence it used reaches the collection archive, so replay can check it.
"""

import hashlib
import json
from datetime import date

import httpx
import pytest

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.search import planning
from sage_vllm_daily.operators.search.bounded_review import (
    ReviewBudget,
    needs_review,
    split_record_id,
)
from sage_vllm_daily.retrieval.candidate_ledger import build as build_ledger
from sage_vllm_daily.retrieval.contracts import Budget, GitHubSource, RetrievalRequest, Window
from sage_vllm_daily.retrieval.github import collect_github
from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

DAY = "2026-11-03"
REPO = "vllm-project/vllm"
DOCS_BODY = """## What this PR does

Update the benchmark usage documentation and fix a typo in the README.
"""
RUNTIME_BODY = """## What this PR does

Replace the per-layer Python loop with one fused kernel launch, removing a
cudaStreamSynchronize per layer on the decode path.
"""


def item(number=1, body=DOCS_BODY, merged_at="2026-11-03T08:00:00Z"):
    return {
        "number": number,
        "title": f"PR {number}",
        "body": body,
        "pull_request": {"merged_at": merged_at},
    }


def detail(number=1, body=DOCS_BODY, changed_files=1, merged_at="2026-11-03T08:00:00Z"):
    return {
        "number": number,
        "node_id": f"PR_{number}",
        "title": f"PR {number}",
        "body": body,
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "user": {"login": "dev"},
        "draft": False,
        "state": "closed",
        "merged_at": merged_at,
        "closed_at": merged_at,
        "created_at": "2026-11-02T01:00:00Z",
        "updated_at": merged_at,
        "changed_files": changed_files,
        "labels": [],
        "head": {"sha": "a" * 40},
        "base": {"sha": "b" * 40},
    }


class Day:
    """Search pages, details, and a file listing under the test's control."""

    def __init__(self, items, *, files=None, detail_status=200, files_status=200, changed_files=1):
        self.items = items
        self.files = files if files is not None else []
        self.detail_status = detail_status
        self.files_status = files_status
        self.changed_files = changed_files
        self.calls = []

    def __call__(self, request):
        url = request.url
        self.calls.append(url.path)
        if url.path == "/search/issues":
            return httpx.Response(
                200,
                json={
                    "total_count": len(self.items),
                    "incomplete_results": False,
                    "items": self.items,
                },
            )
        if url.path.endswith("/files"):
            return httpx.Response(self.files_status, json=self.files)
        if "/pulls/" in url.path and url.path.rsplit("/", 1)[-1].isdigit():
            number = int(url.path.rsplit("/", 1)[-1])
            body = next((i["body"] for i in self.items if i["number"] == number), DOCS_BODY)
            payload = detail(number, body=body, changed_files=self.changed_files)
            return httpx.Response(self.detail_status, json=payload)
        return httpx.Response(200, json=[])

    def count(self, predicate):
        return sum(1 for path in self.calls if predicate(path))


def citation_for(entry):
    segments = entry.get("segments") or []
    if not segments:
        return []
    return [{"segment": segments[0]["id"], "quote": segments[0]["text"][:24]}]


class Runtime:
    """A screen stub whose answer depends on which material it was handed."""

    decide = None

    def __init__(self, *args, **kwargs):
        pass

    def run_structured(self, role, prompt, user, schema, budget):
        from types import SimpleNamespace

        wire = json.loads(user)
        return SimpleNamespace(
            verdicts=[
                SimpleNamespace(
                    record_id=entry["record_id"],
                    model_dump=lambda entry=entry: Runtime.decide(entry),
                )
                for entry in wire
            ]
        )


def verdict(entry, kind, *, reason="材料判定", object_="", action="", gap=""):
    return {
        "record_id": entry["record_id"],
        "verdict": kind,
        "reason": reason,
        "object": object_,
        "action": action,
        "consequence": "",
        "gap": gap,
        "citations": citation_for(entry),
    }


def install(monkeypatch, decide):
    Runtime.decide = staticmethod(decide)
    monkeypatch.setattr(
        planning,
        "LLMClient",
        type(
            "C",
            (),
            {
                "__init__": lambda self, *a, **k: setattr(
                    self, "trace", type("T", (), {"records": []})()
                ),
                "__enter__": lambda self: self,
                "__exit__": lambda self, *a: None,
            },
        ),
    )
    monkeypatch.setattr(planning, "AgentHarness", Runtime)


def plan_and_collect(
    tmp_path, day, *, review_limit=10, review_requests=20, input_policy="segments"
):
    request = RetrievalRequest(
        window=Window.for_day(date(2026, 11, 3)),
        sources=[GitHubSource(repositories=[REPO], discovery_scope="merged")],
        budget=Budget(max_requests=500, max_pages=300, max_records=50),
    )
    with httpx.Client(transport=httpx.MockTransport(day)) as client:
        request, plan = planning.prepare_daily_collection(
            request,
            tmp_path / "plan",
            config=ModelConfig("https://offline.invalid/v1", "fixture"),
            client=client,
            input_policy=input_policy,
            review_limit=review_limit,
            review_requests=review_requests,
        )
    with httpx.Client(transport=httpx.MockTransport(day)) as client:
        bundle = collect_github(
            request,
            tmp_path / "collect",
            client=client,
            sleep=lambda _: None,
            reuse_roots=[tmp_path / "plan"],
        )
    return request, plan, bundle


# --- what qualifies -----------------------------------------------------------


def test_only_an_uncertain_judgment_with_a_material_gap_is_reviewed():
    base = {"record_id": "github:pull:r:1", "outcome": "judged"}
    assert needs_review(
        {**base, "verdict": "uncertain", "gap": "material_incomplete_for_exclusion"}
    )
    # Relevant already passes; excluding it again would be a second opinion, not material.
    assert not needs_review({**base, "verdict": "relevant", "gap": ""})
    # A verified exclusion is settled.
    assert not needs_review({**base, "verdict": "irrelevant", "gap": ""})
    # A call that never returned is not fixed by fetching more text.
    assert not needs_review(
        {
            **base,
            "verdict": "uncertain",
            "gap": "screening_failed:HarnessError",
            "outcome": "failed",
        }
    )


def test_record_ids_split_without_losing_the_repository():
    assert split_record_id("github:pull:vllm-project/vllm:123") == (
        "vllm-project/vllm",
        123,
    )


# --- the loop -----------------------------------------------------------------


def test_the_review_fetches_the_detail_once_and_then_excludes_on_it(tmp_path, monkeypatch):
    def decide(entry):
        if entry.get("material") == "detail":
            return verdict(entry, "irrelevant", reason="仅文档")
        return verdict(entry, "uncertain", gap="material_incomplete_for_exclusion")

    install(monkeypatch, decide)
    day = Day([item()])
    request, plan, bundle = plan_and_collect(tmp_path, day)

    (receipt,) = request.sources[0].screening_receipts
    assert receipt.stage == "bounded_review"
    assert receipt.attempt == 2
    assert receipt.verdict == "irrelevant" and receipt.outcome == "judged"
    assert receipt.input_rule_version.endswith("+detail")
    assert receipt.citations, "an exclusion must carry the line it rests on"
    # The detail was fetched once, during review; the collection reused it from the archive.
    assert day.count(lambda path: path.endswith("/pulls/1")) == 1
    assert day.count(lambda path: path.endswith("/timeline")) == 0
    assert bundle.records == []
    assert plan["selected_records"] == []


def test_the_archived_detail_carries_the_citation_and_replay_accepts_it(tmp_path, monkeypatch):
    def decide(entry):
        if entry.get("material") == "detail":
            return verdict(entry, "irrelevant", reason="仅文档")
        return verdict(entry, "uncertain", gap="material_incomplete_for_exclusion")

    install(monkeypatch, decide)
    request, plan, bundle = plan_and_collect(tmp_path, Day([item()]))

    ledger = build_ledger(bundle, tmp_path / "collect")
    (entry,) = [e for e in ledger.entries if e.number == 1]
    assert entry.disposition == "screened_out"
    assert entry.detail_date == "in", "the exclusion now has a confirmed merge date"

    saved = save_collection(bundle, tmp_path / "collect", tmp_path / "saved")
    assert replay_collection(saved) == bundle


def test_a_review_citation_that_is_not_in_the_archive_is_rejected(tmp_path, monkeypatch):
    def decide(entry):
        if entry.get("material") == "detail":
            return verdict(entry, "irrelevant", reason="仅文档")
        return verdict(entry, "uncertain", gap="material_incomplete_for_exclusion")

    install(monkeypatch, decide)
    request, plan, bundle = plan_and_collect(tmp_path, Day([item()]))

    data = bundle.model_dump(mode="json")
    receipt = data["request"]["sources"][0]["screening_receipts"][0]
    citation = receipt["citations"][0]
    # Self-consistent but untrue: the offsets still span the quote and the hash matches it,
    # so only the archived document can tell that nobody wrote this.
    citation["quote"] = "x" * len(citation["quote"])
    citation["sha256"] = hashlib.sha256(citation["quote"].encode("utf-8")).hexdigest()
    forged = type(bundle).model_validate(data)
    with pytest.raises(ValueError, match="Review citation not found"):
        build_ledger(forged, tmp_path / "collect")


def test_the_files_step_runs_only_when_the_detail_cannot_settle_it(tmp_path, monkeypatch):
    def decide(entry):
        if entry.get("material") == "files":
            return verdict(entry, "irrelevant", reason="只改了 docs/")
        return verdict(entry, "uncertain", gap="material_incomplete_for_exclusion")

    install(monkeypatch, decide)
    day = Day(
        [item()],
        files=[
            {
                "filename": "docs/benchmarks/README.md",
                "status": "modified",
                "additions": 3,
                "deletions": 1,
            }
        ],
    )
    request, plan, _bundle = plan_and_collect(tmp_path, day)

    (receipt,) = request.sources[0].screening_receipts
    assert receipt.stage == "bounded_review" and receipt.attempt == 3
    assert receipt.input_rule_version.endswith("+files")
    assert day.count(lambda path: path.endswith("/files")) == 1
    assert plan["screening"]["review"]["steps"] == {"detail": 1, "files": 1}


def test_an_incomplete_file_listing_cannot_support_an_exclusion(tmp_path, monkeypatch):
    def decide(entry):
        if entry.get("material") == "files":
            return verdict(entry, "irrelevant", reason="只改了 docs/")
        return verdict(entry, "uncertain", gap="material_incomplete_for_exclusion")

    install(monkeypatch, decide)
    # The detail says five files changed; the listing has one. A one-file listing is not
    # evidence that the other four are absent, so it cannot prove the change is docs-only.
    day = Day(
        [item()],
        files=[{"filename": "docs/a.md", "status": "modified", "additions": 1, "deletions": 0}],
        changed_files=5,
    )
    request, plan, _bundle = plan_and_collect(tmp_path, day)

    (receipt,) = request.sources[0].screening_receipts
    assert receipt.verdict == "uncertain", "an incomplete listing cannot exclude"
    assert receipt.material_state in {"source_truncated", "budget_truncated"}
    assert plan["selected_records"] == [receipt.record_id]


def test_a_failed_review_fetch_leaves_the_candidate_selected(tmp_path, monkeypatch):
    def decide(entry):
        return verdict(entry, "uncertain", gap="material_incomplete_for_exclusion")

    install(monkeypatch, decide)
    day = Day([item()], detail_status=404)
    request, plan, _bundle = plan_and_collect(tmp_path, day)

    (receipt,) = request.sources[0].screening_receipts
    assert receipt.stage == "initial"
    assert plan["selected_records"] == [receipt.record_id]
    assert plan["screening"]["review"]["skipped"] == [receipt.record_id]


def test_the_budget_bounds_the_stage_and_leaves_the_rest_open(tmp_path, monkeypatch):
    def decide(entry):
        if entry.get("material") == "detail":
            return verdict(entry, "irrelevant", reason="仅文档")
        return verdict(entry, "uncertain", gap="material_incomplete_for_exclusion")

    install(monkeypatch, decide)
    day = Day([item(1), item(2), item(3)])
    request, plan, _bundle = plan_and_collect(tmp_path, day, review_limit=2, review_requests=2)

    review = plan["screening"]["review"]
    assert review["considered"] == 3
    assert review["reviewed"] == 2
    assert review["exhausted"] == "candidates"
    assert len(review["skipped"]) == 1
    receipts = {r["record_id"]: r for r in plan["receipts"]}
    assert sum(1 for r in receipts.values() if r["stage"] == "bounded_review") == 2
    # The unreviewed one keeps its initial verdict and stays selected: budget exhaustion is
    # a pending state, never an exclusion.
    assert len(plan["selected_records"]) == 1


def test_a_relevant_verdict_is_not_sent_to_review(tmp_path, monkeypatch):
    def decide(entry):
        return verdict(
            entry, "relevant", reason="融合算子", object_="decode 循环", action="合并下发"
        )

    install(monkeypatch, decide)
    day = Day([item(1, body=RUNTIME_BODY)])
    request, plan, bundle = plan_and_collect(tmp_path, day)

    assert plan["screening"]["review"]["considered"] == 0
    assert day.count(lambda path: path.endswith("/pulls/1")) == 1  # only the collection's
    assert [r.record_id for r in bundle.records] == ["github:pull:vllm-project/vllm:1"]


def test_the_review_input_is_batched_by_size_not_only_by_count():
    rows = [{"input_chars": 5000} for _ in range(5)]
    batches = list(planning.batch_rows(rows, max_rows=20, max_chars=12000))
    assert [len(batch) for batch in batches] == [2, 2, 1], "two 5000-char rows fit, not three"


def test_review_budget_reports_which_limit_stopped_it():
    budget = ReviewBudget(max_candidates=1, max_requests=5)
    assert budget.may_start() and budget.may_start() is False
    assert budget.exhausted == "candidates"
    other = ReviewBudget(max_candidates=5, max_requests=1)
    assert other.spend_request() and other.spend_request() is False
    assert other.exhausted == "requests"
