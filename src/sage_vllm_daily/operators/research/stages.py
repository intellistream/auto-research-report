"""Public, read-only stage checkpoints; native paid reading stays in the Host.

Only machine references cross SAGE IPC. Public artifacts live separately from
checkpoints. No model, credential, transport or billing handle enters the child.
The Python reference reuses the frozen read-only serial adapter: the core
PythonStageRunner's model loop cannot run free tools without inventing receipts.
"""

from __future__ import annotations

import base64
import hashlib
import html
import importlib.metadata
import importlib.util
import json
import os
import tempfile
import time
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path

from research_agent_core.contracts import (
    CONTRACT_VERSION,
    Checkpoint,
    ExecutionStatus,
    ItemStatus,
    RunEnvelope,
    RunnerBackend,
    SettlementStatus,
    StageEnvelope,
    ToolCall,
    ToolEffect,
    ToolResult,
    ToolSpec,
    TrackKind,
)

from sage_vllm_daily.runtime.stage_runner import (
    SageStageRunner,
    StageAbort,
    StageItem,
    StagePlan,
    _aggregate,
    _SerialStage,
)
from sage_vllm_daily.topics.verification import ResearchDeadline

VERSION = "public-research-v1"
SOURCE_HASH = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
KINDS = ("retrieve", "screen", "read_shard")


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    ).hexdigest()


def semantic_fingerprint(value):
    """Exclude only native acquisition audit clocks; preserve every source date."""
    value = deepcopy(value)

    def visit(node):
        if isinstance(node, dict):
            acquisition = node.get("fullTextAcquisition", {})
            if isinstance(acquisition, dict):
                for receipt in acquisition.get("requests", []):
                    if isinstance(receipt, dict):
                        for key in ("started_at_utc", "finished_at_utc"):
                            receipt.pop(key, None)
            for child in node.values():
                visit(child)
        elif isinstance(node, list):
            for child in node:
                visit(child)

    visit(value)
    return fingerprint(value)


@dataclass(frozen=True)
class DeepStageOptions:
    directory: Path | None = None
    resume: bool = False
    cancellation: object | None = None
    grace_seconds: float = 0.2


class ResumeRejected(ValueError):
    pass


class _Cancellation:
    def __init__(self, supplied):
        self.supplied = supplied

    def is_cancelled(self):
        if self.supplied is None:
            return False
        return bool(self.supplied.is_cancelled())


