"""S4: the screen reads selected segments, and its answer has to survive inspection.

Three things are checked here:

* the input actually changes — the model sees labelled segments with ids, not a body cut at
  1800 characters, and the old cut is still selectable as the comparison arm;
* an answer that cannot be located in the material is not turned into an exclusion;
* a screen that never ran keeps every candidate and leaves no success checkpoint behind.
"""

import json
from datetime import date, datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.search import planning
from sage_vllm_daily.operators.search.screen_input import RULE_VERSION, prepare
from sage_vllm_daily.retrieval.contracts import Budget, GitHubSource, RetrievalRequest, Window

DAY = date(2026, 11, 3)
NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)
REPO = "vllm-project/vllm"
BODY = """## What this PR does

Replace the per-layer Python loop with a single fused kernel launch, removing one
cudaStreamSynchronize per layer.

## Implementation

The fused kernel takes the layer descriptors as one batch and computes the rotation in
shared memory.

## Limitations

The fused path is not used when the KV cache is offloaded; it falls back to the two-pass
loop.
"""


def item(number=1, body=BODY, merged_at="2026-11-03T08:00:00Z"):
    return {
        "number": number,
        "title": f"PR {number}",
        "body": body,
        "pull_request": {"merged_at": merged_at},
    }


def detail(number=1, body=BODY, merged_at="2026-11-03T08:00:00Z"):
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
        "labels": [],
        "head": {"sha": "a" * 40},
        "base": {"sha": "b" * 40},
    }


def row_for(body=BODY, budget=800, source_complete=True, record_id="github:pull:r:1"):
    screen = prepare(body, REPO, budget=budget, source_complete=source_complete)
    return {
        "record_id": record_id,
        "title": "PR 1",
        "labels": [],
        "material_state": screen.material_state,
        "input_rule_version": screen.rule_version,
        "segments": [
            {
                "id": segment.segment_id,
                "kind": segment.kind,
                "text": segment.text,
                "start": segment.start,
                "end": segment.end,
                "sha256": segment.sha256,
            }
            for segment in screen.segments
        ],
    }


def answer(record_id="github:pull:r:1", **overrides):
    base = {
        "record_id": record_id,
        "verdict": "irrelevant",
        "reason": "只改文档",
        "object": "",
        "action": "",
        "consequence": "",
        "gap": "",
        "citations": [],
    }
    return {**base, **overrides}


# --- the wire ----------------------------------------------------------------


def test_the_screen_sees_labelled_segments_not_a_cut_body():
    wire, _, _ = planning.screening_wire([row_for()])
    entry = wire[0]
    assert "body" not in entry
    assert entry["material_state"] == "source_unknown" or entry["material_state"] == "complete"
    assert entry["segments"] and all({"id", "kind", "text"} <= set(s) for s in entry["segments"])
    # Every id is quotable: nothing in the wire invents content.
    assert entry["segments"][0]["text"]


def test_the_legacy_policy_is_still_selectable_as_the_comparison_arm():
    legacy = {"record_id": "github:pull:r:1", "title": "PR 1", "labels": [], "body": "x" * 10}
    wire, _, _ = planning.screening_wire([legacy])
    assert wire[0]["body"] == "x" * 10 and "segments" not in wire[0]


# --- the answer has to survive inspection ------------------------------------


def test_a_located_citation_points_at_the_text_it_quoted():
    row = row_for()
    quote = row["segments"][0]["text"][:40]
    checked = planning.validate_screen(
        [row],
        [
            answer(
                verdict="irrelevant",
                citations=[{"segment": row["segments"][0]["id"], "quote": quote}],
            )
        ],
    )
    (verdict,) = checked
    assert verdict["outcome"] == "judged"
    assert verdict["citations"][0]["quote"] == quote
    assert BODY[verdict["citations"][0]["start"] : verdict["citations"][0]["end"]] == quote


def test_a_fabricated_quote_cannot_become_an_exclusion():
    row = row_for()
    checked = planning.validate_screen(
        [row],
        [
            answer(
                citations=[
                    {"segment": row["segments"][0]["id"], "quote": "a sentence nobody wrote"}
                ]
            )
        ],
    )
    (verdict,) = checked
    assert verdict["verdict"] == "uncertain", "an exclusion with unusable evidence is not one"
    assert verdict["outcome"] == "failed"
    assert verdict["gap"].startswith("citation_invalid")
    assert verdict["rejected_citations"]


def test_an_exclusion_without_any_citation_is_not_an_exclusion():
    (verdict,) = planning.validate_screen([row_for()], [answer()])
    assert verdict["verdict"] == "uncertain"
    assert verdict["outcome"] == "failed"
    assert verdict["gap"] == "exclusion_without_citation"


