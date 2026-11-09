"""Verification: what it spends, what it may conclude, and what it may never conclude.

The stage has one job: a candidate the first screen could only form a *reading* about gets
the material that turns the reading into a decision. These tests pin the four things that
can go wrong:

* the gate turns every thin-material exclusion back into `uncertain` again — the defect that
  made the funnel degenerate (69 in, 69 out);
* verification excludes on material that cannot prove the change's scope;
* verification confirms a docs reading on a pull request that also touches runtime code;
* spending limits, failures and missing archives turn into exclusions.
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
    review_row,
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
DOCS_FILE = {"filename": "docs/benchmarks/README.md", "status": "modified", "additions": 3}
KERNEL_FILE = {"filename": "csrc/attention/kernel.cu", "status": "modified", "additions": 42}
TESTS_FILE = {"filename": "tests/test_attention.py", "status": "modified", "additions": 9}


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

    def __init__(self, items, *, files=None, detail_status=200, changed_files=None):
        self.items = items
        self.files = files if files is not None else [DOCS_FILE]
        self.detail_status = detail_status
        self.changed_files = changed_files if changed_files is not None else len(self.files)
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
            return httpx.Response(200, json=self.files)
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


def verdict(entry, kind, *, reason="材料判定", object_="", action_="", gap=""):
    return {
        "record_id": entry["record_id"],
        "verdict": kind,
        "reason": reason,
        "object": object_,
        "action": action_,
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


def plan_and_collect(tmp_path, day, *, review_limit=None, review_requests=20):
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


# --- the gate that used to swallow every exclusion ----------------------------


def test_an_exclusion_on_thin_material_is_kept_as_a_reading_not_discarded():
    """The old gate rewrote this to `uncertain`, which is why nothing was ever excluded.

    A search-page body is `source_unknown` on every cold day. Refusing to store the screen's
    reading there does not make the system careful, it makes it unable to ever say no.
    """
    row = {
        "record_id": "github:pull:r:1",
        "title": "[Docs] typo",
        "material_state": "source_unknown",
        "segments": [
            {
                "id": "s01",
                "kind": "change",
                "text": "Fix a typo in the README install section.",
                "start": 0,
                "end": 40,
                "sha256": "0" * 64,
            }
        ],
    }
    checked = planning.validate_screen(
        [row],
        [
            {
                "record_id": row["record_id"],
                "verdict": "irrelevant",
                "reason": "仅改文档",
                "citations": [{"segment": "s01", "quote": "Fix a typo"}],
            }
        ],
    )
    (answer,) = checked
    assert answer["verdict"] == "irrelevant", "the reading survives"
    assert answer["outcome"] == "likely", "but it is not yet a decision"
    assert answer["gap"] == "material_incomplete_for_exclusion"


def test_an_exclusion_on_proven_material_is_a_decision():
    row = {
        "record_id": "github:pull:r:2",
        "title": "[Docs] typo",
        "material_state": "complete",
        "segments": [
            {
                "id": "s01",
                "kind": "change",
                "text": "## Changed files (1)\n\n- docs/README.md (modified, +1 -1)",
                "start": 0,
                "end": 60,
                "sha256": "0" * 64,
            }
        ],
    }
    checked = planning.validate_screen(
        [row],
        [
            {
                "record_id": row["record_id"],
                "verdict": "irrelevant",
                "reason": "仅改文档",
                "citations": [{"segment": "s01", "quote": "docs/README.md"}],
            }
        ],
    )
    assert checked[0]["outcome"] == "judged"


def test_a_forged_citation_on_thin_material_still_costs_the_reading():
    row = {
        "record_id": "github:pull:r:3",
        "title": "PR",
        "material_state": "source_unknown",
        "segments": [
            {
                "id": "s01",
                "kind": "change",
                "text": "Nothing about files here.",
                "start": 0,
                "end": 25,
                "sha256": "0" * 64,
            }
        ],
    }
    checked = planning.validate_screen(
        [row],
        [
            {
                "record_id": row["record_id"],
                "verdict": "irrelevant",
                "reason": "无关",
                "citations": [{"segment": "s01", "quote": "a sentence nobody wrote"}],
            }
        ],
    )
    assert checked[0]["verdict"] == "irrelevant"
    assert checked[0]["outcome"] == "likely"
    assert checked[0]["gap"].startswith("citation_invalid")


# --- what qualifies -----------------------------------------------------------


def test_a_likely_exclusion_and_any_judged_doubt_are_reviewed():
    base = {"record_id": "github:pull:r:1"}
    assert needs_review({**base, "verdict": "irrelevant", "outcome": "likely"})
    assert needs_review(
        {
            **base,
            "verdict": "uncertain",
            "outcome": "judged",
            "gap": "material_incomplete_for_exclusion",
        }
    )
    # The gap is free text, and the first real run produced exactly this kind of sentence.
    # Routing on a fixed vocabulary of four strings sent these rows straight past the review.
    assert needs_review(
        {
            **base,
            "verdict": "uncertain",
            "outcome": "judged",
            "gap": "缺少具体改动内容：shim 层修改了哪些函数，是否影响 kernel 执行路径",
        }
    )
    # Relevant already passes; re-reading it is a second opinion, not material.
    assert not needs_review({**base, "verdict": "relevant", "outcome": "judged"})
    # A verified exclusion is settled.
    assert not needs_review({**base, "verdict": "irrelevant", "outcome": "judged"})
    # A call that never returned is not fixed by fetching more text.
    assert not needs_review(
        {
            **base,
            "verdict": "uncertain",
            "outcome": "failed",
            "gap": "screening_failed:HarnessError",
        }
    )


def test_record_ids_split_without_losing_the_repository():
    assert split_record_id("github:pull:vllm-project/vllm:123") == ("vllm-project/vllm", 123)


def test_the_review_document_puts_the_listing_in_the_same_coordinates_as_the_body():
    row = review_row(
        {"record_id": "github:pull:r:1", "number": 1, "title": "t"},
        DOCS_BODY,
        [DOCS_FILE],
        repository=REPO,
        complete=True,
    )
    from sage_vllm_daily.retrieval.github_normalize import combined_document

    document = combined_document(DOCS_BODY, [DOCS_FILE])
    for segment in row["segments"]:
        assert document[segment["start"] : segment["end"]] == segment["text"]
    assert row["material_state"] == "complete"
    assert any(segment["id"].startswith("f") for segment in row["segments"])


# --- the loop -----------------------------------------------------------------


def test_a_docs_pull_request_is_excluded_on_its_body_and_listing(tmp_path, monkeypatch):
    def decide(entry):
        if entry.get("material") == "detail+files":
            return verdict(entry, "irrelevant", reason="仅文档")
        return verdict(entry, "irrelevant", reason="看着像文档")

    install(monkeypatch, decide)
    day = Day([item()])
    request, plan, bundle = plan_and_collect(tmp_path, day)

    (receipt,) = request.sources[0].screening_receipts
    assert receipt.stage == "bounded_review"
    assert receipt.attempt == 2
    assert receipt.verdict == "irrelevant" and receipt.outcome == "judged"
    assert receipt.input_rule_version.endswith("+detail+files")
    assert receipt.citations, "an exclusion must carry the line it rests on"
    # One detail and one listing, both reused by the collection from the archive.
    assert day.count(lambda path: path.endswith("/pulls/1")) == 1
    assert day.count(lambda path: path.endswith("/files")) == 1
    assert day.count(lambda path: path.endswith("/timeline")) == 0
    assert bundle.records == []
    assert plan["selected_records"] == []


def test_a_docs_reading_is_overturned_when_the_listing_shows_a_kernel(tmp_path, monkeypatch):
    """The failure mode that matters most: excluding a real runtime optimisation."""

    def decide(entry):
        if entry.get("material") == "detail+files":
            if "kernel.cu" in " ".join(segment["text"] for segment in entry["segments"]):
                return verdict(
                    entry,
                    "relevant",
                    reason="清单里有算子文件",
                    object_="attention kernel",
                    action_="改 kernel 实现",
                )
            return verdict(entry, "irrelevant", reason="仅文档")
        return verdict(entry, "irrelevant", reason="标题像文档")

    install(monkeypatch, decide)
    day = Day([item()], files=[DOCS_FILE, KERNEL_FILE])
    request, plan, bundle = plan_and_collect(tmp_path, day)

    (receipt,) = request.sources[0].screening_receipts
    assert receipt.verdict == "relevant", "the listing outranks the body"
    assert receipt.stage == "bounded_review"
    assert plan["selected_records"] == [receipt.record_id]
    assert [record.record_id for record in bundle.records] == [receipt.record_id]


def test_an_incomplete_file_listing_cannot_support_an_exclusion(tmp_path, monkeypatch):
    def decide(entry):
        return verdict(entry, "irrelevant", reason="只改了 docs/")

    install(monkeypatch, decide)
    # The detail says five files changed; the listing has one. A one-file listing is not
    # evidence that the other four are absent, so it cannot prove the change is docs-only.
    day = Day([item()], files=[DOCS_FILE], changed_files=5)
    request, plan, _bundle = plan_and_collect(tmp_path, day)

    (receipt,) = request.sources[0].screening_receipts
    assert receipt.verdict == "irrelevant"
    assert receipt.outcome == "likely", "an incomplete listing cannot confirm an exclusion"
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


def test_a_pull_request_too_large_to_verify_is_kept_without_fetching_its_listing(
    tmp_path, monkeypatch
):
    def decide(entry):
        return verdict(entry, "irrelevant", reason="像文档")

    install(monkeypatch, decide)
    day = Day([item()], files=[DOCS_FILE], changed_files=900)
    request, plan, _bundle = plan_and_collect(tmp_path, day)

    (receipt,) = request.sources[0].screening_receipts
    assert day.count(lambda path: path.endswith("/files")) == 0
    assert plan["screening"]["review"]["errors"][receipt.record_id] == "scope_too_large"
    assert receipt.verdict == "irrelevant" and receipt.outcome == "likely"
    assert plan["selected_records"] == [receipt.record_id]


def test_the_budget_bounds_the_stage_and_leaves_the_rest_open(tmp_path, monkeypatch):
    def decide(entry):
        return verdict(entry, "irrelevant", reason="仅文档")

    install(monkeypatch, decide)
    day = Day([item(1), item(2), item(3)])
    # Each candidate costs two requests (detail and listing), so two requests verify one.
    request, plan, _bundle = plan_and_collect(tmp_path, day, review_requests=2)

    review = plan["screening"]["review"]
    assert review["considered"] == 3
    assert review["reviewed"] == 1
    assert review["exhausted"] == "requests"
    assert len(review["skipped"]) == 2
    receipts = {r["record_id"]: r for r in plan["receipts"]}
    assert sum(1 for r in receipts.values() if r["stage"] == "bounded_review") == 1
    # The unreviewed ones keep their initial reading and stay selected: budget exhaustion is
    # a pending state, never an exclusion.
    assert len(plan["selected_records"]) == 2


def test_a_relevant_verdict_is_not_sent_to_review(tmp_path, monkeypatch):
    def decide(entry):
        return verdict(
            entry, "relevant", reason="融合算子", object_="decode 循环", action_="合并下发"
        )

    install(monkeypatch, decide)
    day = Day([item(1, body=RUNTIME_BODY)])
    request, plan, bundle = plan_and_collect(tmp_path, day)

    assert plan["screening"]["review"]["considered"] == 0
    assert day.count(lambda path: path.endswith("/pulls/1")) == 1  # only the collection's
    assert [r.record_id for r in bundle.records] == ["github:pull:vllm-project/vllm:1"]


def test_a_model_failure_is_never_an_exclusion(tmp_path, monkeypatch):
    def decide(entry):
        raise planning.HarnessError("model down")

    install(monkeypatch, decide)
    request, plan, _bundle = plan_and_collect(tmp_path, Day([item()], files=[TESTS_FILE]))

    (receipt,) = request.sources[0].screening_receipts
    assert receipt.verdict == "uncertain" and receipt.outcome == "failed"
    assert plan["selected_records"] == [receipt.record_id]


def test_the_archived_material_carries_the_citation_and_replay_accepts_it(tmp_path, monkeypatch):
    def decide(entry):
        return verdict(entry, "irrelevant", reason="仅文档")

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
        return verdict(entry, "irrelevant", reason="仅文档")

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


def test_review_budget_reports_which_limit_stopped_it():
    budget = ReviewBudget(max_candidates=1, max_requests=5)
    assert budget.may_start() and budget.may_start() is False
    assert budget.exhausted == "candidates"
    other = ReviewBudget(max_candidates=5, max_requests=2)
    assert other.spend_requests(2) and other.spend_requests(1) is False
    assert other.exhausted == "requests"
    assert other.requests == 3, "the overshooting charge is still recorded, never hidden"
    uncapped = ReviewBudget()
    assert uncapped.max_candidates is None, "no count cap by default: a cap is a Top-N"


def test_time_is_checked_between_candidates_not_only_at_the_entrance():
    budget = ReviewBudget(max_requests=100, max_seconds=0.0)
    assert budget.may_start() is False
    assert budget.exhausted == "seconds"
    started = ReviewBudget(max_requests=100, max_seconds=60)
    assert started.spend_requests(0) is True, "a free operation does not trip the budget"
    started.max_seconds = 0.0
    assert started.spend_requests(1) is False
    assert started.exhausted == "seconds"


# --- what the material can prove ----------------------------------------------


def test_a_listing_that_cannot_be_checked_never_proves_completeness():
    """Every way of being unsure has to answer False.

    The earlier version answered True when the detail omitted ``changed_files`` — "nothing
    to check against" — which turned a missing count into permission to exclude.
    """
    from sage_vllm_daily.retrieval.github_normalize import files_complete

    one = [{"filename": "docs/a.md"}]
    assert files_complete(one, {"changed_files": 1}) is True
    assert files_complete(one, {}) is False, "a detail without the count proves nothing"
    assert files_complete(one, {"changed_files": None}) is False
    assert files_complete(one, {"changed_files": "1"}) is False
    assert files_complete(one, {"changed_files": -1}) is False
    assert files_complete(one, {"changed_files": True}) is False
    assert files_complete(one, {"changed_files": 2}) is False, "a missing file is not a match"
    assert files_complete(one, {"changed_files": 4000}) is False, "past the listing cap"


def test_repeated_pages_cannot_reach_the_declared_count():
    """Two rows for one file is one file. Counting rows let a gap hide behind a duplicate."""
    from sage_vllm_daily.retrieval.github_normalize import files_complete

    repeated = [{"filename": "docs/a.md"}, {"filename": "docs/a.md"}]
    assert files_complete(repeated, {"changed_files": 2}) is False


class PagedFiles(Day):
    """Serves the file listing one file per page, so the stage must paginate."""

    def __call__(self, request):
        if request.url.path.endswith("/files"):
            page = int(request.url.params.get("page") or 1)
            headers = {}
            if page < len(self.files):
                headers["link"] = (
                    f"<https://api.github.com{request.url.path}?per_page=100&page={page + 1}>;"
                    ' rel="next"'
                )
            self.calls.append(request.url.path)
            return httpx.Response(200, json=self.files[page - 1 : page], headers=headers)
        return super().__call__(request)


def test_pagination_is_charged_as_separate_requests(tmp_path, monkeypatch):
    install(monkeypatch, lambda entry: verdict(entry, "irrelevant", reason="仅文档"))
    day = PagedFiles([item()], files=[DOCS_FILE, KERNEL_FILE], changed_files=2)
    request, plan, _bundle = plan_and_collect(tmp_path, day)

    review = plan["screening"]["review"]
    # One detail plus two listing pages: the stage asked twice and paid three times.
    assert review["logical_operations"] == 1
    assert review["requests"] == 3, "an operation charge would have said two"
    assert review["cache_hits"] == 0
    assert plan["selected_records"] == [], "a complete listing still decides"


def test_review_budget_stops_before_an_extra_file_page(tmp_path, monkeypatch):
    """A logical files operation must not silently exceed the stage's HTTP cap."""
    install(monkeypatch, lambda entry: verdict(entry, "irrelevant", reason="仅文档"))
    files = [DOCS_FILE, {"filename": "docs/b.md"}, {"filename": "docs/c.md"}]
    day = PagedFiles([item()], files=files, changed_files=3)
    request, plan, _bundle = plan_and_collect(tmp_path, day, review_requests=2)

    review = plan["screening"]["review"]
    assert review["requests"] == 2, "the third file page must never be sent in review"
    assert review["exhausted"] == "requests"
    (receipt,) = request.sources[0].screening_receipts
    assert receipt.excludes is False
    assert plan["selected_records"] == [receipt.record_id]


