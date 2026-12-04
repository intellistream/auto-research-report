"""CPU-only checkpoint data contracts; fixtures are not model review receipts."""

import copy
import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from sage_vllm_daily.daily_report.reader import LIMITS, reader_source_hash

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy/daily-report/prepare_reader_checkpoint.py"
SPEC = importlib.util.spec_from_file_location("prepare_reader_checkpoint", SCRIPT)
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def load(path):
    return json.loads(path.read_bytes())


@pytest.fixture
def checkpoint(tmp_path):
    source, output, corrections = tmp_path / "source", tmp_path / "new", tmp_path / "changes.json"
    source.mkdir()
    fields = {
        "title_zh": "原有标题",
        "problem": "原有问题",
        "optimization": "原有方法",
        "effects_and_limits": "原有结果和适用限制",
    }
    digest = reader_source_hash({"body": "固定版本原来源"})
    placement = {
        "source_sha256": digest,
        "section_id": "prefill",
        "reason": "原位置理由",
        "source_id": "body",
        "quote": "固定版本原来源",
    }
    drafts = {
        cid: {"source_sha256": digest, "fields": dict(fields), "saved_extra": [cid]}
        for cid in ("changed", "verified-untouched", "failed-untouched")
    }
    reviews = {
        cid: {
            "draft_sha256": reader_source_hash(fields),
            "final": dict(fields),
            "receipt": {
                "source_sha256": digest,
                "fields_sha256": reader_source_hash(fields),
                "status": "verified" if cid == "verified-untouched" else "needs_revision",
                "original_check": {"note": "保留原始核验记录"},
            },
            "placement": copy.deepcopy(placement),
            "old_repair_history": [1, 2],
        }
        for cid in drafts
    }
    # The old preparer correctly starts from the reader's final, not an earlier draft.
    reviews["changed"]["final"]["optimization"] = "原复审已修正的方法"
    write(source / "reader-entries.json", drafts)
    write(source / "reader-delivery.json", reviews)
    write(
        corrections,
        {
            "changed": {
                "fields": {"effects_and_limits": "已据原来源核实的结果及限制"},
                "reason": "具体来源依据",
                "source_urls": ["https://example.invalid"],
            }
        },
    )
    return source, output, corrections


def test_only_requested_card_changes_and_no_body_receipt_is_fabricated(checkpoint):
    source, output, corrections = checkpoint
    original_bytes = {path: path.read_bytes() for path in (*source.iterdir(), corrections)}
    original_drafts = load(source / "reader-entries.json")
    original_reviews = load(source / "reader-delivery.json")
    result = helper.prepare_reader_checkpoint(*checkpoint)
    drafts, reviews = load(output / "reader-entries.json"), load(output / "reader-delivery.json")
    assert set(path.name for path in output.iterdir()) == {
        "reader-entries.json",
        "reader-delivery.json",
        "source-review-corrections.json",
    }
    assert drafts["changed"] == {
        **original_drafts["changed"],
        "fields": original_reviews["changed"]["final"] | load(corrections)["changed"]["fields"],
    }
    assert reviews["changed"] == {"placement": original_reviews["changed"]["placement"]}
    assert "status" not in reviews["changed"]["placement"]
    for cid in ("verified-untouched", "failed-untouched"):
        assert drafts[cid] == original_drafts[cid]
        assert reviews[cid] == original_reviews[cid]
    assert load(output / "source-review-corrections.json") == load(corrections)
    assert all(path.read_bytes() == raw for path, raw in original_bytes.items())
    assert result["corrected_card_ids"] == ["changed"]
    assert result["output"] == str(output.resolve())
    assert result["contract"]["limits"] == LIMITS
    for name, evidence in result["contract"]["modules"].items():
        assert Path(evidence["path"]) == ROOT / "src/sage_vllm_daily/daily_report" / f"{name}.py"
        assert evidence["sha256"] == hashlib.sha256(Path(evidence["path"]).read_bytes()).hexdigest()


