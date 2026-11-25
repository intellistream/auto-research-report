"""Explicit editorial entry point; never changes default report acceptance."""

import hashlib
import json
import sys
from dataclasses import replace
from pathlib import Path

from pydantic import Field

from sage_vllm_daily.agents import AgentHarness, Budget, LLMClient, RoleConfig, Trace
from sage_vllm_daily.agents.editorial import EditorialAgent
from sage_vllm_daily.config import REPORT_BACKENDS, ModelConfig
from sage_vllm_daily.editorial.presentation import reading_view
from sage_vllm_daily.editorial.render import render_document
from sage_vllm_daily.schemas import Contract, EvidenceCard, EvidenceItem, NonEmptyText


class EditorialPacket(Contract):
    case_id: NonEmptyText
    title: NonEmptyText
    evidence_items: list[EvidenceItem] = Field(min_length=1)


class RecordedClient(LLMClient):
    """Retain sanitized HTTP bodies before budget or output validation can reject them."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.responses = []

    def complete(self, *args, **kwargs):
        # Scope the hook to this call, including when using a caller-owned client.
        hooks = self._client.event_hooks["response"]
        hook = self._record_response
        hooks.insert(0, hook)
        try:
            return super().complete(*args, **kwargs)
        finally:
            hooks.remove(hook)

    def _record_response(self, response):
        response.read()
        try:
            body = response.json()
        except ValueError:
            body = response.text
        self.responses.append(
            {"status_code": response.status_code, "body": self._clean_response(body)}
        )

    def _clean_response(self, value):
        import re

        value = self.trace.clean(value)
        if isinstance(value, dict):
            return {
                self._clean_response(key): self._clean_response(item) for key, item in value.items()
            }
        if isinstance(value, list):
            return [self._clean_response(item) for item in value]
        if isinstance(value, str):
            # Check escaped credentials even in truncated JSON or fenced content.
            decoded = re.sub(r"\\u([0-9a-fA-F]{4})", lambda match: chr(int(match[1], 16)), value)
            if self.trace.contains_secret(decoded):
                return "[redacted]"
            try:
                nested = json.loads(value)
            except ValueError:
                return value
            cleaned = self._clean_response(nested)
            if cleaned != nested:
                return json.dumps(cleaned, ensure_ascii=False)
        return value


def read_packet(data):
    if isinstance(data, dict) and "event" in data and "analysis" in data:
        card = EvidenceCard.model_validate(data)
        return EditorialPacket(
            case_id=card.card_id, title=card.event.title, evidence_items=card.evidence_items
        )
    return EditorialPacket.model_validate(data)


def implementation_fingerprints():
    """Capture the exact opt-in implementation, including uncommitted prompt edits."""
    package = Path(__file__).resolve().parents[1]
    paths = [
        *sorted((package / "editorial").glob("*.py")),
        package / "agents" / "editorial.py",
        package / "agents" / "editorial_claims.py",
        package / "agents" / "harness.py",
        package / "contracts" / "editorial.py",
        package / "contracts" / "editorial_claims.py",
        package / "contracts" / "editorial_facts.py",
        package / "contracts" / "tables.py",
        *sorted((package / "agents" / "prompts").glob("editorial_*.md")),
    ]
    return {
        path.relative_to(package).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in paths
    }


def add_editorial_command(commands):
    command = commands.add_parser(
        "write-entry", help="Write one source-bound entry; always requires semantic review"
    )
    command.add_argument(
        "--input",
        type=Path,
        required=True,
        help="EvidenceCard with attachments or EditorialPacket JSON",
    )
    command.add_argument(
        "--output",
        type=Path,
        required=True,
        help="A new directory for all inputs, attempts and draft",
    )
    command.add_argument("--backend", choices=REPORT_BACKENDS)
    command.add_argument("--max-tokens", type=int, default=36000)
    command.add_argument("--max-seconds", type=int, default=150)
    command.add_argument("--max-groups", type=int, default=4)
    command.add_argument("--max-patches", type=int, default=3)


def run_editorial_command(args):
    try:
        if min(args.max_tokens, args.max_seconds, args.max_groups) <= 0 or args.max_patches < 0:
            raise ValueError("Invalid editorial budget")
        if args.output.exists():
            raise ValueError("Editorial output already exists")
        source = args.input.read_bytes()
        packet = read_packet(json.loads(source))
        config = replace(ModelConfig.for_report(args.backend), max_tokens=3200)
    except Exception:
        print("Editorial input/configuration invalid; no output written.", file=sys.stderr)
        return 2
    args.output.mkdir(parents=True, exist_ok=False)
    trace = Trace()
    budget = Budget(
        packet.case_id, max_tokens=args.max_tokens, max_tool_calls=0, max_seconds=args.max_seconds
    )

    def save(name, value):
        (args.output / name).write_text(
            json.dumps(trace.clean(value), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    save("input.json", packet.model_dump(mode="json"))
    save(
        "run.json",
        {
            "input_sha256": hashlib.sha256(source).hexdigest(),
            "model": config.model,
            "implementation_sha256": implementation_fingerprints(),
            "temperature": 0.1,
            "review_temperature": 0,
            "top_p": 0.8,
            "max_response_tokens": 3200,
            "budget": {
                "tokens": args.max_tokens,
                "seconds": args.max_seconds,
                "groups": args.max_groups,
                "patches": args.max_patches,
            },
            "json_retries": 0,
            "json_object": True,
            "review_status": "needs_review",
        },
    )
    editor = None
    client = None
    try:
        with RecordedClient(
            config,
            trace=trace,
            roles={
                "research": RoleConfig(
                    temperature=0.1, top_p=0.8, max_tokens=3200, json_object=True
                ),
                "review": RoleConfig(temperature=0, top_p=0.8, max_tokens=3200, json_object=True),
            },
        ) as client:
            editor = EditorialAgent(
                AgentHarness(client, max_retries=0),
                budget,
                max_groups=args.max_groups,
                max_patches=args.max_patches,
            )
            result = editor.write(packet.case_id, packet.title, packet.evidence_items)
        save(
            "result.json",
            {**result.model_dump(mode="json"), "structural_pass": result.structural_pass},
        )
        if result.document.fields:
            (args.output / "draft.md").write_text(
                render_document(result.title, result.document, result.catalog), encoding="utf-8"
            )
            # An additional reading layout; the bound audit draft remains intact.
            view = reading_view(result)
            (args.output / "reading-draft.md").write_text(view.markdown, encoding="utf-8")
            save("presentation.json", view.audit)
        print(
            f"Editorial artifacts saved: {args.output}; structural_pass={result.structural_pass}; needs_semantic_review"
        )
        return 0 if result.structural_pass else 2
    except Exception as exc:
        save(
            "failure.json",
            {"type": type(exc).__name__, "attempts": editor.attempts if editor else []},
        )
        print("Editorial execution failed; inspect local failure records.", file=sys.stderr)
        return 2
    finally:
        if client is not None:
            save("raw-responses.json", client.responses)
        save("usage.json", budget.used)
        save("trace.json", trace.records)