class RetryingFilePage(Day):
    """A transient HTTP failure should spend an attempt, not bypass the stage limit."""

    def __call__(self, request):
        if request.url.path.endswith("/files"):
            self.calls.append(request.url.path)
            return httpx.Response(503, json={"message": "retryable"})
        return super().__call__(request)


def test_review_budget_stops_before_retry_attempt(tmp_path, monkeypatch):
    install(monkeypatch, lambda entry: verdict(entry, "irrelevant", reason="仅文档"))
    day = RetryingFilePage([item()])
    request, plan, _bundle = plan_and_collect(tmp_path, day, review_requests=2)

    review = plan["screening"]["review"]
    assert review["requests"] == 2, "detail + one failed page, no additional retry"
    assert review["exhausted"] == "requests"
    (receipt,) = request.sources[0].screening_receipts
    assert receipt.excludes is False
    assert plan["selected_records"] == [receipt.record_id]


def test_cache_reads_are_counted_separately_from_requests():
    """A response served from the archive costs no request, and the report must say so."""
    from types import SimpleNamespace

    from sage_vllm_daily.operators.search.bounded_review import _settle

    responses = [
        SimpleNamespace(origin="cache"),
        SimpleNamespace(origin="network"),
        SimpleNamespace(origin="cache"),
    ]
    collector = SimpleNamespace(http=SimpleNamespace(responses=responses))
    budget = ReviewBudget(max_requests=10)
    assert _settle(collector, 0, budget) is True
    assert budget.requests == 1
    assert budget.cache_hits == 2


