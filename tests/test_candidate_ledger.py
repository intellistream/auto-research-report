"""S2: the candidate ledger — one row per search candidate, verified by the archive.

Every assertion here is about accounting, not about relevance. The question is narrow and
answerable: after a merged-scope collection, can a reviewer name the fate of *every* pull
request the search pages mentioned, and can the archive prove the ledger was not edited?

Nothing in this file claims a recall improvement; screening quality is Issue #38 S4/S5.
"""

import hashlib
import json
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from sage_vllm_daily.retrieval.candidate_ledger import (
    DATE_STATES,
    DISPOSITIONS,
    SCREENING,
    CandidateEntry,
    build,
    read_ledger,
)
from sage_vllm_daily.retrieval.contracts import (
    Budget,
    GitHubSource,
    RetrievalRequest,
    ScreeningReceipt,
    Window,
)
from sage_vllm_daily.retrieval.github import collect_github
from sage_vllm_daily.retrieval.storage import LEDGER_FILE, replay_collection, save_collection

DAY = date(2026, 11, 3)
NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)
REPO = "vllm-project/vllm"
ASCEND = "vllm-project/vllm-ascend"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "github"


def item(number, merged_at="2026-11-03T08:00:00Z", title=None):
    return {
        "number": number,
        "title": title or f"PR {number}",
        "pull_request": {"merged_at": merged_at},
    }


def detail(number, merged_at="2026-11-03T08:00:00Z", repository=REPO):
    return {
        "number": number,
        "node_id": f"PR_{number}",
        "title": f"PR {number}",
        "body": "",
        "html_url": f"https://github.com/{repository}/pull/{number}",
        "user": {"login": "dev"},
        "draft": False,
        "state": "closed",
        "merged_at": merged_at,
        "closed_at": merged_at,
        "created_at": "2026-11-02T01:00:00Z",
        "updated_at": merged_at,
        "labels": [],
        "head": {"sha": "a" * 40},
        "base": {"sha": "b" * 40},
    }


class Day:
    """Search pages and pull details keyed by repository, so a test can lie per PR."""

    def __init__(self, pages=None, details=None):
        self.pages = pages or {}
        self.details = details or {}
        self.searches = []
        self.pulls = []

    def __call__(self, request):
        url = request.url
        if url.path == "/search/issues":
            query = url.params["q"]
            repository = next(repo for repo in (REPO, ASCEND) if repo in query)
            page = int(url.params.get("page", 1))
            self.searches.append((repository, page))
            headers = {}
            if (repository, page + 1) in self.pages:
                headers["link"] = (
                    f"<https://api.github.com/search/issues?q={query}&per_page=100"
                    f'&page={page + 1}>; rel="next"'
                )
            numbers = {
                number
                for (repo, _), items in self.pages.items()
                if repo == repository
                for number in (row["number"] for row in items)
            }
            total = len(numbers)
            return httpx.Response(
                200,
                json={
                    "total_count": total,
                    "incomplete_results": False,
                    "items": self.pages.get((repository, page), []),
                },
                headers=headers,
            )
        if "/pulls/" in url.path and url.path.rsplit("/", 1)[-1].isdigit():
            repository = url.path.split("/repos/", 1)[1].rsplit("/pulls/", 1)[0]
            number = int(url.path.rsplit("/", 1)[-1])
            self.pulls.append((repository, number))
            payload = self.details.get((repository, number))
            return httpx.Response(200, json=payload) if payload else httpx.Response(404, json={})
        return httpx.Response(200, json=[])


def collect(tmp_path, day, *, budget=None, repositories=(REPO,), **source):
    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=list(repositories), discovery_scope="merged", **source)],
        budget=budget or Budget(max_requests=200, max_pages=100, max_records=100),
    )
    staging = tmp_path / "staging"
    with httpx.Client(transport=httpx.MockTransport(day)) as client:
        bundle = collect_github(
            request, staging, client=client, now=lambda: NOW, sleep=lambda _: None
        )
    return bundle, build(bundle, staging), staging


def by_number(ledger):
    return {entry.number: entry for entry in ledger.entries}


# --- one row per candidate, whatever happened to it ---------------------------


