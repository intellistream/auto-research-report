"""Replay saved final model proposals through current code; no network or credentials.

This checks the editorial contract with captured responses. It does not rerun the
model, test retrieval, or estimate semantic accuracy.
"""

import json
from pathlib import Path

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.agents.editorial import EditorialAgent
from sage_vllm_daily.agents.harness import HarnessError
from sage_vllm_daily.editorial.cli import read_packet


class ReplayHarness:
    def __init__(self, attempts):
        self.pending = iter(attempts)
        self.count = 0

    def run_structured(self, role, system, user, schema, budget):
        attempt = next(self.pending)
        assert system == attempt["prompt"], "Prompt differs from captured run"
        assert json.loads(user) == attempt["input"], "Model input differs from captured run"
        self.count += 1
        if attempt["response"] is None:
            assert attempt["error"] == "HarnessError"
            raise HarnessError("Replaying captured response rejection")
        return schema.model_validate(attempt["response"])


def main():
    root = Path(__file__).parent
    for case in ("a7-final", "transfer-final"):
        folder = root / case
        original = json.loads((folder / "result.json").read_text(encoding="utf-8"))
        packet = read_packet(json.loads((folder / "input.json").read_text(encoding="utf-8")))
        harness = ReplayHarness(original["attempts"])
        result = EditorialAgent(
            harness, Budget(packet.case_id, max_tokens=36000, max_tool_calls=0, max_seconds=150)
        ).write(packet.case_id, packet.title, packet.evidence_items)
        actual = {**result.model_dump(mode="json"), "structural_pass": result.structural_pass}
        assert actual == original, f"Contract result changed: {case}"
        assert harness.count == len(original["attempts"])
        print(f"{case}: identical contract result, {harness.count} saved proposals, no model calls")


if __name__ == "__main__":
    main()
