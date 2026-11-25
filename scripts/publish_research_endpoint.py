"""Publish a healthy Quick or Named Tunnel using a repository-scoped SSH key."""

import argparse
import json
import os
import re
import runpy
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

REPOSITORY = "ssh://git@ssh.github.com:443/intellistream/auto-research-report-runtime.git"
ENDPOINT = re.compile(r"https://[a-z0-9]+(?:-[a-z0-9]+)*\.trycloudflare\.com")
_BANNER_BORDER = "+" + "-" * 92 + "+"
_BANNER_TITLE = (
    "|  Your quick Tunnel has been created! Visit it at (it may take some time to be reachable):  |"
)
_BANNER_START = re.compile(
    r"(?P<timestamp>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z) INF "
    + re.escape(_BANNER_BORDER)
)
_CANDIDATE_SOURCE = "cloudflared-startup-box-v1"
_NAMED_CANDIDATE_SOURCE = "named-tunnel-config-v1"
MAX_LOG_BYTES = 65536
POLL_SECONDS = 30
PUBLIC_CONFIG = "https://lab.sage.org.ai/auto-research-report-runtime/research-api.json"
PROBE_TIMEOUT_SECONDS = 12
PROBE_ATTEMPTS = 3
PROBE_RETRY_DELAY_SECONDS = 2
VISIBILITY_TIMEOUT_SECONDS = 12
VISIBILITY_ATTEMPTS = 3
VISIBILITY_RETRY_DELAY_SECONDS = 2
CYCLE_DEADLINE_SECONDS = 120
PAGES_RETRY_SECONDS = 660

# -I intentionally excludes the script directory from sys.path. Load only the
# sibling in this trusted release, never a module found in the environment/CWD.
_tunnel = runpy.run_path(str(Path(__file__).resolve().with_name("run_research_tunnel.py")))


class PublisherError(RuntimeError):
    """A safe diagnostic category without command output or private configuration."""


def load_tunnel_config(path):
    try:
        return (
            _tunnel["load_config"](path, read_token=False)
            if path is not None
            else _tunnel["TunnelConfig"]()
        )
    except (ValueError, OSError) as exc:
        raise PublisherError("tunnel_configuration_invalid") from exc


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def protected_file(path, *, private=False):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise PublisherError("configuration_not_regular_file")
    if os.name != "nt" and stat.S_IMODE(info.st_mode) & (0o077 if private else 0o022):
        raise PublisherError("configuration_permissions")


@dataclass(frozen=True)
class Config:
    repository: str
    branch: str
    file: str
    work_dir: Path
    ssh_key: Path
    known_hosts: Path
    log_path: Path
    tunnel_config: Path | None = None

    @classmethod
    def load(cls, path, *, validate_credentials=True):
        protected_file(path, private=True)
        if path.stat().st_size > 4096:
            raise PublisherError("configuration_too_large")
        value = json.loads(path.read_text(encoding="utf-8"))
        expected = {
            "repository",
            "branch",
            "file",
            "work_dir",
            "ssh_key",
            "known_hosts",
            "log_path",
        }
        if (
            not isinstance(value, dict)
            or not expected <= set(value)
            or set(value) - expected - {"tunnel_config"}
        ):
            raise PublisherError("configuration_fields")
        if any(not isinstance(item, str) or not item or "\x00" in item for item in value.values()):
            raise PublisherError("configuration_values")
        if (value["repository"], value["branch"], value["file"]) != (
            REPOSITORY,
            "main",
            "research-api.json",
        ):
            raise PublisherError("repository_not_allowed")
        for name in ("work_dir", "ssh_key", "known_hosts", "log_path"):
            candidate = Path(value[name])
            if not candidate.is_absolute() or candidate.is_symlink():
                raise PublisherError("configuration_path")
            value[name] = candidate.resolve()
        if "tunnel_config" in value:
            candidate = Path(value["tunnel_config"])
            if not candidate.is_absolute():
                raise PublisherError("configuration_path")
            value["tunnel_config"] = candidate
        config = cls(**value)
        if validate_credentials:
            config.validate_credentials()
        return config

    def validate_credentials(self):
        protected_file(self.ssh_key, private=True)
        protected_file(self.known_hosts)
        if self.ssh_key.stat().st_size == 0 or self.known_hosts.stat().st_size == 0:
            raise PublisherError("ssh_configuration_empty")


