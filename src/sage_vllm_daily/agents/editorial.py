"""Bounded source extraction, fixed measurement rendering and checked prose patches."""

import json
import re
from copy import deepcopy
from pathlib import Path
from typing import Literal

from pydantic import Field, create_model

from sage_vllm_daily.contracts.editorial import (
    CoverageRequirement,
    EditorialDocument,
    EditorialField,
    EditorialIssue,
    ExperimentRecord,
    ScopedPatch,
    SourceCatalog,
)
from sage_vllm_daily.editorial.pairs import explicit_metrics
from sage_vllm_daily.editorial.patches import apply_patch, document_digest
from sage_vllm_daily.editorial.render import render_experiment
from sage_vllm_daily.editorial.requirements import bind_explicit_conditions, prose_requirements
from sage_vllm_daily.editorial.sources import catalog_from_items
from sage_vllm_daily.editorial.validation import validate_document, validate_experiment
from sage_vllm_daily.schemas import Contract, EvidenceItem

PROMPTS = Path(__file__).with_name("prompts")
_Experiment = create_model(
    "_EditorialExperiment",
    __base__=Contract,
    **{
        name: (field.annotation, deepcopy(field))
        for name, field in ExperimentRecord.model_fields.items()
        if name not in {"experiment_id", "group_id"}
    },
)


class Extraction(Contract):
    experiments: list[_Experiment] = Field(max_length=3)
    gaps: list[str]


_Context = create_model(
    "_EditorialContext",
    __base__=Contract,
    **{
        name: (field.annotation, deepcopy(field))
        for name, field in _Experiment.model_fields.items()
        if name != "metrics"
    },
)


class ContextExtraction(Contract):
    experiments: list[_Context] = Field(max_length=1)
    gaps: list[str]


class Replacement(Contract):
    replacement: EditorialField


class EditorialResult(Contract):
    case_id: str
    title: str
    catalog: SourceCatalog
    experiments: list[ExperimentRecord]
    representative_id: str | None
    document: EditorialDocument
    requirements: list[CoverageRequirement]
    issues: list[EditorialIssue]
    attempts: list[dict]
    patches: list[dict]
    review_status: Literal["needs_review"] = "needs_review"
    semantic_status: Literal["needs_semantic_review"] = "needs_semantic_review"

    @property
    def structural_pass(self):
        return bool(self.experiments) and not self.issues


def _issue(field, code, message):
    return EditorialIssue(
        issue_id=f"{field}:{code}", target_field=field, code=code, message=message
    )


def _measurement_candidate(text):
    return bool(re.search(r"\d\s*(?:[A-Za-z/%]*\s*(?:→|->)|GiB|MiB|GB|ms|tok/s|[x×])", text)) or (
        "|" in text and len(re.findall(r"(?<![A-Za-z])\d+(?:\.\d+)?", text)) >= 2
    )


def _prose_blocks(catalog, author_only=False):
    fence = False
    item = None
    selected = []
    for block in catalog.blocks:
        if block.item_id != item:
            fence, item = False, block.item_id
        if re.match(r"\s*(```|~~~)", block.text):
            fence = not fence
            continue
        if fence or block.truncated:
            continue
        if author_only and block.source_type not in {
            "pr_body",
            "arxiv_abstract",
            "arxiv_section",
            "arxiv_table",
        }:
            continue
        selected.append(block)
    return selected


