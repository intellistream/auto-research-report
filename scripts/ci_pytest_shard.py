"""File-affine CI sharding, execution receipts and fail-closed coverage verification.

Load with ``python -m pytest -p scripts.ci_pytest_shard -n 2 --dist=loadfile
--max-worker-restart=0 --ci-shard-index I --ci-shard-count N
--ci-shard-manifest-dir DIR``. The verify command independently recollects the
suite on the same platform; collection receipts alone never prove execution.
"""

import argparse
import hashlib
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

import pytest

# Extra test-equivalent weight for I/O, process startup and document rendering.
# Rounded from the December 12 local Windows 3.13 profile (~10 units/second):
# e.g. failure/resume 267s, collection recovery 154s, retained assembly 100s.
# Unknown/new files still participate with their entire collected node count.
SLOW_MODULE_WEIGHT = {
    "test_paper_failure_resume.py": 2600,
    "test_collection_recovery.py": 1500,
    "test_retained_normal_assembly.py": 1000,
    "test_paper_screening_cli.py": 450,
    "test_resolve_paper_screen_once.py": 350,
    "test_arxiv_adapter.py": 350,
    "test_arxiv_topic_evaluation.py": 300,
    "test_arxiv_collection_status.py": 270,
    "test_initial_overview_recovery.py": 260,
    "test_research_endpoint_publisher.py": 200,
    "test_paper_high_value_screen.py": 200,
    "test_ci_pytest_shard.py": 100,
    "test_topic_engine_p26.py": 120,
    "test_topic_engine_p26_fix2.py": 100,
    "test_topic_engine_p27.py": 160,
    "test_topic_agent_jobs.py": 200,
    "test_workflow_stages.py": 100,
}
SCHEMA_VERSION = 1


def _node_ids(ids):
    if (
        not isinstance(ids, list)
        or not ids
        or any(not isinstance(node, str) or "::" not in node for node in ids)
    ):
        raise ValueError("Expected a nonempty pytest node ID list")
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate pytest node IDs")
    return sorted(ids)


def fingerprint(ids):
    return hashlib.sha256(json.dumps(sorted(ids), ensure_ascii=False).encode("utf-8")).hexdigest()


def partition(ids, count):
    """Greedily balance weighted whole files, with stable tie breaking."""
    if type(count) is not int or count < 1:
        raise ValueError("Shard count must be a positive integer")
    groups = defaultdict(list)
    for node in _node_ids(ids):
        groups[node.split("::", 1)[0]].append(node)
    if len(groups) < count:
        raise ValueError("Not enough test files for nonempty shards")
    weights = {
        path: len(nodes) + SLOW_MODULE_WEIGHT.get(Path(path).name, 0)
        for path, nodes in groups.items()
    }
    shards, loads = [[] for _ in range(count)], [0] * count
    for path in sorted(groups, key=lambda key: (-weights[key], key)):
        index = min(range(count), key=lambda i: (loads[i], i))
        shards[index].extend(groups[path])
        loads[index] += weights[path]
    return [sorted(shard) for shard in shards]


def _identity():
    return {
        "platform": sys.platform,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "revision": os.environ.get("GITHUB_SHA", "local"),
        "run": os.environ.get("GITHUB_RUN_ID", "local"),
        "attempt": os.environ.get("GITHUB_RUN_ATTEMPT", "local"),
    }


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def pytest_addoption(parser):
    group = parser.getgroup("engine-ci-shard")
    group.addoption("--ci-shard-index", type=int)
    group.addoption("--ci-shard-count", type=int)
    group.addoption("--ci-shard-manifest-dir", type=Path)


def pytest_configure(config):
    index = config.getoption("ci_shard_index")
    count = config.getoption("ci_shard_count")
    directory = config.getoption("ci_shard_manifest_dir")
    if index is None and count is None and directory is None:
        return
    if index is None or count is None or directory is None or not 0 <= index < count:
        raise pytest.UsageError("Supply all shard options with 0 <= index < count")
    if config.option.collectonly:
        raise pytest.UsageError("Shard receipts require execution, not --collect-only")
    if not hasattr(config, "workerinput") and (
        config.getoption("numprocesses", default=None) != 2
        or config.getoption("dist", default=None) != "loadfile"
        or str(config.getoption("maxworkerrestart", default=None)) != "0"
    ):
        raise pytest.UsageError("Shards require -n 2 --dist=loadfile --max-worker-restart=0")
    config.pluginmanager.register(
        ShardRecorder(config, index, count, directory), "engine-ci-recorder"
    )


class ShardRecorder:
    def __init__(self, config, index, count, directory):
        self.config, self.directory = config, directory
        self.worker = getattr(config, "workerinput", {}).get("workerid")
        self.base = {
            "version": SCHEMA_VERSION,
            "identity": _identity(),
            "index": index,
            "count": count,
        }
        self.executed, self.finished, self.failed = [], [], []
        self.worker_status = {}

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config, items):
        ids = [item.nodeid for item in items]
        selected = partition(ids, self.base["count"])[self.base["index"]]
        keep = set(selected)
        deselected = [item for item in items if item.nodeid not in keep]
        items[:] = [item for item in items if item.nodeid in keep]
        config.hook.pytest_deselected(items=deselected)
        _write(
            self.directory / f"shard-{self.base['index']}-{self.worker}.json",
            {
                **self.base,
                "worker": self.worker,
                "full_count": len(ids),
                "full_digest": fingerprint(ids),
                "selected": selected,
            },
        )

    def pytest_runtest_logreport(self, report):
        if self.worker is None:
            if report.when == "setup":
                self.executed.append(report.nodeid)
            if report.when == "teardown":
                self.finished.append(report.nodeid)
            if report.failed:
                self.failed.append(report.nodeid)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        self.worker_status[node.gateway.id] = {
            "exitstatus": getattr(node, "workeroutput", {}).get("exitstatus"),
            "error": str(error) if error is not None else None,
        }

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, exitstatus):
        if self.worker is None:
            _write(
                self.directory / f"shard-{self.base['index']}-result.json",
                {
                    **self.base,
                    "status": "success" if exitstatus == 0 else "failed",
                    "exitstatus": int(exitstatus),
                    "workers": self.worker_status,
                    "executed": self.executed,
                    "finished": self.finished,
                    "failed": self.failed,
                },
            )


