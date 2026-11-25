"""Explicit backend selection; credentials remain in the environment."""

import math
import os
import re
from dataclasses import dataclass, replace
from typing import Any, Literal
from urllib.parse import urlsplit

BACKENDS = {
    "longcat": "https://api.longcat.chat/openai/v1",
    "a100": "https://a100-engine.sage.org.ai/v1",
    "a6000": "https://a6000-engine.sage.org.ai/v1",
}
DEFAULT_BACKEND = "longcat"
DEFAULT_MODEL = "LongCat-2.5"
REPORT_BACKENDS = ("longcat", "opencode-go")
OPENCODE_GO_MODEL = "glm-5.3-flash"
OPENCODE_GO_OPENAI_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
OPENCODE_GO_ANTHROPIC_BASE_URL = "https://opencode.ai/inference/go/anthropic/v1"
ModelProtocol = Literal["chat-completions", "messages"]
ResearchTier = Literal["fast", "reader", "writer", "review"]
RESEARCH_MAX_DYNAMIC_SECONDS_DEFAULT = 5400
RESEARCH_MAX_DYNAMIC_SECONDS_MIN = 3600
RESEARCH_MAX_DYNAMIC_SECONDS_MAX = 5400
RESEARCH_FAST_CONCURRENCY_DEFAULT = 4
RESEARCH_READER_REVIEW_CONCURRENCY_DEFAULT = 5
RESEARCH_WRITER_CONCURRENCY_DEFAULT = 2
RESEARCH_MAX_INFLIGHT_DEFAULT = 8
OPENCODE_GO_ANTHROPIC_MODELS = frozenset(
    {"qwen4-max", "qwen3.8-max", "qwen3.8-flash", "qwen3.7-plus", "claude-haiku-5-5", "minimax-m3"}
)
OPENCODE_GO_CHAT_MODELS = frozenset(
    {
        "glm-5.3",
        "glm-5.3-flash",
        "deepseek-v4.1-flash",
        "deepseek-v4-pro",
        "kimi-k3.1-pro",
        "kimi-k3",
        "kimi-k2.7-code",
        "step-5-preview",
        "hy4",
        "hy4-preview",
        "hy3",
        "longcat-2.5",
        "mimo-v2.6-pro",
        "mimo-v2.6-flash",
        "minimax-m3.1-flash",
        "beam-free",
        "hy4-flash-free",
        "hungerg-free",
        "iceman-contributor-free",
    }
)
RESEARCH_TIER_ENV_VARS = {
    "fast": "RESEARCH_FAST_MODEL",
    "reader": "RESEARCH_READER_MODEL",
    "writer": "RESEARCH_WRITER_MODEL",
    "review": "RESEARCH_REVIEW_MODEL",
}
RESEARCH_TIER_EFFORT_ENV_VARS = {
    tier: f"RESEARCH_{tier.upper()}_REASONING_EFFORT" for tier in RESEARCH_TIER_ENV_VARS
}
REASONING_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})
BACKEND_MODELS = {
    "longcat": DEFAULT_MODEL,
    "a100": "Qwen/Qwen3.5-35B-A3B",
    "a6000": "Qwen/Qwen3.5-35B-A3B",
}


def _integer_environment(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    raw = raw.strip()
    if not re.fullmatch(r"[0-9]+", raw):
        raise ValueError(f"Invalid {name}")
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"Invalid {name}") from None
    if not minimum <= value <= maximum:
        raise ValueError(f"Invalid {name}")
    return value


def research_max_dynamic_seconds(override: int | None = None) -> int:
    if override is not None:
        if type(override) is not int or not (
            RESEARCH_MAX_DYNAMIC_SECONDS_MIN <= override <= RESEARCH_MAX_DYNAMIC_SECONDS_MAX
        ):
            raise ValueError("Invalid RESEARCH_MAX_DYNAMIC_SECONDS")
        return override
    return _integer_environment(
        "RESEARCH_MAX_DYNAMIC_SECONDS",
        RESEARCH_MAX_DYNAMIC_SECONDS_DEFAULT,
        RESEARCH_MAX_DYNAMIC_SECONDS_MIN,
        RESEARCH_MAX_DYNAMIC_SECONDS_MAX,
    )


