"""Bounded failed reader-binding projections, kept out of the metadata-only Trace."""

import hashlib
import re

from sage_vllm_daily.agents.harness import Trace
from sage_vllm_daily.daily_report.reader import reader_source_hash

MAX_FAILURES = 128
_REF = re.compile(r"[ps][1-9][0-9]{0,5}\Z")
_NUMBER = re.compile(r"[+-]?\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?\Z")


def _sha(text):
    digest = hashlib.sha256()
    for start in range(0, len(text), 4096):
        digest.update(text[start : start + 4096].encode("utf-8", errors="surrogatepass"))
    return digest.hexdigest()


def _text(value, limit, trace=None):
    if not isinstance(value, str):
        return {"type": type(value).__name__}
    row = {"sha256": _sha(value), "chars": len(value), "truncated": len(value) > limit}
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        row["invalid_unicode"] = True
    else:
        row["text"] = (trace.clean(value) if trace else value)[:limit]
    return row


def _refs(values, trace=None):
    if not isinstance(values, list):
        return {"type": type(values).__name__}
    return {"count": len(values), "items": [_text(value, 80, trace) for value in values[:8]]}


def _selected(values, sources, catalog, trace=None):
    from sage_vllm_daily.daily_report.reader_delivery import _single_passage_groups

    aliases = _single_passage_groups(sources, catalog)
    selected = []
    for value in values[:8] if isinstance(values, list) else ():
        if not isinstance(value, str) or not _REF.fullmatch(value):
            continue
        ref = aliases.get(value, value)
        if ref not in catalog:
            continue
        locator = catalog[ref]
        selected.append(
            {
                "citation": value,
                "passage": ref,
                "source_id": _text(locator["source_id"], 512, trace),
                "source_sha256": _sha(sources[locator["source_id"]]),
                "quote_sha256": _sha(locator["quote"]),
                "start": locator["start"],
                "end": locator["end"],
            }
        )
    return selected


def _choice(value, allowed):
    return value if isinstance(value, str) and value in allowed else None


def _plan(reply, sources, catalog, trace):
    result = {}
    if not isinstance(reply, dict):
        return result
    for kind in ("result", "boundary"):
        fact = reply.get(kind)
        if not isinstance(fact, dict):
            continue
        result[kind] = {
            "scope": _choice(fact.get("scope"), {"behavior", "component", "serving"}),
            "fact": _text(fact.get("fact"), 300, trace),
            "citations": _refs(fact.get("citations"), trace),
            "selected_sources": _selected(fact.get("citations"), sources, catalog, trace),
        }
    return result


def _gaps(candidate, sources, catalog):
    from sage_vllm_daily.daily_report.reader_delivery import reader_evidence_number_gaps

    try:
        gaps = reader_evidence_number_gaps(candidate, sources, catalog=catalog)
    except ValueError:
        return []
    rows = []
    for gap in gaps[:2]:
        numbers = gap["missing_numbers"]
        # Never turn a truncated numeric token into a different claimed value.
        values = [n for n in numbers if len(n) <= 32 and _NUMBER.fullmatch(n)]
        rows.append(
            {
                "kind": gap["kind"],
                "missing_numbers": values[:8],
                "missing_number_count": len(numbers),
                "missing_numbers_sha256": reader_source_hash(numbers),
                "numbers_omitted": len(numbers) - len(values[:8]),
                "citations": _refs(gap["citations"]),
                "candidate_citations": _refs(gap.get("candidate_citations", [])),
                "candidate_sources": _selected(
                    gap.get("candidate_citations", []), sources, catalog
                ),
            }
        )
    return rows


def record_binding_failure(
    generator,
    *,
    stage,
    card_id,
    error_code,
    raw,
    sources,
    catalog,
    reply=None,
    fields=None,
    candidate=None,
    input_plan=None,
    attempt=1,
):
    """Retain only failed quote/fact wire fields; never approve or repair their content."""
    trace = getattr(getattr(generator, "client", None), "trace", None) or Trace()
    failures = getattr(generator, "reader_binding_failures", None)
    if failures is None:
        failures = generator.reader_binding_failures = []
    code = error_code if re.fullmatch(r"[a-z_]{1,80}", error_code) else "reader_binding_failure"
    reply_sha256 = _sha(raw)
    metadata = {
        "kind": "reader_binding_failure",
        "stage": stage,
        "card_id": trace.clean(card_id)[:200],
        "error_code": code,
        "attempt": attempt,
        "reply_sha256": reply_sha256,
    }
    if len(failures) >= MAX_FAILURES:
        generator.reader_binding_failures_omitted = (
            getattr(generator, "reader_binding_failures_omitted", 0) + 1
        )
        trace.record(**metadata, diagnostic_omitted=True)
        return
    # Clean before truncation so a secret crossing the length limit cannot leak a prefix.
    sensitive = any(
        trace.contains_secret(value) for value in (raw, reply, candidate, sources, fields)
    )
    row = {
        "stage": stage,
        "card_id": _text(trace.clean(card_id), 200),
        "error_code": code,
        "attempt": attempt,
        "reply_sha256": reply_sha256,
        "reply_chars": len(raw),
        "source_sha256": reader_source_hash(sources),
    }
    if sensitive:
        row["discarded_credentials"] = True
    elif stage == "paper_relations":
        row["fields_sha256"] = reader_source_hash(fields)
        checks = {}
        for key in ("sequence", "attribution", "comparison"):
            check = reply.get(key) if isinstance(reply, dict) else None
            if not isinstance(check, dict):
                continue
            checks[key] = {
                "verdict": _choice(
                    check.get("verdict"),
                    {"supported", "contradicted", "not_established", "not_applicable"},
                ),
                "source_quote": _text(check.get("source_quote"), 2048, trace),
                "citations": _refs(check.get("citations"), trace),
                "selected_sources": _selected(check.get("citations"), sources, catalog, trace),
            }
        row["failed_reply"] = checks
    else:
        row["failed_plan"] = _plan(candidate, sources, catalog, trace)
        row["number_gaps"] = _gaps(candidate, sources, catalog)
        if input_plan is not None:
            row["input_plan"] = _plan(input_plan, sources, catalog, trace)
            patches = reply.get("repairs") if isinstance(reply, dict) else None
            row["citation_patches"] = (
                [
                    {
                        "kind": _choice(patch.get("kind"), {"result", "boundary"}),
                        "citations": _refs(patch.get("citations"), trace),
                    }
                    for patch in patches[:2]
                    if isinstance(patch, dict)
                ]
                if isinstance(patches, list)
                else []
            )
    failures.append(trace.clean(row))
    trace.record(**metadata, diagnostic_index=len(failures) - 1)


def binding_failure_artifact(generator):
    failures = getattr(generator, "reader_binding_failures", ())
    if not failures:
        return None
    trace = getattr(getattr(generator, "client", None), "trace", None) or Trace()
    omitted = getattr(generator, "reader_binding_failures_omitted", 0)
    artifact = trace.clean(
        {
            "schema_version": "reader-binding-failures/1",
            "role": "Unapproved failed binding diagnostics; never a review receipt.",
            "failures": failures,
            "recorded_failures": len(failures),
            "omitted_failures": omitted,
            "total_failures": len(failures) + omitted,
        }
    )
    if trace.contains_secret(artifact):
        return {"schema_version": "reader-binding-failures/1", "discarded_credentials": True}
    return artifact
