"""Controlled live citation repair using archived, pinned FA3 HTML; no GPU experiment."""

import argparse
import hashlib
import json
from pathlib import Path

from sage_vllm_daily.agents import LLMClient
from sage_vllm_daily.config import BACKENDS, ModelConfig
from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader_delivery import ReaderReviewProtocol, review_passages
from sage_vllm_daily.lookup.arxiv import _HTML, _text

URL = "https://arxiv.org/html/2407.08608v2"
RESULT = "S4.I1.i1.p1.1"


def main():
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("--html", type=Path, required=True, help="Archived HTML from " + URL)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--backend", choices=tuple(BACKENDS), default=None)
    args = parser.parse_args()
    html = args.html.read_text(encoding="utf-8")
    nodes = list(_HTML(html).root.walk())
    result = next(n for n in nodes if n.attrs.get("id") == RESULT)
    sources = {RESULT: _text(result)}
    # Include the real algorithm/evaluation paragraphs, tables and appendix settings,
    # rather than inventing a hardware sentence or measuring a synthetic kernel.
    for node in nodes:
        identity = node.attrs.get("id")
        if (
            identity
            and identity != RESULT
            and (
                node.tag == "p"
                or node.tag == "figure"
                and "ltx_table" in node.attrs.get("class", "")
            )
            and any(n.attrs.get("id") in {"S3", "S4", "A3.SS1"} for n in node.ancestors())
        ):
            sources[identity] = _text(node)
    if sum(map(len, sources.values())) > 32000:
        raise ValueError("Fixed source fixture exceeds paper budget")
    _, catalog = review_passages(sources)
    seed = {
        "result": {
            "scope": "component",
            "fact": "H100 80GB SXM5上，FlashAttention-3算子最高达到740 TFLOPs/s。",
            "citations": ["p1"],
        },
        "boundary": None,
    }
    if "80GB" in sources[RESULT] or not any("80GB" in s for s in sources.values()):
        raise ValueError("Archived HTML does not match the frozen omission fixture")
    args.output.mkdir(parents=True, exist_ok=False)
    plan = {
        "source_url": URL,
        "html_sha256": hashlib.sha256(html.encode()).hexdigest(),
        "scope": "seeded initial citation omission; only the repair uses the real model",
        "seed_plan": seed,
        "sources": sources,
        "catalog": catalog,
    }
    (args.output / "plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    class ControlledGenerator(ModelGenerator):
        def __init__(self, client):
            super().__init__(client)
            self.prompts = []

        def _generate(self, prompt, *a, **k):
            self.prompts.append(prompt)
            if len(self.prompts) == 1:
                return json.dumps(seed)
            return super()._generate(prompt, *a, **k)

    outcome = {}
    with LLMClient(ModelConfig.from_env(args.backend)) as client:
        generator = ControlledGenerator(client)
        try:
            outcome["evidence"] = generator.plan_reader_evidence("fa3-citation-repair", sources)
            outcome["status"] = "bound"
        except Exception as error:
            outcome = {"status": "needs_review", "error_type": type(error).__name__}
            if isinstance(error, ReaderReviewProtocol):
                outcome["error_code"] = str(error)
        outcome["prompts"] = generator.prompts
    (args.output / "results.json").write_text(
        json.dumps(outcome, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(outcome["status"], outcome["prompts"])


if __name__ == "__main__":
    main()
