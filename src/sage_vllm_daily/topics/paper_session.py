"""Independent literature search, full-text reading and review, stepped by SAGE."""

import json
from collections import deque
from copy import deepcopy
from hashlib import sha256

import httpx

from sage_vllm_daily.agents.harness import HarnessError, run_structured
from sage_vllm_daily.config import research_review_model

from .paper_fulltext import fetch_full_text
from .paper_reading import (
    CARD_PROMPT,
    CHUNK_PROMPT,
    FINDING_PROMPT,
    PAPER_REVIEW_PROMPT,
    PAPER_REVISION_PROMPT,
    FocusedChunkNotes,
    PaperCardDraft,
    PaperCardReview,
    PaperFindingText,
    evidence_catalog,
    make_reading_chunks,
    normalize_focused_notes,
    reading_evidence,
    resolve_card_draft,
    validate_finding_text,
)
from .paper_search import PaperTriageError, plan_paper_search, search_papers, triage_papers
from .verification import CitationError, Deadline, ResearchDeadline, failure_diagnostic

PAPER_ACTIONS = frozenset(
    {
        "plan_paper_search",
        "search_recent_papers",
        "search_background_papers",
        "triage_papers",
        "assess_paper_coverage",
        "plan_paper_supplement",
        "fetch_paper_supplement",
        "select_paper_full_texts",
        "fetch_paper_full_text",
        "read_paper_chunk",
        "assemble_paper_card",
        "draft_paper_finding",
        "review_paper_card",
        "route_paper_card",
        "revise_paper_card",
        "finish_papers",
    }
)
PAPER_SECONDS = 480
MAX_PAPER_SUPPLEMENTS = 2
MAX_FULL_TEXTS = 2