@pytest.mark.parametrize(
    "fault",
    [
        "absent",
        "unconfirmed",
        "different_source",
        "unknown_section",
        "papers",
        "empty_quote",
        "missing_reason",
        "invented_status",
    ],
)
def test_unusable_placement_is_retired_instead_of_clearing_other_cards(checkpoint, fault):
    source, output, _ = checkpoint
    reviews = load(source / "reader-delivery.json")
    target = reviews["changed"]
    if fault == "absent":
        target.pop("placement")
    elif fault == "unconfirmed":
        target["placement"]["status"] = "unconfirmed"
    elif fault == "different_source":
        target["placement"]["source_sha256"] = "0" * 64
    elif fault == "unknown_section":
        target["placement"]["section_id"] = "made_up"
    elif fault == "papers":
        target["placement"]["section_id"] = "papers"
    elif fault == "empty_quote":
        target["placement"]["quote"] = " "
    elif fault == "missing_reason":
        target["placement"].pop("reason")
    elif fault == "invented_status":
        target["placement"]["status"] = "verified"
    write(source / "reader-delivery.json", reviews)
    helper.prepare_reader_checkpoint(*checkpoint)
    result = load(output / "reader-delivery.json")
    assert "changed" not in result
    assert result == {key: value for key, value in reviews.items() if key != "changed"}


def test_no_review_yet_uses_original_draft_and_still_does_not_invent_a_receipt(checkpoint):
    source, output, _ = checkpoint
    reviews = load(source / "reader-delivery.json")
    reviews.pop("changed")
    write(source / "reader-delivery.json", reviews)
    helper.prepare_reader_checkpoint(*checkpoint)
    assert load(output / "reader-entries.json")["changed"]["fields"]["optimization"] == "原有方法"
    assert load(output / "reader-delivery.json") == reviews


def test_two_pending_paper_shapes_preserve_27_verified_records_and_original_failure(checkpoint):
    source, output, corrections = checkpoint
    old_drafts = load(source / "reader-entries.json")
    old_reviews = load(source / "reader-delivery.json")
    drafts = {
        f"untouched-{index}": copy.deepcopy(old_drafts["verified-untouched"]) for index in range(27)
    }
    reviews = {cid: copy.deepcopy(old_reviews["verified-untouched"]) for cid in drafts}
    js2, polaris = "arxiv:2611.38629@v1", "arxiv:2612.00074@v1"
    drafts[js2] = copy.deepcopy(old_drafts["changed"])
    drafts[js2]["error_code"] = "paper_relation_unknown_source_quote"
    drafts[polaris] = copy.deepcopy(old_drafts["changed"])
    drafts[polaris]["fields"].pop("effects_and_limits")
    write(source / "reader-entries.json", drafts)
    write(source / "reader-delivery.json", reviews)
    changes = {
        js2: {"retry_error_code": "paper_relation_unknown_source_quote"},
        polaris: {"fields": {"effects_and_limits": "按原来源写成中文的结果与限制"}},
    }
    write(corrections, changes)
    budget = source.parent / "model-state.json"
    write(budget, {"deep_calls": 7, "summary_calls": 2, "pending": None})
    original = {path: path.read_bytes() for path in (*source.iterdir(), corrections, budget)}
    helper.prepare_reader_checkpoint(*checkpoint)
    new_drafts = load(output / "reader-entries.json")
    new_reviews = load(output / "reader-delivery.json")
    assert len(new_drafts) == 29 and new_reviews == reviews
    for cid in reviews:
        assert new_drafts[cid] == drafts[cid]
    assert new_drafts[js2] == {k: v for k, v in drafts[js2].items() if k != "error_code"}
    assert new_drafts[polaris] == drafts[polaris] | {
        "fields": drafts[polaris]["fields"] | changes[polaris]["fields"]
    }
    assert js2 not in new_reviews and polaris not in new_reviews
    assert load(output / "source-review-corrections.json") == changes
    assert all(path.read_bytes() == raw for path, raw in original.items())