def openalex_api_key() -> str | None:
    key = os.getenv("OPENALEX_API_KEY", "").strip()
    if not key:
        return None
    if any(ord(character) < 33 or ord(character) > 126 for character in key):
        raise ValueError("Invalid OPENALEX_API_KEY")
    return key


def research_concurrency_limits() -> dict[str, int]:
    return {
        pool: _integer_environment(name, default, 1, maximum)
        for pool, name, default, maximum in (
            ("fast", "RESEARCH_FAST_CONCURRENCY", RESEARCH_FAST_CONCURRENCY_DEFAULT, 8),
            (
                "reader_review",
                "RESEARCH_READER_CONCURRENCY",
                RESEARCH_READER_REVIEW_CONCURRENCY_DEFAULT,
                8,
            ),
            ("writer", "RESEARCH_WRITER_CONCURRENCY", RESEARCH_WRITER_CONCURRENCY_DEFAULT, 4),
            ("total_in_flight", "RESEARCH_MAX_INFLIGHT", RESEARCH_MAX_INFLIGHT_DEFAULT, 16),
        )
    }


def _validate_model_name(model: str) -> None:
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}", model):
        raise ValueError("Invalid research model name")


def model_protocol(model: str, provider: str = "opencode-go") -> ModelProtocol:
    _validate_model_name(model)
    if provider == "opencode-go" and model in OPENCODE_GO_ANTHROPIC_MODELS:
        return "messages"
    return "chat-completions"


