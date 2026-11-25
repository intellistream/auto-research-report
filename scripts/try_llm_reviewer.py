"""Manual live review of one T1 synthetic fixture; never invoked by CI.

From the checkout, with OPENCODE_GO_API_KEY already in the environment:
    python scripts/try_llm_reviewer.py --backend opencode-go --fixture correct
    python scripts/try_llm_reviewer.py --backend opencode-go --fixture overclaim
This reviews synthetic text; it does not reproduce a performance experiment.
"""

import argparse
import sys
from dataclasses import replace
from pathlib import Path

# Prefer this worktree even when the shared environment's editable install points
# to another checkout. No installation or environment file is modified.
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sage_vllm_daily.agents import Budget, HarnessError, LLMClient  # noqa: E402
from sage_vllm_daily.config import BACKENDS, ModelConfig  # noqa: E402
from sage_vllm_daily.review.llm_reviewer import LLMReviewer  # noqa: E402
from sage_vllm_daily.schemas import EvidenceCardV2  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fixture", choices=("correct", "overclaim", "number_mismatch"), default="correct"
    )
    parser.add_argument("--backend", choices=tuple(BACKENDS))
    parser.add_argument("--max-units-per-group", type=int, default=6)
    parser.add_argument("--max-retries", type=int, default=1)
    args = parser.parse_args()
    card = EvidenceCardV2.model_validate_json(
        (ROOT / "examples" / "review" / f"{args.fixture}.json").read_text(encoding="utf-8")
    )
    try:
        # Per-unit judgments share a card budget across all groups, bounded
        # format retries and at most one missing-unit repair per group.
        config = replace(ModelConfig.from_env(args.backend), max_tokens=8192, timeout_seconds=120)
        budget = Budget(card.card_id, max_tokens=65536, max_tool_calls=0, max_seconds=240)
        with LLMClient(config) as client:
            verdict = LLMReviewer(
                client,
                max_units_per_group=args.max_units_per_group,
                max_retries=args.max_retries,
            ).review(card, budget=budget)
        print(verdict.model_dump_json(indent=2))
    except HarnessError as error:
        # Harness errors are sanitized; never print response bodies or credentials.
        print(str(error), file=sys.stderr)
        return 1
    except ValueError:
        print(
            "Review configuration invalid; check the selected backend's model settings and key.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
