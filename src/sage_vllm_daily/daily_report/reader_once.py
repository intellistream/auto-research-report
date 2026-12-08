"""One explicit PR patch and one native reader review, without report assembly."""

import copy
import hashlib
import json
import os
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

import httpx
from pydantic import Field, ValidationError

from sage_vllm_daily.agents.harness import (
    ISOLATION_PROMPT,
    Budget,
    BudgetExceeded,
    HarnessError,
    LLMClient,
    ModelRateLimited,
    _InvalidFinalJSON,
    _OutputTruncated,
)
from sage_vllm_daily.agents.tools import untrusted_source
from sage_vllm_daily.contracts.base import Contract
from sage_vllm_daily.daily_report.publication import (
    READER_VALIDATOR_VERSION,
    AlertResolution,
    ReaderReceipt,
    aggregate_publication,
    decide_publication,
    receipt_from_native,
    upstream_alerts,
    upstream_history_hash,
)
from sage_vllm_daily.daily_report.reader import (
    FIELDS,
    LIMITS,
    archived_reader_sources,
    reader_placement_chapter,
    reader_source_hash,
    reader_sources,
)
from sage_vllm_daily.daily_report.reader_delivery import (
    ReaderReview,
    ReaderReviewProtocol,
    bind_reader_review,
    checkpoint_reader_evidence,
    display_passages,
    reader_key_facts,
    rejected_reader_claims,
    replay_reader_review,
    review_passages,
)
from sage_vllm_daily.schemas import EvidenceCard, EvidenceCardV2, card_pull_request


class ReaderOnceReply(Contract):
    review: ReaderReview
    upstream_history_hash: str
    upstream_resolutions: list[AlertResolution] = Field(default_factory=list)


def _normalize_reply(reply, *, expected_prior_claims):
    """Only repair known wire shapes; keep the original replay response intact."""
    reply = copy.deepcopy(reply)
    changes = []
    review = reply.get("review") if isinstance(reply, dict) else None
    if not isinstance(review, dict):
        return reply, changes
    if not expected_prior_claims and review.get("prior_claim_reviews") == []:
        review["prior_claim_reviews"] = {}
        changes.append("empty_prior_claim_reviews_object")
    if "review_scope" in review:
        del review["review_scope"]
        changes.append("removed_review_scope_echo")
    flat_fields = set(FIELDS) & review.keys()
    if (
        "fields" not in review
        and flat_fields == set(FIELDS)
        and review.keys() <= (set(ReaderReview.model_fields) | set(FIELDS))
    ):
        review["fields"] = {key: review.pop(key) for key in FIELDS}
        changes.append("wrapped_display_fields")
    return reply, changes


def _validation_errors(error):
    """Persist schema paths and types only, redacting arbitrary echoed key names."""
    schema = ReaderOnceReply.model_json_schema()
    safe_keys = set(FIELDS) | {"field", "link", "linked_fields"}
    for definition in [schema, *schema.get("$defs", {}).values()]:
        safe_keys.update(definition.get("properties", {}))
    return [
        {
            "loc": [
                part if isinstance(part, int) or part in safe_keys else "<unknown>"
                for part in row["loc"]
            ],
            "type": row["type"],
        }
        for row in error.errors(include_input=False, include_context=False, include_url=False)
    ]


