"""Issue-directed, card-bound evidence lookup with a shared T3 budget.

Only tool results can create evidence. A found outcome means new source material,
not that a claim is supported; the next review decides that. Lookup failures are
errors, never successful empty searches. T5 has no as_of yet: its adapter checks
fixed-version metadata before reading historical HTML and fails closed on dates.
"""

import json
import re
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Literal

import httpx

from sage_vllm_daily.agents import (
    Budget,
    BudgetExceeded,
    LLMClient,
    StepLimitExceeded,
    ToolError,
    ToolRegistry,
    Trace,
    run_tool_loop,
)
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.evidence_upgrade import CONFLICT, UPGRADE, merge_same_locator
from sage_vllm_daily.lookup import arxiv, github
from sage_vllm_daily.schemas import (
    Contract,
    EvidenceCard,
    EvidenceCardV2,
    EvidenceItem,
    ReviewIssue,
    SearchOutcome,
)

Card = EvidenceCard | EvidenceCardV2
SYSTEM_PROMPT = (Path(__file__).with_name("prompts") / "search_system.md").read_text("utf-8")
_PR_TOOLS = ("pr_files", "pr_review_comments", "pr_issue_comments", "linked_issues")
_PAPER_TOOLS = ("paper_meta", "paper_tables", "paper_sections", "search_in_paper")


class _Finished(Contract):
    done: Literal[True]


class _RoundLimit(StepLimitExceeded):
    pass


class _Registry(ToolRegistry):
    def __init__(self, remaining):
        super().__init__()
        self.remaining = remaining
        self.budget_error = None

    def call(self, name, args):
        try:
            return super().call(name, args)
        except ToolError:
            if self.budget_error is not None:
                raise self.budget_error from None
            raise

    def validate(self, name, args):
        super().validate(name, args)
        # T3 validates again immediately before charging each native batch call.
        if self.remaining() <= 0:
            raise _RoundLimit("Search round tool limit reached")


def _origin(card: Card) -> tuple[str, dict]:
    if isinstance(card, EvidenceCard):
        return "pr", {"repo": card.event.repository, "number": card.event.pr_number}
    if card.origin.kind == "github_pr":
        return "pr", {"repo": card.origin.repository, "number": card.origin.pr_number}
    if card.origin.kind == "paper":
        # Do not infer an identity/version from untrusted source links or hints.
        identifier = card.origin.identifier.removeprefix("arXiv:").strip()
        version = card.origin.version.removeprefix("v")
        if not re.fullmatch(r"[1-9]\d*", version):
            raise ValueError("Search requires an explicit arXiv version")
        suffix = re.search(r"v([1-9]\d*)$", identifier)
        if suffix and suffix[1] != version:
            raise ValueError("Conflicting arXiv versions")
        return "paper", {"arxiv_id": identifier, "version": int(version)}
    return "unsupported", {}


def _route(kind: str, hint: str) -> list[str]:
    hint = hint.casefold()
    routes = []
    if kind == "pr":
        if any(word in hint for word in ("diff", "benchmark", "基准", "补丁")):
            routes.append("pr_files")
        if "review_comment" in hint:
            routes.append("pr_review_comments")
        elif "issue_comment" in hint:
            routes.append("pr_issue_comments")
        elif any(word in hint for word in ("comment", "discussion", "评论", "讨论")):
            routes.extend(("pr_issue_comments", "pr_review_comments"))
    elif kind == "paper":
        if any(word in hint for word in ("table", "表格", "实验", "experiment", "benchmark")):
            routes.append("paper_tables")
        if any(word in hint for word in ("section", "实验", "experiment", "章节", "方法")):
            routes.append("paper_sections")
        if any(word in hint for word in ("abstract", "摘要", "metadata")):
            routes.append("paper_meta")
    return routes


