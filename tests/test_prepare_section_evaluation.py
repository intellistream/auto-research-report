"""Guard label identity, exact source text and evaluation-input separation."""

import importlib.util
import json
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location(
    "section_preparer", ROOT / "scripts/prepare_section_evaluation.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_word_identity_comes_from_hyperlink_not_display_text(tmp_path):
    path = tmp_path / "source.docx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "word/document.xml",
            f'''<w:document xmlns:w="{module.NS["w"]}"
          xmlns:r="{module.REL}"><w:body>
          <w:p><w:r><w:t>七 Decode 常规生成</w:t></w:r></w:p>
          <w:p><w:r><w:t>V1 Editorial secret</w:t></w:r></w:p>
          <w:p><w:hyperlink r:id="pr"><w:r><w:t>#999</w:t></w:r></w:hyperlink></w:p>
          </w:body></w:document>''',
        )
        archive.writestr(
            "word/_rels/document.xml.rels",
            """<Relationships>
          <Relationship Id="pr" Target="https://github.com/vllm-project/vllm/pull/12"/>
          </Relationships>""",
        )
    labels, papers = module.word_labels(path, "2026-11-02")
    assert set(labels) == {("vllm", 12)}
    assert labels[("vllm", 12)]["expected_section"] == "decode"
    assert papers == []


def test_heldout_selection_is_disjoint_deterministic_and_stratified():
    labels = {
        ("vllm", 1): {"expected_section": "decode"},
        ("vllm", 2): {"expected_section": "decode"},
        ("vllm", 3): {"expected_section": "prefill"},
        ("vllm", 4): {"expected_section": "startup_model_prep"},
    }
    expected = [("vllm", 3), ("vllm", 4)]
    assert module.select_heldout(labels, {("vllm", 1)}, 2) == expected
    assert module.select_heldout(dict(reversed(list(labels.items()))), {("vllm", 1)}, 2) == expected


@pytest.fixture
def real_workspace():
    workspace = ROOT.parent
    if not (workspace / "性能优化日报_20261102.docx").exists():
        pytest.skip("Local archived user reports are not distributed in the repository")
    return workspace


def test_real_source_fidelity_and_no_editorial_input(real_workspace, tmp_path):
    manifest = module.prepare(real_workspace, tmp_path / "prepared")
    output = tmp_path / "prepared"
    labels = json.loads((output / "evaluator_labels.json").read_text(encoding="utf8"))["cases"]
    assert len([r for r in labels if r["day"] == "2026-11-02"]) == 34
    assert len({r["entry"] for r in labels if r["day"] == "2026-11-02"}) == 33
    manual = json.loads(
        (ROOT / "examples/eval/report-sections-20261102.json").read_text(encoding="utf8")
    )
    expected = {r["entry"]: r["expected_section"] for r in manual["cases"]}
    for label in labels:
        if label["day"] == "2026-11-02":
            assert label["expected_section"] == expected[label["entry"]]
    identities = {}
    for day in module.DAYS:
        text = (output / f"inputs/{day}.json").read_text(encoding="utf8")
        prepared = module.PreparedInput.model_validate_json(text)
        source = module.indexed(
            json.loads(
                (
                    real_workspace / "research" / day / f"selected-asof-{day.replace('-', '')}.json"
                ).read_text(encoding="utf8")
            )
        )
        identities[day] = {(e.repository, e.pr_number) for e in prepared.events}
        assert "expected_section" not in text
        assert "source_paragraph" not in text
        for label in labels:
            assert label["entry"] not in text
        for event in prepared.events:
            row = source[(event.repository.split("/")[1], event.pr_number)]
            assert event.body == row["body"]
            evidence = [a for a in prepared.evidence if a.event_id == event.event_id]
            assert len(evidence) == 1
            assert evidence[0].item.text == event.body
            assert evidence[0].sha256 == module.digest(event.body.encode("utf8"))
    assert not identities[module.DAYS[0]] & identities[module.DAYS[1]]
    for relative, expected in manifest["files"].items():
        assert module.digest((output / relative).read_bytes()) == expected


def test_source_failure_is_retained(real_workspace, tmp_path, monkeypatch):
    original = module.adapt_case

    def fail_one(day, selected, *args):
        if day == "2026-11-02" and selected["number"] == 56492:
            raise ValueError("intentional source fidelity failure")
        return original(day, selected, *args)

    monkeypatch.setattr(module, "adapt_case", fail_one)
    manifest = module.prepare(real_workspace, tmp_path / "prepared")
    assert len(manifest["cases"]) == 43
    failures = [c for c in manifest["cases"] if c["status"] == "source_failure"]
    assert len(failures) == 1
    assert failures[0]["prepared"] is None
    assert failures[0]["pr_number"] == 56492


def test_archive_adapter_rejects_changed_body(real_workspace):
    directory = real_workspace / "research/2026-11-02"
    selected, candidates, history = [
        module.indexed(json.loads((directory / name).read_text(encoding="utf8")))
        for name in ("selected-asof-20261102.json", "candidates.json", "history-raw.json")
    ]
    key = ("vllm", 56492)
    changed = dict(selected[key], body=selected[key]["body"] + " invented")
    with pytest.raises(ValueError, match="verbatim"):
        module.adapt_case(
            "2026-11-02",
            changed,
            candidates[key],
            history[key],
            module.datetime.now(module.timezone.utc),
        )