def test_a_relevant_without_object_and_action_is_downgraded():
    (verdict,) = planning.validate_screen(
        [row_for()], [answer(verdict="relevant", reason="看起来更快")]
    )
    assert verdict["verdict"] == "uncertain"
    assert verdict["outcome"] == "failed"
    assert verdict["gap"] == "object_action_missing"


def test_a_complete_relevant_judgment_is_kept():
    row = row_for()
    quote = row["segments"][0]["text"][:30]
    (verdict,) = planning.validate_screen(
        [row],
        [
            answer(
                verdict="relevant",
                reason="融合逐层循环为单次下发",
                object="decode 阶段的逐层循环",
                action="合并为一次 kernel 下发",
                citations=[{"segment": row["segments"][0]["id"], "quote": quote}],
            )
        ],
    )
    assert (verdict["verdict"], verdict["outcome"]) == ("relevant", "judged")


def test_an_uncertain_without_a_gap_gets_one():
    (verdict,) = planning.validate_screen([row_for()], [answer(verdict="uncertain")])
    assert verdict["gap"] == "material_gap_unspecified"
    assert verdict["outcome"] == "judged"


def test_coverage_is_still_rejected_whole():
    with pytest.raises(ValueError, match="coverage mismatch"):
        planning.validate_screen([row_for()], [answer(record_id="github:pull:r:2")])


# --- the production path -----------------------------------------------------


class FakeLLM:
    """A screen stub that quotes material it was actually given, like a real model would."""

    instance = None

    def __init__(self, *args, **kwargs):
        self.trace = SimpleNamespace(records=[])
        FakeLLM.instance = self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


class FakeHarness:
    """Answers from the wire: relevant for the first candidate, quoting its first segment."""

    def __init__(self, *args, **kwargs):
        pass

    def run_structured(self, role, prompt, user, schema, budget):
        wire = json.loads(user)
        verdicts = []
        for entry in wire:
            segments = entry.get("segments") or []
            citations = (
                [{"segment": segments[0]["id"], "quote": segments[0]["text"][:24]}]
                if segments
                else []
            )
            verdicts.append(
                SimpleNamespace(
                    record_id=entry["record_id"],
                    model_dump=lambda citations=citations: {
                        "record_id": "p1",
                        "verdict": "relevant",
                        "reason": "改动直接作用于 decode 路径",
                        "object": "decode 逐层循环",
                        "action": "合并为一次融合算子下发",
                        "consequence": "减少每 token 的同步开销",
                        "gap": "",
                        "citations": citations,
                    },
                )
            )
        return SimpleNamespace(verdicts=verdicts)


def collect(tmp_path, *, policy="segments", client=None, llm=FakeHarness):
    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=[REPO], discovery_scope="merged")],
        budget=Budget(max_requests=200, max_pages=100, max_records=50),
    )
    return planning.prepare_daily_collection(
        request,
        tmp_path / policy,
        config=ModelConfig("https://offline.invalid/v1", "fixture"),
        client=client,
        now=lambda: NOW,
        input_policy=policy,
    )


@pytest.fixture
def patched_llm(monkeypatch):
    monkeypatch.setattr(planning, "LLMClient", FakeLLM)
    monkeypatch.setattr(planning, "AgentHarness", FakeHarness)


def day_handler(payload):
    class Day:
        def __call__(self, request):
            url = request.url
            if url.path == "/search/issues":
                return httpx.Response(
                    200,
                    json={"total_count": 1, "incomplete_results": False, "items": [payload]},
                )
            if "/pulls/" in url.path and url.path.rsplit("/", 1)[-1].isdigit():
                return httpx.Response(200, json=detail())
            return httpx.Response(200, json=[])

    return Day()


def test_the_production_plan_sends_segments_and_records_located_citations(tmp_path, patched_llm):
    with httpx.Client(transport=httpx.MockTransport(day_handler(item()))) as client:
        request, plan = collect(tmp_path, client=client)

    (row,) = plan["inventory"]
    assert row["segments"] and "body" not in row, "the fixed cut is gone from this path"
    assert row["input_rule_version"] == RULE_VERSION
    # No cached detail was compared, so completeness is unknown rather than assumed.
    assert row["material_state"] == "source_unknown"

    (receipt,) = request.sources[0].screening_receipts
    assert receipt.outcome == "judged"
    assert receipt.citations and receipt.citations[0].segment_id == row["segments"][0]["id"]
    cited = receipt.citations[0]
    assert BODY[cited.start : cited.end] == cited.quote
    assert receipt.object and receipt.action
    assert plan["screening"]["input_policy"] == "segments"
    assert plan["selected_records"] == [receipt.record_id]


