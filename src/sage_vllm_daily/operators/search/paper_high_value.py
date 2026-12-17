"""Real SAGE paper-value MapFunction and its shared, source-bound decision engine."""

import json
import re
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import Field, StrictBool, ValidationError
from sage.foundation import MapFunction

from sage_vllm_daily.agents.harness import Budget, HarnessError, LLMClient, RoleConfig
from sage_vllm_daily.agents.tools import untrusted_source
from sage_vllm_daily.contracts.base import Contract, NonEmptyText
from sage_vllm_daily.contracts.paper_screening import (
    LEGACY_KEEP_POLICY_SHA256,
    POLICY,
    POLICY_SHA256,
    POLICY_VERSION,
    SCHEMA_VERSION,
    _journal_reply,
    _read_ref,
    _unique_attempts,
    billing_from_trace,
    billing_sum,
    candidate_fingerprint,
    canonical,
    collection_binding,
    decision_from_reply,
    digest,
    domain_assessment,
    domain_exclusion,
    load_items,
    paper_identity,
    pending_decision,
    selection_readiness,
    sha,
    validate_decision,
    validate_selection,
)
from sage_vllm_daily.contracts.stages import PreparedInput
from sage_vllm_daily.operators.search._paper_screen_sources import (
    candidates,
    make_source_snapshot_replay,
    write,
)


class Citation(Contract):
    source_ref: NonEmptyText = Field(max_length=16)
    quote: NonEmptyText = Field(min_length=8, max_length=1200)


class Judgment(Contract):
    domain_relevant: StrictBool
    domain_reason: NonEmptyText = Field(max_length=600)
    status: Literal["keep", "exclude", "pending"]
    impact: Literal["material", "local", "unclear"]
    support: Literal["direct", "partial", "insufficient"]
    novelty: Literal["independent", "repeated", "unclear"]
    reason: NonEmptyText = Field(max_length=600)
    mechanism: NonEmptyText = Field(max_length=600)
    boundary: str = Field(max_length=600)
    citations: list[Citation] = Field(default_factory=list, max_length=3)


OUTPUT_PROTOCOL = """只返回一个JSON对象，恰好10个键：domain_relevant、domain_reason、status、impact、support、novelty、reason、mechanism、boundary、citations；不要代码块、前后说明或额外键。
第一关必答domain_relevant（布尔值）和domain_reason（最多600字的非空中文理由）。不相关必须exclude，不能因缺全文保持pending。
status仅keep/exclude/pending；impact仅material/local/unclear；support仅direct/partial/insufficient；novelty仅independent/repeated/unclear。
reason、mechanism、boundary均为字符串，各自最多600个字符；reason和mechanism必须非空，明确结论的reason含中文且boundary非空。
citations为数组，最多3项，不要求覆盖每一段来源；每项恰好source_ref、quote两个键。source_ref为给定的s编号且最多16字符；quote为8至1200字符的该段内连续原句。
从最能支撑判断的方法、验证或边界原文中选择必要证据。引用保留原字符，不拼接、重排、添加省略号或改写空格、标点和TeX；不要添加citations_note等说明键。
这些只是既有输出格式限制，不改变三维标准；证据不足或结论不确定时仍保持pending，不为凑格式伪造证据或强行保留。"""
OUTPUT_PROTOCOL += (
    "\n当omitted_source_count>0时，存在未展示材料，严禁选择support=insufficient，"
    "即使论文实验有限也请改用support=partial；"
    "若凭已展示正文已能按impact=local或novelty=repeated排除，可正常输出status=exclude；"
    "若必须看被省略部分才能判断，则输出status=pending。"
)


def _validation_feedback(error):
    """Bounded schema-only feedback; never echo values or model-controlled keys."""
    fields = set(Judgment.model_fields) | set(Citation.model_fields)
    messages = {
        "extra_forbidden": "只允许已声明的键；不要添加说明键。",
        "missing": "缺少此必需字段。",
        "literal_error": "仅使用首次格式说明列出的既有枚举值。",
        "string_type": "此字段必须是字符串。",
        "list_type": "此字段必须是数组。",
        "model_type": "此处必须是符合既有字段的JSON对象。",
        "dict_type": "此处必须是JSON对象。",
        "json_invalid": "返回单个合法JSON对象，不带代码块或附加文本。",
        "string_pattern_mismatch": "文本必须包含非空白字符。",
    }
    details = []
    for item in error.errors(include_url=False, include_context=False, include_input=False)[:8]:
        loc = [
            part
            if (isinstance(part, str) and part in fields)
            or (type(part) is int and 0 <= part <= 999)
            else "<extra>"
            for part in item["loc"][:3]
        ]
        kind = item["type"]
        if kind == "too_long" and loc == ["citations"]:
            message = "citations最多3项。"
        elif kind == "string_too_long":
            limit = 16 if loc[-1:] == ["source_ref"] else 1200 if loc[-1:] == ["quote"] else 600
            message = f"此字符串最多{limit}个字符。"
        elif kind == "string_too_short":
            message = "quote至少8个字符。" if loc[-1:] == ["quote"] else "此字符串不得为空。"
        elif kind in messages:
            message = messages[kind]
        else:
            kind, message = "schema_validation", "回复须符合首次说明的既有字段类型和上限。"
        details.append({"loc": loc, "type": kind, "msg": message})
    return details


