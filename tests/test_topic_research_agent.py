"""Evidence-reading and publication contracts through the actual model harness."""

import html
import json
from copy import deepcopy
from hashlib import sha256

import httpx
import pytest

from sage_vllm_daily.agents.harness import Budget, LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics.research_agent import (
    READER_REVIEW_PROMPT,
    READER_REVISION_PROMPT,
    EvidenceReader,
    synthesize_research,
)
from sage_vllm_daily.topics.verification import CitationError, Deadline

SOURCE_ID = "pr-vllm-701"
QUOTE = "Keeping the workspace until request completion removes those repeated allocations."
BODY = (
    "Repeated decode requests reuse the allocated workspace. "
    "The old path reallocates the buffer for each request. "
    + QUOTE
    + " No paired performance benchmark is reported."
)
SOURCE = {
    "id": SOURCE_ID,
    "title": "Reuse decode workspace across requests",
    "summary": BODY,
    "evidenceLevel": "GitHub PR 作者说明",
}
COVERAGE = {"startDate": "2026-11-01", "endDate": "2026-11-23"}
CONFIG = ModelConfig(base_url="https://model.example.invalid/v1", model="fixture")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Research-agent tests must not use real HTTP or credentials")

    monkeypatch.setattr("sage_vllm_daily.agents.harness.personal_api_key", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.delenv("RESEARCH_REVIEW_MODEL", raising=False)


def draft():
    return {
        "abstract": "可借鉴的是把工作区寿命从单次调用延长到请求完成，减少重复分配；作者说明没有提供配对性能测量，收益仍需按实际负载验证。",
        "researchQuestions": [
            "建议固定模型、批大小和请求长度，对照每次重分配与请求内复用，记录分配次数、峰值显存和尾时延；若分配次数不降则否定预期机制。"
        ],
        "sections": [
            {
                "title": "从重复分配到请求内复用",
                "paragraphs": [
                    "原路径每次调用重新分配缓冲；新路径保存工作区至请求结束。借鉴时先确认容量能覆盖请求，再在结束时释放，并检查并发请求的工作区隔离。"
                ],
                "sourceIds": [SOURCE_ID],
            },
            {
                "title": "建议阅读顺序",
                "paragraphs": [
                    "先读此 PR 作者说明中的旧分配路径，再读工作区保留期限，分别确认被消除的重复操作和安全释放的边界。性能收益还须通过配对实验判断。"
                ],
                "sourceIds": [SOURCE_ID],
            },
        ],
        "taxonomy": [
            {
                "problem": "重复解码中的重复缓冲分配。",
                "approach": "将工作区保留到请求结束，代替每次调用重新申请。",
                "tradeoff": "缓冲寿命延长，需要验证容量、并发隔离和释放时机；作者未提供配对性能测量。",
                "sourceIds": [SOURCE_ID],
            }
        ],
        "evidenceUses": [{"sourceId": SOURCE_ID, "quote": QUOTE}],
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


def reply(content=None, *, read_ids=None):
    message = {"role": "assistant", "content": None}
    if read_ids is not None:
        message["tool_calls"] = [
            {
                "id": "read-captured-sources",
                "type": "function",
                "function": {
                    "name": "read_sources",
                    "arguments": json.dumps({"sourceIds": read_ids}),
                },
            }
        ]
    else:
        message["content"] = json.dumps(content, ensure_ascii=False)
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": message,
                    "finish_reason": "tool_calls" if read_ids is not None else "stop",
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 25, "total_tokens": 75},
        },
    )


def unescape(value):
    for _ in range(4):
        decoded = html.unescape(value)
        if decoded == value:
            return value
        value = decoded
    return value


def task_payload(payload):
    text = unescape(payload["messages"][1]["content"])
    return json.JSONDecoder().raw_decode(text[text.index("{") :])[0]


def is_review(payload):
    return READER_REVIEW_PROMPT in payload["messages"][0]["content"]


def is_revision(payload):
    return READER_REVISION_PROMPT in payload["messages"][0]["content"]


