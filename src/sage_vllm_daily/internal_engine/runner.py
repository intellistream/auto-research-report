"""Loopback-only engine runner with explicit private, engine-only configuration."""

import argparse
import json
import logging.config
import os
import stat
from pathlib import Path

KEYS = {
    "ENGINE_DATA_DIR",
    "ENGINE_SERVER_TOKEN",
    "ENGINE_GENERATION_CONFIG",
    "ENGINE_MAX_ACTIVE",
    "ENGINE_MINIMUM_FREE_BYTES",
    "RESEARCH_MODEL_BACKEND",
    "OPENCODE_GO_API_KEY",
    "LONGCAT_API_KEY",
    "GITHUB_TOKEN",
    "TOPIC_PDF_FONT",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
}


def load_configuration(path):
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError("explicit private configuration required")
    if os.name == "posix" and stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ValueError("configuration must be mode 0600")
    value = json.loads(path.read_text())
    if (
        not isinstance(value, dict)
        or set(value) - KEYS
        or any(not isinstance(v, str) or len(v) > 8192 or "\x00" in v for v in value.values())
    ):
        raise ValueError("unsupported engine configuration")
    token = value.get("ENGINE_SERVER_TOKEN", "")
    if len(token) < 32 or not token.isascii() or any(c.isspace() for c in token):
        raise ValueError("server credential required")
    if not Path(value.get("ENGINE_DATA_DIR", "")).is_absolute():
        raise ValueError("explicit execution directory required")
    backend = value.get("RESEARCH_MODEL_BACKEND", "")
    key = {"opencode-go": "OPENCODE_GO_API_KEY", "longcat": "LONGCAT_API_KEY"}.get(backend)
    if not key or not value.get(key, "").strip():
        raise ValueError("model backend credential required")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8768)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("invalid loopback port")
    try:
        settings = load_configuration(args.config)
        env = {
            k: v
            for k, v in os.environ.items()
            if k in {"PATH", "HOME", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR"}
        }
        env.update(settings)
        os.environ.clear()
        os.environ.update(env)
        from .app import create_app
        from .logging import log_configuration

        options = {
            "data_dir": settings["ENGINE_DATA_DIR"],
            "token": settings["ENGINE_SERVER_TOKEN"],
            "generation_config": settings.get("ENGINE_GENERATION_CONFIG", "default"),
            "max_active": int(settings.get("ENGINE_MAX_ACTIVE", "10")),
            "minimum_free_bytes": int(
                settings.get("ENGINE_MINIMUM_FREE_BYTES", str(256 * 1024 * 1024))
            ),
        }
        app = create_app(**options)
        # Fail safely before listening if the real producer dependencies are unavailable.
        from sage_vllm_daily.topics.query import run_query

        if not callable(run_query):
            raise ValueError("producer unavailable")
    except (ValueError, OSError, ImportError):
        parser.exit(
            2,
            "Engine startup refused: check private configuration and producer dependencies.\n",
        )
    if args.check:
        print("Engine configuration validated; no database or listener opened.")
        return
    os.umask(0o077)
    import uvicorn

    logging.config.dictConfig(log_configuration())
    logging.captureWarnings(True)

    uvicorn.run(
        app,
        log_config=log_configuration(),
        host="127.0.0.1",
        port=args.port,
        workers=1,
        proxy_headers=False,
        access_log=False,
        limit_concurrency=64,
        timeout_keep_alive=5,
        timeout_graceful_shutdown=240,
    )


if __name__ == "__main__":
    main()
