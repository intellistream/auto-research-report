"""Deterministic policy: a model cannot extend budgets or approve its own work."""

from sage_vllm_daily.contracts.research import Decision, DecisionInput


def decide(state: DecisionInput) -> Decision:
    review = state.review
    blocking = [f for f in review.findings if f.severity == "blocking"]
    if review.verdict == "pass":
        action, reason = "accept", "All required checks passed"
    elif any(f.suggested_action == "human_review" for f in blocking):
        action, reason = "human_review", "A blocking finding requires human review"
    elif state.round >= state.max_rounds or state.remaining_tokens == 0:
        action, reason = "unresolved", "Round or model budget exhausted"
    elif state.repeated_findings_without_progress:
        action, reason = "unresolved", "Repeated findings without new evidence or resolution"
    elif review.verdict == "unresolved":
        action, reason = "unresolved", "Review reports unresolved evidence"
    elif review.verdict == "needs_evidence" or any(
        f.suggested_action == "retrieve" for f in blocking
    ):
        action = "retrieve" if state.remaining_requests else "unresolved"
        reason = (
            "Targeted evidence needed" if state.remaining_requests else "Retrieval budget exhausted"
        )
    else:
        action, reason = "revise", "Revise analysis using available evidence"
    return Decision(
        task_id=review.task_id,
        analysis_revision=review.analysis_revision,
        action=action,
        finding_ids=[f.finding_id for f in review.findings],
        reason=reason,
    )