def opencode_go_base_url(model: str) -> str:
    return (
        OPENCODE_GO_ANTHROPIC_BASE_URL
        if model_protocol(model) == "messages"
        else OPENCODE_GO_OPENAI_BASE_URL
    )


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
    reasoning_effort: str | None = None
    protocol: ModelProtocol | None = None
    fallback_model: str | None = None
    fallback_reasoning_effort: str | None = None
    fallback_max_tokens: int | None = None
    fallback_timeout_seconds: float | None = None

    def __post_init__(self):
        for effort in (self.reasoning_effort, self.fallback_reasoning_effort):
            if effort is not None and (
                not isinstance(effort, str) or effort not in REASONING_EFFORTS
            ):
                raise ValueError("Invalid reasoning effort")
        if self.protocol not in (None, "chat-completions", "messages"):
            raise ValueError("Invalid model protocol")
        if self.fallback_model is not None:
            _validate_model_name(self.fallback_model)
        if self.fallback_max_tokens is not None and (
            type(self.fallback_max_tokens) is not int or self.fallback_max_tokens < 1
        ):
            raise ValueError("Invalid fallback token limit")
        if self.fallback_timeout_seconds is not None and (
            type(self.fallback_timeout_seconds) not in (int, float)
            or not math.isfinite(self.fallback_timeout_seconds)
            or self.fallback_timeout_seconds <= 0
        ):
            raise ValueError("Invalid fallback timeout")

    @property
    def resolved_protocol(self) -> ModelProtocol:
        return self.protocol or model_protocol(self.model, self.provider)

    @property
    def resolved_base_url(self) -> str:
        base = self.base_url.rstrip("/")
        if self.provider == "opencode-go" and base in {
            OPENCODE_GO_OPENAI_BASE_URL,
            OPENCODE_GO_ANTHROPIC_BASE_URL,
        }:
            return (
                OPENCODE_GO_ANTHROPIC_BASE_URL
                if self.resolved_protocol == "messages"
                else OPENCODE_GO_OPENAI_BASE_URL
            )
        return base

    @property
    def endpoint_url(self) -> str:
        suffix = "/messages" if self.resolved_protocol == "messages" else "/chat/completions"
        return self.resolved_base_url + suffix

    def with_model(
        self,
        model: str,
        *,
        reasoning_effort=...,
        max_tokens=...,
        timeout_seconds=...,
        fallback_model=...,
        fallback_reasoning_effort=...,
    ) -> "ModelConfig":
        """Return a model-specific copy; omitted options retain their current values."""
        _validate_model_name(model)
        updates = {"model": model}
        for name, value in (
            ("reasoning_effort", reasoning_effort),
            ("max_tokens", max_tokens),
            ("timeout_seconds", timeout_seconds),
            ("fallback_model", fallback_model),
            ("fallback_reasoning_effort", fallback_reasoning_effort),
        ):
            if value is not ...:
                updates[name] = value
        if max_tokens is not ... and (type(max_tokens) is not int or max_tokens < 1):
            raise ValueError("Invalid model token limit")
        if timeout_seconds is not ... and (
            type(timeout_seconds) not in (int, float)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("Invalid model timeout")
        if self.provider == "opencode-go":
            updates["protocol"] = model_protocol(model)
            if self.base_url.rstrip("/") in {
                OPENCODE_GO_OPENAI_BASE_URL,
                OPENCODE_GO_ANTHROPIC_BASE_URL,
            }:
                updates["base_url"] = opencode_go_base_url(model)
        return replace(self, **updates)

    def fallback_config(self) -> "ModelConfig | None":
        if self.fallback_model is None or self.fallback_model == self.model:
            return None
        return replace(
            self.with_model(
                self.fallback_model,
                reasoning_effort=self.fallback_reasoning_effort,
                max_tokens=self.fallback_max_tokens or self.max_tokens,
                timeout_seconds=self.fallback_timeout_seconds or self.timeout_seconds,
                fallback_model=None,
                fallback_reasoning_effort=None,
            ),
            fallback_max_tokens=None,
            fallback_timeout_seconds=None,
        )

    @property
    def supports_native_tools(self) -> bool:
        return self.provider != "longcat" or self.longcat_native_tools

    @property
    def api_key_env(self):
        if self.provider == "opencode-go":
            return "OPENCODE_GO_API_KEY"
        return "LONGCAT_API_KEY" if self.provider == "longcat" else "SAGE_CODEX_API_KEY"

    @classmethod
    def for_research(cls, backend: str | None = None):
        selected = backend or os.getenv("RESEARCH_MODEL_BACKEND", "opencode-go")
        config = cls.for_report(selected)
        model = os.getenv("RESEARCH_MODEL", config.model).strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}", model):
            raise ValueError("Invalid research model name")
        return replace(config, model=model)

    @classmethod
    def for_research_tier(cls, tier: ResearchTier, backend: str | None = None) -> "ModelConfig":
        if tier not in RESEARCH_TIER_ENV_VARS:
            raise ValueError("Unknown research tier")
        selected = backend or os.getenv("RESEARCH_MODEL_BACKEND", "opencode-go")
        config = cls.for_report(selected)
        defaults = {
            "fast": ("glm-5.3-flash", "none", 3072, 60),
            "reader": ("glm-5.3", "low", 6144, 120),
            "writer": ("glm-5.3", "low", 16384, 180),
            "review": ("glm-5.3-flash", "none", 4096, 120),
        }
        model, effort, max_tokens, timeout = defaults[tier]
        if config.provider != "opencode-go":
            model, effort = config.model, config.reasoning_effort
            max_tokens, timeout = config.max_tokens, config.timeout_seconds
        if tier != "review" or config.provider != "opencode-go":
            model = os.getenv("RESEARCH_MODEL", model)
        model = os.getenv(RESEARCH_TIER_ENV_VARS[tier], model).strip()
        effort = os.getenv(RESEARCH_TIER_EFFORT_ENV_VARS[tier], effort)
        if effort is not None:
            effort = effort.strip()
        fallback = None
        if tier == "writer":
            raw = os.getenv("RESEARCH_WRITER_MAX_TOKENS")
            if raw is not None:
                raw = raw.strip()
                if not re.fullmatch(r"[0-9]+", raw) or int(raw) < 1:
                    raise ValueError("Invalid research writer max tokens")
                max_tokens = int(raw)
            fallback = (
                os.getenv(
                    "RESEARCH_WRITER_FALLBACK_MODEL",
                    "glm-5.3-flash" if config.provider == "opencode-go" else "",
                ).strip()
                or None
            )
            if fallback is not None:
                _validate_model_name(fallback)
            if fallback == model:
                fallback = None
        return replace(
            config.with_model(
                model,
                reasoning_effort=effort,
                max_tokens=max_tokens,
                timeout_seconds=timeout,
                fallback_model=fallback,
                fallback_reasoning_effort=(
                    ("none" if fallback.lower().endswith(("-flash", "-flash-free")) else "low")
                    if fallback
                    else None
                ),
            ),
            fallback_max_tokens=max(16384, max_tokens) if fallback else None,
            fallback_timeout_seconds=150 if fallback else None,
        )

    @classmethod
    def for_report(cls, backend: str | None = None):
        if backend == "opencode-go":
            return cls(
                base_url=OPENCODE_GO_OPENAI_BASE_URL,
                model=OPENCODE_GO_MODEL,
                provider=backend,
                proxy=_model_proxy(),
            )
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
        return cls(
            base_url=base,
            model=os.getenv("SAGE_DAILY_MODEL", BACKEND_MODELS[selected]),
            provider="longcat" if selected == "longcat" else "sage",
            thinking=thinking == "enabled",
            longcat_native_tools=native_tools == "enabled",
            proxy=_model_proxy(),
        )


