"""CI must prove once-only execution, including skips, worker failure and cancellation."""

import json
import os
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from scripts.ci_pytest_shard import (
    SCHEMA_VERSION,
    _identity,
    collect_ids,
    fingerprint,
    partition,
    verify_manifests,
)

ROOT = Path(__file__).resolve().parents[1]
IDS = [f"tests/test_{file}.py::test_case[{case}]" for file in "abcdef" for case in range(3)]


def test_checks_has_cancellable_dependency_failure_guard():
    workflow = yaml.load(
        (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader
    )
    checks = workflow["jobs"]["checks"]
    assert checks["if"] == "${{ !cancelled() }}"
    assert checks["needs"] == ["test-shards"]
    verify = next(step for step in checks["steps"] if step.get("name", "").startswith("Verify"))
    assert verify["env"]["SHARD_JOB_RESULT"] == "${{ needs.test-shards.result }}"
    assert '--job-result "$SHARD_JOB_RESULT"' in verify["run"]


def receipts(directory, ids=IDS, count=3):
    rows = {}
    for index, selected in enumerate(partition(ids, count)):
        base = {"version": SCHEMA_VERSION, "identity": _identity(), "index": index, "count": count}
        for worker in ("gw0", "gw1"):
            rows[f"shard-{index}-{worker}.json"] = {
                **deepcopy(base),
                "worker": worker,
                "full_count": len(ids),
                "full_digest": fingerprint(ids),
                "selected": list(selected),
            }
        rows[f"shard-{index}-result.json"] = {
            **deepcopy(base),
            "status": "success",
            "exitstatus": 0,
            "workers": {worker: {"exitstatus": 0, "error": None} for worker in ("gw0", "gw1")},
            "executed": list(reversed(selected)),
            "finished": list(selected),
            "failed": [],
        }
    write_rows(directory, rows)
    return rows


def write_rows(directory, rows):
    for name, row in rows.items():
        (directory / name).write_text(json.dumps(row), encoding="utf-8")


def test_three_shards_are_deterministic_disjoint_complete_and_file_affine():
    ids = IDS + [f"tests/test_中文.py::test_case[{i}]" for i in range(7)]
    shards = partition(ids, 3)
    assert partition(list(reversed(ids)), 3) == shards
    assert fingerprint(list(reversed(ids))) == fingerprint(ids)
    assert all(shards)
    assert sorted(node for shard in shards for node in shard) == sorted(ids)
    owners = {}
    for index, shard in enumerate(shards):
        for node in shard:
            file = node.split("::", 1)[0]
            assert owners.setdefault(file, index) == index
    assert all(not set(shards[a]) & set(shards[b]) for a, b in ((0, 1), (0, 2), (1, 2)))


def test_weighted_partition_spreads_slow_files(monkeypatch):
    monkeypatch.setattr(
        "scripts.ci_pytest_shard.SLOW_MODULE_WEIGHT", {"test_a.py": 100, "test_b.py": 100}
    )
    shards = partition(IDS, 3)
    assert not any(set(IDS[:6]).issubset(shard) for shard in shards)
    assert len(shards[2]) > len(shards[0])


@pytest.mark.parametrize("count", [0, -1, 7, True, 1.5])
def test_partition_rejects_invalid_or_empty_shards(count):
    with pytest.raises(ValueError):
        partition(IDS, count)


@pytest.mark.parametrize("ids", [[], IDS + IDS[:1], [None], ["not-a-node"], "not-a-list"])
def test_partition_rejects_empty_duplicate_and_malformed_nodes(ids):
    with pytest.raises(ValueError):
        partition(ids, 3)


def test_verify_accepts_exact_actual_execution(tmp_path):
    receipts(tmp_path)
    assert verify_manifests(tmp_path, 3, 2, IDS, "success") == (18, [6, 6, 6])


@pytest.mark.parametrize("kind", ["gw0", "gw1", "result", "whole-shard"])
def test_verify_rejects_missing_worker_execution_or_whole_shard(tmp_path, kind):
    receipts(tmp_path)
    for path in tmp_path.glob(
        "shard-1-*.json" if kind == "whole-shard" else f"shard-1-{kind}.json"
    ):
        path.unlink()
    with pytest.raises(ValueError, match="Missing") as error:
        verify_manifests(tmp_path, 3, 2, IDS, "success")
    message = str(error.value)
    assert "strictly bound to run_attempt" in message
    assert "partial reruns" in message
    assert "shards that were not rerun" in message
    assert "Re-run all jobs" in message


@pytest.mark.parametrize(
    "field,value",
    [
        ("full_count", 17),
        ("full_digest", "changed"),
        ("selected", []),
        ("selected", IDS[:3]),
        ("selected", IDS + IDS[:1]),
        ("selected", ["invalid"]),
        ("count", 2),
        ("index", 4),
        ("index", True),
        ("worker", "gw2"),
        ("version", 0),
    ],
)
def test_verify_rejects_corrupt_collection(tmp_path, field, value):
    rows = receipts(tmp_path)
    rows["shard-0-gw0.json"][field] = value
    write_rows(tmp_path, rows)
    with pytest.raises(ValueError):
        verify_manifests(tmp_path, 3, 2, IDS, "success")


@pytest.mark.parametrize("field", ["platform", "python", "revision", "run", "attempt"])
def test_verify_rejects_stale_or_other_platform_receipts(tmp_path, field):
    rows = receipts(tmp_path)
    rows["shard-0-gw0.json"]["identity"][field] = "different"
    write_rows(tmp_path, rows)
    with pytest.raises(ValueError, match="identity"):
        verify_manifests(tmp_path, 3, 2, IDS, "success")


@pytest.mark.parametrize("field", ["executed", "finished"])
@pytest.mark.parametrize("fault", ["missing", "duplicate", "extra", "empty"])
def test_verify_rejects_incomplete_or_repeated_actual_execution(tmp_path, field, fault):
    rows = receipts(tmp_path)
    nodes = rows["shard-0-result.json"][field]
    rows["shard-0-result.json"][field] = {
        "missing": nodes[1:],
        "duplicate": nodes + nodes[:1],
        "extra": nodes + ["tests/test_unknown.py::test_case"],
        "empty": [],
    }[fault]
    write_rows(tmp_path, rows)
    with pytest.raises(ValueError):
        verify_manifests(tmp_path, 3, 2, IDS, "success")


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "cancelled"},
        {"exitstatus": 1},
        {"exitstatus": 5},
        {"exitstatus": False},
        {"failed": [IDS[0]]},
        {"workers": {"gw0": {"exitstatus": 0, "error": None}}},
        {"workers": {worker: {"exitstatus": 0, "error": "crashed"} for worker in ("gw0", "gw1")}},
        {"workers": {worker: {"exitstatus": 5, "error": None} for worker in ("gw0", "gw1")}},
    ],
)
def test_verify_rejects_failed_cancelled_or_crashed_shards(tmp_path, changes):
    rows = receipts(tmp_path)
    rows["shard-0-result.json"].update(changes)
    write_rows(tmp_path, rows)
    with pytest.raises(ValueError, match="successfully"):
        verify_manifests(tmp_path, 3, 2, IDS, "success")


