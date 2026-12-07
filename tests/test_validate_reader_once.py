"""Bounded PR recovery: physical model attempts, immutable inputs, native guards."""

import copy
import hashlib
import json
import sys
from collections import Counter
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
import test_card_report_content as content_fixtures
from test_reader_publication import FIELDS_VALUE, SOURCES, native_review, resolutions

from sage_vllm_daily import cli
from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.daily_report.publication import (
    READER_VALIDATOR_VERSION,
    ReaderReceipt,
    receipt_from_native,
    upstream_history_hash,
)
from sage_vllm_daily.daily_report.reader import FIELDS, reader_source_hash
from sage_vllm_daily.daily_report.reader_once import validate_reader_once
from sage_vllm_daily.retrieval.contracts import Window
from sage_vllm_daily.schemas import ReviewIssue, ReviewVerdict

card = content_fixtures.card


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def tree_bytes(path):
    return {str(p.relative_to(path)): p.read_bytes() for p in path.rglob("*") if p.is_file()}


def reply_for(card, fields=FIELDS_VALUE):
    return {
        "review": {
            "fields": {key: {"ok": True, "citations": ["p1"]} for key in FIELDS},
            "key_facts": [
                {
                    "kind": "result",
                    "present": True,
                    "fact": "接收端可以复用已有块。",
                    "display_quote": fields["effects_and_limits"],
                    "citations": ["p1"],
                }
            ],
        },
        "upstream_history_hash": upstream_history_hash(card),
        "upstream_resolutions": resolutions(card),
    }


@pytest.fixture
def dataset(card, tmp_path):
    def setup(count=23, changed=3):
        root = tmp_path / f"input-{count}-{changed}"
        root.mkdir()
        checkpoint = root / "checkpoint"
        checkpoint.mkdir()
        cards, drafts, delivery, receipts, sources = [], {}, {}, {}, {}
        targets, corrections, replies = [], {}, {}
        for index in range(count):
            current = card.model_copy(deep=True)
            current.event.event_id = f"github:pull:vllm-project/vllm:{67000 + index}"
            current.event.pr_number = 67000 + index
            current.evidence_items[0].text = SOURCES["body"]
            targeted = index >= count - changed
            if targeted:
                current.final_status = current.review_status = "escalated"
                current.round = 1
                current.review_history = [
                    ReviewVerdict(
                        card_id=current.card_id,
                        round=1,
                        decision="escalate",
                        escalate_reason="no_progress: targeted repair did not change the card",
                        issues=[
                            ReviewIssue(
                                issue_id="old-number",
                                card_id=current.card_id,
                                field="performance",
                                claim="旧稿数值错误",
                                issue_type="number_mismatch",
                                target="research",
                                severity="major",
                                source="rule",
                            )
                        ],
                        claim_checks=[],
                    )
                ]
            cards.append(current)
            identity = current.card_id
            sources[identity] = copy.deepcopy(SOURCES)
            final = dict(FIELDS_VALUE)
            # The final is authoritative even when the old draft differs.
            drafts[identity] = {
                "source_sha256": reader_source_hash(SOURCES),
                "fields": {**final, "problem": "旧草稿问题仍待修复。"},
            }
            native = native_review(final)
            if targeted:
                final["problem"] = "旧路径反复传输已经保存的缓存块。"
                native["fields_sha256"] = reader_source_hash(final)
                native["status"] = "needs_revision"
                native["fields"]["problem"].update(ok=False, note="需要修正问题描述。")
                targets.append(identity)
                corrections[identity] = {
                    "source_hash": reader_source_hash(SOURCES),
                    "fields_hash": reader_source_hash(final),
                    "fields": {"problem": FIELDS_VALUE["problem"]},
                }
                replies[identity] = reply_for(current)
            else:
                current.final_status, current.review_status = "passed", "auto_passed"
            delivery[identity] = {
                "final": final,
                "receipt": native,
                "preserve_me": {"nested": [index]},
                "placement": {
                    "source_sha256": reader_source_hash(SOURCES),
                    "section_id": "request_scheduling",
                    "source_id": "body",
                    "quote": SOURCES["body"],
                    "reason": "合成已核实章节",
                    "opaque_old_placement": index,
                },
            }
            receipts[identity] = receipt_from_native(
                native, final, SOURCES, upstream_card=current
            ).model_dump(mode="json")
        input_path = root / "cards.jsonl"
        input_path.write_text("".join(c.model_dump_json() + "\n" for c in cards), encoding="utf-8")
        write_json(checkpoint / "reader-entries.json", drafts)
        write_json(checkpoint / "reader-delivery.json", delivery)
        write_json(checkpoint / "reader-receipts.json", receipts)
        (checkpoint / "unrelated.bin").write_bytes(bytes(range(256)))
        frozen = {
            "schema_version": "validate-reader-once-responses/1",
            "cards_sha256": hashlib.sha256(input_path.read_bytes()).hexdigest(),
            "entries": {
                key: {
                    "source_hash": reader_source_hash(sources[key]),
                    "fields_hash": reader_source_hash(FIELDS_VALUE),
                    "reply": replies[key],
                }
                for key in targets
            },
        }
        return SimpleNamespace(
            root=root,
            cards=cards,
            input=input_path,
            checkpoint=checkpoint,
            sources=sources,
            drafts=drafts,
            delivery=delivery,
            receipts=receipts,
            targets=targets,
            corrections=corrections,
            replies=replies,
            frozen=frozen,
            output=tmp_path / "validated",
        )

    return setup


