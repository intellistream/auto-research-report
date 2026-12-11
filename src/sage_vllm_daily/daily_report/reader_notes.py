"""Public notices are independent of the private review checklist."""

from pydantic import TypeAdapter

from sage_vllm_daily.contracts.daily_report import PublicReaderText, ReaderNotes

_COVERAGE = TypeAdapter(PublicReaderText | None)
_NOTES = TypeAdapter(ReaderNotes)
PENDING_NOTE = "部分条目仍待复核。"
CHECKPOINT_NOTE = "本期由既有检查点续装，未新增模型审读。"


def reader_messages(report):
    """Preserve full scope disclosures alongside bounded supplemental notes."""
    coverage = _COVERAGE.validate_python(report.coverage_notice)
    notes = _NOTES.validate_python(report.reader_notes)
    return list(dict.fromkeys(([coverage] if coverage else []) + notes))


def pending_reader_notes(report, *, checkpoint=False):
    """Add short status only; never compress or replace existing reader content."""
    reader_messages(report)
    notes = list(report.reader_notes)
    additions = [CHECKPOINT_NOTE, PENDING_NOTE] if checkpoint else [PENDING_NOTE]
    missing = "".join(part for part in additions if not any(part in note for note in notes))
    if missing and len(notes) < 2:
        notes.append(missing)
    return _NOTES.validate_python(notes)
