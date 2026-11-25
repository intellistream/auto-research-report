"""Manual one-PR lookup; uses the network and is never run by CI.

Set OPENCODE_GO_API_KEY in the environment (never on the command line), then run:
    python scripts/try_search_agent.py --backend opencode-go --repo vllm-project/vllm --number 63444
Use --as-of with an aware ISO timestamp to test historical evidence filtering.
"""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sage_vllm_daily.agents import Budget, HarnessError, Trace  # noqa: E402
from sage_vllm_daily.agents.search import SearchAgent  # noqa: E402
from sage_vllm_daily.config import BACKENDS, ModelConfig, personal_api_key  # noqa: E402
from sage_vllm_daily.lookup.github import REPOSITORIES, GitHubEvidenceError  # noqa: E402
from sage_vllm_daily.schemas import Analysis, EvidenceCard, RawEvent, ReviewIssue  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", choices=REPOSITORIES, default="vllm-project/vllm")
    parser.add_argument("--number", required=True, type=int)
    parser.add_argument("--hint", default="diff benchmark; 评论/讨论")
    parser.add_argument("--as-of", type=datetime.fromisoformat)
    parser.add_argument("--max-tool-calls", type=int, default=3)
    parser.add_argument("--max-tokens", type=int, default=16384)
    parser.add_argument("--backend", choices=tuple(BACKENDS))
    args = parser.parse_args()
    try:
        config = ModelConfig.from_env(args.backend)
        key = personal_api_key(config)
        if args.number < 1 or (args.as_of is not None and args.as_of.tzinfo is None):
            raise ValueError("Invalid PR number or naive cutoff")
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=20) as client:
            response = client.get(f"https://api.github.com/repos/{args.repo}/pulls/{args.number}")
            response.raise_for_status()
            data = response.json()
            event = RawEvent(
                event_id=f"{args.repo}#{args.number}",
                repository=args.repo,
                pr_number=args.number,
                title=data["title"],
                url=f"https://github.com/{args.repo}/pull/{args.number}",
                event_type="updated",
                occurred_at=data["updated_at"],
                observed_at=datetime.now(timezone.utc),
                status="merged" if data.get("merged") else data["state"],
                body=data.get("body") or data["title"],
                provenance="github",
            )
            # A neutral search-only card; no generated performance claim.
            card = EvidenceCard(
                event=event,
                analysis=Analysis(
                    relevant=False,
                    category="other",
                    problem="",
                    mechanism="",
                    evidence_level="none",
                    performance_summary=None,
                    limitations=[],
                    evidence_quotes=[],
                ),
                analysis_source="fixture",
            )
            issue = ReviewIssue(
                issue_id="manual-gap",
                card_id=card.card_id,
                field="performance",
                claim="Locate original benchmark evidence",
                issue_type="evidence_gap",
                target="search",
                search_hint=args.hint,
                severity="major",
                source="rule",
            )
            budget, trace = Budget(card.card_id, max_tokens=args.max_tokens), Trace()
            with SearchAgent(
                config,
                budget=budget,
                trace=trace,
                as_of=args.as_of,
                api_key=key,
                github_client=client,
                max_tool_calls_per_round=args.max_tool_calls,
            ) as search:
                items, outcomes = search.search(card, [issue], 1)
            print(
                json.dumps(
                    {
                        "outcomes": [o.model_dump() for o in outcomes],
                        "evidence": [
                            {
                                "item_id": i.item_id,
                                "locator": i.locator,
                                "retrieved_round": i.retrieved_round,
                            }
                            for i in items
                        ],
                        "usage": budget.used,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
    except (HarnessError, GitHubEvidenceError, httpx.HTTPError, ValueError, KeyError):
        # Never echo response bodies, credentials, or untrusted exception messages.
        print(
            "Search failed; check model credentials, PR availability, cutoff and budget.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
