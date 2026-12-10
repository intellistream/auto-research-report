"""Audit3 structural prose controls and topic-only PDF title-line policy."""

import io
import json
import time
from copy import deepcopy
from html import escape
from pathlib import Path

import httpx
import pytest
import test_topic_engine_p28_fix6 as fix6

from sage_vllm_daily.lookup import arxiv
from sage_vllm_daily.topics import paper_fulltext
from sage_vllm_daily.topics import research_synthesis as synthesis

PREVIOUS = "延迟下降 20%。"
GOLD = json.loads(
    (Path(__file__).parent / "fixtures/topic_engine_p28_fix4_cases.json").read_text(
        encoding="utf-8"
    )
)
OPEN_VERBS = (
    "stabilizes converges diverges fluctuates saturates degrades persists plateaus "
    "oscillates vanishes dominates shrinks grows prevails rebalances recovers"
).split()
ENGLISH_SCOPES = [
    "Under the tested workload",
    "In the measured configuration",
    "For the evaluated requests",
    "During the experiment",
]
CHINESE_COMPLETE = [
    "基于上述设置优化部署。",
    "针对长上下文重构缓存。",
    "围绕多节点场景改进调度。",
    "结合上述策略简化部署。",
    "基于上述设置加速推理。",
    "针对多节点场景实现隔离。",
    "结合上述机制支持扩展。",
    "基于上述设置完成调度。",
    "针对长上下文扩展缓存。",
    "围绕多节点场景调整配置。",
    "结合上述策略压缩显存。",
    "针对不同负载隔离任务。",
    "基于上述策略调度请求。",
    "结合上述策略复用缓存。",
    "基于上述设置减少同步。",
    "针对长上下文降低开销。",
    "围绕多节点场景提升吞吐。",
    "结合上述策略缓解拥塞。",
    # Unlisted predicates also survive; preservation cannot depend on a
    # finite collection of action words or on the sentence's last noun.
    "基于上述设置编排部署。",
    "针对长上下文校准配置。",
    "围绕多节点场景裁剪策略。",
    "结合上述策略重排部署。",
    "基于上述设置优化系统的部署流程。",
]


