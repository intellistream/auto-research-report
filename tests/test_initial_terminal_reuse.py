"""Synthetic native parents; no live model, HTTP, production data or approval."""

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_source_review_recovery import DAY, card, verdict

from sage_vllm_daily.contracts.stages import (
    AnalysisCheckpoint,
    AnalysisFailure,
    AnalysisReceipt,
    EvidenceAttachment,
    PreparedInput,
)
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents, analysis_policy_fingerprint
from sage_vllm_daily.operators.analysis.explode import ExplodeCards
from sage_vllm_daily.operators.report.collect import CollectCards
from sage_vllm_daily.operators.report.render import RenderDraft
from sage_vllm_daily.operators.report.review import ReportReviewLoopOperator
from sage_vllm_daily.operators.report.save import SaveRun
from sage_vllm_daily.orchestration import analysis_recovery as recovery
from sage_vllm_daily.schemas import LoopGuardConfig, Snapshot

GUARD = LoopGuardConfig(
    max_rounds=2, max_tokens_per_card=42000, max_tool_calls_per_card=5, max_seconds_per_card=150
)
SOURCE = "c" * 64


def test_artifact_boundary_canonicalizes_a_relative_root(tmp_path, monkeypatch):
    root = tmp_path / "parent"
    root.mkdir()
    monkeypatch.chdir(tmp_path)
    assert recovery._relative(Path("parent"), "initial/analysis.json") == (
        root / "initial/analysis.json"
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows short-path aliases")
def test_artifact_boundary_accepts_the_same_windows_short_path_root(tmp_path):
    import ctypes

    root = tmp_path / "terminal reuse parent with long name"
    root.mkdir()
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetShortPathNameW(str(root), buffer, len(buffer))
    if not length or length >= len(buffer):
        pytest.skip("The current volume does not expose an 8.3 alias")
    alias = Path(buffer.value)
    if str(alias).casefold() == str(root).casefold():
        pytest.skip("8.3 aliases are disabled for the current directory")
    assert alias.resolve() == root.resolve()
    assert recovery._relative(alias, "initial/analysis.json") == (
        root.resolve() / "initial/analysis.json"
    )


@pytest.mark.parametrize(
    "name", ["../outside", "sub/../../outside", "..\\outside", "\\outside", "", None]
)
def test_artifact_boundary_keeps_traversal_and_unsafe_names_rejected(tmp_path, name):
    with pytest.raises(ValueError):
        recovery._relative(tmp_path / "parent", name)


def test_artifact_boundary_keeps_absolute_names_rejected(tmp_path):
    with pytest.raises(ValueError):
        recovery._relative(tmp_path / "parent", str(tmp_path / "outside.json"))


def test_artifact_boundary_keeps_external_symlink_rejected(tmp_path):
    root, outside = tmp_path / "parent", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    try:
        (root / "escape").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Creating a directory symlink is unavailable")
    with pytest.raises(ValueError, match="escapes"):
        recovery._relative(root, "escape/initial/analysis.json")


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junctions")
def test_artifact_boundary_keeps_external_junction_rejected(tmp_path):
    root, outside = tmp_path / "parent", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(root / "escape"), str(outside)],
        capture_output=True,
        check=False,
    )
    if result.returncode:
        pytest.skip("Creating a directory junction is unavailable")
    with pytest.raises(ValueError, match="escapes"):
        recovery._relative(root, "escape/initial/analysis.json")


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


def inventory(root):
    return {
        p.relative_to(root).as_posix(): recovery.digest(p.read_bytes())
        for p in root.rglob("*")
        if p.is_file()
    }


class Agent:
    calls = []
    failures = set()

    def __init__(self, config, *, budget, trace):
        self.budget = budget

    def analyze(self, event, evidence, **kwargs):
        self.calls.append(event.event_id)
        self.budget.tokens += 3 if event.event_id in self.failures else 7
        if event.event_id in self.failures:
            raise ValueError("Synthetic failed initial contract")
        result = card(int(event.arxiv_id.split(".")[1]))
        result.event = event
        result.evidence_items = evidence
        return result


