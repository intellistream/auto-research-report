import base64
import gzip
import json
from pathlib import Path

import httpx
import pytest

from sage_vllm_daily.agents import Budget, HarnessError
from sage_vllm_daily.agents.section import SectionClassifier, compact_section_input
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.report_sections import (
    SECTION_DEFINITIONS,
    ReportSectionAssignment,
    valid_section_verification,
)
from sage_vllm_daily.schemas import Analysis, EvidenceCard, EvidenceCardV2, EvidenceItem


@pytest.fixture
def card():
    result = EvidenceCardV2.model_validate_json(
        Path("examples/review/correct.json").read_text("utf-8")
    )
    result.report_section = ReportSectionAssignment(
        section_id="papers", reason="Paper source", evidence_item_ids=["excerpt"]
    )
    return result


@pytest.fixture
def pr_card(snapshot, annotation):
    event = snapshot.events[0]
    return EvidenceCard(
        event=event,
        analysis=Analysis.model_validate(annotation),
        analysis_source="llm",
        evidence_items=[
            EvidenceItem(
                item_id="body",
                source_type="pr_body",
                locator=str(event.url),
                text=event.body,
                retrieved_at=event.observed_at,
                retrieved_round=0,
            )
        ],
        report_section=ReportSectionAssignment(
            section_id="prefill", reason="Current input computation", evidence_item_ids=["body"]
        ),
    )


def classifier(card, outputs, max_tokens=10000):
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        output = outputs[len(requests) - 1]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": output if isinstance(output, str) else json.dumps(output)
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            },
        )

    agent = SectionClassifier(
        ModelConfig(base_url="https://offline.invalid/v1", model="test"),
        budget=Budget(card.card_id, max_tokens=max_tokens),
        api_key="offline",
        transport=httpx.MockTransport(handle),
    )
    return agent, requests


def response(decision="supported", section_id="papers", refs=None):
    raw = role_response(section_id, refs=refs)
    raw.pop("section_id")
    raw["supported"] = decision == "supported"
    return raw


def role_response(section_id="papers", primary="s1", refs=None):
    return dict(
        primary_change="Primary source operation",
        primary_span_id=primary,
        context_only="No distinct incidental capability",
        section_id=section_id,
        reason="Source establishes the primary responsibility",
        evidence_span_ids=["s1"] if refs is None else refs,
    )


@pytest.mark.parametrize("missing", ["absent", "null"])
def test_empty_candidate_uses_proposal_then_review_without_status_protocol(pr_card, missing):
    card = pr_card
    card.report_section = (
        None
        if missing == "absent"
        else ReportSectionAssignment(
            section_id=None, reason="Placement missing", status="needs_review"
        )
    )
    agent, requests = classifier(card, [role_response("prefill"), response(section_id="prefill")])
    result = agent.verify(card)
    assert valid_section_verification(result)
    first = json.loads(requests[0]["messages"][-1]["content"].split("\n", 1)[1].rsplit("\n", 1)[0])
    second = json.loads(requests[1]["messages"][-1]["content"].split("\n", 1)[1].rsplit("\n", 1)[0])
    assert "candidate" not in first
    assert second["candidate"] == {"section_id": "prefill"}
    assert "decision" not in requests[0]["messages"][0]["content"]
    assert agent.budget.tokens == 40


def test_primary_evidence_must_be_selected_and_cited(pr_card):
    bad = response(section_id="prefill")
    bad["primary_span_id"] = "invented"
    agent, requests = classifier(pr_card, [bad])
    result = agent.verify(pr_card)
    assert not valid_section_verification(result)
    assert len(requests) == 1


def test_archived_placement_uses_an_independent_approval_and_binds_the_original_hunk(pr_card):
    source = "model/attention.py\n@@ -1,2 +1,2 @@\n-old projection\n+batched projection"
    agent, requests = classifier(pr_card, [role_response("decode"), role_response("decode")])
    before = pr_card.model_dump()
    receipt = agent.confirm_archived("Batch attention projection", {"diff:head": source})
    assert receipt["section_id"] == "decode"
    assert receipt["source_id"] == "diff:head"
    assert receipt["quote"] == source
    assert len(requests) == 2
    assert "独立栏目复核" in requests[1]["messages"][0]["content"]
    assert pr_card.model_dump() == before


