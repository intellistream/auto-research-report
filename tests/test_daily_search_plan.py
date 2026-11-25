from datetime import date

import httpx
import pytest
from test_github_retrieval import NOW, REPO, collect, pr, request


def test_reuse_preserves_bytes_time_and_fetches_only_missing_endpoint(tmp_path):
    from sage_vllm_daily.retrieval.github import collect_github
    from sage_vllm_daily.retrieval.replay_github import replay_github

    old = tmp_path / "old"
    original = collect(old)
    calls = []

    def respond(req):
        calls.append(str(req.url))
        raise AssertionError("already archived response must not be downloaded")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = collect_github(
            request(), tmp_path / "new", client=client, now=lambda: NOW, reuse_roots=[old]
        )
    assert not calls
    assert result.status == "complete"
    assert all(r.origin == "cache" and r.reused_at == NOW for r in result.raw_responses)
    assert [r.body_sha256 for r in result.raw_responses] == [
        r.body_sha256 for r in original.raw_responses
    ]
    assert [r.captured_at for r in result.raw_responses] == [
        r.captured_at for r in original.raw_responses
    ]
    assert result.statistics["requests"] == 0
    assert replay_github(result, tmp_path / "new").records == result.records


def test_scope_boundary_and_later_updated_do_not_prove_daily_membership():
    from sage_vllm_daily.operators.search.planning import date_scope
    from sage_vllm_daily.retrieval.contracts import Window

    w = Window.for_day(date(2026, 10, 24))
    x = pr()
    assert date_scope(x, w)["status"] == "confirmed"
    x.update(created_at="2026-10-01T00:00:00Z", closed_at=None, merged_at=None)
    assert date_scope(x, w)["status"] == "uncertain"
    x["created_at"] = "2026-10-24T16:00:00Z"
    assert date_scope(x, w)["status"] == "outside"


def test_reuse_only_downloads_missing_review_page(tmp_path):
    import json

    from sage_vllm_daily.retrieval.github import collect_github

    old = tmp_path / "old"
    collect(old)
    index = old / "raw/index.jsonl"
    records = [json.loads(line) for line in index.read_text(encoding="utf-8").splitlines()]
    index.write_text(
        "".join(json.dumps(r) + "\n" for r in records if "/reviews?" not in r["url"]),
        encoding="utf-8",
    )
    calls = []

    def respond(req):
        calls.append(req.url.path)
        assert req.url.path == f"/repos/{REPO}/pulls/1/reviews"
        return httpx.Response(200, json=[])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = collect_github(
            request(), tmp_path / "new", client=client, now=lambda: NOW, reuse_roots=[old]
        )
    assert calls == [f"/repos/{REPO}/pulls/1/reviews"]
    assert result.status == "complete"
    assert result.statistics["requests"] == 1


def test_corrupt_reused_blob_is_rejected_without_network(tmp_path):
    from sage_vllm_daily.retrieval.reuse import ResponseArchive

    old = tmp_path / "old"
    bundle = collect(old)
    raw = bundle.raw_responses[0]
    (old / "raw/sha256" / f"{raw.body_sha256}.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256"):
        ResponseArchive([old]).read(raw.url)