class SearchAgent:
    """T6 Searcher. Reuse one instance/Budget per card across review rounds.

    Inject lookup clients and an LLM transport for offline tests. Injected clients
    remain caller-owned; an internally created arXiv client closes with the agent.
    as_of is inclusive; a half-open report window should pass end - 1 microsecond.
    """

    def __init__(
        self,
        config: ModelConfig,
        *,
        budget: Budget,
        trace: Trace | None = None,
        as_of: datetime | None = None,
        max_tool_calls_per_round: int = 3,
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        api_key: str | None = None,
        github_client: httpx.Client | None = None,
        arxiv_client: arxiv.ArxivClient | None = None,
    ):
        if type(max_tool_calls_per_round) is not int or max_tool_calls_per_round < 1:
            raise ValueError("max_tool_calls_per_round must be positive")
        if as_of is not None and (as_of.tzinfo is None or as_of.utcoffset() is None):
            raise ValueError("as_of must be timezone-aware")
        self.config, self.budget = config, budget
        self.trace = trace if trace is not None else Trace()
        self.as_of, self.max_tool_calls_per_round = as_of, max_tool_calls_per_round
        self.client, self.transport, self.api_key = client, transport, api_key
        self.github_client, self.arxiv_client = github_client, arxiv_client
        self._owns_arxiv = arxiv_client is None
        self._round_calls: dict[int, int] = {}
        self._paper_dates: dict[tuple, bool] = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self._owns_arxiv and self.arxiv_client is not None:
            self.arxiv_client.close()
            self.arxiv_client = None

    def _read(self, kind, identity, name, round, query=None):
        if kind == "pr":
            remaining = self.budget.remaining_seconds
            self.budget.check()
            return getattr(github, name)(
                **identity,
                **({"max_patch_chars": 6000} if name == "pr_files" else {}),
                retrieved_round=round,
                as_of=self.as_of,
                client=self.github_client,
                budget=github.GitHubBudget(
                    max_elapsed_seconds=remaining, timeout_seconds=min(10, remaining)
                ),
            )
        return self._read_paper(identity, name, round, query=query, as_of=self.as_of)

    def _read_paper(self, identity, name, round, *, query, as_of):
        key = (identity["arxiv_id"], identity["version"], as_of)
        if name != "paper_meta" and as_of is not None and not self._paper_dates.get(key):
            return []
        if self.arxiv_client is None:
            self.budget.check()
            self.arxiv_client = arxiv.ArxivClient(
                config=arxiv.ArxivConfig(max_seconds=self.budget.remaining_seconds)
            )
        args = dict(identity)
        if name == "paper_meta":
            # Pin the metadata too; never resolve the latest version for historical runs.
            base = re.sub(r"v[1-9]\d*$", "", args["arxiv_id"])
            args = {"arxiv_id": f"{base}v{args['version']}"}
        if name == "search_in_paper":
            args["query"] = query
        items = getattr(arxiv, name)(**args, client=self.arxiv_client, retrieved_round=round)
        if name == "paper_meta" and as_of is not None:
            valid = bool(items)
            for item in items:
                dates = []
                # T5's trusted envelope precedes arbitrary abstract text.
                for line in item.text.splitlines()[:4]:
                    if line.startswith(("Submitted: ", "Updated: ")):
                        try:
                            dates.append(datetime.fromisoformat(line.split(": ", 1)[1]))
                        except ValueError:
                            valid = False
                valid &= len(dates) == 2 and all(
                    value.tzinfo is not None and value <= as_of for value in dates
                )
            self._paper_dates[key] = valid
            if not valid:
                return []
        return items

    def search(
        self, card: Card, issues: Sequence[ReviewIssue], round: int
    ) -> tuple[list[EvidenceItem], list[SearchOutcome]]:
        if card.card_id != self.budget.card_id:
            raise ValueError("Search budget belongs to another card")
        if type(round) is not int or round < card.round:
            raise ValueError("Search round must not precede the card round")
        if any(i.card_id != card.card_id or i.target != "search" for i in issues):
            raise ValueError("Search requires this card's target=search issues")
        if len({i.issue_id for i in issues}) != len(issues):
            raise ValueError("Duplicate search issue IDs")
        self.budget.round = round
        self.budget.check()
        kind, identity = _origin(card)
        new: dict[str, EvidenceItem] = {}
        by_locator = {item.locator: item for item in card.evidence_items}
        ids = {item.item_id: item.locator for item in card.evidence_items}
        matches = {issue.issue_id: [] for issue in issues}
        cache = {}

        def remaining():
            return self.max_tool_calls_per_round - self._round_calls.get(round, 0)

        registry = _Registry(remaining)

        def invoke(name, issue_ids, query=None):
            self._round_calls[round] = self._round_calls.get(round, 0) + 1
            try:
                items = self._read(kind, identity, name, round, query)
            except (github.EvidenceBudgetExceeded, arxiv.ArxivBudgetExceeded):
                registry.budget_error = BudgetExceeded("lookup", self.budget.used)
                raise registry.budget_error from None
            except BudgetExceeded as error:
                registry.budget_error = error
                raise
            accepted = []
            for item in items:
                item = EvidenceItem.model_validate(item.model_dump())
                if arxiv.is_unavailable(item):
                    continue
                current = by_locator.get(item.locator)
                if current is not None:
                    action, merged, conflict = merge_same_locator(current, item)
                    if action == UPGRADE:
                        # The delivered prefix can be completed in place; the identity
                        # and locator stay, so quotes written against it remain valid.
                        merged = merged.model_copy(update={"retrieved_round": round})
                        by_locator[item.locator] = new[item.locator] = merged
                        accepted.append(merged.item_id)
                    elif action == CONFLICT:
                        self.trace.record(
                            node="SearchAgent",
                            event="evidence_conflict",
                            locator=item.locator,
                            reason=conflict,
                        )
                    continue
                if item.item_id in ids and ids[item.item_id] != item.locator:
                    raise ValueError("Evidence ID reused for another locator")
                ids[item.item_id] = item.locator
                stored = item.model_copy(update={"retrieved_round": round})
                new[item.locator] = by_locator[item.locator] = stored
                accepted.append(stored.item_id)
            accepted = list(dict.fromkeys(accepted))
            for issue_id in issue_ids:
                matches[issue_id] = list(dict.fromkeys([*matches[issue_id], *accepted]))
            cache[(name, query)] = accepted
            return [
                item.model_dump(mode="json") for item in new.values() if item.item_id in accepted
            ]

        names = _PR_TOOLS if kind == "pr" else _PAPER_TOOLS if kind == "paper" else ()
        for name in names:
            properties = {
                "issue_ids": {
                    "type": "array",
                    "minItems": 1,
                    "uniqueItems": True,
                    "items": {"type": "string", "enum": list(matches)},
                }
            }
            required = ["issue_ids"]
            if name == "search_in_paper":
                properties["query"] = {"type": "string", "minLength": 1, "maxLength": 200}
                required.append("query")
            registry.register(
                name,
                {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                    "additionalProperties": False,
                },
                lambda issue_ids, query=None, name=name: invoke(name, issue_ids, query),
                allowed_domains=("github.com", "api.github.com")
                if kind == "pr"
                else arxiv.ALLOWED_DOMAINS,
                description=f"Read {name} for the fixed card origin and report cutoff. "
                "issue_ids identifies the supplied gaps this read addresses.",
            )

        def deterministic(name, issue_ids):
            if (name, None) in cache:
                for issue_id in issue_ids:
                    matches[issue_id] = list(
                        dict.fromkeys([*matches[issue_id], *cache[name, None]])
                    )
                return
            if remaining() <= 0:
                return
            self.budget.before_tool()
            status = "error"
            try:
                invoke(name, issue_ids)
                self.budget.check()
                status = "ok"
            finally:
                self.trace.record(
                    kind="tool",
                    role="search",
                    card_id=card.card_id,
                    round=round,
                    tool=name,
                    route="deterministic",
                    status=status,
                )

        if issues and names:
            # This preflight is an explicitly charged tool call, not a hidden fourth call.
            if kind == "paper" and self.as_of is not None:
                key = (identity["arxiv_id"], identity["version"], self.as_of)
                if key not in self._paper_dates:
                    deterministic("paper_meta", [])
            for issue in issues:
                for name in _route(kind, issue.search_hint or ""):
                    deterministic(name, [issue.issue_id])
            pending = [issue for issue in issues if not matches[issue.issue_id]]
            historical_paper_blocked = (
                kind == "paper"
                and self.as_of is not None
                and not self._paper_dates.get(
                    (identity["arxiv_id"], identity["version"], self.as_of)
                )
            )
            if pending and remaining() > 0 and not historical_paper_blocked:
                self.budget.check()
                with LLMClient(
                    self.config,
                    client=self.client,
                    transport=self.transport,
                    api_key=self.api_key,
                    trace=self.trace,
                ) as connection:
                    try:
                        run_tool_loop(
                            "search",
                            SYSTEM_PROMPT,
                            json.dumps(
                                {
                                    "card": card.model_dump(
                                        mode="json", exclude={"review_history", "revision_notes"}
                                    ),
                                    "issues": [i.model_dump(mode="json") for i in pending],
                                    "remaining_tool_calls": remaining(),
                                },
                                ensure_ascii=False,
                            ),
                            registry,
                            _Finished,
                            self.budget,
                            remaining() + 3,
                            client=connection,
                        )
                    except StepLimitExceeded:
                        # Keep real tool evidence even if the model does not finish.
                        self.trace.record(
                            kind="search_limit",
                            role="search",
                            card_id=card.card_id,
                            round=round,
                            status="round_limit",
                        )
        self.budget.check()
        outcomes = [
            SearchOutcome(
                issue_id=i.issue_id,
                found=bool(matches[i.issue_id]),
                new_item_ids=matches[i.issue_id],
            )
            for i in issues
        ]
        for outcome in outcomes:
            self.trace.record(
                kind="search_outcome",
                role="search",
                card_id=card.card_id,
                round=round,
                **outcome.model_dump(),
            )
        return list(new.values()), outcomes