@pytest.mark.parametrize("job_result", ["failure", "cancelled", "skipped", "", "unknown"])
def test_verify_never_accepts_unsuccessful_job_result(tmp_path, job_result):
    receipts(tmp_path)
    with pytest.raises(ValueError, match="did not all succeed"):
        verify_manifests(tmp_path, 3, 2, IDS, job_result)


def test_verify_uses_independent_collection_not_just_matching_worker_hashes(tmp_path):
    receipts(tmp_path)
    changed = [node.replace("test_case", "test_renamed") for node in IDS]
    with pytest.raises(ValueError, match="fingerprint"):
        verify_manifests(tmp_path, 3, 2, changed, "success")


@pytest.mark.parametrize("fault", ["duplicate", "misnamed", "malformed-json", "non-object"])
def test_verify_rejects_duplicate_unexpected_and_malformed_artifacts(tmp_path, fault):
    rows = receipts(tmp_path)
    original = tmp_path / "shard-0-gw0.json"
    if fault == "duplicate":
        extra = tmp_path / "duplicate"
        extra.mkdir()
        (extra / original.name).write_text(original.read_text(encoding="utf-8"), encoding="utf-8")
    elif fault == "misnamed":
        original.rename(tmp_path / "wrong.json")
    else:
        original.write_text("{" if fault == "malformed-json" else "[]", encoding="utf-8")
    with pytest.raises(ValueError):
        verify_manifests(tmp_path, 3, 2, IDS, "success")
    assert len(rows) == 9


