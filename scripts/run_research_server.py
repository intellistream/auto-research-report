"""Start the research API from a private JSON configuration file."""

import argparse
import json
import os
import stat
import sys
from pathlib import Path

CONFIG_KEYS = {
    "RESEARCH_DATA_DIR",
    "RESEARCH_WEB_DIR",
    "RESEARCH_MODEL_BACKEND",
    "RESEARCH_MODEL",
    "RESEARCH_REVIEW_MODEL",
    "RESEARCH_FAST_MODEL",
    "RESEARCH_READER_MODEL",
    "RESEARCH_WRITER_MODEL",
    "RESEARCH_FAST_REASONING_EFFORT",
    "RESEARCH_READER_REASONING_EFFORT",
    "RESEARCH_WRITER_REASONING_EFFORT",
    "RESEARCH_REVIEW_REASONING_EFFORT",
    "RESEARCH_WRITER_FALLBACK_MODEL",
    "RESEARCH_WRITER_MAX_TOKENS",
    "RESEARCH_DAILY_CORPUS_DIR",
    "RESEARCH_ALLOWED_ORIGINS",
    "RESEARCH_PUBLIC_MODE",
    "RESEARCH_AGENT_API_KEYS",
    "RESEARCH_AGENT_MAX_ACTIVE",
    "RESEARCH_AGENT_MAX_HOURLY",
    "RESEARCH_MAX_DYNAMIC_SECONDS",
    "RESEARCH_WEBHOOK_TIMEOUT_SECONDS",
    "RESEARCH_FAST_CONCURRENCY",
    "RESEARCH_READER_CONCURRENCY",
    "RESEARCH_WRITER_CONCURRENCY",
    "RESEARCH_MAX_INFLIGHT",
    "OPENALEX_API_KEY",
    "TOPIC_PDF_FONT",
    "OPENCODE_GO_API_KEY",
    "LONGCAT_API_KEY",
    "GITHUB_TOKEN",
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("port must be between 1024 and 65535")
    if os.name == "posix" and stat.S_IMODE(args.config.stat().st_mode) & 0o077:
        parser.error("configuration file must have mode 0600")
    config = json.loads(args.config.read_text(encoding="utf-8"))
    if (
        not isinstance(config, dict)
        or set(config) - CONFIG_KEYS
        or any(not isinstance(value, str) or "\x00" in value for value in config.values())
    ):
        parser.error("configuration must contain supported string-valued settings")
    if not config.get("RESEARCH_DATA_DIR"):
        parser.error("RESEARCH_DATA_DIR is required")
    backend = config.get("RESEARCH_MODEL_BACKEND", "opencode-go")
    if backend not in {"opencode-go", "longcat"}:
        parser.error("unsupported research model backend")
    key = "OPENCODE_GO_API_KEY" if backend == "opencode-go" else "LONGCAT_API_KEY"
    if not config.get(key, "").strip():
        parser.error("configured model credential is required")
    config["RESEARCH_MODEL_BACKEND"] = backend
    environment = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "HOME", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    environment.update(config)
    environment["PYTHONUNBUFFERED"] = "1"
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    os.environ.clear()
    os.environ.update(environment)
    os.umask(0o077)
    if sys.platform == "linux":
        import ctypes
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        # Prevent subprocesses from acquiring privileges through setuid binaries.
        if ctypes.CDLL(None, use_errno=True).prctl(38, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "could not restrict process privileges")
    os.execv(
        sys.executable,
        [
            sys.executable,
            "-m",
            "uvicorn",
            "sage_vllm_daily.topics.api:app",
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
            "780",
        ],
    )


if __name__ == "__main__":
    main()
