import hashlib
from types import SimpleNamespace

from sage_vllm_daily.daily_report.reader import (
    _CodeOnlySources,
    _reader_patch_excerpt,
    _reader_patch_sections,
    reader_sources,
)
from sage_vllm_daily.retrieval.contracts import ScreenCitation


def test_large_patch_preserves_new_guard_and_its_changed_dispatch():
    guard = (
        "@@ -10,1 +10,7 @@\n"
        "+def can_use_fast_path(query, cache):\n"
        "+    return (\n"
        "+        feature_enabled()\n"
        "+        and query.dtype == cache.dtype\n"
        "+        and query.shape[0] >= 512\n"
        "+    )\n"
    )
    setting = "@@ -40,1 +46,2 @@\n+        self.use_fast = can_use_fast_path(query, cache)\n"
    indirect = "@@ -60,1 +67,3 @@\n+        elif self.use_fast:\n+            fast_path()\n"
    direct = (
        "@@ -60,1 +67,27 @@\n+        if can_use_fast_path(query, cache):\n"
        + "+            output.copy_(compute_next_chunk(query, cache))\n" * 25
    )
    unrelated = "@@ -100,45 +109,45 @@\n" + ("-    old_load(index)\n+    new_load(index)\n" * 70)

    for dispatch, binding in [(direct, ""), (indirect, setting)]:
        patch = guard + binding + dispatch + unrelated
        assert guard not in _reader_patch_excerpt(patch, keep_linked=True)
        kept = _reader_patch_excerpt(patch, keep_linked=True, keep_dispatch=True)
        assert guard in kept and binding in kept and dispatch in kept
        assert unrelated[:180] in kept
    unlinked = (
        guard + setting + indirect.replace("elif self.use_fast:", "elif self.use_slow:") + unrelated
    )
    assert guard not in _reader_patch_excerpt(unlinked, keep_linked=True, keep_dispatch=True)


def test_integer_limit_context_is_opt_in_and_keeps_the_exact_selected_runtime_file():
    declaration = "@@ -1,3 +1,3 @@\n MAX_ROWS = 16\n-# Old label\n+# Updated label\n"
    primary = (
        "@@ -50,75 +50,75 @@\n"
        + "-    run_old_step()\n+    run_updated_step()\n" * 40
        + "     rows = min(MAX_ROWS, configured_width)\n"
        + "-    launch_regular_decode(rows)\n+    choose_regular_decode(rows)\n"
        + "-    record('old')\n+    record('new')\n" * 35
    )
    path = "vllm/worker.py"
    original = declaration + primary
    patch = {"files": [{"filename": path, "patch": original}]}
    before, bound = _reader_patch_sections(patch, "versioned-patch")
    after, still_bound = _reader_patch_sections(patch, "versioned-patch", keep_limit_context=True)
    assert not bound and not still_bound
    assert before[0][0] == after[0][0]
    assert " MAX_ROWS = 16" not in before[0][1]
    assert "rows = min(MAX_ROWS, configured_width)" in before[0][1]
    original_excerpt = before[0][1].removeprefix(path + "\n")
    assert after[0][1] == f"{path}\n{declaration}\n{original_excerpt}"


def test_integer_limit_context_ignores_support_and_ambiguous_or_removed_definitions():
    body = "@@ -30,72 +30,72 @@\n+if rows > MAX_ROWS:\n+    choose_generic_decode()\n"
    body += "-    run_old_step()\n+    run_updated_step()\n" * 70
    cases = (
        ("tests/test_runtime.py", "@@ -1 +1 @@\n MAX_ROWS = 16\n" + body),
        ("vllm/worker.py", "@@ -1 +1 @@\n-MAX_ROWS = 8\n" + body),
        ("vllm/worker.py", "@@ -1 +1 @@\n MAX_ROWS = 16\n MAX_ROWS: int = 8\n" + body),
        (
            "vllm/worker.py",
            "@@ -1 +1 @@\n MAX_ROWS = 16\n"
            + body.replace("if rows > MAX_ROWS:", "if rows > other_limit:  # MAX_ROWS"),
        ),
    )
    for path, diff in cases:
        patch = {"files": [{"filename": path, "patch": diff}]}
        assert _reader_patch_sections(patch, "versioned-patch", keep_limit_context=True) == (
            _reader_patch_sections(patch, "versioned-patch")
        )


