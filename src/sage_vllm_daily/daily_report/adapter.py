"""Read the explicit display projection or the legacy synthetic handoff."""

from sage_vllm_daily.contracts.daily_report import DailyReportInput, DisplayCard, ReportContent

REPOSITORIES = {"vllm-project/vllm": "upstream", "vllm-project/vllm-ascend": "ascend"}


def adapt_cards(batch: DailyReportInput) -> list[DisplayCard]:
    result = []
    for raw in batch.cards:
        content = ReportContent.model_validate(
            raw["display_content"] if "display_content" in raw else raw["report_content"],
            strict=True,
        )
        # Existing v2 origin identity, or the existing v1 event identity.
        if "origin" in raw:
            origin = raw["origin"]
            card_id = raw["card_id"]
            if origin["kind"] == "github_pr":
                repository, number = origin["repository"], origin["pr_number"]
                source_type = REPOSITORIES[repository]
                if type(number) is not int or number < 1:
                    raise ValueError("invalid PR identity")
                work_id = f"github:{repository}#{number}"
            elif origin["kind"] == "paper":
                source_type = "paper"
                identifier = origin["identifier"]
                if not isinstance(identifier, str) or not identifier.strip():
                    raise ValueError("missing paper identity")
                work_id = "paper:" + identifier
            else:
                raise ValueError("unsupported origin kind for this report template")
        else:
            event = raw["event"]
            # A v1 card's `event` is either a legacy RawEvent or an analysis subject
            # (PullRequestSubject / PaperSubject); only the legacy event names its ID
            # `event_id`, and a default argument would be evaluated even when
            # `card_id` is present, so the lookup is explicit.
            card_id = raw.get("card_id") or event.get("subject_id") or event["event_id"]
            if event.get("subject_type") == "arxiv_paper":
                source_type = "paper"
                work_id = "paper:" + event["arxiv_id"]
            else:
                repository, number = event["repository"], event["pr_number"]
                if type(number) is not int or number < 1:
                    raise ValueError("invalid PR identity")
                source_type = REPOSITORIES[repository]
                work_id = f"github:{repository}#{number}"
        if (source_type == "paper") != (content.chapter == "papers"):
            raise ValueError("paper identity and delivered chapter disagree")
        result.append(
            DisplayCard(card_id=card_id, work_id=work_id, source_type=source_type, content=content)
        )
    if len({c.card_id for c in result}) != len(result):
        raise ValueError("duplicate Card identity")
    if len({c.work_id for c in result}) != len(result):
        raise ValueError("multiple Cards for one work; input must deliver one final Card per work")
    return sorted(result, key=lambda c: c.work_id)
