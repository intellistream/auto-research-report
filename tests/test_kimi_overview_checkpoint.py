"""Self-contained mocked native packets; no historical run files, model, or network.

The fixture exercises provenance mechanics, not scientific approval by a model.
"""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "formal_overview", ROOT / "deploy/daily-report/reuse_kimi_overview.py"
)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return helper.file_sha256(path)


def candidate():
    return {
        "first": {
            "lead": "original theme",
            "source_ids": ["s1", "s2"],
            "lead_parts": [{"source_id": "s1", "text": "original theme"}],
            "examples": [
                {"source_id": "s1", "text": "original one"},
                {"source_id": "s2", "text": "original two"},
            ],
        },
        "second": {
            "lead": "second theme",
            "source_ids": ["s3"],
            "examples": [{"source_id": "s3", "text": "original three"}],
        },
    }


def subset():
    raw = candidate()
    keep = copy.deepcopy(raw)
    keep["first"]["examples"] = keep["first"]["examples"][1:]
    return raw, keep, helper._paragraphs(keep)


def test_subset_copies_every_other_raw_field_and_records_both_hashes():
    raw, keep, paragraphs = subset()
    before = copy.deepcopy(raw)
    derived, proof = helper._reviewed_example_subset(raw, paragraphs)
    assert raw == before and derived == keep
    assert derived["first"]["lead_parts"] == raw["first"]["lead_parts"]
    assert derived["first"]["source_ids"] == raw["first"]["source_ids"]
    assert proof["raw_candidate_sha256"] == helper._hash(raw)
    assert proof["derived_candidate_sha256"] == helper._hash(derived)
    assert proof["paragraphs"][0]["retained_raw_indices"] == [1]
    assert proof["paragraphs"][0]["removed_examples"][0]["example"] == raw["first"]["examples"][0]


@pytest.mark.parametrize("remove_example", [False, True])
def test_bound_native_reference_subset_preserves_raw_prose_and_records_derivation(remove_example):
    raw = candidate()
    raw["first"]["source_ids"].extend(["s4", "s5"])
    kept = copy.deepcopy(raw)
    kept["first"]["source_ids"] = ["s1", "s2"]
    if remove_example:
        kept["first"]["examples"] = kept["first"]["examples"][1:]
    before = copy.deepcopy(raw)
    paragraphs = helper._paragraphs(kept)
    derived, proof = helper._reviewed_example_subset(raw, paragraphs)
    assert raw == before and derived == kept
    assert derived["first"]["lead"] == raw["first"]["lead"]
    assert derived["first"]["lead_parts"] == raw["first"]["lead_parts"]
    assert helper._paragraphs(derived) == paragraphs
    assert proof["raw_candidate_sha256"] == helper._hash(raw)
    assert proof["derived_candidate_sha256"] == helper._hash(kept)
    assert proof["operation"] == "bound-native-example-and-reference-deletion-only"
    assert proof["paragraphs"][0]["source_ids"] == {
        "raw": ["s1", "s2", "s4", "s5"],
        "retained": ["s1", "s2"],
        "retained_raw_indices": [0, 1],
        "removed": [
            {"raw_index": 2, "source_id": "s4"},
            {"raw_index": 3, "source_id": "s5"},
        ],
    }


@pytest.mark.parametrize("attack", ["new", "order", "duplicate", "empty", "example", "lead_part"])
def test_reference_subset_cannot_change_order_add_sources_or_drop_retained_prose_evidence(attack):
    raw = candidate()
    raw["first"]["source_ids"].append("s4")
    paragraphs = helper._paragraphs(raw)
    if attack == "new":
        paragraphs[0]["source_ids"].append("s9")
    elif attack == "order":
        paragraphs[0]["source_ids"] = ["s2", "s1", "s4"]
    elif attack == "duplicate":
        paragraphs[0]["source_ids"] = ["s1", "s1", "s2"]
    elif attack == "empty":
        paragraphs[0]["source_ids"] = []
    elif attack == "example":
        paragraphs[0]["source_ids"] = ["s1", "s4"]
    elif attack == "lead_part":
        paragraphs[0]["examples"] = paragraphs[0]["examples"][1:]
        paragraphs[0]["source_ids"] = ["s2", "s4"]
        paragraphs[0]["text"] = helper._paragraphs(
            raw | {"first": raw["first"] | {"examples": raw["first"]["examples"][1:]}}
        )[0]["text"]
    with pytest.raises(helper.OverviewCheckpointRejected):
        helper._reviewed_example_subset(raw, paragraphs)


