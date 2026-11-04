"""Replay the third-round saved proposals, with zero network/model calls.

This checks reproducibility of the structural result, not semantic quality.
Earlier artifacts use their captured implementation and retain known recording defects.
"""

import json
from pathlib import Path

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.agents.editorial import EditorialAgent
from sage_vllm_daily.editorial.cli import read_packet


class ReplayHarness:
    def __init__(self, attempts):
        self.pending = iter(attempts)
        self.count = 0

    def run_structured(self, role, system, user, schema, budget):
        attempt = next(self.pending)
        assert system == attempt["prompt"], "Prompt changed since captured run"
        assert json.loads(user) == attempt["input"], "Model input changed since captured run"
        assert schema.model_json_schema() == attempt["schema"], "Output contract changed"
        assert attempt["error"] is None and attempt["response"] is not None
        self.count += 1
        return schema.model_validate(attempt["response"])


def main():
    root = Path(__file__).parent
    for case in ("a7-run3", "transfer-run3"):
        folder = root / case
        original = json.loads((folder / "result.json").read_text(encoding="utf-8"))
        packet = read_packet(json.loads((folder / "input.json").read_text(encoding="utf-8")))
        harness = ReplayHarness(original["attempts"])
        result = EditorialAgent(
            harness, Budget(packet.case_id, max_tokens=36000, max_tool_calls=0, max_seconds=150)
        ).write(packet.case_id, packet.title, packet.evidence_items)
        actual = {**result.model_dump(mode="json"), "structural_pass": result.structural_pass}
        assert actual == original, f"Structural result changed: {case}"
        assert harness.count == len(original["attempts"])
        print(f"{case}: identical result, {harness.count} saved proposals, zero model calls")


if __name__ == "__main__":
    main()