@pytest.fixture
def parent(tmp_path):
    Agent.calls, Agent.failures = [], set()
    originals = [card(n) for n in range(1, 5)]
    events = [c.event.activity_events[0] for c in originals]
    prepared = PreparedInput(
        snapshot=Snapshot(collection_complete=True, events=events),
        events=events,
        subjects=[c.event for c in originals],
        evidence=[
            EvidenceAttachment(
                event_id=c.card_id,
                record_id="arxiv:" + c.event.arxiv_id,
                material_id=c.evidence_items[0].item_id,
                sha256=recovery.digest(c.evidence_items[0].text.encode()),
                item=c.evidence_items[0],
            )
            for c in originals
        ],
    )
    fingerprint = analysis_policy_fingerprint(None, None, GUARD, Agent)
    from sage_vllm_daily.operators.analysis.analyze import analysis_input_digest

    receipts = [
        AnalysisReceipt(
            event_id=c.card_id,
            status="succeeded" if i < 2 else "failed",
            input_sha256=analysis_input_digest(c.event, c.evidence_items, None, body_fallback=True),
            analysis_fingerprint=fingerprint,
            usage={"tokens": 10 if i < 2 else 5, "seconds": 1.0, "tool_calls": 0},
            **({"error_type": "ValueError", "retryable": False} if i >= 2 else {}),
        )
        for i, c in enumerate(originals)
    ]
    failures = [
        AnalysisFailure(event_id=c.card_id, error_type="ValueError", retryable=False)
        for c in originals[2:]
    ]
    initial = AnalysisCheckpoint(
        **prepared.model_dump(),
        status="failed",
        cards=originals[:2],
        failures=failures,
        analysis_fingerprint=fingerprint,
        analysis_receipts=receipts,
    )
    checkpoint = tmp_path / "old.failed/analysis.json"
    write(checkpoint, initial.model_dump(mode="json"))
    root = tmp_path / "old"
    root.mkdir()
    terminal = []
    logs = []
    for i, c in enumerate(initial.cards):
        decision = verdict(c, "pass" if i == 0 else "escalate")
        final = c.model_copy(
            deep=True,
            update={
                "round": 1,
                "final_status": "passed" if i == 0 else "escalated",
                "review_status": "auto_passed" if i == 0 else "escalated",
                "review_history": [decision],
            },
        )
        terminal.append(final)
        logs.append(
            {
                "card_id": c.card_id,
                "round": 1,
                "before": c.model_dump(mode="json"),
                "guard": None,
                "verdict": decision.model_dump(mode="json"),
                "after": final.model_dump(mode="json"),
                "usage": {"tokens": 30 + i, "tool_calls": 1, "seconds": 2.0},
            }
        )
    # Intentionally different valid whitespace and line endings must survive.
    (root / "cards.jsonl").write_bytes(
        b"".join(
            json.dumps(
                c.model_dump(mode="json"), ensure_ascii=False, separators=(", ", ": ")
            ).encode()
            + b"\r\n"
            for c in terminal
        )
    )
    (root / "review_log.jsonl").write_bytes(
        b"".join(json.dumps(r, ensure_ascii=False).encode() + b"\r\n" for r in logs)
    )
    (root / "trace.jsonl").write_bytes(b'{"synthetic":true}\n')
    metadata = {
        "mode": "live",
        "review_enabled": True,
        "review_mode": "rule_and_llm",
        "report_date": str(DAY),
        "source_sha256": SOURCE,
        "review_guard": GUARD.model_dump(),
        "analysis_fingerprint": fingerprint,
    }
    write(
        root / "manifest.json",
        metadata
        | {
            "status": "daily_report_failed",
            "analysis_failures": [f.model_dump(mode="json") for f in failures],
            "analysis_accounting": {
                "complete": True,
                "inputs": 4,
                "succeeded": 2,
                "reused": 0,
                "failed": 2,
                "untracked": 0,
            },
        },
    )
    write(root / "analysis-receipts.json", [r.model_dump(mode="json") for r in receipts])
    write(root / "analysis-failures.json", [f.model_dump(mode="json") for f in failures])
    write_inventory(root, failures)
    return SimpleNamespace(
        root=root,
        checkpoint=checkpoint,
        initial=initial,
        prepared=prepared,
        metadata=metadata,
        originals=originals,
    )


