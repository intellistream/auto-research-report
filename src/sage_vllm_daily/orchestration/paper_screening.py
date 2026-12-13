"""Run the ordinary paper screen MapFunction as a genuine recovery-only SAGE stage."""

import copy
import json
import math
import os
import stat
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

from sage.foundation import BatchFunction, SinkFunction
from sage.runtime import LocalEnvironment, StopSignal

from sage_vllm_daily.config import BACKENDS, REPORT_BACKENDS, ModelConfig
from sage_vllm_daily.contracts.paper_screening import (
    _usage_sum,
    _validate_journal,
    billing_sum,
    candidate_fingerprint,
    canonical,
    digest,
    domain_exclusion,
    selection_readiness,
    selection_references,
    sha,
    validate_material_usage,
    validate_selection,
)
from sage_vllm_daily.operators.search._paper_screen_sources import (
    make_source_snapshot_replay,
    refresh_fixed_version_sources,
    write,
)
from sage_vllm_daily.operators.search.paper_high_value import (
    PaperHighValueScreen,
    screen_one_candidate,
)
from sage_vllm_daily.orchestration.source_review import _fulltext_title, read_source_supplement


class _PaperScreenSource(BatchFunction):
    def __init__(self, cards, reader_checkpoint):
        super().__init__()
        self.cards, self.reader_checkpoint, self.done = cards, reader_checkpoint, False

    def execute(self):
        if self.done:
            return StopSignal("paper-screen-complete")
        self.done = True
        return {
            "_paper_screen_cards": self.cards,
            "_paper_screen_reader_checkpoint": self.reader_checkpoint,
        }


class _PaperScreenSink(SinkFunction):
    def execute(self, batch):
        reference = batch["_paper_screen_selection"]
        if sha(Path(reference["path"]).read_bytes()) != reference["sha256"]:
            raise ValueError("paper_screen_output_changed")


def screen_cards(
    cards_or_path,
    *,
    day,
    collection_path,
    reader_checkpoint=None,
    state_dir=None,
    output_dir,
    config,
    evidence_packet=None,
    history=None,
):
    environment = LocalEnvironment("paper-high-value-" + uuid4().hex[:12])
    try:
        environment.from_batch(_PaperScreenSource, cards_or_path, reader_checkpoint).map(
            PaperHighValueScreen,
            config,
            day=day,
            collection_path=collection_path,
            output_dir=output_dir,
            state_dir=state_dir,
            history_path=history,
            evidence_packet=evidence_packet,
            source_supplement_reader=read_source_supplement,
            title_normalizer=_fulltext_title,
        ).sink(_PaperScreenSink)
        environment.submit(autostop=True)
    finally:
        environment.close()
    result = Path(output_dir) / "selection.json"
    if not result.is_file():
        raise RuntimeError("SAGE paper screen finished without a sealed selection")
    return result


def _inside(path, root, *, file=False):
    path = Path(path)
    if not path.is_absolute():
        path = Path.cwd() / path
    if any(
        p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction())
        for p in (path, *path.parents)
    ):
        raise ValueError("paper_screen_path_symlink")
    resolved = path.resolve()
    if not resolved.is_relative_to(root) or (
        file and (not resolved.is_file() or not stat.S_ISREG(resolved.stat().st_mode))
    ):
        raise ValueError("paper_screen_path_outside_data_root")
    return resolved


@contextmanager
def _generator_lock(root):
    """Same OS lock and path as the scheduler's generator.lock."""
    path = _inside(root / "generator.lock", root)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    stream = os.fdopen(fd, "r+b", buffering=0)
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            if not os.fstat(fd).st_size:
                stream.write(b"\0")
            stream.seek(0)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                raise ValueError("paper_screen_generator_busy") from None
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("paper_screen_generator_busy") from None
        locked = True
        yield
    finally:
        if locked:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        stream.close()


def _selection_inputs(path, checksum, root, day, *, replay=None):
    path = _inside(path, root, file=True)
    raw = path.read_bytes()
    if sha(raw) != checksum:
        raise ValueError("paper_screen_selection_sha256")
    audit = json.loads(raw)
    # Check original, unresolved names before the portable manifest normalizes them.
    for name, expected in audit.get("files_sha256", {}).items():
        bound = _inside(name, root, file=True)
        if sha(bound.read_bytes()) != expected:
            raise ValueError("paper_screen_reference_changed")
    references = selection_references(audit)
    input_path = _inside(audit["inputs_ref"]["path"], root, file=True)
    inputs = json.loads(input_path.read_bytes())
    parent = _inside(inputs["parent_cards_ref"]["path"], root, file=True)
    validate_selection(
        path,
        parent,
        day=day,
        collection_path=inputs["collection"]["path"],
        source_snapshot_replay=replay
        or make_source_snapshot_replay(
            source_supplement_reader=read_source_supplement, title_normalizer=_fulltext_title
        ),
    )
    if sha(path.read_bytes()) != checksum or any(
        sha(Path(p).read_bytes()) != s for p, s in references.items()
    ):
        raise ValueError("paper_screen_selection_changed_during_validation")
    return path, audit, inputs