def test_date_then_screen_then_details_and_replay(tmp_path):
    from sage_vllm_daily.operators.search.planning import prepare_daily_collection
    from sage_vllm_daily.retrieval.github import collect_github
    from sage_vllm_daily.retrieval.replay_github import replay_github

    items = [
        dict(pr(i), title=t) for i, t in enumerate(("Speed up cache", "Docs change", "future"), 1)
    ]
    items[2]["created_at"] = "2026-10-25T00:00:00Z"
    seen = []

    def respond(req):
        seen.append(req.url.path)
        if req.url.path == "/search/issues":
            return httpx.Response(
                200, json=dict(total_count=3, incomplete_results=False, items=items)
            )
        if req.url.path.endswith("/pulls/1"):
            return httpx.Response(200, json=items[0])
        if req.url.path.endswith("/pulls/2") or req.url.path.endswith("/pulls/3"):
            raise AssertionError("excluded PR fetched")
        return httpx.Response(200, json=[])

    def screen(rows):
        assert [r["number"] for r in rows] == [1, 2]
        assert all(p == "/search/issues" for p in seen)
        return [
            {
                "record_id": r["record_id"],
                "verdict": "relevant" if r["number"] == 1 else "irrelevant",
                "reason": "fixture",
            }
            for r in rows
        ]

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        req, plan = prepare_daily_collection(
            request(), tmp_path / "plan", screen=screen, client=client, now=lambda: NOW
        )
        result = collect_github(
            req,
            tmp_path / "collected",
            client=client,
            now=lambda: NOW,
            reuse_roots=[tmp_path / "plan"],
        )
    assert plan["selected_records"] == [f"github:pull:{REPO}:1"]
    assert [receipt.record_id for receipt in req.sources[0].screening_receipts] == [
        f"github:pull:{REPO}:1",
        f"github:pull:{REPO}:2",
    ]
    assert [receipt.verdict for receipt in req.sources[0].screening_receipts] == [
        "relevant",
        "irrelevant",
    ]
    assert plan["screening"]["policy_version"] == "custom-screen-v1"
    assert len(plan["receipts"]) == 2
    assert len(result.records) == 1
    replayed = replay_github(result, tmp_path / "collected")
    assert replayed.discoveries == result.discoveries
    assert result.request.sources[0].screening_receipts == req.sources[0].screening_receipts
    from sage_vllm_daily.operators.search.events import SearchEvents

    prepared = SearchEvents(result, date(2026, 10, 24)).execute()
    assert [(receipt.record_id, receipt.verdict) for receipt in prepared["screening"]] == [
        (f"github:pull:{REPO}:1", "relevant")
    ]
    from sage_vllm_daily.agents import HarnessError
    from sage_vllm_daily.contracts.stages import PreparedInput
    from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
    from sage_vllm_daily.schemas import Analysis, EvidenceCard, LoopGuardConfig

    handed_off = PreparedInput.from_batch(prepared)
    seen_screening = []

    class Agent:
        def __init__(self, *args, **kwargs):
            pass

        def analyze(self, event, evidence, *, body_fallback, screening):
            seen_screening.append(screening)
            quotes = [evidence[0].text[:20]] if evidence else []
            return EvidenceCard(
                event=event,
                evidence_items=list(evidence),
                analysis_source="fixture",
                analysis=Analysis(
                    relevant=bool(quotes),
                    relevance_reason="按已交接材料判断。",
                    category="kv_cache",
                    problem="缓存路径存在重复工作。",
                    mechanism="复用已有缓存结果。",
                    evidence_level="proposal",
                    performance_summary=None,
                    limitations=["尚无量化结果"],
                    evidence_quotes=quotes,
                ),
            )

    guard = LoopGuardConfig(
        max_tokens_per_card=20000, max_tool_calls_per_card=16, max_seconds_per_card=900
    )
    analyzed = AnalyzeEvents(None, None, guard, agent_factory=Agent).execute(
        handed_off.apply_to({})
    )
    assert {card.card_id for card in analyzed["cards"]} == handed_off.analysis_ids()
    assert [(row.status, row.event_id) for row in analyzed["analysis_receipts"]] == [
        ("succeeded", f"github:pull:{REPO}:1")
    ]
    assert seen_screening == [handed_off.screening[0].model_dump(mode="json")]

    class BrokenAgent(Agent):
        def analyze(self, *args, **kwargs):
            raise HarnessError("synthetic analysis failure")

    failed = AnalyzeEvents(
        None,
        None,
        guard,
        agent_factory=BrokenAgent,
        continue_analysis_failures=True,
    ).execute(handed_off.apply_to({}))
    assert not failed["cards"]
    assert failed["analysis_receipts"][0].status == "failed"
    assert failed["analysis_receipts"][0].retryable is True
    assert len([p for p in seen if p == "/search/issues"]) == 4
    assert any(d.candidate_decision.reason == "not_selected" for d in result.discoveries)


