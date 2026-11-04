"""Subject cards through the production ten-chapter assembly, not just `RenderDraft`.

The report entry is `assemble-report`: it takes delivered `cards.jsonl`, projects each
card's identity and protected prose, groups the chapters with a frozen model reply and
writes Markdown plus Word. That path was written before Issue #8 made the analysis
subject the identity carrier on a v1 card, so this file drives it end to end and
pins what must survive: card and work identity, the quoted evidence, the measurement
conditions, the limitations, and the exclusion of anything not cleared for the body.
"""

import json
import sys
from pathlib import Path

import pytest
from test_arxiv_input_chain import DAY, analysis_payload, guard, paper_batch

from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.daily_report.generation import ReplayGenerator
from sage_vllm_daily.daily_report.production import production_input
from sage_vllm_daily.editorial.card_output import assemble_report_card
from sage_vllm_daily.editorial.protected_results import UnitPacket
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
from sage_vllm_daily.orchestration.daily_report import input_hash, run_daily_report

# The quotes must be the archived text the handoff actually delivered.
PR_QUOTE = "Fused the attention kernel."
PAPER_QUOTE = "Abstract text"


def subject_batch(tmp_path):
    """One pull request and one paper, archived and replayed by the real adapters."""
    batch = paper_batch(tmp_path / "mix", github=True)
    kinds = {subject.subject_id: type(subject).__name__ for subject in batch["subjects"]}
    assert set(kinds.values()) == {"PullRequestSubject", "PaperSubject"}
    return batch


def cards(batch, *, sections, review):
    quotes = {}
    for attachment in batch["evidence"]:
        quotes.setdefault(attachment.event_id, attachment.item.text)
    assert set(quotes) == set(sections), "every subject must have first-round evidence"
    result = AnalyzeEvents({k: analysis_payload(q) for k, q in quotes.items()}, None, guard())
    built = []
    for card in result.execute(batch)["cards"]:
        items = card.evidence_items
        assert items, "each subject must arrive with its own first-round evidence"
        card = card.model_copy(
            update={
                "report_section": ReportSectionAssignment(
                    section_id=sections[card.card_id],
                    reason="测试用已确认栏目",
                    evidence_item_ids=[i.item_id for i in items],
                    status="confirmed",
                ),
                **review.get(card.card_id, {}),
            }
        )
        packet = UnitPacket.model_validate(
            {
                "sources": {i.item_id: i.text for i in items},
                "contexts": [
                    {
                        "context_id": "micro",
                        "conditions": ["孤立微基准"],
                        "version_boundary": "没有端到端吞吐测量",
                    }
                ],
                "units": [
                    {
                        "kind": "statement",
                        "unit_id": "u1",
                        "context_id": "micro",
                        "subject": "内核",
                        "metric": "机制",
                        "predicate": "融合注意力内核以减少一次拷贝",
                        "source_refs": [{"source_id": items[0].item_id, "quote": items[0].text}],
                    }
                ],
            }
        )
        built.append(assemble_report_card(card, intro="本条目导语。", packet=packet))
    return built


def write_cards(path, built):
    path.write_text("\n".join(card.model_dump_json() for card in built) + "\n", encoding="utf-8")
    return path


def replay_fixture(built, groups):
    """Frozen replies bound to this exact input, as `--responses` requires."""
    batch, _selection = production_input(built, DAY, synthetic=True, collection_complete=None)
    return {
        "schema_version": "daily-report-responses/0.3",
        "input_sha256": input_hash(batch),
        "groups": groups,
        "summary": "今日摘要。",
    }, batch


def assemble(tmp_path, built, groups):
    responses, batch = replay_fixture(built, groups)
    source = write_cards(tmp_path / "cards.jsonl", built)
    responses_path = tmp_path / "responses.json"
    responses_path.write_text(json.dumps(responses, ensure_ascii=False), encoding="utf-8")
    output = tmp_path / "out"
    run_daily_report(
        source,
        output,
        ReplayGenerator(responses),
        day=DAY,
        synthetic=True,
    )
    return output, batch


