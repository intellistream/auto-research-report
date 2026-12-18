"""Opt-in daily Flash transport; never routes research stages or Kimi."""

import os
import re
import time
from dataclasses import dataclass, field, replace
from html import unescape
from threading import BoundedSemaphore
from urllib.parse import urlsplit

from sage_vllm_daily.config import BACKENDS, OPENCODE_GO_MODEL, ModelConfig

GENNOVA_BASE_URL = "https://coder-9470.sage.org.ai/gennova-token/v1"
GENNOVA_MODEL = "DeepSeek-V4.1-Flash-1214-W8A8"
CLOUDFLARE_GATEWAY_STATUSES = frozenset({502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 530})
CLOUDFLARE_GATEWAY_REASONS = frozenset(
    f"cloudflare_gateway_{code}" for code in CLOUDFLARE_GATEWAY_STATUSES
)
# Shared across all daily clients in this process, not one semaphore per card.
_PROJECT_SLOTS = BoundedSemaphore(2)


def _enabled(name, default="disabled"):
    value = os.getenv(name, default).strip().lower()
    if value not in {"enabled", "disabled", "true", "false", "1", "0"}:
        raise ValueError(f"{name} must be enabled or disabled")
    return value in {"enabled", "true", "1"}


@dataclass(frozen=True)
class Gennova9470Config:
    api_key: str = field(repr=False)
    base_url: str = GENNOVA_BASE_URL
    model: str = GENNOVA_MODEL
    max_concurrency: int = 2
    user_agent: str = "SAGE-VLLM-DailyReport/1.0"
    fallback_enabled: bool = True

    def __post_init__(self):
        route = urlsplit(self.base_url)
        # Configurable path, fixed credential destination. Never send this key
        # to OpenCode/Kimi, a redirect or a generic SAGE_DAILY_BASE_URL override.
        if (
            route.scheme != "https"
            or route.hostname != "coder-9470.sage.org.ai"
            or route.port not in (None, 443)
            or route.username
            or route.password
            or route.query
            or route.fragment
        ):
            raise ValueError("9470 base URL must use the dedicated HTTPS credential origin")
        if not self.api_key.strip() or not self.model.strip():
            raise ValueError("9470 credential and model must be nonempty")
        if type(self.max_concurrency) is not int or not 1 <= self.max_concurrency <= 2:
            raise ValueError("9470 maximum concurrency must be between 1 and 2")
        if (
            not self.user_agent.strip()
            or not self.user_agent.isascii()
            or any(ord(char) < 32 or ord(char) == 127 for char in self.user_agent)
            or self.user_agent.lower().startswith(("python", "httpx"))
        ):
            raise ValueError("9470 requires an explicit application User-Agent")

    @classmethod
    def from_env(cls, config):
        if (
            config.provider != "opencode-go"
            or config.base_url != BACKENDS["opencode-go"]
            or config.model != OPENCODE_GO_MODEL
            or not _enabled("GENNOVA_9470_ENABLED")
        ):
            return None
        key = os.getenv("GENNOVA_9470_API_KEY", "").strip()
        # Missing either the opt-in or its independent key preserves the old route.
        if not key:
            return None
        try:
            concurrency = int(os.getenv("GENNOVA_9470_MAX_CONCURRENCY", "2"))
        except ValueError:
            raise ValueError("9470 maximum concurrency must be an integer") from None
        return cls(
            api_key=key,
            base_url=os.getenv("GENNOVA_9470_BASE_URL", GENNOVA_BASE_URL).rstrip("/"),
            model=os.getenv("GENNOVA_9470_MODEL", GENNOVA_MODEL),
            max_concurrency=max(1, min(2, concurrency)),
            user_agent=os.getenv("GENNOVA_9470_USER_AGENT", "SAGE-VLLM-DailyReport/1.0"),
            fallback_enabled=_enabled("GENNOVA_9470_FALLBACK_ENABLED", "enabled"),
        )


