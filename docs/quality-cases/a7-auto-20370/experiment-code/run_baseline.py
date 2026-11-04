"""Production SearchEvents -> AnalyzeEvents -> SearchAgent, without oracle facts."""
import json
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1] / "auto-research-report"
sys.path.insert(0, str(REPO / "src"))
from sage_vllm_daily.agents.research import ResearchAgent
from sage_vllm_daily.agents.search import SearchAgent
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.stages import PreparedInput
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
from sage_vllm_daily.schemas import LoopGuardConfig, ReviewIssue


def main():
    path = ROOT / "baseline.json"
    if path.exists():
        raise ValueError("Baseline already exists")
    p = PreparedInput.model_validate_json((ROOT / "prepared-baseline.json").read_bytes())
    event = p.events[0]
    p = p.model_copy(update={"events": [event], "evidence": [a for a in p.evidence if a.event_id == event.event_id], "omitted": [a for a in p.omitted if a.event_id == event.event_id], "evidence_gaps": [a for a in p.evidence_gaps if a.event_id == event.event_id]})
    record = {"scope": "One selected PR; automatic material-coverage requests, not blind evaluation or exhaustive discovery", "initial_candidates": [], "error": None}

    class Observed(ResearchAgent):
        def _run(self, *args, **kwargs):
            value = super()._run(*args, **kwargs)
            record["initial_candidates"].append(value.model_dump(mode="json"))
            return value

    cfg = replace(ModelConfig.from_env("a100"), max_tokens=2500)
    guard = LoopGuardConfig(max_rounds=2, max_tokens_per_card=45000, max_tool_calls_per_card=6, max_seconds_per_card=150)
    batch = p.apply_to({})
    try:
        analyzed = AnalyzeEvents(None, cfg, guard, agent_factory=Observed).execute(batch)
        card = analyzed["cards"][0]
        record["initial_card"] = card.model_dump(mode="json")
        issues = []
        # Questions derive from the actual handoff, not from the human A7 answer.
        types = {a.item.source_type for a in p.evidence}
        hints = []
        if "pr_body" not in types:
            hints.append(("pr_body", "首轮没有截止日前可引用的 PR 正文，需核查方案与实验原始说明。"))
        if p.omitted or any(a.truncated for a in p.evidence):
            hints.append(("pr_review_comments", "材料被省略或截断，需核查同日评审是否有影响机制、适用范围与归因的异议。"))
        if "diff" not in types:
            hints.append(("pr_files", "首轮没有代码证据，需核查改动的动作、执行者、对象与条件。"))
        for n, (hint, question) in enumerate(hints):
            issues.append(ReviewIssue(issue_id=f"coverage-{n}", card_id=card.card_id, field="limitations", claim=question, reason=question, issue_type="evidence_gap", target="search", search_hint=hint, severity="major", source="rule"))
        record["search_issues"] = [i.model_dump(mode="json") for i in issues]
        budget, trace = batch["budgets"][event.event_id], batch["trace"]
        with budget.processing(), SearchAgent(cfg, budget=budget, trace=trace, as_of=datetime.fromisoformat("2026-10-30T15:59:59+00:00")) as search:
            added, outcomes = search.search(card, issues, 1)
            record["search_added"] = [a.model_dump(mode="json") for a in added]
            record["search_outcomes"] = [a.model_dump(mode="json") for a in outcomes]
    except Exception as exc:
        record["error"] = type(exc).__name__
    if "trace" in batch:
        record["trace"] = batch["trace"].records
        record["usage"] = batch["budgets"][event.event_id].used
        record = batch["trace"].clean(record)
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    print(json.dumps({"error":record["error"], "usage":record.get("usage"), "new_items":len(record.get("search_added",[]))},ensure_ascii=False))


if __name__ == "__main__":main()