def test_only_a_cached_detail_can_turn_unknown_completeness_into_a_proof():
    class Cache:
        def __init__(self, body):
            self.body = body

        def read(self, url):
            return None, b"", {"body": self.body}

    short = BODY[:60]
    assert planning.proven_source(None, REPO, 1, BODY) is None, "no cache proves nothing"
    assert planning.proven_source(Cache(BODY), REPO, 1, BODY) is True
    assert planning.proven_source(Cache(BODY), REPO, 1, short) is False, "a strict prefix is a cut"
    assert planning.proven_source(Cache(short), REPO, 1, BODY) is None, (
        "a shorter cached body proves neither completeness nor a cut"
    )
    assert planning.proven_source(Cache(BODY.replace("fused", "Fused")), REPO, 1, BODY) is None, (
        "an edited body is not evidence either way"
    )


def test_the_legacy_policy_still_produces_the_old_row(tmp_path, patched_llm):
    with httpx.Client(transport=httpx.MockTransport(day_handler(item()))) as client:
        request, plan = planning.prepare_daily_collection(
            RetrievalRequest(
                window=Window.for_day(DAY),
                sources=[GitHubSource(repositories=[REPO], discovery_scope="merged")],
                budget=Budget(max_requests=200, max_pages=100, max_records=50),
            ),
            tmp_path / "legacy",
            config=ModelConfig("https://offline.invalid/v1", "fixture"),
            client=client,
            now=lambda: NOW,
            input_policy="prefix1800",
        )
    (row,) = plan["inventory"]
    assert "segments" not in row and row["body"] and "body_truncated" in row
    assert plan["screening"]["input_policy"] == "prefix1800"
    assert request.sources[0].screening_receipts[0].policy_version == "model-screen-v1"


class FailingHarness:
    """A model outage: the call never returns an answer."""

    def __init__(self, *args, **kwargs):
        pass

    def run_structured(self, role, prompt, user, schema, budget):
        raise planning.HarnessError("protocol failure")


def test_a_failed_screen_keeps_the_candidate_and_records_why(tmp_path, monkeypatch):
    monkeypatch.setattr(planning, "LLMClient", FakeLLM)
    monkeypatch.setattr(planning, "AgentHarness", FailingHarness)
    with httpx.Client(transport=httpx.MockTransport(day_handler(item()))) as client:
        request, plan = collect(tmp_path, client=client)

    (receipt,) = request.sources[0].screening_receipts
    assert receipt.outcome == "failed"
    assert receipt.verdict == "uncertain"
    assert receipt.gap.startswith("screening_failed")
    # The candidate is retained: a model outage must not become an exclusion list.
    assert request.sources[0].selected_records == [receipt.record_id]
    assert plan["selected_records"] == [receipt.record_id]
    assert plan["unverified"] == [receipt.record_id]


def test_invalid_citation_retries_without_success_checkpoint(tmp_path, monkeypatch):
    """A syntactically valid response with forged evidence must be retried next time."""

    class BadCitationHarness:
        calls = 0

        def __init__(self, *args, **kwargs):
            pass

        def run_structured(self, role, prompt, user, schema, budget):
            BadCitationHarness.calls += 1
            response = {
                "record_id": "p1",
                "verdict": "irrelevant",
                "reason": "Only docs changed",
                "object": "",
                "action": "",
                "consequence": "",
                "gap": "",
                "citations": [
                    {"segment": "s999", "quote": "nonexistent original text"}
                ],
            }
            return SimpleNamespace(
                verdicts=[SimpleNamespace(record_id="p1", model_dump=lambda: response)]
            )

    monkeypatch.setattr(planning, "LLMClient", FakeLLM)
    monkeypatch.setattr(planning, "AgentHarness", BadCitationHarness)
    screen = planning.ModelScreen(
        ModelConfig("https://offline.invalid/v1", "fixture"), tmp_path
    )
    row = row_for()
    first = screen([row])
    second = screen([row])

    assert BadCitationHarness.calls == 2, "must retry invalid evidence"
    assert first == second
    assert first[0]["verdict"] == "uncertain"
    assert first[0]["outcome"] == "failed"
    assert list(tmp_path.glob("screen-*.failed.json"))
    success = [
        path
        for path in tmp_path.glob("screen-*.json")
        if not path.name.endswith(".failed.json")
    ]
    assert not success, "a failed evidence validation must leave no success checkpoint"


@pytest.mark.parametrize(
    "state",
    [
        "absent",
        "template_only",
        "budget_truncated",
        "source_truncated",
        "source_unknown",
    ],
)
def test_a_located_quote_in_incomplete_material_cannot_exclude(state):
    """A real quote does not prove that omitted runtime changes do not exist."""
    row = row_for()
    row["material_state"] = state
    quote = row["segments"][0]["text"][:24]
    (verdict,) = planning.validate_screen(
        [row],
        [
            answer(
                verdict="irrelevant",
                reason="Only docs changed",
                citations=[{"segment": row["segments"][0]["id"], "quote": quote}],
            )
        ],
    )
    assert verdict["citations"], "the quote itself must be valid for this test"
    assert verdict["verdict"] == "uncertain"
    assert verdict["outcome"] == "failed"
    assert verdict["gap"] == "material_incomplete_for_exclusion"