def _reply_instruction(card, *, prior_claims, required):
    example = {
        "review": {
            "fields": {key: {"ok": True, "note": "", "citations": ["p1"]} for key in FIELDS},
            "key_facts": [
                {
                    "kind": "result",
                    "present": True,
                    "fact": "该结果及其条件。",
                    "display_refs": ["d4"],
                    "citations": ["p1"],
                }
            ],
            "prior_claim_reviews": {
                "r1": {"disposition": "corrected", "display_ref": "d4", "citations": ["p1"]}
            }
            if prior_claims
            else {},
        },
        "upstream_history_hash": upstream_history_hash(card),
        "upstream_resolutions": [
            {
                "alert_id": "INPUT_ALERT_ID",
                "status": "resolved_by_reader_evidence",
                "basis": "reader_evidence",
                "claim_check_ids": ["field:" + key for key in FIELDS],
                "reason": "当前证据逐栏支持更正后的断言，且已逐项核对该告警。",
            }
        ],
    }
    instruction = (
        "\nReturn the complete ReaderOnceReply JSON object in this example, replacing all "
        "sample facts, passage IDs and alert IDs with actual input values:\n"
        + json.dumps(example, ensure_ascii=False)
        + "\nreview.fields must contain exactly title_zh, problem, optimization, effects_and_limits. "
        "review_scope is input context only; never return it in review. "
        "Review every upstream_alert independently; never auto-clear alerts or invent alert IDs. "
        "If there are no alerts, upstream_resolutions must be []. Each resolution allows only "
        "alert_id, status, basis, claim_check_ids, reason. Status must be "
        "resolved_by_reader_evidence, still_applicable, or unresolved; basis must be "
        "reader_evidence or not_in_display. resolved_by_reader_evidence requires a nonempty "
        "reason and claim_check_ids bound to existing supported checks in this review: "
        "field:title_zh, field:problem, field:optimization, field:effects_and_limits, fact:1 etc. "
        "Do not substitute field, link, or linked_fields for claim_check_ids. The example's "
        "resolved status is not a default verdict. Cite exact current evidence. For failed "
        "fields set diagnostic_code to fact_conflict/number_mismatch for hardware or numeric "
        "errors, or evidence_gap/binding/format as applicable. Do not edit prose or request tools."
    )
    if prior_claims:
        instruction += (
            " Return review.prior_claim_reviews as an object keyed by every supplied r ID, "
            'never an array: {"r1":{"disposition":"removed"}} or '
            '{"r1":{"disposition":"corrected","display_ref":"d4","citations":["p1"]}}. '
            "disposition is removed, corrected, or retained. Removal means the assertion is "
            "gone, not rephrased; corrected assertions require current source evidence."
        )
    if required:
        instruction += " Return every required_key_facts item with kind and fact verbatim."
    return instruction


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _read_json(path):
    return json.loads(Path(path).read_bytes(), object_pairs_hook=_unique_object)


def _fields(value, card_id, *, complete):
    if (
        not isinstance(value, dict)
        or value.keys() - set(FIELDS)
        or (complete and value.keys() != set(FIELDS))
    ):
        raise ValueError(f"{card_id}: unknown or missing reader fields")
    for field, text in value.items():
        if not isinstance(text, str) or not text.strip() or len(text) > LIMITS[field]:
            raise ValueError(f"{card_id}: invalid reader field {field}")


def _old_receipt(card_id, reviews, receipts, fields, sources, card):
    saved = receipts.get(card_id)
    if saved is not None:
        return ReaderReceipt.model_validate(saved)
    native = reviews.get(card_id, {}).get("receipt")
    if native is not None:
        return receipt_from_native(native, fields, sources, upstream_card=card)
    return None