def test_selected_patch_citation_rebinds_exact_range_before_file_and_hunk_limits():
    source = "+def begin_reload():\n+    current.data = checkpoint_view\n"
    prefix = "@@ -0,0 +1,100 @@\n" + "+    # configuration metadata\n" * 100
    runtime = {"filename": "vllm/reload.py", "patch": prefix + source}
    wrappers = [
        {"filename": f"vllm/wrapper_{index}.py", "patch": "@@ -1 +1 @@\n-old()\n+new()"}
        for index in range(4)
    ]
    patch = {"files": [*wrappers, runtime]}
    citation = ScreenCitation(
        segment_id="patch-7",
        source_field="/7/patch",
        response_id="github:response:000042",
        quote=source,
        start=len(prefix),
        end=len(prefix) + len(source),
        sha256=hashlib.sha256(source.encode()).hexdigest(),
    )
    baseline, bound = _reader_patch_sections(patch, "collected-diff")
    assert not bound
    assert len(baseline) == 4 and all(source not in text for _, text in baseline)
    selected, bound = _reader_patch_sections(patch, "collected-diff", [citation])
    assert bound
    assert len(selected) == 4
    assert selected[0] == ("collected-diff:vllm/reload.py", "vllm/reload.py\n" + source)
    assert selected[1:] == baseline[:3]

    stale = citation.model_copy(update={"start": citation.start - 1, "end": citation.end - 1})
    ordinary = citation.model_copy(update={"segment_id": "f7-patch"})
    assert _reader_patch_sections(patch, "collected-diff", [stale, ordinary]) == (baseline, False)
    ambiguous = {"files": [*patch["files"], {**runtime, "filename": "vllm/other.py"}]}
    assert _reader_patch_sections(ambiguous, "collected-diff", [citation]) == (baseline, False)


def test_support_only_excerpt_window_cannot_hide_the_runtime_change():
    patch = {
        "files": [
            {"filename": f"frontend/{name}", "patch": "@@ -1 +1 @@\n-old\n+new"}
            for name in (
                "Cargo.lock",
                "Cargo.toml",
                "proto/README.md",
                "client/examples/utility.rs",
                "client/src/transport.rs",
                "routes/tests.rs",
            )
        ]
    }
    sections, bound = _reader_patch_sections(patch, "collected-diff")
    assert not bound
    assert sections[0][0] == "collected-diff:frontend/client/src/transport.rs"
    assert sections[1][0] == "collected-diff:frontend/Cargo.lock"
    without_runtime = {
        "files": [file for file in patch["files"] if not file["filename"].endswith("transport.rs")]
    }
    sections, _ = _reader_patch_sections(without_runtime, "collected-diff")
    assert sections[0][0] == "collected-diff:frontend/Cargo.lock"


def test_code_only_receipt_keeps_unversioned_card_comments_out_of_the_source_packet():
    sections = [("diff:worker.py", "+new()")]
    card = SimpleNamespace(
        evidence_items=[
            SimpleNamespace(
                item_id="review-comment", source_type="comment", text="Older head review"
            ),
        ]
    )
    assert reader_sources(card, _CodeOnlySources(sections)) == dict(sections)
    assert reader_sources(card, dict(sections)) == dict(
        [*sections, ("review-comment", "Older head review")]
    )


def test_written_diff_reference_keeps_the_independently_selected_patch_excerpt():
    quote = "+new()"
    sections = _CodeOnlySources({"diff:worker.py": "vllm/worker.py\n" + quote})
    card = SimpleNamespace(
        evidence_items=[
            SimpleNamespace(item_id="diff", source_type="diff", text=quote + "\n+unselected()")
        ],
        report_content=SimpleNamespace(
            packet=SimpleNamespace(
                units=[
                    SimpleNamespace(source_refs=[SimpleNamespace(source_id="diff", quote=quote)])
                ]
            )
        ),
    )
    assert reader_sources(card, sections) == dict(sections)
    assert reader_sources(card, dict(sections)) == dict(sections)


def test_workflow_only_comment_cannot_reenter_from_the_analysis_card():
    notice = (
        "This pull request has merge conflicts that must be resolved before it can be\n"
        "merged. Please rebase the PR, @maintainer.\n\n"
        "https://docs.github.com/en/pull-requests/syncing-a-fork"
    )
    observation = notice + "\n\nA 16-request regression passed after the fix."
    card = SimpleNamespace(
        evidence_items=[
            SimpleNamespace(item_id="notice", source_type="comment", text=notice),
            SimpleNamespace(item_id="observed", source_type="comment", text=observation),
        ]
    )
    assert reader_sources(card, {"body": "Changed the retry path."}) == {
        "body": "Changed the retry path.",
        "observed": observation,
    }