def execute(handler, *, sources=None, progress=None, config=CONFIG):
    with LLMClient(
        config, api_key="offline-model-secret", transport=httpx.MockTransport(handler)
    ) as model:
        result = synthesize_research(
            "如何减少解码中的工作区分配？",
            COVERAGE,
            [deepcopy(SOURCE)] if sources is None else sources,
            model,
            Deadline(120),
            progress=progress,
        )
        return (*result, deepcopy(model.trace.records))


def test_native_read_then_exact_quote_then_independent_review_publishes():
    requests, progress = [], []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert "offline-model-secret" not in request.content.decode()
        if is_review(payload):
            task = task_payload(payload)
            assert task["candidate"]["evidenceUses"] == [
                {"sourceId": SOURCE_ID, "spanId": None, "quote": QUOTE}
            ]
            assert task["evidence"] == [SOURCE]
            assert "tools" not in payload
            return reply(approval())
        assert [tool["function"]["name"] for tool in payload["tools"]] == ["read_sources"]
        tool_results = [message for message in payload["messages"] if message["role"] == "tool"]
        if not tool_results:
            assert task_payload(payload)["sourceCatalog"][0]["id"] == SOURCE_ID
            return reply(read_ids=[SOURCE_ID])
        assert BODY in unescape(tool_results[-1]["content"])
        return reply(draft())

    result, receipt, trace = execute(handler, progress=progress.append)

    assert len(requests) == 3
    assert result["abstract"] and result["taxonomy"]
    assert result["sections"][-1]["title"] == "建议阅读顺序"
    assert "evidenceUses" not in result
    assert receipt["status"] == "approved"
    assert receipt["readSourceIds"] == [SOURCE_ID]
    assert receipt["evidenceUses"] == [{"sourceId": SOURCE_ID, "spanId": None, "quote": QUOTE}]
    assert receipt["reads"] == [
        {
            "sourceId": SOURCE_ID,
            "characters": len(BODY),
            "sha256": sha256(BODY.encode()).hexdigest(),
            "evidenceLevel": SOURCE["evidenceLevel"],
        }
    ]
    assert progress == ["synthesizing", "reviewing"]
    assert [row["tool"] for row in trace if row["kind"] == "tool"] == ["read_sources"]


@pytest.mark.parametrize(
    "defect",
    [
        "unread",
        "fabricated_quote",
        "unknown_quote_source",
        "unknown_statement_source",
        "unknown_read_source",
    ],
)
def test_invalid_evidence_cannot_reach_independent_approval(defect):
    reviews = []

    def handler(request):
        payload = json.loads(request.content)
        if is_review(payload):
            reviews.append(payload)
            return reply(approval())
        has_tool_result = any(message["role"] == "tool" for message in payload["messages"])
        if defect != "unread" and not has_tool_result and not is_revision(payload):
            return reply(
                read_ids=["invented-source" if defect == "unknown_read_source" else SOURCE_ID]
            )
        invalid = draft()
        if defect == "fabricated_quote":
            invalid["evidenceUses"][0]["quote"] = (
                "Keeping the workspace eliminates all memory overhead."
            )
        if defect == "unknown_quote_source":
            invalid["evidenceUses"][0]["sourceId"] = "invented-source"
        if defect == "unknown_statement_source":
            invalid["sections"][0]["sourceIds"] = ["invented-source"]
        return reply(invalid)

    result, receipt, _ = execute(handler)

    assert result == {}
    assert receipt["status"] != "approved"
    assert len(receipt["attempts"]) == 3
    assert all("diagnostic" in attempt for attempt in receipt["attempts"])
    assert reviews == []
    if defect in {"unread", "unknown_read_source"}:
        assert receipt["readSourceIds"] == []


