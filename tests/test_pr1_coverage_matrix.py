"""All four entry points agree on frozen coverage, including zero-body failures."""

import hashlib
import json
import runpy
from pathlib import Path

import pytest
import test_reader_publication as fixtures
from pydantic import HttpUrl
from test_production_daily_report import DAY

from sage_vllm_daily.contracts import paper_screening as contract
from sage_vllm_daily.daily_report.checkpoint_assembly import assemble_from_checkpoint
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report

card, pipeline = fixtures.card, fixtures.pipeline


@pytest.mark.parametrize("decided,total", [(0, 20), (16, 20), (17, 20), (20, 20), (0, 0)])
@pytest.mark.parametrize("written", [0, 16, 17, 20])
def test_execute_resume_checkpoint_and_deployment_agree(
    pipeline, monkeypatch, tmp_path, decided, total, written
):
    source, archive, originals, generator = pipeline(20)
    for original in originals:
        original.event.provenance = "github"
        original.event.url = HttpUrl(
            f"https://github.com/{original.event.repository}/pull/{original.event.pr_number}"
        )
    source.write_text("".join(row.model_dump_json() + "\n" for row in originals), encoding="utf8")
    inventory = json.loads(source.with_name("pr-inventory.json").read_bytes())
    inventory["cards_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    source.with_name("pr-inventory.json").write_text(json.dumps(inventory), encoding="utf8")
    ids = [f"arxiv:2610.{index:05}@v1" for index in range(total)]
    audit = {
        "mode": "normal",
        "policy_sha256": contract.POLICY_SHA256,
        "eligible_card_ids": ids,
        "selected_card_ids": [],
        "excluded_card_ids": ids[:decided],
        "pending_card_ids": ids[decided:],
        "decisions": [
            {"card_id": cid, "status": "pending", "reason": "同版材料待补", "boundary": "缺少正文"}
            for cid in ids[decided:]
        ],
    }
    selection = tmp_path / "paper.json"
    selection.write_text(json.dumps(audit), encoding="utf8")
    monkeypatch.setattr(contract, "validate_selection", lambda *a, **k: audit)
    written_ids = {row.card_id for row in originals[:written]}

    class Writer(generator):
        def write_reader_entry(self, card_id, sources):
            return dict(fixtures.FIELDS_VALUE) if card_id in written_ids else {}

    def execute(output, **options):
        return run_daily_report(
            source,
            output,
            Writer(),
            day=DAY,
            source_collection_path=archive,
            direct_reader_writing=True,
            paper_selection_checkpoint=selection,
            **options,
        )

    first = tmp_path / "first"
    if not written:
        with pytest.raises(DailyReportFailed):
            execute(first)
    else:
        execute(first)
    expected = json.loads((first / "manifest.json").read_bytes())
    assert expected["screen_coverage"]["ratio"] == (decided / total if total else None)
    assert expected["written_coverage"]["decided_ratio"] == written / 20
    resumed, assembled = tmp_path / "resumed", tmp_path / "assembled"
    for operation in (
        lambda: execute(resumed, reader_checkpoint=first),
        lambda: assemble_from_checkpoint(first, assembled, day=DAY),
    ):
        if written:
            operation()
        else:
            with pytest.raises(DailyReportFailed):
                operation()
    gate = runpy.run_path(str(Path(__file__).parents[1] / "deploy/daily-report/coverage_gate.py"))
    for directory in (first, resumed, assembled):
        actual = json.loads((directory / "manifest.json").read_bytes())
        assert actual["disposition_table"] == expected["disposition_table"]
        assert actual["delivery_result"] == expected["delivery_result"]
        assert gate["delivery_result"](actual["disposition_table"]) == expected["delivery_result"]
        assert actual["publication_ready"] is False