def run(data, **options):
    args = dict(
        reader_checkpoint=data.checkpoint,
        targets=data.targets,
        corrections=data.corrections,
        sources_by_id=data.sources,
    )
    args.update(options)
    if not any(mode in args for mode in ("responses", "client", "config")):
        args["responses"] = data.frozen
    return validate_reader_once(data.input, data.output, **args)


def mock_client(replies, calls, *, tokens=15, status=200, content=None):
    identities = iter(replies)

    def send(request):
        payload = json.loads(request.content)
        identity = next(identities)
        calls.append((identity, payload))
        return httpx.Response(
            status,
            headers={"Retry-After": "0"},
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": content
                            if content is not None
                            else json.dumps(replies[identity])
                        },
                    }
                ],
                "usage": {"total_tokens": tokens},
            },
        )

    return LLMClient(
        ModelConfig("https://model.invalid/v1", "fake", provider="opencode-go"),
        api_key="test-credential",
        transport=httpx.MockTransport(send),
    )


@pytest.mark.parametrize("missing_record", [True, False])
def test_untargeted_missing_delivery_receipt_is_blocked_and_output_is_complete(
    dataset, missing_record
):
    data = dataset(count=2, changed=1)
    untargeted = next(key for key in data.delivery if key not in data.targets)
    if missing_record:
        data.delivery.pop(untargeted)
    else:
        data.delivery[untargeted].pop("receipt")
    data.receipts.pop(untargeted)
    # Visit A before missing B, so the model attempt has already completed
    # when the final audit reaches B (the original late KeyError boundary).
    data.drafts = {key: data.drafts[key] for key in [*data.targets, untargeted]}
    write_json(data.checkpoint / "reader-entries.json", data.drafts)
    write_json(data.checkpoint / "reader-delivery.json", data.delivery)
    write_json(data.checkpoint / "reader-receipts.json", data.receipts)
    before = tree_bytes(data.root)
    calls = []
    with mock_client(data.replies, calls) as client:
        manifest = run(data, client=client)
    assert [key for key, _ in calls] == data.targets
    target = manifest["items"][data.targets[0]]
    assert target["new_status"] == "ready" and target["validation_calls"] == 1
    row = manifest["items"][untargeted]
    assert row["old_reader_status"] == "missing"
    assert row["new_reader_status"] == "unverified"
    assert row["new_status"] == "blocked" and row["model_calls"] == row["validation_calls"] == 0
    assert row["reasons"] == ["reader_receipt_missing"]
    assert manifest["publication"]["status"] == "partial"
    assert json.loads((data.output / "validate-reader-once.json").read_bytes()) == manifest
    assert (data.output / "cards.jsonl").read_bytes() == data.input.read_bytes()
    assert set(tree_bytes(data.output)) == {
        "cards.jsonl",
        "reader-entries.json",
        "reader-delivery.json",
        "reader-receipts.json",
        "publication-decisions.json",
        "source-review-corrections.json",
        "validate-reader-once.json",
        "responses.json",
    }
    assert len(json.loads((data.output / "reader-entries.json").read_bytes())) == 2
    assert tree_bytes(data.root) == before