def write_inventory(root, failures):
    write(
        root / "pr-inventory.json",
        {
            "day": str(DAY),
            "collection_manifest_sha256": SOURCE,
            "cards_sha256": recovery.digest((root / "cards.jsonl").read_bytes()),
            "analysis_failures": [f.model_dump(mode="json") for f in failures],
        },
    )


def run_recovery(parent, checkpoint, output, prepared, metadata):
    plan = recovery.load_terminal_reuse(checkpoint, day=DAY, source_sha256=SOURCE, guard=GUARD)
    progress = output.with_name(output.name + ".analysis") / "analysis.json"
    analyzed = AnalyzeEvents(
        None,
        None,
        GUARD,
        agent_factory=Agent,
        reuse_checkpoint=checkpoint,
        continue_analysis_failures=True,
        progress_path=progress,
    ).execute(prepared.apply_to({}))
    messages = ExplodeCards("synthetic-run", GUARD, terminal_reuse=plan).execute(analyzed)
    reviewed = []
    for message in messages:
        if message.status in {"passed", "escalated"}:
            continue  # The existing TerminalCards filter bypasses native review.
        reviewed.append(message.card.card_id)
        before = message.card.model_dump(mode="json")
        result = verdict(message.card, "pass")
        message.card.round = message.round = 1
        message.card.review_history = [result]
        message.card.final_status, message.card.review_status = "passed", "auto_passed"
        message.status = "passed"
        message.review_log = [
            {
                "card_id": message.card.card_id,
                "round": 1,
                "before": before,
                "guard": None,
                "verdict": result.model_dump(mode="json"),
                "after": message.card.model_dump(mode="json"),
                "usage": {"tokens": 25, "tool_calls": 1, "seconds": 2.0},
            }
        ]
    collector, batch = CollectCards(), None
    for message in reversed(messages):
        value = collector.execute(message)
        if value is not None:
            batch = value
    batch = RenderDraft(DAY, False).execute(batch)
    batch = ReportReviewLoopOperator(GUARD).execute(batch)
    SaveRun(output, metadata).execute(batch)
    write_inventory(output, batch["analysis_failures"])
    return plan, batch, progress, reviewed


def test_only_missing_initials_enter_native_review_and_original_rows_survive(parent, tmp_path):
    before = inventory(parent.root)
    plan, batch, progress, reviewed = run_recovery(
        parent.root, parent.checkpoint, tmp_path / "new", parent.prepared, parent.metadata
    )
    assert Agent.calls == reviewed == [c.card_id for c in parent.originals[2:]]
    assert inventory(parent.root) == before
    old_rows, new_rows = (
        recovery.rows((parent.root / "cards.jsonl").read_bytes()),
        recovery.rows((tmp_path / "new/cards.jsonl").read_bytes()),
    )
    assert all(new_rows[k][1] == value[1] for k, value in old_rows.items())
    checkpoint = AnalysisCheckpoint.model_validate_json(progress.read_bytes())
    assert [r.status for r in checkpoint.analysis_receipts] == [
        "reused",
        "reused",
        "succeeded",
        "succeeded",
    ]
    resolved, _ = recovery.validated_initial_receipts(tmp_path / "new", checkpoint)
    assert set(resolved) == set(old_rows) and all(
        r.status == "succeeded" for r in resolved.values()
    )
    assert [r.status for r in checkpoint.analysis_receipts[:2]] == ["reused", "reused"]
    proof = json.loads((tmp_path / "new" / recovery.PROOF).read_bytes())
    assert proof["historical_initial_failures"] == [
        f.model_dump(mode="json") for f in parent.initial.failures
    ]
    assert (
        proof["prior_usage"]["tokens"] == 71
    )  # 30+31 reviews include initial; two failed calls cost5 each.
    assert proof["attempt_usage"]["tokens"] == 50 and proof["cumulative_usage"]["tokens"] == 121