def validate_reader_once(
    input_path,
    output,
    *,
    reader_checkpoint,
    targets,
    corrections,
    sources_by_id=None,
    source_collection=None,
    day=None,
    responses=None,
    client=None,
    config=None,
    max_tokens=16384,
    max_seconds=120,
    keep_limit_context=True,
):
    """Return an audit manifest and atomically publish a new checkpoint directory.

    ``corrections`` is a dict (or JSON path) with exactly the explicit targets:
    {card_id: {source_hash, fields_hash, fields: {legal_field: replacement}}}.
    Hashes bind the old final (falling back to draft) and actual source packet.
    Empty ``fields`` explicitly requests review only. Each target gets at most
    one ``LLMClient.complete(..., retry_rate_limit=False)`` or frozen replay.
    No writer, report generator, placement, summary, or review loop is used.

    Supply either a hash-verified collection plus day, or pre-frozen source
    packets via ``sources_by_id``. Supply exactly one of responses/client/config.
    Frozen responses bind cards bytes, source packets and corrected fields;
    their schema is ``validate-reader-once-responses/1``.
    """
    input_path, output, checkpoint = map(Path, (input_path, output, reader_checkpoint))
    if os.path.lexists(output):
        raise FileExistsError(f"Output already exists: {output}")
    if not output.parent.is_dir() or not checkpoint.is_dir():
        raise ValueError("Output parent and reader checkpoint must exist")
    protected = [checkpoint.resolve(), input_path.resolve()]
    if source_collection is not None:
        protected.append(Path(source_collection).resolve())
    if any(
        output.resolve().is_relative_to(path) or path.is_relative_to(output.resolve())
        for path in protected
    ):
        raise ValueError("Output must be separate from all input paths")
    if not isinstance(targets, (list, tuple)):
        raise ValueError("targets must be a nonempty explicit list of full card IDs")
    targets = list(targets)
    if (
        not targets
        or any(not isinstance(t, str) or not t.strip() for t in targets)
        or len(set(targets)) != len(targets)
    ):
        raise ValueError("targets must be nonempty and unique full card IDs")
    if sum(mode is not None for mode in (responses, client, config)) != 1:
        raise ValueError("Supply exactly one of responses, client, or config")
    # Validate budget parameters before opening a client or creating an output.
    Budget("preflight", max_tokens=max_tokens, max_seconds=max_seconds, max_tool_calls=0)
    raw_cards = input_path.read_bytes()
    cards_hash = hashlib.sha256(raw_cards).hexdigest()
    cards = {}
    for line in raw_cards.decode("utf-8-sig").splitlines():
        if not line.strip():
            continue
        value = json.loads(line, object_pairs_hook=_unique_object)
        card = (EvidenceCardV2 if "origin" in value else EvidenceCard).model_validate(value)
        if card.card_id in cards:
            raise ValueError("Duplicate input card ID")
        cards[card.card_id] = card
    drafts = _read_json(checkpoint / "reader-entries.json")
    reviews = _read_json(checkpoint / "reader-delivery.json")
    receipt_path = checkpoint / "reader-receipts.json"
    saved_receipts = _read_json(receipt_path) if receipt_path.is_file() else {}
    if not all(isinstance(v, dict) for v in (drafts, reviews, saved_receipts)) or not drafts:
        raise ValueError("Expected nonempty native reader checkpoint objects")
    if (
        drafts.keys() - cards.keys()
        or reviews.keys() - drafts.keys()
        or saved_receipts.keys() - drafts.keys()
    ):
        raise ValueError("Checkpoint contains unknown card IDs")
    if any(
        t not in drafts or t not in cards or card_pull_request(cards[t]) is None for t in targets
    ):
        raise ValueError("Unknown or non-PR target card ID")
    changes = (
        _read_json(corrections)
        if isinstance(corrections, (str, Path))
        else copy.deepcopy(corrections)
    )
    if not isinstance(changes, dict) or changes.keys() != set(targets):
        raise ValueError("Corrections must match exactly the target whitelist")
    if (source_collection is None) == (sources_by_id is None):
        raise ValueError("Supply a source collection or frozen sources_by_id")
    if source_collection is not None:
        from sage_vllm_daily.retrieval.storage import replay_collection

        if day is None:
            raise ValueError("A source collection requires the report day")
        collection = replay_collection(Path(source_collection))
        if collection.status != "complete":
            raise ValueError("Source collection must be complete")
        archived = archived_reader_sources(
            collection, day, cards, keep_limit_context=keep_limit_context
        )
        sources_by_id = {}
        for card_id, card in cards.items():
            pull = card_pull_request(card)
            archive_id = f"github:pull:{pull[0]}:{pull[1]}" if pull else card_id
            sources_by_id[card_id] = reader_sources(
                card, archived.get(card_id, archived.get(archive_id, {}))
            )
    if not isinstance(sources_by_id, dict):
        raise ValueError("sources_by_id must be a mapping of complete source packets")
    sources_by_id = copy.deepcopy(sources_by_id)
    baselines, finals, old_receipts, old_decisions = {}, {}, {}, {}
    for card_id, draft in drafts.items():
        record = reviews.get(card_id, {})
        if not isinstance(draft, dict) or not isinstance(record, dict):
            raise ValueError(f"{card_id}: invalid checkpoint record")
        fields = record.get("final", draft.get("fields"))
        _fields(fields, card_id, complete=True)
        sources = sources_by_id.get(card_id)
        if (
            not isinstance(sources, dict)
            or not sources
            or any(
                not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip()
                for k, v in sources.items()
            )
        ):
            raise ValueError(f"{card_id}: missing source packet")
        if draft.get("source_sha256") != reader_source_hash(sources):
            raise ValueError(f"{card_id}: source_hash mismatch with checkpoint")
        baselines[card_id] = fields
        finals[card_id] = copy.deepcopy(fields)
        old_receipts[card_id] = _old_receipt(
            card_id, reviews, saved_receipts, fields, sources, cards[card_id]
        )
        old_decisions[card_id] = decide_publication(
            card_id, old_receipts[card_id], fields, sources, upstream_card=cards[card_id]
        )
    for card_id in targets:
        change = changes[card_id]
        if not isinstance(change, dict) or change.keys() != {
            "source_hash",
            "fields_hash",
            "fields",
        }:
            raise ValueError(
                f"{card_id}: correction requires only source_hash, fields_hash, fields"
            )
        if change["source_hash"] != reader_source_hash(sources_by_id[card_id]):
            raise ValueError(f"{card_id}: source_hash mismatch")
        if change["fields_hash"] != reader_source_hash(baselines[card_id]):
            raise ValueError(f"{card_id}: fields_hash mismatch")
        _fields(change["fields"], card_id, complete=False)
        if any(baselines[card_id][field] == text for field, text in change["fields"].items()):
            raise ValueError(f"{card_id}: correction includes an unchanged field")
        finals[card_id].update(change["fields"])
    frozen = (
        _read_json(responses) if isinstance(responses, (str, Path)) else copy.deepcopy(responses)
    )
    if frozen is not None:
        if (
            not isinstance(frozen, dict)
            or frozen.keys() != {"schema_version", "cards_sha256", "entries"}
            or frozen["schema_version"] != "validate-reader-once-responses/1"
            or frozen["cards_sha256"] != cards_hash
        ):
            raise ValueError("Frozen responses differ from input cards")
        if not isinstance(frozen["entries"], dict) or frozen["entries"].keys() != set(targets):
            raise ValueError("Frozen responses must match exactly the targets")
        for card_id, entry in frozen["entries"].items():
            if (
                not isinstance(entry, dict)
                or entry.keys()
                not in (
                    {"source_hash", "fields_hash", "reply"},
                    {"source_hash", "fields_hash", "error_code"},
                )
                or entry["source_hash"] != reader_source_hash(sources_by_id[card_id])
                or entry["fields_hash"] != reader_source_hash(finals[card_id])
            ):
                raise ValueError(f"{card_id}: frozen response binding mismatch")
            if "error_code" in entry and entry["error_code"] not in {
                "budget_exhausted",
                "rate_limited",
                "model_unavailable",
                "invalid_review",
            }:
                raise ValueError("Unsupported frozen failure")
    result_receipts = copy.deepcopy(saved_receipts)
    decisions, audit, replay_entries = {}, {}, {}
    template = Path(__file__).with_name("reader_delivery_review.md").read_text(encoding="utf-8")
    with ExitStack() as stack:
        if config is not None:
            client = stack.enter_context(LLMClient(config))
        for card_id in drafts:
            started = time.monotonic()
            source, fields, card = sources_by_id[card_id], finals[card_id], cards[card_id]
            receipt, failure, calls, replay_calls, native = old_receipts[card_id], None, 0, 0, None
            normalizations, validation_errors = [], []
            exit_reason = "reused"
            if card_id in targets:
                receipt = None
                source_wire, catalog = review_passages(source)
                display_wire, _ = display_passages(fields)
                prior_claims = rejected_reader_claims(reviews.get(card_id), source)
                evidence, _ = checkpoint_reader_evidence(reviews.get(card_id), source)
                required = reader_key_facts(evidence) if evidence else []
                budget = Budget(
                    card_id, max_tokens=max_tokens, max_seconds=max_seconds, max_tool_calls=0
                )
                trace_start = len(client.trace.records) if client is not None else 0
                try:
                    if frozen is not None:
                        replay_calls = 1
                        entry = frozen["entries"][card_id]
                        if entry.get("error_code") == "budget_exhausted":
                            raise BudgetExceeded("tokens", budget.used)
                        if entry.get("error_code") == "rate_limited":
                            raise ModelRateLimited()
                        if entry.get("error_code") == "model_unavailable":
                            raise HarnessError()
                        if entry.get("error_code") == "invalid_review":
                            raise ValueError("Frozen invalid review")
                        reply = entry["reply"]
                    else:
                        payload = {
                            "card_id": card_id,
                            "fields": fields,
                            "sources": source_wire,
                            "display_passages": display_wire,
                            "upstream_alerts": [
                                a.model_dump(mode="json") for a in upstream_alerts(card)
                            ],
                            "upstream_history_hash": upstream_history_hash(card),
                        }
                        if prior_claims:
                            payload["prior_claims"] = {
                                f"r{i}": finding for i, finding in enumerate(prior_claims, 1)
                            }
                        if required:
                            payload["required_key_facts"] = [
                                {"kind": kind, "fact": fact} for kind, fact in required
                            ]
                        budget.before_llm()
                        response = client.complete(
                            "review",
                            [
                                {
                                    "role": "system",
                                    "content": ISOLATION_PROMPT
                                    + template
                                    + _reply_instruction(
                                        card, prior_claims=prior_claims, required=required
                                    ),
                                },
                                {
                                    "role": "user",
                                    "content": untrusted_source(
                                        json.dumps(
                                            payload,
                                            ensure_ascii=False,
                                        ),
                                        card_id,
                                    ),
                                },
                            ],
                            budget,
                            require_json=True,
                            retry_rate_limit=False,
                        )
                        reply = json.loads(
                            response.message["content"], object_pairs_hook=_unique_object
                        )
                    replay_entries[card_id] = {
                        "source_hash": reader_source_hash(source),
                        "fields_hash": reader_source_hash(fields),
                        "reply": reply,
                    }
                    normalized, normalizations = _normalize_reply(
                        reply, expected_prior_claims=prior_claims
                    )
                    checked = ReaderOnceReply.model_validate(normalized)
                    if checked.upstream_history_hash != upstream_history_hash(card):
                        raise ReaderReviewProtocol("binding")
                    native = bind_reader_review(
                        checked.review.model_dump(),
                        fields,
                        source,
                        catalog=catalog,
                        prior_claims=prior_claims,
                        required_facts=required,
                    )
                    if required and set(reader_key_facts(native)) != set(required):
                        raise ReaderReviewProtocol("reader_required_facts_mismatch")
                    native.update(
                        upstream_resolutions=[
                            r.model_dump(mode="json") for r in checked.upstream_resolutions
                        ],
                        upstream_history_hash=checked.upstream_history_hash,
                        test_evidence_checked=True,
                    )
                    replay_reader_review(native, fields, source, current_provenance_check=True)
                    budget.check()
                    receipt = receipt_from_native(native, fields, source, upstream_card=card)
                    exit_reason = native["status"]
                except (BudgetExceeded, _OutputTruncated):
                    failure, exit_reason = "runtime_budget", "budget_exhausted"
                    replay_entries[card_id] = {
                        "source_hash": reader_source_hash(source),
                        "fields_hash": reader_source_hash(fields),
                        "error_code": "budget_exhausted",
                    }
                except ReaderReviewProtocol as error:
                    failure, exit_reason = str(error), str(error)
                except ValidationError as error:
                    validation_errors = _validation_errors(error)
                    failure, exit_reason = "format", "invalid_review"
                except ModelRateLimited:
                    failure, exit_reason = "runtime_budget", "rate_limited"
                except _InvalidFinalJSON:
                    failure, exit_reason = "format", "invalid_review"
                except (HarnessError, httpx.HTTPError):
                    failure, exit_reason = "runtime_budget", "model_unavailable"
                except (KeyError, TypeError, ValueError):
                    failure, exit_reason = "format", "invalid_review"
                if client is not None:
                    calls = sum(row["kind"] == "llm" for row in client.trace.records[trace_start:])
                if card_id not in replay_entries:
                    replay_entries[card_id] = {
                        "source_hash": reader_source_hash(source),
                        "fields_hash": reader_source_hash(fields),
                        "error_code": exit_reason,
                    }
                if receipt is None:
                    native = {
                        "status": "unverified",
                        "validator_version": READER_VALIDATOR_VERSION,
                        "reason": failure,
                        "source_sha256": reader_source_hash(source),
                        "fields_sha256": reader_source_hash(fields),
                    }
                    receipt = receipt_from_native(native, fields, source, upstream_card=card)
                drafts[card_id]["fields"] = fields
                placement = reviews.get(card_id, {}).get("placement")
                try:
                    reader_placement_chapter(placement, source)
                    if (
                        "status" in placement
                        or not isinstance(placement.get("reason"), str)
                        or not placement["reason"].strip()
                    ):
                        placement = None
                except ValueError:
                    placement = None
                reviews[card_id] = {
                    **({"placement": placement} if placement is not None else {}),
                    "final": fields,
                    "receipt": native,
                }
                result_receipts[card_id] = receipt.model_dump(mode="json")
            elif card_id not in result_receipts and receipt is not None:
                result_receipts[card_id] = receipt.model_dump(mode="json")
            decision = decide_publication(
                card_id, receipt, fields, source, upstream_card=card, failure=failure
            )
            decisions[card_id] = decision
            if card_id in targets and exit_reason in {"verified", "needs_revision"}:
                exit_reason = "verified" if decision.status == "ready" else decision.status.value
            audit[card_id] = {
                "targeted": card_id in targets,
                "old_reader_status": (reviews.get(card_id, {}).get("receipt") or {}).get(
                    "status", "missing"
                )
                if card_id not in targets
                else (old_receipts[card_id].status if old_receipts[card_id] else "missing"),
                "new_reader_status": receipt.status if receipt else "unverified",
                "old_status": old_decisions[card_id].status.value,
                "new_status": decision.status.value,
                "patch_count": int(card_id in targets and bool(changes[card_id]["fields"])),
                "validation_calls": int(card_id in targets),
                "model_calls": calls,
                "replay_calls": replay_calls,
                "elapsed_seconds": round(time.monotonic() - started, 6),
                "exit_reason": exit_reason,
                "normalizations": normalizations,
                "validation_errors": validation_errors,
                "reasons": list(decision.reasons),
                "old_fields_hash": reader_source_hash(baselines[card_id]),
                "fields_hash": reader_source_hash(fields),
                "source_hash": reader_source_hash(source),
            }
    publication = aggregate_publication(decisions.values())
    manifest = {
        "schema_version": "validate-reader-once/1",
        "validator_version": READER_VALIDATOR_VERSION,
        "cards_sha256": cards_hash,
        "targets": targets,
        "items": audit,
        "model_calls": sum(a["model_calls"] for a in audit.values()),
        "publication": publication.model_dump(mode="json"),
    }
    payloads = {
        "reader-entries.json": drafts,
        "reader-delivery.json": reviews,
        "reader-receipts.json": result_receipts,
        "publication-decisions.json": publication.model_dump(mode="json"),
        "source-review-corrections.json": changes,
        "validate-reader-once.json": manifest,
        "responses.json": {
            "schema_version": "validate-reader-once-responses/1",
            "cards_sha256": cards_hash,
            "entries": replay_entries,
        },
    }
    serialized = {
        name: (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode(
            "utf-8"
        )
        for name, value in payloads.items()
    }
    with tempfile.TemporaryDirectory(prefix=f".{output.name}-", dir=output.parent) as temporary:
        staging = Path(temporary)
        (staging / "cards.jsonl").write_bytes(raw_cards)
        for name, raw in serialized.items():
            (staging / name).write_bytes(raw)
        if os.path.lexists(output):
            raise FileExistsError(f"Output already exists: {output}")
        staging.rename(output)
    return manifest