def _model_free_html(text):
    """Inspect every decoding stage; uncertain or over-nested content is refused."""
    model_fragment = re.compile(
        r"""["'](?:choices|usage|output|output_text|reasoning_content|tool_calls|"""
        r"""content|delta|finish_reason|prompt_tokens|completion_tokens|total_tokens|"""
        r"""input_tokens|output_tokens)["']|\bdata\s*:""",
        re.I,
    )
    escapes = re.compile(
        r"""\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|u\{([0-9a-fA-F]{1,6})\}|(["']))"""
    )

    def decode_escape(match):
        if match[4] is not None:
            return match[4]
        return chr(int(next(value for value in match.groups()[:3] if value is not None), 16))

    for _ in range(5):
        if model_fragment.search(text):
            return None
        try:
            normalized = escapes.sub(decode_escape, unescape(text))
            # Join valid JS surrogate pairs; reject broken pairs and invalid codepoints.
            normalized = normalized.encode("utf-16", "surrogatepass").decode("utf-16")
        except (ValueError, OverflowError):
            return None
        if normalized == text:
            # Unknown/incomplete JS escapes are not a proven model-free page.
            return None if re.search(r"\\[xu]", text, re.I) else text
        text = normalized
    # Still changing at the limit: never guess what further decoding would reveal.
    return None


def _cloudflare_gateway_reason(response):
    """A bounded exception for our owned primary; its consumption stays unknown."""
    code = response.status_code
    if code not in CLOUDFLARE_GATEWAY_STATUSES:
        return None
    if not re.search(
        r"(?:^|[\s,;/])cloudflare(?:$|[\s,;/-])", response.headers.get("server", ""), re.I
    ):
        return None
    if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "text/html":
        return None
    try:
        text = response.content.decode("utf-8").strip()
    except UnicodeError:
        return None
    if not re.fullmatch(r"(?:<!doctype html>\s*)?<html\b[^>]*>.*</html>", text, re.I | re.S):
        return None
    text = _model_free_html(text)
    if text is None:
        return None
    visible = " ".join(re.sub(r"<[^>]*>", " ", text).split())
    error_words = (
        r"\b(?:Host Error|Bad gateway|Service (?:Temporarily )?Unavailable|Gateway (?:time-out|timeout)|"
        r"Origin is unreachable|Web server is down|Connection timed out|"
        r"Cloudflare Tunnel error|A timeout occurred|SSL handshake failed|"
        r"Invalid SSL certificate|Web server is returning an unknown error)\b"
    )
    if not re.search(r"\bcloudflare\b", visible, re.I) or not re.search(error_words, visible, re.I):
        return None
    title = re.search(r"<title>\s*(.*?)\s*</title>", text, re.I | re.S)
    branded_title = title is not None and (
        re.search(rf"\|\s*{code}\s*:", title[1], re.I)
        or (re.search(r"\bCloudflare\b", title[1], re.I) and re.search(error_words, title[1], re.I))
    )
    host_diagnostic = re.search(r"Cloudflare\s+Working", visible, re.I) and re.search(
        r"Host\s+Error", visible, re.I
    )
    if not branded_title and not host_diagnostic:
        return None
    return f"cloudflare_gateway_{code}"


def rejection_reason(response):
    """Unknown bodies are not evidence of an unconsumed request."""
    from sage_vllm_daily.agents.harness import _json

    cloudflare_reason = _cloudflare_gateway_reason(response)
    if cloudflare_reason is not None:
        return cloudflare_reason
    code = response.status_code
    gateway_messages = {
        401: "Unauthorized",
        403: "Forbidden",
        404: "Not Found",
        429: "Too Many Requests",
        500: "Internal Server Error",
        502: "Bad Gateway",
        503: "Service (?:Temporarily )?Unavailable",
        504: "Gateway (?:Time-out|Timeout)",
    }
    if code not in gateway_messages:
        return None
    media_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    # Even an empty or JSON-looking SSE body is a different, ambiguous protocol.
    if media_type == "text/event-stream":
        return None
    raw = response.content.strip()
    if not raw:
        return f"http_{code}"
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        return None
    try:
        body = _json(text)
    except (ValueError, RecursionError):
        # Only exact gateway refusals are recognized as non-JSON. Truncated JSON,
        # SSE, mixed content and arbitrary prose cannot pass this narrow grammar.
        phrase = rf"(?:{code} )?{gateway_messages[code]}"
        plain = media_type in {"", "text/plain"} and re.fullmatch(phrase, text, re.I)
        html = media_type in {"", "text/html"} and re.fullmatch(
            rf"(?:<!doctype html>\s*)?<html>\s*<head>\s*<title>{phrase}</title>\s*</head>"
            rf"\s*<body>\s*<center><h1>{phrase}</h1></center>\s*"
            r"(?:<hr>\s*<center>nginx(?:/[0-9.]+)?</center>\s*)?</body>\s*</html>",
            text,
            re.I,
        )
        return f"http_{code}" if plain or html else None
    if not isinstance(body, dict) or set(body) - {"error", "choices", "output", "usage"}:
        return None
    error = body.get("error")
    if not isinstance(error, (str, dict)) or not error:
        return None
    if isinstance(error, str) and not error.strip():
        return None
    if isinstance(error, dict) and (
        set(error) - {"message", "code", "type", "param"}
        or not any(isinstance(error.get(key), str) and error[key] for key in ("message", "code"))
        or any(value is not None and not isinstance(value, str) for value in error.values())
    ):
        return None
    for key, expected in (("choices", list), ("output", list), ("usage", dict)):
        value = body.get(key)
        if value is not None and (type(value) is not expected or value):
            return None
    return f"http_{code}"