def test_rejected_review_feedback_is_used_to_revise_then_publish():
    reviewed_abstracts, revision_tasks = [], []
    feedback = "借鉴步骤缺少请求完成后的释放检查，请明确检查释放时机。"

    def handler(request):
        payload = json.loads(request.content)
        if is_review(payload):
            candidate = task_payload(payload)["candidate"]
            reviewed_abstracts.append(candidate["abstract"])
            if len(reviewed_abstracts) == 1:
                return reply(approval(approved=False, transferActionable=False, issues=[feedback]))
            assert "释放检查" in candidate["abstract"]
            return reply(approval())
        task = task_payload(payload)
        if is_revision(payload):
            revision_tasks.append(task)
            assert "tools" not in payload
            assert task["reviewIssues"]["issues"] == [feedback]
            assert task["previousDraft"]["abstract"] == reviewed_abstracts[0]
            assert task["evidence"] == [SOURCE]
            assert task["evidenceSpans"][0]["id"] == f"{SOURCE_ID}:span-1"
            return reply(
                {
                    "abstract": draft()["abstract"]
                    + "建议加入请求完成后的释放检查，避免复用延长导致缓冲滞留。"
                }
            )
        if not any(message["role"] == "tool" for message in payload["messages"]):
            return reply(read_ids=[SOURCE_ID])
        return reply(draft())

    result, receipt, _ = execute(handler)

    assert len(revision_tasks) == 1
    assert len(reviewed_abstracts) == 2
    assert result["abstract"] == reviewed_abstracts[-1]
    assert result["taxonomy"] == draft()["taxonomy"]
    assert result["researchQuestions"] == draft()["researchQuestions"]
    assert [
        {key: value for key, value in section.items() if key != "id"}
        for section in result["sections"]
    ] == draft()["sections"]
    assert len(receipt["reads"]) == 1
    assert [attempt["status"] for attempt in receipt["attempts"]] == ["needs_review", "approved"]


@pytest.mark.parametrize(
    "review_changes",
    [
        {"approved": False, "issues": ["缺少可操作的对照实验。"]},
        {"evidenceSupported": False},
        {"mechanismExplained": False},
        {"transferActionable": False},
        {"readingPrioritized": False},
        {"issues": ["来源无法支持这个比较。"]},
    ],
)
def test_repeated_rejection_or_inconsistent_approval_never_publishes(review_changes):
    review_count = 0

    def handler(request):
        nonlocal review_count
        payload = json.loads(request.content)
        if is_review(payload):
            review_count += 1
            return reply(approval(**review_changes))
        if is_revision(payload):
            return reply({})
        if not any(message["role"] == "tool" for message in payload["messages"]):
            return reply(read_ids=[SOURCE_ID])
        return reply(draft())

    result, receipt, _ = execute(handler)

    assert result == {}
    assert receipt["status"] == "needs_review"
    assert review_count == 3
    assert len(receipt["attempts"]) == 3
    assert len(receipt["reads"]) == 1
    assert all(attempt["status"] == "needs_review" for attempt in receipt["attempts"])


@pytest.mark.parametrize("empty_sources", [False, True])
def test_unavailable_model_or_no_sources_has_no_approved_synthesis(empty_sources):
    result, receipt = synthesize_research(
        "KV cache", COVERAGE, [] if empty_sources else [SOURCE], None, Deadline(10)
    )
    assert result == {}
    assert receipt["status"] == ("insufficient_evidence" if empty_sources else "unavailable")
    assert receipt["attempts"] == []
    assert receipt["readSourceIds"] == []


def test_real_model_transport_failure_is_bounded_and_does_not_publish():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503, json={"error": "temporarily unavailable"})

    result, receipt, _ = execute(handler)

    assert result == {}
    assert receipt["status"] != "approved"
    assert len(receipt["attempts"]) == 3
    assert len(calls) == 3
    assert all("diagnostic" in attempt for attempt in receipt["attempts"])