def _usage(records):
    return {
        "tokens": sum(r.get("tokens", 0) for r in records),
        "requests": sum(r.get("kind") == "llm" for r in records),
        "seconds": sum(r.get("elapsed_seconds", 0) for r in records),
    }


def _near_literal_citation(selected_ref, quote, candidate, refs):
    """Find one bounded original slice for a retry, never repair a decision."""
    if not 8 <= len(quote) <= 1200:
        return None
    groups = [[selected_ref], [ref for ref in refs if ref != selected_ref]]
    patterns = [
        (re.escape(quote), "case_only"),
        (r"\s+".join(re.escape(part) for part in quote.split()), "whitespace_or_case"),
    ]
    for pattern, difference in patterns:
        for group in groups:
            matches, remaining = [], 48000
            for ref in group:
                text = candidate["sources"][refs[ref]][:remaining]
                remaining -= len(text)
                for match in re.finditer(pattern, text, re.I):
                    if len(match[0]) <= 1200:
                        matches.append(
                            {
                                "source_ref": ref,
                                "start": match.start(),
                                "end": match.end(),
                                "difference": difference,
                            }
                        )
                    if len(matches) >= 2:
                        return None
                if remaining <= 0:
                    break
            if matches:
                return matches[0]
    return None


def _literal_citation_feedback(index, selected_ref, quote, candidate):
    """Point to source aliases and unique near hits without changing evidence."""
    refs = {f"s{i}": sid for i, sid in enumerate(candidate["source_order"], 1)}
    if type(index) is not int or not 0 <= index < 3 or selected_ref not in refs:
        return []
    matches = [ref for ref, sid in refs.items() if quote in candidate["sources"][sid]]
    details = [
        {
            "loc": ["citations", index, "quote"],
            "type": "citation_literal_source_mismatch",
            "msg": "逐字引用须来自所选source_ref；候选编号仅表示原文命中，不代表判断通过。",
            "selected_source_ref": selected_ref,
            "quote_sha256": sha(quote.encode()),
            "matched_source_refs": matches[:8],
            "matched_source_count": len(matches),
            "matches_truncated": len(matches) > 8,
        }
    ]
    if not matches:
        near = _near_literal_citation(selected_ref, quote, candidate, refs)
        if near:
            details[0]["near_match"] = near
    return details


def _material_feedback(error_code, candidate):
    if error_code not in {
        "paper_selection_insufficient_material",
        "paper_selection_insufficient_omitted_material",
    }:
        return []
    return [
        {
            "loc": ["support"],
            "type": error_code,
            "substantive_sources": candidate["substantive_sources"],
            "omitted_source_count": len(candidate["omitted_source_ids"]),
            "msg": "领域不相关可据逐字摘要引文exclude；领域相关的insufficient须有完整正文及section/table引文。材料缺失或遗漏应改为partial或pending。",
        }
    ]


def _citation_retry(index, selected_ref, quote, candidate, trace):
    feedback = _literal_citation_feedback(index, selected_ref, quote, candidate)
    if not feedback or trace.contains_secret(quote):
        return feedback, []
    detail = feedback[0]
    if not (detail["matched_source_count"] or detail.get("near_match")):
        return feedback, []
    context = {
        "citation_index": index,
        "selected_source_ref": selected_ref,
        "quote": quote,
        **{
            key: detail[key]
            for key in ("matched_source_refs", "matched_source_count", "matches_truncated")
        },
    }
    if near := detail.get("near_match"):
        sid = candidate["source_order"][int(near["source_ref"][1:]) - 1]
        actual = candidate["sources"][sid][near["start"] : near["end"]]
        if not trace.contains_secret(actual):
            context["correction"] = {
                **near,
                "actual_quote": actual,
                "msg": "这是原文切片；核对后在新回复中逐字引用，含大小写与空白。",
            }
    return feedback, [context]