def test_every_search_hit_gets_exactly_one_row(tmp_path):
    day = Day(
        pages={(REPO, 1): [item(1), item(2, "2026-11-05T08:00:00Z"), item(3)]},
        details={
            (REPO, 1): detail(1),
            (REPO, 3): detail(3, "2026-11-05T08:00:00Z"),
        },
    )
    _, ledger, _ = collect(tmp_path, day)
    rows = by_number(ledger)

    assert len(ledger.entries) == 3
    assert set(rows) == {1, 2, 3}
    assert len({entry.record_id for entry in ledger.entries}) == 3
    # 1 merged in window; 2 was dated outside by the index and never fetched; 3 was
    # admitted by the index and rejected by its detail.
    assert rows[1].date_state == "confirmed_in"
    assert rows[2].date_state == "index_only_out"
    assert rows[3].date_state == "confirmed_out"
    assert rows[3].date_conflict is True
    for axis, closed in (
        ("date_states", DATE_STATES),
        ("dispositions", DISPOSITIONS),
        ("screening", SCREENING),
    ):
        counts = getattr(ledger, axis)
        assert tuple(counts) == closed
        assert sum(counts.values()) == len(ledger.entries)


def test_a_duplicate_hit_collapses_to_one_row_with_every_source_page(tmp_path):
    day = Day(
        pages={(REPO, 1): [item(1)], (REPO, 2): [item(1)]},
        details={(REPO, 1): detail(1)},
    )
    _, ledger, _ = collect(tmp_path, day)
    (entry,) = ledger.entries
    assert entry.record_id == f"github:pull:{REPO}:1"
    assert len(entry.index_response_ids) == 2, "both pages are named as sources"
    assert ledger.date_states["confirmed_in"] == 1


def test_two_repositories_may_use_the_same_number(tmp_path):
    day = Day(
        pages={(REPO, 1): [item(7)], (ASCEND, 1): [item(7)]},
        details={
            (REPO, 7): detail(7),
            (ASCEND, 7): detail(7, repository=ASCEND),
        },
    )
    _, ledger, _ = collect(tmp_path, day, repositories=(REPO, ASCEND))
    assert {entry.record_id for entry in ledger.entries} == {
        f"github:pull:{REPO}:7",
        f"github:pull:{ASCEND}:7",
    }


def test_one_conflicting_hit_keeps_the_candidate(tmp_path):
    """Index lag must not exclude a candidate: two hits disagreeing means 'ask the detail'."""
    day = Day(
        pages={
            (REPO, 1): [item(1, "2026-11-05T08:00:00Z")],
            (REPO, 2): [item(1, "2026-11-03T08:00:00Z")],
        },
        details={(REPO, 1): detail(1)},
    )
    _, ledger, _ = collect(tmp_path, day)
    (entry,) = ledger.entries
    assert entry.index_conflict is True
    assert entry.date_state == "confirmed_in", "the detail decides, not the noisier hit"


# --- index observation is not a proof ----------------------------------------


def test_an_index_exclusion_is_not_reported_as_a_verified_one(tmp_path):
    day = Day(pages={(REPO, 1): [item(1, "2026-11-05T08:00:00Z")]})
    _, ledger, _ = collect(tmp_path, day)
    (entry,) = ledger.entries
    assert entry.index_date == "out"
    assert entry.detail_date == "absent"
    assert entry.date_state == "index_only_out"
    assert entry.disposition == "index_out_unverified"
    assert ledger.date_states["confirmed_out"] == 0, "no detail ever proved this exclusion"
    assert any("not counted as verified exclusions" in note for note in ledger.notes)
    # The cost filter still applies: no detail request was spent on a candidate the index
    # dated outside. Recording the row must not turn into paying for every candidate.
    assert day.pulls == []


def test_an_index_admission_is_not_a_confirmed_merge(tmp_path):
    """Index says inside the window, no detail was fetched: not a confirmed merge."""
    day = Day(
        pages={(REPO, 1): [item(1), item(2), item(3)]},
        details={(REPO, n): detail(n) for n in (1, 2, 3)},
    )
    bundle, ledger, _ = collect(
        tmp_path, day, budget=Budget(max_requests=200, max_pages=100, max_records=1)
    )
    # Selection order is the collector's business; the accounting must not depend on it.
    stopped = [entry for entry in ledger.entries if entry.budget_stopped]
    assert len(stopped) == 2
    assert {entry.detail_date for entry in stopped} == {"absent", "in"}, (
        "one candidate lost its detail, the other lost only its fan-out"
    )
    never_read = next(entry for entry in stopped if entry.detail_date == "absent")
    assert never_read.date_state == "index_only_in"
    assert never_read.index_date == "in"
    assert never_read.disposition == "budget_stopped"
    # Exactly one candidate completed.
    assert [entry.budget_stopped for entry in ledger.entries].count(False) == 1
    assert ledger.date_states["confirmed_in"] == 2
    assert ledger.dispositions["budget_stopped"] == 2
    # `complete_merge_discovery` keeps its #34 meaning: discovery complete, details may not be.
    assert bundle.complete_merge_discovery is True