def test_23_prs_only_three_physical_calls_and_original_bytes_unchanged(dataset, monkeypatch):
    data = dataset()
    before = tree_bytes(data.root)

    def forbidden(*args, **kwargs):
        raise AssertionError("Full report stages must never run")

    monkeypatch.setattr(
        "sage_vllm_daily.daily_report.generation.ModelGenerator.audit_reader_entry", forbidden
    )
    monkeypatch.setattr(
        "sage_vllm_daily.daily_report.generation.ModelGenerator._generate", forbidden
    )
    monkeypatch.setattr("sage_vllm_daily.orchestration.daily_report.run_daily_report", forbidden)
    calls = []
    with mock_client(data.replies, calls) as client:
        result = run(data, client=client)
    assert Counter(identity for identity, _ in calls) == Counter({key: 1 for key in data.targets})
    assert len(calls) == result["model_calls"] == 3
    assert all("tools" not in payload for _, payload in calls)
    assert result["publication"]["status"] == "ready"
    assert tree_bytes(data.root) == before
    unchanged = set(data.drafts) - set(data.targets)
    assert len(unchanged) == 20
    written_drafts = json.loads((data.output / "reader-entries.json").read_bytes())
    written_reviews = json.loads((data.output / "reader-delivery.json").read_bytes())
    written_receipts = json.loads((data.output / "reader-receipts.json").read_bytes())
    for identity in unchanged:
        assert written_drafts[identity] == data.drafts[identity]
        assert written_reviews[identity] == data.delivery[identity]
        assert written_receipts[identity] == data.receipts[identity]
        assert (
            result["items"][identity]["model_calls"]
            == result["items"][identity]["validation_calls"]
            == 0
        )
    for identity in data.targets:
        row = result["items"][identity]
        assert row["old_status"] == "expert_required" and row["new_status"] == "ready"
        assert row["patch_count"] == row["validation_calls"] == row["model_calls"] == 1
        assert row["exit_reason"] == "verified" and row["elapsed_seconds"] >= 0
        checked = ReaderReceipt.model_validate(written_receipts[identity])
        assert (
            checked.status == "verified" and checked.validator_version == READER_VALIDATOR_VERSION
        )
        assert len(checked.upstream_alerts) == len(checked.upstream_resolutions) == 2
        assert written_reviews[identity]["final"] == FIELDS_VALUE
        assert written_reviews[identity]["placement"] == data.delivery[identity]["placement"]
    assert (data.output / "cards.jsonl").read_bytes() == data.input.read_bytes()


def test_frozen_replay_never_opens_model_and_reproduces_publication(dataset, monkeypatch):
    data = dataset()
    monkeypatch.setattr(
        "sage_vllm_daily.daily_report.reader_once.LLMClient",
        lambda *a, **k: pytest.fail("no model"),
    )
    result = run(data)
    assert result["model_calls"] == 0
    assert result["publication"]["status"] == "ready"
    assert sum(row["replay_calls"] for row in result["items"].values()) == 3