def test_archived_reclassification_checks_alternative_without_hinting_at_first(pr_card):
    agent, requests = classifier(pr_card, [role_response("decode"), response(section_id="decode")])
    receipt = agent.confirm_archived(
        "Improve projection", {"body": "Projection changes."}, candidate="prefill"
    )
    assert receipt["section_id"] == "decode"
    first, second = (
        json.loads(req["messages"][-1]["content"].split("\n", 1)[1].rsplit("\n", 1)[0])
        for req in requests
    )
    assert "candidate" not in first
    assert second["candidate"] == {"section_id": "decode"}


@pytest.mark.parametrize("supports_original", [True, False])
def test_archived_reclassification_checks_the_original_only_after_the_alternative_is_rejected(
    pr_card,
    supports_original,
):
    source = "Input preparation builds and reuses indices for queued prompts."
    agent, requests = classifier(
        pr_card,
        [
            role_response("decode"),
            response("reclassify", "decode"),
            response("supported" if supports_original else "reclassify", "request_scheduling"),
        ],
    )
    receipt = agent.confirm_archived(
        "Reuse input preparation", {"body": source}, candidate="request_scheduling"
    )
    if supports_original:
        assert receipt["section_id"] == "request_scheduling"
        assert receipt["source_id"] == "body" and receipt["quote"] == source
    else:
        assert receipt is None
    payloads = [
        json.loads(req["messages"][-1]["content"].split("\n", 1)[1].rsplit("\n", 1)[0])
        for req in requests
    ]
    assert "candidate" not in payloads[0]
    assert [item["candidate"]["section_id"] for item in payloads[1:]] == [
        "decode",
        "request_scheduling",
    ]


def test_review_cannot_anchor_on_old_rationale(pr_card):
    pr_card.report_section.reason = "Unfounded decoder-only rationale"
    agent, requests = classifier(pr_card, [response(section_id="prefill")])
    result = agent.verify(pr_card)
    assert valid_section_verification(result)
    assert "Unfounded decoder-only rationale" not in json.dumps(requests)


def test_rejected_existing_class_is_reproposed_not_immediately_confirmed(pr_card):
    denied = role_response()
    denied.pop("section_id")
    denied["supported"] = False
    agent, requests = classifier(pr_card, [denied, role_response("decode")])
    result = agent.verify(pr_card)
    assert result.report_section.section_id == "decode"
    assert result.report_section.status == "proposed"
    assert not valid_section_verification(result)
    assert len(requests) == 2


def test_reproposal_receives_source_checked_rejection_without_treating_it_as_fact(pr_card):
    denied = response("reclassify", "prefill")
    denied.update(
        primary_change="The change prepares shared graph indices before execution",
        context_only="Speculation is a supported caller, not the modified algorithm",
        reason="Prefill is an execution context, not the primary change",
    )
    before = pr_card.model_dump(exclude={"report_section"})
    agent, requests = classifier(pr_card, [denied, role_response("request_scheduling")])
    result = agent.verify(pr_card)
    proposal = json.loads(
        requests[1]["messages"][-1]["content"].split("\n", 1)[1].rsplit("\n", 1)[0]
    )
    feedback = proposal["rejected_candidate"]
    assert feedback == {
        "section_id": "prefill",
        **{k: v for k, v in denied.items() if k != "supported"},
    }
    assert "candidate" not in proposal
    assert feedback["primary_span_id"] in {s["span_id"] for s in proposal["source_spans"]}
    assert "不是新事实" in requests[1]["messages"][0]["content"]
    assert result.report_section.section_id == "request_scheduling"
    assert result.report_section.status == "proposed"
    assert not valid_section_verification(result)
    assert result.model_dump(exclude={"report_section"}) == before
    assert pr_card.report_section.section_id == "prefill"
    assert len(requests) == 2


def test_reproposal_may_preserve_the_original_candidate_after_a_false_rejection(pr_card):
    agent, requests = classifier(
        pr_card, [response("reclassify", "prefill"), role_response("prefill")]
    )
    result = agent.verify(pr_card)
    assert result.report_section.section_id == "prefill"
    assert result.report_section.status == "proposed"
    assert not valid_section_verification(result)
    assert len(requests) == 2