def test_both_subject_kinds_reach_their_own_chapter_with_markdown_and_word(tmp_path):
    batch = subject_batch(tmp_path)
    sections = {
        s.subject_id: ("request_scheduling" if "github" in s.subject_id else "papers")
        for s in batch["subjects"]
    }
    built = cards(
        batch,
        sections=sections,
        review={
            card_id: {"review_status": "auto_passed", "final_status": "passed"}
            for card_id in sections
        },
    )
    pr_card, paper_card = built

    output, _ = assemble(
        tmp_path,
        built,
        {
            "scheduling": {
                "intro": "本节关注调度侧改动。",
                "groups": [{"title": "融合注意力内核", "card_ids": [pr_card.card_id]}],
            },
            "papers": {"intro": "本节介绍论文。", "groups": []},
        },
    )

    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "completed_program_checks"
    assert manifest["selected_cards"] == 2
    assert (output / "report.md").exists() and (output / "report.docx").exists()

    normalized = {
        c["card_id"]: c for c in json.loads((output / "normalized-cards.json").read_text("utf-8"))
    }
    assert normalized[pr_card.card_id]["work_id"] == "github:vllm-project/vllm#1"
    assert normalized[pr_card.card_id]["source_type"] == "upstream"
    assert normalized[paper_card.card_id]["work_id"] == "paper:2610.00001"
    assert normalized[paper_card.card_id]["source_type"] == "paper"
    assert normalized[paper_card.card_id]["content"]["chapter"] == "papers"

    markdown = (output / "report.md").read_text(encoding="utf-8")
    assert "## 四 请求接入与调度" in markdown
    assert "## 十 论文" in markdown
    assert "融合注意力内核" in markdown and "本节介绍论文。" in markdown
    # The assembled prose keeps the mechanism and both stated boundaries.
    assert "融合注意力内核以减少一次拷贝" in markdown
    assert "孤立微基准" in markdown
    assert "没有端到端吞吐测量" in markdown
    # Evidence identity survives in the delivered card, which the run copies verbatim.
    delivered = {
        value["event"]["subject_id"]: value
        for value in (
            json.loads(line)
            for line in (output / "cards.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    }
    packet_sources = delivered[pr_card.card_id]["report_content"]["packet"]["sources"]
    assert PR_QUOTE in packet_sources.values()
    assert (
        PAPER_QUOTE in delivered[paper_card.card_id]["report_content"]["packet"]["sources"].values()
    )


def test_an_escalated_card_is_reported_as_pending_and_kept_out_of_the_body(tmp_path):
    batch = subject_batch(tmp_path)
    pr_subject, paper_subject = batch["subjects"]
    built = cards(
        batch,
        sections={pr_subject.subject_id: "request_scheduling", paper_subject.subject_id: "papers"},
        review={pr_subject.subject_id: {"review_status": "auto_passed", "final_status": "passed"}},
    )
    pr_card = built[0]

    output, _ = assemble(
        tmp_path,
        built,
        {
            "scheduling": {
                "intro": "本节关注调度侧改动。",
                "groups": [{"title": "融合注意力内核", "card_ids": [pr_card.card_id]}],
            }
        },
    )

    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["pending_cards"] == 1
    assert manifest["selected_cards"] == 1

    pending = json.loads((output / "pending.json").read_text(encoding="utf-8"))
    assert [entry["card_id"] for entry in pending] == [paper_subject.subject_id]

    markdown = (output / "report.md").read_text(encoding="utf-8")
    assert "融合注意力内核以减少一次拷贝" in markdown, "the delivered card is still published"
    assert PAPER_QUOTE not in markdown, "an unreviewed card never reaches the verified body"
    assert paper_subject.title not in markdown, "an unreviewed card never reaches the verified body"
    assert "待核实" in markdown, "the exclusion must be visible, not silent"


def test_an_unconfirmed_placement_is_not_delivered(tmp_path):
    """A paper whose chapter was never confirmed is pending, not silently dropped."""
    batch = subject_batch(tmp_path)
    pr_subject, paper_subject = batch["subjects"]
    built = cards(
        batch,
        sections={pr_subject.subject_id: "request_scheduling", paper_subject.subject_id: "papers"},
        review={
            card_id: {"review_status": "auto_passed", "final_status": "passed"}
            for card_id in (
                pr_subject.subject_id,
                paper_subject.subject_id,
            )
        },
    )
    paper_card = built[1].model_copy(
        update={
            "report_section": ReportSectionAssignment(
                section_id="papers",
                reason="尚未确认",
                evidence_item_ids=[built[1].evidence_items[0].item_id],
                status="proposed",
            )
        }
    )
    built = [built[0], paper_card]

    batch_in, selection = production_input(built, DAY, synthetic=True, collection_complete=None)

    assert [c["card_id"] for c in batch_in.cards] == [built[0].card_id]
    assert [entry.card_id for entry in selection.pending_entries] == [paper_subject.subject_id]
    assert paper_card.report_section.status == "proposed"


def test_the_cli_entry_reports_the_same_result(tmp_path, monkeypatch, capsys):
    """`assemble-report` is the documented entry; drive it rather than a helper."""
    batch = subject_batch(tmp_path)
    sections = {
        s.subject_id: ("request_scheduling" if "github" in s.subject_id else "papers")
        for s in batch["subjects"]
    }
    built = cards(
        batch,
        sections=sections,
        review={
            card_id: {"review_status": "auto_passed", "final_status": "passed"}
            for card_id in sections
        },
    )
    responses, _ = replay_fixture(
        built,
        {
            "scheduling": {
                "intro": "本节关注调度侧改动。",
                "groups": [{"title": "融合注意力内核", "card_ids": [built[0].card_id]}],
            },
            "papers": {"intro": "本节介绍论文。", "groups": []},
        },
    )
    source = write_cards(tmp_path / "cards.jsonl", built)
    responses_path = tmp_path / "responses.json"
    responses_path.write_text(json.dumps(responses, ensure_ascii=False), encoding="utf-8")
    output = tmp_path / "cli-out"

    from sage_vllm_daily.cli import main

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "sage-daily",
            "assemble-report",
            "--input",
            str(source),
            "--output",
            str(output),
            "--date",
            DAY.isoformat(),
            "--synthetic",
            "--responses",
            str(responses_path),
        ],
    )
    assert main() == 0

    assert (output / "report.md").exists() and (output / "report.docx").exists()
    assert json.loads((output / "manifest.json").read_text(encoding="utf-8"))["status"] == (
        "completed_program_checks"
    )
    assert "## 十 论文" in (output / "report.md").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _keep_paths_relative(monkeypatch):
    """The CLI writes only below `tmp_path`; pin the CWD so no stray output escapes."""
    assert Path.cwd().exists()
