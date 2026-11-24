"""Corrupt screening checkpoints preserve evidence and allow bounded recovery."""

import json

import pytest
from test_screen_wiring import FakeHarness, FakeLLM, answer, row_for

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.search import planning


@pytest.fixture
def screening(tmp_path, monkeypatch):
    class CountingHarness(FakeHarness):
        calls = 0
        fail = False

        def run_structured(self, *args, **kwargs):
            CountingHarness.calls += 1
            if CountingHarness.fail:
                raise planning.HarnessError("offline recovery failure")
            return super().run_structured(*args, **kwargs)

    monkeypatch.setattr(planning, "LLMClient", FakeLLM)
    monkeypatch.setattr(planning, "AgentHarness", CountingHarness)
    screen = planning.ModelScreen(ModelConfig("https://offline.invalid/v1", "fixture"), tmp_path)
    rows = [row_for()]
    expected = screen(rows)
    (path,) = tmp_path.glob("screen-*.json")
    return screen, rows, expected, path, CountingHarness


@pytest.mark.parametrize(
    "corruption",
    ["invalid_utf8", "invalid_json", "array", "missing_verdicts", "coverage", "metadata"],
)
def test_corrupt_checkpoint_is_preserved_recovered_and_reused(screening, corruption):
    screen, rows, expected, path, harness = screening
    saved = json.loads(path.read_bytes())
    if corruption == "invalid_utf8":
        original = b"\xff\xfe\xff"
    elif corruption == "invalid_json":
        original = b'{"verdicts":'
    elif corruption == "array":
        original = b"[]"
    else:
        if corruption == "missing_verdicts":
            saved.pop("verdicts")
        elif corruption == "coverage":
            saved["verdicts"] = []
        else:
            saved["inference"]["model"] = "a-different-model"
        original = json.dumps(saved).encode()
    path.write_bytes(original)

    assert screen(rows) == expected
    assert screen(rows) == expected
    assert harness.calls == 2, "one seed call, one recovery call, then a cache hit"
    (quarantine,) = path.parent.glob("screen-*.invalid-*.json")
    assert quarantine.read_bytes() == original
    assert path.exists() and path.read_bytes() != original
    assert list(path.parent.glob("screen-*.failed.json"))


def test_failed_recovery_can_retry_and_eventually_reuse_success(screening):
    screen, rows, expected, path, harness = screening
    saved = json.loads(path.read_bytes())
    saved["verdicts"][0]["verdict"] = "irrelevant"
    saved["verdicts"][0]["citations"] = [{"segment": "s999", "quote": "not in the PR"}]
    original = json.dumps(saved).encode()
    path.write_bytes(original)
    harness.fail = True

    for _ in range(2):
        (result,) = screen(rows)
        assert (result["verdict"], result["outcome"]) == ("uncertain", "failed")
        assert not path.exists(), "a failed fresh attempt must not restore a success cache"
    assert harness.calls == 3
    (quarantine,) = path.parent.glob("screen-*.invalid-*.json")
    assert quarantine.read_bytes() == original

    harness.fail = False
    assert screen(rows) == expected
    assert screen(rows) == expected
    assert harness.calls == 4


@pytest.mark.parametrize("segmented", [True, False])
def test_empty_input_cannot_support_a_verified_exclusion(segmented):
    row = row_for(body="")
    if not segmented:
        row.pop("segments")
        row["body"] = ""
    (result,) = planning.validate_screen([row], [answer(verdict="irrelevant")])
    assert result["verdict"] == "uncertain"
    assert result["gap"]


@pytest.mark.parametrize("verdict", ["relevant", "uncertain"])
def test_invalid_citations_fail_even_when_the_candidate_is_retained(verdict):
    (result,) = planning.validate_screen(
        [row_for()],
        [
            answer(
                verdict=verdict,
                object="scheduler",
                action="remove synchronization",
                citations=[{"segment": "s999", "quote": "not in the PR"}],
            )
        ],
    )
    assert (result["verdict"], result["outcome"]) == ("uncertain", "failed")
    assert result["gap"].startswith("citation_invalid:")