def test_merged_scope_only_discovers_in_window_merges_and_replays(tmp_path):
    from sage_vllm_daily.operators.search.planning import prepare_daily_collection
    from sage_vllm_daily.retrieval.github import collect_github
    from sage_vllm_daily.retrieval.replay_github import replay_github

    req = request()
    req.sources[0] = req.sources[0].model_validate(
        {**req.sources[0].model_dump(), "discovery_scope": "merged"}
    )
    outside = dict(pr(2), merged_at="2026-10-24T16:00:00Z")
    items = [pr(1), outside]
    queries = []

    def respond(req):
        if req.url.path == "/search/issues":
            queries.append(req.url.params["q"])
            return httpx.Response(
                200, json=dict(total_count=2, incomplete_results=False, items=items)
            )
        if req.url.path.endswith("/pulls/1"):
            return httpx.Response(200, json=items[0])
        if "/pulls/2" in req.url.path or "/issues/2" in req.url.path:
            pytest.fail("next-day merge must not be fetched")
        return httpx.Response(200, json=[])

    def screen(rows):
        (row,) = rows
        assert row["number"] == 1 and row["date_scope"]["basis"] == "merged_at"
        return [{"record_id": row["record_id"], "verdict": "relevant", "reason": "test"}]

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        selected, plan = prepare_daily_collection(
            req, tmp_path / "plan", screen=screen, client=client, now=lambda: NOW
        )
        bundle = collect_github(
            selected,
            tmp_path / "collect",
            client=client,
            now=lambda: NOW,
            reuse_roots=[tmp_path / "plan"],
        )
    assert len(queries) == 1 and "is:pr merged:" in queries[0]
    assert [row["number"] for row in plan["inventory"]] == [1]
    assert len(bundle.discoveries) == 1
    assert replay_github(bundle, tmp_path / "collect").discoveries == bundle.discoveries


@pytest.mark.parametrize("missing_details", [False, True])
def test_complete_merge_discovery_survives_missing_pr_details(tmp_path, missing_details):
    from test_github_retrieval import handler

    from sage_vllm_daily.daily_report.production import merged_pr_inventory, report_diagnostics
    from sage_vllm_daily.operators.search.events import SearchEvents
    from sage_vllm_daily.retrieval.storage import snapshot_v1

    req = request()
    req.sources[0].discovery_scope = "merged"

    def respond(req):
        if missing_details and req.url.path != "/search/issues":
            return httpx.Response(404, json={"message": "not found"})
        return handler(req)

    bundle = collect(tmp_path, respond, req=req)
    snapshot = snapshot_v1(bundle)
    assert snapshot.collection_complete
    inventory = merged_pr_inventory(bundle, tmp_path, snapshot)
    batch = SearchEvents(bundle, date(2026, 10, 24)).execute()
    if missing_details:
        assert bundle.status != "complete"
        assert bundle.discoveries[0].resolution == "fetch_failed"
        assert batch["events"] == []
        # No detail means no verified merge date, so the candidate is a diagnostic — it is
        # still reported, with the failure named, but it is not a PR of the day.
        assert inventory == []
        (row,) = report_diagnostics(bundle, tmp_path)
        assert row.reason.startswith("日期未确认")
        assert "详情采集失败" in row.reason
    else:
        (candidate,) = inventory
        (subject,) = batch["subjects"]
        assert candidate.event_id == subject.subject_id
        assert candidate.event_id not in {event.event_id for event in batch["events"]}


def test_missing_screen_verdict_is_not_silently_excluded():
    from sage_vllm_daily.operators.search.planning import validate_screen

    with pytest.raises(ValueError, match="screening coverage"):
        validate_screen(
            [{"record_id": "a"}, {"record_id": "b"}],
            [{"record_id": "a", "verdict": "irrelevant", "reason": "x"}],
        )