# --- failures are not verdicts ------------------------------------------------


def test_a_detail_for_another_pull_request_is_a_failure(tmp_path):
    day = Day(pages={(REPO, 1): [item(1)]}, details={(REPO, 1): detail(2)})
    bundle, ledger, _ = collect(tmp_path, day)
    (entry,) = ledger.entries
    assert entry.failure == "detail_identity_mismatch"
    assert entry.disposition == "failed"
    assert entry.screening == "not_screened", "a failure must never read as a judgement"
    assert entry.date_state == "unresolved"
    (failure,) = bundle.failures
    assert failure.response_id == entry.failure_response_id


def test_an_unmergeable_timestamp_is_a_failure_not_an_exclusion(tmp_path):
    day = Day(pages={(REPO, 1): [item(1)]}, details={(REPO, 1): detail(1, merged_at=None)})
    _, ledger, _ = collect(tmp_path, day)
    (entry,) = ledger.entries
    assert entry.detail_date == "unmerged"
    assert entry.failure == "invalid_merged_at"
    assert entry.disposition == "failed"
    assert entry.date_state == "unresolved"


def test_a_budget_stop_leaves_candidates_unresolved_not_failed(tmp_path):
    day = Day(
        pages={(REPO, 1): [item(1), item(2), item(3)]},
        details={(REPO, n): detail(n) for n in (1, 2, 3)},
    )
    bundle, ledger, _ = collect(
        tmp_path, day, budget=Budget(max_requests=200, max_pages=100, max_records=1)
    )
    assert ledger.budget_truncated is True
    stopped = [entry for entry in ledger.entries if entry.budget_stopped]
    assert len(stopped) == 2, "the candidates behind the stop must say so"
    assert all(entry.failure is None for entry in stopped), "truncation is not a failure"
    assert {entry.disposition for entry in stopped} == {"budget_stopped"}
    assert any(failure.code == "record_budget" for failure in bundle.failures)
    assert any("unresolved, not failed" in note for note in ledger.notes)


def test_an_unreadable_search_page_is_declared_not_hidden(tmp_path):
    day = Day(pages={(REPO, 1): [item(1)]}, details={(REPO, 1): detail(1)})
    bundle, ledger, staging = collect(tmp_path, day)
    assert ledger.discovery_complete is True

    search = next(raw for raw in bundle.raw_responses if "/search/issues" in str(raw.url))
    (staging / "raw/sha256" / f"{search.body_sha256}.json").unlink()

    degraded = build(bundle, staging)
    assert degraded.discovery_complete is False
    assert degraded.unreadable_responses == [search.response_id]
    assert degraded.entries == [], "a ledger must not pretend a page it cannot read had none"


# --- the archive verifies the ledger -----------------------------------------


def test_the_archive_carries_and_re_derives_its_ledger(tmp_path):
    day = Day(
        pages={(REPO, 1): [item(1), item(2, "2026-11-05T08:00:00Z")]},
        details={(REPO, 1): detail(1)},
    )
    bundle, ledger, staging = collect(tmp_path, day)
    saved = save_collection(bundle, staging, tmp_path / "saved")

    manifest = json.loads((saved / "manifest.json").read_text(encoding="utf-8"))
    assert LEDGER_FILE in manifest["files"]
    assert manifest["candidate_ledger"]["entries"] == 2
    assert manifest["candidate_ledger"]["date_states"] == ledger.date_states
    # Derived from the archive alone: no staging directory, no collector state.
    assert read_ledger(saved / LEDGER_FILE) == build(bundle, saved)
    assert replay_collection(saved) == bundle


def _rewrite_ledger(directory, mutate):
    """Edit the ledger, its manifest summary and its manifest hash.

    Everything a reader can check *without* re-reading the evidence is repaired on purpose,
    so the test proves the derivation check is doing the work rather than a format check.
    """
    path = directory / LEDGER_FILE
    manifest_path = directory / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    mutate(data, manifest)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    manifest["files"][LEDGER_FILE] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _drop_one_entry(data, manifest):
    """Remove a candidate *and* repair every count that a reader could check."""
    entry = data["entries"].pop()
    for axis, key in (
        ("date_states", entry["date_state"]),
        ("dispositions", entry["disposition"]),
        ("screening", entry["screening"]),
    ):
        data[axis][key] -= 1
    manifest["candidate_ledger"]["entries"] -= 1


