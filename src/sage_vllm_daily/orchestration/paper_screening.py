"""Run the ordinary paper screen MapFunction as a genuine recovery-only SAGE stage."""

from pathlib import Path
from uuid import uuid4

from sage.foundation import BatchFunction, SinkFunction
from sage.runtime import LocalEnvironment, StopSignal

from sage_vllm_daily.contracts.paper_screening import sha
from sage_vllm_daily.operators.search.paper_high_value import PaperHighValueScreen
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