def _model_binding(config):
    model = {
        key: value
        for key, value in asdict(config).items()
        if key not in {"proxy", "longcat_native_tools"}
    }
    return {
        **model,
        "role": "research",
        "temperature": 0,
        "max_tokens": min(config.max_tokens, 1536),
    }


def _references(inputs, decisions):
    """Rebuild the exact /1 manifest without unused references from the parent inputs."""
    refs = {inputs["parent_cards_ref"]["path"]: inputs["parent_cards_ref"]["sha256"]}
    archive = Path(inputs["collection"]["path"])
    refs[str(archive / "manifest.json")] = inputs["collection"]["manifest_sha256"]
    refs.update(
        {
            str(archive / name): value
            for name, value in json.loads((archive / "manifest.json").read_bytes())["files"].items()
        }
    )
    refs.update(inputs.get("source_files", {}))
    reader = inputs.get("reader_checkpoint_ref")
    if reader:
        refs.update(
            {
                str(Path(reader["path"]) / name): value
                for name, value in reader["files_sha256"].items()
            }
        )
    for candidate in inputs["candidates"].values():
        usage = candidate.get("material_usage", {})
        if "acquisition_ref" in usage:
            ref = usage["acquisition_ref"]
            refs[ref["path"]] = ref["sha256"]
            for document in usage["acquisition_documents"]:
                ref = document["raw_ref"]
                refs[ref["path"]] = ref["sha256"]
        for proof in candidate["source_proof_refs"]:
            refs[proof["path"]] = proof["sha256"]
            for document in json.loads(Path(proof["path"]).read_bytes())["documents"]:
                for key in ("raw_ref", "http_receipts_ref"):
                    if key in document:
                        ref = document[key]
                        refs[ref["path"]] = ref["sha256"]
    for row in decisions:
        for ref in [
            *row["cache_lineage"],
            *row["superseded_usage_refs"],
            *row["attempt_journal_refs"],
            *([row["final_ref"]] if row["final_ref"] else []),
        ]:
            refs[ref["path"]] = ref["sha256"]
            if "candidate_inputs_ref" in ref:
                historical = ref["candidate_inputs_ref"]
                refs[historical["path"]] = historical["sha256"]
    return refs


