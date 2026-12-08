"""Deterministic closeout regressions; all model replies stay offline."""

import copy
import html
import json

import pytest
from test_reader_publication import FIELDS_VALUE, SOURCES

from sage_vllm_daily.agents.research import _numbers
from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader_delivery import (
    ReaderReviewProtocol,
    _unanchored_fact_numbers,
    bind_reader_citation_repair,
    bind_reader_evidence,
    review_passages,
)


@pytest.mark.parametrize(
    ("fact", "source"),
    [
        ("十次重复留出评估", "Evaluated over ten repeated holdouts"),
        ("三倍", "threefold"),
        *[
            (f"{n}倍", word + "fold")
            for n, word in enumerate("two three four five six seven eight nine ten".split(), 2)
        ],
    ],
)
def test_equivalent_counts_and_multipliers(fact, source):
    assert _unanchored_fact_numbers(fact, source) == set()
    assert _numbers("ten") == _numbers("十次") == _numbers("1E+1")


@pytest.mark.parametrize(
    ("fact", "source"),
    [
        ("三倍", "twofold"),
        ("十次", "nine"),
        ("三倍", "-threefold"),
        ("负三倍", "threefold"),
        ("3倍", "threefoldish"),
        ("3倍", "threefold-ish"),
        ("3倍", "twenty-threefold"),
        ("3倍", "not threefold"),
        ("3倍", "about threefold"),
        ("3倍", "up to threefold"),
        ("3倍", "twofold to threefold"),
        ("3倍", "threefold to fivefold"),
        ("十次", "minus ten"),
        ("十次", "negative ten"),
    ],
)
def test_unequal_counts_and_signed_or_ambiguous_multipliers_stay_rejected(fact, source):
    assert _unanchored_fact_numbers(fact, source)


@pytest.mark.parametrize(
    "phrase",
    [
        "not exactly threefold",
        "not strictly threefold",
        "not truly threefold",
        "not really threefold",
        "not quite threefold",
        "not necessarily threefold",
        "not even threefold",
        "hardly threefold",
        "barely threefold",
        "scarcely threefold",
        "nearly threefold",
        "almost threefold",
        "roughly threefold",
        "approximately threefold",
        "about threefold",
        "around threefold",
        "between two and threefold",
        "between 2 and threefold",
        "from two to threefold",
        "from 2 to threefold",
        "two to threefold",
        "2-threefold",
        "twofold to threefold",
        "between twofold and threefold",
        "up to threefold",
        "at most threefold",
        "at least threefold",
        "over threefold",
        "under threefold",
        "more than threefold",
        "less than threefold",
    ],
)
def test_bounded_multipliers_cannot_bind_an_exact_fact(phrase):
    sources = {"body": f"The speedup is {phrase}."}
    _, catalog = review_passages(sources)
    assert _numbers(sources["body"]) == set()
    with pytest.raises(ReaderReviewProtocol, match="reader_evidence_unanchored_number"):
        bind_reader_evidence(
            {
                "result": {"scope": "behavior", "fact": "性能提升三倍。", "citations": ["p1"]},
                "boundary": None,
            },
            sources,
            catalog=catalog,
        )


def test_parallel_exact_multipliers_bind_both_values():
    sources = {"body": "threefold and tenfold reductions in latency and memory"}
    _, catalog = review_passages(sources)
    assert _numbers(sources["body"]) == {"3", "1E+1"}
    evidence = bind_reader_evidence(
        {
            "result": {
                "scope": "behavior",
                "fact": "延迟降低三倍，内存降低十倍。",
                "citations": ["p1"],
            },
            "boundary": None,
        },
        sources,
        catalog=catalog,
    )
    assert evidence["key_facts"][0]["fact"] == "延迟降低三倍，内存降低十倍。"


def test_empty_citation_patch_is_explicit_unrepairable_and_never_verified():
    sources = {"paper": "Latency is 10 ms."}
    _, catalog = review_passages(sources)
    previous = {
        "result": {"scope": "serving", "fact": "Latency is 99 ms.", "citations": ["p1"]},
        "boundary": None,
    }
    before = copy.deepcopy(previous)
    with pytest.raises(ReaderReviewProtocol, match="^reader_evidence_unrepairable$"):
        bind_reader_citation_repair(
            {"repairs": [{"kind": "result", "citations": []}]},
            previous,
            sources,
            catalog=catalog,
        )
    assert previous == before
    with pytest.raises(ReaderReviewProtocol):
        bind_reader_evidence(previous, sources, catalog=catalog)