@pytest.mark.parametrize("fields", [None, {}])
def test_explicit_exact_error_retry_retires_body_review_even_without_text_edits(checkpoint, fields):
    source, output, corrections = checkpoint
    drafts = load(source / "reader-entries.json")
    drafts["changed"]["error_code"] = "paper_relation_unknown_source_quote"
    write(source / "reader-entries.json", drafts)
    change = {"retry_error_code": drafts["changed"]["error_code"]}
    if fields is not None:
        change["fields"] = fields
    write(corrections, {"changed": change})
    helper.prepare_reader_checkpoint(*checkpoint)
    assert "error_code" not in load(output / "reader-entries.json")["changed"]
    assert load(output / "reader-delivery.json")["changed"] == {
        "placement": load(source / "reader-delivery.json")["changed"]["placement"]
    }
    assert load(output / "source-review-corrections.json")["changed"] == change
    assert (
        load(source / "reader-entries.json")["changed"]["error_code"] == change["retry_error_code"]
    )


def test_empty_failed_draft_exact_retry_requires_complete_prose_without_approval(checkpoint):
    source, output, corrections = checkpoint
    drafts = load(source / "reader-entries.json")
    reviews = load(source / "reader-delivery.json")
    fields = drafts["changed"]["fields"].copy()
    drafts["changed"]["fields"] = {}
    drafts["changed"]["error_code"] = "reader_evidence_unanchored_number"
    reviews.pop("changed")
    write(source / "reader-entries.json", drafts)
    write(source / "reader-delivery.json", reviews)
    write(
        corrections,
        {"changed": {"retry_error_code": drafts["changed"]["error_code"], "fields": fields}},
    )
    budget = source.parent / "model-state.json"
    cache = source.parent / "response-original.json"
    write(budget, {"deep_calls": 4, "summary_calls": 1, "completed_requests": ["original"]})
    write(cache, {"request_hash": "original", "content": "原模型响应"})
    originals = {
        path: path.read_bytes() for path in (*source.iterdir(), corrections, budget, cache)
    }

    helper.prepare_reader_checkpoint(*checkpoint)

    expected = {key: value for key, value in drafts["changed"].items() if key != "error_code"}
    expected["fields"] = fields
    assert load(output / "reader-entries.json")["changed"] == expected
    assert load(output / "reader-delivery.json") == reviews
    for identity in ("verified-untouched", "failed-untouched"):
        assert load(output / "reader-entries.json")[identity] == drafts[identity]
    assert load(output / "source-review-corrections.json") == load(corrections)
    assert all(path.read_bytes() == raw for path, raw in originals.items())


@pytest.mark.parametrize(
    "fault",
    [
        "missing_retry",
        "wrong_retry",
        "no_error_marker",
        "missing_field",
        "no_fields",
        "unknown_field",
        "invalid_value",
        "overlong",
        "missing_baseline",
        "none_baseline",
        "list_baseline",
        "unknown_baseline",
        "empty_final_displaces_real_draft",
    ],
)
def test_empty_failed_draft_recovery_rejects_unbound_or_incomplete_inputs(checkpoint, fault):
    source, output, corrections = checkpoint
    drafts = load(source / "reader-entries.json")
    reviews = load(source / "reader-delivery.json")
    fields = drafts["changed"]["fields"].copy()
    drafts["changed"]["fields"] = {}
    drafts["changed"]["error_code"] = "reader_evidence_unanchored_number"
    reviews.pop("changed")
    change = {"retry_error_code": drafts["changed"]["error_code"], "fields": fields}
    if fault == "missing_retry":
        change.pop("retry_error_code")
    elif fault == "wrong_retry":
        change["retry_error_code"] = "different_failure"
    elif fault == "no_error_marker":
        drafts["changed"].pop("error_code")
    elif fault == "missing_field":
        fields.pop("effects_and_limits")
    elif fault == "no_fields":
        change["fields"] = {}
    elif fault == "unknown_field":
        fields["unknown"] = "未知字段"
    elif fault == "invalid_value":
        fields["problem"] = None
    elif fault == "overlong":
        fields["problem"] = "字" * (LIMITS["problem"] + 1)
    elif fault == "missing_baseline":
        drafts["changed"].pop("fields")
    elif fault == "none_baseline":
        drafts["changed"]["fields"] = None
    elif fault == "list_baseline":
        drafts["changed"]["fields"] = []
    elif fault == "unknown_baseline":
        drafts["changed"]["fields"] = {"unknown": "未知旧字段"}
    elif fault == "empty_final_displaces_real_draft":
        drafts["changed"]["fields"] = fields.copy()
        reviews["changed"] = {"final": {}}
    write(source / "reader-entries.json", drafts)
    write(source / "reader-delivery.json", reviews)
    write(corrections, {"changed": change})
    originals = {path: path.read_bytes() for path in (*source.iterdir(), corrections)}

    with pytest.raises(ValueError):
        helper.prepare_reader_checkpoint(*checkpoint)

    assert not output.exists()
    assert all(path.read_bytes() == raw for path, raw in originals.items())