def validate_resolve_receipt(receipt, old, new, old_inputs, new_inputs):
    """Verify the delta independently of the selection's historical attempt totals."""
    if receipt.get("schema_version") != "resolve-paper-screen-once/1":
        raise ValueError("paper_screen_resolve_receipt_schema")
    if (
        type(receipt.get("new_request_count")) is not int
        or receipt["new_request_count"] < 0
        or type(receipt.get("new_http_requests")) is not int
        or receipt["new_http_requests"] < 0
        or receipt.get("status") != new["status"]
        or not all(
            type(receipt.get(k)) in (int, float) and math.isfinite(receipt[k])
            for k in ("max_seconds", "deadline_monotonic", "elapsed_seconds")
        )
        or not 0 < receipt["max_seconds"] <= 600
        or receipt["elapsed_seconds"] < 0
    ):
        raise ValueError("paper_screen_resolve_receipt_values")
    if (
        sha(Path(receipt["old_selection_ref"]["path"]).read_bytes())
        != receipt["old_selection_ref"]["sha256"]
        or sha(canonical(new) + b"\n") != receipt["new_selection_ref"]["sha256"]
        or receipt.get("preserved_drift_count") != 0
    ):
        raise ValueError("paper_screen_resolve_receipt_binding")
    targets = receipt["target_card_ids"]
    if (
        not targets
        or targets != sorted(set(targets))
        or not set(targets) <= set(old["pending_card_ids"])
    ):
        raise ValueError("paper_screen_resolve_target_scope")
    before = {row["card_id"]: row for row in old["decisions"]}
    after = {row["card_id"]: row for row in new["decisions"]}
    processed = receipt["processed_card_ids"]
    if processed != sorted(set(processed)) or not set(processed) <= set(targets):
        raise ValueError("paper_screen_resolve_processed_scope")
    preserved = sorted(set(before) - set(targets))
    expected = {
        cid: digest({"candidate": old_inputs["candidates"][cid], "decision": before[cid]})
        for cid in preserved
    }
    if (
        set(before) != set(after)
        or receipt["preserved_sha256"] != expected
        or any(
            before[cid] != after[cid]
            or old_inputs["candidates"][cid] != new_inputs["candidates"][cid]
            for cid in preserved
        )
    ):
        raise ValueError("paper_screen_resolve_preserved_drift")
    for key in set(old_inputs) - {"candidates"}:
        if old_inputs[key] != new_inputs[key]:
            raise ValueError("paper_screen_resolve_frozen_inputs")
    for cid in set(targets) - set(processed):
        if (
            before[cid] != after[cid]
            or old_inputs["candidates"][cid] != new_inputs["candidates"][cid]
        ):
            raise ValueError("paper_screen_resolve_unstarted_drift")
    refs = receipt["new_journal_refs"]
    if len({ref["path"] for ref in refs}) != len(refs):
        raise ValueError("paper_selection_duplicate_usage_journal")
    expected_refs = [
        ref for cid in receipt["processed_card_ids"] for ref in after[cid]["attempt_journal_refs"]
    ]
    if refs != expected_refs:
        raise ValueError("paper_screen_resolve_request_refs")
    journal_candidates = {
        ref["path"]: new_inputs["candidates"][cid]
        for cid in processed
        for ref in after[cid]["attempt_journal_refs"]
    }
    journals = [
        _validate_journal(ref, None, None, candidate=journal_candidates[ref["path"]])
        for ref in refs
    ]
    if (
        receipt["new_request_count"] != sum(j["usage"]["requests"] for j in journals)
        or any(j["usage"]["requests"] > 1 for j in journals)
        or receipt["new_billing"] != billing_sum([j["billing"] for j in journals])
    ):
        raise ValueError("paper_screen_resolve_new_ledger")
    for cid in targets:
        for key in ("candidate_sha256", "arxiv_id", "version", "title", "url"):
            if old_inputs["candidates"][cid][key] != new_inputs["candidates"][cid][key]:
                raise ValueError("paper_screen_resolve_parent_changed")
    old_journals = {
        ref["path"]
        for row in before.values()
        for key in ("cache_lineage", "attempt_journal_refs", "superseded_usage_refs")
        for ref in row[key]
    }
    if old_journals.intersection(ref["path"] for ref in refs):
        raise ValueError("paper_screen_resolve_reused_old_request")
    for cid, journal in zip(processed, journals, strict=True):
        if (
            after[cid]["status"] != "pending"
            and journal["usage"]["requests"] != 1
            and domain_exclusion(cid, new_inputs["candidates"][cid]) != journal["decision"]
        ):
            raise ValueError("paper_selection_judgment_never_ran")
    acquisitions = receipt["source_acquisitions"]
    if len({a["card_id"] for a in acquisitions}) != len(acquisitions):
        raise ValueError("paper_screen_resolve_duplicate_acquisition")
    for acquisition in acquisitions:
        cid = acquisition["card_id"]
        if cid not in targets:
            raise ValueError("paper_screen_resolve_acquisition_scope")
        validate_material_usage(acquisition["usage"], new_inputs["candidates"][cid])
        if acquisition["usage"]["http_requests"] > 6:
            raise ValueError("paper_screen_resolve_http_budget")
    if receipt["new_http_requests"] != sum(a["usage"]["http_requests"] for a in acquisitions):
        raise ValueError("paper_screen_resolve_http_ledger")
    return receipt


