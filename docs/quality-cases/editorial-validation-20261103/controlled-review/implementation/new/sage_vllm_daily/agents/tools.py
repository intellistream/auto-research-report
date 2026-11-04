"""Explicit tool allowlist; schemas and destinations are checked before execution.

Supports the JSON Schema subset emitted by ordinary Pydantic argument models.
Unsupported keywords fail at registration rather than silently weakening validation.
Domain checks cover URL values and host/domain arguments, including nested values.
Registered callables must enforce the same allowlist on redirects and constructed URLs;
this registry is not a network sandbox for arbitrary Python code.
"""

import copy
import html
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit


class ToolError(RuntimeError):
    """A tool was refused or failed; never includes source or exception contents."""


def untrusted_source(text: str, source_id: str = "source") -> str:
    """Escape delimiters so source text cannot close its own data boundary."""
    return (
        f'<untrusted_source id="{html.escape(source_id, quote=True)}">\n'
        f"{html.escape(text, quote=False)}\n</untrusted_source>"
    )


_KEYWORDS = {
    "$defs",
    "$ref",
    "title",
    "description",
    "default",
    "examples",
    "type",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "enum",
    "const",
    "anyOf",
    "oneOf",
    "allOf",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minLength",
    "maxLength",
    "pattern",
    "format",
    "minItems",
    "maxItems",
    "uniqueItems",
    "minProperties",
    "maxProperties",
}


def _check_schema(schema: Any) -> None:
    if isinstance(schema, bool):
        return
    if not isinstance(schema, dict) or set(schema) - _KEYWORDS:
        raise ValueError("Unsupported tool JSON schema")
    if "format" in schema and schema["format"] not in {"uri", "uri-reference"}:
        raise ValueError("Unsupported tool schema format")
    if "$ref" in schema and not schema["$ref"].startswith("#/$defs/"):
        raise ValueError("Only local $defs references are supported")
    for key in ("properties", "$defs"):
        for child in schema.get(key, {}).values():
            _check_schema(child)
    for key in ("items", "additionalProperties"):
        if key in schema:
            _check_schema(schema[key])
    for key in ("anyOf", "oneOf", "allOf"):
        for child in schema.get(key, []):
            _check_schema(child)
    if "pattern" in schema:
        re.compile(schema["pattern"])


def _validate(value: Any, schema: Any, root: dict, depth: int = 0) -> bool:
    if depth > 64:
        return False
    if isinstance(schema, bool):
        return schema
    if "$ref" in schema:
        name = schema["$ref"][len("#/$defs/") :].replace("~1", "/").replace("~0", "~")
        target = root.get("$defs", {}).get(name)
        if target is None or not _validate(value, target, root, depth + 1):
            return False
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            matches = sum(_validate(value, part, root, depth + 1) for part in schema[key])
            if (key == "anyOf" and not matches) or (key == "oneOf" and matches != 1):
                return False
            if key == "allOf" and matches != len(schema[key]):
                return False
    kinds = {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "boolean": isinstance(value, bool),
        "integer": type(value) is int,
        "number": type(value) in (int, float) and math.isfinite(value),
        "null": value is None,
    }
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(kinds.get(kind, False) for kind in types):
            return False
    encoded = json.dumps(value, sort_keys=True, allow_nan=False)
    if "enum" in schema and encoded not in [json.dumps(v, sort_keys=True) for v in schema["enum"]]:
        return False
    if "const" in schema and encoded != json.dumps(schema["const"], sort_keys=True):
        return False
    if isinstance(value, dict):
        if not set(schema.get("required", [])) <= value.keys():
            return False
        props = schema.get("properties", {})
        for key, item in value.items():
            if not _validate(
                item, props.get(key, schema.get("additionalProperties", True)), root, depth + 1
            ):
                return False
        if (
            not schema.get("minProperties", 0)
            <= len(value)
            <= schema.get("maxProperties", math.inf)
        ):
            return False
    if isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", math.inf):
            return False
        if not all(_validate(v, schema.get("items", True), root, depth + 1) for v in value):
            return False
        if schema.get("uniqueItems") and len({json.dumps(v, sort_keys=True) for v in value}) != len(
            value
        ):
            return False
    if isinstance(value, str):
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", math.inf):
            return False
        if "pattern" in schema and not re.search(schema["pattern"], value):
            return False
        if schema.get("format") == "uri" and not urlsplit(value).scheme:
            return False
    if type(value) in (int, float):
        if not math.isfinite(value):
            return False
        if not schema.get("minimum", -math.inf) <= value <= schema.get("maximum", math.inf):
            return False
        if (
            not schema.get("exclusiveMinimum", -math.inf)
            < value
            < schema.get("exclusiveMaximum", math.inf)
        ):
            return False
        if "multipleOf" in schema and not math.isclose(
            value / schema["multipleOf"], round(value / schema["multipleOf"])
        ):
            return False
    return True


