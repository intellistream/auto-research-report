import json
from pathlib import Path

import pytest

from sage_vllm_daily.collectors.snapshot import read_snapshot

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture
def examples():
    return EXAMPLES


@pytest.fixture
def snapshot():
    return read_snapshot(EXAMPLES / "events.json")


@pytest.fixture
def annotation():
    return json.loads((EXAMPLES / "annotations.json").read_text(encoding="utf-8"))[
        "synthetic-kernel-1"
    ]
