"""Verify bounded discovery and real Git publication without network or credentials."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from dataclasses import replace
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
            assert (
                request.full_url == OLD + "/readyz" and timeout == publisher.PROBE_TIMEOUT_SECONDS
            )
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
    assert publisher.PAGES_RETRY_SECONDS == 660
    assert publisher.PAGES_RETRY_SECONDS > 600
    monkeypatch.setattr(publisher.time, "time", lambda: attempted + 659)
    assert service.once() == "awaiting_publication"
    assert git(remote, "rev-parse", "main") == first_tip
    monkeypatch.setattr(publisher.time, "time", lambda: attempted + 660)
    monkeypatch.setattr(publisher, "timestamp", lambda: "2030-01-01T00:00:00Z")
    assert publisher.Publisher(service.config).once() == "awaiting_publication"
    retry_tip = git(remote, "rev-parse", "main")
    assert retry_tip != first_tip
    retry = json.loads(git(remote, "show", "main:research-api.json"))
    assert retry["apiBase"] == first["apiBase"] and retry["updatedAt"] != first["updatedAt"]
    monkeypatch.setattr(publisher.time, "time", lambda: attempted + 1319)
    assert service.once() == "awaiting_publication"
    assert git(remote, "rev-parse", "main") == retry_tip
    monkeypatch.setattr(publisher.time, "time", lambda: attempted + 1320)
    monkeypatch.setattr(publisher, "timestamp", lambda: "2030-01-01T00:01:00Z")
    assert service.once() == "awaiting_publication"
    assert git(remote, "rev-parse", "main") != retry_tip


class JsonResponse:
    status = 200

    def __init__(self, value):
        self.body = json.dumps(value).encode("utf-8")
        self.headers = self

    def get_content_type(self):
        return "application/json"

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read(self, limit):
        return self.body[:limit]


def mock_http(monkeypatch, outcomes, *, timeout, url=None):
    calls = []
    responses = iter(outcomes)

    class Opener:
        def open(self, request, **kwargs):
            assert kwargs == {"timeout": timeout}
            if url is not None:
                assert request.full_url == url
            calls.append(request.full_url)
            outcome = next(responses)
            if isinstance(outcome, Exception):
                raise outcome
            return JsonResponse(outcome)

    def build(handler):
        assert handler is publisher.NoRedirect
        return Opener()

    monkeypatch.setattr(publisher.urllib.request, "build_opener", build)
    return calls


@pytest.mark.parametrize("attempt", [2, 3])
@pytest.mark.parametrize(
    "error",
    [
        OSError("offline"),
        TimeoutError(),
        ValueError(),
        AttributeError(),
        publisher.urllib.error.URLError("offline"),
        publisher.urllib.error.HTTPError(OLD, 503, "unavailable", {}, None),
    ],
)
def test_probe_retries_transient_failures(monkeypatch, attempt, error):
    calls = mock_http(
        monkeypatch,
        [error] * (attempt - 1) + [{"status": "ready"}],
        timeout=12,
        url=OLD + "/readyz",
    )
    sleeps = []
    publisher.probe(OLD, sleep=sleeps.append)
    assert len(calls) == attempt and sleeps == [2] * (attempt - 1)


def test_probe_stops_after_three_failures(monkeypatch):
    calls = mock_http(monkeypatch, [OSError("offline")] * 3, timeout=12)
    sleeps = []
    with pytest.raises(publisher.PublisherError, match="^endpoint_probe_failed$"):
        publisher.probe(OLD, sleep=sleeps.append)
    assert len(calls) == 3 and sleeps == [2, 2]


@pytest.mark.parametrize("body", [{"status": "starting"}, {}, [], None])
def test_non_ready_payload_never_retries(monkeypatch, body):
    calls = mock_http(monkeypatch, [body], timeout=12)
    sleeps = []
    with pytest.raises(publisher.PublisherError, match="^endpoint_not_ready$"):
        publisher.probe(OLD, sleep=sleeps.append)
    assert len(calls) == 1 and sleeps == []


@pytest.mark.parametrize(
    "endpoint,allowed",
    [
        ("http://old-tunnel.trycloudflare.com", None),
        ("https://untrusted.example.org", None),
        (OLD, "https://research.example.org"),
        ("https://other.example.org", "https://research.example.org"),
    ],
)
def test_invalid_endpoint_never_opens_connection(monkeypatch, endpoint, allowed):
    monkeypatch.setattr(
        publisher.urllib.request, "build_opener", lambda *args: pytest.fail("network")
    )
    with pytest.raises(publisher.PublisherError, match="^endpoint_invalid$"):
        publisher.probe(endpoint, allowed_endpoint=allowed, sleep=lambda _: pytest.fail("sleep"))


def test_named_probe_checks_exact_ready_url(monkeypatch):
    endpoint = "https://research.example.org"
    calls = mock_http(monkeypatch, [{"status": "ready"}], timeout=12, url=endpoint + "/readyz")
    publisher.probe(endpoint, allowed_endpoint=endpoint)
    assert len(calls) == 1


@pytest.mark.parametrize("attempt", [2, 3])
def test_visibility_retries_transient_errors(monkeypatch, attempt):
    calls = mock_http(
        monkeypatch,
        [publisher.urllib.error.URLError("offline")] * (attempt - 1)
        + [{"version": 1, "apiBase": OLD}],
        timeout=12,
    )
    sleeps = []
    assert publisher.publicly_visible(OLD, sleep=sleeps.append)
    assert len(calls) == attempt and sleeps == [2] * (attempt - 1)


def test_visibility_stale_cache_returns_immediately(monkeypatch):
    calls = mock_http(monkeypatch, [{"version": 1, "apiBase": OLD}], timeout=12)
    sleeps = []
    assert publisher.publicly_visible(NEW, sleep=sleeps.append) is False
    assert len(calls) == 1 and sleeps == []


def test_visibility_exhaustion_is_bounded(monkeypatch):
    calls = mock_http(monkeypatch, [TimeoutError()] * 3, timeout=12)
    sleeps = []
    assert publisher.publicly_visible(OLD, sleep=sleeps.append) is False
    assert len(calls) == 3 and sleeps == [2, 2]


def named_config(directory, *, publish=True):
    path = directory / "tunnel.json"
    token = directory / "tunnel.token"
    token.write_text("synthetic-tunnel-secret", encoding="ascii")
    token.chmod(0o600)
    path.write_text(
        json.dumps(
            {
                "mode": "named",
                "public_url": "https://research.example.org",
                "token_file": str(token),
                "publish_endpoint": publish,
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o644)
    return path


@pytest.mark.parametrize("migrate", [False, True])
def test_named_publishes_fixed_domain_and_migrates_quick_tip(configured, monkeypatch, migrate):
    quick, remote, _, config_file = configured
    if migrate:
        quick.once()
        previous = git(remote, "rev-parse", "main")
    path = named_config(config_file.parent)
    service = publisher.Publisher(replace(quick.config, tunnel_config=path))
    endpoint = "https://research.example.org"
    probes = []
    monkeypatch.setattr(publisher, "log_endpoint", lambda _: pytest.fail("named read Quick log"))
    monkeypatch.setattr(
        publisher, "probe", lambda candidate, **kwargs: probes.append((candidate, kwargs))
    )
    assert service.once() == "published"
    assert probes == [(endpoint, {"allowed_endpoint": endpoint})]
    assert json.loads(git(remote, "show", "main:research-api.json"))["apiBase"] == endpoint
    if migrate:
        assert git(remote, "rev-parse", "main^") == previous
    assert service.once() == "unchanged"
    state = json.loads(service.state_path.read_text())
    assert state["candidateSource"] == "named-tunnel-config-v1"


@pytest.mark.parametrize("endpoint", ["https://foreign.example.org", "http://research.example.org"])
def test_named_rejects_untrusted_remote_url(configured, monkeypatch, endpoint):
    quick, _, _, config_file = configured
    path = named_config(config_file.parent)
    service = publisher.Publisher(quick.config, tunnel_config=path)
    answers = iter(
        [
            (0, "100644 blob abc research-api.json"),
            (0, "100"),
            (
                0,
                json.dumps(
                    {"version": 1, "apiBase": endpoint, "updatedAt": "2030-01-01T00:00:00Z"}
                ),
            ),
        ]
    )
    monkeypatch.setattr(service, "git", lambda *args: next(answers))
    with pytest.raises(publisher.PublisherError, match="remote_configuration_invalid"):
        service.current_endpoint("tip")


@pytest.mark.parametrize("source", ["cli", "runtime"])
def test_disabled_publisher_needs_no_ssh_files_or_git(configured, monkeypatch, capsys, source):
    service, _, data, config_file = configured
    path = named_config(config_file.parent, publish=False)
    service.config.ssh_key.unlink()
    service.config.known_hosts.unlink()
    monkeypatch.setattr(
        publisher.Publisher, "git", lambda *args, **kwargs: pytest.fail("Git touched")
    )
    monkeypatch.setattr(publisher, "writer_lock", lambda *args: pytest.fail("lock touched"))
    monkeypatch.setattr(publisher, "probe", lambda *args, **kwargs: pytest.fail("probe touched"))
    if source == "runtime":
        config_file.write_text(json.dumps(data | {"tunnel_config": str(path)}), encoding="utf-8")
        arguments = ["--config", str(config_file), "--once"]
    else:
        config_file.unlink()
        arguments = ["--config", str(config_file), "--tunnel-config", str(path), "--once"]
    assert publisher.main(arguments) == 0
    assert capsys.readouterr().out == "endpoint-publisher status=disabled\n"
    assert not service.state_path.exists()


def test_config_accepts_only_optional_tunnel_key_and_missing_file_is_quick(configured):
    service, _, data, config_file = configured
    missing = config_file.parent / "missing-tunnel.json"
    config_file.write_text(json.dumps(data | {"tunnel_config": str(missing)}), encoding="utf-8")
    config = publisher.Config.load(config_file)
    assert config.tunnel_config == missing
    assert publisher.Publisher(config).once() == "published"
    assert (
        json.loads(service.state_path.read_text())["candidateSource"] == publisher._CANDIDATE_SOURCE
    )


def test_invalid_tunnel_never_falls_back_to_quick(configured, monkeypatch, capsys):
    _, _, _, config_file = configured
    path = config_file.parent / "tunnel.json"
    path.write_text('{"mode":"named","token":"secret-sentinel"}', encoding="utf-8")
    path.chmod(0o644)
    monkeypatch.setattr(publisher, "log_endpoint", lambda *args: pytest.fail("fallback"))
    assert (
        publisher.main(["--config", str(config_file), "--tunnel-config", str(path), "--once"]) == 1
    )
    output = capsys.readouterr()
    assert "tunnel_configuration_invalid" in output.err
    assert "secret-sentinel" not in output.out + output.err


def test_cycle_deadline_and_legacy_pages_cooldown_are_upgraded(configured, monkeypatch):
    service, remote, _, _ = configured
    monkeypatch.setattr(publisher, "publicly_visible", lambda endpoint: False)
    monkeypatch.setattr(publisher.time, "monotonic", lambda: 100)
    service.once()
    assert service.deadline == 220
    tip = git(remote, "rev-parse", "main")
    state = json.loads(service.state_path.read_text())
    attempted = state["publicationAttemptAt"]
    state["publicationRetryAt"] = attempted + 300
    service.state_path.write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(publisher.time, "time", lambda: attempted + 600)
    assert service.once() == "awaiting_publication"
    assert git(remote, "rev-parse", "main") == tip
    assert json.loads(service.state_path.read_text())["publicationRetryAt"] == attempted + 660


@pytest.mark.parametrize("previous", [None, OLD, "https://research.example.org"])
def test_named_cycle_uses_only_fixed_candidate_and_trusted_remote(tmp_path, monkeypatch, previous):
    path = named_config(tmp_path)
    service = publisher.Publisher(
        publisher.Config(
            publisher.REPOSITORY,
            "main",
            "research-api.json",
            tmp_path / "repository",
            tmp_path / "unused-key",
            tmp_path / "unused-hosts",
            tmp_path / "unused-log",
            path,
        )
    )
    endpoint = "https://research.example.org"
    tip = "existing-tip" if previous else None
    monkeypatch.setattr(service, "prepare_repository", lambda: tip)
    monkeypatch.setattr(publisher, "log_endpoint", lambda _: pytest.fail("named read Quick log"))
    probed = []
    monkeypatch.setattr(publisher, "probe", lambda value, **kw: probed.append((value, kw)))
    monkeypatch.setattr(publisher, "publicly_visible", lambda value: value == endpoint)
    monkeypatch.setattr(publisher.time, "monotonic", lambda: 100)
    published = []

    def publish(value, parent):
        published.append((value, parent))
        return "new-tip"

    def git(*arguments):
        if arguments[0] == "ls-tree":
            return 0, "100644 blob abc research-api.json"
        if arguments[0] == "cat-file":
            return 0, "100"
        if arguments[:2] == ("show", "-s"):
            return 0, "10000"
        assert arguments == ("show", "existing-tip:research-api.json")
        return 0, json.dumps(
            {"version": 1, "apiBase": previous, "updatedAt": "2030-01-01T00:00:00Z"}
        )

    monkeypatch.setattr(service, "git", git)
    monkeypatch.setattr(service, "publish", publish)
    assert service.once() == ("unchanged" if previous == endpoint else "published")
    assert published == ([] if previous == endpoint else [(endpoint, tip)])
    assert probed == [(endpoint, {"allowed_endpoint": endpoint})]
    assert service.deadline == 220
    state = json.loads(service.state_path.read_text())
    assert state["candidate"] == endpoint and state["candidateSource"] == "named-tunnel-config-v1"


def test_pages_retry_state_uses_660_seconds_for_every_attempt(tmp_path, monkeypatch):
    path = named_config(tmp_path)
    service = publisher.Publisher(
        publisher.Config(
            publisher.REPOSITORY,
            "main",
            "research-api.json",
            tmp_path / "repository",
            tmp_path / "unused-key",
            tmp_path / "unused-hosts",
            tmp_path / "unused-log",
            path,
        )
    )
    tip = ["original-tip"]
    now = [10000]
    attempts = []
    monkeypatch.setattr(service, "prepare_repository", lambda: tip[0])
    monkeypatch.setattr(service, "current_endpoint", lambda _: service.allowed_endpoint)
    monkeypatch.setattr(service, "git", lambda *args: (0, "10000"))
    monkeypatch.setattr(publisher, "probe", lambda *args, **kwargs: None)
    monkeypatch.setattr(publisher, "publicly_visible", lambda _: False)
    monkeypatch.setattr(publisher.time, "time", lambda: now[0])

    def publish(endpoint, parent):
        assert endpoint == service.allowed_endpoint and parent == tip[0]
        attempts.append(now[0])
        tip[0] = f"retry-{len(attempts)}"
        return tip[0]

    monkeypatch.setattr(service, "publish", publish)
    for instant, count in ((10000, 0), (10659, 0), (10660, 1), (11319, 1), (11320, 2)):
        now[0] = instant
        assert service.once() == "awaiting_publication"
        assert len(attempts) == count
        state = json.loads(service.state_path.read_text())
        assert state["publicationRetryAt"] - state["publicationAttemptAt"] == 660
