import re

from sage_vllm_daily.daily_report.environment_scope import (
    environment_default_witnesses,
    retained_environment_default,
)
from sage_vllm_daily.daily_report.reader import reader_sources

MATERIAL = "github:pull:example:files:versioned-diff"
BRANCH = "vllm/layer.py"
HELPER = "vllm/fast_selection.py"
ENV = "vllm/envs.py"
SELECTED = (
    "@@ -30,1 +32,2 @@ def run(\n+    elif use_fast and shape_supported:\n+        fast_kernel()\n"
)
LINKED = (
    "@@ -1,1 +1,2 @@\n"
    "+from vllm.fast_selection import (\n"
    "+    may_use_fast,\n"
    "+)\n"
    "@@ -10,1 +12,2 @@ def run(\n"
    "+    use_fast = may_use_fast(config)\n" + SELECTED
)
HELPER_PATCH = (
    "@@ -0,0 +1,6 @@\n"
    "+def may_use_fast(config):\n"
    "+    return (\n"
    "+        envs.VLLM_USE_FAST\n"
    "+        and config.compatible\n"
    "+    )\n"
)
ENV_PATCH = (
    "@@ -20,1 +20,6 @@\n"
    '+    "VLLM_USE_FAST": lambda: bool(\n'
    '+        int(os.getenv("VLLM_USE_FAST", "1"))\n'
    "+    ),\n"
    '+    "VLLM_OTHER": lambda: os.getenv("VLLM_OTHER", "0") == "1",\n'
)


def test_selected_branch_retains_its_exact_imported_helper_and_default():
    files = {BRANCH: LINKED, HELPER: HELPER_PATCH, ENV: ENV_PATCH}
    selected = [(f"{MATERIAL}:{BRANCH}", BRANCH + "\n" + SELECTED)]
    key, proof = retained_environment_default(MATERIAL, files, selected)
    assert environment_default_witnesses({key: proof}) == {
        "VLLM_USE_FAST": {"enabled": True, "source_id": key},
    }
    assert "config.compatible" in proof
    assert "VLLM_OTHER" not in proof
    for block in proof.split("\n\n"):
        header, quote = block.split("\n", 1)
        match = re.fullmatch(r"(.+) \[patch (\d+):(\d+)\]", header)
        assert match and files[match[1]][int(match[2]) : int(match[3])] == quote


def test_reading_an_off_by_default_flag_does_not_bind_unrelated_flags():
    code = "@@ -4,1 +4,2 @@\n+    if envs.VLLM_OTHER:\n+        dispatch()"
    files = {BRANCH: code, ENV: ENV_PATCH}
    selected = [(f"{MATERIAL}:{BRANCH}", code)]
    key, proof = retained_environment_default(MATERIAL, files, selected)
    assert environment_default_witnesses({key: proof}) == {
        "VLLM_OTHER": {"enabled": False, "source_id": key},
    }
    assert (
        retained_environment_default(MATERIAL, files, [*selected, (f"{MATERIAL}:{ENV}", ENV_PATCH)])
        is None
    )
    for inert in (
        "+    # if envs.VLLM_OTHER:",
        '+    log("envs.VLLM_OTHER")',
        "-    if envs.VLLM_OTHER:",
    ):
        assert (
            retained_environment_default(
                MATERIAL, {BRANCH: inert, ENV: ENV_PATCH}, [(f"{MATERIAL}:{BRANCH}", inert)]
            )
            is None
        )


def test_helper_link_requires_one_assignment_in_the_same_function():
    selected = [(f"{MATERIAL}:{BRANCH}", SELECTED)]
    for patch in (
        LINKED.replace("def run(\n+    use_fast", "def unrelated(\n+    use_fast"),
        LINKED.replace(
            "+    use_fast = may_use_fast(config)",
            "+    use_fast = may_use_fast(config)\n+    use_fast = False",
        ),
        LINKED.replace("from vllm.fast_selection", "from vllm.unrelated"),
    ):
        assert (
            retained_environment_default(
                MATERIAL, {BRANCH: patch, HELPER: HELPER_PATCH, ENV: ENV_PATCH}, selected
            )
            is None
        )


def test_runtime_witness_does_not_displace_standard_sources():
    standard = {f"existing-{index}": str(index) for index in range(8)}
    key = MATERIAL + ":runtime-env:VLLM_USE_FAST"
    assert reader_sources(None, {**standard, key: "exact witness"}) == {
        **standard,
        key: "exact witness",
    }