def test_tool_span_is_resolved_to_captured_text_before_review():
    span_id = f"{SOURCE_ID}:span-1"

    def handler(request):
        payload = json.loads(request.content)
        if is_review(payload):
            assert task_payload(payload)["candidate"]["evidenceUses"] == [
                {"sourceId": SOURCE_ID, "spanId": span_id, "quote": BODY}
            ]
            return reply(approval())
        outputs = [message for message in payload["messages"] if message["role"] == "tool"]
        if not outputs:
            return reply(read_ids=[SOURCE_ID])
        tool_text = unescape(outputs[-1]["content"])
        assert span_id in tool_text and "evidenceSpans" in tool_text
        result = draft()
        result["evidenceUses"] = [{"sourceId": SOURCE_ID, "spanId": span_id}]
        return reply(result)

    result, receipt, _ = execute(handler)

    assert result["abstract"] == draft()["abstract"]
    assert receipt["status"] == "approved"
    assert receipt["evidenceUses"] == [{"sourceId": SOURCE_ID, "spanId": span_id, "quote": BODY}]


def test_one_source_may_bind_distinct_spans_but_not_duplicate_bindings():
    source = {**SOURCE, "summary": BODY * 3}
    reader = EvidenceReader([source])
    output = reader.read_sources([SOURCE_ID])[0]
    spans = output["evidenceSpans"]
    assert len(spans) >= 2
    candidate = draft()
    candidate["evidenceUses"] = [
        {"sourceId": SOURCE_ID, "spanId": span["id"]} for span in spans[:2]
    ]

    reader.validate(candidate)

    assert candidate["evidenceUses"][0]["quote"] == source["summary"][:400]
    assert candidate["evidenceUses"][1]["quote"] == source["summary"][400:800]
    candidate["evidenceUses"].append(deepcopy(candidate["evidenceUses"][0]))
    with pytest.raises(CitationError):
        reader.validate(candidate)


@pytest.mark.parametrize("span_id", ["invented-span", "other-source:span-1"])
def test_fabricated_or_other_source_span_cannot_support_a_claim(span_id):
    other = {**SOURCE, "id": "other-source"}
    reader = EvidenceReader([SOURCE, other])
    reader.read_sources([SOURCE_ID, other["id"]])
    candidate = draft()
    candidate["evidenceUses"] = [{"sourceId": SOURCE_ID, "spanId": span_id}]
    with pytest.raises(CitationError):
        reader.validate(candidate)


def test_unknown_tool_source_can_be_corrected_without_fabricating_a_read_receipt():
    tool_outputs = []

    def handler(request):
        payload = json.loads(request.content)
        if is_review(payload):
            return reply(approval())
        outputs = [message for message in payload["messages"] if message["role"] == "tool"]
        if not outputs:
            return reply(read_ids=["invented-source"])
        if len(outputs) == 1:
            tool_outputs.append(unescape(outputs[0]["content"]))
            assert "unknownSourceIds" in tool_outputs[-1]
            assert "invented-source" in tool_outputs[-1]
            return reply(read_ids=[SOURCE_ID])
        assert BODY in unescape(outputs[-1]["content"])
        result = draft()
        result["evidenceUses"] = [{"sourceId": SOURCE_ID, "spanId": f"{SOURCE_ID}:span-1"}]
        return reply(result)

    result, receipt, trace = execute(handler)

    assert result and receipt["status"] == "approved"
    assert len(receipt["attempts"]) == 1
    assert receipt["readSourceIds"] == [SOURCE_ID]
    assert [row["sourceId"] for row in receipt["reads"]] == [SOURCE_ID]
    assert len([row for row in trace if row["kind"] == "tool"]) == 2


def test_failed_tool_attempt_does_not_exhaust_new_attempt_read_budget():
    extras = [{**SOURCE, "id": f"archived-source-{index}"} for index in range(12)]
    reader_attempt = 0

    def handler(request):
        nonlocal reader_attempt
        payload = json.loads(request.content)
        if is_review(payload):
            return reply(approval())
        assert not is_revision(payload)
        outputs = [message for message in payload["messages"] if message["role"] == "tool"]
        if len(payload["messages"]) == 2:
            reader_attempt += 1
        if reader_attempt == 1:
            if not outputs:
                return reply(read_ids=[source["id"] for source in extras[:6]])
            if len(outputs) == 1:
                return reply(read_ids=[source["id"] for source in extras[6:]])
            # Exhaust the bounded schema correction without producing a draft.
            return reply({})
        if not outputs:
            return reply(read_ids=[SOURCE_ID])
        result = draft()
        result["evidenceUses"] = [{"sourceId": SOURCE_ID, "spanId": f"{SOURCE_ID}:span-1"}]
        return reply(result)

    result, receipt, _ = execute(handler, sources=[*extras, SOURCE])

    assert result and receipt["status"] == "approved"
    assert reader_attempt == 2
    assert len(receipt["attempts"]) == 2
    assert {row["sourceId"] for row in receipt["reads"]} == {
        SOURCE_ID,
        *(source["id"] for source in extras),
    }
    assert len(receipt["reads"]) == 13