def _judge(
    cid,
    candidate,
    config,
    history,
    directory,
    *,
    max_attempts=2,
    deadline=None,
    previous_error=None,
    previous_reply=None,
):
    refs = {f"s{i}": sid for i, sid in enumerate(candidate["source_order"], 1)}
    wire = {
        "paper_id": cid,
        "title": candidate["title"],
        "version": candidate["version"],
        "sources": {
            ref: {"kind": candidate["source_kinds"][sid], "text": candidate["sources"][sid]}
            for ref, sid in refs.items()
        },
        "omitted_source_count": len(candidate["omitted_source_ids"]),
        "history": history,
    }
    prompt = POLICY + "\n" + OUTPUT_PROTOCOL
    safe_errors = {
        "paper_selection_insufficient_material",
        "paper_selection_insufficient_omitted_material",
        "paper_selection_citation_literal",
        "paper_selection_citation_source",
        "ValidationError",
        "_InvalidFinalJSON",
    }
    calls, latest, last_error, feedback = (
        [],
        None,
        previous_error if previous_error in safe_errors else None,
        _material_feedback(previous_error, candidate),
    )
    wire["verified_source_refs"] = list(refs)
    retry_citations = []
    for attempt in range(1, max_attempts + 1):
        remaining = min(120, deadline - time.monotonic()) if deadline is not None else 120
        if remaining < 0.05:
            break
        config = replace(config, max_tokens=min(config.max_tokens, 1536))
        with LLMClient(
            config, roles={"research": RoleConfig(temperature=0, json_object=True)}
        ) as client:
            raw = None
            literal_feedback = []
            literal_context = []
            if attempt == 1 and last_error == "paper_selection_citation_literal" and previous_reply:
                try:
                    previous = Judgment.model_validate_json(previous_reply)
                except ValidationError:
                    pass
                else:
                    for index, citation in enumerate(previous.citations):
                        if (
                            citation.source_ref in refs
                            and citation.quote
                            not in candidate["sources"][refs[citation.source_ref]]
                        ):
                            feedback, retry_citations = _citation_retry(
                                index, citation.source_ref, citation.quote, candidate, client.trace
                            )
                            break
            try:
                response = client.complete(
                    "research",
                    [
                        {
                            "role": "system",
                            "content": prompt
                            + (
                                "\n上次结构或来源绑定错误："
                                + last_error
                                + (
                                    "\n纠偏说明：本次omitted_source_count>0，硬性禁止support=insufficient；"
                                    "请把support改为partial或改判status=pending。"
                                    if last_error == "paper_selection_insufficient_omitted_material"
                                    else ""
                                )
                                + (
                                    "\n安全字段诊断：" + json.dumps(feedback, ensure_ascii=False)
                                    if feedback
                                    else ""
                                )
                                if last_error
                                else ""
                            ),
                        },
                        {
                            "role": "user",
                            "content": untrusted_source(
                                json.dumps(
                                    {**wire, "retry_citations": retry_citations}
                                    if retry_citations
                                    else wire,
                                    ensure_ascii=False,
                                ),
                                cid,
                            ),
                        },
                    ],
                    Budget(
                        "paper-high-value:" + cid,
                        max_tokens=30000,
                        max_tool_calls=0,
                        max_seconds=remaining,
                    ),
                    require_json=True,
                    **({"deadline": deadline} if deadline is not None else {}),
                    **({"retry_rate_limit": False} if max_attempts == 1 else {}),
                )
                raw = response.message["content"]
                answer = Judgment.model_validate_json(raw)
                for index, citation in enumerate(answer.citations):
                    if citation.source_ref not in refs:
                        raise ValueError("paper_selection_citation_source")
                    sid = refs[citation.source_ref]
                    start = candidate["sources"][sid].find(citation.quote)
                    if start < 0:
                        literal_feedback, literal_context = _citation_retry(
                            index, citation.source_ref, citation.quote, candidate, client.trace
                        )
                        raise ValueError("paper_selection_citation_literal")
                latest = decision_from_reply(raw, cid, candidate)
                last_error = None
                feedback = []
            except ValidationError as error:
                last_error = "ValidationError"
                feedback = _validation_feedback(error)
                retry_citations = []
            except (ValueError, HarnessError) as error:
                last_error = (
                    str(error)
                    if str(error).startswith("paper_selection_")
                    else type(error).__name__
                )
                feedback = literal_feedback or _material_feedback(last_error, candidate)
                retry_citations = literal_context
            record = {
                "attempt": attempt,
                "trace": client.trace.records,
                "usage": _usage(client.trace.records),
                "billing": billing_from_trace(client.trace.records),
                "error_code": last_error,
                "reply": raw,
            }
            if feedback:
                record["validation_details"] = feedback
            unsafe = client.trace.contains_secret(candidate) or client.trace.contains_secret(record)
            if raw is not None:
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = None
                unsafe = unsafe or client.trace.contains_secret(parsed)
                try:
                    unsafe = (
                        unsafe
                        or _journal_reply(
                            record,
                            latest or pending_decision(cid),
                            candidate,
                            POLICY_SHA256,
                            new=True,
                        )
                        != raw
                    )
                except ValueError:
                    unsafe = True
                # The contract checked raw quotes before exempting them from
                # log cleaning, including on retryable business errors.
                if (
                    not unsafe
                    and isinstance(parsed, dict)
                    and isinstance(parsed.get("citations"), list)
                ):
                    for citation in parsed["citations"]:
                        if isinstance(citation, dict) and isinstance(citation.get("quote"), str):
                            citation["quote"] = ""
                if latest is not None:
                    metadata = {
                        **latest,
                        "citations": [
                            {**citation, "quote": ""} for citation in latest["citations"]
                        ],
                    }
                    unsafe = unsafe or client.trace.clean(metadata) != metadata
                unsafe = unsafe or client.trace.clean(parsed) != parsed
            if unsafe:
                # Use the ordinary immutable attempt and index. Preserve every paid
                # trace, but discard all model text, retry details and source copies.
                return pending_decision(cid), [
                    {
                        **{key: call[key] for key in ("attempt", "trace", "usage", "billing")},
                        "error_code": "paper_selection_reply_redacted",
                        "reply": None,
                    }
                    for call in [*calls, record]
                ]
            calls.append(record)
        if latest is not None:
            break
    return latest or pending_decision(cid), calls