def run_shard(root, directory, index, count, *extra):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "scripts.ci_pytest_shard",
            "-n",
            "2",
            "--dist=loadfile",
            "--max-worker-restart=0",
            "--ci-shard-index",
            str(index),
            "--ci-shard-count",
            str(count),
            "--ci-shard-manifest-dir",
            str(directory),
            *extra,
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def test_real_three_xdist_shards_record_execution_including_skips_and_xfails(tmp_path):
    suite = tmp_path / "tests"
    suite.mkdir()
    for index in range(6):
        (suite / f"test_{index}.py").write_text(
            "import pytest\nimport scripts.ci_pytest_shard\n"
            "@pytest.mark.parametrize('value', [0, 1, 2])\n"
            "def test_case(value):\n    assert value >= 0\n"
            "@pytest.mark.skip(reason='intentional')\n"
            "def test_skip():\n    pass\n"
            "@pytest.mark.xfail(strict=True)\n"
            "def test_xfail():\n    assert False\n",
            encoding="utf-8",
        )
    directory = tmp_path / "receipts"
    for index in range(3):
        result = run_shard(tmp_path, directory, index, 3)
        assert result.returncode == 0, result.stdout + result.stderr
    ids = [
        f"tests/test_{i}.py::{name}"
        for i in range(6)
        for name in ("test_case[0]", "test_case[1]", "test_case[2]", "test_skip", "test_xfail")
    ]
    assert verify_manifests(directory, 3, 2, ids, "success") == (30, [10, 10, 10])
    # Exercise the same standalone entry point as the workflow, without the
    # PYTHONPATH used to load the plugin in the synthetic worker processes.
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/ci_pytest_shard.py"),
            "verify",
            "--directory",
            str(directory),
            "--count",
            "3",
            "--job-result",
            "success",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("body", ["assert False", "import os; os._exit(42)"])
def test_real_xdist_failure_or_worker_crash_never_verifies(tmp_path, body):
    (tmp_path / "test_case.py").write_text(f"def test_case():\n    {body}\n", encoding="utf-8")
    directory = tmp_path / "receipts"
    result = run_shard(tmp_path, directory, 0, 1)
    assert result.returncode != 0, result.stdout + result.stderr
    assert (directory / "shard-0-result.json").is_file()
    with pytest.raises(ValueError, match="successfully"):
        verify_manifests(directory, 1, 2, ["test_case.py::test_case"], "success")


def test_collect_only_cannot_masquerade_as_execution(tmp_path):
    (tmp_path / "test_case.py").write_text("def test_case():\n    pass\n", encoding="utf-8")
    directory = tmp_path / "receipts"
    result = run_shard(tmp_path, directory, 0, 1, "--collect-only")
    assert result.returncode != 0
    assert "require execution" in result.stderr
    assert not directory.exists()


def test_independent_collection_refuses_collection_errors(tmp_path):
    path = tmp_path / "test_broken.py"
    path.write_text("raise RuntimeError('collection failed')\n", encoding="utf-8")
    with pytest.raises(ValueError, match="collection failed"):
        collect_ids([str(path)])
