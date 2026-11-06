"""Explicit backend selection; credentials remain in the environment."""

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

BACKENDS = {
    "longcat": "https://api.longcat.chat/openai/v1",
    "a100": "https://a100-engine.sage.org.ai/v1",
    "a6000": "https://a6000-engine.sage.org.ai/v1",
}
DEFAULT_BACKEND = "longcat"
DEFAULT_MODEL = "LongCat-2.5"
BACKEND_MODELS = {
    "longcat": DEFAULT_MODEL,
    "a100": "Qwen/Qwen3.5-35B-A3B",
    "a6000": "Qwen/Qwen3.5-35B-A3B",
}


@dataclass(frozen=True)
class ModelConfig:
    base_url: str
    model: str
    timeout_seconds: float = 60
    max_tokens: int = 1536
    provider: str = "sage"
    thinking: bool = False
    longcat_native_tools: bool = False
    proxy: str | None = None

    @property
    def supports_native_tools(self) -> bool:
        return self.provider != "longcat" or self.longcat_native_tools

    @property
    def api_key_env(self):
        return "LONGCAT_API_KEY" if self.provider == "longcat" else "SAGE_CODEX_API_KEY"

    @classmethod
    def for_report(cls, backend: str | None = None):
        selected = backend or os.getenv("SAGE_DAILY_BACKEND", DEFAULT_BACKEND)
        if selected != "longcat":
            raise ValueError("Report generation requires LongCat; set SAGE_DAILY_BACKEND=longcat")
        config = cls.from_env(selected)
        if not config.model.casefold().startswith("longcat-"):
            raise ValueError("Report generation requires a LongCat model; check SAGE_DAILY_MODEL")
        return config

    @classmethod
    def from_env(cls, backend: str | None = None):
        selected = backend or os.getenv("SAGE_DAILY_BACKEND", DEFAULT_BACKEND)
        if selected not in BACKENDS:
            raise ValueError("SAGE_DAILY_BACKEND must be " + ", ".join(BACKENDS))
        base = os.getenv("SAGE_DAILY_BASE_URL", BACKENDS[selected]).rstrip("/")
        parsed = urlsplit(base)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError("Model base URL must be HTTPS without embedded credentials")
        if parsed.query or parsed.fragment:
            raise ValueError("Model base URL must not contain query parameters or fragments")
        # Normalize the SDK-style endpoint in the user example for our HTTP client.
        if (
            selected == "longcat"
            and parsed.hostname == "api.longcat.chat"
            and parsed.path == "/openai"
        ):
            base += "/v1"
        if (
            selected == "longcat"
            and parsed.hostname in {"a100-engine.sage.org.ai", "a6000-engine.sage.org.ai"}
        ) or (selected != "longcat" and parsed.hostname == "api.longcat.chat"):
            raise ValueError("Backend and endpoint provider differ; check SAGE_DAILY_BASE_URL")
        thinking = (
            os.getenv("LONGCAT_THINKING", "disabled") if selected == "longcat" else "disabled"
        )
        if thinking not in {"enabled", "disabled"}:
            raise ValueError("LONGCAT_THINKING must be enabled or disabled")
        native_tools = (
            os.getenv("LONGCAT_NATIVE_TOOLS", "disabled") if selected == "longcat" else "disabled"
        )
        if native_tools not in {"enabled", "disabled"}:
            raise ValueError("LONGCAT_NATIVE_TOOLS must be enabled or disabled")
        proxy = os.getenv("SAGE_DAILY_MODEL_PROXY", "").strip() or None
        if proxy is not None:
            route = urlsplit(proxy)
            if (
                route.scheme not in {"http", "https"}
                or not route.hostname
                or route.username
                or route.password
                or route.query
                or route.fragment
                or route.path not in {"", "/"}
            ):
                raise ValueError(
                    "Model proxy must be HTTP(S) without credentials, path, query or fragment"
                )
            try:
                route.port
            except ValueError:
                raise ValueError("Model proxy port is invalid") from None
        return cls(
            base_url=base,
            model=os.getenv("SAGE_DAILY_MODEL", BACKEND_MODELS[selected]),
            provider="longcat" if selected == "longcat" else "sage",
            thinking=thinking == "enabled",
            longcat_native_tools=native_tools == "enabled",
            proxy=proxy,
        )


def personal_api_key(config: ModelConfig | None = None) -> str:
    name = (config or ModelConfig.from_env()).api_key_env
    key = os.getenv(name, "").strip()
    if not key:
        raise ValueError(f"{name} is missing; configure your personal key")
    return key