def test_normal_field_correction_cannot_silently_clear_a_failed_paper_marker(checkpoint):
    source, output, _ = checkpoint
    drafts = load(source / "reader-entries.json")
    drafts["changed"]["error_code"] = "paper_relation_unknown_source_quote"
    write(source / "reader-entries.json", drafts)
    helper.prepare_reader_checkpoint(*checkpoint)
    assert (
        load(output / "reader-entries.json")["changed"]["error_code"]
        == drafts["changed"]["error_code"]
    )


def placement_sha256(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def test_placement_only_retry_preserves_all_drafts_and_body_approvals(checkpoint):
    source, output, corrections = checkpoint
    drafts = load(source / "reader-entries.json")
    reviews = load(source / "reader-delivery.json")
    target = "verified-untouched"
    # The source checkpoint's formatting is also preserved for untouched drafts.
    (source / "reader-entries.json").write_text(
        json.dumps(drafts, ensure_ascii=False, indent=4) + "\n", encoding="utf-8"
    )
    change = {"retry_placement_sha256": placement_sha256(reviews[target]["placement"])}
    write(corrections, {target: change})
    before = {path: path.read_bytes() for path in (*source.iterdir(), corrections)}
    helper.prepare_reader_checkpoint(*checkpoint)
    expected = copy.deepcopy(reviews)
    expected[target].pop("placement")
    assert load(output / "reader-delivery.json") == expected
    assert (output / "reader-entries.json").read_bytes() == before[source / "reader-entries.json"]
    assert load(output / "source-review-corrections.json") == {target: change}
    assert all(path.read_bytes() == raw for path, raw in before.items())


@pytest.mark.parametrize(
    "fault",
    [
        "wrong_hash",
        "null_hash",
        "boolean_hash",
        "uppercase_hash",
        "missing_review",
        "invalid_review",
        "missing_placement",
        "foreign_source",
        "invalid_source",
        "unconfirmed",
        "invented_status",
        "unknown_section",
        "papers",
        "empty_quote",
        "missing_reason",
        "unknown_id",
        "empty_fields",
        "null_fields",
        "no_op_fields",
        "changed_fields",
        "error_retry",
    ],
)
def test_invalid_or_mixed_placement_retry_is_rejected_before_output(checkpoint, fault):
    source, output, corrections = checkpoint
    drafts = load(source / "reader-entries.json")
    reviews = load(source / "reader-delivery.json")
    target = "verified-untouched"
    row = reviews[target]
    if fault == "missing_review":
        reviews.pop(target)
    elif fault == "invalid_review":
        reviews[target] = []
    elif fault == "missing_placement":
        row.pop("placement")
    elif fault == "foreign_source":
        row["placement"]["source_sha256"] = "0" * 64
    elif fault == "invalid_source":
        drafts[target]["source_sha256"] = True
    elif fault in {"unconfirmed", "invented_status"}:
        row["placement"]["status"] = "unconfirmed" if fault == "unconfirmed" else "verified"
    elif fault == "unknown_section":
        row["placement"]["section_id"] = "unknown"
    elif fault == "papers":
        row["placement"]["section_id"] = "papers"
    elif fault == "empty_quote":
        row["placement"]["quote"] = " "
    elif fault == "missing_reason":
        row["placement"].pop("reason")
    change = {"retry_placement_sha256": placement_sha256(row.get("placement"))}
    if fault == "wrong_hash":
        change["retry_placement_sha256"] = "0" * 64
    elif fault == "null_hash":
        change["retry_placement_sha256"] = None
    elif fault == "boolean_hash":
        change["retry_placement_sha256"] = True
    elif fault == "uppercase_hash":
        change["retry_placement_sha256"] = change["retry_placement_sha256"].upper()
    elif fault == "unknown_id":
        target = "not-in-checkpoint"
    elif fault == "empty_fields":
        change["fields"] = {}
    elif fault == "null_fields":
        change["fields"] = None
    elif fault == "no_op_fields":
        change["fields"] = {"problem": row["final"]["problem"]}
    elif fault == "changed_fields":
        change["fields"] = {"problem": "本次不允许混合的正文更正"}
    elif fault == "error_retry":
        drafts[target]["error_code"] = "saved_failure"
        change["retry_error_code"] = "saved_failure"
    write(source / "reader-entries.json", drafts)
    write(source / "reader-delivery.json", reviews)
    write(corrections, {target: change})
    before = {path: path.read_bytes() for path in (*source.iterdir(), corrections)}
    with pytest.raises(ValueError):
        helper.prepare_reader_checkpoint(*checkpoint)
    assert not output.exists()
    assert all(path.read_bytes() == raw for path, raw in before.items())


def test_later_invalid_placement_retry_does_not_publish_an_earlier_valid_change(checkpoint):
    source, output, corrections = checkpoint
    reviews = load(source / "reader-delivery.json")
    write(
        corrections,
        {
            "changed": {
                "retry_placement_sha256": placement_sha256(reviews["changed"]["placement"])
            },
            "verified-untouched": {"retry_placement_sha256": "0" * 64},
        },
    )
    before = {path: path.read_bytes() for path in (*source.iterdir(), corrections)}
    with pytest.raises(ValueError):
        helper.prepare_reader_checkpoint(*checkpoint)
    assert not output.exists()
    assert all(path.read_bytes() == raw for path, raw in before.items())


@pytest.mark.parametrize(
    "fault",
    [
        "missing_marker",
        "mismatch",
        "empty",
        "nonstring",
        "null_fields",
        "unknown_field",
        "still_incomplete",
        "invalid_retained",
    ],
)
def test_invalid_retry_or_incomplete_baseline_never_creates_a_checkpoint(checkpoint, fault):
    source, output, corrections = checkpoint
    drafts = load(source / "reader-entries.json")
    reviews = load(source / "reader-delivery.json")
    reviews.pop("changed")
    drafts["changed"]["error_code"] = "paper_relation_unknown_source_quote"
    change = {"retry_error_code": drafts["changed"]["error_code"]}
    if fault == "missing_marker":
        drafts["changed"].pop("error_code")
    elif fault == "mismatch":
        change["retry_error_code"] = "different_error"
    elif fault == "empty":
        change["retry_error_code"] = ""
    elif fault == "nonstring":
        change["retry_error_code"] = True
    elif fault == "null_fields":
        change["fields"] = None
    elif fault == "unknown_field":
        change["fields"] = {"unknown": "文本"}
    elif fault == "still_incomplete":
        drafts["changed"]["fields"].pop("effects_and_limits")
    else:
        drafts["changed"]["fields"].pop("effects_and_limits")
        drafts["changed"]["fields"]["optimization"] = ""
        change["fields"] = {"effects_and_limits": "补齐结果"}
    write(source / "reader-entries.json", drafts)
    write(source / "reader-delivery.json", reviews)
    write(corrections, {"changed": change})
    before = {path: path.read_bytes() for path in (*source.iterdir(), corrections)}
    with pytest.raises(ValueError):
        helper.prepare_reader_checkpoint(*checkpoint)
    assert not output.exists()
    assert all(path.read_bytes() == raw for path, raw in before.items())


@pytest.mark.parametrize("old_text", ["", None, "字" * (LIMITS["effects_and_limits"] + 1)])
def test_a_correction_can_fix_the_old_failed_fields_empty_or_overlong_value(checkpoint, old_text):
    source, output, _ = checkpoint
    reviews = load(source / "reader-delivery.json")
    reviews["changed"]["final"]["effects_and_limits"] = old_text
    write(source / "reader-delivery.json", reviews)
    helper.prepare_reader_checkpoint(*checkpoint)
    fields = load(output / "reader-entries.json")["changed"]["fields"]
    assert fields["effects_and_limits"] == "已据原来源核实的结果及限制"
    assert "receipt" not in load(output / "reader-delivery.json")["changed"]


@pytest.mark.parametrize("name", LIMITS)
def test_real_release_field_limit_accepts_boundary_and_rejects_overflow(checkpoint, name):
    source, output, corrections = checkpoint
    write(corrections, {"changed": {"fields": {name: "字" * (LIMITS[name] + 1)}}})
    with pytest.raises(ValueError, match="exceeds"):
        helper.prepare_reader_checkpoint(*checkpoint)
    assert not output.exists()
    assert sorted(path.name for path in output.parent.iterdir()) == ["changes.json", "source"]
    write(corrections, {"changed": {"fields": {name: "字" * LIMITS[name]}}})
    helper.prepare_reader_checkpoint(*checkpoint)
    assert len(load(output / "reader-entries.json")["changed"]["fields"][name]) == LIMITS[name]


@pytest.mark.parametrize(
    "fault",
    [
        "empty",
        "array",
        "unknown_card",
        "missing_fields",
        "empty_fields",
        "unknown_field",
        "empty_text",
        "whitespace",
        "nonstring",
        "bad_correction",
        "duplicate",
        "invalid_json",
        "bad_drafts",
        "bad_reviews",
        "bad_target_draft",
        "bad_target_review",
        "missing_source",
        "bad_final",
        "no_change",
        "late_invalid_card",
    ],
)
def test_invalid_input_never_publishes_a_partial_checkpoint(checkpoint, fault):
    source, output, corrections = checkpoint
    changes = load(corrections)
    if fault == "empty":
        changes = {}
    elif fault == "array":
        changes = []
    elif fault == "unknown_card":
        changes["unknown"] = changes.pop("changed")
    elif fault == "missing_fields":
        changes["changed"] = {"reason": "没有正文修正"}
    elif fault == "empty_fields":
        changes["changed"]["fields"] = {}
    elif fault == "unknown_field":
        changes["changed"]["fields"] = {"problem_typo": "文本"}
    elif fault == "empty_text":
        changes["changed"]["fields"] = {"problem": ""}
    elif fault == "whitespace":
        changes["changed"]["fields"] = {"problem": " \n "}
    elif fault == "nonstring":
        changes["changed"]["fields"] = {"problem": None}
    elif fault == "bad_correction":
        changes["changed"] = None
    elif fault == "late_invalid_card":
        changes["failed-untouched"] = {"fields": {"unknown": "文本"}}
    if fault in {"bad_drafts", "bad_target_draft", "missing_source"}:
        drafts = load(source / "reader-entries.json")
        if fault == "bad_drafts":
            drafts = []
        elif fault == "bad_target_draft":
            drafts["changed"] = "bad"
        else:
            drafts["changed"].pop("source_sha256")
        write(source / "reader-entries.json", drafts)
    if fault in {"bad_reviews", "bad_target_review", "bad_final"}:
        reviews = load(source / "reader-delivery.json")
        if fault == "bad_reviews":
            reviews = []
        elif fault == "bad_target_review":
            reviews["changed"] = None
        else:
            reviews["changed"]["final"] = {"problem": "缺失其他正文栏"}
        write(source / "reader-delivery.json", reviews)
    if fault == "no_change":
        changes["changed"]["fields"] = {"problem": "原有问题"}
    write(corrections, changes)
    if fault == "duplicate":
        corrections.write_text('{"changed": {}, "changed": {}}', encoding="utf-8")
    elif fault == "invalid_json":
        corrections.write_text("{", encoding="utf-8")
    originals = {path: path.read_bytes() for path in (*source.iterdir(), corrections)}
    with pytest.raises(ValueError):
        helper.prepare_reader_checkpoint(*checkpoint)
    assert not output.exists()
    assert sorted(path.name for path in output.parent.iterdir()) == ["changes.json", "source"]
    assert all(path.read_bytes() == raw for path, raw in originals.items())


@pytest.mark.parametrize("kind", ["directory", "file", "source", "source_child"])
def test_existing_output_and_source_paths_are_never_overwritten(checkpoint, kind):
    source, output, corrections = checkpoint
    if kind == "directory":
        output.mkdir()
        (output / "keep").write_bytes(b"original")
    elif kind == "file":
        output.write_bytes(b"original")
    elif kind == "source":
        output = source
    else:
        output = source / "new"
    originals = {path: path.read_bytes() for path in source.iterdir()}
    with pytest.raises((FileExistsError, ValueError)):
        helper.prepare_reader_checkpoint(source, output, corrections)
    assert all(path.read_bytes() == raw for path, raw in originals.items())
    if kind == "directory":
        assert (output / "keep").read_bytes() == b"original"
    elif kind == "file":
        assert output.read_bytes() == b"original"
    elif kind == "source_child":
        assert not output.exists()


def test_write_failure_cleans_staging_and_does_not_publish_half_output(checkpoint, monkeypatch):
    source, output, _ = checkpoint
    original_write = Path.write_bytes

    def fail_second_file(path, raw):
        if path.name == "reader-delivery.json" and path.parent != source:
            raise OSError("simulated full disk")
        return original_write(path, raw)

    monkeypatch.setattr(Path, "write_bytes", fail_second_file)
    with pytest.raises(OSError, match="full disk"):
        helper.prepare_reader_checkpoint(*checkpoint)
    assert not output.exists()
    assert sorted(path.name for path in output.parent.iterdir()) == ["changes.json", "source"]


def test_output_created_while_staging_is_not_replaced(checkpoint, monkeypatch):
    _, output, _ = checkpoint
    original_write = Path.write_bytes

    def concurrent_output(path, raw):
        if path.name == "source-review-corrections.json":
            output.mkdir()
            original_write(output / "other-process", b"keep")
        return original_write(path, raw)

    monkeypatch.setattr(Path, "write_bytes", concurrent_output)
    with pytest.raises(FileExistsError):
        helper.prepare_reader_checkpoint(*checkpoint)
    assert {path.name for path in output.iterdir()} == {"other-process"}
    assert (output / "other-process").read_bytes() == b"keep"


def test_cli_import_is_lazy_and_explicit_source_works_in_isolated_interpreter(checkpoint):
    probe = subprocess.run(
        [
            sys.executable,
            "-B",
            "-I",
            "-c",
            "import runpy,sys;runpy.run_path(sys.argv[1]);"
            "assert not any(k=='sage_vllm_daily' or k.startswith('sage_vllm_daily.') for k in sys.modules)",
            str(SCRIPT),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert probe.returncode == 0, probe.stderr
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            "-I",
            str(SCRIPT),
            *map(str, checkpoint),
            "--generator-src",
            str(ROOT / "src"),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    evidence = json.loads(result.stdout)
    assert evidence["contract"]["generator_src"] == str((ROOT / "src").resolve())
    assert evidence["contract"]["limits"] == LIMITS
    assert evidence["corrected_card_ids"] == ["changed"]


@pytest.mark.parametrize("kind", ["relative", "missing", "wrong_package", "already_imported"])
def test_explicit_source_cannot_silently_mix_release_contracts(
    checkpoint, kind, monkeypatch, tmp_path
):
    _, output, _ = checkpoint
    selected = ROOT / "src"
    if kind == "relative":
        selected = Path("src")
    elif kind == "missing":
        selected = tmp_path / "missing-source"
    elif kind == "wrong_package":
        selected = tmp_path
    else:
        fake = type(sys)("sage_vllm_daily.foreign_test_module")
        fake.__file__ = str(tmp_path / "other-release.py")
        monkeypatch.setitem(sys.modules, fake.__name__, fake)
    with pytest.raises(ValueError):
        helper.prepare_reader_checkpoint(*checkpoint, generator_src=selected)
    assert not output.exists()


def test_cli_rejects_bad_fields_before_any_output(checkpoint, capsys):
    _, output, corrections = checkpoint
    write(corrections, {"changed": {"fields": {"unknown": "文本"}}})
    with pytest.raises(SystemExit) as raised:
        helper.main([*map(str, checkpoint)])
    assert raised.value.code == 2
    assert "unknown" in capsys.readouterr().err
    assert not output.exists()