@pytest.mark.parametrize(
    ("field", "text", "source_addition"),
    [
        ("abstract", "建议在 FPGA 平台复用该缓冲。", ""),
        ("abstract", "作者报告延迟为 10 ms。", " Paired latency is 10 ms."),
        ("sections", "作者报告吞吐为 100 tok/s。", " Paired throughput is 100 tok/s."),
        ("taxonomy", "作者报告吞吐提升 50%。", " The author reports 50% gain."),
        (
            "researchQuestions",
            "建议固定三层模型，测量缓冲复用的分配次数。",
            " The tested model is five-layer.",
        ),
    ],
)
def test_unsupported_identifiers_measurements_or_architecture_never_reach_review(
    field, text, source_addition
):
    source = {**SOURCE, "summary": BODY + source_addition}
    reviews = []
    invalid = draft()
    if field == "sections":
        invalid[field][0]["paragraphs"] = [text]
    elif field == "taxonomy":
        invalid[field][0]["approach"] = text
    elif field == "researchQuestions":
        invalid[field] = [text]
    else:
        invalid[field] = text

    def handler(request):
        payload = json.loads(request.content)
        if is_review(payload):
            reviews.append(payload)
            return reply(approval())
        if is_revision(payload):
            assert field in task_payload(payload)["bindingError"]
            return reply({})
        if not any(message["role"] == "tool" for message in payload["messages"]):
            return reply(read_ids=[SOURCE_ID])
        return reply(invalid)

    result, receipt, _ = execute(handler, sources=[source])

    assert result == {} and receipt["status"] != "approved"
    assert len(receipt["attempts"]) == 3
    assert all(
        attempt["diagnostic"]["errorType"] == "CitationError" for attempt in receipt["attempts"]
    )
    assert reviews == []


def test_source_bound_capacity_padding_percentage_and_generic_metrics_are_allowed():
    source = {**SOURCE, "summary": BODY + " Padding consumes 12% of each block."}
    candidate = draft()
    candidate["sections"][0]["paragraphs"].append(
        "该设置的 padding 块浪费为12%，建议记录 CPU 分配次数、GPU 峰值显存与 TTFT。"
    )

    def handler(request):
        payload = json.loads(request.content)
        if is_review(payload):
            return reply(approval())
        if not any(message["role"] == "tool" for message in payload["messages"]):
            return reply(read_ids=[SOURCE_ID])
        return reply(candidate)

    result, receipt, _ = execute(handler, sources=[source])
    assert result and receipt["status"] == "approved"
    assert len(receipt["attempts"]) == 1