@pytest.mark.parametrize(
    "attack", ["lead", "prose", "reference", "new", "order", "paragraph", "empty", "theme_ref"]
)
def test_only_exact_ordered_examples_may_be_removed(attack):
    raw, _, paragraphs = subset()
    if attack == "lead":
        paragraphs[0]["text"] = "rewritten theme。original two。"
    elif attack == "prose":
        paragraphs[0]["text"] += "new prose"
    elif attack == "reference":
        paragraphs[0]["examples"][0]["source_id"] = "s1"
    elif attack == "new":
        paragraphs[0]["examples"].append({"source_id": "s2", "text": "new example"})
    elif attack == "order":
        changed = copy.deepcopy(raw)
        changed["first"]["examples"].reverse()
        paragraphs = helper._paragraphs(changed)
    elif attack == "paragraph":
        paragraphs = paragraphs[1:]
    elif attack == "empty":
        paragraphs[0]["examples"] = []
    elif attack == "theme_ref":
        paragraphs[0]["source_ids"] = ["s2"]
    with pytest.raises(helper.OverviewCheckpointRejected):
        helper._reviewed_example_subset(raw, paragraphs)


@pytest.fixture
def packet(tmp_path):
    old, current = tmp_path / "old", tmp_path / "current"
    old.mkdir()
    current.mkdir()
    raw, _, paragraphs = subset()
    delivery, entries = {}, []
    cards = []
    for i in range(1, 4):
        cid = f"subject:{i}"
        fields = {
            "title_zh": f"title {i}",
            "problem": f"problem {i}",
            "optimization": f"method {i}",
            "effects_and_limits": f"result {i}",
        }
        delivery[cid] = {
            "final": fields,
            "receipt": {
                "status": "verified",
                "source_sha256": hashlib.sha256(cid.encode()).hexdigest(),
                "fields": {"optimization": {"citations": [{"quote": f"source method {i}"}]}},
            },
        }
        cards.append({"card": {"card_id": cid, "content": fields}})
        entries.append(
            {
                "title": fields["title_zh"],
                "problem": fields["problem"],
                "optimization": fields["optimization"],
                "method_excerpts": [f"source method {i}"],
            }
        )
    request = "a" * 64
    report = {
        "day": "2000-01-01",
        "synthetic": False,
        "chapters": [{"groups": [{"entries": cards}]}],
        "summary": "\n\n".join(p["text"] for p in paragraphs),
    }
    review = {"paragraphs": paragraphs, "sources": {f"s{i}": f"subject:{i}" for i in range(1, 4)}}
    routing = {
        "requests": [
            {
                "request_hash": request,
                "model": helper.MODEL,
                "prompt": "summary_day",
                "identity": helper.IDENTITY,
                "status": "ok",
                "reason": "global_summary",
                "cache_hit": False,
            }
        ]
    }
    for name, value in [
        ("report.json", report),
        ("reader-delivery.json", delivery),
        ("reader-overview-review.json", review),
        ("model-routing.json", routing),
    ]:
        write(old / name, value)
    manifest = {
        "artifacts": {
            name: helper.file_sha256(old / name)
            for name in (
                "report.json",
                "reader-delivery.json",
                "reader-overview-review.json",
                "model-routing.json",
            )
        },
        "checks": {
            "reader_overview_sources": "passed",
            "reader_overview_theme_sentences": "passed",
        },
    }
    write(old / "manifest.json", manifest)
    response = {
        "version": 1,
        "policy": helper.POLICY,
        "model": helper.MODEL,
        "request_hash": request,
        "content": json.dumps(raw),
        "trace_index": 0,
    }
    response_file, state_file = tmp_path / "response.json", tmp_path / "state.json"
    write(response_file, response)
    state = {
        "version": 1,
        "policy": helper.POLICY,
        "model": helper.MODEL,
        "deep_calls": 6,
        "summary_calls": 2,
        "completed_requests": [
            request,
            *(hashlib.sha256(str(i).encode()).hexdigest() for i in range(5)),
        ],
        "failures": [],
        "pending": None,
        "drafted": [],
        "repaired": [],
        "failed_subjects": [],
        "failure_types": {},
        "summary_failed": False,
    }
    write(state_file, state)
    write(current / "reader-delivery.json", delivery)
    config = {
        "report_dir": str(old),
        "current_report_dir": str(current),
        "day": report["day"],
        "response_file": str(response_file),
        "state_file": str(state_file),
        "manifest_sha256": helper.file_sha256(old / "manifest.json"),
        "response_sha256": helper.file_sha256(response_file),
        "state_sha256": helper.file_sha256(state_file),
    }
    return SimpleNamespace(
        config=config,
        old=old,
        current=current,
        state=state,
        state_file=state_file,
        delivery=delivery,
        entries=entries,
        response=response,
    )