def _cache_location(state, cid, candidate, history_sha256, model_fingerprint):
    """Only the current domain policy may authorize a cached decision."""
    fingerprint = candidate_fingerprint(cid, candidate, history_sha256, model_fingerprint)
    directory = state / fingerprint
    return fingerprint, directory, POLICY_SHA256


def _replay_prior(cid, candidate, fingerprint, prior_refs, superseded_refs):
    from sage_vllm_daily.contracts.paper_screening import _validate_journal

    paths = [ref["path"] for ref in [*prior_refs, *superseded_refs]]
    if len(paths) != len(set(paths)):
        raise ValueError("paper_selection_duplicate_usage_journal")
    prior = [_validate_journal(ref, fingerprint, None, candidate=candidate) for ref in prior_refs]
    prior += [_validate_journal(ref, None, None) for ref in superseded_refs]
    _unique_attempts(prior)
    if any(j["decision"]["card_id"] != cid for j in prior):
        raise ValueError("paper_screen_cache_card_id")
    return prior


def _cached_decision(path, fingerprint, candidate, current):
    saved = json.loads(path.read_bytes())
    if saved["fingerprint"] != fingerprint:
        raise ValueError("paper_screen_cache_fingerprint")
    row = validate_decision(saved["decision"], candidate)
    if not current or row["status"] == "pending" or current[-1]["decision"] != row:
        raise ValueError("paper_selection_cache_journal_decision")
    return row


