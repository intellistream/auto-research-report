"""Issue-directed, card-bound evidence lookup with a shared T3 budget.

Only tool results can create evidence. A found outcome means new source material,
not that a claim is supported; the next review decides that. Lookup failures are
errors, never successful empty searches. T5 has no as_of yet: its adapter checks
fixed-version metadata before reading historical HTML and fails closed on dates.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import asdict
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
    card_paper,
    card_pull_request,
)

Card = EvidenceCard | EvidenceCardV2
SYSTEM_PROMPT = (Path(__file__).with_name("prompts") / "search_system.md").read_text("utf-8")
_PR_TOOLS = ("pr_body", "pr_files", "pr_review_comments", "pr_issue_comments", "linked_issues")
_PAPER_TOOLS = ("paper_meta", "paper_tables", "paper_sections", "search_in_paper")
_TABLE_NUMBER = re.compile(r"\btable\s*(\d+)\b|第\s*(\d+)\s*(?:张)?表", re.I)
_PAPER_GENERAL_READ_CHARACTERS = 16000


def _table_numbers(hint: str) -> list[int]:
    return list(dict.fromkeys(n for a, b in _TABLE_NUMBER.findall(hint) if (n := int(a or b)) > 0))


def _paper_table_priority(item: EvidenceItem) -> int:
    summary = " ".join(item.text.splitlines()[:2])
    if re.search(
        r"\b(?:ablation|hyper[ -]?parameters?|dataset|specifications?|notations?)\b", summary, re.I
    ):
        return 3
    if re.search(
        r"\b(?:inference|end[- ]to[- ]end|run[ -]?time)\b.*\b(?:speed\w*|time|latenc\w*|throughput)\b"
        r"|\b(?:speed\w*|time|latenc\w*|throughput)\b.*\binference\b",
        summary,
        re.I,
    ):
        return 0
    if re.search(
        r"\b(?:performance|results?|latenc\w*|throughput|speed\w*|accuracy|quality)\b",
        summary,
        re.I,
    ):
        return 1
    return 2


def _paper_section_priority(item: EvidenceItem) -> int:
    title = item.text[:75]
    if re.match(
        r"^[\d.]+\s+(?:end[- ]to[- ]end|experimental setup|"
        r"(?:training and )?inference overhead|latency analysis)",
        title,
        re.I,
    ):
        return 0
    if re.match(r"^[\d.]+\s+(?:\w+ )?(?:architecture|formulation)\b", title, re.I):
        return 1
    return 2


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
    pull = card_pull_request(card)
    if pull is not None:
        repository, number = pull
        return "pr", {"repo": repository, "number": number}
    if isinstance(card, EvidenceCard):
        paper = card_paper(card)
        if paper is None:
            return "unsupported", {}
        identifier, version = paper
        return "paper", {"arxiv_id": identifier, "version": int(version.removeprefix("v"))}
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
        # An explicit source name outranks words in the question: "pr_body,
        # recover the benchmark table" is not a request to inspect all code.
        if re.search(r"\bpr_body\b", hint):
            return ["pr_body"]
        if any(word in hint for word in ("pr_body", "正文", "opening body")):
            routes.append("pr_body")
        if any(word in hint for word in ("diff", "benchmark", "基准", "补丁")):
            routes.append("pr_files")
        if "review_comment" in hint:
            routes.append("pr_review_comments")
        elif "issue_comment" in hint:
            routes.append("pr_issue_comments")
        elif any(word in hint for word in ("comment", "discussion", "评论", "讨论")):
            routes.extend(("pr_issue_comments", "pr_review_comments"))
    elif kind == "paper":
        if any(word in hint for word in ("table", "表", "实验", "experiment", "benchmark")):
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
        max_evidence_chars_per_round: int = 24000,
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        api_key: str | None = None,
        github_client: httpx.Client | None = None,
        github_body_observation: github.PRBodyObservation | None = None,
        arxiv_client: arxiv.ArxivClient | None = None,
    ):
        if type(max_tool_calls_per_round) is not int or max_tool_calls_per_round < 1:
            raise ValueError("max_tool_calls_per_round must be positive")
        if type(max_evidence_chars_per_round) is not int or max_evidence_chars_per_round < 1:
            raise ValueError("max_evidence_chars_per_round must be positive")
        if as_of is not None and (as_of.tzinfo is None or as_of.utcoffset() is None):
            raise ValueError("as_of must be timezone-aware")
        self.config, self.budget = config, budget
        self.trace = trace if trace is not None else Trace()
        self.as_of, self.max_tool_calls_per_round = as_of, max_tool_calls_per_round
        self.max_evidence_chars_per_round = max_evidence_chars_per_round
        self.client, self.transport, self.api_key = client, transport, api_key
        self.github_client, self.arxiv_client = github_client, arxiv_client
        self.github_body_observation = github_body_observation
        self._owns_arxiv = arxiv_client is None
        self._round_calls: dict[int, int] = {}
        self._round_material_chars: dict[int, dict[str, int]] = {}
        self._paper_dates: dict[tuple, bool] = {}
        # One agent belongs to one card run. Cache successful observations, including
        # empty/filtered reads, so another review round cannot pay for the same read.
        self._lookup_cache: dict[tuple, tuple[list[EvidenceItem], dict]] = {}
        self._last_coverage: dict = {}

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
            if name == "pr_body" and self.github_body_observation is not None:
                observation = self.github_body_observation
                item = observation.item_for(**identity, as_of=self.as_of, retrieved_round=round)
                self._last_coverage = {
                    "requests": 0,
                    "source": "supplied_graphql_body_observation",
                    "observation_sha256": observation.fingerprint,
                    "body_last_edited_at": observation.last_edited_at.isoformat()
                    if observation.last_edited_at
                    else None,
                    "captured_at": observation.captured_at.isoformat(),
                    "filtered_bodies": int(item is None),
                    "notes": [
                        "Body-specific edit time; does not establish PR head or benchmark revision."
                    ],
                }
                return [item] if item is not None else []
            remaining = self.budget.remaining_seconds
            self.budget.check()
            report = github.RetrievalReport()
            items = getattr(github, name)(
                **identity,
                **({"max_patch_chars": 6000, "path_filter": query} if name == "pr_files" else {}),
                retrieved_round=round,
                as_of=self.as_of,
                client=self.github_client,
                report=report,
                budget=github.GitHubBudget(
                    max_elapsed_seconds=remaining, timeout_seconds=min(10, remaining)
                ),
            )
            self._last_coverage = asdict(report)
            return items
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
        if name in {"paper_tables", "paper_sections"} and query:
            numbers = _table_numbers(query)
            if numbers:
                args["table_numbers"] = numbers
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
        if any(not i.needs_evidence for i in issues):
            raise ValueError("Search accepts evidence_gap or condition_missing for conditions")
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
        observations = []

        def remaining():
            return self.max_tool_calls_per_round - self._round_calls.get(round, 0)

        registry = _Registry(remaining)
        round_sizes = self._round_material_chars.setdefault(round, {})

        def invoke(name, issue_ids, query=None):
            if name in {"paper_tables", "paper_sections"}:
                hint = query or " ".join(
                    i.search_hint or "" for i in issues if i.issue_id in issue_ids
                )
                numbers = _table_numbers(hint)
                query = " ".join(f"Table {n}" for n in sorted(numbers)) or None
            self._round_calls[round] = self._round_calls.get(round, 0) + 1
            if (name, query) in cache:
                accepted = cache[name, query]
                for issue_id in issue_ids:
                    matches[issue_id] = list(dict.fromkeys([*matches[issue_id], *accepted]))
                return {"already_inspected": True, "item_ids": accepted}
            key = (kind, tuple(sorted(identity.items())), self.as_of, name, query)
            try:
                if key in self._lookup_cache:
                    items, coverage = self._lookup_cache[key]
                    route = "cached"
                else:
                    self._last_coverage = {}
                    items = self._read(kind, identity, name, round, query)
                    coverage = self._last_coverage
                    self._lookup_cache[key] = (items, coverage)
                    route = (
                        "observation"
                        if coverage.get("source") == "supplied_graphql_body_observation"
                        else "network"
                    )
            except (github.EvidenceBudgetExceeded, arxiv.ArxivBudgetExceeded):
                registry.budget_error = BudgetExceeded("lookup", self.budget.used)
                raise registry.budget_error from None
            except BudgetExceeded as error:
                registry.budget_error = error
                raise
            self.trace.record(
                kind="search_coverage",
                role="search",
                card_id=card.card_id,
                round=round,
                tool=name,
                route=route,
                issue_ids=issue_ids,
                returned_items=len(items),
                coverage=coverage,
            )
            observations.append(
                {"tool": name, "coverage": coverage, "returned_items": len(items), "route": route}
            )
            accepted = []
            omitted = 0
            char_limit = self.max_evidence_chars_per_round
            if kind == "paper" and query is None:
                # The same material goes through analysis and independent review.
                # Broad reads share a smaller pool so those two calls fit the
                # existing card token budget. Named table reads use the full cap.
                char_limit = min(char_limit, _PAPER_GENERAL_READ_CHARACTERS)
            if name == "paper_tables" and query is None:
                # Leave room for the experiment prose and setup when doing a
                # general read. A named table can use the whole remaining budget.
                char_limit = max(1, char_limit // 2)
                items = sorted(items, key=_paper_table_priority)
            if name == "paper_sections" and query is None:
                items = sorted(items, key=_paper_section_priority)
            for item in items:
                item = EvidenceItem.model_validate(item.model_dump())
                if arxiv.is_unavailable(item):
                    observations[-1].setdefault("unavailable", []).append(item.text)
                    self.trace.record(
                        kind="search_unavailable",
                        card_id=card.card_id,
                        tool=name,
                        locator=item.locator,
                        reason=item.text,
                    )
                    continue
                current = by_locator.get(item.locator)
                if current is not None and current == item:
                    continue
                used_chars = sum(round_sizes.values())
                previous_chars = round_sizes.get(item.locator, 0)
                if used_chars - previous_chars + len(item.text) > char_limit:
                    omitted += 1
                    continue  # Keep whole tables/notes; never create a misleading cut row.
                if current is not None:
                    action, merged, conflict = merge_same_locator(current, item)
                    if action == UPGRADE:
                        # The delivered prefix can be completed in place; the identity
                        # and locator stay, so quotes written against it remain valid.
                        merged = merged.model_copy(update={"retrieved_round": round})
                        by_locator[item.locator] = new[item.locator] = merged
                        round_sizes[item.locator] = len(merged.text)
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
                round_sizes[item.locator] = len(stored.text)
                accepted.append(stored.item_id)
            accepted = list(dict.fromkeys(accepted))
            if omitted:
                observations[-1]["omitted_by_context_budget"] = omitted
                self.trace.record(
                    kind="search_context_limit",
                    role="search",
                    card_id=card.card_id,
                    round=round,
                    tool=name,
                    omitted_items=omitted,
                    reason="Whole requested evidence exceeds the remaining round character budget",
                    max_chars=self.max_evidence_chars_per_round,
                )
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
            if name == "pr_files":
                properties["path_filter"] = {"type": "string", "minLength": 1, "maxLength": 200}
            if name in {"paper_tables", "paper_sections"}:
                properties["table_numbers"] = {
                    "type": "array",
                    "minItems": 1,
                    "items": {"type": "integer", "minimum": 1},
                }
            registry.register(
                name,
                {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                    "additionalProperties": False,
                },
                lambda issue_ids,
                query=None,
                path_filter=None,
                table_numbers=None,
                name=name: invoke(
                    name,
                    issue_ids,
                    path_filter
                    if name == "pr_files"
                    else " ".join(f"Table {n}" for n in table_numbers)
                    if table_numbers
                    else query,
                ),
                allowed_domains=("github.com", "api.github.com")
                if kind == "pr"
                else arxiv.ALLOWED_DOMAINS,
                description=f"Read {name} for the fixed card origin and report cutoff. "
                "issue_ids identifies the supplied gaps this read addresses.",
            )

        def deterministic(name, issue_ids, query=None):
            if (name, query) in cache:
                for issue_id in issue_ids:
                    matches[issue_id] = list(
                        dict.fromkeys([*matches[issue_id], *cache[name, query]])
                    )
                return
            if remaining() <= 0:
                return
            self.budget.before_tool()
            status = "error"
            try:
                invoke(name, issue_ids, query)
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
            if kind == "pr" and any(
                item.source_type == "pr_body" and item.truncated for item in card.evidence_items
            ):
                deterministic("pr_body", list(matches))
            # This preflight is an explicitly charged tool call, not a hidden fourth call.
            if kind == "paper" and self.as_of is not None:
                key = (identity["arxiv_id"], identity["version"], self.as_of)
                if key not in self._paper_dates:
                    deterministic("paper_meta", [])
            routes = {}
            for issue in issues:
                hint = issue.search_hint or ""
                numbers = sorted(_table_numbers(hint)) if kind == "paper" else []
                query = " ".join(f"Table {n}" for n in numbers) or None
                for name in _route(kind, hint):
                    key = (name, query if name in {"paper_tables", "paper_sections"} else None)
                    routes.setdefault(key, []).append(issue.issue_id)
            # Reading the same section list for "find model" and "find baseline"
            # consumes a bounded tool slot and leaves the second issue with no new
            # locator. Share the single read, then let review check both conditions.
            for (name, query), issue_ids in sorted(routes.items(), key=lambda x: x[0][1] is None):
                deterministic(name, issue_ids, query)
            # A nonempty file list/comment is not an answer to an experiment gap.
            # Let the planner inspect what was returned before deciding to stop.
            # A verified prefix->full-body upgrade completes an explicit body-read
            # task mechanically. It does not settle the claim: Review still does.
            body_completed = any(
                previous.source_type == "pr_body"
                and previous.truncated
                and previous.locator in new
                and not new[previous.locator].truncated
                for previous in card.evidence_items
            )
            pending = [
                i
                for i in issues
                if not (
                    body_completed
                    and matches[i.issue_id]
                    and _route(kind, i.search_hint or "") == ["pr_body"]
                )
            ]
            if len(pending) != len(issues):
                self.trace.record(
                    kind="search_plan",
                    role="search",
                    card_id=card.card_id,
                    round=round,
                    status="requested_body_completed",
                )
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
                                        mode="json",
                                        exclude={
                                            "review_history": True,
                                            "revision_notes": True,
                                            "event": {"body"},
                                            "analysis": {"evidence_quotes"},
                                            "sources": True,
                                            "evidence": True,
                                            "evidence_items": True,
                                        },
                                    ),
                                    "issues": [i.model_dump(mode="json") for i in pending],
                                    "evidence_items": [
                                        i.model_dump(mode="json") for i in by_locator.values()
                                    ],
                                    "attempted_tools": [name for name, _ in cache],
                                    "lookup_coverage": observations,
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
