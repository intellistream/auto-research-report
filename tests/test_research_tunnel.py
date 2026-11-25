"""Fail-closed tunnel configuration, secret isolation and deployment contracts."""

import configparser
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/run_research_tunnel.py"
spec = importlib.util.spec_from_file_location("research_tunnel", SCRIPT)
tunnel = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = tunnel
spec.loader.exec_module(tunnel)
TOKEN = "synthetic-secret-never-log-this"
URL = "https://research.example.org"


@pytest.fixture
def files(tmp_path):
    directory = tmp_path / "config"
    directory.mkdir()
    token = directory / "tunnel.token"
    token.write_text(TOKEN + "\n", encoding="ascii")
    token.chmod(0o600)
    return directory / "tunnel.json", token


def write_config(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    path.chmod(0o644)


def named(path, token, **updates):
    write_config(path, {"mode": "named", "public_url": URL, "token_file": str(token)} | updates)


def test_missing_config_uses_exact_quick_argv(files):
    path, _ = files
    config = tunnel.load_config(path)
    assert config.mode == "quick" and config.publish_endpoint is True
    assert tunnel.build_argv(config) == [
        str(tunnel.DEFAULT_BINARY),
        "--no-autoupdate",
        "tunnel",
        "--protocol",
        "http2",
        "--edge-ip-version",
        "4",
        "--metrics",
        "127.0.0.1:20241",
        "--url",
        "http://127.0.0.1:8766",
    ]
    assert "--ha-connections" not in tunnel.build_argv(config)


def test_explicit_quick_and_null_named_fields(files):
    path, _ = files
    write_config(path, {"mode": "quick", "public_url": None, "token_file": None})
    assert tunnel.load_config(path) == tunnel.TunnelConfig()


@pytest.mark.parametrize(
    "updates",
    [
        {"publish_endpoint": False},
        {"publish_endpoint": 1},
        {"public_url": URL},
        {"token_file": "/any/token"},
        {"token": TOKEN},
        {"protocol": "quic"},
        {"ha_connections": 1},
        {"mode": "other"},
        {"mode": ["quick"]},
    ],
)
def test_invalid_quick_config(files, updates):
    path, _ = files
    write_config(path, {"mode": "quick"} | updates)
    with pytest.raises(tunnel.TunnelConfigError):
        tunnel.load_config(path)


def test_named_exact_argv_and_exec_never_include_token(files, monkeypatch):
    path, token = files
    named(path, token)
    config = tunnel.load_config(path, read_token=True)
    expected = [
        str(tunnel.DEFAULT_BINARY),
        "--no-autoupdate",
        "tunnel",
        "--protocol",
        "http2",
        "--edge-ip-version",
        "4",
        "--metrics",
        "127.0.0.1:20241",
        "--ha-connections",
        "4",
        "run",
        "--token-file",
        str(token),
    ]
    assert tunnel.build_argv(config) == expected
    calls = []
    monkeypatch.setattr(tunnel.os, "execv", lambda *args: calls.append(args))
    assert tunnel.main(["--config", str(path)]) == 0
    assert calls == [(str(tunnel.DEFAULT_BINARY), expected)]
    assert TOKEN not in repr(calls)


def test_validate_is_metadata_only_and_prints_safe_summary(files, monkeypatch, capsys):
    path, token = files
    named(path, token)
    original = tunnel._read_file

    def read(candidate, *args):
        assert candidate != token, "--validate must not open the token"
        return original(candidate, *args)

    monkeypatch.setattr(tunnel, "_read_file", read)
    monkeypatch.setattr(tunnel.os, "execv", lambda *args: pytest.fail("validate executed tunnel"))
    assert tunnel.main(["--config", str(path), "--validate"]) == 0
    output = capsys.readouterr()
    assert TOKEN not in output.out + output.err
    summary = json.loads(output.out)
    assert summary["mode"] == "named" and summary["token_file"] == str(token)
    assert summary["public_url"] == URL and summary["ha_connections"] == 4
    assert tunnel.main(["--config", str(path), "--print-mode"]) == 0
    assert capsys.readouterr().out == "named\n"


def test_isolated_cli_and_secret_free_error(files):
    path, token = files
    named(path, token)
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--config", str(path), "--validate"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0 and json.loads(result.stdout)["mode"] == "named"
    assert TOKEN not in result.stdout + result.stderr
    path.write_text('{"mode":' + TOKEN, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--config", str(path), "--validate"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0 and "research-tunnel error=" in result.stderr
    assert TOKEN not in result.stdout + result.stderr and "Traceback" not in result.stderr


@pytest.mark.parametrize(
    "raw", [b"", b"[]", b"{}", b"null", b"\xff", b"{" * 4097, b'{"mode":"named","mode":"quick"}']
)
def test_malformed_config_fails_closed(files, raw):
    path, _ = files
    path.write_bytes(raw)
    with pytest.raises(tunnel.TunnelConfigError):
        tunnel.load_config(path)


@pytest.mark.parametrize(
    "url",
    [
        "http://research.example.org",
        "https://127.0.0.1",
        "https://127.1",
        "https://10.0.0.1",
        "https://[::1]",
        "https://localhost",
        "https://api.localhost",
        "https://api.local",
        "https://api.internal",
        "https://api.arpa",
        "https://a.trycloudflare.com",
        "https://TRYCLOUDFLARE.com",
        "https://research.example.org/",
        "https://research.example.org/path",
        "https://research.example.org?query",
        "https://research.example.org#frag",
        "https://research.example.org:443",
        "https://user@research.example.org",
        "https://research..org",
        "https://-bad.example.org",
        "https://bad_.example.org",
        "https://research.example.org.",
        "https://research.example.org\n",
        None,
        123,
    ],
)
def test_invalid_public_urls(files, url):
    path, token = files
    named(path, token, public_url=url)
    with pytest.raises(tunnel.TunnelConfigError, match="public_url_invalid"):
        tunnel.load_config(path)


@pytest.mark.parametrize("count", [0, 9, True, "4", 4.0, None])
def test_invalid_ha_connections(files, count):
    path, token = files
    named(path, token, ha_connections=count)
    with pytest.raises(tunnel.TunnelConfigError, match="ha_connections_invalid"):
        tunnel.load_config(path)


@pytest.mark.parametrize("count", [1, 8])
def test_valid_ha_connections_and_static_frontend(files, count):
    path, token = files
    named(path, token, ha_connections=count, publish_endpoint=False)
    config = tunnel.load_config(path)
    assert config.ha_connections == count and config.publish_endpoint is False


@pytest.mark.parametrize(
    "content", [b"", b" \n\t", b"abc\x00def", b"abc def", b"\xff", b"x" * 8193]
)
def test_invalid_token_contents_cannot_execute(files, content, monkeypatch, capsys):
    path, token = files
    named(path, token)
    token.write_bytes(content)
    with pytest.raises(tunnel.TunnelConfigError):
        tunnel.load_config(path)
    monkeypatch.setattr(tunnel.os, "execv", lambda *args: pytest.fail("invalid token executed"))
    assert tunnel.main(["--config", str(path)]) == 1
    assert "research-tunnel error=" in capsys.readouterr().err


def test_missing_token_config_and_file(files):
    path, token = files
    write_config(path, {"mode": "named", "public_url": URL})
    with pytest.raises(tunnel.TunnelConfigError):
        tunnel.load_config(path)
    named(path, token)
    token.unlink()
    with pytest.raises(tunnel.TunnelConfigError):
        tunnel.load_config(path)


@pytest.mark.parametrize("kind", ["outside", "traversal", "relative", "directory"])
def test_token_must_stay_strictly_inside_config(files, kind):
    path, token = files
    candidate = {
        "outside": path.parent.parent / "outside.token",
        "traversal": path.parent / ".." / "config" / token.name,
        "relative": Path(token.name),
        "directory": path.parent,
    }[kind]
    named(path, candidate)
    with pytest.raises(tunnel.TunnelConfigError):
        tunnel.load_config(path)


@pytest.mark.skipif(os.name != "posix", reason="requires real POSIX permissions and symlinks")
@pytest.mark.parametrize("kind", ["config", "dangling_config", "token", "parent"])
def test_symlinks_fail_closed(files, kind):
    path, token = files
    named(path, token)
    if kind in {"config", "dangling_config", "token"}:
        target = token if kind == "token" else path
        other = target.with_suffix(".other")
        target.rename(other)
        target.symlink_to(other)
        if kind == "dangling_config":
            other.unlink()
    else:
        parent = path.parent / "linked"
        parent.symlink_to(path.parent, target_is_directory=True)
        named(path, parent / token.name)
    with pytest.raises(tunnel.TunnelConfigError):
        tunnel.load_config(path)


@pytest.mark.skipif(os.name != "posix", reason="requires real POSIX permissions")
def test_private_token_protected_config_and_expected_owner(files):
    path, token = files
    named(path, token)
    token.chmod(0o644)
    with pytest.raises(tunnel.TunnelConfigError, match="permissions"):
        tunnel.load_config(path)
    token.chmod(0o600)
    with pytest.raises(tunnel.TunnelConfigError, match="owner"):
        tunnel.load_config(path, expected_uid=os.geteuid() + 1)
    assert tunnel.load_config(path, expected_uid=os.geteuid()).mode == "named"
    token.chmod(0o200)
    with pytest.raises(tunnel.TunnelConfigError, match="readability"):
        tunnel.load_config(path, expected_uid=os.geteuid())
    token.chmod(0o600)
    path.chmod(0o666)
    with pytest.raises(tunnel.TunnelConfigError, match="permissions"):
        tunnel.load_config(path)


def test_supervisor_launch_and_shutdown_contract():
    config = configparser.ConfigParser()
    config.read(ROOT / "deploy/research/public-inner-supervisord.conf")
    command = config["program:research-public-tunnel"]["command"]
    assert (
        "/venv/bin/python -I /root/research-query-public/current/scripts/run_research_tunnel.py"
        in command
    )
    assert "--metrics 127.0.0.1:20241" in command
    publisher = config["program:research-public-endpoint-publisher"]
    assert "--tunnel-config /root/research-query-public/config/tunnel.json" in publisher["command"]
    assert publisher.getboolean("autostart") and publisher.getboolean("autorestart")
    for name, grace in (("api", 810), ("tunnel", 30), ("endpoint-publisher", 30)):
        section = config["program:research-public-" + name]
        assert section.getint("stopwaitsecs") == grace
        for flag in (
            "env -i",
            "setpriv",
            "--clear-groups",
            "--bounding-set=-all",
            "--inh-caps=-all",
            "--ambient-caps=-all",
            "--no-new-privs",
        ):
            assert flag in section["command"]


def test_bootstrap_acls_conditional_credentials_and_lf():
    script = (ROOT / "scripts/start_public_research_service.sh").read_text(encoding="utf-8")
    assert (
        'setfacl -m u:researchquerytunnel:--x /root "$service_root" "$service_root/bin" "$service_root/config"'
        in script
    )
    assert 'if [[ "$publish_endpoint" == true ]]; then\n    for publisher_file' in script
    assert 'if [[ "$publish_endpoint" == false ]]; then' in script
    assert 'publisher["autostart"] = "false"' in script
    assert 'publisher["autorestart"] = "false"' in script
    assert 'runuser -u researchquerytunnel -- test -x "$service_python"' in script
    assert (
        'runuser -u researchquerytunnel -- test -r "$service_root/current/scripts/run_research_tunnel.py"'
        in script
    )
    for name in (
        "start_public_research_service.sh",
        "run_research_tunnel.py",
        "publish_research_endpoint.py",
        "research_rootfs.py",
    ):
        assert b"\r" not in (ROOT / "scripts" / name).read_bytes()


def test_bootstrap_publisher_patch_preserves_other_supervisor_settings(tmp_path):
    script = (ROOT / "scripts/start_public_research_service.sh").read_text(encoding="utf-8")
    snippets = [part.split("\nPY\n", 1)[0] for part in script.split("<<'PY'\n")[1:]]
    for snippet in snippets:
        compile(snippet, "bootstrap-heredoc", "exec")
    assert len(snippets) == 2
    target = tmp_path / "inner-supervisord.conf"
    source = ROOT / "deploy/research/public-inner-supervisord.conf"
    target.write_bytes(source.read_bytes())
    subprocess.run([sys.executable, "-I", "-c", snippets[-1], str(target)], check=True, timeout=10)
    before, after = configparser.ConfigParser(), configparser.ConfigParser()
    before.read(source)
    after.read(target)
    section = "program:research-public-endpoint-publisher"
    assert not after.getboolean(section, "autostart")
    assert not after.getboolean(section, "autorestart")
    for name in ("autostart", "autorestart"):
        before[section][name] = "false"
    assert {name: dict(before[name]) for name in before} == {
        name: dict(after[name]) for name in after
    }