def test_empty_reproposal_preserves_existing_candidate_without_confirmation(pr_card):
    approved, _ = classifier(pr_card, [response(section_id="prefill")])
    card = approved.verify(pr_card)
    assert valid_section_verification(card)
    before = card.model_dump(exclude={"report_section"})
    original_reason = card.report_section.reason
    agent, requests = classifier(
        card, [response("reclassify", "prefill"), role_response(None, primary=None)]
    )
    result = agent.verify(card)
    assert result.report_section.section_id == "prefill"
    assert result.report_section.reason == original_reason
    assert result.report_section.status == "proposed"
    assert result.report_section.verification is None
    assert not valid_section_verification(result)
    assert result.model_dump(exclude={"report_section"}) == before
    assert valid_section_verification(card), "the input Card is not mutated"
    assert len(requests) == 2
    assert agent.trace.records[-1]["reason"] == "reproposal_without_supported_replacement"


def test_initially_empty_candidate_can_remain_empty(pr_card):
    pr_card.report_section = None
    agent, requests = classifier(pr_card, [role_response(None, primary=None)])
    result = agent.verify(pr_card)
    assert result.report_section.section_id is None
    assert result.report_section.status == "needs_review"
    assert not valid_section_verification(result)
    assert len(requests) == 1


@pytest.mark.parametrize("probe", [1, 2, 3])
def test_empty_reproposal_keeps_nonempty_archived_reader_prose(probe):
    archive = Path(
        "docs/quality-cases/section-primary-role-20261104/preservation-artifacts.json.gz"
    )
    files = json.loads(gzip.decompress(archive.read_bytes()))["files"]
    row = json.loads(base64.b64decode(files[f"cases/card-{probe}/input.json"]))
    card = EvidenceCard.model_validate(row["initial"])
    assert card.report_content is not None
    card.report_section = ReportSectionAssignment(
        section_id="prefill",
        reason="Existing unconfirmed candidate",
        evidence_item_ids=[card.evidence_items[0].item_id],
    )
    before = card.model_dump(mode="json", exclude={"report_section"})
    agent, requests = classifier(card, [response("reclassify"), role_response(None, primary=None)])
    agent.api_key = "offline-prose-fixture-credential"
    result = agent.verify(card)
    assert result.report_section.section_id == "prefill"
    assert result.report_section.status == "proposed"
    assert result.report_section.verification is None
    assert result.model_dump(mode="json", exclude={"report_section"}) == before
    assert len(requests) == 2


def test_rejection_with_fabricated_source_never_reaches_a_reproposal(pr_card):
    denied = response("reclassify", "prefill", refs=["fabricated"])
    agent, requests = classifier(pr_card, [denied])
    result = agent.verify(pr_card)
    assert len(requests) == 1
    assert result.report_section.section_id == "prefill"
    assert not valid_section_verification(result)


def test_approval_cannot_select_a_different_class(pr_card):
    raw = role_response("decode")
    raw["supported"] = True
    agent, requests = classifier(pr_card, [raw])
    with pytest.raises(HarnessError):
        agent.verify(pr_card)
    assert pr_card.report_section.section_id == "prefill"
    assert len(requests) == 1


def test_rejected_candidate_survives_reproposal_budget_failure(pr_card):
    before = pr_card.model_dump(exclude={"report_section"})
    agent, requests = classifier(pr_card, [response("reclassify")], max_tokens=20)
    result = agent.verify(pr_card)
    assert result.report_section.section_id == pr_card.report_section.section_id
    assert result.report_section.status == "proposed"
    assert not valid_section_verification(result)
    assert result.model_dump(exclude={"report_section"}) == before
    assert len(requests) == 1
    assert agent.trace.records[-1]["reason"] == "BudgetExceeded"


@pytest.mark.parametrize("unsupported_boolean", ["false", 1, None])
def test_approval_requires_real_boolean(pr_card, unsupported_boolean):
    card = pr_card
    raw = response(section_id="prefill")
    raw["supported"] = unsupported_boolean
    agent, requests = classifier(card, [raw])
    with pytest.raises(HarnessError):
        agent.verify(card)
    assert len(requests) == 1


