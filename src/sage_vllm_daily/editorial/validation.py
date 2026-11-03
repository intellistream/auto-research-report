"""Local provenance and literal coverage checks, not an entailment classifier."""

import hashlib
import re
from decimal import Decimal

from sage_vllm_daily.contracts.editorial import (
    CoverageRequirement,
    EditorialDocument,
    EditorialIssue,
    ExperimentRecord,
    SourceCatalog,
    SourceRef,
    ValidationReport,
)
from sage_vllm_daily.contracts.editorial_claims import BoundClaim
from sage_vllm_daily.editorial.facts import applicable_protocols, build_inventory
from sage_vllm_daily.editorial.requirements import (
    conditions_cover,
    recognized_test_paths,
    test_path_text_covers,
)

CONDITIONS = ("hardware", "model", "parallelism", "precision", "workload", "protocol")
# Unit suffixes are intentionally allowed: 2.48s is a numeric observation.
NUMBER = re.compile(r"(?<![A-Za-z0-9_.])[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?![\d.])")
SCOPE = {
    "per_device": r"/\s*(?:card|gpu|npu|device)\b|\bper[- ](?:card|gpu|npu|device)\b|每卡|单卡",
    "whole_system": r"\b(?:whole system|system total|cluster total)\b|整机|全系统",
}


def _issue(target, code, message, requirement=None):
    key = f"{target}\0{code}\0{requirement or ''}\0{message}"
    return EditorialIssue(
        issue_id=hashlib.sha256(key.encode()).hexdigest()[:20],
        target_field=target,
        code=code,
        message=message,
        requirement_id=requirement,
    )


def _quotes(refs: list[SourceRef], catalog: SourceCatalog, group=None, numeric=False):
    by_id = catalog.by_id()
    texts, errors = [], []
    for ref in refs:
        block = by_id.get(ref.source_id)
        if block is None:
            errors.append(f"unknown source: {ref.source_id}")
        elif ref.quote not in block.text:
            errors.append(f"quote absent from source: {ref.source_id}")
        elif group is not None and block.group_id != group:
            errors.append(f"source outside experiment group: {ref.source_id}")
        elif numeric and block.truncated:
            errors.append(f"truncated numeric source: {ref.source_id}")
        else:
            texts.append(ref.quote)
    return texts, errors


def _contains(text, token):
    if NUMBER.fullmatch(token):
        return Decimal(token) in _numbers(text)
    # Bound alphanumerics: TP6 must not be satisfied by TP64; Chinese prose may abut it.
    left = r"(?<![A-Za-z0-9_])" if token[0].isascii() and token[0].isalnum() else ""
    right = r"(?![A-Za-z0-9_])" if token[-1].isascii() and token[-1].isalnum() else ""
    return re.search(left + re.escape(token) + right, text) is not None


def _numbers(text):
    # Thousands separators and decimal commas need a locale-aware parser. Refuse
    # them rather than turn 1,000 into two independent observations, 1 and 0.
    if re.search(r"\d,\d", text):
        return []
    return [Decimal(m.group()) for m in NUMBER.finditer(text.replace("−", "-"))]


def _unit_annotation_agrees(annotation, unit):
    # These are explicit unit annotations (cell suffixes or header/label
    # parentheses), not free prose. Scope is checked separately on each value.
    for pattern in SCOPE.values():
        annotation = re.sub(pattern, "", annotation, flags=re.I)
        unit = re.sub(pattern, "", unit, flags=re.I)
    annotation = annotation.strip(" ()[]")
    return not annotation or annotation == unit.strip(" ()[]")


