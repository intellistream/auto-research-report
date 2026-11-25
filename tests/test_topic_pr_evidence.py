"""Evidence selection regression tests for long author descriptions."""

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