def test_replay_detects_a_dropped_candidate_even_with_a_repaired_hash(tmp_path):
    day = Day(pages={(REPO, 1): [item(1), item(2)]}, details={(REPO, n): detail(n) for n in (1, 2)})
    bundle, _, staging = collect(tmp_path, day)
    saved = save_collection(bundle, staging, tmp_path / "saved")
    assert len(json.loads((saved / LEDGER_FILE).read_text(encoding="utf-8"))["entries"]) == 2

    # The edited ledger is internally consistent: it validates, its counts conserve, and
    # its manifest hash matches. Only re-derivation from the search pages notices.
    _rewrite_ledger(saved, _drop_one_entry)
    assert len(read_ledger(saved / LEDGER_FILE).entries) == 1
    with pytest.raises(ValueError, match="Candidate ledger disagrees"):
        replay_collection(saved)


def test_replay_detects_a_rewritten_row(tmp_path):
    day = Day(pages={(REPO, 1): [item(1)]}, details={(REPO, 1): detail(1)})
    bundle, _, staging = collect(tmp_path, day)
    saved = save_collection(bundle, staging, tmp_path / "saved")

    # A field the derivation can disagree about without breaking the row's own invariants.
    _rewrite_ledger(saved, lambda data, manifest: data["entries"][0].update(title="a better story"))
    with pytest.raises(ValueError, match="Candidate ledger disagrees"):
        replay_collection(saved)


def test_a_hand_edited_row_is_rejected_before_it_can_be_replayed(tmp_path):
    """The model re-derives disposition from the axes, so a flattering edit cannot exist."""
    with pytest.raises(ValidationError, match="date_state"):
        CandidateEntry(
            record_id=f"github:pull:{REPO}:1",
            repository=REPO,
            number=1,
            url=f"https://github.com/{REPO}/pull/1",
            index_date="in",
            detail_date="absent",
            date_state="confirmed_in",
            disposition="retained",
        )
    with pytest.raises(ValidationError, match="disposition"):
        CandidateEntry(
            record_id=f"github:pull:{REPO}:1",
            repository=REPO,
            number=1,
            url=f"https://github.com/{REPO}/pull/1",
            index_date="out",
            detail_date="absent",
            date_state="index_only_out",
            disposition="confirmed_out",
        )


def test_an_activity_archive_gets_an_empty_ledger_not_a_guess(tmp_path):
    day = Day(pages={(REPO, 1): [item(1, "2026-11-03T08:00:00Z")]})
    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=[REPO])],
        budget=Budget(max_requests=200),
    )
    staging = tmp_path / "staging"
    with httpx.Client(transport=httpx.MockTransport(day)) as client:
        bundle = collect_github(
            request, staging, client=client, now=lambda: NOW, sleep=lambda _: None
        )
    ledger = build(bundle, staging)
    assert ledger.scope == "activity"
    assert ledger.entries == []
    assert ledger.notes
    saved = save_collection(bundle, staging, tmp_path / "saved")
    assert replay_collection(saved) == bundle


# --- the captured day --------------------------------------------------------


@pytest.mark.parametrize(
    "repository,filename,expected",
    [
        (REPO, "candidates-20261103.json", 100),
        (ASCEND, "candidates-20261103-ascend.json", 53),
    ],
)
def test_the_captured_day_is_fully_accounted_for(tmp_path, repository, filename, expected):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from github_day import FrozenDay

    payload = json.loads((FIXTURES / filename).read_text(encoding="utf-8"))
    day = FrozenDay(payload)
    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=[repository], discovery_scope="merged")],
        budget=Budget(max_requests=4000, max_pages=2000, max_records=2000),
    )
    staging = tmp_path / "staging"
    with httpx.Client(transport=httpx.MockTransport(day)) as client:
        bundle = collect_github(
            request, staging, client=client, now=lambda: NOW, sleep=lambda _: None
        )
    ledger = build(bundle, staging)

    assert len(ledger.entries) == expected
    assert sum(ledger.date_states.values()) == expected
    assert sum(ledger.dispositions.values()) == expected
    assert ledger.date_states["confirmed_in"] == len(bundle.records)
    # Every captured merge is either a record or an explicit, counted non-admission.
    assert (
        ledger.date_states["confirmed_in"]
        + ledger.date_states["index_only_out"]
        + ledger.date_states["confirmed_out"]
        + ledger.date_states["index_only_in"]
        + ledger.date_states["unresolved"]
        == expected
    )


# --- S3: the ledger's own completeness claims ---------------------------------


