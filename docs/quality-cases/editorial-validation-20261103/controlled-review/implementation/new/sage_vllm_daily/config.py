"""Explicit backend selection; credentials remain in the environment."""

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

BACKENDS = {
    "a100": "https://a100-engine.sage.org.ai/v1",
    "a6000": "https://a6000-engine.sage.org.ai/v1",
}
DEFAULT_MODEL = "Qwen/Qwen3.5-35B-A3B"


@dataclass(frozen=True)
class ModelConfig:
    base_url: str
    model: str
    timeout_seconds: float = 60
    max_tokens: int = 1536

    @classmethod
    def from_env(cls, backend: str | None = None):
        selected = backend or os.getenv("SAGE_DAILY_BACKEND", "a100")
        if selected not in BACKENDS:
            raise ValueError("SAGE_DAILY_BACKEND must be a100 or a6000")
        base = os.getenv("SAGE_DAILY_BASE_URL", BACKENDS[selected]).rstrip("/")
        parsed = urlsplit(base)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError("Model base URL must be HTTPS without embedded credentials")
        if parsed.query or parsed.fragment:
            raise ValueError("Model base URL must not contain query parameters or fragments")
        return cls(base_url=base, model=os.getenv("SAGE_DAILY_MODEL", DEFAULT_MODEL))


def personal_api_key() -> str:
    key = os.getenv("SAGE_CODEX_API_KEY", "").strip()
    if not key:
        raise ValueError("SAGE_CODEX_API_KEY is missing; configure your personal key")
    return key