@pytest.mark.parametrize("diagnostic", ["fact_conflict", "number_mismatch"])
def test_bad_hardware_or_number_stops_after_one_model_call(dataset, diagnostic):
    data = dataset(1, 1)
    identity = data.targets[0]
    source = {
        "body": SOURCES["body"]
        + "\n\nServing after the rebase, two DGX Sparks, TP=2 + EP + DFly 5: All 42 layers; lowest free memory 14 GiB. Latency 1.75 s."
    }
    data.sources[identity] = source
    data.drafts[identity]["source_sha256"] = reader_source_hash(source)
    write_json(data.checkpoint / "reader-entries.json", data.drafts)
    data.corrections[identity]["source_hash"] = reader_source_hash(source)
    bad_effect = (
        "作者报告单台GB10运行全部42层，最低空闲显存14 GiB。"
        if diagnostic == "fact_conflict"
        else "作者报告在两台DGX Spark上耗时0.75秒。"
    )
    data.corrections[identity]["fields"]["effects_and_limits"] = bad_effect
    data.replies[identity]["review"]["key_facts"][0].update(
        fact="两台DGX Spark运行全部42层，最低空闲显存14 GiB。", display_quote=bad_effect
    )
    data.replies[identity]["review"]["fields"]["effects_and_limits"].update(
        ok=False,
        note="两台 DGX Spark 的 42 层、14 GiB 结果不能归到单台 GB10。",
        diagnostic_code=diagnostic,
    )
    calls = []
    with mock_client(data.replies, calls) as client:
        result = run(data, client=client)
    row = result["items"][identity]
    assert len(calls) == row["model_calls"] == 1
    assert row["new_status"] == row["exit_reason"] == "expert_required"
    assert row["elapsed_seconds"] >= 0 and result["publication"]["status"] == "blocked"
    assert (
        json.loads((data.output / "reader-delivery.json").read_bytes())[identity]["final"][
            "effects_and_limits"
        ]
        == bad_effect
    )


@pytest.mark.parametrize(
    "failure", ["budget", "rate_limit", "invalid_json", "malformed_reply", "contradictory_verdict"]
)
def test_exhaustion_and_invalid_responses_never_retry(dataset, failure):
    data = dataset(1, 1)
    identity = data.targets[0]
    calls = []
    if failure == "malformed_reply":
        data.replies[identity] = {"nonsense": "reject"}
    elif failure == "contradictory_verdict":
        data.replies[identity]["review"]["fields"]["problem"]["diagnostic_code"] = "fact_conflict"
    with mock_client(
        data.replies,
        calls,
        tokens=200 if failure == "budget" else 15,
        status=429 if failure == "rate_limit" else 200,
        content="{broken" if failure == "invalid_json" else None,
    ) as client:
        result = run(data, client=client, max_tokens=100)
    row = result["items"][identity]
    assert len(calls) == row["model_calls"] == 1
    # A malformed review does not resolve the old factual alert.
    assert row["new_status"] == (
        "retryable" if failure in {"budget", "rate_limit"} else "expert_required"
    )
    assert row["exit_reason"] == {
        "budget": "budget_exhausted",
        "rate_limit": "rate_limited",
        "contradictory_verdict": "reader_review_fields",
    }.get(failure, "invalid_review")
    saved = json.loads((data.output / "reader-receipts.json").read_bytes())
    assert ReaderReceipt.model_validate(saved[identity]).status == "unverified"
    replay = copy.copy(data)
    replay.output = data.output.with_name("replay")
    result2 = run(replay, responses=data.output / "responses.json", max_tokens=100)
    assert result2["publication"] == result["publication"]
    assert result2["model_calls"] == 0


