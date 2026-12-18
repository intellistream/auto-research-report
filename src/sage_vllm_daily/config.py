"""Explicit backend selection; credentials remain in the environment."""

import os
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

BACKENDS = {
    "opencode-go": "https://opencode.ai/inference/go/openai/v1",
    "longcat": "https://api.longcat.chat/openai/v1",
    "a100": "https://a100-engine.sage.org.ai/v1",
    "a6000": "https://a6000-engine.sage.org.ai/v1",
}
OPENCODE_GO_MODEL = "deepseek-v4.1-flash"
DEFAULT_BACKEND = "opencode-go"
DEFAULT_MODEL = OPENCODE_GO_MODEL
REPORT_BACKENDS = ("opencode-go", "longcat")
BACKEND_MODELS = {
    "opencode-go": OPENCODE_GO_MODEL,
    "longcat": "LongCat-2.5",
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
    reasoning_effort: str | None = None

    @property
    def supports_native_tools(self) -> bool:
        return self.provider != "longcat" or self.longcat_native_tools

    @property
    def api_key_env(self):
        if self.provider == "gennova_9470":
            return "GENNOVA_9470_API_KEY"
        if self.provider == "opencode-go":
            return "OPENCODE_GO_API_KEY"
        return "LONGCAT_API_KEY" if self.provider == "longcat" else "SAGE_CODEX_API_KEY"

    @classmethod
    def for_report(cls, backend: str | None = None):
        selected = backend or os.getenv("SAGE_DAILY_BACKEND", DEFAULT_BACKEND)
        if selected not in REPORT_BACKENDS:
            raise ValueError("Report generation requires an OpenCode Go or LongCat backend")
        config = cls.from_env(selected)
        if selected == "longcat" and not config.model.casefold().startswith("longcat-"):
            raise ValueError("Report generation requires a LongCat model; check SAGE_DAILY_MODEL")
        return config

    @classmethod
    def from_env(cls, backend: str | None = None):
        selected = backend or os.getenv("SAGE_DAILY_BACKEND", DEFAULT_BACKEND)
        if selected not in BACKENDS:
            raise ValueError("SAGE_DAILY_BACKEND must be " + ", ".join(BACKENDS))
        if selected == "opencode-go":
            # Pin the paid Go route and model. Stale generic overrides must not
            # send the Go key to a different provider or select a free model.
            return cls(
                base_url=BACKENDS[selected],
                model=OPENCODE_GO_MODEL,
                provider=selected,
                proxy=_model_proxy(),
            )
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
            (
                selected == "longcat"
                and parsed.hostname in {"a100-engine.sage.org.ai", "a6000-engine.sage.org.ai"}
            )
            or (selected != "longcat" and parsed.hostname == "api.longcat.chat")
            or (parsed.hostname == "opencode.ai")
        ):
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


def personal_api_key(config: ModelConfig | None = None) -> str:
    name = (config or ModelConfig.from_env()).api_key_env
    key = os.getenv(name, "").strip()
    if not key:
        raise ValueError(f"{name} is missing; configure your personal key")
    return key


@dataclass(frozen=True)
class ResearchStageConfig:
    """An explicit, bounded paid-Go route; never affects daily report defaults."""

    model: str
    reasoning_effort: str
    max_tokens: int
    timeout_seconds: float
    stage_tokens: int

    def __post_init__(self):
        efforts = {"deepseek-v4.1-flash": {"none", "high"}, "kimi-k3.1-pro": {"high", "max"}}
        if self.model not in efforts or self.reasoning_effort not in efforts[self.model]:
            raise ValueError("Research stages require an approved ZDR Go model and effort")
        if (
            type(self.max_tokens) is not int
            or not 1 <= self.max_tokens <= 16384
            or type(self.timeout_seconds) not in (int, float)
            or not 1 <= self.timeout_seconds <= 240
            or type(self.stage_tokens) is not int
            or not self.max_tokens <= self.stage_tokens <= 128000
        ):
            raise ValueError("Research stage output, time or token budget is out of bounds")


@dataclass(frozen=True)
class ResearchStagePolicy:
    """Opt in on LLMClient, retaining its transport, trace and caller deadline.

    No environment switch or ModelConfig field: daily configuration serialization
    and analysis fingerprints remain byte compatible. Deployment/wallet approval
    of these routes remains the caller's responsibility.
    """

    planning: ResearchStageConfig = ResearchStageConfig(
        "deepseek-v4.1-flash", "none", 4096, 90, 32000
    )
    reading: ResearchStageConfig = ResearchStageConfig("kimi-k3.1-pro", "high", 8192, 180, 64000)
    synthesis: ResearchStageConfig = ResearchStageConfig("kimi-k3.1-pro", "high", 16384, 240, 96000)
    review: ResearchStageConfig = ResearchStageConfig("kimi-k3.1-pro", "high", 8192, 180, 64000)
    max_attempts: int = 64
    reading_reserve: int = 1
    synthesis_reserve: int = 2
    review_reserve: int = 2

    def __post_init__(self):
        if any(
            not isinstance(route, ResearchStageConfig)
            for route in (self.planning, self.reading, self.synthesis, self.review)
        ):
            raise ValueError("Invalid research stage route")
        if (
            type(self.max_attempts) is not int
            or not 1 <= self.max_attempts <= 64
            or any(
                type(value) is not int or value < 1
                for value in (self.reading_reserve, self.synthesis_reserve, self.review_reserve)
            )
            or self.reading_reserve + self.synthesis_reserve + self.review_reserve
            > self.max_attempts
        ):
            raise ValueError("Invalid research attempt limits or final-stage reserves")

    def route(self, stage: str) -> ResearchStageConfig:
        if stage not in {"planning", "reading", "synthesis", "review"}:
            raise ValueError("Unknown research stage")
        return getattr(self, stage)

    def model_config(self, base: ModelConfig, stage: str) -> ModelConfig:
        if base.provider != "opencode-go" or base.base_url != BACKENDS["opencode-go"]:
            raise ValueError("Research stage policy requires the pinned paid Go endpoint")
        if base.model not in {"deepseek-v4.1-flash", "kimi-k3.1-pro"}:
            raise ValueError("Research stage policy requires an approved base model")
        route = self.route(stage)
        return replace(
            base,
            model=route.model,
            reasoning_effort=route.reasoning_effort,
            max_tokens=route.max_tokens,
            timeout_seconds=route.timeout_seconds,
        )