class DailyFlashRoute:
    def __init__(self, owner, config, *, transport=None):
        from sage_vllm_daily.agents.harness import LLMClient

        self.owner = owner
        self.config = config
        self.slots = BoundedSemaphore(config.max_concurrency)
        self.primary = LLMClient(
            ModelConfig(
                base_url=config.base_url,
                model=config.model,
                provider="gennova_9470",
                max_tokens=min(owner.config.max_tokens, 8192),
                timeout_seconds=owner.config.timeout_seconds,
                proxy=None,
            ),
            api_key=config.api_key,
            transport=transport,
            roles={
                role: replace(settings, model=None)
                if settings.model == owner.config.model
                else settings
                for role, settings in owner.roles.items()
            },
            trace=owner.trace,
            user_agent=config.user_agent,
        )

    def close(self):
        self.primary.close()

    def complete(self, role, messages, budget, **kwargs):
        from sage_vllm_daily.agents.harness import BudgetExceeded, HarnessError

        # Account for queueing in the caller's wall-time/deadline budget too.
        deadline = kwargs.get("deadline")
        acquired = []
        try:
            for semaphore in (self.slots, _PROJECT_SLOTS):
                remaining = budget.remaining_seconds
                if deadline is not None:
                    remaining = min(remaining, deadline - time.monotonic())
                if not semaphore.acquire(timeout=max(0, remaining)):
                    raise BudgetExceeded("seconds", budget.used)
                acquired.append(semaphore)
            budget.before_llm()
            primary_kwargs = {**kwargs, "retry_rate_limit": False}
            try:
                return self.primary._complete_with_rate_limit(
                    role,
                    messages,
                    budget,
                    **primary_kwargs,
                    route_metadata={
                        "provider": "gennova_9470",
                        "fallback_used": False,
                        "fallback_reason": None,
                    },
                )
            except HarnessError as error:
                state = error.delivery_state or {}
                reason = state.get("fallback_reason")
                if (
                    state.get("stage") == "not_sent"
                    and state.get("usage") == "none"
                    and state.get("retry_safe") is True
                ):
                    reason = "connection_not_sent"
                if (
                    reason
                    not in {
                        "connection_not_sent",
                        "http_401",
                        "http_403",
                        "http_404",
                        "http_429",
                        "http_500",
                        "http_502",
                        "http_503",
                        "http_504",
                    }
                    | CLOUDFLARE_GATEWAY_REASONS
                    or not self.config.fallback_enabled
                ):
                    raise
                if not self.owner._key:
                    raise HarnessError(
                        "9470 rejected the request; OpenCode fallback key is missing",
                        delivery_state=state,
                    ) from None
        finally:
            for semaphore in reversed(acquired):
                semaphore.release()
        return self.owner._complete_with_rate_limit(
            role,
            messages,
            budget,
            **{**kwargs, "retry_rate_limit": False},
            route_metadata={
                "provider": "opencode_fallback",
                "fallback_used": True,
                "fallback_reason": reason,
            },
        )