def test_discovery_is_incomplete_when_a_configured_repository_was_never_swept(tmp_path):
    """A repository nobody queried leaves candidates no per-query status can report."""
    day = Day(pages={(REPO, 1): [item(1)]}, details={(REPO, 1): detail(1)})
    bundle, ledger, staging = collect(tmp_path, day)
    assert ledger.discovery_complete is True

    # Ask for the second repository after the fact: the archive cannot satisfy it.
    widened = bundle.model_copy(deep=True)
    widened.request.sources[0].repositories.append(ASCEND)
    assert build(widened, staging).discovery_complete is False


def test_a_new_archive_must_carry_its_ledger_and_its_manifest_entry(tmp_path):
    day = Day(pages={(REPO, 1): [item(1)]}, details={(REPO, 1): detail(1)})
    bundle, _, staging = collect(tmp_path, day)
    saved = save_collection(bundle, staging, tmp_path / "saved")

    (saved / LEDGER_FILE).unlink()
    # The manifest's own path check fires first; either way the archive is refused rather
    # than silently read as one that predates the ledger.
    with pytest.raises(ValueError, match="Invalid manifest path|disagree about the ledger"):
        replay_collection(saved)


def test_deleting_the_manifest_entry_does_not_downgrade_an_archive_to_legacy(tmp_path):
    """The file and its declaration leave together, or neither does."""
    day = Day(pages={(REPO, 1): [item(1)]}, details={(REPO, 1): detail(1)})
    bundle, _, staging = collect(tmp_path, day)
    saved = save_collection(bundle, staging, tmp_path / "saved")

    manifest_path = saved / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"].pop(LEDGER_FILE)
    manifest.pop("candidate_ledger")
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="disagree about the candidate ledger"):
        replay_collection(saved)


def test_a_failed_irrelevant_answer_keeps_the_selected_candidate(tmp_path):
    """An unverified model answer cannot contradict the collector's retained set."""
    rid = f"github:pull:{REPO}:1"
    day = Day(
        pages={(REPO, 1): [item(1)]},
        details={(REPO, 1): detail(1)},
    )
    receipt = ScreeningReceipt(
        record_id=rid,
        verdict="irrelevant",
        reason="The model's citation was invalid",
        outcome="failed",
        input_sha256="0" * 64,
        policy_version="model-screen-v2",
    )
    bundle, ledger, _ = collect(
        tmp_path,
        day,
        candidate_policy="selected-v1",
        selected_records=[rid],
        screening_receipts=[receipt],
    )
    (entry,) = ledger.entries
    assert bundle.request.sources[0].selected_records == [rid]
    assert entry.screening == "irrelevant"
    assert entry.policy == "selected"
    assert entry.date_state == "confirmed_in"
    assert entry.disposition == "retained", "a failed screen may not erase a selected PR"


def test_discovery_complete_obeys_source_outcome_coverage(tmp_path):
    day = Day(
        pages={(REPO, 1): [item(1)]},
        details={(REPO, 1): detail(1)},
    )
    bundle, ledger, staging = collect(tmp_path, day)
    assert ledger.discovery_complete
    outcome = next(o for o in bundle.source_outcomes if o.source_type == "github")
    assert outcome.completed_scopes == outcome.planned_scopes
    outcome.completed_scopes = 0
    assert not bundle.complete_merge_discovery
    assert not build(bundle, staging).discovery_complete


@pytest.mark.parametrize("input_rule", ["screen-input-v1", "screen-input-v2"])
def test_ledger_rejects_citation_forged_against_search_source(tmp_path, input_rule):
    rid = f"github:pull:{REPO}:1"
    source_item = item(1)
    source_item["body"] = "Change the inference scheduler to avoid synchronization."
    fake_quote = "Only documentation changed."
    receipt = ScreeningReceipt(
        record_id=rid,
        verdict="relevant",
        reason="Claimed optimization",
        outcome="judged",
        input_sha256="0" * 64,
        policy_version="model-screen-v2",
        input_rule_version=input_rule,
        citations=[
            {
                "segment_id": "s1",
                "quote": fake_quote,
                "start": 0,
                "end": len(fake_quote),
                "sha256": hashlib.sha256(fake_quote.encode()).hexdigest(),
            }
        ],
    )
    day = Day(
        pages={(REPO, 1): [source_item]},
        details={(REPO, 1): detail(1)},
    )
    with pytest.raises(ValueError, match="Screening citation not found"):
        collect(
            tmp_path,
            day,
            candidate_policy="selected-v1",
            selected_records=[rid],
            screening_receipts=[receipt],
        )