def test_failed_retry_then_success_keeps_ancestor_rows_and_failed_cost(parent, tmp_path):
    missing = parent.originals[-1].card_id
    Agent.failures = {missing}
    _, first, progress, reviewed = run_recovery(
        parent.root, parent.checkpoint, tmp_path / "first", parent.prepared, parent.metadata
    )
    assert reviewed == [parent.originals[2].card_id]
    assert [f.event_id for f in first["analysis_failures"]] == [missing]
    first_rows = recovery.rows((tmp_path / "first/cards.jsonl").read_bytes())
    Agent.calls, Agent.failures = [], set()
    _, second, progress2, reviewed2 = run_recovery(
        tmp_path / "first", progress, tmp_path / "second", parent.prepared, parent.metadata
    )
    assert Agent.calls == reviewed2 == [missing]
    new_rows = recovery.rows((tmp_path / "second/cards.jsonl").read_bytes())
    assert all(new_rows[k][1] == v[1] for k, v in first_rows.items())
    initial = AnalysisCheckpoint.model_validate_json(progress2.read_bytes())
    resolved, _ = recovery.validated_initial_receipts(tmp_path / "second", initial)
    assert len(resolved) == 3 and all(r.status == "succeeded" for r in resolved.values())
    proof = json.loads((tmp_path / "second" / recovery.PROOF).read_bytes())
    assert proof["prior_usage"]["tokens"] == 99  # original71 + new successful25 + retry failure3.
    assert proof["attempt_usage"]["tokens"] == 25 and proof["cumulative_usage"]["tokens"] == 124
    assert second["analysis_failures"] == []


def test_real_graph_terminal_branch_never_calls_reviewer_for_retained_cards(
    parent, card_graph_runner
):
    plan = recovery.load_terminal_reuse(
        parent.checkpoint, day=DAY, source_sha256=SOURCE, guard=GUARD
    )
    analyzed = AnalyzeEvents(
        None, None, GUARD, agent_factory=Agent, reuse_checkpoint=parent.checkpoint
    ).execute(parent.prepared.apply_to({}))

    class Reviewer:
        calls = []

        def review(self, candidate, round):
            self.calls.append(candidate.card_id)
            return verdict(candidate, "pass", round)

    reviewer = Reviewer()
    result = card_graph_runner(analyzed, GUARD, reviewer=reviewer, terminal_reuse=plan)
    assert Agent.calls == reviewer.calls == [c.card_id for c in parent.originals[2:]]
    actual = {c.card_id: c for c in result["cards"]}
    assert all(actual[key] == value[0] for key, value in plan.cards.items())
    for identity, records in plan.logs.items():
        assert [row for row in result["review_log"] if row["card_id"] == identity] == records


@pytest.mark.parametrize(
    "attack",
    [
        "source",
        "day",
        "guard",
        "missing_log",
        "forged_pass",
        "initial_cost",
        "inventory",
        "history",
    ],
)
def test_parent_identity_review_and_usage_fail_closed(parent, attack):
    manifest = json.loads((parent.root / "manifest.json").read_bytes())
    if attack == "source":
        manifest["source_sha256"] = "d" * 64
    elif attack == "day":
        manifest["report_date"] = "2026-12-01"
    elif attack == "guard":
        manifest["review_guard"]["max_tokens_per_card"] += 1
    elif attack == "missing_log":
        (parent.root / "review_log.jsonl").write_bytes(b"")
    elif attack in {"forged_pass", "history"}:
        rows = [
            json.loads(line) for line in (parent.root / "cards.jsonl").read_bytes().splitlines()
        ]
        rows[1]["final_status"] = "passed"
        rows[1]["review_status"] = "auto_passed"
        if attack == "history":
            rows[1]["review_history"] = []
        (parent.root / "cards.jsonl").write_bytes(
            b"".join(json.dumps(r).encode() + b"\n" for r in rows)
        )
        write_inventory(parent.root, parent.initial.failures)
    elif attack == "initial_cost":
        logs = [
            json.loads(line)
            for line in (parent.root / "review_log.jsonl").read_bytes().splitlines()
        ]
        logs[0]["usage"]["tokens"] = 1
        (parent.root / "review_log.jsonl").write_bytes(
            b"".join(json.dumps(r).encode() + b"\n" for r in logs)
        )
    else:
        write(parent.root / "pr-inventory.json", {})
    write(parent.root / "manifest.json", manifest)
    with pytest.raises(ValueError):
        recovery.load_terminal_reuse(parent.checkpoint, day=DAY, source_sha256=SOURCE, guard=GUARD)


