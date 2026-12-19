"""Real SQLite transactions and child deaths; all prices/identities are synthetic."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace

import pytest

from sage_vllm_daily.topics.agent_wallet import (
    BUDGET_KEYS,
    AgentWallet,
    WalletError,
    WalletSettings,
    budget_enabled,
)


def minimal_system_environment(environ=None):
    """Keep Windows loader/socket essentials, without proxies or Python hooks."""
    source = os.environ if environ is None else environ
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE"}
    return {key: value for key, value in source.items() if key.upper() in allowed}


def file_platform_os(platform, *, mode=None, foreign_owner=False):
    """A module-local OS facade; never change global os.name/pathlib flavour."""
    real_fstat = os.fstat

    def fstat(descriptor):
        info = real_fstat(descriptor)
        return SimpleNamespace(
            st_dev=info.st_dev,
            st_ino=info.st_ino,
            st_mode=info.st_mode if mode is None else mode,
            st_uid=info.st_uid + int(foreign_owner),
        )

    def getuid():
        assert platform == "posix", "Windows must not call os.getuid"
        return os.getuid() if hasattr(os, "getuid") else 0

    return SimpleNamespace(**{**vars(os), "name": platform, "fstat": fstat, "getuid": getuid})


def test_minimal_child_environment_keeps_system_only_and_omits_missing_values():
    system = {
        "PATH": "offline-bin",
        "SystemRoot": "offline-windows",
        "WINDIR": "offline-windows",
        "COMSPEC": "offline-shell",
        "SYSTEMDRIVE": "offline-drive",
    }
    unwanted = {
        key: "offline-unwanted"
        for key in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
            "PYTHONPATH",
            "PYTHONHOME",
            "PYTHONSTARTUP",
            "__PYVENV_LAUNCHER__",
            "UNRELATED_API_KEY",
            "SAGE_RESEARCH_API_TOKEN",
        )
    }
    assert minimal_system_environment({**system, **unwanted}) == system
    assert minimal_system_environment({}) == {}


def wallet_env(tmp_path, *, job="10", daily="20", tokens="20000000"):
    return {
        "AGENT_RESEARCH_BUDGET_ENABLED": "1",
        "AGENT_RESEARCH_DATA_DIR": str(tmp_path / "machine"),
        "AGENT_RESEARCH_JOB_BUDGET_USD": job,
        "AGENT_RESEARCH_DAILY_BUDGET_USD": daily,
        "AGENT_RESEARCH_JOB_TOKEN_LIMIT": tokens,
        "AGENT_RESEARCH_PRICING_VERSION": "offline-fixture-v1",
        "AGENT_RESEARCH_PRICING_JSON": json.dumps(
            {
                "opencode-go/deepseek-v4.1-flash": {
                    "input": "1",
                    "output": "2",
                    "context_window_tokens": 128000,
                },
                "opencode-go/kimi-k3.1-pro": {
                    "input": "1",
                    "output": "2",
                    "context_window_tokens": 262144,
                },
                "offline/other-model": {
                    "input": "2",
                    "output": "3",
                    "context_window_tokens": 128000,
                },
            }
        ),
        "OPENCODE_GO_API_KEY": "offline-model-key",
    }


@pytest.mark.parametrize("missing", sorted(BUDGET_KEYS))
def test_each_required_setting_is_fail_closed(tmp_path, missing):
    env = wallet_env(tmp_path)
    del env[missing]
    with pytest.raises(ValueError, match="Invalid Agent budget configuration"):
        WalletSettings.from_env(env)


@pytest.mark.parametrize(
    "field,value",
    [
        ("JOB_BUDGET_USD", "0"),
        ("JOB_BUDGET_USD", "NaN"),
        ("JOB_BUDGET_USD", "-1"),
        ("DAILY_BUDGET_USD", "Infinity"),
        ("DAILY_BUDGET_USD", "1e999999"),
        ("JOB_TOKEN_LIMIT", "1.2"),
        ("JOB_TOKEN_LIMIT", "0"),
        ("PRICING_JSON", '{"x":{"input":0.1,"output":"1"}}'),
        ("PRICING_JSON", '{"x":{"input":"1","output":"1"},"x":{}}'),
        ("PRICING_VERSION", ""),
    ],
)
def test_invalid_configuration_does_not_echo_input(tmp_path, field, value):
    env = wallet_env(tmp_path)
    env["AGENT_RESEARCH_" + field] = value
    with pytest.raises(ValueError) as error:
        WalletSettings.from_env(env)
    assert str(error.value) == "Invalid Agent budget configuration"


@pytest.mark.parametrize(
    "field,value",
    [
        ("input", "0"),
        ("output", 0.1),
        ("context_window_tokens", 0),
        ("context_window_tokens", True),
    ],
)
def test_paid_route_requires_positive_decimal_prices_and_explicit_window(tmp_path, field, value):
    env = wallet_env(tmp_path)
    prices = json.loads(env["AGENT_RESEARCH_PRICING_JSON"])
    prices["opencode-go/deepseek-v4.1-flash"][field] = value
    env["AGENT_RESEARCH_PRICING_JSON"] = json.dumps(prices)
    with pytest.raises(ValueError):
        WalletSettings.from_env(env)


@pytest.mark.parametrize(
    "limits",
    [
        {"job": "2", "daily": "20", "tokens": "20000000"},
        {"job": "20", "daily": "2", "tokens": "20000000"},
        {"job": "20", "daily": "20", "tokens": "2000000"},
    ],
)
def test_concurrent_reservations_cannot_cross_any_cap(tmp_path, limits):
    env = wallet_env(tmp_path, **limits)
    wallet = AgentWallet(env["AGENT_RESEARCH_DATA_DIR"], WalletSettings.from_env(env))

    def reserve(_):
        try:
            return wallet.reserve("team", "job", "opencode-go", "deepseek-v4.1-flash", 1000000, 0)
        except WalletError:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        attempts = list(pool.map(reserve, range(16)))
    assert len([value for value in attempts if value]) == 2
    assert sum(row["cost"] for row in wallet.attempts("team", "job")) == 2_000_000_000


def test_midnight_resets_settled_spend_but_carries_unknown_reservations(tmp_path):
    now = [1_700_000_000.0]
    env = wallet_env(tmp_path, daily="2")
    wallet = AgentWallet(
        env["AGENT_RESEARCH_DATA_DIR"], WalletSettings.from_env(env), clock=lambda: now[0]
    )
    first = wallet.reserve("team", "done", "opencode-go", "deepseek-v4.1-flash", 1000000, 0)
    wallet.mark_sent(first)
    wallet.settle(first, 1000000, 0)
    pending = wallet.reserve("team", "unknown", "opencode-go", "deepseek-v4.1-flash", 1000000, 0)
    wallet.mark_sent(pending)
    wallet.unknown(pending)
    now[0] += 86400
    wallet.reserve("other", "new-day", "opencode-go", "deepseek-v4.1-flash", 1000000, 0)
    with pytest.raises(WalletError):
        wallet.reserve("other", "over-day", "opencode-go", "deepseek-v4.1-flash", 1, 0)
    with pytest.raises(WalletError):
        wallet.reserve("team", "unknown", "opencode-go", "deepseek-v4.1-flash", 1, 0)


@pytest.mark.parametrize("death", ["exit", "timeout", "restart"])
def test_unfinished_child_reservation_survives_process_death(tmp_path, death):
    env = wallet_env(tmp_path, job="1", daily="1")
    code = (
        "import os,time; from sage_vllm_daily.topics.agent_wallet import AgentWallet,WalletSettings; "
        "w=AgentWallet(os.environ['AGENT_RESEARCH_DATA_DIR'],WalletSettings.from_env()); "
        "a=w.reserve('team','job','opencode-go','deepseek-v4.1-flash',1000000,0); "
        "w.mark_sent(a); print('reserved',flush=True); "
        + ("time.sleep(30)" if death == "timeout" else "os._exit(7)")
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        env={
            **minimal_system_environment(),
            **env,
            "PYTHONPATH": str(__import__("pathlib").Path(__file__).resolve().parents[1] / "src"),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert process.stdout.readline().strip() == "reserved"
        if death == "timeout":
            process.kill()
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        process.stdout.close()
    reopened = AgentWallet(env["AGENT_RESEARCH_DATA_DIR"], WalletSettings.from_env(env))
    assert reopened.attempts("team", "job")[0]["cost"] == 1_000_000_000
    with pytest.raises(WalletError):
        reopened.reserve("other", "fresh", "opencode-go", "deepseek-v4.1-flash", 1, 0)
    with pytest.raises(WalletError):
        reopened.release_unsent(reopened.attempts("team", "job")[0]["id"])


def test_provider_identity_and_integer_rounding_are_preserved(tmp_path):
    env = wallet_env(tmp_path)
    settings = WalletSettings.from_env(env)
    assert isinstance(settings.prices["offline/other-model"][0], Decimal)
    wallet = AgentWallet(env["AGENT_RESEARCH_DATA_DIR"], settings)
    a = wallet.reserve("team", "job", "offline", "other-model", 3, 4)
    wallet.mark_sent(a)
    wallet.settle(a, 1, 1, billed_usd="0.000006001")
    row = wallet.attempts("team", "job")[0]
    assert (row["provider"], row["model"], row["pricing_version"], row["cost"]) == (
        "offline",
        "other-model",
        "offline-fixture-v1",
        6001,
    )
    assert wallet.path.name == "agent_wallet.sqlite3"
    assert wallet.path.parent == tmp_path / "machine"


def test_only_explicit_unsent_can_refund_and_health_never_reinitializes(tmp_path):
    env = wallet_env(tmp_path)
    wallet = AgentWallet(env["AGENT_RESEARCH_DATA_DIR"], WalletSettings.from_env(env))
    a = wallet.reserve("team", "job", "offline", "other-model", 100, 100)
    wallet.release_unsent(a)
    assert wallet.attempts("team", "job")[0]["tokens"] == 0
    assert wallet.ready()
    wallet.path.unlink()
    assert not wallet.ready()
    assert not wallet.path.exists()


def test_no_configured_wallet_may_be_silently_disabled(tmp_path):
    assert budget_enabled({}) is False
    env = wallet_env(tmp_path)
    env["AGENT_RESEARCH_BUDGET_ENABLED"] = "0"
    with pytest.raises(ValueError):
        budget_enabled(env)


def test_never_adopt_a_workbench_or_foreign_wallet(tmp_path):
    env = wallet_env(tmp_path)
    settings = WalletSettings.from_env(env)
    with pytest.raises(ValueError):
        AgentWallet(tmp_path / "workbench" / "private", settings)
    root = tmp_path / "foreign"
    root.mkdir()
    path = root / "agent_wallet.sqlite3"
    path.write_bytes(b"foreign wallet")
    path.chmod(0o600)
    with pytest.raises(Exception):
        AgentWallet(root, settings)
    assert path.read_bytes() == b"foreign wallet"
