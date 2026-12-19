"""Launch ONLY the independent, budget-enabled Agent API from private config."""

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sage_vllm_daily.topics.agent_auth import AgentKeyRegistry  # noqa: E402
from sage_vllm_daily.topics.agent_wallet import BUDGET_KEYS, WalletSettings  # noqa: E402
from sage_vllm_daily.topics.agent_webhook import WEBHOOK_ENV, WebhookRegistry  # noqa: E402

CONFIG_KEYS = BUDGET_KEYS | {
    WEBHOOK_ENV,
    "AGENT_RESEARCH_API_KEYS",
    "AGENT_RESEARCH_DATA_DIR",
    "AGENT_RESEARCH_MAX_SECONDS",
    "AGENT_RESEARCH_MODEL_ATTEMPTS_PER_JOB",
    "AGENT_RESEARCH_SOURCE_COMMIT",
    "AGENT_RESEARCH_MAX_QUEUED",
    "AGENT_RESEARCH_MAX_ACTIVE_PER_KEY",
    "AGENT_RESEARCH_MAX_PER_HOUR_PER_KEY",
    "AGENT_RESEARCH_MAX_PER_DAY_PER_KEY",
    "AGENT_RESEARCH_MAX_GLOBAL_PER_DAY",
    "OPENCODE_GO_API_KEY",
    "GITHUB_TOKEN",
}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def load_environment(path):
    """No inherited service/model credentials, proxy, startup hook or route override."""
    actual = path.lstat()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "r", encoding="utf-8") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(actual.st_mode) or not stat.S_ISREG(opened.st_mode):
            raise ValueError
        if (actual.st_dev, actual.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError
        if os.name == "posix" and (
            stat.S_IMODE(opened.st_mode) != 0o600 or opened.st_uid != os.getuid()
        ):
            raise ValueError
        raw = stream.read(65537)
        if len(raw.encode("utf-8")) > 65536:
            raise ValueError
    config = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(config, dict) or set(config) - CONFIG_KEYS:
        raise ValueError
    if any(not isinstance(v, str) or "\x00" in v for v in config.values()):
        raise ValueError
    root = Path(config.get("AGENT_RESEARCH_DATA_DIR", ""))
    if not root.is_absolute() or "workbench" in str(root.resolve()).lower():
        raise ValueError
    if not re.fullmatch(r"[0-9a-f]{40}", config.get("AGENT_RESEARCH_SOURCE_COMMIT", "")):
        raise ValueError
    if not config.get("OPENCODE_GO_API_KEY", "").strip():
        raise ValueError
    if not AgentKeyRegistry.from_env(config).configured:
        raise ValueError
    WebhookRegistry.from_env(config)  # Syntax/ownership only; no DNS or network.
    settings = WalletSettings.from_env(config)
    for model in ("deepseek-v4.1-flash", "kimi-k3.1-pro"):
        settings.cost("opencode-go", model, 1, 1)
    for key in CONFIG_KEYS:
        if (key.endswith(("_SECONDS", "_JOB")) or "_MAX_" in key) and key in config:
            if not re.fullmatch(r"[1-9][0-9]{0,8}", config[key]):
                raise ValueError
    if not 5 <= int(config.get("AGENT_RESEARCH_MODEL_ATTEMPTS_PER_JOB", "64")) <= 64:
        raise ValueError
    if int(config.get("AGENT_RESEARCH_MAX_SECONDS", "600")) > 720:
        raise ValueError
    environment = {
        k: v
        for k, v in os.environ.items()
        if k
        in {
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "LANG",
            "LC_ALL",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
        }
    }
    environment.update(config)
    environment.update(
        AGENT_RESEARCH_BUDGET_ENABLED="1",
        AGENT_RESEARCH_START_WORKER="1",
        SAGE_DAILY_BACKEND="opencode-go",
        PYTHONPATH=str(ROOT / "src"),
        PYTHONNOUSERSITE="1",
        PYTHONUNBUFFERED="1",
    )
    return environment


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8776)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("invalid Agent service configuration")
    try:
        environment = load_environment(args.config)
    except Exception:
        parser.error("invalid Agent service configuration")
    os.umask(0o077)
    if sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.execve(
        sys.executable,
        [
            sys.executable,
            "-m",
            "uvicorn",
            "sage_vllm_daily.topics.agent_app:create_app_from_env",
            "--factory",
            "--host",
            "127.0.0.1",
            "--port",
            str(args.port),
            "--workers",
            "1",
            "--no-proxy-headers",
            "--no-access-log",
            "--limit-concurrency",
            "64",
            "--timeout-keep-alive",
            "5",
            "--timeout-graceful-shutdown",
            "730",
        ],
        environment,
    )


if __name__ == "__main__":
    main()