@pytest.mark.parametrize("total", [6, 7, 12])
def test_mock_packet_accepts_six_or_twelve_without_increasing_summary(packet, total):
    packet.state["deep_calls"] = total
    packet.state["completed_requests"] = [
        packet.response["request_hash"],
        *(hashlib.sha256(str(i).encode()).hexdigest() for i in range(total - 1)),
    ]
    packet.config["state_sha256"] = write(packet.state_file, packet.state)
    ck = helper.KimiOverviewCheckpoint(packet.config)
    ck.prepare(list(reversed(packet.entries)))
    assert ck.prior_budget == {"deep_calls": total, "summary_calls": 2}
    assert ck.aliases == {"s1": "s3", "s2": "s2", "s3": "s1"}
    assert "\n\n".join(p["text"] for p in helper._paragraphs(ck.candidate)) == ck.report["summary"]


@pytest.mark.parametrize(
    "field,value",
    [("deep_calls", 13), ("deep_calls", True), ("summary_calls", 3), ("summary_calls", True)],
)
def test_illegal_or_refunded_budget_shape_rejected(packet, field, value):
    packet.state[field] = value
    packet.config["state_sha256"] = write(packet.state_file, packet.state)
    with pytest.raises(helper.OverviewCheckpointRejected):
        helper.KimiOverviewCheckpoint(packet.config)


@pytest.mark.parametrize("key", ["response_sha256", "state_sha256", "manifest_sha256"])
def test_packet_checksum_cannot_be_forged(packet, key):
    packet.config[key] = "0" * 64
    with pytest.raises(helper.OverviewCheckpointRejected, match="checksum"):
        helper.KimiOverviewCheckpoint(packet.config)


def test_selected_source_change_requires_a_new_source_review(packet):
    ck = helper.KimiOverviewCheckpoint(packet.config)
    changed = copy.deepcopy(packet.delivery)
    changed["subject:2"]["receipt"]["source_sha256"] = "0" * 64
    write(packet.current / "reader-delivery.json", changed)
    with pytest.raises(helper.OverviewCheckpointRejected, match="evidence changed"):
        ck.prepare(packet.entries)


def test_unselected_new_entries_do_not_waive_selected_source_binding(packet):
    ck = helper.KimiOverviewCheckpoint(packet.config)
    extra = [
        {"title": f"new paper {i}", "problem": "new problem", "optimization": "new method"}
        for i in range(2)
    ]
    ck.prepare([extra[0], *packet.entries, extra[1]])
    assert ck.aliases == {"s1": "s2", "s2": "s3", "s3": "s4"}
    # A new entry with an identical qualitative triple makes the match ambiguous.
    with pytest.raises(helper.OverviewCheckpointRejected, match="ambiguous"):
        ck.prepare([*packet.entries, copy.deepcopy(packet.entries[0])])


def test_active_budget_cannot_precede_the_bound_prior_checkpoint(packet):
    packet.state["deep_calls"] = 12
    packet.config["state_sha256"] = write(packet.state_file, packet.state)
    ck = helper.KimiOverviewCheckpoint(packet.config)
    ck.prepare(packet.entries)
    generator = SimpleNamespace(_deep_calls=6, _summary_calls=2)
    with pytest.raises(helper.OverviewCheckpointRejected, match="budget precedes"):
        ck.review(generator, lambda _: pytest.fail("must reject before review"))
    assert not (packet.current / helper.RECEIPT_NAME).exists()


@pytest.mark.parametrize(
    "attack", [None, "cache", "kimi", "budget", "summary", "examples", "no_flash"]
)
def test_reuse_always_requires_a_fresh_flash_and_unchanged_actual_budget(packet, attack):
    ck = helper.KimiOverviewCheckpoint(packet.config)
    ck.prepare(packet.entries)
    generator = SimpleNamespace(
        _deep_calls=12,
        _summary_calls=2,
        routes=[],
        client=SimpleNamespace(config=SimpleNamespace(model="mock-flash")),
        reader_summary_review=None,
    )

    def mocked_native_review(payload):
        rows = helper._paragraphs(json.loads(payload))
        if attack == "examples":
            rows[0]["examples"][0]["text"] += "tampered"
        generator.reader_summary_review = rows
        if attack != "no_flash":
            generator.routes.append(
                {
                    "prompt": "summary_bound_review",
                    "identity": helper.IDENTITY + ":facts",
                    "model": helper.MODEL if attack == "kimi" else "mock-flash",
                    "status": "ok",
                    "cache_hit": attack == "cache",
                }
            )
        if attack == "budget":
            generator._deep_calls += 1
        return ck.report["summary"] + ("tampered" if attack == "summary" else "")

    if attack is None:
        assert ck.review(generator, mocked_native_review) == ck.report["summary"]
    else:
        with pytest.raises(helper.OverviewCheckpointRejected):
            ck.review(generator, mocked_native_review)
    receipt = json.loads((packet.current / helper.RECEIPT_NAME).read_text())
    assert receipt["response_sha256"] == packet.config["response_sha256"]
    assert receipt["prior_budget"] == {"deep_calls": 6, "summary_calls": 2}
    assert receipt["writer_candidate_derivation"] == ck.derivation
    assert receipt["status"] == ("rejected" if attack else "native_source_review_passed")
