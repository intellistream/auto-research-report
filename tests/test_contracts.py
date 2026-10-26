from datetime import date

import pytest
from pydantic import ValidationError

from sage_vllm_daily.collectors.snapshot import select_events
from sage_vllm_daily.schemas import Analysis, EvidenceCard, RawEvent


def test_beijing_window_includes_start_excludes_end(snapshot):
    events = select_events(snapshot.events, date(2026, 10, 24))
    assert [event.pr_number for event in events] == [1, 2, 3]


def test_replayed_event_is_not_duplicated(snapshot):
    event = snapshot.events[0]
    assert select_events([event, event], date(2026, 10, 24)) == [event]


def test_conflicting_duplicate_fails(snapshot):
    event = snapshot.events[0]
    conflict = event.model_copy(update={"status": "merged"})
    with pytest.raises(ValueError, match="Conflicting"):
        select_events([event, conflict], date(2026, 10, 24))


def test_timezone_is_required(snapshot):
    data = snapshot.events[0].model_dump(mode="json")
    data["occurred_at"] = "2026-10-24T00:00:00"
    with pytest.raises(ValidationError):
        RawEvent.model_validate(data)


def test_real_event_cannot_point_at_another_pr(snapshot):
    data = snapshot.events[0].model_dump(mode="json")
    data.update(provenance="github", url="https://github.com/vllm-project/vllm/pull/99")
    with pytest.raises(ValidationError, match="PR URL"):
        RawEvent.model_validate(data)


def test_fabricated_quote_is_rejected(snapshot, annotation):
    annotation["evidence_quotes"] = ["Throughput improved by 99 percent."]
    with pytest.raises(ValidationError, match="verbatim"):
        EvidenceCard(
            event=snapshot.events[0], analysis=Analysis(**annotation), analysis_source="fixture"
        )


def test_relevant_card_requires_nonempty_evidence(annotation):
    annotation["evidence_quotes"] = ["  "]
    with pytest.raises(ValidationError, match="source quote"):
        Analysis(**annotation)
