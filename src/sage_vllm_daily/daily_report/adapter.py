"""Read the explicit display projection or the legacy synthetic handoff."""

from sage_vllm_daily.contracts.daily_report import DailyReportInput, DisplayCard, ReportContent

REPOSITORIES = {"vllm-project/vllm": "upstream", "vllm-project/vllm-ascend": "ascend"}


def adapt_cards(batch: DailyReportInput) -> list[DisplayCard]:
    result = list(batch.pending_cards)
    source_bound_candidates = {
        raw["card_id"] for raw in batch.cards if raw.get("display_source_bound_candidate")
    }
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
            if event.get("subject_type") == "arxiv_paper" or event.get("source_type") == "arxiv":
                from sage_vllm_daily.schemas import PaperEvent, PaperSubject

                paper = (
                    PaperSubject if event.get("subject_type") == "arxiv_paper" else PaperEvent
                ).model_validate(event)
                card_id = raw.get("card_id") or (
                    paper.subject_id if isinstance(paper, PaperSubject) else paper.event_id
                )
                source_type = "paper"
                work_id = "paper:" + paper.arxiv_id + (paper.version or "")
            else:
                card_id = raw["card_id"] if "card_id" in raw else event["event_id"]
                repository, number = event["repository"], event["pr_number"]
                if type(number) is not int or number < 1:
                    raise ValueError("invalid PR identity")
                source_type = REPOSITORIES[repository]
                work_id = f"github:{repository}#{number}"
        if raw.get("report_section") is not None and not raw.get("display_needs_review", False):
            from sage_vllm_daily.daily_report.production import SECTION_CHAPTER

            assignment = raw["report_section"]
            if (
                assignment.get("taxonomy_version") != "inference-v2"
                or assignment.get("status") != "confirmed"
                or SECTION_CHAPTER.get(assignment.get("section_id")) != content.chapter
            ):
                raise ValueError(
                    "display chapter requires current confirmed upstream classification"
                )
        if (source_type == "paper") != (content.chapter == "papers"):
            raise ValueError("paper identity and delivered chapter disagree")
        result.append(
            DisplayCard(
                card_id=card_id,
                work_id=work_id,
                source_type=source_type,
                content=content,
                needs_review=raw.get("display_needs_review", False),
            )
        )
    for card in result:
        if (card.source_type == "paper") != (card.content.chapter == "papers"):
            raise ValueError("paper identity and delivered chapter disagree")
        if (
            card.content.location_basis in {"title_hint", "default_scheduling"}
            and not card.needs_review
        ):
            raise ValueError("provisional diagram locations require a review marker")
        if card.content.location_basis == "reader_verified" and not card.content.reader_checked:
            raise ValueError("reader-confirmed locations require source-checked display content")
        if (
            card.content.location_basis == "default_scheduling"
            and card.content.chapter != "scheduling"
        ):
            raise ValueError("default diagram location must be scheduling")
        expected = [] if card.source_type == "paper" else [card.content.chapter]
        if card.content.diagram_nodes != expected:
            raise ValueError("current input requires a unique chapter diagram location")
    if len({c.card_id for c in result}) != len(result):
        raise ValueError("duplicate Card identity")
    if len({c.work_id for c in result}) != len(result):
        raise ValueError("multiple Cards for one work; input must deliver one final Card per work")
    if batch.pr_outcomes is not None:
        displayed = {
            c.work_id: "pending" if c.needs_review else "included"
            for c in result
            if c.source_type != "paper"
        }
        expected = {
            f"github:{row.candidate.repository}#{row.candidate.pr_number}": row.status
            for row in batch.pr_outcomes
            if row.status != "excluded"
        }
        if displayed != expected:
            raise ValueError("Displayed PRs do not match the candidate outcomes")
    if batch.reader_ready_ids is not None:
        # Release markers belong to the display projection, never the archived Card.
        result = [
            card.model_copy(update={"needs_review": card.card_id not in batch.reader_ready_ids})
            for card in result
            if card.card_id in batch.reader_ready_ids or batch.reader_draft_ids is not None
        ]
    if batch.reader_draft_ids is not None:
        result = [card for card in result if card.card_id in batch.reader_draft_ids]
    return sorted(
        (
            c
            for c in result
            if (
                not c.needs_review
                or c.card_id in source_bound_candidates
                or (
                    batch.pending_in_body
                    and (c.source_type != "paper" or batch.pending_papers_in_body)
                )
            )
        ),
        key=lambda c: c.work_id,
    )