def test_changed_input_or_mutated_parent_cannot_reuse_terminal(parent):
    plan = recovery.load_terminal_reuse(
        parent.checkpoint, day=DAY, source_sha256=SOURCE, guard=GUARD
    )
    first = parent.initial.cards[0]
    receipt = parent.initial.analysis_receipts[0].model_copy(
        update={
            "status": "reused",
            "usage": parent.initial.analysis_receipts[0].usage.model_copy(
                update={"tokens": 0, "seconds": 0.0}
            ),
        }
    )
    assert plan.match(first, receipt, parent.initial.analysis_fingerprint) is not None
    with pytest.raises(ValueError, match="exact initial"):
        plan.match(
            first,
            receipt.model_copy(update={"input_sha256": "b" * 64}),
            parent.initial.analysis_fingerprint,
        )
    assert (
        plan.match(first, parent.initial.analysis_receipts[0], parent.initial.analysis_fingerprint)
        is None
    )
    (parent.root / "trace.jsonl").write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        plan.unchanged()


@pytest.mark.parametrize(
    "attack",
    ["proof_cost", "lost_failure", "missing_file", "reused_row", "reused_input", "current_log"],
)
def test_resealed_reuse_proof_does_not_grant_approval(parent, tmp_path, attack):
    _, _, progress, _ = run_recovery(
        parent.root, parent.checkpoint, tmp_path / "new", parent.prepared, parent.metadata
    )
    root = tmp_path / "new"
    proof = json.loads((root / recovery.PROOF).read_bytes())
    if attack == "proof_cost":
        proof["cumulative_usage"]["tokens"] = 0
    elif attack == "lost_failure":
        proof["historical_initial_failures"] = []
    elif attack == "missing_file":
        proof["parent_files_sha256"].pop("review_log.jsonl")
    elif attack == "reused_row":
        proof["reused_rows_sha256"][parent.initial.cards[0].card_id] = "0" * 64
    elif attack == "current_log":
        lines = (root / "review_log.jsonl").read_bytes().splitlines(keepends=True)
        changed = json.loads(lines[0])
        changed["usage"]["tokens"] += 1
        lines[0] = json.dumps(changed).encode() + b"\r\n"
        (root / "review_log.jsonl").write_bytes(b"".join(lines))
        proof["current_review_log_sha256"] = recovery.digest(
            (root / "review_log.jsonl").read_bytes()
        )
    else:
        checkpoint = AnalysisCheckpoint.model_validate_json(progress.read_bytes())
        checkpoint.analysis_receipts[0].input_sha256 = "0" * 64
        progress.write_text(checkpoint.model_dump_json(), encoding="utf-8")
    write(root / recovery.PROOF, proof)
    manifest = json.loads((root / "manifest.json").read_bytes())
    manifest["initial_terminal_reuse"]["proof_sha256"] = recovery.digest(
        (root / recovery.PROOF).read_bytes()
    )
    write(root / "manifest.json", manifest)
    checkpoint = AnalysisCheckpoint.model_validate_json(progress.read_bytes())
    with pytest.raises(ValueError):
        recovery.validated_initial_receipts(root, checkpoint)