def resolve_paper_screen_once(
    selection_checkpoint,
    selection_sha256,
    *,
    day,
    data_root,
    output_dir,
    config,
    card_ids=None,
    max_seconds=300,
    refresh_sources="none",
    max_source_requests=6,
):
    """Resolve only named pending papers, once each, into a new sealed /1 archive."""
    if (
        isinstance(max_seconds, bool)
        or not math.isfinite(max_seconds)
        or not 0 < max_seconds <= 600
    ):
        raise ValueError("paper_screen_max_seconds")
    if (
        refresh_sources not in {"none", "missing"}
        or type(max_source_requests) is not int
        or not 1 <= max_source_requests <= 6
    ):
        raise ValueError("paper_screen_source_budget")
    day = date.fromisoformat(str(day))
    started = time.monotonic()
    deadline = started + max_seconds
    replay = make_source_snapshot_replay(
        source_supplement_reader=read_source_supplement,
        title_normalizer=_fulltext_title,
        deadline=deadline,
    )
    root = Path(data_root)
    if not root.is_absolute():
        root = Path.cwd() / root
    root = _inside(root, root.resolve())
    if not root.is_dir():
        raise ValueError("paper_screen_data_root")
    output = _inside(output_dir, root)
    path, old, old_inputs = _selection_inputs(
        selection_checkpoint, selection_sha256, root, day, replay=replay
    )
    if (
        output.exists()
        or output == path.parent
        or output.is_relative_to(path.parent)
        or path.parent.is_relative_to(output)
    ):
        raise ValueError("paper_screen_output_exists_or_overlaps")
    targets = sorted(old["pending_card_ids"] if card_ids is None else card_ids)
    if (
        not targets
        or len(targets) != len(set(targets))
        or not set(targets) <= set(old["pending_card_ids"])
    ):
        raise ValueError("paper_screen_card_ids")
    if digest(_model_binding(config)) != old_inputs["model_fingerprint"]:
        raise ValueError("paper_screen_model_fingerprint")
    with _generator_lock(root):
        # Recheck queued inputs under the shared lock before any request or output.
        path, old, old_inputs = _selection_inputs(path, selection_sha256, root, day, replay=replay)
        return _resolve_locked(
            path,
            old,
            old_inputs,
            targets,
            root,
            output,
            config,
            max_seconds,
            refresh_sources,
            max_source_requests,
            started,
            deadline,
            replay,
        )