def screen_one_candidate(
    cid,
    candidate,
    *,
    fingerprint,
    directory,
    config,
    history,
    prior_refs=(),
    superseded_refs=(),
    decision_policy=POLICY_SHA256,
    max_attempts=2,
    deadline=None,
    recover=False,
    recovery_index=None,
    previous_error=None,
    previous_reply=None,
):
    """Shared single-paper judgment, immediate journal seal and historical ledger."""
    from sage_vllm_daily.contracts.paper_screening import _usage_sum, _validate_journal

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    prior_refs, superseded_refs = list(prior_refs), list(superseded_refs)
    prior = _replay_prior(cid, candidate, fingerprint, prior_refs, superseded_refs)
    final_path = directory / "final.json"
    current_path = directory / f"attempt-{len(prior_refs) + 1:04}.json"
    cached = final_path.exists() and not recover
    current_ref, final_ref = None, None
    if recover and recovery_index is None:
        raise ValueError("paper_screen_recovery_index_missing")
    index_path = (
        Path(recovery_index)
        if recovery_index is not None
        else directory.parent / "journal-index" / (digest(str(current_path.resolve())) + ".json")
    )
    started_path = index_path.with_suffix(".started.json")
    if recover and started_path.exists() and not (current_path.exists() and index_path.exists()):
        raise ValueError("paper_screen_recovery_index_incomplete")
    if recover and (current_path.exists() or index_path.exists()):
        if not index_path.is_file() or not current_path.is_file():
            raise ValueError("paper_screen_recovery_index_incomplete")
        current_ref = json.loads(index_path.read_bytes())
        if not isinstance(current_ref, dict) or current_ref.get("path") != str(
            current_path.resolve()
        ):
            raise ValueError("paper_screen_recovery_index_path")
        journal = _validate_journal(current_ref, fingerprint, None, candidate=candidate)
        _unique_attempts([*prior, journal])
        if journal["decision"]["card_id"] != cid:
            raise ValueError("paper_screen_recovery_card_id")
        row = validate_decision(journal["decision"], candidate)
        calls = journal["calls"]
    elif cached:
        row = _cached_decision(final_path, fingerprint, candidate, prior[: len(prior_refs)])
        calls = []
    else:
        write(started_path, {"path": str(current_path.resolve()), "fingerprint": fingerprint})
        excluded = domain_exclusion(cid, candidate)
        if excluded is not None:
            row, calls = excluded, []
        elif not candidate["substantive_sources"]:
            row, calls = (
                {
                    **pending_decision(cid, no_material=True),
                    **domain_assessment(candidate),
                    "boundary": "仅据摘要或缺同版全文，保留待核；未核验全文机制与实验数值。",
                },
                [],
            )
        else:
            row, calls = _judge(
                cid,
                candidate,
                config,
                history,
                directory,
                max_attempts=max_attempts,
                deadline=deadline,
                previous_error=previous_error,
                previous_reply=previous_reply,
            )
        journal = {
            "attempt_id": uuid4().hex,
            "fingerprint": fingerprint,
            "policy_sha256": POLICY_SHA256,
            "reply_context": {
                key: candidate[key]
                for key in (
                    "title",
                    "sources",
                    "source_order",
                    "source_kinds",
                    "substantive_sources",
                    "omitted_source_ids",
                )
            },
            "decision": row,
            "calls": calls,
            "usage": _usage_sum([call["usage"] for call in calls]),
            "billing": billing_sum([call["billing"] for call in calls]),
        }
        if calls and calls[-1]["error_code"] == "paper_selection_reply_redacted":
            del journal["reply_context"]
        current_ref = write(current_path, journal)
        write(index_path, current_ref)
    if row["status"] != "pending":
        final_ref = (
            {"path": str(final_path), "sha256": sha(final_path.read_bytes())}
            if cached
            else write(final_path, {"fingerprint": fingerprint, "decision": row})
        )
    usage = {
        "prior": _usage_sum([j["usage"] for j in prior]),
        "attempt": _usage_sum([call["usage"] for call in calls]),
    }
    billing = {
        "prior": billing_sum([j["billing"] for j in prior]),
        "attempt": billing_sum([call["billing"] for call in calls]),
    }
    for ledger, total in ((usage, _usage_sum), (billing, billing_sum)):
        ledger["cumulative"] = total(list(ledger.values()))
    return {
        **row,
        "decision_policy_sha256": decision_policy,
        "input_fingerprint": fingerprint,
        "source_sha256": candidate["source_sha256"],
        "cache_hit": cached,
        "attempt_journal_refs": [current_ref] if current_ref else [],
        "final_ref": final_ref,
        "usage": usage,
        "billing": billing,
        "cache_lineage": prior_refs,
        "superseded_usage_refs": superseded_refs,
    }


def _day_attempts(state):
    """Check both directions before even the first paper can spend a request."""
    indexes = state / "journal-index"
    expected = set()
    attempts = {}
    contextless = set()
    for directory in sorted(state.iterdir()):
        if not directory.is_dir() or directory == indexes:
            continue
        owner = None
        for number, path in enumerate(sorted(directory.glob("attempt-*.json")), 1):
            if path.name != f"attempt-{number:04}.json" or path.resolve() != path:
                raise ValueError("paper_screen_attempt_sequence")
            raw = path.read_bytes()
            journal = json.loads(raw)
            fingerprint = directory.name
            if owner is not None and owner != journal["decision"]["card_id"]:
                raise ValueError("paper_screen_cache_card_id")
            owner = journal["decision"]["card_id"]
            if journal["fingerprint"] != fingerprint:
                raise ValueError("paper_screen_cache_fingerprint")
            ref = {"path": str(path), "sha256": sha(raw)}
            index = indexes / (digest(str(path)) + ".json")
            started = index.with_suffix(".started.json")
            # Contextless v1 journals can have an attempt ID but predate both
            # sidecars. Defer only those to exact legacy-input binding below.
            if (
                index.exists()
                or started.exists()
                or "reply_context" in journal
                or any(
                    call.get("error_code") == "paper_selection_reply_redacted"
                    for call in journal["calls"]
                )
            ):
                if (
                    not index.is_file()
                    or not started.is_file()
                    or json.loads(index.read_bytes()) != ref
                    or json.loads(started.read_bytes())
                    != {"path": str(path), "fingerprint": fingerprint}
                ):
                    raise ValueError("paper_screen_rejection_index")
                expected.update((index, started))
            else:
                contextless.add((journal["decision"]["card_id"], fingerprint))
            attempts.setdefault(journal["decision"]["card_id"], []).append(
                (ref, fingerprint, "reply_context" in journal)
            )
    if set(indexes.glob("*.json")) != expected:
        raise ValueError("paper_screen_attempt_index_incomplete")
    return attempts, contextless


