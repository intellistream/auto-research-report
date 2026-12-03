"""Reuse an actual Kimi writer checkpoint, then run the native Flash review.

install_overview_checkpoint(generator, config) decorates one original generator.
Required config paths: report_dir (old run), response_file, state_file,
current_report_dir (new run); required digests: manifest_sha256,
response_sha256, state_sha256; and day. No model cache or release file is changed.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
from pathlib import Path

MODEL = "kimi-k3.1-pro"
POLICY = "flash-kimi-priority-v1"
IDENTITY = "daily-summary:bound"
QUALITATIVE = ("title_zh", "problem", "optimization")
RECEIPT_NAME = "kimi-overview-checkpoint-reuse.json"


class OverviewCheckpointRejected(RuntimeError):
    """A writer checkpoint cannot replace a new model request safely."""


def file_sha256(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise OverviewCheckpointRejected("Missing or symlink checkpoint artifact")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read(path):
    file_sha256(path)
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _hash(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _entries(report):
    result = {}
    for chapter in report["chapters"]:
        for group in chapter["groups"]:
            for entry in group["entries"]:
                card = entry["card"]
                if card["card_id"] in result:
                    raise OverviewCheckpointRejected("Duplicate old report identity")
                result[card["card_id"]] = card["content"]
    return result


def _paragraphs(candidate):
    """Only compare already emitted prose; no local writing or fact approval."""
    if not isinstance(candidate, dict) or set(candidate) != {"first", "second"}:
        raise OverviewCheckpointRejected("Writer checkpoint is not a complete bound overview")
    rows = []
    for slot in ("first", "second"):
        row = candidate[slot]
        if row is None and slot == "second":
            continue
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("lead"), str)
            or not isinstance(row.get("source_ids"), list)
            or not isinstance(row.get("examples"), list)
            or not row["examples"]
        ):
            raise OverviewCheckpointRejected("Writer checkpoint has an incomplete paragraph")
        examples = row["examples"]
        if any(
            not isinstance(e, dict)
            or set(e) != {"source_id", "text"}
            or not isinstance(e["text"], str)
            for e in examples
        ):
            raise OverviewCheckpointRejected("Writer checkpoint example is invalid")
        lead = row["lead"].strip()
        if "lead_parts" in row:
            parts = row["lead_parts"]
            if not isinstance(parts, list) or any(
                not isinstance(part, dict)
                or set(part) != {"source_id", "text"}
                or not isinstance(part["text"], str)
                for part in parts
            ):
                raise OverviewCheckpointRejected("Writer checkpoint lead parts are invalid")
            lead = "，".join(part["text"].strip().rstrip("。！？；，") for part in parts)
        sentences = [lead, *(e["text"].strip() for e in examples)]
        rows.append(
            {
                "text": "。".join(text.rstrip("。！？；") for text in sentences) + "。",
                "examples": copy.deepcopy(examples),
                "source_ids": list(
                    dict.fromkeys([*row["source_ids"], *(e["source_id"] for e in examples)])
                ),
            }
        )
    return rows


def remap_aliases(candidate, aliases):
    """Change structural references only, including nested lead_parts."""
    if isinstance(candidate, list):
        return [remap_aliases(value, aliases) for value in candidate]
    if not isinstance(candidate, dict):
        return candidate
    result = {}
    for key, value in candidate.items():
        if key == "source_id":
            if value not in aliases:
                raise OverviewCheckpointRejected("Checkpoint references an unknown source alias")
            result[key] = aliases[value]
        elif key == "source_ids":
            if not isinstance(value, list) or any(ref not in aliases for ref in value):
                raise OverviewCheckpointRejected("Checkpoint references unknown theme aliases")
            result[key] = [aliases[ref] for ref in value]
        else:
            result[key] = remap_aliases(value, aliases)
    return result


def _reviewed_example_subset(candidate, paragraphs):
    """Replay only example/reference deletions in the bound native review."""
    raw_paragraphs = _paragraphs(candidate)
    if not isinstance(paragraphs, list) or len(paragraphs) != len(raw_paragraphs):
        raise OverviewCheckpointRejected("Native review changed the paragraph count")
    derived = copy.deepcopy(candidate)
    changes = []
    slots = [slot for slot in ("first", "second") if candidate[slot] is not None]
    for slot, prior in zip(slots, paragraphs, strict=True):
        kept = prior.get("examples") if isinstance(prior, dict) else None
        if not isinstance(kept, list) or not kept:
            raise OverviewCheckpointRejected("Native review has no retained examples")
        raw_examples = candidate[slot]["examples"]
        retained, cursor = [], 0
        for example in kept:
            while cursor < len(raw_examples) and raw_examples[cursor] != example:
                cursor += 1
            if cursor == len(raw_examples):
                raise OverviewCheckpointRejected(
                    "Native examples are not an exact ordered writer subset"
                )
            retained.append(cursor)
            cursor += 1
        raw_refs = candidate[slot]["source_ids"]
        kept_refs = prior.get("source_ids")
        if any(
            not isinstance(refs, list)
            or not refs
            or not all(isinstance(ref, str) and ref for ref in refs)
            or len(refs) != len(set(refs))
            for refs in (raw_refs, kept_refs)
        ):
            raise OverviewCheckpointRejected("Native source references are invalid")
        reference_indices, cursor = [], 0
        for ref in kept_refs:
            while cursor < len(raw_refs) and raw_refs[cursor] != ref:
                cursor += 1
            if cursor == len(raw_refs):
                raise OverviewCheckpointRejected(
                    "Native source references are not an exact ordered writer subset"
                )
            reference_indices.append(cursor)
            cursor += 1
        if any(
            part["source_id"] not in kept_refs
            for part in [*kept, *candidate[slot].get("lead_parts", [])]
        ):
            raise OverviewCheckpointRejected(
                "Native source references omit retained prose evidence"
            )
        derived[slot]["examples"] = copy.deepcopy(kept)
        derived[slot]["source_ids"] = copy.deepcopy(kept_refs)
        changes.append(
            {
                "paragraph": slot,
                "retained_raw_indices": retained,
                "removed_examples": [
                    {"raw_index": index, "example": copy.deepcopy(example)}
                    for index, example in enumerate(raw_examples)
                    if index not in retained
                ],
                "source_ids": {
                    "raw": copy.deepcopy(raw_refs),
                    "retained": copy.deepcopy(kept_refs),
                    "retained_raw_indices": reference_indices,
                    "removed": [
                        {"raw_index": index, "source_id": ref}
                        for index, ref in enumerate(raw_refs)
                        if index not in reference_indices
                    ],
                },
            }
        )
    if _paragraphs(derived) != paragraphs:
        raise OverviewCheckpointRejected(
            "Native overview differs beyond removed examples/references"
        )
    return derived, {
        "operation": "bound-native-example-and-reference-deletion-only",
        "raw_candidate_sha256": _hash(candidate),
        "derived_candidate_sha256": _hash(derived),
        "bound_review_paragraphs_sha256": _hash(paragraphs),
        "raw_candidate_identical": derived == candidate,
        "paragraphs": changes,
    }


class KimiOverviewCheckpoint:
    def __init__(self, config):
        self.config = config
        self.old_dir = Path(config["report_dir"]).resolve()
        self.output = Path(config["current_report_dir"]).resolve()
        if self.output == self.old_dir or self.output.is_relative_to(self.old_dir):
            raise OverviewCheckpointRejected("Checkpoint receipt must belong to a new output")
        for path, checksum in (
            (self.old_dir / "manifest.json", config["manifest_sha256"]),
            (Path(config["response_file"]), config["response_sha256"]),
            (Path(config["state_file"]), config["state_sha256"]),
        ):
            if file_sha256(path) != checksum:
                raise OverviewCheckpointRejected("Checkpoint provenance checksum mismatch")
        manifest = _read(self.old_dir / "manifest.json")
        for name in (
            "report.json",
            "reader-delivery.json",
            "reader-overview-review.json",
            "model-routing.json",
        ):
            if manifest.get("artifacts", {}).get(name) != file_sha256(self.old_dir / name):
                raise OverviewCheckpointRejected("Old report artifact is not bound to its manifest")
        if any(
            manifest.get("checks", {}).get(key) != "passed"
            for key in (
                "reader_overview_sources",
                "reader_overview_theme_sentences",
            )
        ):
            raise OverviewCheckpointRejected("Old overview did not pass native source/theme checks")
        self.report = _read(self.old_dir / "report.json")
        if self.report.get("day") != config["day"] or self.report.get("synthetic") is not False:
            raise OverviewCheckpointRejected("Checkpoint report day/provenance mismatch")
        self.old_entries = _entries(self.report)
        self.old_delivery = _read(self.old_dir / "reader-delivery.json")
        self.old_review = _read(self.old_dir / "reader-overview-review.json")
        self.response = _read(config["response_file"])
        state = _read(config["state_file"])
        response = self.response
        if (
            set(response)
            != {"version", "policy", "model", "request_hash", "content", "trace_index"}
            or response["version"] != 1
            or response["policy"] != POLICY
            or response["model"] != MODEL
            or not isinstance(response["content"], str)
            or type(response["trace_index"]) is not int
            or response["trace_index"] < 0
        ):
            raise OverviewCheckpointRejected(
                "Writer checkpoint is not an actual supported Kimi response"
            )
        self.request_hash = response["request_hash"]
        if (
            not isinstance(self.request_hash, str)
            or len(self.request_hash) != 64
            or any(c not in "0123456789abcdef" for c in self.request_hash)
        ):
            raise OverviewCheckpointRejected("Invalid Kimi request hash")
        if (
            state.get("version") != 1
            or state.get("model") != MODEL
            or state.get("policy") != POLICY
            or type(state.get("deep_calls")) is not int
            or not 1 <= state["deep_calls"] <= 12
            or type(state.get("summary_calls")) is not int
            or not 1 <= state["summary_calls"] <= 2
            or state["summary_calls"] > state["deep_calls"]
            or self.request_hash not in state.get("completed_requests", [])
            or any(
                row.get("request_hash") == self.request_hash for row in state.get("failures", [])
            )
        ):
            raise OverviewCheckpointRejected(
                "Kimi response has no successful daily-budget provenance"
            )
        self.prior_budget = {
            "deep_calls": state["deep_calls"],
            "summary_calls": state["summary_calls"],
        }
        routes = _read(self.old_dir / "model-routing.json")["requests"]
        if not any(
            row.get("request_hash") == self.request_hash
            and row.get("model") == MODEL
            and row.get("prompt") == "summary_day"
            and row.get("identity") == IDENTITY
            and row.get("status") == "ok"
            and row.get("reason") == "global_summary"
            and row.get("cache_hit") is False
            for row in routes
        ):
            raise OverviewCheckpointRejected(
                "Old run does not record the original successful Kimi writer call"
            )
        self.candidate, self.derivation = _reviewed_example_subset(
            json.loads(response["content"]), self.old_review["paragraphs"]
        )
        if (
            "\n\n".join(row["text"] for row in self.old_review["paragraphs"])
            != self.report["summary"]
        ):
            raise OverviewCheckpointRejected(
                "Kimi JSON does not reproduce the already checked old overview"
            )
        self.selected_refs = set().union(
            *(set(row["source_ids"]) for row in self.old_review["paragraphs"])
        )
        self.aliases = None
        self.selected = None

    def prepare(self, entries):
        """Bind old aliases to unchanged, uniquely matched current source cards."""
        delivery = _read(self.output / "reader-delivery.json")
        aliases, selected = {}, {}
        for old_ref in sorted(self.selected_refs):
            card_id = self.old_review["sources"][old_ref]
            old = self.old_entries[card_id]
            matches = [
                index
                for index, entry in enumerate(entries, 1)
                if (entry.get("title"), entry.get("problem"), entry.get("optimization"))
                == (old["title_zh"], old["problem"], old["optimization"])
            ]
            if len(matches) != 1:
                raise OverviewCheckpointRejected(
                    "Selected overview qualitative fields changed or are ambiguous: " + card_id
                )
            current = delivery.get(card_id, {})
            previous = self.old_delivery[card_id]
            if (
                current.get("receipt", {}).get("status") != "verified"
                or previous.get("receipt", {}).get("status") != "verified"
                or current["receipt"].get("source_sha256")
                != previous["receipt"].get("source_sha256")
                or any(current.get("final", {}).get(key) != old[key] for key in QUALITATIVE)
            ):
                raise OverviewCheckpointRejected(
                    "Selected overview source/qualitative evidence changed: " + card_id
                )
            citations = (
                previous["receipt"].get("fields", {}).get("optimization", {}).get("citations", [])
            )
            expected_excerpts = list(
                dict.fromkeys(ref["quote"] for ref in citations if len(ref["quote"]) <= 1600)
            )[:2]
            if entries[matches[0] - 1].get("method_excerpts", []) != expected_excerpts:
                raise OverviewCheckpointRejected(
                    "Selected overview method excerpts changed: " + card_id
                )
            aliases[old_ref] = f"s{matches[0]}"
            selected[card_id] = {
                "source_sha256": current["receipt"]["source_sha256"],
                "qualitative_sha256": _hash({key: old[key] for key in QUALITATIVE}),
            }
        if len(set(aliases.values())) != len(aliases):
            raise OverviewCheckpointRejected("Selected overview source mapping is not unique")
        self.aliases, self.selected = aliases, selected

    def _receipt(self, value):
        self.output.mkdir(parents=True, exist_ok=True)
        destination = self.output / RECEIPT_NAME
        if destination.is_symlink():
            raise OverviewCheckpointRejected("Checkpoint receipt path is a symlink")
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=self.output, prefix=".overview-reuse-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)

    def review(self, generator, validate):
        if self.aliases is None:
            raise OverviewCheckpointRejected("Overview source mapping was not prepared")
        before = (generator._deep_calls, generator._summary_calls)
        if (
            type(before[0]) is not int
            or type(before[1]) is not int
            or not self.prior_budget["deep_calls"] <= before[0] <= 12
            or not self.prior_budget["summary_calls"] <= before[1] <= 2
            or before[1] > before[0]
        ):
            raise OverviewCheckpointRejected(
                "Current daily budget precedes or exceeds its checkpoint limits"
            )
        first_route = len(generator.routes)
        receipt = {
            "schema_version": "kimi-overview-writer-checkpoint/1",
            "status": "rechecking",
            "day": self.config["day"],
            "writer_model": MODEL,
            "writer_new_model_call": False,
            "original_request_hash": self.request_hash,
            "response_sha256": self.config["response_sha256"],
            "original_manifest_sha256": self.config["manifest_sha256"],
            "state_snapshot_sha256": self.config["state_sha256"],
            "raw_writer_text_sha256": hashlib.sha256(self.response["content"].encode()).hexdigest(),
            "writer_candidate_derivation": self.derivation,
            "old_source_alias_to_current": self.aliases,
            "selected_sources": self.selected,
            "prior_budget": self.prior_budget,
            "budget_before": {"deep_calls": before[0], "summary_calls": before[1]},
            "meaning": "Actual prior Kimi checkpoint reused with only bound native example/reference deletions; native source review runs again; external QA remains required",
        }
        self._receipt(receipt)
        try:
            candidate = remap_aliases(self.candidate, self.aliases)
            result = validate(json.dumps(candidate, ensure_ascii=False))
            if result != self.report["summary"]:
                raise OverviewCheckpointRejected(
                    "Native review changed or omitted the original Kimi prose"
                )
            if (generator._deep_calls, generator._summary_calls) != before:
                raise OverviewCheckpointRejected(
                    "Writer-checkpoint replay changed the deep-model budget"
                )
            new_routes = generator.routes[first_route:]
            fresh_reviews = [
                row
                for row in new_routes
                if row.get("prompt") == "summary_bound_review"
                and row.get("identity") == IDENTITY + ":facts"
                and row.get("model") == generator.client.config.model
                and row.get("status") == "ok"
                and row.get("cache_hit") is False
            ]
            if not fresh_reviews or any(row.get("model") == MODEL for row in new_routes):
                raise OverviewCheckpointRejected(
                    "Native live Flash review was not recorded independently"
                )
            expected = remap_aliases(self.old_review["paragraphs"], self.aliases)
            current = generator.reader_summary_review
            if not isinstance(current, list) or len(current) != len(expected):
                raise OverviewCheckpointRejected("Native overview review dropped a paragraph")
            for actual, prior in zip(current, expected, strict=True):
                refs = actual.get("source_ids")
                if (
                    actual.get("text") != prior["text"]
                    or actual.get("examples") != prior["examples"]
                    or actual.get("lead_verified") is False
                    or not isinstance(refs, list)
                    or not refs
                    or len(refs) != len(set(refs))
                    or not set(refs) <= set(prior["source_ids"])
                    or not {example["source_id"] for example in prior["examples"]} <= set(refs)
                ):
                    raise OverviewCheckpointRejected(
                        "Native review changed prose/examples or used unbound sources"
                    )
        except Exception as error:
            receipt.update(
                status="rejected",
                error_type=type(error).__name__,
                budget_after={
                    "deep_calls": generator._deep_calls,
                    "summary_calls": generator._summary_calls,
                },
            )
            self._receipt(receipt)
            raise OverviewCheckpointRejected(
                "Kimi writer checkpoint failed current native source review"
            ) from error
        receipt.update(
            status="native_source_review_passed",
            native_review_requests=fresh_reviews,
            budget_after={
                "deep_calls": generator._deep_calls,
                "summary_calls": generator._summary_calls,
            },
            reviewed_source_ids=[row["source_ids"] for row in generator.reader_summary_review],
            displayed_text_sha256=hashlib.sha256(result.encode()).hexdigest(),
        )
        self._receipt(receipt)
        return result


def install_overview_checkpoint(generator, config):
    """Only reuse the bound writer checkpoint; validation and Flash are native."""
    checkpoint = KimiOverviewCheckpoint(config)
    original_summarize = generator.summarize_reader
    original_validated = generator._validated

    def summarize_reader(entries):
        checkpoint.prepare(entries)
        return original_summarize(entries)

    def validated(prompt, payload, identity, validate, fallback, *, require_json, instruction=""):
        if prompt == "summary_day" and identity == IDENTITY:
            return checkpoint.review(generator, validate)
        if prompt in {"summary", "summary_day", "summary_single"}:
            raise OverviewCheckpointRejected(
                "Unexpected overview writer stage; no new Kimi request permitted"
            )
        return original_validated(
            prompt,
            payload,
            identity,
            validate,
            fallback,
            require_json=require_json,
            instruction=instruction,
        )

    generator.summarize_reader = summarize_reader
    generator._validated = validated
    return checkpoint