class PaperSession:
    """No action calls another action; the native graph owns every re-entry."""

    enabled = True

    def __init__(self, workflow, deadline):
        self.workflow = workflow
        self.deadline = Deadline(max(0.001, min(PAPER_SECONDS, deadline.remaining)))
        self.deadline.expires = min(self.deadline.expires, deadline.expires)
        self.next_action = "plan_paper_search"
        self.papers = []
        self.coverage = {
            "status": "unavailable",
            "recentWindow": {
                "start": workflow.start.isoformat(),
                "end": workflow.end.isoformat(),
            },
            "queries": [],
            "supplementRounds": [],
            "decisions": [],
            "diagnostics": [],
            "maxFullTexts": MAX_FULL_TEXTS,
        }
        self.review_receipt = {"status": "unavailable", "checks": [], "readChunks": []}
        self.plan = {}
        self._queues = {"recent": deque(), "background": deque()}
        self._supplements = deque()
        self._seen_queries = set()
        self._triaged_ids = set()
        self._triage_key = ()
        self._triage_tries = 0
        self._triage_deadline = None
        self._missing = []
        self._supplement_stopped = False
        self._selected = deque()
        self.current = None
        self._chunks = []
        self._chunk_index = 0
        self._chunk_notes = []
        self._chunk_tries = 0
        self._chunk_error = None
        self._card = self._review = None
        self._finding_queue = deque()
        self._finding_tries = 0
        self._finding_error = None
        self._issues = []
        self._revisions = self._assembly_tries = 0
        self._budgets = {}
        self._paper_fatal = False
        self._aborted = False
        self._aliases = {}
        self._last_request_hash = None

    def abort(self, reason):
        self.coverage["stopReason"] = str(reason)[:80]
        self._aborted = True
        self.next_action = "finish_papers"
        return self.next_action

    def step(self, action):
        if action not in PAPER_ACTIONS or action != self.next_action:
            raise ValueError("Paper action must match the pending SAGE action")
        try:
            if action not in {"finish_papers", "route_paper_card"}:
                self.deadline.check()
            following = getattr(self, "_" + action)()
        except (
            HarnessError,
            CitationError,
            PaperTriageError,
            ResearchDeadline,
            ValueError,
            httpx.HTTPError,
        ) as error:
            self.coverage["diagnostics"].append(failure_diagnostic(error, action))
            if action == "read_paper_chunk":
                message = (
                    str(error)
                    + " "
                    + json.dumps(getattr(error, "details", []), ensure_ascii=False)
                    + " Each finding needs a valid raw anchor; coveredBlockIds must cover every supplied block."
                )[:900]
                self._chunk_error = (
                    self.workflow.model.trace.clean(message) if self.workflow.model else message
                )
                self.review_receipt.setdefault("chunkFailures", []).append(
                    {
                        "sourceId": self.current["id"],
                        "chunk": self._chunk_index,
                        "errorType": type(error).__name__,
                    }
                )
            if action == "draft_paper_finding":
                message = (
                    str(error) + " " + json.dumps(getattr(error, "details", []), ensure_ascii=False)
                )[:900]
                self._finding_error = (
                    self.workflow.model.trace.clean(message) if self.workflow.model else message
                )
            if isinstance(error, ResearchDeadline) or not self.deadline.remaining:
                following = self.abort("deadline")
            elif action == "triage_papers" and self._triage_tries < 2:
                following = "triage_papers"
            elif action == "read_paper_chunk" and self._chunk_tries < 2:
                following = "read_paper_chunk"
            elif action == "draft_paper_finding" and self._finding_tries < 3:
                following = "draft_paper_finding"
            elif action == "draft_paper_finding":
                self._issues = ["结果句未通过原文绑定：" + self._finding_error]
                self._review = None
                self._paper_fatal = True
                following = "route_paper_card"
            elif action in {"assemble_paper_card", "review_paper_card", "revise_paper_card"}:
                message = (
                    str(error) + " " + json.dumps(getattr(error, "details", []), ensure_ascii=False)
                )[:900]
                if self.workflow.model is not None:
                    message = self.workflow.model.trace.clean(message)
                self._issues = ["本轮结构或证据绑定未通过：" + message]
                self._review = None
                self._paper_fatal |= action in {"review_paper_card", "revise_paper_card"}
                following = "route_paper_card"
            elif self.current is not None:
                self._paper_fatal = True
                following = "route_paper_card"
            else:
                following = self.abort("paper_stage_unavailable")
        self.next_action = following
        return following

    def _model(self, prompt, payload, schema, label, seconds, *, review=False):
        import json

        from sage_vllm_daily.agents.tools import untrusted_source

        model = self.workflow.model
        if model is None:
            raise HarnessError("Literature reading requires a configured model")
        if review:
            model = model.with_role_model("review", research_review_model(model.config))
        budget = self._budgets.setdefault(label, self.deadline.budget(label, seconds, 100000))
        result = run_structured(
            "review" if review else "research",
            prompt,
            untrusted_source(json.dumps(self._alias_input(payload), ensure_ascii=False), label),
            schema,
            budget,
            client=model,
            max_retries=0,
        ).model_dump()
        self._last_request_hash = next(
            (
                record.get("request_hash")
                for record in reversed(model.trace.records)
                if record.get("kind") == "llm"
            ),
            None,
        )
        return self._restore_ids(result)

    def _alias_input(self, value):
        """Short local labels reduce identifier copying errors without changing text."""
        reverse = {original: alias for alias, original in self._aliases.items()}
        if isinstance(value, list):
            return [self._alias_input(item) for item in value]
        if not isinstance(value, dict):
            return value
        return {
            key: reverse.get(item, item)
            if key in {"id", "blockId"} and isinstance(item, str)
            else [reverse.get(block_id, block_id) for block_id in item]
            if key == "coveredBlockIds"
            else self._alias_input(item)
            for key, item in value.items()
        }

    def _restore_ids(self, value):
        if isinstance(value, list):
            return [self._restore_ids(item) for item in value]
        if not isinstance(value, dict):
            return value
        return {
            key: self._aliases.get(item, item)
            if key == "blockId"
            else [self._aliases.get(block_id, block_id) for block_id in item]
            if key == "coveredBlockIds"
            else self._restore_ids(item)
            for key, item in value.items()
        }

    def _plan_paper_search(self):
        self.workflow._notify("searching")
        self.plan = plan_paper_search(self.workflow.query, self.workflow.model, self.deadline)
        self.coverage["planningStatus"] = self.plan.get("status", "complete")
        self.coverage["diagnostics"].extend(self.plan.get("diagnostics", []))
        for period in self._queues:
            key = "recentQueries" if period == "recent" else "backgroundQueries"
            self._queues[period].extend(self.plan.get(key, []))
        return "search_recent_papers"

    def _search_one(self, spec, period):
        papers, receipt = search_papers(
            self.workflow.client,
            spec,
            self.workflow.start,
            self.workflow.end,
            period,
            self.deadline,
        )
        self.coverage["queries"].append(receipt)
        self._seen_queries.add((period, repr(spec.get("groups"))))
        known = {paper["id"] for paper in self.papers}
        self.papers.extend(paper for paper in papers if paper["id"] not in known)

    def _search_recent_papers(self):
        queue = self._queues["recent"]
        if queue:
            self._search_one(queue.popleft(), "recent")
        return "search_recent_papers" if queue else "search_background_papers"

    def _search_background_papers(self):
        queue = self._queues["background"]
        if queue:
            self._search_one(queue.popleft(), "background")
        return "search_background_papers" if queue else "triage_papers"

    def _triage_papers(self):
        pending = [paper for paper in self.papers if paper["id"] not in self._triaged_ids][:6]
        if pending:
            key = tuple(paper["id"] for paper in pending)
            if key != self._triage_key:
                self._triage_key, self._triage_tries = key, 0
                self._triage_deadline = Deadline(max(0.001, min(50, self.deadline.remaining)))
                self._triage_deadline.expires = min(
                    self._triage_deadline.expires, self.deadline.expires
                )
            self._triage_tries += 1
            decisions = triage_papers(
                self.workflow.query, pending, self.workflow.model, self._triage_deadline
            )
            by_id = {row["sourceId"]: row for row in decisions}
            if len(by_id) != len(pending) or set(by_id) != {p["id"] for p in pending}:
                raise CitationError("Literature triage must cover every real candidate once")
            for paper in pending:
                paper["triage"] = by_id[paper["id"]]
                self._triaged_ids.add(paper["id"])
            self.coverage["decisions"].extend(decisions)
        return (
            "triage_papers"
            if any(p["id"] not in self._triaged_ids for p in self.papers)
            else "assess_paper_coverage"
        )

    def _accepted(self, period=None):
        return [
            paper
            for paper in self.papers
            if paper.get("triage", {}).get("relevance") in {"direct", "related"}
            and (period is None or paper["period"] == period)
        ]

    def _assess_paper_coverage(self):
        self._missing = [period for period in self._queues if not self._accepted(period)]
        if (
            self._missing
            and not self._supplement_stopped
            and len(self.coverage["supplementRounds"]) < MAX_PAPER_SUPPLEMENTS
        ):
            return "plan_paper_supplement"
        return "select_paper_full_texts"

    def _plan_paper_supplement(self):
        plan = plan_paper_search(
            self.workflow.query,
            self.workflow.model,
            self.deadline,
            previous_queries=self.coverage["queries"],
            issues=["独立论文覆盖不足：" + period for period in self._missing],
        )
        self.coverage["diagnostics"].extend(plan.get("diagnostics", []))
        for period in self._missing:
            key = "recentQueries" if period == "recent" else "backgroundQueries"
            for spec in plan.get(key, [])[:2]:
                if (period, repr(spec.get("groups"))) not in self._seen_queries:
                    self._supplements.append((period, spec))
        self.coverage["supplementRounds"].append(
            {
                "round": len(self.coverage["supplementRounds"]) + 1,
                "missingPeriods": list(self._missing),
                "planningStatus": plan.get("status", "complete"),
                "diagnostics": list(plan.get("diagnostics", [])),
                "queries": [],
            }
        )
        if not self._supplements:
            self._supplement_stopped = True
            return "select_paper_full_texts"
        return "fetch_paper_supplement"

    def _fetch_paper_supplement(self):
        self.workflow._notify("supplementing_" + str(len(self.coverage["supplementRounds"])))
        period, spec = self._supplements.popleft()
        self._search_one(spec, period)
        self.coverage["supplementRounds"][-1]["queries"].append(
            deepcopy(self.coverage["queries"][-1])
        )
        return "fetch_paper_supplement" if self._supplements else "triage_papers"

    def _select_paper_full_texts(self):
        chosen = []
        ranked = sorted(self._accepted(), key=lambda p: p["triage"].get("priority", 5))
        for period in ("recent", "background"):
            selected = next((paper for paper in ranked if paper["period"] == period), None)
            if selected:
                chosen.append(selected)
        chosen.extend(paper for paper in ranked if paper not in chosen)
        self._selected = deque(chosen[:MAX_FULL_TEXTS])
        self.coverage["selectedFullTextIds"] = [p["id"] for p in self._selected]
        return "fetch_paper_full_text" if self._selected else "finish_papers"

    def _fetch_paper_full_text(self):
        self.current = self._selected.popleft()
        self._chunks, self._chunk_notes = [], []
        self._chunk_index = self._chunk_tries = 0
        self._chunk_error = None
        self._card = self._review = None
        self._finding_queue = deque()
        self._finding_tries = 0
        self._finding_error = None
        self._issues = []
        self._revisions = self._assembly_tries = 0
        self._budgets = {}
        self._paper_fatal = False
        self.workflow._notify("synthesizing")
        fulltext = fetch_full_text(self.workflow.client, self.current, self.deadline)
        self.current["fullText"] = fulltext
        if (
            fulltext.get("status") != "available"
            or fulltext.get("coverage") != "complete"
            or not fulltext.get("identityVerified")
        ):
            self._paper_fatal = True
            return "route_paper_card"
        self._chunks = make_reading_chunks(fulltext)
        if not self._chunks:
            self._paper_fatal = True
            return "route_paper_card"
        self._aliases = {
            f"B{index + 1:03}": block["id"]
            for index, block in enumerate(
                block for chunk in self._chunks for block in chunk["blocks"]
            )
        }
        self.current["fullText"]["readingBlockAliases"] = dict(self._aliases)
        return "read_paper_chunk"

    def _read_paper_chunk(self):
        chunk = self._chunks[self._chunk_index]
        self._chunk_tries += 1
        notes = self._model(
            CHUNK_PROMPT,
            {
                "query": self.workflow.query,
                "paper": self._metadata(),
                "chunk": chunk,
                "validationCorrection": self._chunk_error,
            },
            FocusedChunkNotes,
            f"paper-chunk-{self._chunk_index}",
            55,
        )
        notes_format = "legacy-findings" if "findings" in notes else "focused-six-categories-v1"
        notes = normalize_focused_notes(notes, chunk)
        self._chunk_notes.append(notes)
        self.review_receipt["readChunks"].append(
            {
                "sourceId": self.current["id"],
                "chunk": self._chunk_index,
                "characters": chunk["characters"],
                "sha256": chunk["sha256"],
                "requestHash": self._last_request_hash,
                "blockIds": list(notes["coveredBlockIds"]),
                "notesFormat": notes_format,
                "noteCount": len(notes["findings"]),
            }
        )
        self._chunk_index += 1
        self._chunk_tries = 0
        self._chunk_error = None
        return (
            "read_paper_chunk" if self._chunk_index < len(self._chunks) else "assemble_paper_card"
        )

    def _metadata(self):
        return {
            key: self.current[key]
            for key in ("id", "title", "authors", "publishedAt", "period", "url")
            if key in self.current
        }

    def _card_payload(self):
        return {
            "query": self.workflow.query,
            "paper": self._metadata(),
            "readingScope": self._reading_scope(),
            "evidenceCatalog": evidence_catalog(self._chunk_notes, self._chunks),
            "previousCard": self._card,
            "issues": self._issues,
        }

    def _reading_scope(self):
        """Keep full-source access separate from the concise notes in this call."""
        fulltext = self.current.get("fullText", {})
        complete = (
            bool(self._chunks)
            and self._chunk_index == len(self._chunks)
            and len(self._chunk_notes) == len(self._chunks)
            and all(
                set(notes["coveredBlockIds"]) == {b["id"] for b in chunk["blocks"]}
                for notes, chunk in zip(self._chunk_notes, self._chunks, strict=True)
            )
        )
        return {
            "fullTextAcquisition": fulltext.get("status", "unavailable"),
            "identityVerified": bool(fulltext.get("identityVerified")),
            "sourceRawSha256": fulltext.get("rawSha256", fulltext.get("sha256")),
            "textCoverage": "complete"
            if complete
            else "partial"
            if self._chunk_notes
            else "not_read",
            "coverageBasis": "all_extracted_text_blocks",
            "readChunkCount": len(self._chunk_notes),
            "totalChunkCount": len(self._chunks),
            "readCharacters": sum(c["characters"] for c in self._chunks[: len(self._chunk_notes)]),
            "sourceCharacters": sum(c["characters"] for c in self._chunks),
            "readBlockCount": sum(len(n["coveredBlockIds"]) for n in self._chunk_notes),
            "totalBlockCount": sum(len(c["blocks"]) for c in self._chunks),
            "sections": list(
                dict.fromkeys(
                    b["section"]
                    for chunk in self._chunks
                    for b in chunk["blocks"]
                    if b.get("section")
                )
            ),
            "notesRepresentation": "representative_findings_after_chunk_reading",
            "visualReview": "not_performed",
        }

    def _assemble_paper_card(self):
        self._assembly_tries += 1
        draft = self._model(CARD_PROMPT, self._card_payload(), PaperCardDraft, "paper-card", 55)
        return self._bind_card_selection(draft)

    def _bind_card_selection(self, draft):
        catalog = evidence_catalog(self._chunk_notes, self._chunks)
        self._card = resolve_card_draft(draft, catalog, self._chunks)
        by_id = {entry["id"]: entry for entry in catalog}
        self._finding_queue = deque(
            (index, by_id[entry_id]) for index, entry_id in enumerate(draft["findingIds"])
        )
        self._finding_tries = 0
        self._finding_error = None
        self._review = None
        return "draft_paper_finding"

    def _draft_paper_finding(self):
        index, entry = self._finding_queue[0]
        self._finding_tries += 1
        block = next(
            block
            for chunk in self._chunks
            for block in chunk["blocks"]
            if block["id"] == entry["blockId"]
        )
        quote_start = (
            (entry["span"] - 1) * 400
            if entry.get("span") is not None
            else block["text"].index(entry["quote"])
        )
        context_start = max(0, quote_start - 400)
        context_end = min(len(block["text"]), quote_start + len(entry["quote"]) + 400)
        result = self._model(
            FINDING_PROMPT,
            {
                "evidence": entry,
                "sourceContext": {
                    "blockId": block["id"],
                    "start": context_start,
                    "end": context_end,
                    "text": block["text"][context_start:context_end],
                },
                "validationCorrection": self._finding_error,
            },
            PaperFindingText,
            f"paper-finding-{self._revisions}-{index}",
            55,
        )
        claim = validate_finding_text(result["claim"], entry)
        self._card["findings"][index]["claim"] = claim
        self.review_receipt.setdefault("draftedFindings", []).append(
            {
                "sourceId": self.current["id"],
                "revision": self._revisions,
                "finding": index,
                "evidenceId": entry["id"],
                "blockId": entry["blockId"],
                "quoteSha256": sha256(entry["quote"].encode("utf-8")).hexdigest(),
                "claimSha256": sha256(claim.encode("utf-8")).hexdigest(),
                "requestHash": self._last_request_hash,
            }
        )
        self._finding_queue.popleft()
        self._finding_tries = 0
        self._finding_error = None
        return "draft_paper_finding" if self._finding_queue else "review_paper_card"

    def _review_paper_card(self):
        self.workflow._notify("reviewing")
        by_id = {block["id"]: block for chunk in self._chunks for block in chunk["blocks"]}
        ids = {row["blockId"] for row in [*self._card["findings"], *self._card["support"]]}
        review = self._model(
            PAPER_REVIEW_PROMPT,
            {
                "query": self.workflow.query,
                "paper": self._metadata(),
                "readingScope": self._reading_scope(),
                "card": self._card,
                "evidence": [by_id[block_id] for block_id in sorted(ids)],
                "visualLimitations": self.current["fullText"].get("visualLimitations", []),
            },
            PaperCardReview,
            "paper-review-" + str(self._revisions),
            35,
            review=True,
        )
        review["approved"] &= all(
            review[key]
            for key in (
                "evidenceSupported",
                "mechanismExplained",
                "conditionsPreserved",
                "limitationsPreserved",
            )
        )
        review["approved"] &= not review["issues"]
        self._review = review
        self._issues = list(review["issues"])
        self.review_receipt["checks"].append(
            {"sourceId": self.current["id"], "revision": self._revisions, **deepcopy(review)}
        )
        return "route_paper_card"

    def _route_paper_card(self):
        if self.current is None:
            return "finish_papers"
        approved = bool(self._review and self._review["approved"])
        if approved:
            self.current["fullText"]["readStatus"] = "full_text_read"
            self.current["readingCard"] = {
                **self._card,
                "status": "approved",
                "accessLevel": "full_text_read",
                "readChunkCount": len(self._chunk_notes),
                "totalChunkCount": len(self._chunks),
                "visualLimitations": self.current["fullText"].get("visualLimitations", []),
            }
            self.current.update(reading_evidence(self.current["id"], self._card, self._chunks))
            self.current["evidenceLevel"] = "论文全文文字精读（图像未作视觉复核）"
        elif not self._paper_fatal and self.deadline.remaining > 12:
            if self._card is not None and self._revisions < 1:
                return "revise_paper_card"
            if self._card is None and self._assembly_tries < 2:
                return "assemble_paper_card"
        if not approved:
            self.current.setdefault("fullText", {})["readStatus"] = (
                "partial" if self._chunk_notes else "not_read"
            )
            self.current["readingCard"] = {
                "status": "needs_review" if self._card else "unavailable",
                "accessLevel": "full_text_partial" if self._chunk_notes else "abstract_only",
                "readChunkCount": len(self._chunk_notes),
                "totalChunkCount": len(self._chunks),
                "issues": self._issues,
            }
        self.current = None
        return "fetch_paper_full_text" if self._selected else "finish_papers"

    def _revise_paper_card(self):
        self._revisions += 1
        self.workflow._notify("revising")
        draft = self._model(
            PAPER_REVISION_PROMPT, self._card_payload(), PaperCardDraft, "paper-revision", 55
        )
        return self._bind_card_selection(draft)

    def _finish_papers(self):
        if self.current is not None and "readingCard" not in self.current:
            self.current.setdefault("fullText", {})["readStatus"] = (
                "partial" if self._chunk_notes else "not_read"
            )
            self.current["readingCard"] = {
                "status": "unavailable",
                "accessLevel": "full_text_partial" if self._chunk_notes else "abstract_only",
                "readChunkCount": len(self._chunk_notes),
                "totalChunkCount": len(self._chunks),
            }
        for period in self._queues:
            queried = [q for q in self.coverage["queries"] if q.get("period") == period]
            papers = [p for p in self.papers if p["period"] == period]
            accepted = self._accepted(period)
            read = [p for p in accepted if p.get("readingCard", {}).get("status") == "approved"]
            self.coverage[period] = {
                "fetched": len(papers),
                "accepted": len(accepted),
                "fullTextRead": len(read),
                "status": "available"
                if accepted
                else "pending_triage"
                if any(p["id"] not in self._triaged_ids for p in papers)
                else "empty_after_supplement"
                if queried and any(q["status"] != "unavailable" for q in queried)
                else "unavailable",
            }
        self.workflow.papers = self._accepted()
        self.coverage["candidates"] = [
            {
                key: paper[key]
                for key in (
                    "id",
                    "title",
                    "authors",
                    "url",
                    "publishedAt",
                    "arxivId",
                    "version",
                    "updatedAt",
                    "pdfUrl",
                    "metadataVerified",
                    "period",
                    "summary",
                    "triage",
                )
                if key in paper
            }
            for paper in self.papers
        ]
        read_count = sum(
            p.get("readingCard", {}).get("status") == "approved" for p in self.workflow.papers
        )
        selected = self.coverage.get("selectedFullTextIds", [])
        self.review_receipt["status"] = (
            "approved"
            if read_count and read_count == len(selected)
            else "needs_review"
            if read_count
            else "unavailable"
        )
        self.coverage["status"] = (
            "complete"
            if all(self.coverage[p]["accepted"] for p in self._queues)
            and all(q["status"] == "complete" for q in self.coverage["queries"])
            and not self._aborted
            else "limited"
        )
        self.workflow.coverage["sources"].append(
            {
                "source": "arXiv",
                "status": self.coverage["status"],
                "returned": len(self.workflow.papers),
                "note": "近期论文与早于窗口的背景文献分开检索；全文阅读状态独立验收。",
                "queries": [
                    {
                        "query": q.get("expression", ""),
                        "returned": q.get("returned", 0),
                        "status": q["status"],
                        "period": q.get("period"),
                    }
                    for q in self.coverage["queries"]
                ],
            }
        )
        return "collect_evidence"
