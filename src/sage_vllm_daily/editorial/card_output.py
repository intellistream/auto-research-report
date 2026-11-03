"""Public producer API: attach an already checked result assembly to its card."""

from sage_vllm_daily.contracts.card_content import CardReportContent, report_input_digest
from sage_vllm_daily.editorial.protected_results import ResultAssembly, UnitPacket, assemble_results
from sage_vllm_daily.schemas import EvidenceCard


def attach_report_content(
    card: EvidenceCard, *, packet: UnitPacket, assembly: ResultAssembly
) -> EvidenceCard:
    """Return a validated copy; preserve review status and all original card fields.

    Caller supplies the checked packet and actual writer output. This function
    neither infers measurements from prose nor grants review approval.
    """
    card = EvidenceCard.model_validate(card.model_dump(mode="json"))
    data = card.model_dump(mode="json")
    content = CardReportContent(
        **assembly.model_dump(mode="json"),
        card_id=card.card_id,
        input_digest=report_input_digest(data),
        packet=packet,
    )
    data["report_content"] = content.model_dump(mode="json")
    return EvidenceCard.model_validate(data)


def assemble_report_card(card: EvidenceCard, *, intro: str, packet: UnitPacket) -> EvidenceCard:
    """Assemble protected prose and write the resulting producer output into Card."""
    return attach_report_content(card, packet=packet, assembly=assemble_results(intro, packet))
