"""Evidence selection regression tests for long author descriptions."""

import json
from pathlib import Path

import pytest

from sage_vllm_daily.topics.pr_evidence import pr_excerpt


def test_excerpt_retains_a_late_topic_change_and_author_results():
    body = "\n".join(
        [
            "## Summary",
            "Migrates the release lane and updates compatibility wrappers.",
            *(["Unrelated release migration detail."] * 140),
            "## Compatibility adaptations",
            "| ACL graph capture | Use new decode_query_lens | Refresh the downstream wrapper |",
            "### How was this patch tested?",
            "Tested on a single Atlas A3 host.",
            "| Before | After |",
            "| 12 ms | 11 ms mean latency |",
            "Other hardware runs are pending.",
            "### Checklist",
            "- [ ] Add more benchmarks.",
        ]
    )
    excerpt = pr_excerpt(body, lambda line: "acl graph" in line.lower())
    assert len(excerpt) <= 2600
    assert "Migrates the release lane" in excerpt
    assert "Use new decode_query_lens" in excerpt
    assert "single Atlas A3" in excerpt
    assert "12 ms | 11 ms" in excerpt
    assert "Other hardware runs are pending" in excerpt
    assert "Add more benchmarks" not in excerpt


def test_excerpt_leaves_out_patch_and_command_blocks():
    body = (
        "Graph capture depends on shared metadata.\n"
        "```diff\n+ invented_900_ms\n```\n"
        "### Validation\n"
        "```bash\nrun_author_command\n```\n"
        "The author reports a 12 ms latency.\n"
    )
    excerpt = pr_excerpt(body, lambda line: "capture" in line)
    assert "Graph capture depends on shared metadata" in excerpt
    assert "12 ms latency" in excerpt
    assert "invented_900_ms" not in excerpt
    assert "run_author_command" not in excerpt


def test_excerpt_can_find_a_topic_at_the_end_of_a_long_paragraph():
    body = (
        "Release migration boilerplate. " * 160 + "The graph capture wrapper now accepts lengths."
    )
    excerpt = pr_excerpt(body, lambda line: "graph capture" in line)
    assert "graph capture wrapper now accepts lengths" in excerpt
    assert len(excerpt) <= 2600


@pytest.fixture
def author_descriptions():
    path = Path(__file__).parent / "fixtures/topic-pr-evidence/measurement-tables.json"
    return {row["number"]: row["body"] for row in json.loads(path.read_text(encoding="utf-8"))}


def test_excerpt_preserves_quantflashmla_table_columns_and_measurement_scope(author_descriptions):
    excerpt = pr_excerpt(author_descriptions[22115], lambda line: "kv" in line.lower())
    assert len(excerpt) <= 2600
    assert "Output throughput (tokens/s) | 167.2521 | 170.4117" in excerpt
    assert "| Metric | BF16 draft | C8 draft |" in excerpt
    assert "- **Topology:**" in excerpt
    assert "- **Workloads:**" in excerpt
    assert "single-pair measurements" in excerpt
    assert "pre-rebase candidate" in excerpt
    assert "Quantize the full MLA query" in excerpt
    assert "Pass the matching Q descales" in excerpt


def test_excerpt_preserves_spec_decode_rows_and_the_dummy_weight_footnote(author_descriptions):
    excerpt = pr_excerpt(author_descriptions[68440], lambda line: "kv" in line.lower())
    assert len(excerpt) <= 2600
    assert "| | main | PR |" in excerpt
    assert "**E2E** (main 5bf4f7a2b0 vs PR, GSM8K 20-shot" in excerpt
    assert "DEP4: max concurrency at 262k / GSM8K | 18.08x / 0.9575 | 18.40x / 0.9591" in excerpt
    assert "DEP4 + MTP 3: max concurrency / GSM8K | 14.75x¹ / 0.9659 | 15.22x / 0.9666" in excerpt
    assert "dummy weights; the GSM8K run reported 15.16x" in excerpt


def test_excerpt_preserves_an_unfinished_baseline_instead_of_cutting_the_row(author_descriptions):
    excerpt = pr_excerpt(author_descriptions[67863], lambda line: "kv" in line.lower())
    assert len(excerpt) <= 2600
    assert "| | LBHNC (chosen by this PR) | LBNHC (forced) |" in excerpt
    assert "0.51 / 0.98 s / **0 of 3 finished** |" in excerpt
    assert "not run (sweep stops at the first failing length) |" in excerpt
    assert "same deployment, same nodes" in excerpt
    assert "End to end, MI355X" in excerpt


def test_excerpt_keeps_shardq_units_and_columns_for_each_table(author_descriptions):
    excerpt = pr_excerpt(author_descriptions[66027], lambda line: "kv" in line.lower())
    assert len(excerpt) <= 2600
    assert "8 × B300" in excerpt
    assert "One run per point." in excerpt
    assert "Prefill, TTFT (s)" in excerpt
    assert "| Input (tokens) | ShardQ on | ShardQ off | Change |" in excerpt
    assert "| Mean TTFT (ms) | 1850 | 2502 |" in excerpt
    assert "8k input / 512 output, 16 requests at concurrency 8" in excerpt


def test_excerpt_does_not_publish_a_table_row_without_room_for_its_context():
    body = "\n".join(
        [
            "## Overview",
            "A KV transfer optimization.",
            "### Validation",
            "Hardware and baseline settings " * 12,
            "| Metric | Baseline | Change |",
            "| --- | --- | --- |",
            "| KV throughput (tokens/s) | 120 | 140 |",
            *("Unrelated release detail." for _ in range(40)),
        ]
    )
    excerpt = pr_excerpt(body, lambda line: "kv" in line.lower(), limit=240)
    assert len(excerpt) <= 240
    assert "| KV throughput" not in excerpt


def test_excerpt_retains_cpu_offload_mechanism_and_scheduler_table_scope(author_descriptions):
    excerpt = pr_excerpt(author_descriptions[68836], lambda line: "kv" in line.lower())
    assert len(excerpt) <= 2600
    assert "finish-time flush only stores the prompt-tail block of the first" in excerpt
    assert "**Scheduler-level reproduction" in excerpt
    assert "driven on CPU" in excerpt
    assert "| draft group | request | base | this PR |" in excerpt
    assert "89.1% (16 x 7,296)" in excerpt
    assert "90.0% (16 x 90,048)" in excerpt


def test_excerpt_distinguishes_coarse_checkpoint_cpu_results_from_hardware(author_descriptions):
    excerpt = pr_excerpt(author_descriptions[68837], lambda line: "kv" in line.lower())
    assert len(excerpt) <= 2600
    assert "prompt-end Mamba checkpoint" in excerpt
    assert "**Scheduler-level reproduction" in excerpt
    assert "driven on CPU" in excerpt
    assert (
        "| | Mamba hand-offs stored while priming | host hit | hit with the GPU cache kept |"
        in excerpt
    )
    assert "| this PR | 36 (12 prefixes x 3) | 62.2% (12 x 82,944, 4 x 0) | 62.2% |" in excerpt
    assert "The 4 prefixes that still miss" in excerpt
    # The live GPU test reports 57.0%, not the 62.2% of the CPU reproduction.
    if "**57.0%**" in excerpt:
        assert "**End to end, one 8x MI355X node" in excerpt
        assert "| code | 100k request (90,112 prefix): host hit |" in excerpt