def test_supplemental_discovery_keeps_previously_observed_candidate(tmp_path):
    from datetime import timedelta

    from test_github_retrieval import handler

    from sage_vllm_daily.operators.search.planning import prepare_daily_collection
    from sage_vllm_daily.retrieval.github import collect_github

    def old_handler(req):
        if req.url.path == "/search/issues":
            items = [pr(2)] if " updated:" in req.url.params["q"] else [pr(1)]
            return httpx.Response(
                200, json=dict(total_count=1, incomplete_results=False, items=items)
            )
        if req.url.path.endswith("/pulls/2"):
            return httpx.Response(200, json=pr(2))
        return handler(req)

    collect(tmp_path / "old", old_handler)
    later = NOW + timedelta(seconds=1)
    req = request()
    req.sources[0].discovery_cutoff = later

    def screen(rows):
        return [
            {"record_id": r["record_id"], "verdict": "relevant", "reason": "fixture"} for r in rows
        ]

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        selected, plan = prepare_daily_collection(
            req,
            tmp_path / "plan",
            screen=screen,
            client=client,
            now=lambda: later,
            reuse_roots=[tmp_path / "old"],
        )
        assert set(plan["selected_records"]) == {f"github:pull:{REPO}:1", f"github:pull:{REPO}:2"}
        result = collect_github(
            selected,
            tmp_path / "new",
            client=client,
            now=lambda: later,
            reuse_roots=[tmp_path / "old", tmp_path / "plan"],
        )
    assert len(result.records) == 2
    from sage_vllm_daily.retrieval.replay_github import replay_github

    assert replay_github(result, tmp_path / "new").discoveries == result.discoveries
    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

    destination = tmp_path / "published"
    save_collection(result, tmp_path / "new", destination)
    assert replay_collection(destination).discoveries == result.discoveries


def test_screen_wire_short_ids_requires_exact_coverage():
    from sage_vllm_daily.operators.search.planning import screening_wire

    rows = [
        {
            "record_id": f"github:pull:{REPO}:{i}",
            "title": "fast",
            "date_scope": {"status": "confirmed"},
        }
        for i in range(1, 4)
    ]
    wire, schema, mapping = screening_wire(rows)
    assert [r["record_id"] for r in wire] == ["p1", "p2", "p3"]
    assert mapping["p3"] == rows[-1]["record_id"]
    with pytest.raises(ValueError):
        schema.model_validate(
            {"verdicts": [{"record_id": "p1", "verdict": "relevant", "reason": "yes"}]}
        )


def test_screen_failure_splits_once_retains_every_candidate_and_checkpoints(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.operators.search import planning

    sizes = []

    class Client:
        def __init__(self, *args, **kwargs):
            self.trace = SimpleNamespace(records=[])

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    class Harness:
        def __init__(self, *args, **kwargs):
            pass

        def run_structured(self, role, prompt, user, schema, budget):
            sizes.append(len(json.loads(user)))
            raise planning.HarnessError("protocol failure")

    monkeypatch.setattr(planning, "LLMClient", Client)
    monkeypatch.setattr(planning, "AgentHarness", Harness)
    screen = planning.ModelScreen(ModelConfig("https://offline.invalid/v1", "fixture"), tmp_path)
    rows = [{"record_id": f"record:{i}", "title": "candidate"} for i in range(20)]
    verdicts = screen(rows)
    assert sizes == [20, 5, 5, 5, 5]
    assert len(verdicts) == 20 and all(v["verdict"] == "uncertain" for v in verdicts)
    assert {v["outcome"] for v in verdicts} == {"failed"}, "a failed screen is not a judgment"

    # The failure is recorded, and no success checkpoint exists. Writing one would let the
    # next run read a failed screen as a decided one, which is how a model outage becomes a
    # silent exclusion list.
    assert list(tmp_path.glob("screen-*.failed.json"))
    cached = [p for p in tmp_path.glob("screen-*.json") if not p.name.endswith(".failed.json")]
    assert cached == [], f"a failed screen must not leave a success checkpoint: {cached}"
    assert screen(rows) == verdicts
    assert len(sizes) == 10, "the retry must run again rather than replay a checkpoint"


def test_default_daily_screening_has_room_for_scope_before_selected_details():
    from argparse import Namespace

    from sage_vllm_daily.cli import collection_request_for_run

    args = Namespace(
        collect=True,
        repository=[REPO],
        keyword=None,
        category=None,
        date=date(2026, 11, 4),
        performance_candidates=None,
        search_scope="daily-performance",
    )
    req = collection_request_for_run(args)
    assert req.budget.max_pages >= 3000
    assert req.budget.max_query_splits >= 128