def test_program_binding_correction_then_scientific_revision_preserves_other_fields():
    invalid = draft()
    invalid["abstract"] += "建议移植到 FPGA。"
    feedback = "请明确独立参考输出和重复实验顺序，避免用分配次数代替正确性。"
    review_count = 0
    revisions = []
    revised_questions = [
        "建议固定输入和容量，以独立参考输出核对正确性，交叉重复比较复用与重分配，记录分配次数和离散度。"
    ]

    def handler(request):
        nonlocal review_count
        payload = json.loads(request.content)
        if is_review(payload):
            review_count += 1
            if review_count == 1:
                return reply(approval(approved=False, transferActionable=False, issues=[feedback]))
            reviewed = task_payload(payload)["candidate"]
            assert reviewed["researchQuestions"] == revised_questions
            return reply(approval())
        if is_revision(payload):
            task = task_payload(payload)
            revisions.append(task)
            assert "tools" not in payload
            if len(revisions) == 1:
                assert "FPGA" in task["bindingError"]
                return reply({"abstract": draft()["abstract"]})
            assert task["reviewIssues"]["issues"] == [feedback]
            return reply({"researchQuestions": revised_questions})
        if not any(message["role"] == "tool" for message in payload["messages"]):
            return reply(read_ids=[SOURCE_ID])
        return reply(invalid)

    result, receipt, _ = execute(handler)

    assert receipt["status"] == "approved"
    assert len(receipt["attempts"]) == 3 and len(revisions) == 2
    assert receipt["attempts"][0]["diagnostic"]["errorType"] == "CitationError"
    assert receipt["attempts"][1]["status"] == "needs_review"
    assert receipt["attempts"][2]["status"] == "approved"
    assert result["abstract"] == draft()["abstract"]
    assert result["taxonomy"] == draft()["taxonomy"]
    assert result["researchQuestions"] == revised_questions
    assert len(receipt["reads"]) == 1


def test_role_model_switch_uses_paid_model_and_keeps_transport_and_trace_alive():
    model_names = []

    class TrackedTransport(httpx.MockTransport):
        closed = False

        def close(self):
            self.closed = True
            super().close()

    def handler(request):
        model_names.append(json.loads(request.content)["model"])
        return reply({})

    transport = TrackedTransport(handler)
    config = ModelConfig(
        base_url="https://opencode.ai/inference/go/openai/v1",
        model="deepseek-v4.1-flash",
        provider="opencode-go",
    )
    with LLMClient(config, api_key="offline-model-secret", transport=transport) as model:
        reviewer = model.with_role_model("review", "deepseek-v4-pro")
        assert reviewer.config.model == "deepseek-v4-pro"
        assert model.config.model == "deepseek-v4.1-flash"
        assert reviewer.trace is model.trace
        with reviewer:
            reviewer.complete("review", [{"role": "user", "content": "{}"}], Budget("review"))
        assert not transport.closed
        model.complete("research", [{"role": "user", "content": "{}"}], Budget("research"))
        assert [record["model"] for record in model.trace.records if record["kind"] == "llm"] == [
            "deepseek-v4-pro",
            "deepseek-v4.1-flash",
        ]

    assert model_names == ["deepseek-v4-pro", "deepseek-v4.1-flash"]
    assert transport.closed


def test_opencode_reader_uses_independent_review_model_in_actual_requests():
    model_names = []
    config = ModelConfig(
        base_url="https://opencode.ai/inference/go/openai/v1",
        model="deepseek-v4.1-flash",
        provider="opencode-go",
    )

    def handler(request):
        payload = json.loads(request.content)
        model_names.append(payload["model"])
        if is_review(payload):
            assert payload["model"] == "deepseek-v4-pro"
            return reply(approval())
        assert payload["model"] == "deepseek-v4.1-flash"
        if not any(message["role"] == "tool" for message in payload["messages"]):
            return reply(read_ids=[SOURCE_ID])
        return reply(draft())

    result, receipt, trace = execute(handler, config=config)

    assert result and receipt["status"] == "approved"
    assert receipt["reviewModel"] == "deepseek-v4-pro"
    assert model_names == ["deepseek-v4.1-flash", "deepseek-v4.1-flash", "deepseek-v4-pro"]
    assert [row["model"] for row in trace if row["kind"] == "llm"] == model_names


def test_technical_identifier_must_belong_to_the_particular_cited_source():
    other = {**SOURCE, "id": "other-source", "summary": BODY + " FPGA support is available."}
    reader = EvidenceReader([SOURCE, other])
    reader.read_sources([SOURCE_ID, other["id"]])
    candidate = draft()
    candidate["sections"][0]["paragraphs"] = ["该 PR 支持 FPGA 缓冲复用。"]
    with pytest.raises(CitationError, match="FPGA"):
        reader.validate(candidate)