@pytest.mark.parametrize("retry_correct", [False, True])
def test_required_facts_retry_preserves_exact_list_and_bounded_difference(
    monkeypatch, retry_correct
):
    sources = dict(SOURCES)
    _, catalog = review_passages(sources)
    evidence = bind_reader_evidence(
        {
            "result": {"scope": "behavior", "fact": "接收端可以复用已有块。", "citations": ["p1"]},
            "boundary": None,
        },
        sources,
        catalog=catalog,
    )
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in FIELDS_VALUE},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": "接收端复用缓存块。",
                "citations": ["p1"],
                "display_quote": FIELDS_VALUE["effects_and_limits"],
            }
        ],
    }
    requests = []
    generator = ModelGenerator(None)

    def generate(prompt, payload, identity, **kwargs):
        requests.append((copy.deepcopy(payload), kwargs))
        candidate = copy.deepcopy(reply)
        if retry_correct and len(requests) == 2:
            candidate["key_facts"][0]["fact"] = evidence["key_facts"][0]["fact"]
        return json.dumps(candidate)

    monkeypatch.setattr(generator, "_generate", generate)
    final, receipt = generator.audit_reader_entry("paper", FIELDS_VALUE, sources, evidence=evidence)
    assert final == FIELDS_VALUE
    assert receipt["status"] == ("verified" if retry_correct else "unverified")
    assert len(requests) == 2
    failure = receipt["initial"]
    assert failure["reason"] == "reader_required_facts_mismatch"
    expected = [{"kind": "result", "fact": evidence["key_facts"][0]["fact"]}]
    returned = [{"kind": "result", "fact": reply["key_facts"][0]["fact"]}]
    assert failure["expected_required_facts"] == expected
    assert failure["returned_required_facts"] == returned
    assert len(failure["expected_required_facts"]) <= 6
    assert all(len(row["fact"]) <= 300 for row in failure["returned_required_facts"])
    assert requests[1][0]["required_key_facts"] == expected
    correction = requests[1][1]["correction"]
    assert "逐字" in correction and json.dumps(expected, ensure_ascii=False) in correction


@pytest.mark.parametrize("fact", ["LCSub>4", "LCSub<4", "LCSub>4 & LCSub<6"])
@pytest.mark.parametrize("change", ["entities_only", "added", "deleted", "threshold"])
def test_required_facts_accept_only_equivalent_html_entities(monkeypatch, fact, change):
    sources = {
        "body": f"Only missing cache blocks are sent and existing blocks are reused when {fact}. Another threshold is LCSub>5."
    }
    fields = {**FIELDS_VALUE, "effects_and_limits": f"满足{fact}时接收端可以直接复用已有缓存块。"}
    _, catalog = review_passages(sources)
    evidence = bind_reader_evidence(
        {"result": {"scope": "behavior", "fact": fact, "citations": ["p1"]}, "boundary": None},
        sources,
        catalog=catalog,
    )
    returned = html.escape(
        {
            "entities_only": fact,
            "added": fact + "，额外断言",
            "deleted": fact.replace("LCSub", "LCsu"),
            "threshold": fact.replace("4", "5"),
        }[change]
    )
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": returned,
                "citations": ["p1"],
                "display_quote": fields["effects_and_limits"],
            }
        ],
    }
    requests = []
    model = ModelGenerator(None)

    def generate(*args, **kwargs):
        requests.append(args)
        return json.dumps(reply)

    monkeypatch.setattr(model, "_generate", generate)
    final, receipt = model.audit_reader_entry("paper", fields, sources, evidence=evidence)
    assert final == fields
    assert receipt["status"] == ("verified" if change == "entities_only" else "unverified")
    if change != "entities_only":
        assert receipt["initial"]["reason"] == "reader_required_facts_mismatch"
    else:
        assert len(requests) == 1
        assert receipt["key_facts"][0]["fact"] == fact