class EditorialAgent:
    def __init__(self, harness, budget, *, max_groups=4, max_source_chars=24000, max_patches=3):
        self.harness, self.budget = harness, budget
        self.max_groups, self.max_source_chars, self.max_patches = (
            max_groups,
            max_source_chars,
            max_patches,
        )
        self.attempts = []

    def _call(self, task, blocks, schema, **extra):
        aliases = {f"s{i + 1}": block for i, block in enumerate(blocks)}
        reverse = {block.source_id: key for key, block in aliases.items()}

        def encode(value):
            if isinstance(value, dict):
                return {
                    k: (reverse.get(v, v) if k == "source_id" else encode(v))
                    for k, v in value.items()
                }
            if isinstance(value, list):
                return [encode(v) for v in value]
            return value

        extra = encode(extra)

        class SourceBoundSchema(schema):
            @classmethod
            def model_json_schema(cls, *args, **kwargs):
                result = super().model_json_schema(*args, **kwargs)

                def bind(value):
                    if not isinstance(value, dict):
                        return
                    properties = value.get("properties", {})
                    if "source_id" in properties:
                        properties["source_id"]["enum"] = list(aliases)
                    if "source_ids" in properties:
                        properties["source_ids"]["items"]["enum"] = list(aliases)
                    for child in value.values():
                        if isinstance(child, dict):
                            bind(child)
                        elif isinstance(child, list):
                            for entry in child:
                                bind(entry)

                bind(result)
                return result

        schema = SourceBoundSchema
        payload = {
            "task": task,
            "sources": {k: v.text for k, v in aliases.items()},
            "source_metadata": {
                k: {
                    "source_type": v.source_type,
                    "item_id": v.item_id,
                    "locator": v.locator,
                    "group_id": v.group_id,
                }
                for k, v in aliases.items()
            },
            **extra,
        }
        if sum(len(b.text) for b in blocks) > self.max_source_chars:
            raise ValueError("Editorial source budget exceeded; do not silently truncate")
        prompt = (
            PROMPTS
            / f"editorial_{'extract' if task == 'extract' else 'patch' if task == 'patch' else 'write'}.md"
        ).read_text(encoding="utf-8")
        prompt += (
            "\nsource_id/source_ids 只能使用以下来源键："
            + ", ".join(aliases)
            + "。外层 source 标签或 case/card 标识不是片段 ID。"
        )
        record = {
            "task": task,
            "prompt": prompt,
            "input": payload,
            "schema": schema.model_json_schema(),
            "source_map": {k: v.source_id for k, v in aliases.items()},
            "response": None,
            "error": None,
        }
        try:
            response = self.harness.run_structured(
                "research", prompt, json.dumps(payload, ensure_ascii=False), schema, self.budget
            )
            record["response"] = response.model_dump(mode="json")

            def resolve(value):
                if isinstance(value, dict):
                    result = {}
                    for key, v in value.items():
                        if key == "source_id":
                            result[key] = aliases[v].source_id
                        elif key == "source_ids":
                            result[key] = [aliases[s].source_id for s in v]
                        else:
                            result[key] = resolve(v)
                    return result
                if isinstance(value, list):
                    return [resolve(v) for v in value]
                return value

            return resolve(record["response"])
        except Exception as exc:
            record["error"] = type(exc).__name__
            raise
        finally:
            self.attempts.append(record)

    def write(self, case_id: str, title: str, items: list[EvidenceItem]):
        if case_id != self.budget.card_id:
            raise ValueError("Editorial budget belongs to another case")
        self.attempts = []
        catalog = catalog_from_items(items)
        document = EditorialDocument(revision=1, fields={})
        experiments, problems, requirements, patches = [], [], [], []
        extraction_catalog = SourceCatalog(blocks=_prose_blocks(catalog, author_only=True))
        groups = [
            blocks
            for blocks in extraction_catalog.groups().values()
            if blocks[0].source_type in {"pr_body", "arxiv_section", "arxiv_table"}
            and any(_measurement_candidate(b.text) for b in blocks)
        ]
        if len(groups) > self.max_groups:
            problems.append(
                _issue(
                    "sources",
                    "group_limit",
                    "Some source groups exceed the configured extraction limit",
                )
            )
        for n, blocks in enumerate(groups[: self.max_groups]):
            try:
                local_ids = {b.source_id for b in blocks}
                parent_ids = {a for b in blocks for a in b.ancestry} - local_ids
                if parent_ids:
                    problems.append(
                        _issue(
                            f"group{n}",
                            "inherited_context_unbound",
                            "Ancestor heading context is not bound by this extractor: "
                            + ", ".join(sorted(parent_ids)),
                        )
                    )
                locked = explicit_metrics(blocks)
                if locked:
                    covered = {r.source_id for metric in locked for r in metric.evidence}
                    uncovered = [
                        b.source_id
                        for b in blocks
                        if b.source_id not in covered and _measurement_candidate(b.text)
                    ]
                    if uncovered:
                        problems.append(
                            _issue(
                                f"group{n}",
                                "uncovered_measurements",
                                "Locked metrics do not cover other possible measurements: "
                                + ", ".join(uncovered),
                            )
                        )
                output = self._call(
                    "extract",
                    blocks,
                    ContextExtraction if locked else Extraction,
                    locked_metrics=[m.model_dump(mode="json") for m in locked],
                )
                if output["gaps"]:
                    problems.append(
                        _issue(f"group{n}", "extraction_gap", "; ".join(output["gaps"]))
                    )
                for j, raw in enumerate(output["experiments"]):
                    if locked:
                        raw["metrics"] = [m.model_dump(mode="json") for m in locked]
                    experiment = ExperimentRecord.model_validate(
                        {
                            **raw,
                            "experiment_id": f"e{n + 1}.{j + 1}",
                            "group_id": blocks[0].group_id,
                        }
                    )
                    experiment = bind_explicit_conditions(experiment, blocks)
                    checked = validate_experiment(experiment, catalog)
                    if checked.structural_pass:
                        experiments.append(experiment)
                    else:
                        problems.extend(checked.issues)
            except Exception as exc:
                problems.append(_issue(f"group{n}", "extraction_failed", type(exc).__name__))
        representative = None
        if experiments:
            representative = max(
                experiments, key=lambda e: sum(m.kind == "comparison" for m in e.metrics)
            )
            measurement, requirements = render_experiment(representative, catalog)
            document.fields["measurement"] = measurement
            other_groups = {
                g[0].group_id for g in groups if g[0].group_id != representative.group_id
            }
            all_prose = [b for b in _prose_blocks(catalog) if b.group_id not in other_groups]
            prose_catalog = SourceCatalog(blocks=all_prose)
            requirements += prose_requirements(prose_catalog)
            author = [b for b in _prose_blocks(catalog, True) if b.group_id not in other_groups]
            for task, fields, blocks in [
                ("opening", ["headline", "location", "problem", "method"], author),
                ("boundaries", ["scope", "delivery", "attribution"], all_prose),
                ("validation", ["validation", "interpretation"], author),
            ]:
                schema = create_model(
                    "_Editorial" + task.title(),
                    __base__=Contract,
                    **{k: (EditorialField | None, ...) for k in fields},
                )
                needed = [
                    r.model_dump(mode="json", exclude={"evidence"})
                    for r in requirements
                    if r.target_field in fields
                ]
                try:
                    result = self._call(
                        task,
                        blocks,
                        schema,
                        fields=fields,
                        required=needed,
                        representative=representative.model_dump(mode="json"),
                    )
                    for name, value in result.items():
                        if value is not None:
                            document.fields[name] = EditorialField.model_validate(value)
                except Exception as exc:
                    problems.append(_issue(task, "writing_failed", type(exc).__name__))
            for key in ("location", "problem", "method"):
                if key not in document.fields:
                    problems.append(
                        _issue(key, "missing_field", "Missing required explanatory field")
                    )
            # A patch is an edit proposal, never a model-issued acceptance verdict.
            for target in list(
                dict.fromkeys(
                    i.target_field
                    for i in validate_document(document, requirements, catalog).issues
                )
            )[: self.max_patches]:
                if target not in document.fields or target == "measurement":
                    continue
                issues = validate_document(document, requirements, catalog).issues
                selected = [i for i in issues if i.target_field == target]
                current = document.fields[target]
                record = {
                    "target": target,
                    "before_digest": document_digest(document),
                    "status": "rejected",
                    "reason": None,
                }
                try:
                    patch_sources = (
                        all_prose if target in {"scope", "delivery", "attribution"} else author
                    )
                    # Patch inputs use the same short IDs as this request; never
                    # ask the model to invent a full source hash or document digest.
                    aliases = {b.source_id: f"s{i + 1}" for i, b in enumerate(patch_sources)}
                    old = current.model_dump(mode="json")
                    old["source_ids"] = [aliases[s] for s in current.source_ids if s in aliases]
                    replacement = self._call(
                        "patch",
                        patch_sources,
                        Replacement,
                        current=old,
                        target=target,
                        issues=[i.model_dump(mode="json") for i in selected],
                        required=[
                            r.model_dump(mode="json", exclude={"evidence"})
                            for r in requirements
                            if r.target_field == target
                        ],
                    )
                    proposal = ScopedPatch(
                        expected_digest=record["before_digest"],
                        target_field=target,
                        replacement=EditorialField.model_validate(replacement["replacement"]),
                        issue_ids=[i.issue_id for i in selected],
                    )
                    document = apply_patch(document, proposal, requirements, catalog, issues)
                    record["status"] = "accepted_structurally"
                except Exception as exc:
                    record["reason"] = str(exc) if type(exc) is ValueError else type(exc).__name__
                patches.append(record)
        else:
            problems.append(
                _issue(
                    "measurement",
                    "no_bound_experiment",
                    "No source-bound experiment available; prose generation skipped",
                )
            )
        problems += validate_document(document, requirements, catalog).issues
        return EditorialResult(
            case_id=case_id,
            title=title,
            catalog=catalog,
            experiments=experiments,
            representative_id=representative.experiment_id if representative else None,
            document=document,
            requirements=requirements,
            issues=problems,
            attempts=self.attempts,
            patches=patches,
        )