def _screen(
    items,
    *,
    day,
    collection_path,
    reader_checkpoint,
    state_dir,
    output_dir,
    config,
    evidence_packet=None,
    history=None,
    source_supplement_reader=None,
    title_normalizer=None,
):
    output = Path(output_dir).resolve()
    if (output / "selection.json").exists():
        raise FileExistsError("Paper selection output already exists")
    output.mkdir(parents=True, exist_ok=True)
    rows = load_items(items)
    mode = "recovery" if any("analysis" in row for row in rows) else "normal"
    archive = collection_binding(collection_path)
    state = (
        (Path(state_dir).resolve() if state_dir else output / "state")
        / "paper-screening"
        / str(day)
    )
    state.mkdir(parents=True, exist_ok=True)
    attempts, contextless = _day_attempts(state)
    prior = (
        json.loads(Path(history).read_bytes())
        if isinstance(history, (str, Path))
        else history or {}
    )
    model = {
        key: value
        for key, value in asdict(config).items()
        if key not in {"proxy", "longcat_native_tools"}
    }
    model.update(role="research", temperature=0, max_tokens=min(config.max_tokens, 1536))
    model_fp = digest(model)
    material, packet = candidates(
        rows,
        mode=mode,
        archive=archive,
        directory=output / "sources",
        state_root=state,
        evidence_packet=evidence_packet,
        source_supplement_reader=source_supplement_reader,
        title_normalizer=title_normalizer,
    )
    # Check the whole batch before judging any paper: deleting a modern
    # journal's context and sidecars must not turn it into a legacy receipt.
    for cid, previous_fp in contextless:
        if cid not in material or previous_fp != candidate_fingerprint(
            cid, material[cid], digest(prior), model_fp, policy_sha256=LEGACY_KEEP_POLICY_SHA256
        ):
            raise ValueError("paper_screen_rejection_index")
    parent = output / "parent-cards.jsonl"
    parent_raw = (
        Path(items).read_bytes()
        if isinstance(items, (str, Path))
        else b"".join(canonical(row) + b"\n" for row in rows)
    )
    with parent.open("xb") as stream:
        stream.write(parent_raw)
    reader_ref = None
    if reader_checkpoint is not None:
        reader = Path(reader_checkpoint).resolve()
        reader_ref = {
            "path": str(reader),
            "files_sha256": {
                name: sha((reader / name).read_bytes())
                for name in (
                    "reader-entries.json",
                    "reader-delivery.json",
                    "reader-overview-review.json",
                )
                if (reader / name).is_file()
            },
        }
        if not {"reader-entries.json", "reader-delivery.json"} <= reader_ref["files_sha256"].keys():
            raise ValueError("paper_screen_reader_checkpoint_incomplete")
    inputs = {
        "day": str(day),
        "mode": mode,
        "collection": {k: v for k, v in archive.items() if k != "bundle"},
        "parent_cards_ref": {"path": str(parent), "sha256": sha(parent_raw)},
        "reader_checkpoint_ref": reader_ref,
        "candidates": material,
        "source_files": packet.get("source_files", {}) if packet else {},
        "evidence_packet_sha256": digest(packet) if packet is not None else None,
        "history": prior,
        "history_sha256": digest(prior),
        "model": model,
        "model_fingerprint": model_fp,
    }
    input_ref = write(output / "inputs.json", inputs)
    plans, seen = [], set()
    owners = {fp: cid for cid, refs in attempts.items() for _, fp, _ in refs}
    for cid, candidate in material.items():
        fingerprint, directory, decision_policy = _cache_location(
            state, cid, candidate, digest(prior), model_fp
        )
        if owners.get(fingerprint, cid) != cid:
            raise ValueError("paper_screen_cache_card_id")
        old, superseded = [], []
        for reference, previous_fp, has_context in attempts.get(cid, ()):
            if previous_fp == fingerprint:
                old.append(reference)
                continue
            # Bind pre-context journals only to identical historical inputs.
            if not has_context and previous_fp == candidate_fingerprint(
                cid, candidate, digest(prior), model_fp, policy_sha256=LEGACY_KEEP_POLICY_SHA256
            ):
                reference.update(
                    candidate_inputs_ref=input_ref,
                    candidate_policy_sha256=LEGACY_KEEP_POLICY_SHA256,
                )
            superseded.append(reference)
        journals = _replay_prior(cid, candidate, fingerprint, old, superseded)
        _unique_attempts(journals, seen)
        final = directory / "final.json"
        if final.exists():
            _cached_decision(final, fingerprint, candidate, journals[: len(old)])
        plans.append((cid, candidate, fingerprint, directory, decision_policy, old, superseded))

    # Re-read sealed references at use time as well, in case files changed.
    decisions, journal_refs = [], []
    for cid, candidate, fingerprint, directory, decision_policy, old, superseded in plans:
        row = screen_one_candidate(
            cid,
            candidate,
            fingerprint=fingerprint,
            directory=directory,
            config=config,
            history=prior,
            decision_policy=decision_policy,
            prior_refs=old,
            superseded_refs=superseded,
        )
        journal_refs.extend(row["attempt_journal_refs"] or [row["final_ref"]])
        decisions.append(row)
    selected = sorted(row["card_id"] for row in decisions if row["status"] == "keep")
    pending = sorted(row["card_id"] for row in decisions if row["status"] == "pending")
    audit = {
        "schema_version": SCHEMA_VERSION,
        "policy_version": POLICY_VERSION,
        "policy_sha256": POLICY_SHA256,
        "day": str(day),
        "mode": mode,
        "status": "pending" if pending else "complete",
        "eligible_card_ids": sorted(material),
        "archive_paper_ids": archive["archive_paper_ids"],
        "required_native_ids": archive["archive_paper_ids"] if mode == "recovery" else selected,
        "selected_card_ids": selected,
        "excluded_card_ids": sorted(
            row["card_id"] for row in decisions if row["status"] == "exclude"
        ),
        "pending_card_ids": pending,
        "inputs_ref": input_ref,
        "history_sha256": digest(prior),
        "model_fingerprint": model_fp,
        "decisions": decisions,
        "journal_refs": journal_refs,
        "billing": {
            part: billing_sum([row["billing"][part] for row in decisions])
            for part in ("prior", "attempt", "cumulative")
        },
        "usage": {
            part: {
                key: sum(row["usage"][part][key] for row in decisions)
                for key in ("tokens", "requests", "seconds")
            }
            for part in ("prior", "attempt", "cumulative")
        },
    }
    audit["automation_readiness"] = selection_readiness(audit)
    audit["review_checklist"] = [
        {
            "card_id": row["card_id"],
            "stage": "paper_screen",
            "status": "needs_review",
            "reason": row["reason"],
            "boundary": row["boundary"],
        }
        for row in decisions
        if row["status"] == "pending"
    ]
    references = {input_ref["path"]: input_ref["sha256"], str(parent): sha(parent_raw)}
    archive_root = Path(archive["path"])
    references[str(archive_root / "manifest.json")] = archive["manifest_sha256"]
    archive_manifest = json.loads((archive_root / "manifest.json").read_bytes())
    references.update(
        {str(archive_root / name): checksum for name, checksum in archive_manifest["files"].items()}
    )
    references.update(inputs["source_files"])
    if reader_ref:
        references.update(
            {
                str(Path(reader_ref["path"]) / name): checksum
                for name, checksum in reader_ref["files_sha256"].items()
            }
        )
    for candidate in material.values():
        usage = candidate.get("material_usage", {})
        if "acquisition_ref" in usage:
            for ref in [
                usage["acquisition_ref"],
                *[document["raw_ref"] for document in usage["acquisition_documents"]],
            ]:
                references[ref["path"]] = ref["sha256"]
        for ref in candidate["source_proof_refs"]:
            references[ref["path"]] = ref["sha256"]
            snapshot = json.loads(Path(ref["path"]).read_bytes())
            for document in snapshot["documents"]:
                ref = document["raw_ref"]
                references[ref["path"]] = ref["sha256"]
                if "http_receipts_ref" in document:
                    receipt_ref = document["http_receipts_ref"]
                    references[receipt_ref["path"]] = receipt_ref["sha256"]
    for row in decisions:
        for ref in [
            *row["cache_lineage"],
            *row["superseded_usage_refs"],
            *row["attempt_journal_refs"],
            *([row["final_ref"]] if row["final_ref"] else []),
        ]:
            references[ref["path"]] = ref["sha256"]
    audit["files_sha256"] = references
    # Fail before publishing the selection if any original archive, source or
    # parent reader binding no longer agrees. This validation never calls a model.
    validate_selection(
        audit,
        items,
        day=day,
        collection_path=collection_path,
        source_snapshot_replay=make_source_snapshot_replay(
            source_supplement_reader=source_supplement_reader, title_normalizer=title_normalizer
        ),
    )
    write(output / "selection.json", audit)
    return output / "selection.json"