class PublicResearchStages:
    """One owner, bounded serial read capabilities, content-free durable receipts.

    Callbacks are trusted public READ services, never a paid model callback.
    Native reading is fenced separately and its unresolved state is a sticky
    recovery barrier, not a second cost ledger or a fabricated billing receipt.
    """

    def __init__(self, backend, input_value, options=None, *, deadline=None):
        if type(backend) is not str or backend not in {"python", "sage"}:
            raise ValueError("deep_stage_backend must be python or sage")
        if backend == "sage":
            try:
                available = (
                    importlib.metadata.version("isage") == "0.3.2.4"
                    and importlib.util.find_spec("sage") is not None
                )
            except ImportError:
                available = False
            if not available:
                raise RuntimeError("SAGE public stages require isage 0.3.2.4")
        self.backend = backend
        self.options = options or DeepStageOptions()
        self.cancellation = _Cancellation(self.options.cancellation)
        self.deadline = deadline or time.time() + 300
        self.input_hash = fingerprint(input_value)
        self.run_id = "research-" + self.input_hash[:32]
        self.directory = Path(self.options.directory or tempfile.mkdtemp(prefix="research-stages-"))
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.directory.is_symlink():
            raise ValueError("stage directory must not be a symlink")
        self.directory = self.directory.resolve()
        self.artifacts = self.directory / "artifacts"
        self.artifacts.mkdir(exist_ok=True, mode=0o700)
        if self.artifacts.is_symlink():
            raise ValueError("artifact directory must not be a symlink")
        self.lock_path = self.directory / "active.lock"
        if self.lock_path.is_symlink():
            raise ValueError("stage lock symlink rejected")
        descriptor = os.open(
            self.lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(descriptor).st_size == 0:
                    os.write(descriptor, b"0")
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(descriptor)
            raise
        self._lock_descriptor = descriptor
        self._owns_lock = True
        self.cursor, self.seq = 0, 0
        self.metrics, self.errors, self.events = [], {}, []
        self.last_outcome = None
        self.records = []
        self.host_reading_pending = False
        self.host_model_intent = False
        self.host_unknown = False
        try:
            path = self.directory / "checkpoint.json"
            if self.options.resume:
                if path.is_symlink():
                    raise ResumeRejected("checkpoint symlink rejected")
                saved = json.loads(path.read_text(encoding="utf-8"))
                if (saved["input_hash"], saved["backend"], saved["version"]) != (
                    self.input_hash,
                    self.backend,
                    VERSION,
                ):
                    raise ResumeRejected("checkpoint input/backend/version mismatch")
                if saved.get("source_hash") != SOURCE_HASH:
                    raise ResumeRejected("checkpoint code version mismatch")
                if (
                    saved["host_model_intent"]
                    or saved["host_reading_pending"]
                    or any(
                        row["settlement_state"] == "pending"
                        or row["state"] in {"running", "cancelled"}
                        for row in saved["stages"]
                    )
                ):
                    raise ResumeRejected("unsettled or interrupted work requires reconciliation")
                self.records = saved["stages"]
                for index, row in enumerate(self.records):
                    checkpoint = Checkpoint.from_dict(row["checkpoint"])
                    if (
                        row["kind"] not in KINDS
                        or row["state"] not in {"completed", "failed"}
                        or checkpoint.run_id != self.run_id
                        or checkpoint.workflow_version != VERSION
                        or checkpoint.backend.value
                        != ("sage_isolated" if backend == "sage" else "python_direct")
                        or checkpoint.input_hash != row["input_hash"]
                        or checkpoint.artifact_revision != index
                        or any(
                            len(row[key]) != 64
                            or any(c not in "0123456789abcdef" for c in row[key])
                            for key in ("input_hash", "output_hash")
                        )
                    ):
                        raise ResumeRejected("invalid stage checkpoint")
                self.seq = saved["last_seq"]
            elif path.exists():
                raise ResumeRejected("existing run requires explicit resume")
            self._save()
        except BaseException:
            self.close()
            raise

    def close(self):
        if self._owns_lock:
            # Closing releases OS locks even after a crash. Keep the inode:
            # unlinking would permit two owners to lock different files.
            os.close(self._lock_descriptor)
            self._owns_lock = False

    def check(self):
        if self.cancellation.is_cancelled() or time.time() >= self.deadline:
            raise ResearchDeadline("public research stage cancelled or expired")

    def _atomic(self, path, value):
        descriptor, temporary = tempfile.mkstemp(dir=self.directory, prefix="write-")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(value, stream, ensure_ascii=False, sort_keys=True, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            if os.name != "nt":
                directory = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def _save(self):
        self._atomic(
            self.directory / "checkpoint.json",
            {
                "version": VERSION,
                "source_hash": SOURCE_HASH,
                "input_hash": self.input_hash,
                "backend": self.backend,
                "host_reading_pending": self.host_reading_pending,
                "host_model_intent": self.host_model_intent,
                "host_unknown": self.host_unknown,
                "last_seq": self.seq,
                "stages": self.records,
            },
        )

    def _emit(self, event):
        if (self.directory / "events.jsonl").is_symlink():
            raise ResumeRejected("event symlink rejected")
        self.seq = event.seq
        self.events.append(event)
        with (self.directory / "events.jsonl").open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(event.to_dict(), ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def fence_model(self, model):
        from sage_vllm_daily.topics.model_budget import CountedModel

        owner = self

        class HostModel(CountedModel):
            # Transparent decorator: retain the native counter/ledger and allow
            # the shared context adapter to unwrap the approved transport.
            def __init__(self):
                self.client = model

            def __getattr__(self, name):
                return getattr(model, name)

            def complete(self, *args, **kwargs):
                owner.check()
                if owner.options.resume:
                    raise ResumeRejected("paid Host work requires authoritative recovery context")
                if not owner.host_model_intent:
                    owner.host_model_intent = True
                    owner._save()
                from sage_vllm_daily.topics.evidence_reading import _unknown_reading_usage

                trace = getattr(getattr(model, "trace", None), "records", [])
                start = len(trace)
                try:
                    result = model.complete(*args, **kwargs)
                except Exception as error:
                    if _unknown_reading_usage(error, trace[start:]):
                        owner.host_unknown = True
                        owner._save()
                    raise
                if any(row.get("usage_unknown") for row in trace[start:]):
                    owner.host_unknown = True
                    owner._save()
                return result

        return HostModel()

    def stage(
        self, kind, values, execute, *, pending_ids=(), settled_ids=(), on_replay=None, context=None
    ):
        """Map each public item independently; all raw values stay in the host."""
        if kind not in KINDS:
            raise ValueError("unknown public stage")
        self.check()
        values = list(values)
        pending_ids, settled_ids = set(pending_ids), set(settled_ids)
        if any(
            type(index) is not int or not 0 <= index < len(values)
            for index in pending_ids | settled_ids
        ):
            raise ValueError("invalid settlement item")
        input_value = {
            "kind": kind,
            "values": values,
            "context": context,
            "pending": sorted(pending_ids),
            "settled": sorted(settled_ids),
        }
        digest = fingerprint(input_value)
        index = self.cursor
        self.cursor += 1
        if index < len(self.records):
            saved = self.records[index]
            if saved["kind"] != kind or saved["input_hash"] != digest:
                raise ResumeRejected("stage input mismatch")
            if saved["settlement_state"] == "pending" or saved["state"] in {"running", "cancelled"}:
                raise ResumeRejected("stage cannot be replayed")
            path = self.artifacts / (saved["output_hash"] + ".json")
            if path.is_symlink():
                raise ResumeRejected("artifact symlink rejected")
            outputs = json.loads(path.read_text(encoding="utf-8"))
            if fingerprint(outputs) != saved["output_hash"]:
                raise ResumeRejected("artifact hash mismatch")
            if on_replay:
                on_replay()
            return outputs
        ids = tuple(
            "item-" + fingerprint([number, value])[:40] for number, value in enumerate(values)
        )
        checkpoint = Checkpoint(
            contract_version=CONTRACT_VERSION,
            run_id=self.run_id,
            workflow_version=VERSION,
            backend=RunnerBackend.SAGE_ISOLATED
            if self.backend == "sage"
            else RunnerBackend.PYTHON_DIRECT,
            input_hash=digest,
            completed_steps=(),
            artifact_revision=index,
            billing_call_ids=(),
            last_durable_seq=self.seq,
            owner_epoch=1,
        )
        record = {
            "kind": kind,
            "input_hash": digest,
            "semantic_input_hash": semantic_fingerprint(input_value),
            "output_hash": "",
            "state": "running",
            "settlement_state": "not_required",
            "items": [],
            "checkpoint": checkpoint.to_dict(),
        }
        self.records.append(record)
        self._save()  # interruption cannot authorize re-execution of an active stage
        spec = ToolSpec(
            name="public_research_read",
            input_schema={"type": "object"},
            effect=ToolEffect.READ,
            permission_scope="public",
            cancellable=True,
        )
        outputs = [None] * len(values)
        pending_ids = set(pending_ids)
        settled_ids = set(settled_ids)
        owner = self

        class Read:
            def call_fenced(self, call, check):
                position = ids.index(call.arguments["item_id"])
                value = values[position]
                try:
                    check()
                    owner.check()
                    if position in pending_ids:
                        status, code = ItemStatus.PENDING, "usage_unknown"
                    else:
                        outputs[position] = execute(value)
                        check()
                        status, code = ItemStatus.OK, None
                except (StageAbort, ResearchDeadline):
                    raise StageAbort("cancelled") from None
                except Exception as error:
                    owner.errors[ids[position]] = error  # host-only; never persisted
                    status, code = ItemStatus.FAILED, "public_item_failed"
                return ToolResult(
                    call_id=call.call_id,
                    name=call.name,
                    status=status,
                    error_code=code,
                    preview="",
                    source_ref=ids[position],
                )

            def call(self, call):
                return self.call_fenced(call, owner.check)

        items = []
        for start in range(0, len(values), 32):
            subset = ids[start : start + 32]
            plan = StagePlan(
                digest,
                subset,
                (kind,),
                tuple(
                    StageItem(
                        identity,
                        kind,
                        (
                            ToolCall(
                                call_id=identity,
                                name=spec.name,
                                arguments={"item_id": identity},
                                permission_scope="public",
                            ),
                        ),
                    )
                    for identity in subset
                ),
            )
            envelope = StageEnvelope(
                run=RunEnvelope(
                    contract_version=CONTRACT_VERSION,
                    run_id=self.run_id,
                    track=TrackKind.DEEP_RESEARCH,
                    scope_ref="public",
                    workflow_version=VERSION,
                    backend=checkpoint.backend,
                    source_commit="code-" + SOURCE_HASH,
                    input_hash=digest,
                    deadline_epoch_s=self.deadline,
                    max_steps=max(1, len(subset)),
                    max_sends=1,
                ),
                stage_id=kind,
                attempt=1,
                fence=1,
                input_ref=digest,
                capability_names=(spec.name,),
            )
            if self.backend == "sage":
                runner = SageStageRunner(
                    plan,
                    {spec.name: spec},
                    max_items=32,
                    grace_seconds=self.options.grace_seconds,
                    sequence_start=self.seq,
                )
                outcome = runner.run(envelope, {spec.name: Read()}, self._emit, self.cancellation)
                self.metrics.append(runner.last_metrics)
            else:

                def check():
                    try:
                        self.check()
                    except ResearchDeadline:
                        raise StageAbort("cancelled") from None

                try:
                    serial = _SerialStage(plan, check, Read().call, lambda item: None)
                    outcome = _aggregate(envelope, plan, serial.execute(envelope))
                except StageAbort:
                    outcome = _aggregate(envelope, plan, [], "cancelled")
                finally:
                    serial.close()
            items.extend(outcome.items)
            if pending_ids:
                outcome = replace(outcome, settlement_status=SettlementStatus.PENDING)
            elif settled_ids:
                outcome = replace(outcome, settlement_status=SettlementStatus.SETTLED)
            self.last_outcome = outcome
            if (
                outcome.execution_status is ExecutionStatus.CANCELLED
                or self.cancellation.is_cancelled()
                or time.time() >= self.deadline
                or outcome.diagnostic.get("error_code") == "cancelled"
            ):
                record["state"] = "cancelled"
                self._save()
                raise ResearchDeadline("public stage cancelled")
        result = [
            {
                "item_id": identity,
                "status": item.status.value,
                "diagnostic": dict(item.diagnostic),
                "settlement_state": "pending"
                if position in pending_ids
                else "settled"
                if position in settled_ids
                else "not_required",
                "value": outputs[position] if item.status is ItemStatus.OK else None,
            }
            for position, (identity, item) in enumerate(zip(ids, items, strict=True))
        ]
        output_hash = fingerprint(result)
        self._atomic(self.artifacts / (output_hash + ".json"), result)
        record.update(
            output_hash=output_hash,
            semantic_output_hash=semantic_fingerprint(result),
            state="completed" if all(row["status"] == "ok" for row in result) else "failed",
            settlement_state="pending"
            if pending_ids
            else "settled"
            if settled_ids
            else "not_required",
            items=[{key: value for key, value in row.items() if key != "value"} for row in result],
            checkpoint=replace(
                checkpoint,
                completed_steps=tuple(row["item_id"] for row in result if row["status"] == "ok"),
                last_durable_seq=self.seq,
            ).to_dict(),
        )
        self._save()
        return result

    def retrieve_request(self, url, params, callback, replay):
        rows = self.stage(
            "retrieve",
            [{"url": url, "params": params}],
            lambda value: {"body": base64.b64encode(callback()).decode("ascii")},
            on_replay=replay,
        )
        if rows[0]["status"] != "ok":
            raise self.errors.get(rows[0]["item_id"], ValueError("public request failed"))
        return base64.b64decode(rows[0]["value"]["body"], validate=True)

    def screen(self, rows, plan, terms, repositories):
        from sage_vllm_daily.topics import query

        def validate(row):
            # Native metadata candidates may have no author prose; do not invent it.
            if not all(
                isinstance(row.get(key), str) and row[key].strip() for key in ("id", "title")
            ) or not isinstance(row.get("summary"), str):
                raise ValueError("malformed public candidate")
            query._paper_relevance(row, plan) if not row.get("repository") else row["eventAt"]
            return deepcopy(row)

        outcomes = self.stage(
            "screen",
            rows,
            validate,
            context={
                "plan": plan.model_dump() if hasattr(plan, "model_dump") else plan,
                "terms": terms,
                "repositories": repositories,
            },
        )
        valid = list(
            {row["value"]["id"]: row["value"] for row in outcomes if row["status"] == "ok"}.values()
        )
        papers = query._rank_papers([row for row in valid if not row.get("repository")], plan)
        prs = [
            row
            for repo in repositories
            for row in query._prefer_title(
                [row for row in valid if row.get("repository") == repo],
                terms,
                "eventAt",
                query.PR_LIMIT,
                query_plan=plan,
            )
        ]
        selected = [*papers, *prs]
        record = self.records[self.cursor - 1]
        semantic_hash = fingerprint(selected)
        if record.get("selection_hash", semantic_hash) != semantic_hash:
            raise ResumeRejected("screen output hash mismatch")
        record["selection_hash"] = semantic_hash
        self._save()
        return selected

    def read_shards(self, records, sources, *, unknown_ids=(), settled_ids=()):
        from sage_vllm_daily.topics.evidence_reading import validate_excerpt_bindings

        unknown_ids = set(unknown_ids)
        settled_ids = set(settled_ids)
        if not (unknown_ids | settled_ids) <= {row.get("sourceId") for row in records}:
            raise ValueError("unmapped settlement source")

        def validate(row):
            if row.get("readStatus") != "read":
                raise ValueError("source not read")
            return validate_excerpt_bindings([row], sources)[0]

        return self.stage(
            "read_shard",
            records,
            validate,
            pending_ids=[
                index for index, row in enumerate(records) if row.get("sourceId") in unknown_ids
            ],
            settled_ids=[
                index for index, row in enumerate(records) if row.get("sourceId") in settled_ids
            ],
            context={"source_hash": fingerprint(sources)},
        )

    def summary(self):
        return {
            "run_id": self.run_id,
            "backend": self.backend,
            "stages": [
                {key: value for key, value in row.items() if key != "checkpoint"}
                for row in self.records
            ],
            "settlement_state": "pending"
            if self.host_reading_pending
            or self.host_unknown
            or any(row["settlement_state"] == "pending" for row in self.records)
            else "settled"
            if any(row["settlement_state"] == "settled" for row in self.records)
            else "not_required",
        }


def staged_workflow(base, session):
    """Wrap the native workflow without copying search, ranking or paid policies."""
    from sage_vllm_daily.topics import evidence_reading as reader
    from sage_vllm_daily.topics import query
    from sage_vllm_daily.topics.paper_fulltext import FULLTEXT_SECONDS

    class Workflow(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if self.model is not None:
                self.model = session.fence_model(self.model)

        def _checkpoint(self):
            session.check()
            return super()._checkpoint()

        def _retain_search(self, rows, source):
            healthy = session.screen(
                rows,
                self.plan or query.build_query_plan(self.original_query),
                self.coverage["searchTerms"],
                self.repositories,
            )
            return super()._retain_search(healthy, source)

        def _read_evidence(self):
            pool = reader._select_sources(
                self.papers,
                self.pull_requests,
                self.plan.model_dump(),
                self.pr_decisions,
                paper_limit=10,
            )
            acquisition_deadline = min(
                self.deadline.expires, time.monotonic() + FULLTEXT_SECONDS + 30
            )

            class Deadline:
                expires = acquisition_deadline

            def acquire(source):
                reader.acquire_paper_fulltext(
                    [source], self.client, Deadline(), progress=self._checkpoint
                )
                reader.build_span_catalog([source])
                return deepcopy(source)

            prepared = session.stage("read_shard", pool, acquire)
            healthy = [row["value"] for row in prepared if row["status"] == "ok"]
            unknown, settled = set(), set()
            native_model = self.model

            class Observe:
                def __getattr__(self, name):
                    return getattr(native_model, name)

                def complete(self, role, messages, budget, **kwargs):
                    session.check()
                    trace = native_model.trace.records
                    start = len(trace)
                    text = messages[1]["content"]
                    for _ in range(2):
                        text = html.unescape(text)
                    data = json.JSONDecoder().raw_decode(text[text.index("{") :])[0]
                    ids = {row["sourceId"] for row in data["sources"]}
                    try:
                        result = native_model.complete(role, messages, budget, **kwargs)
                    except Exception as error:
                        if reader._unknown_reading_usage(error, trace[start:]):
                            unknown.update(ids)
                        elif any(
                            type(row.get("tokens")) is int
                            and row["tokens"] > 0
                            and row.get("usage_estimated") is False
                            for row in trace[start:]
                        ):
                            settled.update(ids)
                        raise
                    if any(row.get("usage_unknown") for row in trace[start:]):
                        unknown.update(ids)
                    elif any(
                        type(row.get("tokens")) is int
                        and row["tokens"] > 0
                        and row.get("usage_estimated") is False
                        for row in trace[start:]
                    ):
                        settled.update(ids)
                    return result

            session.host_reading_pending = True
            session._save()  # no automatic paid replay after a crash before final receipts
            records = reader.read_evidence(
                [row for row in healthy if not row.get("repository")],
                [row for row in healthy if row.get("repository")],
                self.plan.model_dump(),
                Observe(),
                self.deadline,
                pr_decisions=self.pr_decisions,
                progress=self._checkpoint,
                client=None,
            )
            results = session.read_shards(
                records, healthy, unknown_ids=unknown, settled_ids=settled
            )
            originals = {row["id"]: row for row in [*self.papers, *self.pull_requests]}
            for record in records:
                originals[record["sourceId"]].update(record)
                if record["sourceId"] in unknown:
                    originals[record["sourceId"]].update(readStatus="skipped", excerpts=[])
            session.host_reading_pending = bool(unknown)
            session._save()
            return [row["value"] for row in results if row["status"] == "ok"]

    return Workflow
