"""Stage one Git commit on the Linux host; activate only with a config SHA guard.

No SSH, dependency installation, credential reads, timer changes, or model calls.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import runpy
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

RUNTIME_PATHS = ("src", "config", "scripts", "pyproject.toml", "README.md", "deploy/daily-report")
CONTROL_FILES = (
    "scheduler.py",
    "assemble_current_guidance.py",
    "reuse_kimi_overview.py",
    "coverage_gate.py",
    "prepare_reader_checkpoint.py",
)
RELEASE_METADATA = {
    "model_policy": "flash-kimi-priority-v1",
    "flash_model": "deepseek-v4.1-flash",
    "deep_model": "kimi-k3.1-pro",
    "daily_kimi_limit": 12,
    "arxiv_date_basis": "announcement",
}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_file(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or symlink file: {path}")
    return path.read_bytes()


def json_bytes(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def safe_path(root: Path, path: Path) -> Path:
    if not path.is_absolute() or not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Deployment path escapes its target root")
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise ValueError(f"Refusing symlink deployment path: {current}")
    return path


def git_archive(repository: Path, commit: str) -> tuple[bytes, dict[str, tuple[bytes, int]]]:
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise ValueError("--commit requires a full lowercase 40-hex Git commit")
    prefix = ["git", "-c", "core.autocrlf=false", "-c", "core.eol=lf", "-C", str(repository)]
    resolved = subprocess.run(
        [*prefix, "rev-parse", "--verify", commit + "^{commit}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if resolved != commit:
        raise ValueError("Git did not resolve the exact requested commit")
    tree = subprocess.run(
        [*prefix, "ls-tree", "-rz", commit, "--", *RUNTIME_PATHS], check=True, capture_output=True
    ).stdout
    expected = {}
    for row in tree.split(b"\0"):
        if row:
            metadata, name = row.split(b"\t", 1)
            mode, kind, oid = metadata.decode().split()
            if kind != "blob" or mode not in {"100644", "100755"}:
                raise ValueError("Runtime paths must contain regular Git files")
            expected[name.decode()] = (oid, int(mode, 8) & 0o777)
    required = {
        "pyproject.toml",
        "README.md",
        "deploy/daily-report/entrypoint.py",
        *("deploy/daily-report/" + name for name in CONTROL_FILES),
    }
    if not required <= expected.keys() or not any(name.startswith("src/") for name in expected):
        raise ValueError("Commit does not contain the complete formal runtime")
    archive = subprocess.run(
        [*prefix, "archive", "--format=tar", commit, "--", *RUNTIME_PATHS],
        check=True,
        capture_output=True,
    ).stdout
    files = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as stream:
        for member in stream:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or "\\" in member.name:
                raise ValueError("Unsafe Git archive path")
            if member.isdir():
                continue
            if not member.isfile() or member.name not in expected or member.name in files:
                raise ValueError("Unexpected Git archive entry")
            body = stream.extractfile(member).read()
            oid, mode = expected[member.name]
            # Reject export-subst/export-ignore drift rather than claiming changed bytes are Git blobs.
            blob = hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
            if blob != oid:
                raise ValueError("Archived runtime bytes differ from the committed Git blob")
            files[member.name] = (body, mode)
    if files.keys() != expected.keys():
        raise ValueError("Git archive omitted runtime files")
    return archive, files


def stage_release(repository: Path, commit: str, root: Path) -> tuple[Path, dict]:
    if root.is_symlink() or not root.is_absolute():
        raise ValueError("Target root must be an absolute, nonsymlink directory")
    root = root.resolve()
    if not root.is_dir():
        raise ValueError("Target daily-report root must already exist")
    archive, files = git_archive(repository, commit)
    releases = safe_path(root, root / "releases")
    releases.mkdir(exist_ok=True, mode=0o755)
    release = safe_path(root, releases / ("git-" + commit))
    contents = {"generator/" + name: body for name, (body, _) in files.items()}
    contents["entrypoint.py"] = files["deploy/daily-report/entrypoint.py"][0]
    checksums = {name: sha(body) for name, body in sorted(contents.items())}
    if release.exists():
        receipt = json.loads(read_file(release / "release-receipt.json"))
        children = list(release.rglob("*"))
        if any(path.is_symlink() for path in children):
            raise ValueError("Existing commit release contains a symlink")
        actual = {p.relative_to(release).as_posix() for p in children if p.is_file()}
        if (
            receipt.get("source_commit") != commit
            or receipt.get("base_commit") != commit
            or receipt.get("release_id") != release.name
            or any(receipt.get(key) != value for key, value in RELEASE_METADATA.items())
            or receipt.get("archive_sha256") != sha(archive)
            or receipt.get("runtime_paths") != list(RUNTIME_PATHS)
            or receipt.get("files_sha256") != checksums
            or actual != set(checksums) | {"release-receipt.json"}
        ):
            raise ValueError("Existing commit release differs; no old receipt is overwritten")
        for name, checksum in checksums.items():
            if sha(read_file(safe_path(root, release / name))) != checksum:
                raise ValueError("Existing commit release has changed bytes")
        return release, receipt
    stage = Path(tempfile.mkdtemp(prefix=".git-" + commit + "-", dir=releases))
    try:
        for name, body in contents.items():
            target = safe_path(root, stage / name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
            source_name = name.removeprefix("generator/")
            mode = files[source_name][1] if name.startswith("generator/") else 0o644
            target.chmod(0o755 if mode & 0o111 else 0o644)
        receipt = {
            "schema_version": "daily-report-commit-release/1",
            "release_id": release.name,
            "source_commit": commit,
            "base_commit": commit,
            **RELEASE_METADATA,
            "archive_sha256": sha(archive),
            "runtime_paths": list(RUNTIME_PATHS),
            "files_sha256": checksums,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        (stage / "release-receipt.json").write_bytes(json_bytes(receipt))
        (stage / "release-receipt.json").chmod(0o644)
        for path in [stage, *(p for p in stage.rglob("*") if p.is_dir())]:
            path.chmod(0o755)
        # The complete directory becomes visible once. Never replace an existing release.
        if release.exists():
            raise ValueError("Another deployment created the same release")
        stage.rename(release)
        return release, receipt
    finally:
        if stage.exists():
            if stage.parent.resolve() != releases.resolve() or not stage.name.startswith(".git-"):
                raise ValueError("Refusing unsafe staging cleanup")
            shutil.rmtree(stage)


def probe_release(release: Path, python: Path, user: str, *, runner=subprocess.run) -> list[dict]:
    entrypoint = release / "entrypoint.py"
    prefix = ["runuser", "-u", user, "--", str(python), "-I", "-B"]
    source = release / "generator/src"
    code = (
        "import importlib,json,sys;from pathlib import Path;"
        "root=Path(sys.argv[1]).resolve();sys.path.insert(0,str(root));"
        "names=['sage_vllm_daily','sage_vllm_daily.schemas',"
        "'sage_vllm_daily.daily_report.model_routing',"
        "'sage_vllm_daily.retrieval.arxiv_announcements'];"
        "paths={n:str(Path(importlib.import_module(n).__file__).resolve()) for n in names};"
        "assert all(Path(p).is_relative_to(root) for p in paths.values());"
        "print(json.dumps({'source_root':str(root),'module_files':paths}))"
    )
    commands = [
        prefix + [str(entrypoint), "--release-info"],
        prefix + [str(entrypoint), "assemble-report", "--help"],
        prefix + ["-c", code, str(source)],
    ]
    records = []
    for kind, command in zip(("release_info", "help", "source_provenance"), commands, strict=True):
        result = runner(
            command,
            capture_output=True,
            text=True,
            timeout=180,
            cwd=release,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"},
        )
        if result.returncode:
            raise ValueError(f"Service-user {kind} probe failed: {result.stderr[-1500:]}")
        if kind == "release_info":
            info = json.loads(result.stdout)
            expected = {
                "base_commit": release.name.removeprefix("git-"),
                "release_id": release.name,
                **RELEASE_METADATA,
            }
            if any(info.get(key) != value for key, value in expected.items()):
                raise ValueError("Service-user release provenance differs")
        elif kind == "source_provenance":
            info = json.loads(result.stdout)
            paths = info.get("module_files")
            if (
                info.get("source_root") != str(source.resolve())
                or not isinstance(paths, dict)
                or not paths
                or any(
                    not isinstance(path, str)
                    or not Path(path).resolve().is_relative_to(source.resolve())
                    for path in paths.values()
                )
            ):
                raise ValueError("Service-user import provenance differs")
        else:
            info = {"stdout_sha256": sha(result.stdout.encode())}
        records.append({"kind": kind, "user": user, "passed": True, "result": info})
    return records


@contextmanager
def existing_lock(path: Path):
    """Read-only existing scheduler locks; never create or rewrite daily data."""
    import fcntl

    if path.is_symlink() or not path.is_file():
        raise ValueError("Activation requires the existing scheduler state/generator locks")
    with path.open("rb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Scheduler/generator is busy; activation was not attempted") from error
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def atomic_preserving(path: Path, data: bytes, metadata, *, create_only=False) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".activate-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            if os.name == "posix":
                os.fchown(stream.fileno(), metadata.st_uid, metadata.st_gid)
            os.fchmod(stream.fileno(), stat.S_IMODE(metadata.st_mode))
            os.fsync(stream.fileno())
        if create_only:
            os.link(temporary, path)
            temporary.unlink()
        else:
            os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def validate_scheduler_config(config_path: Path, config: dict, release: Path) -> None:
    """Use the committed control's own parser before switching the active config."""
    control = release / "generator/deploy/daily-report/scheduler.py"
    api = runpy.run_path(str(control))
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=config_path.parent, prefix=".config-probe-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(json_bytes(config))
        parsed = api["Config"].load(temporary)
        if parsed.generator_commit != config["generator_commit"]:
            raise ValueError("Committed scheduler parser returned another commit")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def activate_release(
    root: Path,
    release: Path,
    commit: str,
    expected_config_sha: str,
    python: Path,
    probes: list[dict],
) -> dict:
    if os.name != "posix":
        raise ValueError("Activation runs on the Linux target host")
    if re.fullmatch(r"[0-9a-f]{64}", expected_config_sha or "") is None:
        raise ValueError("--activate requires --expected-config-sha256")
    if {p["kind"] for p in probes if p.get("passed")} != {
        "release_info",
        "help",
        "source_provenance",
    }:
        raise ValueError("All actual service-user probes must pass before activation")
    root = root.resolve()
    config_path = safe_path(root, root / "config/scheduler.json")
    previous = read_file(config_path)
    if sha(previous) != expected_config_sha:
        raise ValueError("Scheduler config SHA guard changed")
    config = json.loads(previous)
    data_root = Path(config["data_dir"])
    if not data_root.is_absolute():
        data_root = config_path.parent / data_root
    data_root = data_root.resolve()
    new_config = {
        **config,
        "generator_command": [str(python), "-I", "-B", str(release / "entrypoint.py")],
        "source_dir": str(release / "generator"),
        "generator_commit": commit,
    }
    control_root = safe_path(root, root / "deploy")
    replacements = {
        safe_path(root, control_root / name): read_file(
            release / "generator/deploy/daily-report" / name
        )
        for name in CONTROL_FILES
    }
    replacements[config_path] = json_bytes(new_config)
    with ExitStack() as stack:
        # Same order as the native scheduler, with no new lock file or data write.
        stack.enter_context(existing_lock(data_root / "state.lock"))
        stack.enter_context(existing_lock(data_root / "generator.lock"))
        if sha(read_file(config_path)) != expected_config_sha:
            raise ValueError("Scheduler config SHA guard changed while waiting for locks")
        validate_scheduler_config(config_path, new_config, release)
        owner = (control_root / "scheduler.py").stat()
        originals = {}
        for path in replacements:
            if path.exists() or path.is_symlink():
                originals[path] = (read_file(path), path.stat())
            else:
                if (
                    path == config_path
                    or path.name not in CONTROL_FILES
                    or path.parent != control_root
                ):
                    raise ValueError("Only an explicit new control file may be created")
                source = release / "generator/deploy/daily-report" / path.name
                metadata = SimpleNamespace(
                    st_uid=owner.st_uid,
                    st_gid=owner.st_gid,
                    st_mode=stat.S_IFREG | stat.S_IMODE(source.stat().st_mode),
                )
                originals[path] = (None, metadata)
        backup = safe_path(
            root,
            control_root
            / "backups"
            / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex),
        )
        backup.mkdir(parents=True, mode=0o700)
        for path, (body, metadata) in originals.items():
            if body is not None:
                target = backup / ("scheduler-config.json" if path == config_path else path.name)
                atomic_preserving(target, body, metadata)
        record = {
            "source_commit": commit,
            "release": str(release),
            "config_before_sha256": sha(previous),
            "config_after_sha256": sha(replacements[config_path]),
            "changed_config_fields": ["generator_command", "source_dir", "generator_commit"],
            "deployed_files_sha256": {str(path): sha(body) for path, body in replacements.items()},
            "originals": {
                str(path): {
                    "existed": body is not None,
                    "sha256": sha(body) if body is not None else None,
                    "uid": meta.st_uid,
                    "gid": meta.st_gid,
                    "mode": stat.S_IMODE(meta.st_mode),
                }
                for path, (body, meta) in originals.items()
            },
            "probes": probes,
            "services_started": False,
            "daily_data_modified": False,
        }
        (backup / "activation.json").write_bytes(json_bytes(record))
        (backup / "activation.json").chmod(0o600)
        changed = []
        try:
            for path, body in replacements.items():
                if path == config_path and sha(read_file(path)) != expected_config_sha:
                    raise ValueError("Scheduler config SHA guard changed before switch")
                if originals[path][0] is None:
                    atomic_preserving(path, body, originals[path][1], create_only=True)
                else:
                    atomic_preserving(path, body, originals[path][1])
                changed.append(path)
            for path, body in replacements.items():
                current, prior = path.stat(), originals[path][1]
                if (
                    read_file(path) != body
                    or current.st_uid != prior.st_uid
                    or current.st_gid != prior.st_gid
                    or stat.S_IMODE(current.st_mode) != stat.S_IMODE(prior.st_mode)
                ):
                    raise ValueError("Activated bytes or ownership differ: " + str(path))
        except BaseException as error:
            rollback_errors = []
            for path in reversed(changed):
                try:
                    original_body, metadata = originals[path]
                    if original_body is None:
                        if path.exists() or path.is_symlink():
                            if sha(read_file(safe_path(root, path))) != sha(replacements[path]):
                                raise ValueError("New control changed by another writer; preserved")
                            path.unlink()
                    else:
                        atomic_preserving(path, original_body, metadata)
                except (ValueError, OSError) as rollback_error:
                    rollback_errors.append(str(rollback_error))
            if rollback_errors:
                raise ValueError(
                    "Activation failed; rollback preserved changed files: "
                    + "; ".join(rollback_errors)
                ) from error
            raise
    return {"activated": True, "backup": str(backup), **record}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--commit", required=True)
    parser.add_argument("--root", type=Path, default=Path("/root/daily-report"))
    parser.add_argument(
        "--python", type=Path, help="Existing target virtualenv Python; no packages are installed"
    )
    parser.add_argument("--service-user", default="dailyreport")
    parser.add_argument("--activate", action="store_true")
    parser.add_argument("--expected-config-sha256")
    args = parser.parse_args(argv)
    if os.name != "posix":
        parser.error("Run this deployment command on the target Linux host")
    if args.activate and not args.expected_config_sha256:
        parser.error("--activate requires --expected-config-sha256")
    root = args.root.absolute()
    python = args.python or root / "venv/bin/python"
    release, receipt = stage_release(args.repository, args.commit, root)
    probes = probe_release(release, python, args.service_user)
    result = {
        "release": str(release),
        "source_commit": args.commit,
        "receipt_sha256": sha(read_file(release / "release-receipt.json")),
        "runtime_files": len(receipt["files_sha256"]),
        "probes": probes,
        "activated": False,
    }
    if args.activate:
        result.update(
            activate_release(
                root, release, args.commit, args.expected_config_sha256, python, probes
            )
        )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(json.dumps({"status": "deployment_rejected", "error": str(error)}), file=sys.stderr)
        raise SystemExit(2) from error