@pytest.mark.parametrize(
    "fault",
    [
        "empty_targets",
        "unknown",
        "duplicate",
        "bare_id",
        "wrong_source",
        "wrong_fields",
        "illegal_field",
        "extra_correction",
        "missing_correction",
        "extra_property",
        "unchanged_field",
        "existing_output",
        "nested_output",
        "response_source",
        "response_fields",
        "response_cards",
        "response_target",
        "budget",
    ],
)
def test_preflight_fails_without_model_or_file_mutation(dataset, fault):
    data = dataset(1, 1)
    identity = data.targets[0]
    options = {}
    if fault == "empty_targets":
        options["targets"] = []
    elif fault == "unknown":
        options["targets"] = ["github:pull:vllm-project/vllm:99999"]
    elif fault == "duplicate":
        options["targets"] = data.targets * 2
    elif fault == "bare_id":
        options["targets"] = ["67000"]
    elif fault == "wrong_source":
        data.corrections[identity]["source_hash"] = "0" * 64
    elif fault == "wrong_fields":
        data.corrections[identity]["fields_hash"] = "0" * 64
    elif fault == "illegal_field":
        data.corrections[identity]["fields"]["final_status"] = "verified"
    elif fault == "extra_correction":
        data.corrections["unlisted"] = data.corrections[identity]
    elif fault == "missing_correction":
        data.corrections.clear()
    elif fault == "extra_property":
        data.corrections[identity]["retry_error_code"] = "anything"
    elif fault == "unchanged_field":
        data.corrections[identity]["fields"]["title_zh"] = FIELDS_VALUE["title_zh"]
    elif fault == "existing_output":
        data.output.mkdir()
    elif fault == "nested_output":
        data.output = data.checkpoint / "output"
    elif fault == "response_source":
        data.frozen["entries"][identity]["source_hash"] = "0" * 64
    elif fault == "response_fields":
        data.frozen["entries"][identity]["fields_hash"] = "0" * 64
    elif fault == "response_cards":
        data.frozen["cards_sha256"] = "0" * 64
    elif fault == "response_target":
        data.frozen["entries"]["extra"] = data.frozen["entries"][identity]
    elif fault == "budget":
        options["max_tokens"] = 0
    before = tree_bytes(data.root)
    with pytest.raises((ValueError, FileExistsError)):
        run(data, **options)
    assert tree_bytes(data.root) == before
    assert not data.output.exists() or fault == "existing_output"


def test_explicit_review_only_does_not_patch_fields(dataset):
    data = dataset(1, 1)
    identity = data.targets[0]
    data.corrections[identity]["fields"] = {}
    data.frozen["entries"][identity]["fields_hash"] = data.corrections[identity]["fields_hash"]
    result = run(data)
    assert result["items"][identity]["patch_count"] == 0
    assert result["items"][identity]["validation_calls"] == 1


@pytest.mark.parametrize("fault", ["no_resolutions", "wrong_history"])
def test_old_alerts_cannot_be_auto_cleared(dataset, fault):
    data = dataset(1, 1)
    reply = data.frozen["entries"][data.targets[0]]["reply"]
    if fault == "no_resolutions":
        reply["upstream_resolutions"] = []
    else:
        reply["upstream_history_hash"] = "0" * 64
    result = run(data)
    assert not result["publication"]["ready_items"]


def invoke_cli(data, monkeypatch, extra=(), *, model=False):
    corrections = data.root / "corrections.json"
    sources = data.root / "sources.json"
    frozen = data.root / "responses.json"
    write_json(corrections, data.corrections)
    write_json(sources, data.sources)
    write_json(frozen, data.frozen)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "sage-daily",
            "validate-reader-once",
            "--input",
            str(data.input),
            "--reader-checkpoint",
            str(data.checkpoint),
            "--targets",
            *data.targets,
            "--corrections",
            str(corrections),
            "--sources",
            str(sources),
            "--output",
            str(data.output),
            *(["--model"] if model else ["--responses", str(frozen)]),
            *extra,
        ],
    )
    return cli.main()


def test_cli_offline_end_to_end(dataset, monkeypatch, capsys):
    data = dataset()
    assert invoke_cli(data, monkeypatch) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["publication"]["status"] == "ready" and result["model_calls"] == 0


@pytest.mark.parametrize(
    "extra", [("--backend", "opencode-go"), ("--model-proxy", "http://localhost:1")]
)
def test_cli_frozen_mode_rejects_live_parameters(dataset, monkeypatch, capsys, extra):
    data = dataset(1, 1)
    assert invoke_cli(data, monkeypatch, extra) == 2
    assert "Model parameters require" in capsys.readouterr().err
    assert not data.output.exists()