def load_normal_selection(path, checksum, *, day, collection_path, source_snapshot_replay):
    """Read a complete normal checkpoint with no acquisition or model work."""
    path, raw = _read_ref({"path": str(Path(path).absolute()), "sha256": checksum})
    audit = json.loads(raw)
    for name, expected in audit.get("files_sha256", {}).items():
        _read_ref({"path": name, "sha256": expected}, path.parent)
    _, input_raw = _read_ref(audit["inputs_ref"], path.parent)
    inputs = json.loads(input_raw)
    if (
        audit.get("mode") != "normal"
        or inputs.get("mode") != "normal"
        or inputs.get("reader_checkpoint_ref") is not None
        or audit.get("policy_sha256") != POLICY_SHA256
        or any(
            row.get("decision_policy_sha256", POLICY_SHA256) != POLICY_SHA256
            for row in audit.get("decisions", [])
        )
    ):
        raise ValueError("paper_selection_requires_complete_normal_checkpoint_without_reader")
    parent, _ = _read_ref(inputs["parent_cards_ref"], path.parent)
    validate_selection(
        path,
        parent,
        day=day,
        collection_path=collection_path,
        source_snapshot_replay=source_snapshot_replay,
    )
    _read_ref({"path": str(path), "sha256": checksum})
    return path, audit, inputs