def test_receipt_and_only_placement_changes(card):
    agent, requests = classifier(card, [response()])
    result = agent.verify(card)
    assert valid_section_verification(result)
    assert result.model_dump(exclude={"report_section"}) == card.model_dump(
        exclude={"report_section"}
    )
    assert result is not card
    assert requests == []
    assert agent.budget.tokens == 0
    assert result.report_section.verification.model == "source-kind-rule"


def test_approval_repairs_invalid_json_once(pr_card):
    card = pr_card
    agent, requests = classifier(card, ["{invalid json", response(section_id="prefill")])
    assert valid_section_verification(agent.verify(card))
    assert len(requests) == 2
    assert agent.budget.tokens == 40
    assert "{invalid json" not in json.dumps(requests[1])


def test_invalid_support_cannot_confirm(pr_card):
    agent, requests = classifier(pr_card, [response(refs=["missing"])])
    result = agent.verify(pr_card)
    assert not valid_section_verification(result)
    assert result.report_section.status != "confirmed"
    assert len(requests) == 1


def test_correction_requires_later_independent_approval(pr_card):
    agent, requests = classifier(
        pr_card, [response("reclassify"), role_response("decode"), response()]
    )
    revised = agent.verify(pr_card)
    assert revised.report_section.section_id == "decode"
    assert revised.report_section.status == "proposed"
    assert not valid_section_verification(revised)
    assert len(requests) == 2
    result = agent.verify(revised)
    assert valid_section_verification(result)
    assert len(requests) == 3
    assert result.model_dump(exclude={"report_section"}) == pr_card.model_dump(
        exclude={"report_section"}
    )


def test_same_section_replaces_unsupported_exclusive_reason(pr_card):
    pr_card.report_section.section_id = "decode"
    pr_card.report_section.reason = "Only decode uses this kernel."
    raw = response(section_id="decode")
    raw["reason"] = "Shared model compute; current source does not establish a dominant phase."
    agent, _ = classifier(pr_card, [raw])
    result = agent.verify(pr_card)
    assert result.report_section.reason == raw["reason"]
    assert valid_section_verification(result)
    assert result.model_dump(exclude={"report_section"}) == pr_card.model_dump(
        exclude={"report_section"}
    )


def test_proposal_short_schema_and_shared_budget(pr_card):
    raw = role_response("prefill")
    agent, requests = classifier(pr_card, [raw])
    result = agent.propose(pr_card.event, pr_card.evidence_items)
    assert result.status == "proposed"
    assert result.taxonomy_version == "inference-v2"
    assert result.evidence_item_ids == ["body"]
    assert agent.budget.tokens == 20
    assert len(requests) == 1
    system = requests[0]["messages"][0]["content"]
    assert "category" not in system and "performance_summary" not in system
    schema = json.loads(system.split("\nFinal JSON schema:\n", 1)[1])
    section_options = schema["properties"]["section_id"]["anyOf"][0]["enum"]
    assert set(section_options) == {key for key, _ in SECTION_DEFINITIONS if key != "papers"}
    assert {"output_return", "resource_reclaim"} <= set(section_options)
    assert "output_reclamation" not in section_options


def test_second_reclassification_cannot_confirm(pr_card):
    agent, requests = classifier(
        pr_card, [response("reclassify", "decode"), response("reclassify", "prefill")]
    )
    result = agent.verify(pr_card)
    assert result.report_section.status == "proposed"
    assert not valid_section_verification(result)
    assert len(requests) == 2


def test_proposal_requires_all_fields_and_no_writer_fields(pr_card):
    agent, requests = classifier(pr_card, [dict(section_id="prefill", reason="Missing refs")])
    with pytest.raises(HarnessError):
        agent.propose(pr_card.event, pr_card.evidence_items)
    assert len(requests) == 1


def test_empty_source_cannot_be_classified(pr_card):
    raw = role_response("prefill")
    agent, requests = classifier(pr_card, [raw])
    result = agent.propose(pr_card.event, [])
    assert result.section_id is None and result.status == "needs_review"
    assert len(requests) == 1


def test_stage_and_historical_headings_preserved(card):
    card.evidence_items[0].text = (
        "## Historical prefill profiling\n\nOld input-only benchmark.\n\n"
        "## Current common compute change\n\nShared kernel now serves both phases."
    )
    payload, _ = compact_section_input(card)
    text = "\n".join(s["text"] for s in payload["source_spans"])
    assert "## Historical prefill profiling" in text
    assert "## Current common compute change" in text


