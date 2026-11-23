"""Drive real model transport/harness contracts one SAGE-sized action at a time."""

import html
import json
from copy import deepcopy

import httpx
import pytest

from sage_vllm_daily.agents.harness import Budget, LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import reader_session
from sage_vllm_daily.topics.reader_session import ReaderSession
from sage_vllm_daily.topics.research_agent import READER_REVIEW_PROMPT, READER_REVISION_PROMPT
from sage_vllm_daily.topics.verification import Deadline, ResearchDeadline

SECRET = "offline-session-secret"
SOURCE = {
    "id": "pr-workspace-1",
    "title": "Keep the request workspace",
    "summary": "The old path allocates a buffer on every call. Keep its workspace until request "
    "completion to remove repeated allocations. No paired benchmark is reported.",
    "evidenceLevel": "GitHub PR 作者说明",
}
CONFIG = ModelConfig(base_url="https://offline.invalid/v1", model="fixture")
RATE_CONFIG = ModelConfig(
    base_url=CONFIG.base_url, model="deepseek-v4.1-flash", provider="opencode-go"
)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Session tests must not read credentials or use the network")

    monkeypatch.setattr("sage_vllm_daily.agents.harness.personal_api_key", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.delenv("RESEARCH_REVIEW_MODEL", raising=False)


def draft(source_ids=None):
    ids = source_ids or [SOURCE["id"]]
    return {
        "abstract": "可以借鉴请求内工作区复用以消除重复分配，性能与并发安全仍需验证。",
        "researchQuestions": [
            "固定模型与请求，比较重新分配和复用的分配次数及输出；若复用臂输出偏离参考，则检查生命周期。"
        ],
        "sections": [
            {
                "title": "复用机制",
                "paragraphs": ["把工作区寿命延长到请求结束，需验证容量、隔离和释放时机。"],
                "sourceIds": ids,
            },
            {
                "title": "阅读顺序",
                "paragraphs": ["先读作者说明的旧分配路径，再看复用寿命，为独立实验确认前提。"],
                "sourceIds": ids,
            },
        ],
        "taxonomy": [
            {
                "problem": "重复缓冲分配。",
                "approach": "工作区保留到请求完成。",
                "tradeoff": "需要检查并发隔离和释放，未报告配对测量。",
                "sourceIds": ids,
            }
        ],
        "evidenceUses": [
            {"sourceId": source_id, "spanId": f"{source_id}:span-1", "quote": None}
            for source_id in ids
        ],
    }


def approval(**changes):
    return {
        "approved": True,
        "evidenceSupported": True,
        "mechanismExplained": True,
        "transferActionable": True,
        "readingPrioritized": True,
        "issues": [],
        **changes,
    }


def reply(content=None, *, reads=None, calls=None, raw=None, tokens=75):
    if reads is not None:
        calls = [
            {
                "id": "read-1",
                "type": "function",
                "function": {
                    "name": "read_sources",
                    "arguments": json.dumps({"sourceIds": reads}),
                },
            }
        ]
    message = {"role": "assistant", "content": None}
    if calls:
        message["tool_calls"] = calls
    else:
        message["content"] = raw if raw is not None else json.dumps(content, ensure_ascii=False)
    return httpx.Response(
        200,
        json={
            "choices": [{"message": message, "finish_reason": "tool_calls" if calls else "stop"}],
            "usage": {"prompt_tokens": tokens, "completion_tokens": 0, "total_tokens": tokens},
        },
    )


def decoded(text):
    for _ in range(4):
        text = html.unescape(text)
    return text


def payload_task(payload):
    text = decoded(payload["messages"][1]["content"])
    return json.JSONDecoder().raw_decode(text[text.index("{") :])[0]


def is_review(payload):
    return READER_REVIEW_PROMPT in payload["messages"][0]["content"]


def is_revision(payload):
    return READER_REVISION_PROMPT in payload["messages"][0]["content"]


def drive(handler, *, sources=None, config=CONFIG, deadline=None):
    requests, steps = [], []

    def counted(request):
        payload = json.loads(request.content)
        assert SECRET not in request.content.decode()
        requests.append(payload)
        return handler(payload)

    with LLMClient(config, api_key=SECRET, transport=httpx.MockTransport(counted)) as model:
        session = ReaderSession(
            "工作区复用", {}, sources or [deepcopy(SOURCE)], model, deadline or Deadline(120)
        )
        for _ in range(120):
            action = session.next_action
            before = len(requests)
            following = session.step(action)
            difference = len(requests) - before
            assert difference <= 1, "An action must never hide model retries"
            if action not in {"draft_research", "review_research", "revise_research"}:
                assert difference == 0
            steps.append((action, following, tuple(session.receipt["readSourceIds"])))
            if session.done:
                return session, requests, steps, deepcopy(model.trace.records)
        pytest.fail("The externally driven session failed to terminate")


def ordinary(payload):
    if is_review(payload):
        return reply(approval())
    if not any(message["role"] == "tool" for message in payload["messages"]):
        return reply(reads=[SOURCE["id"]])
    return reply(draft())


def test_read_then_supplement_then_review_are_distinct_actions():
    second = {**SOURCE, "id": "pr-workspace-2", "title": "Separate concurrent requests"}

    def handler(payload):
        if is_review(payload):
            task = payload_task(payload)
            assert {row["id"] for row in task["evidence"]} == {SOURCE["id"], second["id"]}
            assert all(
                use["quote"] == SOURCE["summary"] for use in task["candidate"]["evidenceUses"]
            )
            return reply(approval())
        tool_results = [message for message in payload["messages"] if message["role"] == "tool"]
        if not tool_results:
            return reply(reads=[SOURCE["id"]])
        if len(tool_results) == 1:
            return reply(reads=[second["id"]])
        assert second["id"] in decoded(tool_results[-1]["content"])
        return reply(draft([SOURCE["id"], second["id"]]))

    session, requests, steps, trace = drive(handler, sources=[SOURCE, second])
    assert session.receipt["status"] == "approved"
    assert session.result["sections"][0]["id"] == "research-finding-1"
    assert "evidenceUses" not in session.result
    assert len(requests) == 4
    reads = [step for step in steps if step[0] == "read_evidence"]
    assert reads[0][2] == (SOURCE["id"],)
    assert set(reads[1][2]) == {SOURCE["id"], second["id"]}
    assert len(session.receipt["reads"]) == 2
    assert len([row for row in trace if row["kind"] == "tool"]) == 2


def test_native_batch_reads_one_tool_per_action():
    second = {**SOURCE, "id": "pr-workspace-2"}

    def handler(payload):
        if is_review(payload):
            return reply(approval())
        if not any(message["role"] == "tool" for message in payload["messages"]):
            calls = [
                {
                    "id": f"read-{i}",
                    "type": "function",
                    "function": {
                        "name": "read_sources",
                        "arguments": json.dumps({"sourceIds": [source_id]}),
                    },
                }
                for i, source_id in enumerate([SOURCE["id"], second["id"]])
            ]
            return reply(calls=calls)
        assert len([message for message in payload["messages"] if message["role"] == "tool"]) == 2
        return reply(draft([SOURCE["id"], second["id"]]))

    session, requests, steps, _ = drive(handler, sources=[SOURCE, second])
    reads = [step for step in steps if step[0] == "read_evidence"]
    assert reads[0][1] == "read_evidence" and reads[1][1] == "draft_research"
    assert len(session.receipt["reads"]) == 2 and len(requests) == 3


def test_review_rejection_routes_to_single_patch_without_repeating_reads():
    reviews, patches = [], []

    def handler(payload):
        if is_review(payload):
            task = payload_task(payload)
            reviews.append(task["candidate"])
            return reply(
                approval()
                if len(reviews) > 1
                else approval(approved=False, transferActionable=False, issues=["写清释放检查。"])
            )
        if is_revision(payload):
            task = payload_task(payload)
            patches.append(task)
            assert "tools" not in payload and task["reviewIssues"]["issues"] == ["写清释放检查。"]
            assert task["evidence"][0]["summary"] == SOURCE["summary"]
            return reply({"abstract": draft()["abstract"] + "建议在请求结束时检查释放。"})
        return ordinary(payload)

    session, requests, steps, _ = drive(handler)
    assert len(patches) == 1 and len(reviews) == 2
    assert len(session.receipt["reads"]) == 1
    assert session.result["taxonomy"] == draft()["taxonomy"]
    assert session.result["researchQuestions"] == draft()["researchQuestions"]
    assert "检查释放" in session.result["abstract"]
    assert [attempt["status"] for attempt in session.receipt["attempts"]] == [
        "needs_review",
        "approved",
    ]
    assert ("route_research", "revise_research", (SOURCE["id"],)) in steps
    assert len(requests) == 5


@pytest.mark.parametrize(
    "changes",
    [
        {"approved": False},
        {"evidenceSupported": False},
        {"mechanismExplained": False},
        {"transferActionable": False},
        {"readingPrioritized": False},
        {"issues": ["仍无依据。"]},
    ],
)
def test_inconsistent_approval_or_repeated_rejection_never_publishes(changes):
    def handler(payload):
        if is_review(payload):
            return reply(approval(**changes))
        if is_revision(payload):
            return reply({})
        return ordinary(payload)

    session, requests, _, _ = drive(handler)
    assert session.result == {} and session.receipt["status"] == "needs_review"
    assert len(session.receipt["attempts"]) == 3
    assert session.receipt["stopReason"] == "attempt_limit"
    assert sum(is_review(payload) for payload in requests) == 3
    assert len(session.receipt["reads"]) == 1


@pytest.mark.parametrize(
    "defect", ["unread", "bad_span", "bad_statement", "performance", "hardware", "layers"]
)
def test_existing_citation_and_fact_guards_block_independent_review(defect):
    def handler(payload):
        assert not is_review(payload)
        bad = draft()
        if defect == "bad_span":
            bad["evidenceUses"][0]["spanId"] = "invented:span-1"
        elif defect == "bad_statement":
            bad["sections"][0]["sourceIds"] = ["unread-source"]
        elif defect == "performance":
            bad["sections"][0]["paragraphs"] = ["吞吐提高30%。"]
        elif defect == "hardware":
            bad["sections"][0]["paragraphs"] = ["FPGA prototype 已验证。"]
        elif defect == "layers":
            bad["researchQuestions"] = ["在三层模型上比较工作区复用与每次分配。"]
        if is_revision(payload):
            return reply(bad)
        if defect != "unread" and not any(
            message["role"] == "tool" for message in payload["messages"]
        ):
            return reply(reads=[SOURCE["id"]])
        return reply(bad)

    session, _, _, _ = drive(handler)
    assert session.result == {} and session.receipt["status"] != "approved"
    assert len(session.receipt["attempts"]) == 3
    assert all("bindingError" in record for record in session.receipt["attempts"])


@pytest.mark.parametrize(
    "args,name",
    [
        ({"sourceIds": [SOURCE["id"]]}, "shell"),
        ({"sourceIds": [SOURCE["id"]], "path": "private.txt"}, "read_sources"),
        ({"sourceIds": [SOURCE["id"]] * 7}, "read_sources"),
    ],
)
def test_invalid_tool_batch_cannot_partially_read(args, name):
    def handler(payload):
        return reply(
            calls=[
                {
                    "id": "valid",
                    "type": "function",
                    "function": {
                        "name": "read_sources",
                        "arguments": json.dumps({"sourceIds": [SOURCE["id"]]}),
                    },
                },
                {
                    "id": "invalid",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                },
            ]
        )

    session, requests, _, trace = drive(handler)
    assert len(requests) == 3
    assert session.result == {} and session.receipt["readSourceIds"] == []
    assert not any(row["kind"] == "tool" for row in trace)
    assert all(row["status"] == "tool_rejected" for row in trace if row["kind"] == "llm")


def test_five_model_steps_are_a_terminal_limit_not_an_internal_loop():
    session, requests, steps, trace = drive(lambda payload: reply(reads=[SOURCE["id"]]))
    assert len(requests) == 5
    assert len(session.receipt["attempts"]) == 1
    assert session.receipt["stopReason"] == "step_limit" and session.result == {}
    assert len([step for step in steps if step[0] == "read_evidence"]) == 5
    assert any(row["status"] == "step_limit" for row in trace)


def test_token_budget_exhaustion_terminates_after_one_call():
    session, requests, _, trace = drive(lambda payload: reply(draft(), tokens=100001))
    assert len(requests) == 1 and session.result == {}
    assert session.receipt["stopReason"] == "budget_exceeded"
    assert trace[-1]["status"] == "budget_exceeded"


def test_expired_shared_deadline_finishes_without_a_model_call():
    deadline = Deadline(10)
    deadline.expires = 0
    session, requests, _, _ = drive(ordinary, deadline=deadline)
    assert requests == [] and session.done
    assert session.receipt["stopReason"] == "deadline"


def test_per_read_six_and_total_twelve_source_limits_leave_real_receipts():
    sources = [{**SOURCE, "id": f"source-{i}"} for i in range(13)]

    def handler(payload):
        if is_review(payload):
            return reply(approval())
        results = [message for message in payload["messages"] if message["role"] == "tool"]
        if len(results) == 0:
            return reply(reads=[source["id"] for source in sources[:6]])
        if len(results) == 1:
            return reply(reads=[source["id"] for source in sources[6:12]])
        if len(results) == 2:
            return reply(reads=[sources[-1]["id"]])
        assert "最多选读十二项" in decoded(results[-1]["content"])
        return reply(draft([sources[0]["id"]]))

    session, _, _, _ = drive(handler, sources=sources)
    assert session.receipt["status"] == "approved"
    assert len(session.receipt["reads"]) == 12
    assert session.receipt["readSourceIds"] == sorted(source["id"] for source in sources[:12])


def test_non_native_tools_and_final_wrapper_are_supported():
    def handler(payload):
        assert "tools" not in payload
        if is_review(payload):
            return reply(approval())
        if len(payload["messages"]) == 2:
            assert "Available tools:" in payload["messages"][0]["content"]
            return reply({"tool": "read_sources", "args": {"sourceIds": [SOURCE["id"]]}})
        assert SOURCE["summary"] in decoded(payload["messages"][-1]["content"])
        return reply({"final": draft()})

    session, requests, _, _ = drive(
        handler, config=ModelConfig(base_url=CONFIG.base_url, model="fixture", provider="longcat")
    )
    assert session.receipt["status"] == "approved" and len(requests) == 3


def test_capability_fallback_is_routed_without_hidden_second_http_attempt():
    def handler(payload):
        if is_review(payload):
            return reply(approval())
        if "tools" in payload:
            return httpx.Response(400, json={"error": {"message": "tools are not supported"}})
        if len(payload["messages"]) == 2:
            return reply({"tool": "read_sources", "args": {"sourceIds": [SOURCE["id"]]}})
        return reply(draft())

    session, requests, steps, _ = drive(handler)
    assert session.receipt["status"] == "approved" and len(requests) == 4
    assert len(session.receipt["attempts"]) == 1
    assert session.receipt["attempts"][0]["capabilityFallback"] is True
    assert ("route_research", "draft_research", ()) in steps


def test_independent_review_selects_actual_pro_config_and_preserves_shared_trace():
    config = ModelConfig(
        base_url=CONFIG.base_url, model="deepseek-v4.1-flash", provider="opencode-go"
    )
    session, requests, _, trace = drive(ordinary, config=config)
    assert [payload["model"] for payload in requests] == [
        "deepseek-v4.1-flash",
        "deepseek-v4.1-flash",
        "deepseek-v4-pro",
    ]
    assert session.receipt["reviewModel"] == "deepseek-v4-pro"
    assert [row["model"] for row in trace if row["kind"] == "llm"] == [
        "deepseek-v4.1-flash",
        "deepseek-v4.1-flash",
        "deepseek-v4-pro",
    ]


def test_secret_tool_output_is_discarded_and_receipts_never_contain_source_text():
    source = {**SOURCE, "summary": "x" * 410 + SECRET}
    session, requests, _, trace = drive(
        lambda payload: reply(reads=[SOURCE["id"]]), sources=[source]
    )
    assert session.result == {} and len(requests) == 3
    assert len(session.receipt["reads"]) == 3  # Actual reads survive failed tool delivery.
    assert SECRET not in json.dumps(session.receipt) + json.dumps(trace)


def test_protocol_retries_return_to_the_action_driver():
    session, requests, steps, _ = drive(
        lambda payload: reply(raw='{"abstract":"one","abstract":"two"}')
    )
    assert session.result == {} and len(requests) == 3
    assert len(session.receipt["attempts"]) == 3
    assert len([step for step in steps if step[0] == "prepare_reader_attempt"]) == 3


def test_abort_and_action_order_have_no_model_side_effects():
    with LLMClient(
        CONFIG,
        api_key=SECRET,
        transport=httpx.MockTransport(lambda request: pytest.fail("No model call expected")),
    ) as model:
        session = ReaderSession("query", {}, [SOURCE], model, Deadline(120))
        with pytest.raises(ValueError, match="pending action"):
            session.step("review_research")
        assert session.abort(SECRET) == "finish_research"
        session.step("finish_research")
        session.step("finish_research")
        assert session.done and session.result == {}
        assert SECRET not in json.dumps(session.receipt)


@pytest.mark.parametrize("sources,model", [([], None), ([SOURCE], None)])
def test_no_sources_or_model_has_no_false_approved_result(sources, model):
    session = ReaderSession("query", {}, sources, model, Deadline(120))
    assert session.step("prepare_reader_attempt") == "finish_research"
    session.step("finish_research")
    assert session.result == {} and session.receipt["attempts"] == []
    assert session.receipt["status"] == ("insufficient_evidence" if not sources else "unavailable")


def test_local_wall_budget_is_not_refreshed_by_another_action():
    class ClockDeadline:
        now = 0

        @property
        def remaining(self):
            return 360 - self.now

        def check(self):
            if self.remaining <= 0:
                raise ResearchDeadline("expired")

        def budget(self, name, seconds, tokens):
            return Budget(
                name,
                max_seconds=min(seconds, self.remaining),
                max_tokens=tokens,
                clock=lambda: self.now,
            )

    deadline = ClockDeadline()

    def slow(payload):
        deadline.now = 86
        return reply(reads=[SOURCE["id"]])

    session, requests, _, _ = drive(slow, deadline=deadline)
    assert len(requests) == 1
    assert len(session.receipt["attempts"]) == 1
    assert session.receipt["stopReason"] == "budget_exceeded"


class FakeDeadline:
    def __init__(self, seconds=360):
        self.now, self.expires = 0.0, seconds
        self.budgets = []

    @property
    def remaining(self):
        return max(0.0, self.expires - self.now)

    def check(self):
        if not self.remaining:
            raise ResearchDeadline("expired")

    def budget(self, name, seconds, tokens):
        self.check()
        budget = Budget(
            name,
            max_seconds=min(seconds, self.remaining),
            max_tokens=tokens,
            clock=lambda: self.now,
        )
        self.budgets.append(budget)
        return budget


@pytest.fixture
def fake_wait(monkeypatch):
    deadline, sleeps = FakeDeadline(), []

    def sleep(seconds):
        assert 0 <= seconds <= 5
        sleeps.append(seconds)
        deadline.now += seconds

    monkeypatch.setattr(reader_session, "monotonic", lambda: deadline.now)
    monkeypatch.setattr(reader_session, "sleep", sleep)
    return deadline, sleeps


def limited(delay=None):
    return httpx.Response(429, headers={} if delay is None else {"Retry-After": str(delay)})


def test_draft_rate_limit_wait_is_chunked_and_resumes_same_request_and_attempt(fake_wait):
    deadline, sleeps = fake_wait
    first = True

    def handler(payload):
        nonlocal first
        if first:
            first = False
            return limited(12)
        return ordinary(payload)

    session, requests, steps, _ = drive(handler, deadline=deadline, config=RATE_CONFIG)
    assert sleeps == [5, 5, 2]
    assert session.receipt["status"] == "approved"
    assert session.receipt["rateLimitRetries"] == 1
    assert len(session.receipt["attempts"]) == 1
    assert requests[0] == requests[1]
    assert len([budget for budget in deadline.budgets if budget.card_id == "research-reader"]) == 1
    waits = [step for step in steps if step[0] == "wait_model"]
    assert [step[1] for step in waits] == ["wait_model", "wait_model", "draft_research"]
    assert ("route_research", "wait_model", ()) in steps
    assert session.receipt["modelRateLimits"] == [
        {
            "action": "draft_research",
            "retryAfterSeconds": 12,
            "retry": 1,
            "status": "retrying",
        }
    ]


def test_persistent_rate_limit_stops_after_two_retries_without_burning_semantic_attempts(fake_wait):
    deadline, sleeps = fake_wait
    session, requests, steps, _ = drive(
        lambda payload: limited(), deadline=deadline, config=RATE_CONFIG
    )
    assert len(requests) == 3 and sleeps == [2, 2]
    assert session.result == {} and len(session.receipt["attempts"]) == 1
    assert session.receipt["rateLimitRetries"] == 2
    assert session.receipt["stopReason"] == "rate_limit_exhausted"
    assert session.receipt["modelRateLimits"][-1]["status"] == "rate_limit_exhausted"
    assert len([step for step in steps if step[0] == "prepare_reader_attempt"]) == 1


@pytest.mark.parametrize(
    "seconds,delay,reason",
    [
        (1, None, "rate_limit_deadline"),
        (360, 86, "rate_limit_budget"),
    ],
)
def test_wait_longer_than_global_or_current_budget_stops_without_sleep(
    fake_wait, seconds, delay, reason
):
    deadline, sleeps = fake_wait
    deadline.expires = seconds
    session, requests, steps, _ = drive(
        lambda payload: limited(delay), deadline=deadline, config=RATE_CONFIG
    )
    assert len(requests) == 1 and sleeps == []
    assert session.receipt["stopReason"] == reason
    assert session.receipt["rateLimitRetries"] == 0
    assert not any(step[0] == "wait_model" for step in steps)


def test_pro_review_rate_limit_reuses_its_budget_messages_and_validated_draft(fake_wait):
    deadline, sleeps = fake_wait
    review_requests = []

    def handler(payload):
        if is_review(payload):
            review_requests.append(payload)
            return limited(2) if len(review_requests) == 1 else reply(approval())
        return ordinary(payload)

    config = ModelConfig(
        base_url=CONFIG.base_url, model="deepseek-v4.1-flash", provider="opencode-go"
    )
    session, requests, steps, trace = drive(handler, deadline=deadline, config=config)
    assert session.receipt["status"] == "approved" and sleeps == [2]
    assert review_requests[0] == review_requests[1]
    assert all(payload["model"] == "deepseek-v4-pro" for payload in review_requests)
    assert (
        len([budget for budget in deadline.budgets if budget.card_id == "research-reader-review"])
        == 1
    )
    assert len(session.receipt["attempts"]) == 1 and len(session.receipt["reads"]) == 1
    assert ("wait_model", "review_research", (SOURCE["id"],)) in steps
    assert len(requests) == 4 and sum(row.get("model") == "deepseek-v4-pro" for row in trace) == 2


def test_review_retry_after_must_fit_review_budget_not_old_draft_budget(fake_wait):
    deadline, sleeps = fake_wait

    def handler(payload):
        return limited(36) if is_review(payload) else ordinary(payload)

    session, requests, _, _ = drive(handler, deadline=deadline, config=RATE_CONFIG)
    assert session.result == {} and sleeps == []
    assert session.receipt["stopReason"] == "rate_limit_budget"
    assert len(requests) == 3 and len(session.receipt["attempts"]) == 1


def test_revision_rate_limit_keeps_one_revision_attempt_and_one_stage_budget(fake_wait):
    deadline, sleeps = fake_wait
    revisions, reviews = [], []

    def handler(payload):
        if is_review(payload):
            reviews.append(payload)
            return reply(
                approval()
                if len(reviews) > 1
                else approval(approved=False, transferActionable=False, issues=["补充释放检查。"])
            )
        if is_revision(payload):
            revisions.append(payload)
            return (
                limited(7)
                if len(revisions) == 1
                else reply({"abstract": draft()["abstract"] + "建议检查释放。"})
            )
        return ordinary(payload)

    session, _, steps, _ = drive(handler, deadline=deadline, config=RATE_CONFIG)
    assert session.receipt["status"] == "approved" and sleeps == [5, 2]
    assert len(session.receipt["attempts"]) == 2
    assert revisions[0] == revisions[1]
    assert (
        len([budget for budget in deadline.budgets if budget.card_id == "research-reader-revision"])
        == 1
    )
    assert len(session.receipt["reads"]) == 1
    assert ("wait_model", "revise_research", (SOURCE["id"],)) in steps


def test_revision_retry_wait_is_charged_to_original_stage_budget(fake_wait):
    deadline, sleeps = fake_wait
    revisions = 0

    def handler(payload):
        nonlocal revisions
        if is_review(payload):
            return reply(approval(approved=False, issues=["修订。"], transferActionable=False))
        if is_revision(payload):
            revisions += 1
            if revisions == 1:
                return limited(60)
            deadline.now += 6
            return reply({})
        return ordinary(payload)

    session, _, _, _ = drive(handler, deadline=deadline, config=RATE_CONFIG)
    assert revisions == 2 and sum(sleeps) == 60 and max(sleeps) <= 5
    assert session.result == {} and session.receipt["stopReason"] == "budget_exceeded"
    assert len(session.receipt["attempts"]) == 2
    assert (
        len([budget for budget in deadline.budgets if budget.card_id == "research-reader-revision"])
        == 1
    )


def test_global_deadline_during_wait_prevents_another_model_request(fake_wait, monkeypatch):
    deadline, sleeps = fake_wait

    def expire(seconds):
        sleeps.append(seconds)
        deadline.now = deadline.expires

    monkeypatch.setattr(reader_session, "sleep", expire)
    session, requests, _, _ = drive(
        lambda payload: limited(12), deadline=deadline, config=RATE_CONFIG
    )
    assert len(requests) == 1 and sleeps == [5]
    assert session.result == {} and session.receipt["stopReason"] == "deadline"
    assert session.receipt["modelRateLimits"][0]["status"] == "expired"


def test_rate_limit_does_not_bypass_five_draft_http_steps(fake_wait):
    deadline, sleeps = fake_wait
    calls = 0

    def handler(payload):
        nonlocal calls
        calls += 1
        return limited(2) if calls == 5 else reply(reads=[SOURCE["id"]])

    session, requests, _, _ = drive(handler, deadline=deadline, config=RATE_CONFIG)
    assert len(requests) == 5 and sleeps == []
    assert session.receipt["stopReason"] == "step_limit"
    assert len(session.receipt["attempts"]) == 1
    assert session.receipt["rateLimitRetries"] == 0