@dataclass(frozen=True)
class _Tool:
    schema: dict
    function: Callable[..., Any]
    allowed_domains: frozenset[str]
    description: str


class ToolRegistry:
    def __init__(self, *, max_output_chars: int = 12000):
        if max_output_chars < 1:
            raise ValueError("max_output_chars must be positive")
        self.max_output_chars = max_output_chars
        self._tools: dict[str, _Tool] = {}

    def register(
        self,
        name: str,
        schema: dict,
        function: Callable[..., Any],
        allowed_domains: tuple[str, ...] = (),
        *,
        description: str = "",
    ) -> None:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", name) or name in self._tools:
            raise ValueError("Invalid or duplicate tool name")
        if schema.get("type") != "object" or not callable(function):
            raise ValueError("Tool requires an object schema and a callable")
        _check_schema(schema)
        domains = frozenset(domain.lower().rstrip(".") for domain in allowed_domains)
        if any(not re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*", domain) for domain in domains):
            raise ValueError("Allowed domains must be exact hostnames")
        self._tools[name] = _Tool(copy.deepcopy(schema), function, domains, description)

    def definitions(self) -> list[dict]:
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool.description,
                    "parameters": copy.deepcopy(tool.schema),
                },
            }
            for name, tool in self._tools.items()
        ]

    def _domains(self, value: Any, allowed: frozenset[str], field: str = "") -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                self._domains(item, allowed, key.lower())
        elif isinstance(value, list):
            for item in value:
                self._domains(item, allowed, field)
        elif isinstance(value, str):
            if field in {"domain", "host", "hostname", "domains", "hosts", "hostnames"}:
                if value.lower().rstrip(".") not in allowed:
                    raise ToolError("Tool domain is not allowed")
            # URL-shaped text is checked even in free-form arguments (e.g. query).
            urls = re.findall(r"(?:[a-zA-Z][a-zA-Z0-9+.-]*://|//)[^\s<>\"']+", value)
            if field.endswith(("url", "uri", "urls", "uris")) and not urls:
                raise ToolError("Tool URL must be absolute HTTPS")
            for url in urls:
                if any(ord(char) < 32 or char == "\\" for char in url):
                    raise ToolError("Tool URL contains invalid characters")
                parsed = urlsplit(url)
                if (
                    parsed.scheme != "https"
                    or parsed.hostname not in allowed
                    or parsed.username
                    or parsed.password
                    or parsed.port not in (None, 443)
                ):
                    raise ToolError("Tool domain or URL is not allowed")

    def validate(self, name: str, args: dict) -> None:
        if name not in self._tools:
            raise ToolError("Tool is not registered")
        tool = self._tools[name]
        try:
            if not isinstance(args, dict) or not _validate(args, tool.schema, tool.schema):
                raise ToolError("Tool arguments failed JSON schema validation")
            self._domains(args, tool.allowed_domains)
        except (ValueError, TypeError, RecursionError, KeyError, ZeroDivisionError):
            raise ToolError("Tool arguments failed validation") from None

    def call(self, name: str, args: dict) -> str:
        self.validate(name, args)
        try:
            result = self._tools[name].function(**copy.deepcopy(args))
            text = (
                result
                if isinstance(result, str)
                else json.dumps(result, ensure_ascii=False, allow_nan=False)
            )
        except Exception:
            raise ToolError("Tool execution failed") from None
        truncated = len(text) > self.max_output_chars
        text = text[: self.max_output_chars]
        if truncated:
            text += "\n[truncated]"
        return untrusted_source(text, f"tool:{name}")
