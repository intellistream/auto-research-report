"""Generate group JSON and a complete summary body using the existing safe transport."""

import json
from pathlib import Path
from typing import Protocol

from sage_vllm_daily.agents.harness import Budget, LLMClient
from sage_vllm_daily.agents.tools import untrusted_source
from sage_vllm_daily.contracts.daily_report import GroupReply


class Generator(Protocol):
    def group(self, chapter: str, cards: list[dict]) -> GroupReply: ...
    def summarize(self, entries: list[dict]) -> str: ...


class ModelGenerator:
    def __init__(self, client: LLMClient):
        self.client = client

    def _generate(self, prompt, payload, identity, *, require_json):
        system = Path(__file__).with_name(prompt + ".md").read_text(encoding="utf-8")
        response = self.client.complete(
            "research",
            [
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": untrusted_source(json.dumps(payload, ensure_ascii=False), identity),
                },
            ],
            Budget(
                identity,
                max_tokens=1000000,
                max_tool_calls=0,
                max_seconds=self.client.config.timeout_seconds,
            ),
            require_json=require_json,
        )
        return response.message["content"]

    def group(self, chapter, cards):
        text = self._generate(
            "grouping",
            {"cards": cards, "intro_only": chapter == "papers"},
            ("intro:" if chapter == "papers" else "group:") + chapter,
            require_json=True,
        )
        return GroupReply.model_validate_json(text, strict=True)

    def summarize(self, entries):
        return self._generate("summary", {"entries": entries}, "daily-summary", require_json=False)


class ReplayGenerator:
    """Explicit frozen responses for the current plain-summary contract."""

    def __init__(self, responses: dict):
        if (
            set(responses) != {"schema_version", "input_sha256", "groups", "summary"}
            or responses["schema_version"] != "daily-report-responses/0.3"
            or not isinstance(responses["groups"], dict)
            or not isinstance(responses["summary"], str)
        ):
            raise ValueError(
                "replay requires daily-report-responses/0.3 with a plain summary string"
            )
        self.responses = responses
        self.calls = []

    def group(self, chapter, cards):
        self.calls.append((chapter, [c["card_id"] for c in cards]))
        return GroupReply.model_validate(self.responses["groups"][chapter], strict=True)

    def summarize(self, entries):
        return self.responses["summary"]
