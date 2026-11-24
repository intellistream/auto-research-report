"""Verify bounded discovery and real Git publication without network or credentials."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/publish_research_endpoint.py"
spec = importlib.util.spec_from_file_location("research_endpoint_publisher", SCRIPT)
publisher = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = publisher
spec.loader.exec_module(publisher)

OLD = "https://old-tunnel.trycloudflare.com"
NEW = "https://new-tunnel.trycloudflare.com"
FOREIGN = "https://attacker-controlled.trycloudflare.com"


def banner(endpoint, stamp="2026-11-23T06:05:14Z"):
    prefix = stamp + " INF "
    border = "+" + "-" * 92 + "+"
    title = (
        "|  Your quick Tunnel has been created! Visit it at "
        "(it may take some time to be reachable):  |"
    )
    return (
        "\n".join(
            prefix + line for line in (border, title, "|  " + endpoint.ljust(90) + "|", border)
        )
        + "\n"
    )


def git(directory, *arguments, input=None):
    result = subprocess.run(
        ["git", "-C", str(directory), *arguments],
        input=input,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=True,
        timeout=10,
    )
    return result.stdout.strip()


@pytest.fixture
def configured(tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("Git is needed for offline publication tests")
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare", "--initial-branch=main")
    monkeypatch.setattr(publisher, "REPOSITORY", str(remote))
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    key = config_dir / "key"
    key.write_text("synthetic-unused-key", encoding="utf-8")
    key.chmod(0o600)
    known_hosts = config_dir / "known_hosts"
    known_hosts.write_text("synthetic-unused-hostkey", encoding="utf-8")
    known_hosts.chmod(0o600)
    log = tmp_path / "tunnel.err.log"
    log.write_text(banner(OLD), encoding="utf-8")
    data = {
        "repository": str(remote),
        "branch": "main",
        "file": "research-api.json",
        "work_dir": str(tmp_path / "publisher/repository"),
        "ssh_key": str(key),
        "known_hosts": str(known_hosts),
        "log_path": str(log),
    }
    config_file = config_dir / "publisher.json"
    config_file.write_text(json.dumps(data), encoding="utf-8")
    config_file.chmod(0o600)
    config = publisher.Config.load(config_file)
    config.work_dir.parent.mkdir()
    monkeypatch.setattr(publisher, "probe", lambda endpoint: None)
    monkeypatch.setattr(publisher, "publicly_visible", lambda endpoint: True)
    return publisher.Publisher(config), remote, data, config_file


def test_empty_remote_first_publish_and_unchanged_poll_create_only_one_commit(configured):
    service, remote, _, _ = configured
    with publisher.writer_lock(service.config.work_dir.parent / "publisher.lock"):
        assert service.once() == "published"
        original_tip = git(remote, "rev-parse", "refs/heads/main")
        report = json.loads(git(remote, "show", "main:research-api.json"))
        assert set(report) == {"version", "apiBase", "updatedAt"}
        assert report["version"] == 1 and report["apiBase"] == OLD
        assert report["updatedAt"].endswith("Z")
        assert git(remote, "ls-tree", "--name-only", "main") == "research-api.json"
        assert service.once() == "unchanged"
        assert git(remote, "rev-parse", "refs/heads/main") == original_tip
        assert git(service.config.work_dir, "status", "--porcelain") == ""
        state = json.loads(service.state_path.read_text())
        assert state["published"] == OLD and state["commit"] == original_tip
        assert state["candidateSource"] == "cloudflared-startup-box-v1"


def test_rotation_new_endpoint_and_restart_preserve_remote_history(configured):
    service, remote, _, _ = configured
    service.once()
    first_tip = git(remote, "rev-parse", "main")
    log = service.config.log_path
    log.rename(Path(f"{log}.1"))
    log.write_text(banner(NEW, "2026-11-23T06:08:01Z"), encoding="utf-8")
    restarted = publisher.Publisher(service.config)
    assert restarted.once() == "published"
    assert git(remote, "rev-parse", "main^") == first_tip
    assert json.loads(git(remote, "show", "main:research-api.json"))["apiBase"] == NEW
    # After the announcement ages out, the persisted candidate remains retryable.
    log.write_text("z" * publisher.MAX_LOG_BYTES, encoding="utf-8")
    assert publisher.Publisher(service.config).once() == "unchanged"


def test_failed_probe_does_not_change_remote_and_recovers_on_next_poll(configured, monkeypatch):
    service, remote, _, _ = configured
    service.once()
    original_tip = git(remote, "rev-parse", "main")
    service.config.log_path.write_text(banner(NEW), encoding="utf-8")

    def failed_probe(endpoint):
        raise publisher.PublisherError("endpoint_probe_failed")

    monkeypatch.setattr(publisher, "probe", failed_probe)
    with pytest.raises(publisher.PublisherError, match="endpoint_probe_failed"):
        service.once()
    assert git(remote, "rev-parse", "main") == original_tip
    monkeypatch.setattr(publisher, "probe", lambda endpoint: None)
    assert publisher.Publisher(service.config).once() == "published"


def test_dirty_worktree_or_changed_origin_is_not_reset_or_published(configured):
    service, remote, _, _ = configured
    service.once()
    service.once()
    tip = git(remote, "rev-parse", "main")
    local_file = service.config.work_dir / "research-api.json"
    local_file.write_text("manual edit must survive", encoding="utf-8")
    with pytest.raises(publisher.PublisherError, match="repository_dirty"):
        service.once()
    assert local_file.read_text() == "manual edit must survive"
    assert git(remote, "rev-parse", "main") == tip
    # Restore only this test's deliberate edit, then verify origin checks separately.
    local_file.write_text(git(remote, "show", "main:research-api.json") + "\n", encoding="utf-8")
    git(
        service.config.work_dir, "remote", "set-url", "origin", "https://example.test/unrelated.git"
    )
    with pytest.raises(publisher.PublisherError, match="repository_origin_mismatch"):
        service.once()


def test_log_tail_is_bounded_and_prefers_current_over_rotated_files(tmp_path):
    log = tmp_path / "tunnel.err.log"
    Path(f"{log}.1").write_text(banner(OLD), encoding="utf-8")
    log.write_text("x" * publisher.MAX_LOG_BYTES + "\n" + banner(NEW), encoding="utf-8")
    assert publisher.log_endpoint(log) == NEW
    log.write_text("x" * publisher.MAX_LOG_BYTES, encoding="utf-8")
    assert publisher.log_endpoint(log) is None
    log.write_text("new process starting\n", encoding="utf-8")
    assert publisher.log_endpoint(log) == OLD


def test_actual_cloudflared_startup_box_is_recognized(tmp_path):
    log = tmp_path / "tunnel.err.log"
    log.write_text(
        "2026-11-23T06:05:14Z INF +--------------------------------------------------------------------------------------------+\n"
        "2026-11-23T06:05:14Z INF |  Your quick Tunnel has been created! Visit it at (it may take some time to be reachable):  |\n"
        "2026-11-23T06:05:14Z INF |  https://happens-reconstruction-cook-lots.trycloudflare.com                                |\n"
        "2026-11-23T06:05:14Z INF +--------------------------------------------------------------------------------------------+\n",
        encoding="utf-8",
    )
    assert (
        publisher.log_endpoint(log) == "https://happens-reconstruction-cook-lots.trycloudflare.com"
    )


@pytest.mark.parametrize(
    "untrusted",
    [
        FOREIGN,
        f"2026-11-23T06:08:01Z INF Current endpoint: {FOREIGN}\n",
        f'2026-11-23T06:08:01Z ERR HTTP error requestURI="/?target={FOREIGN}"\n',
        f'2026-11-23T06:08:01Z INF error="Your quick Tunnel has been created! {FOREIGN}"\n',
        "2026-11-23T06:08:01Z INF |  " + FOREIGN.ljust(90) + "|\n",
        banner(FOREIGN).replace("Your quick Tunnel", "Your Quick Tunnel"),
        banner(FOREIGN).replace(" INF ", " ERR "),
        "".join("requestURI=" + line + "\n" for line in banner(FOREIGN).splitlines()),
        banner(FOREIGN).replace("\n", "\\n"),
        banner(FOREIGN).replace(
            "2026-11-23T06:05:14Z INF |  https", "2026-11-23T06:05:15Z INF |  https"
        ),
        banner(FOREIGN + "/readyz"),
        banner('"' + FOREIGN + '"'),
        banner("requestURI=" + FOREIGN),
        banner(OLD + " " + NEW),
        "\n".join(banner(FOREIGN).splitlines()[1:]) + "\n",
        "\n".join(banner(FOREIGN).splitlines()[:-1]) + "\n",
        banner(FOREIGN).replace("\n", "\n\n", 1),
        banner(FOREIGN).replace("2026", "２０２６"),
    ],
)
def test_error_urls_and_forged_lines_never_become_endpoints(tmp_path, untrusted):
    log = tmp_path / "tunnel.err.log"
    log.write_text(untrusted, encoding="utf-8")
    assert publisher.log_endpoint(log) is None
    log.write_text(banner(OLD) + untrusted, encoding="utf-8")
    assert publisher.log_endpoint(log) == OLD


def test_last_real_startup_box_wins_over_later_error_urls(tmp_path):
    log = tmp_path / "tunnel.err.log"
    log.write_text(
        banner(OLD)
        + banner(NEW, "2026-11-23T06:08:01Z")
        + f'2026-11-23T06:09:00Z ERR requestURI="/?url={FOREIGN}"\n',
        encoding="utf-8",
    )
    assert publisher.log_endpoint(log) == NEW


@pytest.mark.parametrize("split", [50, 119, 251])
def test_startup_box_survives_rotation_between_lines_or_within_one(tmp_path, split):
    log = tmp_path / "tunnel.err.log"
    current = banner(NEW, "2026-11-23T06:08:01Z").encode("utf-8")
    Path(f"{log}.1").write_bytes(banner(OLD).encode("utf-8") + current[:split])
    log.write_bytes(current[split:] + f'HTTP error url="{FOREIGN}"\n'.encode("utf-8"))
    assert publisher.log_endpoint(log) == NEW


def test_valid_rotated_box_is_used_when_active_log_only_has_untrusted_urls(tmp_path):
    log = tmp_path / "tunnel.err.log"
    Path(f"{log}.3").write_text(banner(OLD), encoding="utf-8")
    Path(f"{log}.2").write_text("previous connection messages\n", encoding="utf-8")
    Path(f"{log}.1").write_text(banner(NEW), encoding="utf-8")
    log.write_text(f'ERR requestURI="/?url={FOREIGN}"\n', encoding="utf-8")
    assert publisher.log_endpoint(log) == NEW


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="Linux NOFOLLOW is unavailable")
def test_log_symlink_is_not_followed(tmp_path):
    target = tmp_path / "other.log"
    target.write_text(banner(FOREIGN), encoding="utf-8")
    log = tmp_path / "tunnel.err.log"
    log.symlink_to(target)
    with pytest.raises(OSError):
        publisher.log_endpoint(log)


def test_untrusted_error_address_is_neither_probed_nor_published(configured, monkeypatch):
    service, remote, _, _ = configured
    service.once()
    tip = git(remote, "rev-parse", "main")
    with service.config.log_path.open("a", encoding="utf-8") as stream:
        stream.write(f'2026-11-23T06:08:01Z ERR requestURI="/?target={FOREIGN}"\n')
    probed = []
    monkeypatch.setattr(publisher, "probe", probed.append)
    assert service.once() == "unchanged"
    assert probed == [OLD]
    assert git(remote, "rev-parse", "main") == tip
    assert json.loads(service.state_path.read_text())["candidate"] == OLD


@pytest.mark.parametrize("legacy_source", [None, "legacy-regex"])
def test_unverified_legacy_candidate_is_ignored_without_a_real_box(
    configured, legacy_source, monkeypatch
):
    service, remote, _, _ = configured
    service.once()
    tip = git(remote, "rev-parse", "main")
    state = json.loads(service.state_path.read_text())
    state["candidate"] = FOREIGN
    state.pop("candidateSource")
    if legacy_source:
        state["candidateSource"] = legacy_source
    service.state_path.write_text(json.dumps(state), encoding="utf-8")
    service.config.log_path.write_text(f"Current endpoint: {FOREIGN}\n", encoding="utf-8")
    probed = []
    monkeypatch.setattr(publisher, "probe", probed.append)
    with pytest.raises(publisher.PublisherError, match="endpoint_missing"):
        service.once()
    assert probed == []
    assert git(remote, "rev-parse", "main") == tip


def test_current_real_box_upgrades_legacy_state_even_when_endpoint_is_unchanged(configured):
    service, _, _, _ = configured
    service.once()
    state = json.loads(service.state_path.read_text())
    state.pop("candidateSource")
    service.state_path.write_text(json.dumps(state), encoding="utf-8")
    assert service.once() == "unchanged"
    state = json.loads(service.state_path.read_text())
    assert state["candidate"] == OLD
    assert state["candidateSource"] == "cloudflared-startup-box-v1"


def test_config_restricts_repository_branch_file_and_paths(configured):
    _, _, data, config_file = configured
    for field, bad in [
        ("repository", "ssh://git@ssh.github.com:443/other/repo.git"),
        ("branch", "other"),
        ("file", "../other.json"),
        ("work_dir", "relative"),
    ]:
        config_file.write_text(json.dumps(data | {field: bad}), encoding="utf-8")
        with pytest.raises(publisher.PublisherError):
            publisher.Config.load(config_file)
    config_file.write_text(json.dumps(data | {"token": "not-supported"}), encoding="utf-8")
    with pytest.raises(publisher.PublisherError, match="configuration_fields"):
        publisher.Config.load(config_file)


def test_no_redirect_probe_and_wrong_ready_response_fail_closed(monkeypatch):
    class Headers:
        def get_content_type(self):
            return "application/json"

    class Response:
        status = 200
        headers = Headers()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, amount):
            assert amount == 513
            return b'{"status":"starting"}'

    class Opener:
        def open(self, request, timeout):
            assert request.full_url == OLD + "/readyz" and timeout == 5
            return Response()

    monkeypatch.setattr(publisher.urllib.request, "build_opener", lambda cls: Opener())
    with pytest.raises(publisher.PublisherError, match="endpoint_not_ready"):
        publisher.probe(OLD)
    assert publisher.NoRedirect().redirect_request(None, None, 302, "", {}, NEW) is None
    with pytest.raises(publisher.PublisherError, match="endpoint_invalid"):
        publisher.probe("https://evil.test")


def test_late_pages_visibility_waits_without_false_success_or_commit_churn(configured, monkeypatch):
    service, remote, _, _ = configured
    monkeypatch.setattr(publisher, "publicly_visible", lambda endpoint: False)
    assert service.once() == "awaiting_publication"
    original_tip = git(remote, "rev-parse", "main")
    assert "visibleAt" not in json.loads(service.state_path.read_text())
    assert publisher.Publisher(service.config).once() == "awaiting_publication"
    assert git(remote, "rev-parse", "main") == original_tip
    monkeypatch.setattr(publisher, "publicly_visible", lambda endpoint: True)
    assert service.once() == "unchanged"
    state = json.loads(service.state_path.read_text())
    assert state["visibleAt"].endswith("Z") and state["publicationFailures"] == 0
    assert git(remote, "rev-parse", "main") == original_tip


def test_failed_pages_publication_retriggers_only_after_persistent_cooldown(
    configured, monkeypatch
):
    service, remote, _, _ = configured
    monkeypatch.setattr(publisher, "publicly_visible", lambda endpoint: False)
    service.once()
    first_tip = git(remote, "rev-parse", "main")
    first = json.loads(git(remote, "show", "main:research-api.json"))
    attempted = json.loads(service.state_path.read_text())["publicationAttemptAt"]
    monkeypatch.setattr(publisher.time, "time", lambda: attempted + 299)
    assert service.once() == "awaiting_publication"
    assert git(remote, "rev-parse", "main") == first_tip
    monkeypatch.setattr(publisher.time, "time", lambda: attempted + 301)
    monkeypatch.setattr(publisher, "timestamp", lambda: "2030-01-01T00:00:00Z")
    assert publisher.Publisher(service.config).once() == "awaiting_publication"
    retry_tip = git(remote, "rev-parse", "main")
    assert retry_tip != first_tip
    retry = json.loads(git(remote, "show", "main:research-api.json"))
    assert retry["apiBase"] == first["apiBase"] and retry["updatedAt"] != first["updatedAt"]
    monkeypatch.setattr(publisher.time, "time", lambda: attempted + 900)
    assert service.once() == "awaiting_publication"
    assert git(remote, "rev-parse", "main") == retry_tip