def _resolve_locked(
    path,
    old,
    old_inputs,
    targets,
    root,
    output,
    config,
    max_seconds,
    refresh_sources,
    max_source_requests,
    started,
    deadline,
    replay,
):
    identity = {
        "selection_sha256": sha(path.read_bytes()),
        "targets": targets,
        "refresh_sources": refresh_sources,
        "model_fingerprint": old["model_fingerprint"],
        "max_source_requests": max_source_requests,
    }
    state = _inside(root / "paper-screen-resolve" / old["day"], root)
    state.mkdir(parents=True, exist_ok=True)
    matching = state / digest(identity)
    matching.mkdir(exist_ok=True)
    incomplete = [
        p for p in matching.iterdir() if p.is_dir() and not (p / "completed.json").exists()
    ]
    if len(incomplete) > 1:
        raise ValueError("paper_screen_multiple_incomplete_operations")
    operation = incomplete[0] if incomplete else matching / uuid4().hex
    _inside(operation, root)
    operation.mkdir(exist_ok=True)
    write(operation / "identity.json", identity)
    inputs, audit = copy.deepcopy(old_inputs), copy.deepcopy(old)
    by_id = {row["card_id"]: row for row in audit["decisions"]}
    processed, new_refs, http_requests, acquisitions = [], [], 0, []
    for cid in targets:
        if deadline - time.monotonic() < 0.05:
            break
        candidate = inputs["candidates"][cid]
        candidate_path = operation / (digest(cid) + ".candidate.json")
        if candidate_path.exists():
            candidate = json.loads(_inside(candidate_path, root, file=True).read_bytes())
            # An interrupted operation's local staging files are untrusted too.
            from sage_vllm_daily.operators.search._paper_screen_sources import (
                validate_refreshed_candidate,
            )

            validate_refreshed_candidate(
                old_inputs["candidates"][cid],
                candidate,
                data_root=root,
                source_snapshot_replay=replay,
            )
        else:
            if refresh_sources == "missing" and not candidate["substantive_sources"]:
                source_dir = _inside(state / "sources" / digest([cid, candidate["title"]]), root)
                try:
                    candidate, _ = refresh_fixed_version_sources(
                        candidate,
                        directory=source_dir,
                        deadline=deadline,
                        max_source_requests=max_source_requests,
                        source_snapshot_replay=replay,
                    )
                except Exception as error:
                    from sage_vllm_daily.lookup.arxiv import source_error_code

                    # This paper stays pending. Other targets still get a sealed result.
                    candidate = copy.deepcopy(candidate)
                    candidate["material_error"] = source_error_code(error)
                    candidate["material_usage"] = {
                        **getattr(error, "material_usage", {"http_requests": 0}),
                        "error_code": candidate["material_error"],
                    }
            write(candidate_path, candidate)
        http_requests += (
            candidate.get("material_usage", {}).get("http_requests", 0)
            if refresh_sources == "missing"
            and not old_inputs["candidates"][cid]["substantive_sources"]
            else 0
        )
        if (
            refresh_sources == "missing"
            and not old_inputs["candidates"][cid]["substantive_sources"]
        ):
            acquisitions.append({"card_id": cid, "usage": candidate["material_usage"]})
        fingerprint = candidate_fingerprint(
            cid, candidate, inputs["history_sha256"], inputs["model_fingerprint"]
        )
        prior, superseded, previous_error, previous_reply = [], [], None, None
        previous_refs = [
            *by_id[cid]["cache_lineage"],
            *by_id[cid]["superseded_usage_refs"],
            *by_id[cid]["attempt_journal_refs"],
        ]
        for ref in {ref["path"]: ref for ref in previous_refs}.values():
            journal = json.loads(Path(ref["path"]).read_bytes())
            if (
                journal["fingerprint"] != fingerprint
                and journal["fingerprint"] == by_id[cid]["input_fingerprint"]
            ):
                # Bind the old journal to its sealed inputs, before replacing the candidate.
                ref = {
                    **ref,
                    "candidate_inputs_ref": old["inputs_ref"],
                    "candidate_policy_sha256": by_id[cid].get(
                        "decision_policy_sha256", old["policy_sha256"]
                    ),
                }
            (prior if journal["fingerprint"] == fingerprint else superseded).append(ref)
            if journal["calls"]:
                previous_error = journal["calls"][-1].get("error_code")
                previous_reply = journal["calls"][-1].get("reply")
        # Do not replace an unstarted target merely because source acquisition consumed the budget.
        directory = _inside(operation / fingerprint, root)
        journal_path = directory / f"attempt-{len(prior) + 1:04}.json"
        if deadline - time.monotonic() < 0.05 and not journal_path.exists():
            break
        row = screen_one_candidate(
            cid,
            candidate,
            fingerprint=fingerprint,
            directory=directory,
            config=config,
            history=inputs["history"],
            prior_refs=prior,
            superseded_refs=superseded,
            max_attempts=1,
            deadline=deadline,
            recover=True,
            recovery_index=_inside(operation / "journal-index" / (fingerprint + ".json"), root),
            previous_error=previous_error,
            previous_reply=previous_reply,
        )
        inputs["candidates"][cid] = candidate
        by_id[cid] = row
        processed.append(cid)
        new_refs.extend(row["attempt_journal_refs"])
    decisions = [by_id[row["card_id"]] for row in old["decisions"]]
    audit["decisions"] = decisions
    for field, status in (
        ("selected_card_ids", "keep"),
        ("excluded_card_ids", "exclude"),
        ("pending_card_ids", "pending"),
    ):
        audit[field] = sorted(cid for cid, row in by_id.items() if row["status"] == status)
    audit["status"] = "pending" if audit["pending_card_ids"] else "complete"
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
    audit["required_native_ids"] = (
        audit["archive_paper_ids"] if audit["mode"] == "recovery" else audit["selected_card_ids"]
    )
    for field, total in (("usage", _usage_sum), ("billing", billing_sum)):
        audit[field] = {
            part: total([row[field][part] for row in decisions])
            for part in ("prior", "attempt", "cumulative")
        }
    output.mkdir(parents=True, exist_ok=False)
    input_ref = write(output / "inputs.json", inputs)
    audit["inputs_ref"] = input_ref
    audit["journal_refs"] = list(
        {ref["path"]: ref for ref in [*old["journal_refs"], *new_refs]}.values()
    )
    audit["files_sha256"] = {
        **_references(inputs, decisions),
        input_ref["path"]: input_ref["sha256"],
    }
    for ref in audit["journal_refs"]:
        audit["files_sha256"][ref["path"]] = ref["sha256"]
    for name in audit["files_sha256"]:
        _inside(name, root, file=True)
    validate_selection(
        audit,
        inputs["parent_cards_ref"]["path"],
        day=old["day"],
        collection_path=inputs["collection"]["path"],
        source_snapshot_replay=replay,
    )
    # Recheck the immutable parent and its references after requests, before publishing.
    _selection_inputs(path, identity["selection_sha256"], root, old["day"], replay=replay)
    journals = [_validate_journal(ref, None, None) for ref in new_refs]
    receipt = {
        "schema_version": "resolve-paper-screen-once/1",
        "old_selection_ref": {"path": str(path), "sha256": identity["selection_sha256"]},
        "new_selection_ref": {
            "path": str(output / "selection.json"),
            "sha256": sha(canonical(audit) + b"\n"),
        },
        "target_card_ids": targets,
        "processed_card_ids": processed,
        "preserved_sha256": {
            cid: digest({"candidate": old_inputs["candidates"][cid], "decision": row})
            for cid, row in {r["card_id"]: r for r in old["decisions"]}.items()
            if cid not in targets
        },
        "preserved_drift_count": 0,
        "new_journal_refs": new_refs,
        "new_request_count": sum(j["usage"]["requests"] for j in journals),
        "new_billing": billing_sum([j["billing"] for j in journals]),
        "new_http_requests": http_requests,
        "source_acquisitions": acquisitions,
        "max_seconds": max_seconds,
        "deadline_monotonic": deadline,
        "elapsed_seconds": time.monotonic() - started,
        "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        "status": audit["status"],
    }
    validate_resolve_receipt(receipt, old, audit, old_inputs, inputs)
    write(output / "resolve-paper-screen-once.json", receipt)
    result = output / "selection.json"
    write(result, audit)
    write(operation / "completed.json", {"selection_ref": receipt["new_selection_ref"]})
    return result


