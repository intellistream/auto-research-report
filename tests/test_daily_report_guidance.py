"""Exact-ID guidance tests with a mock model connection; no HTTP or live client."""

import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "formal_guidance", ROOT / "deploy/daily-report/assemble_current_guidance.py"
)
guidance = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guidance)


def test_guidance_binds_exact_task_and_preserves_client_options():
    calls = []
    original = SimpleNamespace(complete=lambda *a, **k: calls.append((a, k)), config="same")
    wrapped = guidance.GuidedClient(original, {"reader-placement:subject": "source-bound note"}, "")
    messages = [{"role": "system", "content": "original"}, {"role": "user", "content": "evidence"}]
    before = copy.deepcopy(messages)
    budget = SimpleNamespace(card_id="reader-placement:subject")
    wrapped.complete("review", messages, budget, require_json=True)
    assert messages == before
    assert "source-bound note" in calls[-1][0][1][0]["content"]
    assert calls[-1][1] == {"require_json": True}
    wrapped.complete("review", messages, SimpleNamespace(card_id="reader-placement:subject:extra"))
    assert calls[-1][0][1] is messages
    assert wrapped.config == "same"


def test_seed_requires_direct_string_mapping_and_excludes_one_off_adapter(tmp_path):
    release = tmp_path / "release"
    (release / "generator/src").mkdir(parents=True)
    (release / "entrypoint.py").write_text("# fixture", encoding="utf-8")
    seed = {
        "entrypoint": str(release / "entrypoint.py"),
        "generator_src": str(release / "generator/src"),
        "placement_guidance": {"exact-id": "original evidence"},
    }
    p = tmp_path / "seed.json"
    p.write_text(json.dumps(seed), encoding="utf-8")
    assert guidance.load_seed(p)[0] == seed
    seed["placement_guidance"] = {"placement_guidance": {"exact-id": "nested wrong"}}
    p.write_text(json.dumps(seed), encoding="utf-8")
    with pytest.raises(ValueError, match="exact task IDs"):
        guidance.load_seed(p)
    seed["placement_guidance"] = {}
    seed["source_evidence_63002"] = True
    p.write_text(json.dumps(seed), encoding="utf-8")
    with pytest.raises(ValueError, match="Unknown"):
        guidance.load_seed(p)


def test_checkpoint_seed_forbids_new_summary_text(tmp_path):
    (tmp_path / "generator/src").mkdir(parents=True)
    (tmp_path / "entrypoint.py").write_text("# fixture", encoding="utf-8")
    p = tmp_path / "seed.json"
    p.write_text(
        json.dumps(
            {
                "entrypoint": str(tmp_path / "entrypoint.py"),
                "generator_src": str(tmp_path / "generator/src"),
                "overview_checkpoint": {},
                "summary_context": "new prose",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot add"):
        guidance.load_seed(p)