@pytest.mark.parametrize(
    "extra,expected",
    [
        ((), "OPENCODE_GO_API_KEY"),
        (("--model-proxy", "https://user:secret@proxy.invalid"), "invalid proxy"),
    ],
)
def test_cli_live_parameter_validation_stays_offline(dataset, monkeypatch, capsys, extra, expected):
    data = dataset(1, 1)
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    assert invoke_cli(data, monkeypatch, extra, model=True) == 2
    assert expected in capsys.readouterr().err
    assert not data.output.exists()


def test_stale_patch_with_live_client_fails_before_any_physical_request(dataset):
    data = dataset(1, 1)
    data.corrections[data.targets[0]]["fields_hash"] = "0" * 64
    calls = []
    with mock_client(data.replies, calls) as client:
        with pytest.raises(ValueError, match="fields_hash mismatch"):
            run(data, client=client)
    assert not calls and not data.output.exists()


def test_native_collection_route_reuses_archived_source_semantics(dataset, monkeypatch):
    data = dataset(1, 1)
    archive = data.root / "collection"
    archive.mkdir()
    day = date(2026, 12, 5)
    collection = SimpleNamespace(
        status="complete",
        request=SimpleNamespace(window=Window.for_day(day)),
        records=[],
        materials=[],
    )
    seen = []

    def replay(path):
        seen.append(path)
        return collection

    monkeypatch.setattr("sage_vllm_daily.retrieval.storage.replay_collection", replay)
    result = validate_reader_once(
        data.input,
        data.output,
        reader_checkpoint=data.checkpoint,
        targets=data.targets,
        corrections=data.corrections,
        source_collection=archive,
        day=day,
        responses=data.frozen,
    )
    assert seen == [archive] and result["publication"]["status"] == "ready"


def test_cli_reports_partial_results_without_retries(dataset, monkeypatch, capsys):
    data = dataset(2, 1)
    entry = data.frozen["entries"][data.targets[0]]
    entry.pop("reply")
    entry["error_code"] = "budget_exhausted"
    assert invoke_cli(data, monkeypatch) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["publication"]["status"] == "partial"
    assert result["items"][data.targets[0]]["new_status"] == "retryable"
    assert result["model_calls"] == 0


@pytest.mark.parametrize("retained", [True, False])
def test_prior_reader_assertions_cannot_be_forgotten_in_one_shot(dataset, retained):
    data = dataset(1, 1)
    identity = data.targets[0]
    record = data.delivery[identity]
    if retained:
        record["receipt"]["fields"]["effects_and_limits"].update(
            ok=False, note="「接收端可以直接复用已有缓存块。」的适用条件未核实。"
        )
    else:
        fact = record["receipt"]["key_facts"][0]
        fact.update(present=False, display_field=None, display_quote=None)
        data.frozen["entries"][identity]["reply"]["review"]["key_facts"][0]["fact"] = (
            "另一项不同的结果。"
        )
    write_json(data.checkpoint / "reader-delivery.json", data.delivery)
    result = run(data)
    assert result["items"][identity]["validation_calls"] == 1
    assert result["items"][identity]["new_status"] != "ready"


def test_unique_corrections_json_keys_are_required(dataset):
    data = dataset(1, 1)
    path = data.root / "duplicated-corrections.json"
    pair = json.dumps(data.targets[0]) + ":" + json.dumps(data.corrections[data.targets[0]])
    path.write_text("{" + pair + "," + pair + "}", encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        run(data, corrections=path)
    assert not data.output.exists()


def test_unusable_target_placement_is_dropped_without_model_stage(dataset):
    data = dataset(1, 1)
    identity = data.targets[0]
    data.delivery[identity]["placement"]["source_sha256"] = "0" * 64
    write_json(data.checkpoint / "reader-delivery.json", data.delivery)
    result = run(data)
    assert result["publication"]["status"] == "ready"
    assert (
        "placement" not in json.loads((data.output / "reader-delivery.json").read_bytes())[identity]
    )
    assert result["model_calls"] == 0