def add_resolve_command(commands):
    parser = commands.add_parser(
        "resolve-paper-screen-once", help="Resolve sealed pending papers once each"
    )
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--selection-checkpoint", type=Path, required=True)
    parser.add_argument("--selection-sha256", required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--card-id", action="append")
    parser.add_argument("--model", required=True)
    parser.add_argument("--backend", choices=REPORT_BACKENDS, required=True)
    parser.add_argument("--max-seconds", type=float, default=300)
    parser.add_argument("--refresh-sources", choices=("none", "missing"), default="none")
    parser.add_argument("--max-source-requests", type=int, default=6)


def run_resolve_command(args):
    try:
        root = Path(args.data_root)
        if not root.is_absolute():
            root = Path.cwd() / root
        root = _inside(root, root.resolve())
        # Read only the hash-bound model here. The core performs full validation
        # and source replay inside its shared monotonic deadline.
        selection = _inside(args.selection_checkpoint, root, file=True)
        raw = selection.read_bytes()
        if sha(raw) != args.selection_sha256:
            raise ValueError("paper_screen_selection_sha256")
        input_ref = json.loads(raw)["inputs_ref"]
        input_path = _inside(input_ref["path"], root, file=True)
        raw_inputs = input_path.read_bytes()
        if sha(raw_inputs) != input_ref["sha256"]:
            raise ValueError("paper_screen_reference_changed")
        inputs = json.loads(raw_inputs)
        frozen = inputs["model"]
        if (
            frozen["model"] != args.model
            or frozen["base_url"] != BACKENDS[args.backend]
            or frozen["provider"] != args.backend
        ):
            raise ValueError("paper_screen_model_fingerprint")
        config = ModelConfig(
            **{key: frozen[key] for key in ModelConfig.__dataclass_fields__ if key in frozen}
        )
        path = resolve_paper_screen_once(
            args.selection_checkpoint,
            args.selection_sha256,
            day=args.date,
            data_root=args.data_root,
            output_dir=args.output,
            config=config,
            card_ids=args.card_id,
            max_seconds=args.max_seconds,
            refresh_sources=args.refresh_sources,
            max_source_requests=args.max_source_requests,
        )
        audit = json.loads(path.read_bytes())
    except (ValueError, OSError, KeyError, TypeError) as error:
        code = (
            "source drift (paper_screen_source_drift)"
            if str(error).startswith("paper_screen_source_drift")
            else type(error).__name__
        )
        print(f"Paper screen recovery rejected: {code}.", file=sys.stderr)
        print(
            json.dumps(
                {
                    "schema_version": "paper-screen-resolution/1",
                    "artifact_valid": False,
                    "state": "preflight_rejected",
                    "sealed": False,
                    "publication_ready": False,
                }
            )
        )
        return 2
    print(
        json.dumps(
            {
                "selection": str(path),
                "sha256": sha(path.read_bytes()),
                "status": audit["status"],
                "schema_version": "paper-screen-resolution/1",
                "artifact_valid": True,
                "sealed": True,
                "state": "sealed_pending" if audit["pending_card_ids"] else "sealed_complete",
                "pending_card_ids": audit["pending_card_ids"],
                "review_required": True,
                "publication_ready": False,
            }
        )
    )
    return 0 if audit["status"] == "complete" else 2
