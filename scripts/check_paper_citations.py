"""Controlled live citation repair using archived, pinned paper HTML; no GPU experiment."""

import argparse
import hashlib
import json
from pathlib import Path

from sage_vllm_daily.agents import LLMClient
from sage_vllm_daily.config import BACKENDS, ModelConfig
from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader_delivery import (
    ReaderReviewProtocol,
    bind_reader_evidence,
    reader_evidence_number_gaps,
    review_passages,
)
from sage_vllm_daily.lookup.arxiv import _HTML, _text

CASES = {
    "fa3": {
        "url": "https://arxiv.org/html/2407.08608v2",
        "result": "S4.I1.i1.p1.1",
        "sections": {"S3", "S4", "A3.SS1"},
        "scope": "component",
        "fact": "H100 80GB SXM5上，FlashAttention-3算子最高达到740 TFLOPs/s。",
    },
    "mooncake": {
        "url": "https://arxiv.org/html/2407.00079v5",
        "result": "abstract1.1",
        "sections": {"S6", "S7", "S8"},
        "scope": "serving",
        "fact": "真实请求轨迹回放中，Mooncake以10个预填充和10个解码实例，对比20个vLLM实例，在满足SLO时多处理约75%请求。",
    },
}


def main():
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("--case", choices=tuple(CASES), default="fa3")
    parser.add_argument(
        "--html", type=Path, required=True, help="Archived HTML for the pinned case URL"
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--backend", choices=tuple(BACKENDS), default=None)
    args = parser.parse_args()
    case = CASES[args.case]
    html = args.html.read_text(encoding="utf-8")
    if case["url"].rsplit("/", 1)[1] not in html:
        raise ValueError("Archived HTML does not identify the pinned paper version")
    nodes = list(_HTML(html).root.walk())
    result = next(n for n in nodes if n.attrs.get("id") == case["result"])
    sources = {case["result"]: _text(result)}
    # Include the real algorithm/evaluation paragraphs, tables and appendix settings,
    # rather than inventing a hardware sentence or measuring a synthetic kernel.
    for node in nodes:
        identity = node.attrs.get("id")
        if (
            identity
            and identity != case["result"]
            and (
                node.tag == "p"
                or node.tag == "figure"
                and "ltx_table" in node.attrs.get("class", "")
            )
            and any(n.attrs.get("id") in case["sections"] for n in node.ancestors())
        ):
            sources[identity] = _text(node)
    if sum(map(len, sources.values())) > 32000:
        raise ValueError("Fixed source fixture exceeds paper budget")
    _, catalog = review_passages(sources)
    seed = {
        "result": {
            "scope": case["scope"],
            "fact": case["fact"],
            "citations": ["p1"],
        },
        "boundary": None,
    }
    try:
        bind_reader_evidence(seed, sources, catalog=catalog)
    except ReaderReviewProtocol as error:
        if str(error) != "reader_evidence_unanchored_number":
            raise
    else:
        raise ValueError("Frozen initial plan no longer demonstrates a missing condition citation")
    args.output.mkdir(parents=True, exist_ok=False)
    plan = {
        "case": args.case,
        "source_url": case["url"],
        "html_sha256": hashlib.sha256(html.encode()).hexdigest(),
        "scope": "seeded initial citation omission; only the repair uses the real model",
        "seed_plan": seed,
        "sources": sources,
        "catalog": catalog,
        "initial_number_gaps": reader_evidence_number_gaps(seed, sources, catalog=catalog),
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
            outcome["evidence"] = generator.plan_reader_evidence(
                args.case + "-citation-repair", sources
            )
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
    return 0 if outcome["status"] == "bound" else 2


if __name__ == "__main__":
    raise SystemExit(main())
