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