def test_a_second_pass_over_the_same_day_needs_no_review(tmp_path, monkeypatch):
    """Once the detail is archived, the first pass can certify completeness itself.

    This is why the review is bounded and not repeated: the second run of the same day
    pays neither a request nor a model call to reach the same decision.
    """
    install(monkeypatch, lambda entry: verdict(entry, "irrelevant", reason="仅文档"))
    day = Day([item()])
    request, _plan, _bundle = plan_and_collect(tmp_path, day)

    again = request.model_copy(deep=True)
    again.sources[0].screening_receipts = []
    with httpx.Client(transport=httpx.MockTransport(day)) as client:
        _request, second = planning.prepare_daily_collection(
            again,
            tmp_path / "plan",
            config=ModelConfig("https://offline.invalid/v1", "fixture"),
            client=client,
        )

    assert second["screening"]["review"] is None or second["screening"]["review"]["requests"] == 0
    assert second["selected_records"] == [], "the same exclusion, without paying for it twice"
    assert second["screening"]["material_states"] == {"complete": 1}


def test_a_likely_reading_is_never_a_policy_exclusion(tmp_path, monkeypatch):
    """The ledger, the collector policy and the report all read `excludes`, not the verdict.

    A reading is reported as what the screen said and simultaneously kept; the moment one
    layer reads `verdict == "irrelevant"` on its own, the three stop agreeing about the same
    candidate and the report loses a pull request it never decided to drop.
    """
    install(monkeypatch, lambda entry: verdict(entry, "irrelevant", reason="只改了 docs/"))
    day = Day([item()], files=[DOCS_FILE], changed_files=5)
    request, plan, bundle = plan_and_collect(tmp_path, day)

    (receipt,) = request.sources[0].screening_receipts
    assert receipt.verdict == "irrelevant" and receipt.outcome == "likely"
    assert receipt.excludes is False
    assert receipt.record_id in plan["selected_records"]

    ledger = build_ledger(bundle, tmp_path / "collect")
    (entry,) = [e for e in ledger.entries if e.number == 1]
    assert entry.disposition == "retained", "a reading is not an exclusion"
    assert entry.screening == "irrelevant", "the reading itself is still reported"