def _metric_rows(metric, catalog, texts, bind_name=False):
    """Return bound row+header text; refuse layouts we cannot align deterministically."""
    values = [metric.baseline, metric.candidate] if metric.kind == "comparison" else [metric.value]
    by_id = catalog.by_id()
    cited = {ref.source_id: ref.quote for ref in metric.evidence}
    rows = []
    for ref in metric.evidence:
        block = by_id.get(ref.source_id)
        if (
            block is None
            or ref.quote not in texts
            or not all(value in _numbers(ref.quote) for value in values)
        ):
            continue
        full = block.text
        if re.search(r"\d,\d", full):
            continue
        original_scopes = {
            name for name, pattern in SCOPE.items() if re.search(pattern, full, re.I)
        }
        if original_scopes and original_scopes != {metric.scope}:
            continue
        if "|" in full:
            # A pipe row must never fall back to the prose arrow parser. Only
            # the explicitly aligned outer-pipe table layout is supported here.
            if not full.strip().startswith("|") or not full.strip().endswith("|"):
                continue
            cells = full.strip().strip("|").split("|")
            if len(cells) != len(values) + 1:
                continue
            if any(_numbers(cell) != [value] for cell, value in zip(cells[1:], values)):
                continue
            prior = [
                b
                for b in catalog.blocks
                if b.item_id == block.item_id
                and b.group_id == block.group_id
                and b.line_start < block.line_start
            ]
            header = None
            expected_line = block.line_start - 1
            for index in range(len(prior) - 1, 0, -1):
                if prior[index].line_end != expected_line:
                    break
                expected_line = prior[index].line_start - 1
                text = prior[index].text.strip()
                if not text.startswith("|") or not text.endswith("|"):
                    break
                if re.fullmatch(r"\|[\s:|\-]+\|", text):
                    separators = text.strip("|").split("|")
                    if (
                        len(separators) == len(cells)
                        and all(re.fullmatch(r":?-{3,}:?", cell.strip()) for cell in separators)
                        and prior[index - 1].line_end == expected_line
                    ):
                        header = prior[index - 1]
                    break
            if header is None or header.source_id not in cited:
                continue
            if not header.text.strip().startswith("|") or not header.text.strip().endswith("|"):
                continue
            columns = header.text.strip().strip("|").split("|")
            if len(columns) != len(cells):
                continue
            if metric.kind == "comparison" and not (
                re.search(r"\b(before|baseline|old)\b", columns[1], re.I)
                and re.search(r"\b(after|candidate|new)\b", columns[2], re.I)
            ):
                continue
            if bind_name and not (
                (_contains(cells[0], metric.name) and cells[0].strip() in ref.quote)
                or all(
                    _contains(column, metric.name) and column.strip() in cited[header.source_id]
                    for column in columns[1:]
                )
            ):
                continue
            shared = (
                cells[0]
                if _contains(cells[0], metric.name) and cells[0].strip() in ref.quote
                else ""
            )
            annotations = [NUMBER.sub("", cell.replace("−", "-")).strip() for cell in cells[1:]]
            # Citation trimming may restrict positive support, but cannot hide
            # a contradiction in the original observed row's label.
            annotations.extend(re.findall(r"\(([^()]*)\)", cells[0]))
            for column in columns[1:]:
                parenthesized = re.findall(r"\(([^()]*)\)", column)
                annotations.extend(parenthesized)
                if not parenthesized and metric.kind == "comparison":
                    annotations.append(
                        re.sub(
                            r"\b(before|baseline|old|after|candidate|new)\b", "", column, flags=re.I
                        ).replace(metric.name, "")
                    )
            if not all(
                _unit_annotation_agrees(annotation, metric.unit) for annotation in annotations
            ):
                continue
            raw_scopes = [
                {
                    name
                    for name, pattern in SCOPE.items()
                    if re.search(pattern, cells[0] + "\n" + cell + "\n" + column, re.I)
                }
                for cell, column in zip(cells[1:], columns[1:])
            ]
            if any(len(scope) > 1 or scope != raw_scopes[0] for scope in raw_scopes):
                continue
            if metric.scope == "unspecified" and any(raw_scopes):
                continue
            # Keep columns separate: Before(ms) must not lend its unit to
            # After(s), nor may a per-device baseline lend scope to a total.
            rows.append(
                [
                    shared
                    + "\n"
                    + cell
                    + "\n"
                    + (column if column.strip() in cited[header.source_id] else "")
                    for cell, column in zip(cells[1:], columns[1:])
                ]
            )
        else:
            # Prose metrics require the complete observed line: trimming must
            # not erase an explicit scope or borrow an uncited prefix unit.
            if ref.quote.strip() != full.strip():
                continue
            parts = re.split(r"[:：]", full, maxsplit=1)
            prefix, observation = (parts[0], parts[1]) if len(parts) == 2 else ("", parts[0])
            if bind_name and not _contains(prefix, metric.name):
                # The explicit release layout has no prefix label. Its action
                # is the name, and must immediately follow the numeric unit.
                release = re.fullmatch(
                    r"\s*[-+]?\d+(?:\.\d+)?\s*[KMGT]i?B(?:/card|/GPU|/device)?\s+"
                    r"(?P<action>released|freed|saved)\b.*",
                    full,
                    re.I,
                )
                if not (
                    metric.kind == "reported_delta" and release and metric.name == release["action"]
                ):
                    continue
            # Parenthesized value qualifiers are outside this conservative
            # prose layout; do not truncate them and hide a unit/scope conflict.
            if re.search(r"[()（）]", observation):
                continue
            arrow = re.split(r"→|->", observation, maxsplit=1)
            if metric.kind == "comparison":
                if len(arrow) != 2:
                    continue
                before, after = _numbers(arrow[0]), _numbers(arrow[1])
                numbers = [before[0], after[0]] if len(before) == 1 and after else []
            else:
                numbers = _numbers(observation)
                arrow = [observation]
            annotations = re.findall(r"\(([^()]*)\)", prefix)
            contexts = []
            for part in arrow:
                observed = NUMBER.search(part.replace("−", "-"))
                if observed is None:
                    break
                end = observed.end()
                adjacent = re.match(r"\s*([A-Za-z%µμ][A-Za-z0-9%µμ]*(?:/[A-Za-z]+)*)", part[end:])
                if adjacent:
                    annotations.append(adjacent[1])
                    end += adjacent.end()
                # Only scope text directly following this value may attach.
                scope_match = re.match(r"\s*(?:" + "|".join(SCOPE.values()) + ")", part[end:], re.I)
                if scope_match:
                    end += scope_match.end()
                contexts.append(prefix + ":" + part[:end])
            if len(contexts) != len(values) or not all(
                _unit_annotation_agrees(a, metric.unit) for a in annotations
            ):
                continue
            if numbers == values:
                rows.append(contexts)
    return rows


