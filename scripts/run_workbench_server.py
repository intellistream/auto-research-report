"""Start the private same-origin workbench with an explicit private configuration."""

import argparse
import json
import logging.config
import os
import stat
import sys
from pathlib import Path

CONFIG_KEYS = {
    "WORKBENCH_ORIGIN",
    "WORKBENCH_DATA_DIR",
    "WORKBENCH_WEB_DIR",
    "WORKBENCH_REVOCATION_DIR",
    "WORKBENCH_ALLOW_LOOPBACK_HTTP",
    "WORKBENCH_MAINTENANCE",
    "WORKBENCH_REPORT_DAYS",
    "WORKBENCH_STUDY_DAYS",
    "WORKBENCH_AUDIT_DAYS",
    "WORKBENCH_GLOBAL_ACTIVE_LIMIT",
    "WORKBENCH_MINIMUM_FREE_BYTES",
    "WORKBENCH_GITHUB_CLIENT_ID",
    "WORKBENCH_GITHUB_CLIENT_SECRET",
    "WORKBENCH_BOOTSTRAP_GITHUB_ID",
    "WORKBENCH_SESSION_ABSOLUTE_SECONDS",
    "WORKBENCH_SESSION_IDLE_SECONDS",
    "WORKBENCH_DEFAULT_DAILY_LIMIT",
    "WORKBENCH_DEFAULT_ACTIVE_LIMIT",
    "RESEARCH_MODEL_BACKEND",
    "OPENCODE_GO_API_KEY",
    "LONGCAT_API_KEY",
    "GITHUB_TOKEN",
    "TOPIC_PDF_FONT",
}


def load_configuration(path):
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError("configuration requires an explicit regular absolute path")
    if os.name == "posix" and stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ValueError("configuration file must be private (mode 0600)")
    config = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(config, dict)
        or set(config) - CONFIG_KEYS
        or any(not isinstance(v, str) or "\x00" in v or len(v) > 8192 for v in config.values())
    ):
        raise ValueError("unsupported configuration")
    if not config.get("WORKBENCH_WEB_DIR"):
        raise ValueError("an explicit reviewed workbench web artifact is required")
    backend = config.get("RESEARCH_MODEL_BACKEND", "opencode-go")
    key = {"opencode-go": "OPENCODE_GO_API_KEY", "longcat": "LONGCAT_API_KEY"}.get(backend)
    if not key or not config.get(key, "").strip():
        raise ValueError("explicit model backend and credential are required")
    return {**config, "RESEARCH_MODEL_BACKEND": backend}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument(
        "--check", action="store_true", help="Validate without opening a database or listening"
    )
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("port must be between 1024 and 65535")
    try:
        settings = load_configuration(args.config)
        environment = {
            key: value
            for key, value in os.environ.items()
            if key in {"PATH", "HOME", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR"}
        }
        environment.update(settings)
        environment["PYTHONUNBUFFERED"] = "1"
        os.environ.clear()
        os.environ.update(environment)
        source = Path(__file__).resolve().parents[1] / "src"
        sys.path.insert(0, str(source))
        from sage_vllm_daily.workbench.config import WorkbenchConfig, authentication_config
        from sage_vllm_daily.workbench.web import WorkbenchStaticFiles

        config = WorkbenchConfig.from_env()
        auth = authentication_config(config)
        WorkbenchStaticFiles(config.web_dir)
    except (ValueError, OSError, ImportError):
        parser.exit(
            2,
            "Startup refused: verify private configuration, fixed origin, OAuth, model and web artifact.\n",
        )
    if args.check:
        print("Configuration validated; database unchanged; no listener started.")
        return
    os.umask(0o077)
    if sys.platform == "linux":
        import ctypes
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        if ctypes.CDLL(None, use_errno=True).prctl(38, 1, 0, 0, 0) != 0:
            parser.exit(2, "Startup refused: process privilege restriction failed.\n")
    from sage_vllm_daily.workbench.logging import log_configuration

    logging.config.dictConfig(log_configuration())
    logging.captureWarnings(True)
    try:
        import uvicorn

        from sage_vllm_daily.workbench.app import create_app

        uvicorn.run(
            create_app(config=config, auth_config=auth),
            host="127.0.0.1",
            port=args.port,
            workers=1,
            proxy_headers=False,
            access_log=False,
            log_config=log_configuration(),
            limit_concurrency=64,
            timeout_keep_alive=5,
            timeout_graceful_shutdown=240,
        )
    except Exception:
        parser.exit(2, "Workbench stopped; inspect safe event metadata and readiness checks.\n")


if __name__ == "__main__":
    main()