def atomic_json(path, value):
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def writer_lock(path):
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(descriptor, "r+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt

                stream.write(b"0")
                stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise PublisherError("publisher_already_running") from exc
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def log_endpoint(path):
    """Read at most 64 KiB across the active file and three Supervisor rotations."""
    remaining = MAX_LOG_BYTES
    pieces = []
    seen = set()
    for candidate in [path, *(Path(f"{path}.{index}") for index in range(1, 4))]:
        if remaining <= 0:
            break
        try:
            descriptor = os.open(candidate, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            continue
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise PublisherError("tunnel_log_not_regular")
            identity = (info.st_dev, info.st_ino)
            if identity in seen:
                continue
            seen.add(identity)
            length = min(remaining, info.st_size)
            stream.seek(max(0, info.st_size - length))
            pieces.insert(0, stream.read(length))
            remaining -= length
    # Rotations are consecutive slices of the same log stream; do not synthesize
    # newlines that could change whether four real, consecutive lines form a box.
    lines = b"".join(pieces).decode("utf-8", errors="replace").split("\n")
    lines = [line.removesuffix("\r") for line in lines]
    endpoint = None
    consumed_through = -1
    for index in range(len(lines) - 3):
        if index <= consumed_through:
            continue
        match = _BANNER_START.fullmatch(lines[index])
        if not match:
            continue
        prefix = match["timestamp"] + " INF "
        if (
            lines[index + 1] != prefix + _BANNER_TITLE
            or lines[index + 3] != prefix + _BANNER_BORDER
        ):
            continue
        line = lines[index + 2]
        if (
            not line.startswith(prefix + "|  ")
            or not line.endswith("|")
            or len(line) != len(prefix) + len(_BANNER_BORDER)
        ):
            continue
        candidate = line[len(prefix) + 3 : -1].rstrip(" ")
        if ENDPOINT.fullmatch(candidate) and line == prefix + "|  " + candidate.ljust(90) + "|":
            endpoint = candidate
            consumed_through = index + 3
    return endpoint


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        return None


def probe(endpoint, *, allowed_endpoint=None, sleep=time.sleep):
    valid = isinstance(endpoint, str) and (
        ENDPOINT.fullmatch(endpoint) if allowed_endpoint is None else endpoint == allowed_endpoint
    )
    if not valid:
        raise PublisherError("endpoint_invalid")
    opener = urllib.request.build_opener(NoRedirect)
    request = urllib.request.Request(endpoint + "/readyz", headers={"Accept": "application/json"})
    for attempt in range(PROBE_ATTEMPTS):
        try:
            with opener.open(request, timeout=PROBE_TIMEOUT_SECONDS) as response:
                body = response.read(513)
                if (
                    response.status != 200
                    or response.headers.get_content_type() != "application/json"
                    or len(body) > 512
                ):
                    raise PublisherError("endpoint_not_ready")
                value = json.loads(body)
                if not isinstance(value, dict) or value.get("status") != "ready":
                    raise PublisherError("endpoint_not_ready")
                return
        except (OSError, ValueError, AttributeError, urllib.error.URLError) as exc:
            if attempt == PROBE_ATTEMPTS - 1:
                raise PublisherError("endpoint_probe_failed") from exc
            sleep(PROBE_RETRY_DELAY_SECONDS)


def publicly_visible(endpoint, *, sleep=time.sleep):
    """Confirm the served Pages file, independently of a successful Git push."""
    request = urllib.request.Request(
        f"{PUBLIC_CONFIG}?v={int(time.time()) // POLL_SECONDS}",
        headers={
            "Accept": "application/json",
            "Cache-Control": "no-cache",
            "User-Agent": "sage-research-endpoint-publisher/1.0",
        },
    )
    opener = urllib.request.build_opener(NoRedirect)
    for attempt in range(VISIBILITY_ATTEMPTS):
        try:
            with opener.open(request, timeout=VISIBILITY_TIMEOUT_SECONDS) as response:
                body = response.read(2049)
                if (
                    response.status != 200
                    or response.headers.get_content_type() != "application/json"
                    or len(body) > 2048
                ):
                    return False
                value = json.loads(body)
                return value.get("version") == 1 and value.get("apiBase") == endpoint
        except (OSError, ValueError, AttributeError, urllib.error.URLError):
            if attempt == VISIBILITY_ATTEMPTS - 1:
                return False
            sleep(VISIBILITY_RETRY_DELAY_SECONDS)


class Publisher:
    def __init__(self, config, *, tunnel_config=None):
        self.config = config
        self.tunnel = load_tunnel_config(
            tunnel_config if tunnel_config is not None else config.tunnel_config
        )
        self.allowed_endpoint = self.tunnel.public_url
        self.state_path = config.work_dir.parent / "state.json"
        self.deadline = 0

    def git(self, *arguments, input=None, network=False, check=True, index=None):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise PublisherError("cycle_deadline")
        config = self.config
        ssh = shlex.join(
            [
                "ssh",
                "-4",
                "-F",
                os.devnull,
                "-i",
                str(config.ssh_key),
                "-o",
                f"UserKnownHostsFile={config.known_hosts}",
                "-o",
                f"GlobalKnownHostsFile={os.devnull}",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "IdentityAgent=none",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=15",
            ]
        )
        environment = {
            key: value
            for key, value in os.environ.items()
            if key in {"PATH", "HOME", "LANG", "LC_ALL", "SYSTEMROOT"}
        }
        environment.update(
            GIT_SSH_COMMAND=ssh,
            GIT_TERMINAL_PROMPT="0",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_AUTHOR_NAME="Research endpoint publisher",
            GIT_AUTHOR_EMAIL="research-endpoint@localhost",
            GIT_COMMITTER_NAME="Research endpoint publisher",
            GIT_COMMITTER_EMAIL="research-endpoint@localhost",
        )
        if index:
            environment["GIT_INDEX_FILE"] = str(index)
        command = [
            "git",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-C",
            str(config.work_dir),
            *arguments,
        ]
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            start_new_session=os.name != "nt",
        )
        try:
            output, error = process.communicate(
                input.encode("utf-8") if input is not None else None,
                timeout=min(20 if network else 5, remaining),
            )
        except subprocess.TimeoutExpired as exc:
            if os.name == "nt":
                process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            raise PublisherError("git_timeout") from exc
        if check and process.returncode:
            raise PublisherError("git_command_failed")
        return process.returncode, output.decode("utf-8", errors="replace").strip()

    def prepare_repository(self):
        directory = self.config.work_dir
        if directory.is_symlink():
            raise PublisherError("repository_symlink")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not (directory / ".git").exists():
            if any(directory.iterdir()):
                raise PublisherError("repository_directory_not_empty")
            self.git("init", "--initial-branch", "main")
            self.git("remote", "add", "origin", self.config.repository)
        if not (directory / ".git").is_dir() or (directory / ".git").is_symlink():
            raise PublisherError("repository_not_standalone")
        _, top = self.git("rev-parse", "--show-toplevel")
        if Path(top).resolve() != directory.resolve():
            raise PublisherError("repository_path_mismatch")
        _, origin = self.git("remote", "get-url", "origin")
        if origin != self.config.repository:
            raise PublisherError("repository_origin_mismatch")
        _, branch = self.git("symbolic-ref", "--short", "HEAD")
        if branch != self.config.branch:
            raise PublisherError("repository_branch_mismatch")
        _, dirty = self.git("status", "--porcelain", "--untracked-files=all")
        if dirty:
            raise PublisherError("repository_dirty")
        code, local = self.git("rev-parse", "--verify", "HEAD", check=False)
        local = None if code else local
        _, remote = self.git("ls-remote", "--heads", "origin", "refs/heads/main", network=True)
        if not remote:
            if local:
                raise PublisherError("remote_branch_missing")
            return None
        self.git(
            "fetch", "--no-tags", "origin", "refs/heads/main:refs/remotes/origin/main", network=True
        )
        _, tip = self.git("rev-parse", "refs/remotes/origin/main")
        if local:
            code, _ = self.git("merge-base", "--is-ancestor", local, tip, check=False)
            if code:
                raise PublisherError("repository_diverged")
        if local != tip:
            self.git("merge", "--ff-only", tip)
        return tip

    def current_endpoint(self, tip):
        if tip is None:
            return None
        _, entry = self.git("ls-tree", tip, "--", self.config.file)
        if not entry:
            return None
        columns = entry.split()
        if len(columns) != 4 or columns[:2] != ["100644", "blob"]:
            raise PublisherError("remote_configuration_type")
        _, size = self.git("cat-file", "-s", columns[2])
        if int(size) > 4096:
            raise PublisherError("remote_configuration_too_large")
        _, raw = self.git("show", f"{tip}:{self.config.file}")
        try:
            value = json.loads(raw)
            if set(value) != {"version", "apiBase", "updatedAt"} or value["version"] != 1:
                raise ValueError
            if not isinstance(value["apiBase"], str) or not (
                ENDPOINT.fullmatch(value["apiBase"])
                or (self.allowed_endpoint is not None and value["apiBase"] == self.allowed_endpoint)
            ):
                raise ValueError
            if not value["updatedAt"].endswith("Z"):
                raise ValueError
            datetime.fromisoformat(value["updatedAt"].replace("Z", "+00:00"))
            return value["apiBase"]
        except (TypeError, ValueError, KeyError, AttributeError) as exc:
            raise PublisherError("remote_configuration_invalid") from exc

    def publish(self, endpoint, tip):
        payload = (
            json.dumps(
                {"version": 1, "apiBase": endpoint, "updatedAt": timestamp()},
                sort_keys=True,
                indent=2,
            )
            + "\n"
        )
        descriptor, temporary = tempfile.mkstemp(
            prefix=".publisher-index-", dir=self.config.work_dir.parent
        )
        os.close(descriptor)
        index = Path(temporary)
        index.unlink()
        try:
            self.git("read-tree", *([tip] if tip else ["--empty"]), index=index)
            _, blob = self.git("hash-object", "-w", "--stdin", input=payload)
            self.git(
                "update-index",
                "--add",
                "--cacheinfo",
                f"100644,{blob},{self.config.file}",
                index=index,
            )
            _, tree = self.git("write-tree", index=index)
            parents = ["-p", tip] if tip else []
            _, commit = self.git(
                "commit-tree", tree, *parents, input="Update research API endpoint\n"
            )
            # A competing remote update is rejected; the next poll fetches its new tip.
            self.git("push", "origin", f"{commit}:refs/heads/main", network=True)
            return commit
        finally:
            index.unlink(missing_ok=True)
            Path(f"{index}.lock").unlink(missing_ok=True)

    def once(self):
        if not self.tunnel.publish_endpoint:
            return "disabled"
        self.deadline = time.monotonic() + CYCLE_DEADLINE_SECONDS
        state = {}
        if self.state_path.exists():
            protected_file(self.state_path, private=True)
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                raise PublisherError("state_invalid")
        if self.tunnel.mode == "named":
            endpoint = self.allowed_endpoint
            source = _NAMED_CANDIDATE_SOURCE
        else:
            source = _CANDIDATE_SOURCE
            endpoint = log_endpoint(self.config.log_path)
            if endpoint is None and state.get("candidateSource") == source:
                endpoint = state.get("candidate")
            if not isinstance(endpoint, str) or not ENDPOINT.fullmatch(endpoint):
                raise PublisherError("endpoint_missing")
        if state.get("candidate") != endpoint or state.get("candidateSource") != source:
            state.update(version=1, candidate=endpoint, candidateSource=source)
            atomic_json(self.state_path, state)
        if self.allowed_endpoint is None:
            probe(endpoint)
        else:
            probe(endpoint, allowed_endpoint=self.allowed_endpoint)
        tip = self.prepare_repository()
        changed = self.current_endpoint(tip) != endpoint
        commit = self.publish(endpoint, tip) if changed else tip
        now = time.time()
        if changed or commit != state.get("commit") or "publicationAttemptAt" not in state:
            _, committed = self.git("show", "-s", "--format=%ct", commit)
            state.update(
                publicationAttemptAt=int(committed),
                publicationRetryAt=int(committed) + PAGES_RETRY_SECONDS,
                publicationFailures=0,
            )
        # Also upgrade persisted cooldowns from older publisher versions.
        state["publicationRetryAt"] = max(
            state.get("publicationRetryAt", 0), state["publicationAttemptAt"] + PAGES_RETRY_SECONDS
        )
        if publicly_visible(endpoint):
            state.update(visibleAt=timestamp(), publicationFailures=0)
            outcome = "published" if changed else "unchanged"
        else:
            state.pop("visibleAt", None)
            state["publicationFailures"] = min(state.get("publicationFailures", 0) + 1, 2)
            if state["publicationFailures"] >= 2 and now >= state["publicationRetryAt"]:
                commit = self.publish(endpoint, commit)
                state.update(publicationAttemptAt=now, publicationRetryAt=now + PAGES_RETRY_SECONDS)
            outcome = "awaiting_publication"
        state.update(published=endpoint, commit=commit, checkedAt=timestamp())
        atomic_json(self.state_path, state)
        return outcome


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--tunnel-config", type=Path)
    arguments = parser.parse_args(argv)
    os.umask(0o077)
    try:
        # An explicit disabled tunnel works even without a publisher config/key.
        if arguments.tunnel_config is not None:
            tunnel = load_tunnel_config(arguments.tunnel_config)
            if not tunnel.publish_endpoint:
                print("endpoint-publisher status=disabled", flush=True)
                return 0
        config = Config.load(arguments.config, validate_credentials=False)
        publisher = Publisher(config, tunnel_config=arguments.tunnel_config)
        if not publisher.tunnel.publish_endpoint:
            print("endpoint-publisher status=disabled", flush=True)
            return 0
        config.validate_credentials()
        config.work_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with writer_lock(config.work_dir.parent / "publisher.lock"):
            while True:
                try:
                    outcome = publisher.once()
                    print(f"endpoint-publisher status={outcome}", flush=True)
                    failed = False
                except (PublisherError, OSError, ValueError) as exc:
                    category = str(exc) if isinstance(exc, PublisherError) else type(exc).__name__
                    print(f"endpoint-publisher error={category}", file=sys.stderr, flush=True)
                    failed = True
                if arguments.once:
                    return int(failed)
                time.sleep(POLL_SECONDS)
    except (PublisherError, OSError, ValueError) as exc:
        category = str(exc) if isinstance(exc, PublisherError) else type(exc).__name__
        print(f"endpoint-publisher startup={category}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