def validate_experiment(record: ExperimentRecord, catalog: SourceCatalog) -> ValidationReport:
    issues = []
    inventory = build_inventory(catalog)
    protocols = applicable_protocols(record, catalog, inventory)
    protocol_ids = {r.source_id for fact in protocols for r in fact.evidence}

    def check(refs, target, numeric=False):
        texts, errors = _quotes(refs, catalog, record.group_id, numeric)
        issues.extend(_issue(target, "invalid_evidence", error) for error in errors)
        return texts

    check(record.evidence, record.experiment_id)
    if protocols and (
        record.protocol is None
        or any(
            fact.raw_text not in record.protocol.value
            or not all(ref in record.protocol.evidence for ref in fact.evidence)
            for fact in protocols
        )
    ):
        issues.append(
            _issue(
                "protocol",
                "reported_condition_missing",
                "source reports a performance protocol that was not extracted",
            )
        )
    for field in CONDITIONS:
        condition = getattr(record, field)
        if condition:
            if field == "protocol":
                # Proven heading ancestry is the sole exception to group-local
                # condition refs; numbers and all other conditions stay local.
                texts, errors = _quotes(condition.evidence, catalog)
                errors.extend(
                    f"source outside experiment group: {r.source_id}"
                    for r in condition.evidence
                    if r.source_id in catalog.by_id()
                    and catalog.by_id()[r.source_id].group_id != record.group_id
                    and r.source_id not in protocol_ids
                )
                issues.extend(_issue(field, "invalid_evidence", error) for error in errors)
            else:
                texts = check(condition.evidence, field)
            if not _contains("\n".join(texts), condition.value):
                issues.append(_issue(field, "unbound_condition", condition.value))
            if field == "workload":
                test_ids = {r.source_id for t in inventory.tests for r in t.evidence}
                if any(r.source_id in test_ids for r in condition.evidence):
                    issues.append(
                        _issue(
                            field,
                            "wrong_condition_role",
                            "correctness-test evidence cannot supply a performance workload",
                        )
                    )
    seen = set()
    for metric in record.metrics:
        target = metric.metric_id
        if target in seen:
            issues.append(_issue(target, "duplicate_metric", target))
        seen.add(target)
        texts = check(metric.evidence, target, numeric=True)
        rows = _metric_rows(metric, catalog, texts)
        if rows and not _metric_rows(metric, catalog, texts, bind_name=True):
            issues.append(_issue(target, "metric_name_unbound", metric.name))
        # Unit evidence is metric-local (a cited table header may supply it).
        unit_pattern = (
            r"(?<![A-Za-z/])"
            + re.escape(metric.unit)
            + r"(?![A-Za-z]|/(?!card\b|gpu\b|npu\b|device\b))"
        )
        unit_rows = [row for row in rows if all(re.search(unit_pattern, cell) for cell in row)]
        if not unit_rows:
            issues.append(_issue(target, "unit_missing", metric.unit))
        scope_rows = []
        for row in unit_rows:
            scopes = [
                {name for name, pattern in SCOPE.items() if re.search(pattern, cell, re.I)}
                for cell in row
            ]
            if all(scope == scopes[0] and len(scope) <= 1 for scope in scopes) and (
                (metric.scope == "unspecified" and not any(scopes))
                or all(metric.scope in scope for scope in scopes)
            ):
                scope_rows.append(row)
        if unit_rows and not scope_rows:
            issues.append(_issue(target, "scope_missing", metric.scope))
        # All values must occur, in order, within one cited physical row. A distant
        # version number cannot provide a fabricated baseline in another row.
        if not rows:
            issues.append(
                _issue(target, "numbers_missing", "values absent or out of order in metric row")
            )
    return ValidationReport(issues=issues)