def retain(text):
    warning = {
        "path": "abstract",
        "claim": "另一条已撤回结果",
        "context": "另一条已撤回结果",
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    return synthesis._retain_draft({"abstract": PREVIOUS + text}, [warning])


@pytest.mark.parametrize("scope", ENGLISH_SCOPES)
@pytest.mark.parametrize("verb", OPEN_VERBS)
def test_open_english_predicates_survive_both_grammar_and_retention(scope, verb):
    sentence = f"{scope}, latency {verb}."
    assert not synthesis._orphaned_sentence(sentence, previous=PREVIOUS)
    assert retain(sentence)["abstract"] == PREVIOUS + sentence + "待人工复核。"


@pytest.mark.parametrize("punctuation", [".", "!", "?"])
@pytest.mark.parametrize(
    "tail",
    ["the system self-calibrates", "latency auto-normalizes", "the deployment reconfigures itself"],
)
def test_comma_separated_independent_conclusions_do_not_need_a_verb_dictionary(tail, punctuation):
    sentence = "Regarding the measured configuration, " + tail + punctuation
    assert not synthesis._orphaned_sentence(sentence, previous=PREVIOUS)
    assert PREVIOUS + sentence in retain(sentence)["abstract"]


@pytest.mark.parametrize("verb", OPEN_VERBS)
def test_no_comma_is_not_itself_evidence_of_a_fragment(verb):
    sentence = f"Under the tested workload latency {verb}."
    assert not synthesis._orphaned_sentence(sentence, previous=PREVIOUS)
    assert PREVIOUS + sentence in retain(sentence)["abstract"]


@pytest.mark.parametrize("sentence", CHINESE_COMPLETE)
def test_chinese_scope_then_action_object_conclusions_survive(sentence):
    assert synthesis._clause_state(sentence, previous=PREVIOUS) == "ambiguous"
    assert not synthesis._orphaned_sentence(sentence, previous=PREVIOUS)
    body = retain(sentence)
    assert body["abstract"] == PREVIOUS + sentence + "待人工复核。"
    assert any(
        row.get("claim") == sentence
        and row.get("diagnosticCode") == "ambiguous_clause_needs_review"
        for row in body["needsReview"]
    )


@pytest.mark.parametrize(
    "sentence",
    GOLD["fragments"],
)
def test_all_audit1_and_audit2_controls_follow_the_current_three_state_contract(sentence):
    ambiguous = sentence in fix6.AMBIGUOUS
    assert synthesis._clause_state(sentence, previous=PREVIOUS) == (
        "ambiguous" if ambiguous else "fragment"
    )
    assert synthesis._orphaned_sentence(sentence, previous=PREVIOUS) is not ambiguous
    body = retain(sentence)
    assert body["abstract"] == PREVIOUS + (sentence if ambiguous else "") + "待人工复核。"
    assert any(
        row.get("claim") == sentence
        and row.get("diagnosticCode")
        == ("ambiguous_clause_needs_review" if ambiguous else "dangling_clause_isolated")
        for row in body["needsReview"]
    )


@pytest.mark.parametrize("sentence", GOLD["complete"])
def test_all_previous_complete_sentence_controls_still_survive(sentence):
    assert not synthesis._orphaned_sentence(sentence, previous=PREVIOUS)
    assert PREVIOUS + sentence in retain(sentence)["abstract"]


TITLE = "Efficient LLM Inference"
STAMP = "arXiv: 2612.00001v1"
CONTINUATIONS = (
    "for with via in on under of and or to from by at using towards toward beyond without"
).split()
PDF_CASES = [
    (TITLE, [TITLE, "Alice Smith", "Abstract: text"], True),
    (TITLE, [TITLE, "Alice Smith, Bob Chen", "University of X", "Abstract: text"], True),
    (TITLE, [TITLE, "Alice Smith1, Bob Chen2", "Abstract: text"], True),
    (TITLE, [TITLE, "Stanford University", "Abstract: text"], True),
    (TITLE, [TITLE, "alice@example.com", "Abstract: text"], True),
    (TITLE, [TITLE, "10 December 2026", "Abstract: text"], True),
    (TITLE, [TITLE, "In Lee, By Chen", "Abstract: text"], True),
    (TITLE, ["Preprint. Under review.", STAMP, TITLE, "Alice Smith", "Abstract: text"], True),
    (
        "Efficient LLM Inference: A Study",
        ["Efficient LLM", "Inference: A Study", "Alice Smith", "Abstract: text"],
        True,
    ),
    (
        "Efficient LLM Inference: A Study",
        ["Efficient LLM", "Inference: A Study", "Abstract: text"],
        True,
    ),
    (
        "Efficient LLM Inference: A Study",
        ["Efficient", "LLM", "Inference:", "A Study", "Alice Smith", "Abstract: text"],
        True,
    ),
    (TITLE, [TITLE, "Abstract", "original body"], True),
    (TITLE, [TITLE + " for Training", "Abstract: text"], False),
    (TITLE, [TITLE, "for Training", "Abstract: text"], False),
    (TITLE, [TITLE, ": A Training Study", "Abstract: text"], False),
    (TITLE, [TITLE, "— A Training Study", "Abstract: text"], False),
    (TITLE, [TITLE, "- A Training Study", "Abstract: text"], False),
    (TITLE, [TITLE, "– A Training Study", "Abstract: text"], False),
    (TITLE, [TITLE + ":", "Cache-Aware Serving", "Abstract: text"], False),
    (TITLE, [TITLE + " —", "Cache-Aware Serving", "Abstract: text"], False),
    (TITLE, ["A Different Study", TITLE, "Alice Smith", "Abstract: text"], False),
    (
        "Efficient LLM Inference: A Study",
        ["Efficient", "LLM", "Inference:", "A", "Study", "Abstract: text"],
        False,
    ),
]


def parse(body=b"PDF", *, title=TITLE, topic=True, **kwargs):
    options = {"title_normalizer": paper_fulltext.normalize_paper_title} if topic else {}
    return arxiv.parse_fixed_version_source(
        body,
        arxiv_id="2612.00001",
        version="v1",
        title=title,
        format="pdf",
        deadline=time.monotonic() + 20,
        **options,
        **kwargs,
    )


@pytest.mark.parametrize("expected,lines,accepted", PDF_CASES)
def test_topic_pdf_separates_authors_and_bounds_the_whole_title(
    expected, lines, accepted, monkeypatch
):
    first = STAMP + "\n" + "\n".join(lines)
    monkeypatch.setattr(
        arxiv,
        "bounded_pdf_pages",
        lambda *a, **k: (first, {"page=1": first}, {"metadata_title": ""}),
    )
    if accepted:
        items, _ = parse(title=expected)
        assert items and items[0].text == first
    else:
        with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
            parse(title=expected)


@pytest.mark.parametrize("continuation", CONTINUATIONS)
def test_topic_pdf_rejects_all_explicit_lowercase_title_continuations(continuation, monkeypatch):
    first = STAMP + "\n" + TITLE + "\n" + continuation + " Training\nAbstract: text"
    monkeypatch.setattr(arxiv, "bounded_pdf_pages", lambda *a, **k: (first, {"page=1": first}, {}))
    with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
        parse()


def pdf(lines):
    canvas = pytest.importorskip("reportlab.pdfgen.canvas")
    output = io.BytesIO()
    document = canvas.Canvas(output, invariant=1)
    document.setTitle("")
    for index, line in enumerate([*lines, STAMP]):
        document.drawString(50, 770 - index * 18, line)
    document.save()
    return output.getvalue()


@pytest.mark.parametrize(
    "expected,lines,accepted", [PDF_CASES[i] for i in (0, 1, 8, 9, 12, 13, 14)]
)
def test_real_pdf_bytes_keep_title_lines_only_for_the_topic_policy(expected, lines, accepted):
    body = pdf(lines)
    if accepted:
        items, proof = parse(body, title=expected)
        assert items
        assert proof["first_page_lines"][: len(lines)] == lines
    else:
        with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
            parse(body, title=expected)
    first, pages, proof = arxiv.bounded_pdf_pages(body, deadline=time.monotonic() + 20)
    assert "first_page_lines" not in proof
    assert pages == {"page=1": first}
    assert "\n" not in first  # The shared default's original flattened receipt.


# Frozen 892e176b outcomes. Omit the new keyword so this very same matrix
# can also execute against a git-archived, unmodified 892e176b source tree.
LEGACY_PDF = [
    (TITLE, STAMP + "\n" + TITLE + "\nAlice Smith\nAbstract: text", "", True),
    (TITLE, STAMP + " " + TITLE + " for Training", "", True),
    (TITLE, STAMP + " A Different Study. References: " + TITLE, "", True),
    (TITLE, STAMP + " " + TITLE, TITLE, True),
    (TITLE, STAMP + " " + TITLE, "Different metadata", False),
    (TITLE, STAMP + " Different study", TITLE, False),
    (TITLE, STAMP + " " + TITLE.lower(), "", False),
    (TITLE.lower(), STAMP + " " + TITLE, "", False),
    ("Model 1.2", STAMP + " Model 1-2", "", False),
    ("Model 1.2", STAMP + " Model 1.2", "", True),
    ("", STAMP + " Anything", "", True),
    ("   ", STAMP + " Anything", "", True),
    (TITLE, TITLE + " Alice Smith", TITLE, False),
    (TITLE, "arXiv:2612.00001v2 " + TITLE, "", False),
]


@pytest.mark.parametrize("expected,first,metadata,accepted", LEGACY_PDF)
def test_legacy_pdf_default_matches_frozen_892_outcome(
    expected, first, metadata, accepted, monkeypatch
):
    monkeypatch.setattr(
        arxiv,
        "bounded_pdf_pages",
        lambda *a, **k: (first, {"page=1": first}, {"metadata_title": metadata}),
    )
    if accepted:
        assert parse(title=expected, topic=False)[0]
    else:
        with pytest.raises(arxiv.ArxivSourceIntegrityError):
            parse(title=expected, topic=False)


@pytest.mark.parametrize(
    "expected,heading,accepted",
    [
        (TITLE, TITLE, True),
        (TITLE, TITLE.lower(), False),
        ("Model 1.2", "Model 1-2", False),
        ("Title: A Study", "Title : A Study", True),
        ("", "", True),
        ("!!!", "???", False),
    ],
)
def test_legacy_html_default_matches_frozen_892_outcome(expected, heading, accepted):
    body = f"<h1>{escape(heading)}</h1>{STAMP}<section><h2>Method</h2>Original evidence.</section>".encode()
    arguments = dict(
        arxiv_id="2612.00001",
        version="v1",
        title=expected,
        format="html",
        deadline=time.monotonic() + 20,
    )
    if accepted:
        assert arxiv.parse_fixed_version_source(body, **arguments)[0]
    else:
        with pytest.raises(arxiv.ArxivSourceIntegrityError):
            arxiv.parse_fixed_version_source(body, **arguments)


def test_legacy_empty_html_still_returns_before_title_or_missing_stamp_checks():
    items, _ = arxiv.parse_fixed_version_source(
        b"<h1>Different</h1>",
        arxiv_id="2612.00001",
        version="v1",
        title="",
        format="html",
        deadline=time.monotonic() + 20,
    )
    assert items == []


def test_explicit_none_uses_the_same_legacy_pdf_output_without_topic_options(monkeypatch):
    first = STAMP + " " + TITLE + " for Training"
    calls = []

    def read(*args, **kwargs):
        calls.append(deepcopy(kwargs))
        return first, {"page=1": first}, {}

    monkeypatch.setattr(arxiv, "bounded_pdf_pages", read)
    implicit = parse(topic=False)
    explicit = parse(topic=False, title_normalizer=None)
    assert implicit[1] == explicit[1]
    assert [row.model_dump(exclude={"retrieved_at"}) for row in implicit[0]] == [
        row.model_dump(exclude={"retrieved_at"}) for row in explicit[0]
    ]
    assert all(set(call) == {"deadline"} for call in calls)


def test_topic_and_default_readers_make_different_policy_choices_on_the_same_bytes():
    body = pdf([TITLE, "for Training", "Alice Smith", "Abstract: text"])
    assert parse(body, topic=False)[0]
    with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
        parse(body)


@pytest.mark.parametrize("explicit_none", [False, True])
def test_default_fetch_remains_compatible_with_the_original_parser_signature(
    explicit_none, monkeypatch
):
    released_parser = arxiv.parse_fixed_version_source
    calls = []

    def legacy_signature(body, *, arxiv_id, version, title, format, deadline):
        calls.append(format)
        return released_parser(
            body, arxiv_id=arxiv_id, version=version, title=title, format=format, deadline=deadline
        )

    monkeypatch.setattr(arxiv, "parse_fixed_version_source", legacy_signature)
    body = f"<h1>{TITLE}</h1>{STAMP}<section><h2>Method</h2>Original evidence.</section>".encode()
    options = {"title_normalizer": None} if explicit_none else {}
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body))
    ) as client:
        result = arxiv.fetch_fixed_version_sources(
            "2612.00001",
            "v1",
            TITLE,
            deadline=time.monotonic() + 20,
            max_requests=1,
            client=client,
            **options,
        )
    assert result["items"] and calls == ["html"]


def test_falsey_callable_still_enables_the_explicit_topic_policy():
    class TopicNormalizer:
        def __bool__(self):
            return False

        def __call__(self, text):
            return paper_fulltext.normalize_paper_title(text)

    body = f"<h1>{TITLE.upper()}</h1>{STAMP}<section><h2>Method</h2>Evidence.</section>".encode()
    assert arxiv.parse_fixed_version_source(
        body,
        arxiv_id="2612.00001",
        version="v1",
        title=TITLE,
        format="html",
        deadline=time.monotonic() + 20,
        title_normalizer=TopicNormalizer(),
    )[0]
