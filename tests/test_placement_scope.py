import pytest

from sage_vllm_daily.daily_report.placement_scope import pipeline_intermediate_placement
from sage_vllm_daily.daily_report.reader import reader_placement_chapter

RECORD = "github:pull:vllm-project/vllm:42"
BODY = RECORD + ":body:captured"
DIFF = RECORD + ":files:head:patch"
MODEL = "vllm/models/example/model.py"
RUNNER = "vllm/v1/worker/gpu/model_runner.py"
CONNECTOR = "vllm/distributed/kv_transfer/kv_connector/transport.py"


def source(path, text):
    return DIFF + ":" + path, path + "\n" + text


FORWARD = (
    "@@ -14,3 +14,4 @@ def forward(\n"
    "         assert intermediate_tensors is not None\n"
    "+        copy_buffers(intermediate_tensors, self.shared_buffers)\n"
    "@@ -35,1 +36,5 @@ def forward(\n"
    "+        return IntermediateTensors(\n"
    '+            {"hidden_states": x,\n'
    "+             **{k: v[:n] for k, v in self.shared_buffers.items()}},\n"
    "+        )\n"
)
ALLOCATOR = (
    "@@ -12,2 +12,5 @@ def __init__(self):\n"
    "+    def make_empty_intermediate_tensors(self, dtype):\n"
    "+        return IntermediateTensors(\n"
    '+            {"hidden_states": torch.zeros(8, dtype=dtype)}\n'
    "+        )\n"
)
RECEIVER = (
    "@@ -12,2 +12,5 @@ def execute_model(\n"
    "+        self.pp_handler.check_received_tensors(\n"
    "+            intermediate_tensors.tensors, self.intermediate_tensors.tensors\n"
    "+        )\n"
)


def test_model_forward_handoff_receipt_has_exact_applied_source():
    sources = dict(
        [
            (
                BODY,
                "During pipeline parallelism, this fix sends an additional buffer with the intermediate tensors.",
            ),
            source(MODEL, FORWARD),
        ]
    )
    receipt = pipeline_intermediate_placement(sources)
    assert reader_placement_chapter(receipt, sources) == "decode"
    assert "copy_buffers(intermediate_tensors, self.shared_buffers)" in receipt["quote"]
    assert "self.shared_buffers.items()" in receipt["quote"]
    with pytest.raises(ValueError):
        reader_placement_chapter(receipt, {**sources, BODY: "Superseded body"})


def test_active_runner_receive_check_confirms_same_diff_model_buffer_change():
    text = (
        "The fix changes the intermediate buffer at pipeline boundaries "
        "and checks tensors each non-first PP stage receives."
    )
    sources = dict([(BODY, text), source(MODEL, ALLOCATOR), source(RUNNER, RECEIVER)])
    assert reader_placement_chapter(pipeline_intermediate_placement(sources), sources) == "decode"
    stale_id = RECORD + ":files:older:patch:" + RUNNER
    assert (
        pipeline_intermediate_placement(
            dict([(BODY, text), source(MODEL, ALLOCATOR), (stale_id, RUNNER + "\n" + RECEIVER)])
        )
        is None
    )


def test_pipeline_keyword_and_removed_payload_do_not_change_placement():
    text = "The model fails at startup with pipeline parallelism. It already receives intermediate tensors."
    for patch in (
        FORWARD.replace("def forward(", "def initialize("),
        FORWARD.replace("+             **{k: v[:n]", "-             **{k: v[:n]"),
        FORWARD.replace("+             **{k: v[:n]", "+             # **{k: v[:n]"),
        FORWARD.replace(
            "copy_buffers(intermediate_tensors, self.shared_buffers)",
            "copy_buffers(intermediate_tensors, self.other_buffers)",
        ),
    ):
        assert pipeline_intermediate_placement(dict([(BODY, text), source(MODEL, patch)])) is None
    assert (
        pipeline_intermediate_placement(
            dict(
                [
                    (BODY, "The draft model's pipeline stages now receive intermediate tensors."),
                    source(MODEL, FORWARD),
                ]
            )
        )
        is None
    )


def test_versioned_kv_connector_remains_outside_model_pipeline_placement():
    text = "A pipeline stage sends intermediate tensors; the connector also pulls KV for P/D."
    sources = dict(
        [(BODY, text), source(MODEL, FORWARD), source(CONNECTOR, "@@ -3 +3 @@\n+pull_kv()")]
    )
    assert pipeline_intermediate_placement(sources) is None
    sources[BODY] = "A pipeline stage sends intermediate tensors."
    assert pipeline_intermediate_placement(sources) is None