def validate_document(
    document: EditorialDocument,
    requirements: list[CoverageRequirement],
    catalog: SourceCatalog,
    *,
    accepted_claims: list[BoundClaim] | tuple[BoundClaim, ...] = (),
) -> ValidationReport:
    issues = []
    by_id = catalog.by_id()
    for name, field in document.fields.items():
        for source_id in field.source_ids:
            if source_id not in by_id:
                issues.append(_issue(name, "unknown_source", source_id))
    seen = set()
    for requirement in requirements:
        name, rid = requirement.target_field, requirement.requirement_id
        if rid in seen:
            issues.append(_issue(name, "invalid_requirement", "duplicate requirement ID", rid))
        seen.add(rid)
        texts, errors = _quotes(requirement.evidence, catalog)
        for token in requirement.required_text:
            if not any(_contains(text, token) for text in texts):
                errors.append(f"required text not anchored in source: {token}")
        issues.extend(_issue(name, "invalid_requirement", error, rid) for error in errors)
        field = document.fields.get(name)

        if requirement.test_path is not None:
            refs = requirement.evidence
            source = by_id.get(refs[0].source_id)
            anchored = (
                len(refs) == 1
                and name == "attribution"
                and source is not None
                and source.source_type == "review_comment"
                and not source.truncated
                and any(
                    obligation == requirement.test_path
                    for _, obligation in recognized_test_paths(refs[0].quote, refs[0].source_id)
                )
            )
            if not anchored:
                issues.append(
                    _issue(name, "invalid_requirement", "Unanchored test-path obligation", rid)
                )
                continue
            covered = field is not None and any(
                claim.target_field == name
                and claim.source_type == "review_comment"
                and claim.source.source_id == refs[0].source_id
                and claim.proposal.source_id == refs[0].source_id
                and test_path_text_covers(claim.proposal.text, requirement.test_path)
                for claim in accepted_claims
            )
            if not covered:
                issues.append(
                    _issue(name, "missing_test_path_coverage", requirement.description, rid)
                )
            elif refs[0].source_id not in field.source_ids:
                issues.append(_issue(name, "missing_citation", requirement.description, rid))
            continue

        def covered(form):
            equation = conditions_cover(field.text, form)
            return _contains(field.text, form) if equation is None else equation

        if field is None or not all(
            any(covered(form) for form in [token] + requirement.accepted_forms.get(token, []))
            for token in requirement.required_text
        ):
            issues.append(_issue(name, "missing_coverage", requirement.description, rid))
        elif not {ref.source_id for ref in requirement.evidence}.issubset(field.source_ids):
            issues.append(_issue(name, "missing_citation", requirement.description, rid))
    return ValidationReport(issues=issues)