class PaperHighValueScreen(MapFunction):
    def __init__(
        self,
        config,
        *,
        day,
        collection_path,
        output_dir,
        state_dir=None,
        history_path=None,
        evidence_packet=None,
        source_supplement_reader=None,
        title_normalizer=None,
        paper_selection_checkpoint=None,
        paper_selection_sha256=None,
    ):
        super().__init__()
        selection_readiness({"eligible_card_ids": [], "pending_card_ids": []})
        self.config, self.day, self.collection_path = config, day, collection_path
        self.output_dir, self.state_dir = output_dir, state_dir
        self.history, self.evidence_packet = history_path, evidence_packet
        self.source_supplement_reader = source_supplement_reader
        self.title_normalizer = title_normalizer
        self.selection_checkpoint = paper_selection_checkpoint
        self.selection_sha256 = paper_selection_sha256
        if (self.selection_checkpoint is None) != (self.selection_sha256 is None):
            raise ValueError("Paper selection checkpoint and SHA-256 must be provided together")

    def execute(self, batch):
        if "_paper_screen_cards" in batch:
            if self.selection_checkpoint is not None:
                raise ValueError("Normal selection consumption requires PreparedInput")
            path = _screen(
                batch["_paper_screen_cards"],
                day=self.day,
                collection_path=self.collection_path,
                reader_checkpoint=batch.get("_paper_screen_reader_checkpoint"),
                state_dir=self.state_dir,
                output_dir=self.output_dir,
                config=self.config,
                evidence_packet=self.evidence_packet,
                history=self.history,
                source_supplement_reader=self.source_supplement_reader,
                title_normalizer=self.title_normalizer,
            )
        else:
            prepared = PreparedInput.from_batch(batch)
            if self.selection_checkpoint is not None:
                path, audit, inputs = load_normal_selection(
                    self.selection_checkpoint,
                    self.selection_sha256,
                    day=self.day,
                    collection_path=self.collection_path,
                    source_snapshot_replay=make_source_snapshot_replay(
                        source_supplement_reader=self.source_supplement_reader,
                        title_normalizer=self.title_normalizer,
                    ),
                )
                if canonical(load_items(prepared.analysis_inputs())) != canonical(
                    load_items(inputs["parent_cards_ref"]["path"])
                ):
                    raise ValueError("paper_selection_prepared_inputs_changed")
            else:
                path = _screen(
                    prepared.analysis_inputs(),
                    day=self.day,
                    collection_path=self.collection_path,
                    reader_checkpoint=None,
                    state_dir=self.state_dir,
                    output_dir=self.output_dir,
                    config=self.config,
                    evidence_packet=self.evidence_packet,
                    history=self.history,
                    source_supplement_reader=self.source_supplement_reader,
                    title_normalizer=self.title_normalizer,
                )
                audit = json.loads(path.read_bytes())
            admitted = set(audit["selected_card_ids"])
            subjects = [
                s
                for s in prepared.subjects
                if paper_identity(s.model_dump(mode="json")) is None or s.subject_id in admitted
            ]
            ids = {s.subject_id for s in subjects}
            events = [
                event
                for event in prepared.events
                if not hasattr(event, "arxiv_id")
                or f"arxiv:{event.arxiv_id}@{event.version}" in ids
            ]
            values = prepared.model_dump()
            values.update(
                subjects=subjects,
                events=events,
                evidence=[a for a in prepared.evidence if a.event_id in ids],
                evidence_gaps=[a for a in prepared.evidence_gaps if a.event_id in ids],
                omitted=[a for a in prepared.omitted if a.event_id in ids],
            )
            PreparedInput.model_validate(values).apply_to(batch)
        if self.selection_checkpoint is not None:
            _read_ref({"path": str(path), "sha256": self.selection_sha256})
        batch["_paper_screen_selection"] = {
            "path": str(path),
            "sha256": self.selection_sha256 or sha(path.read_bytes()),
        }
        return batch


class PaperScreenPending(ValueError):
    """Legacy exception retained for callers; low coverage no longer stops INITIAL."""