def collect_ids(paths):
    class Collector:
        ids = []

        def pytest_collection_finish(self, session):
            self.ids = [item.nodeid for item in session.items]

    collector = Collector()
    code = pytest.main(
        ["--collect-only", "-q", "-o", "addopts=", "-n", "0", *paths], plugins=[collector]
    )
    if code != 0:
        raise ValueError(f"Full pytest collection failed: exit {code}")
    return _node_ids(collector.ids)


def verify_manifests(directory, count, workers, expected_ids, job_result):
    """Require every successful worker and exact, once-only execution of the suite."""
    if job_result != "success":
        raise ValueError(f"Shard jobs did not all succeed: {job_result}")
    if type(workers) is not int or workers != 2:
        raise ValueError("Expected exactly two xdist workers per shard")
    expected = partition(expected_ids, count)
    full_count, full_digest = len(expected_ids), fingerprint(expected_ids)
    rows = {}
    for path in sorted(directory.rglob("*.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, UnicodeError) as error:
            raise ValueError(f"Invalid manifest: {path}") from error
        if not isinstance(row, dict) or type(row.get("index")) is not int:
            raise ValueError(f"Malformed manifest: {path}")
        index, kind = row["index"], row.get("worker", "result")
        if kind not in {"result", "gw0", "gw1"} or not 0 <= index < count:
            raise ValueError(f"Unexpected shard or worker: {path}")
        key = (index, kind)
        if key in rows or path.name != f"shard-{index}-{kind}.json":
            raise ValueError(f"Duplicate or misnamed manifest: {path}")
        if (
            row.get("version") != SCHEMA_VERSION
            or row.get("identity") != _identity()
            or type(row.get("count")) is not int
            or row["count"] != count
        ):
            raise ValueError(f"Manifest version, identity or shard count differs: {path}")
        rows[key] = row
    required = {(i, kind) for i in range(count) for kind in ("gw0", "gw1", "result")}
    if set(rows) != required:
        raise ValueError(
            f"Missing or unexpected manifests: {set(rows) ^ required}. "
            "Shard receipts are strictly bound to run_attempt; partial reruns leave "
            "receipts missing for shards that were not rerun. Use Re-run all jobs."
        )
    executed = []
    for index, selected in enumerate(expected):
        for worker in ("gw0", "gw1"):
            row = rows[index, worker]
            if (
                row.get("full_count") != full_count
                or row.get("full_digest") != full_digest
                or _node_ids(row.get("selected")) != selected
            ):
                raise ValueError(
                    f"Collection fingerprint or file partition differs: {index}/{worker}"
                )
        result = rows[index, "result"]
        if (
            result.get("status") != "success"
            or type(result.get("exitstatus")) is not int
            or result["exitstatus"] != 0
            or result.get("failed") != []
            or result.get("workers")
            != {worker: {"exitstatus": 0, "error": None} for worker in ("gw0", "gw1")}
        ):
            raise ValueError(f"Shard or worker did not finish successfully: {index}")
        if (
            _node_ids(result.get("executed")) != selected
            or _node_ids(result.get("finished")) != selected
        ):
            raise ValueError(f"Actual execution differs from selected tests: {index}")
        executed.extend(result["executed"])
    if _node_ids(executed) != _node_ids(expected_ids):
        raise ValueError("Executed shard union differs from the complete pytest collection")
    return full_count, [len(shard) for shard in expected]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collect = commands.add_parser("collect")
    collect.add_argument("--output", type=Path, required=True)
    verify = commands.add_parser("verify")
    verify.add_argument("--directory", type=Path, required=True)
    verify.add_argument("--workers", type=int, default=2)
    verify.add_argument("--job-result", required=True)
    for command in (collect, verify):
        command.add_argument("--count", type=int, required=True)
        command.add_argument("paths", nargs="*", default=["tests"])
    args = parser.parse_args()
    try:
        if args.command == "verify" and args.job_result != "success":
            raise ValueError(f"Shard jobs did not all succeed: {args.job_result}")
        ids = collect_ids(args.paths)
        if args.command == "collect":
            shards = partition(ids, args.count)
            _write(
                args.output,
                {
                    "identity": _identity(),
                    "full_digest": fingerprint(ids),
                    "collected": ids,
                    "shards": shards,
                },
            )
            sizes = [len(shard) for shard in shards]
        else:
            _, sizes = verify_manifests(
                args.directory, args.count, args.workers, ids, args.job_result
            )
        print(
            f"Verified {len(ids)} collected tests, file-affine shards {sizes}, SHA256 {fingerprint(ids)}"
        )
    except (OSError, ValueError) as error:
        parser.exit(1, f"CI shard verification failed: {error}\n")


if __name__ == "__main__":
    # Match `python -m pytest` imports when invoked as `python scripts/...py`.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    main()