def test_nonempty_report_content_unchanged(pr_card):
    from sage_vllm_daily.editorial.card_output import assemble_report_card
    from sage_vllm_daily.editorial.protected_results import UnitPacket

    text = pr_card.evidence_items[0].text
    packet = UnitPacket.model_validate(
        dict(
            sources={"body": text},
            contexts=[dict(context_id="c")],
            units=[
                dict(
                    kind="statement",
                    unit_id="u",
                    context_id="c",
                    subject="Source",
                    metric="scope",
                    predicate="Original source statement",
                    source_refs=[dict(source_id="body", quote=text)],
                )
            ],
        )
    )
    card = assemble_report_card(pr_card, intro="Original writer introduction.", packet=packet)
    agent, _ = classifier(card, [response(section_id="prefill")])
    result = agent.verify(card)
    assert result.report_content is not None
    assert result.report_content.model_dump() == card.report_content.model_dump()
    assert result.event.body == card.event.body
    assert result.analysis.model_dump() == card.analysis.model_dump()
    assert valid_section_verification(result)


def test_second_transport_failure_retains_candidate(pr_card):
    card = pr_card
    card.report_section = None
    agent, _ = classifier(card, [])
    calls = []

    def run(payload, **kwargs):
        from sage_vllm_daily.agents.section import _Proposal

        calls.append(payload)
        if len(calls) == 2:
            raise httpx.ReadTimeout("offline failure")
        return _Proposal(**role_response("prefill"))

    agent._run = run
    result = agent.verify(card)
    assert result.report_section.status == "proposed"
    assert not valid_section_verification(result)
    assert agent.trace.records[-1]["reason"] == "ReadTimeout"


def test_missing_candidate_requires_independent_support(pr_card):
    card = pr_card
    card.report_section = None
    agent, requests = classifier(card, [role_response("prefill"), response(section_id="prefill")])
    result = agent.verify(card)
    assert valid_section_verification(result)
    assert len(requests) == 2


def test_second_call_budget_failure_retains_proposal(pr_card):
    card = pr_card
    card.report_section = None
    agent, requests = classifier(card, [role_response("prefill")], max_tokens=20)
    result = agent.verify(card)
    assert result.report_section.section_id == "prefill"
    assert result.report_section.status == "proposed"
    assert not valid_section_verification(result)
    assert len(requests) == 1


@pytest.mark.parametrize("mutation", ["source", "reason", "id", "policy", "body"])
def test_receipt_invalidated(card, mutation):
    agent, _ = classifier(card, [response()])
    result = agent.verify(card)
    if mutation == "source":
        result.evidence_items[0].text += " Changed"
    elif mutation == "reason":
        result.report_section.reason = "Changed"
    elif mutation == "id":
        result.report_section.section_id = "decode"
    elif mutation == "body":
        result.problem.text += " Changed"
    else:
        result.report_section.verification.policy_revision = "obsolete"
    assert not valid_section_verification(result)


def test_compact_sources_exact_bounded_and_omission_visible(card):
    card.evidence_items[0].text = (
        "Current shared kernel improves prefill. Decode is unchanged.\n\n"
        "| stage | before | after |\n| prefill | 10 | 5 |\n\n"
        "```python\nprint(1)\n```\n\n" + "x" * 6000
    )
    payload, owners = compact_section_input(card)
    spans = payload["source_spans"]
    assert sum(len(s["text"]) for s in spans) <= 5000
    assert all(s["text"] in card.evidence_items[0].text for s in spans)
    assert all("|" not in s["text"] and "print" not in s["text"] for s in spans)
    assert payload["omitted"] and payload["truncated"]
    assert owners == {"s1": "excerpt"}


def test_change_heading_keeps_implementation_list_in_compact_source(card):
    implementation = (
        "This change:\r\n\r\n- Bind shared graph input indices.\r\n- Reuse buffers for all groups."
    )
    card.evidence_items[0].text = "Current background " + "x" * 4830 + "\r\n\r\n" + implementation
    payload, _ = compact_section_input(card)
    assert any(implementation in span["text"] for span in payload["source_spans"])
    assert all(span["text"] in card.evidence_items[0].text for span in payload["source_spans"])
    assert sum(len(span["text"]) for span in payload["source_spans"]) <= 5000
