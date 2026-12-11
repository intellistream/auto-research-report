"""Public notices are independent of the private review checklist."""

from pydantic import TypeAdapter

from sage_vllm_daily.contracts.daily_report import PublicReaderText, ReaderNotes

_COVERAGE = TypeAdapter(PublicReaderText | None)
_NOTES = TypeAdapter(ReaderNotes)
PENDING_NOTE = "部分条目仍待复核。"
CHECKPOINT_NOTE = "本期由既有检查点续装，未新增模型审读。"


def reader_messages(report):
    """Use structured notes first; recheck fields even after unchecked model copies."""
    coverage = _COVERAGE.validate_python(report.coverage_notice)
    notes = _NOTES.validate_python(report.reader_notes)
    return notes or ([coverage] if coverage else [])


def pending_reader_notes(report, *, checkpoint=False):
    """Keep short scope disclosures without copying any checklist data."""
    scope = " ".join(" ".join(reader_messages(report)).split())
    prefix = CHECKPOINT_NOTE if checkpoint and CHECKPOINT_NOTE not in scope else ""
    suffix = PENDING_NOTE if PENDING_NOTE not in scope else ""
    if not scope or len(prefix + scope + suffix) > 160:
        scope = (
            "本期为合成测试，仅覆盖本次输入材料。" if report.synthetic else "本期仅覆盖已采集材料。"
        )
        suffix = PENDING_NOTE
    return _NOTES.validate_python([prefix + scope + suffix])