@dataclass(frozen=True)
class ResearchModelRouting:
    fast: ModelConfig
    reader: ModelConfig
    writer: ModelConfig
    review: ModelConfig

    @classmethod
    def from_env(cls, backend: str | None = None) -> "ResearchModelRouting":
        return cls(
            **{
                tier: ModelConfig.for_research_tier(tier, backend)
                for tier in RESEARCH_TIER_ENV_VARS
            }
        )

    def for_tier(self, tier: ResearchTier) -> ModelConfig:
        if tier not in RESEARCH_TIER_ENV_VARS:
            raise ValueError("Unknown research tier")
        return getattr(self, tier)

    def identity(self) -> dict[str, Any]:
        def describe(config: ModelConfig) -> dict[str, Any]:
            return {
                "provider": config.provider,
                "model": config.model,
                "base_url": config.resolved_base_url,
                "protocol": config.resolved_protocol,
                "reasoning_effort": config.reasoning_effort,
                "thinking": config.thinking,
                "max_tokens": config.max_tokens,
                "timeout_seconds": config.timeout_seconds,
                "fallback_model": config.fallback_model,
                "fallback_reasoning_effort": config.fallback_reasoning_effort,
                "fallback_max_tokens": config.fallback_max_tokens,
                "fallback_timeout_seconds": config.fallback_timeout_seconds,
            }

        return {tier: describe(self.for_tier(tier)) for tier in RESEARCH_TIER_ENV_VARS}


def research_model_routing(backend: str | None = None) -> ResearchModelRouting:
    return ResearchModelRouting.from_env(backend)


def _model_proxy() -> str | None:
    proxy = os.getenv("SAGE_DAILY_MODEL_PROXY", "").strip() or None
    if proxy is None:
        return None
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
        raise ValueError("Model proxy must be HTTP(S) without credentials, path, query or fragment")
    try:
        route.port
    except ValueError:
        raise ValueError("Model proxy port is invalid") from None
    return proxy


def research_review_model(config: ModelConfig) -> str:
    default = "glm-5.3-flash" if config.provider == "opencode-go" else config.model
    model = os.getenv("RESEARCH_REVIEW_MODEL", default).strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}", model):
        raise ValueError("Invalid research review model name")
    return model


def personal_api_key(config: ModelConfig | None = None) -> str:
    name = (config or ModelConfig.from_env()).api_key_env
    key = os.getenv(name, "").strip()
    if not key:
        raise ValueError(f"{name} is missing; configure your personal key")
    return key
