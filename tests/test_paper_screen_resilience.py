"""Item 127: offline regression fixtures, never live papers or model requests."""

import copy
import html
import io
import json
import time
from pathlib import Path

import httpx
import pytest
import test_resolve_paper_screen_once as engine

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import BACKENDS, ModelConfig
from sage_vllm_daily.contracts import paper_screening as contract
from sage_vllm_daily.lookup import arxiv
from sage_vllm_daily.operators.search import _paper_screen_sources as sources
from sage_vllm_daily.operators.search import paper_high_value as operator
from sage_vllm_daily.orchestration import paper_screening as recovery
from sage_vllm_daily.orchestration.source_review import _fulltext_title

LOOKUP = sources._lookup
ABSTRACT = (
    "We study verification of inference execution in large language model serving systems. "
    "Our framework records intermediate states, checks individual computation steps, and "
    "compares measured runtime with independent reference implementations across multiple "
    "hardware configurations, workload sizes, and numerical precision settings."
)
NONBODY_TEXT = "This text only credits funding or lists bibliographic references."
HECO_TITLE = (
    "HeCo: Fast-Slow Hebbian Co-Processors for Frozen Language Models: "
    "Compositional State Tracking with Single-Token Answers and Optimizer-Free Updates"
)
HECO_HEADER = (
    '<div class="ltx_para"><p class="ltx_p">HeCo: Fast-Slow Hebbian Co-Processors '
    'for Frozen Language Models</p></div>\n<div class="ltx_para"><p class="ltx_p">'
    "Compositional State Tracking with Single-Token Answers and Optimizer-Free Updates</p></div>"
)
LEGACY_EMBEDDED_HTML = (
    "<p>Inline <math><mi>y</mi><mo>=</mo><mn>3</mn>"
    "<annotation>ignored math annotation</annotation></math> stays.</p> "
    '<figure class="ltx_table" id="T1"><figcaption><p>Table 1: Cache latency</p></figcaption>'
    "<table><tr><td>Device A </td><td>100 ms</td></tr></table></figure> "
    '<table class="ltx_equation"><tr><td><math><mi>x</mi><mo>=</mo><mn>2</mn></math> '
    "</td><td>(7)</td></tr></table>"
)
LEGACY_EMBEDDED_TEXT = "Inline y=3 stays. Table 1: Cache latencyDevice A100 ms x=2(7)"
NONBODY_VARIANTS = [
    ("Acknowledgments", ""),
    ("Acknowledgements", ""),
    ("Acknowledgment", ""),
    ("Acknowledgement", ""),
    (" 7.  aCkNoWlEdGeMeNtS ", ""),
    ("References", ""),
    ("Bibliography", ""),
    (" 8.2.  REFERENCES ", ""),
    ("VIII. Bibliography", ""),
    ("Funding", 'class="ltx_acknowledgement"'),
    ("Funding", 'class="ltx_acknowledgements"'),
    ("Funding", 'class="ltx_acknowledgment"'),
    ("Funding", 'class="ltx_acknowledgments"'),
    ("Primary Sources", 'class="ltx_bibliography"'),
    ("Funding", 'role="doc-acknowledgments"'),
    ("Primary Sources", 'role="doc-bibliography"'),
    ("Primary Sources", 'role="doc-biblioentry"'),
]


@pytest.fixture(autouse=True)
def offline_material(monkeypatch):
    monkeypatch.setattr(sources, "_lookup", lambda *args: ([], {"http_requests": 0}))


def parse(body, title, *, identifier="2612.15803", abstract=ABSTRACT):
    return arxiv.parse_fixed_version_source(
        body,
        arxiv_id=identifier,
        version="v1",
        title=title,
        format="html",
        abstract=abstract,
        screening_identity=True,
        deadline=time.monotonic() + 30,
    )


def document(title_node, *, identifier="2612.15803", abstract="", sections=1, stamp=True):
    body = "".join(
        f'<section id="S{i}"><h2>The Auto-KForge System {i}</h2><p>{engine.TEXT}</p></section>'
        for i in range(sections)
    )
    return (
        "<html><head><title>1Introduction</title></head><body>"
        + (f"arXiv:{identifier}v1" if stamp else "")
        + title_node
        + (f'<div class="ltx_abstract">{html.escape(abstract)}</div>' if abstract else "")
        + body
        + "</body></html>"
    ).encode()


@pytest.mark.parametrize(
    "identifier,title,node",
    [
        (
            "2612.15529",
            "MoE SSD Beyond Host Memory: Routing Traces and Expert Offloading",
            "<h1>MoE SSD Beyond Host MemoryRouting Traces and Expert Offloading</h1>",
        ),
        (
            "2612.16354",
            "HeCo: Heterogeneous Collaborative Inference for Large Language Models",
            '<div class="ltx_title_document"><p>HeCo</p>'
            "<p>Heterogeneous Collaborative Inference for Large Language Models</p></div>",
        ),
        (
            "2612.17171",
            "ASSAY: A System for Efficient Inference",
            "<h1><span>Assay</span>: A System for Efficient Inference</h1>",
        ),
        ("2612.15803", "vCheck: Verification of Inference Execution", ""),
    ],
)
def test_four_title_layouts_keep_literal_source_text(identifier, title, node):
    body = document(node, identifier=identifier, abstract=ABSTRACT, stamp=bool(node))
    items, _ = parse(body, title, identifier=identifier)
    assert items and engine.TEXT in items[0].text
    assert items[0].locator == f"https://arxiv.org/html/{identifier}v1#S0"
    assert "Abstract" not in items[0].text


def test_heco_opening_paragraph_title_matches_without_semantic_title():
    body = document(HECO_HEADER, identifier="2612.16354").replace(
        b"</body>", nonbody_section("References").encode() + b"</body>"
    )
    assert arxiv._document_titles(arxiv._HTML(body.decode()).root) == []
    items, _ = parse(body, HECO_TITLE, identifier="2612.16354")
    assert len(items) == 1 and engine.TEXT in items[0].text
    assert not any(NONBODY_TEXT in item.text for item in items)
    # The shared/topic reader has not opted into screening's header fallback.
    with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
        arxiv.parse_fixed_version_source(
            body,
            arxiv_id="2612.16354",
            version="v1",
            title=HECO_TITLE,
            format="html",
            deadline=time.monotonic() + 30,
        )


@pytest.mark.parametrize(
    "fault",
    [
        "body",
        "references",
        "abstract",
        "plain_abstract",
        "nested_article",
        "late_article",
        "wrong_opening",
        "half_title",
        "late_header",
        "long_header",
    ],
)
def test_heco_header_identity_cannot_be_found_in_prose_or_partial_titles(fault):
    header = ""
    tail = ""
    if fault in {"body", "references"}:
        heading = "Discussion" if fault == "body" else "References"
        tail = f'<section id="late"><h2>{heading}</h2>{HECO_HEADER}</section>'
    elif fault == "abstract":
        header = f'<div role="doc-abstract">{HECO_HEADER}</div>'
    elif fault == "plain_abstract":
        header = "<p>Abstract: Some opening abstract prose.</p>" + HECO_HEADER
    elif fault == "nested_article":
        header = f"<section><h2>References</h2><article>{HECO_HEADER}</article></section>"
    elif fault == "late_article":
        tail = f"<article>{HECO_HEADER}</article>"
    elif fault == "wrong_opening":
        header = "<p>A Different Paper on Inference Execution and Verification</p>" + HECO_HEADER
    elif fault == "half_title":
        header = HECO_HEADER.split("</div>", 1)[0] + "</div>"
    elif fault == "long_header":
        header = "<p>" + "header " * 400 + "</p>" + HECO_HEADER
    else:
        header = "<p>Unrelated header information.</p>" * 10 + HECO_HEADER
    body = document(header, identifier="2612.16354").replace(b"</body>", tail.encode() + b"</body>")
    with pytest.raises((arxiv.ArxivError, arxiv.ArxivSourceIntegrityError)):
        parse(body, HECO_TITLE, identifier="2612.16354")


@pytest.mark.parametrize("container", ["article", "main"])
@pytest.mark.parametrize(
    "boundary",
    [
        "<h2>Introduction</h2>",
        "<h3>Background</h3>",
        "<h4>Discussion</h4>",
        "<h5>Details</h5>",
        "<h6>Notes</h6>",
        "<table><tr><td>Results</td></tr></table>",
        "<figure><p>Results</p></figure>",
        "<p>Abstract: Opening abstract prose.</p>",
        "<p>Abstract</p>",
        "<p>Abstract opening prose without punctuation.</p>",
    ],
)
def test_header_boundary_stops_before_late_content_container(container, boundary):
    body = document(boundary + f"<{container}>{HECO_HEADER}</{container}>", identifier="2612.16354")
    with pytest.raises((arxiv.ArxivError, arxiv.ArxivSourceIntegrityError)):
        parse(body, HECO_TITLE, identifier="2612.16354")


@pytest.mark.parametrize("container", ["article", "main"])
def test_header_node_budget_is_not_reset_at_content_container(container):
    header = "<span></span>" * 257 + f"<{container}>{HECO_HEADER}</{container}>"
    body = document(header, identifier="2612.16354")
    with pytest.raises((arxiv.ArxivError, arxiv.ArxivSourceIntegrityError)):
        parse(body, HECO_TITLE, identifier="2612.16354")


@pytest.mark.parametrize(
    "opening,closing",
    [
        ("<footer>", "</footer>"),
        ('<div role="contentinfo">', "</div>"),
        ('<div class="ltx_page_footer">', "</div>"),
        ('<div class="ltx_footer">', "</div>"),
        ('<div role="doc-pagefooter">', "</div>"),
        ('<div class="page-footer">', "</div>"),
    ],
)
def test_header_title_cannot_be_taken_from_page_footer(opening, closing):
    body = document(opening + HECO_HEADER + closing, identifier="2612.16354")
    with pytest.raises((arxiv.ArxivError, arxiv.ArxivSourceIntegrityError)):
        parse(body, HECO_TITLE, identifier="2612.16354")


@pytest.mark.parametrize(
    "header",
    [
        f"<article><article>{HECO_HEADER}</article></article>",
        f"<article></article><article>{HECO_HEADER}</article>",
    ],
)
def test_header_search_cannot_restart_in_nested_or_second_article(header):
    body = document(header, identifier="2612.16354")
    with pytest.raises((arxiv.ArxivError, arxiv.ArxivSourceIntegrityError)):
        parse(body, HECO_TITLE, identifier="2612.16354")


@pytest.mark.parametrize(
    "opening,closing",
    [
        ("<article>", "</article>"),
        ("<main>", "</main>"),
        ("<main><article>", "</article></main>"),
        ("<div><article>", "</article></div>"),
    ],
)
def test_header_search_keeps_first_layout_content_container(opening, closing):
    body = document(opening + HECO_HEADER + closing, identifier="2612.16354")
    items, _ = parse(body, HECO_TITLE, identifier="2612.16354")
    assert len(items) == 1 and engine.TEXT in items[0].text


def latexml_layout(header, *, with_main=False):
    return (
        '<div class="ltx_page_main">'
        + ("<main>" if with_main else "")
        + '<div class="ltx_page_content">'
        + f'<article class="ltx_document">{header}</article></div>'
        + ("</main>" if with_main else "")
        + "</div>"
    )


@pytest.mark.parametrize("with_main", [False, True])
def test_heco_title_in_latexml_layout_with_opening_decorations(with_main):
    decorations = (
        "<header><span>arXiv:2612.16354v1</span></header>"
        '<div class="watermark"><span>Preprint</span></div>'
    )
    content = (
        HECO_HEADER + '<section id="main"><h2>Evaluation</h2><p>' + engine.TEXT + "</p></section>"
    )
    body = document(
        decorations + latexml_layout(content, with_main=with_main),
        identifier="2612.16354",
        sections=0,
    )
    assert arxiv._document_titles(arxiv._HTML(body.decode()).root) == []
    items, _ = parse(body, HECO_TITLE, identifier="2612.16354")
    assert len(items) == 1 and engine.TEXT in items[0].text


@pytest.mark.parametrize("tag", ["aside", "section", "figure", "table", "header", "span"])
def test_first_article_requires_a_pure_layout_ancestor_chain(tag):
    body = document(f"<{tag}>{latexml_layout(HECO_HEADER)}</{tag}>", identifier="2612.16354")
    with pytest.raises((arxiv.ArxivError, arxiv.ArxivSourceIntegrityError)):
        parse(body, HECO_TITLE, identifier="2612.16354")


@pytest.mark.parametrize(
    "attrs",
    [
        'class="ltx_abstract"',
        'role="doc-abstract"',
        'class="ltx_page_footer"',
        'class="ltx_table"',
        'class="ltx_tabular"',
        'class="ltx_figure"',
        'class="ltx_section"',
        'class="ltx_subsection"',
        'class="ltx_subsubsection"',
        'role="heading"',
        'role="table"',
        'role="figure"',
    ],
)
def test_semantic_div_is_not_an_article_layout_wrapper(attrs):
    body = document(f"<div {attrs}>{latexml_layout(HECO_HEADER)}</div>", identifier="2612.16354")
    with pytest.raises((arxiv.ArxivError, arxiv.ArxivSourceIntegrityError)):
        parse(body, HECO_TITLE, identifier="2612.16354")


@pytest.mark.parametrize(
    "prefix",
    [
        "<h2>Introduction</h2>",
        "<table><tr><td>Results</td></tr></table>",
        "<p>Abstract: Opening prose.</p>",
        "<span></span>" * 257,
        "<header>" + '<div class="watermark"><span></span></div>' * 128 + "</header>",
        "<p>Another paper title before the layout.</p>",
        "<article></article>",
        "<div><article></article></div>",
    ],
)
def test_latexml_layout_cannot_reset_earlier_boundaries_budget_or_blocks(prefix):
    body = document(prefix + latexml_layout(HECO_HEADER), identifier="2612.16354")
    with pytest.raises((arxiv.ArxivError, arxiv.ArxivSourceIntegrityError)):
        parse(body, HECO_TITLE, identifier="2612.16354")


def test_header_search_without_body_skips_noncontent_subtrees():
    prefix = "".join(
        f"<{tag}><div></div></{tag}>" for tag in ("head", "script", "style", "noscript", "nav")
    )
    body = (
        document(HECO_HEADER, identifier="2612.16354")
        .replace(b"<body>", prefix.encode())
        .replace(b"</body>", b"")
    )
    items, _ = parse(body, HECO_TITLE, identifier="2612.16354")
    assert len(items) == 1 and engine.TEXT in items[0].text


def test_header_node_budget_also_bounds_inline_title_descendants():
    header = "<p>" + "<span></span>" * 257 + HECO_TITLE + "</p>"
    body = document(header, identifier="2612.16354")
    with pytest.raises((arxiv.ArxivError, arxiv.ArxivSourceIntegrityError)):
        parse(body, HECO_TITLE, identifier="2612.16354")


@pytest.mark.parametrize("fault", ["paper", "version", "title", "semantic_title"])
def test_heco_header_identity_conflicts_never_fall_back_to_pdf(monkeypatch, fault):
    body = document(HECO_HEADER, identifier="2612.16354")
    if fault == "paper":
        body = body.replace(b"2612.16354v1", b"2612.99999v1")
    elif fault == "version":
        body = body.replace(b"2612.16354v1", b"2612.16354v2")
    elif fault == "title":
        body = body.replace(b"Frozen Language Models", b"Trainable Vision Models")
    else:
        body = body.replace(
            b'<section id="S0">',
            b'<h1>A Different Paper on Inference Execution</h1><section id="S0">',
        )
    requests = engine.http_sources(monkeypatch, lambda _: httpx.Response(200, content=body))
    with pytest.raises(arxiv.ArxivSourceIntegrityError):
        arxiv.fetch_fixed_version_sources(
            "2612.16354",
            "v1",
            HECO_TITLE,
            screening_identity=True,
            deadline=time.monotonic() + 30,
        )
    assert requests == ["https://arxiv.org/html/2612.16354v1"]


@pytest.mark.parametrize(
    "fault", ["title", "abstract", "version", "paper", "mixed_paper", "short_title"]
)
def test_wrong_document_fails_closed(fault):
    node = "<h1>vCheck: Verification of Inference Execution</h1>"
    title = "vCheck: Verification of Inference Execution"
    if fault == "title":
        node = "<h1>A Completely Different Scientific Paper</h1>"
    if fault == "short_title":
        title, node = "KV", "<h1>KV Cache Inference Study</h1>"
    if fault == "abstract":
        node = ""
    body = document(
        node, abstract="Unrelated experimental observations." if fault == "abstract" else ABSTRACT
    )
    if fault == "version":
        body = body.replace(b"2612.15803v1", b"2612.15803v2")
    if fault == "paper":
        body = body.replace(b"2612.15803v1", b"2612.99999v1")
    if fault == "mixed_paper":
        body = body.replace(b"2612.15803v1", b"2612.99999v1").replace(
            engine.TEXT.encode(), engine.TEXT.encode() + b" Related arXiv:2612.15803v1"
        )
    with pytest.raises(arxiv.ArxivSourceIntegrityError):
        parse(body, title)


@pytest.mark.parametrize("fault", ["short", "duplicate"])
def test_titleless_html_needs_long_unique_abstract(fault):
    abstract = "short abstract" if fault == "short" else ABSTRACT + " " + ABSTRACT
    with pytest.raises((arxiv.ArxivError, arxiv.ArxivSourceIntegrityError)):
        parse(
            document("", abstract=abstract),
            "vCheck",
            abstract="short abstract" if abstract.startswith("short") else ABSTRACT,
        )


def test_titleless_abstract_identity_does_not_confuse_bibliography_ids():
    body = document("", abstract=ABSTRACT, stamp=False).replace(
        engine.TEXT.encode(), engine.TEXT.encode() + b" Related arXiv:2611.12345v1"
    )
    items, _ = parse(body, "vCheck: Verification of Inference Execution")
    assert items and "Related arXiv:2611.12345v1" in items[0].text


def test_default_heading_miss_uses_fourteen_sections_with_existing_budget(tmp_path, monkeypatch):
    title = "Agentic Kernel Generation"
    body = document(f"<h1>{title}</h1>", identifier="2612.15895", sections=14)
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body))
    ) as client:
        with arxiv.ArxivClient(client=client) as reader:
            items = reader.paper_sections("2612.15895", "v1")
            assert len(items) == 14 and not any(arxiv.is_unavailable(item) for item in items)
    engine.http_sources(monkeypatch, lambda _: httpx.Response(200, content=body))
    proofs, usage = LOOKUP(
        {"arxiv_id": "2612.15895", "version": "v1", "title": title},
        tmp_path / "sources",
        _fulltext_title,
    )
    assert len(json.loads(Path(proofs[0]["path"]).read_bytes())["items"]) == 14
    assert usage["http_requests"] == 1 and not usage.get("source_unavailable")


def test_legacy_default_heading_miss_does_not_gain_new_fallback_sections():
    body = document("<h1>Synthetic paper 0</h1>", identifier="2612.00001")
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body))
    ) as client:
        with arxiv.ArxivClient(client=client) as reader:
            assert reader.paper_sections("2612.00001", "v1", legacy_extraction=True) == []
            assert len(reader.paper_sections("2612.00001", "v1")) == 1


def test_new_snapshot_versions_extraction_and_keeps_tables_separate(tmp_path, monkeypatch):
    body = (
        engine.html_body()
        .replace(b"Unusual heading", b"Method")
        .replace(b"</section>", LEGACY_EMBEDDED_HTML.encode() + b"</section>")
        .replace(
            b"</html>",
            (nonbody_section("Acknowledgements") + nonbody_section("References")).encode()
            + b"</html>",
        )
    )
    requests = engine.http_sources(monkeypatch, lambda _: httpx.Response(200, content=body))
    candidate = {"arxiv_id": "2612.00001", "version": "v1", "title": "Synthetic paper 0"}
    proofs, usage = LOOKUP(candidate, tmp_path / "sources", _fulltext_title)
    snapshot = json.loads(Path(proofs[0]["path"]).read_bytes())
    assert snapshot["parser"] == "fixed-version-full-inventory/1"
    assert snapshot["extraction_parser"] == arxiv.SCREEN_EXTRACTION_PARSER
    assert [item["source_type"] for item in snapshot["items"]] == ["arxiv_section", "arxiv_table"]
    assert snapshot["items"][0]["text"] == "Method " + engine.TEXT + " Inline y=3 stays."
    assert "100 ms" in snapshot["items"][1]["text"]
    assert all(NONBODY_TEXT not in item["text"] for item in snapshot["items"])
    assert usage["http_requests"] == len(requests) == 1
    replay = sources.make_source_snapshot_replay()
    contract._verified_source_snapshot(proofs[0], candidate, None, source_snapshot_replay=replay)
    for index, parser in enumerate(
        (snapshot["parser"], "lookup.arxiv.ArxivClient.paper_sections", "unknown")
    ):
        changed = {**snapshot, "parser": parser, "extraction_parser": "unknown"}
        proof = sources.write(tmp_path / f"changed-snapshot-{index}.json", changed)
        with pytest.raises(ValueError, match="snapshot_parser_changed"):
            contract._verified_source_snapshot(
                proof, candidate, None, source_snapshot_replay=replay
            )
    assert len(requests) == 1  # Verification never reads a live source.


@pytest.mark.parametrize("title_node", ["", "<h1>Synthetic paper 0</h1>"])
def test_abstract_section_is_not_promoted_to_fulltext(title_node):
    body = document(title_node, identifier="2612.00001", sections=0).replace(
        b"</body>",
        (
            '<section id="abstract" class="ltx_abstract"><h2>Abstract</h2><p>'
            + ABSTRACT
            + "</p></section></body>"
        ).encode(),
    )
    items, _ = parse(body, "Synthetic paper 0", identifier="2612.00001")
    assert items == []


def pdf(title="Synthetic paper 0", identifier="2612.00001"):
    from reportlab.pdfgen.canvas import Canvas

    output = io.BytesIO()
    canvas = Canvas(output, invariant=1)
    canvas.setTitle(title)
    canvas.drawString(30, 750, f"{title} arXiv:{identifier}v1")
    canvas.showPage()
    canvas.drawString(30, 750, engine.TEXT)
    canvas.save()
    return output.getvalue()


def nonbody_section(heading, attrs="", *, nested=False):
    content = f"<p>{NONBODY_TEXT}</p>"
    if nested:
        content += (
            f'<section id="funding"><h3>Funding</h3><p>{NONBODY_TEXT}</p>'
            f'<section id="sources"><h4>Primary Sources</h4><p>{NONBODY_TEXT}</p></section>'
            '<table id="T99"><caption>Table 99</caption>'
            f"<tr><td>{NONBODY_TEXT}</td></tr></table></section>"
        )
    return f'<section id="backmatter" {attrs}><h2>{heading}</h2>{content}</section>'


def nonbody_document(content, *, body=False):
    return document(
        "<h1>Synthetic paper 0</h1>", identifier="2612.00001", sections=int(body)
    ).replace(b"</body>", content.encode() + b"</body>")


@pytest.mark.parametrize("heading,attrs", NONBODY_VARIANTS)
def test_nonbody_inventory_and_default_heading_fallback_are_empty(heading, attrs):
    body = nonbody_document(nonbody_section(heading, attrs))
    items, _ = parse(body, "Synthetic paper 0", identifier="2612.00001")
    assert items == []
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body))
    ) as client:
        with arxiv.ArxivClient(
            client=client, pacer=arxiv.RequestPacer(clock=lambda: 0.0, sleep=lambda _: None)
        ) as reader:
            assert reader.paper_sections("2612.00001", "v1") == []
            # Explicit shared-reader inventory and the legacy parser keep their old behavior.
            assert reader.paper_sections("2612.00001", "v1", want=())
    legacy, _ = arxiv.parse_fixed_version_source(
        body,
        arxiv_id="2612.00001",
        version="v1",
        title="Synthetic paper 0",
        format="html",
        deadline=time.monotonic() + 30,
    )
    assert legacy


@pytest.mark.parametrize("heading", ["Acknowledgements", "References"])
def test_nested_subheadings_do_not_mask_the_nonbody_parent(heading):
    content = (
        f'<section id="backmatter"><h2>{heading}</h2><div><h3>Funding</h3>'
        f'<section id="nested"><h4>Primary Sources</h4><p>{NONBODY_TEXT}</p></section>'
        "</div></section>"
    )
    body = nonbody_document(content)
    items, _ = parse(body, "Synthetic paper 0", identifier="2612.00001")
    assert items == []
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body))
    ) as client:
        with arxiv.ArxivClient(
            client=client, pacer=arxiv.RequestPacer(clock=lambda: 0.0, sleep=lambda _: None)
        ) as reader:
            assert reader.paper_sections("2612.00001", "v1") == []


@pytest.mark.parametrize("channel", ["normal", "resolve"])
@pytest.mark.parametrize("pdf_available", [False, True])
@pytest.mark.parametrize("kind", ["acknowledgements", "bibliography", "combined", "nested"])
def test_only_nonbody_html_falls_back_or_stays_pending(
    tmp_path, monkeypatch, channel, pdf_available, kind
):
    parent = engine.original(tmp_path, monkeypatch, missing=(0,))
    old, inputs = engine.validate(parent)
    sections = {
        "acknowledgements": nonbody_section("Acknowledgments"),
        "bibliography": nonbody_section("References", 'class="ltx_bibliography"'),
        "combined": nonbody_section("Acknowledgements", 'class="ltx_acknowledgement"')
        + nonbody_section("Bibliography"),
        "nested": nonbody_section("7. Acknowledgements", nested=True)
        + nonbody_section("References", nested=True),
    }
    body = nonbody_document(sections[kind])
    items, _ = parse(body, "Synthetic paper 0", identifier="2612.00001")
    assert items == []  # Nested sections and their tables are nonbody too.
    pdf_body = pdf() if pdf_available else b"unavailable"
    requests = engine.http_sources(
        monkeypatch,
        lambda request: httpx.Response(200, content=body)
        if "/html/" in request.url.path
        else httpx.Response(200 if pdf_available else 404, content=pdf_body),
    )
    calls = engine.model(monkeypatch)
    if channel == "normal":
        monkeypatch.setattr(sources, "_lookup", LOOKUP)
        result = operator._screen(
            contract.load_items(inputs["parent_cards_ref"]["path"]),
            day=old["day"],
            collection_path=inputs["collection"]["path"],
            reader_checkpoint=None,
            state_dir=tmp_path / "nonbody-state",
            output_dir=tmp_path / "nonbody-output",
            config=engine.CONFIG,
            title_normalizer=_fulltext_title,
        )
    else:
        result = engine.resolve(parent, tmp_path, refresh_sources="missing")
    audit, refreshed = engine.validate(result)
    candidate = next(iter(refreshed["candidates"].values()))
    assert candidate["substantive_sources"] is pdf_available
    assert audit["status"] == ("complete" if pdf_available else "pending")
    assert len(calls) == int(pdf_available)
    assert not any(NONBODY_TEXT in text for text in candidate["sources"].values())
    if not pdf_available:
        assert set(candidate["source_kinds"].values()) == {"abstract"}
    assert requests == ["https://arxiv.org/html/2612.00001v1", "https://arxiv.org/pdf/2612.00001v1"]
    assert candidate["material_usage"]["http_requests"] == 2


def test_mixed_body_excludes_nonbody_subtrees_and_cannot_cite_them_for_insufficient(
    tmp_path, monkeypatch
):
    parent = engine.original(tmp_path, monkeypatch, missing=(0,))
    _, inputs = engine.validate(parent)
    candidate = next(iter(inputs["candidates"].values()))
    content = nonbody_section("7. Acknowledgements", nested=True) + nonbody_section(
        "References", nested=True
    )
    # Semantic wrappers may sit inside a genuine section, without being a section themselves.
    wrapped = f'<div role="doc-bibliography"><h3>Primary Sources</h3><p>{NONBODY_TEXT}</p><section id="wrapped"><h4>Funding</h4><p>{NONBODY_TEXT}</p></section></div>'
    body = nonbody_document(content, body=True).replace(
        b"</p></section>", b"</p>" + wrapped.encode() + b"</section>", 1
    )
    body = body.replace(
        b"</body>",
        b'<table id="S0.T1"><caption>Table 1</caption><tr><td>Measured latency</td><td>100 ms</td></tr></table></body>',
    )
    engine.http_sources(monkeypatch, lambda _: httpx.Response(200, content=body))
    refreshed, _ = sources.refresh_fixed_version_sources(
        candidate, directory=tmp_path / "mixed-sources", deadline=time.monotonic() + 30
    )
    assert refreshed["substantive_sources"]
    assert len(refreshed["sources"]) == 3
    assert set(refreshed["source_kinds"].values()) == {"abstract", "section", "table"}
    assert not any(NONBODY_TEXT in text for text in refreshed["sources"].values())
    assert engine.TEXT in refreshed["sources"][refreshed["source_order"][1]]
    with pytest.raises(ValueError, match="paper_selection_citation_literal"):
        contract.decision_from_reply(
            json.dumps(answer(NONBODY_TEXT, support="insufficient")),
            "arxiv:2612.00001@v1",
            refreshed,
        )
    with pytest.raises(ValueError, match="paper_selection_insufficient_material"):
        contract.decision_from_reply(
            json.dumps(
                answer(
                    refreshed["sources"][refreshed["source_order"][0]],
                    ref="s1",
                    support="insufficient",
                )
            ),
            "arxiv:2612.00001@v1",
            refreshed,
        )
    row = contract.decision_from_reply(
        json.dumps(answer(engine.TEXT, support="insufficient")), "arxiv:2612.00001@v1", refreshed
    )
    assert row["status"] == "exclude"


@pytest.mark.parametrize("channel", ["normal", "resolve"])
@pytest.mark.parametrize("html_status", [404, 410, "titleless", "buried_title", "empty_body"])
def test_both_channels_use_same_version_pdf(tmp_path, monkeypatch, channel, html_status):
    parent = engine.original(tmp_path, monkeypatch, missing=(0,))
    _, inputs = engine.validate(parent)
    candidate = next(iter(inputs["candidates"].values()))
    body = pdf()

    def network(request):
        if "/pdf/" in request.url.path:
            return httpx.Response(200, content=body)
        if html_status == "titleless":
            return httpx.Response(200, content=document("", identifier="2612.00001"))
        if html_status == "buried_title":
            return httpx.Response(
                200,
                content=document("", identifier="2612.00001").replace(
                    engine.TEXT.encode(), b"<p>Synthetic paper 0</p>" + engine.TEXT.encode()
                ),
            )
        if html_status == "empty_body":
            return httpx.Response(
                200, content=b"<html>arXiv:2612.00001v1<h1>Synthetic paper 0</h1></html>"
            )
        return httpx.Response(html_status, content=b"unavailable")

    requests = engine.http_sources(monkeypatch, network)
    if channel == "normal":
        monkeypatch.setattr(sources, "_lookup", LOOKUP)
        calls = engine.model(monkeypatch)
        result = operator._screen(
            contract.load_items(inputs["parent_cards_ref"]["path"]),
            day=json.loads(parent.read_bytes())["day"],
            collection_path=inputs["collection"]["path"],
            reader_checkpoint=None,
            state_dir=tmp_path / "normal-state",
            output_dir=tmp_path / "normal-output",
            config=engine.CONFIG,
            title_normalizer=_fulltext_title,
        )
        audit, refreshed = engine.validate(result)
        candidate = next(iter(refreshed["candidates"].values()))
        assert audit["status"] == "complete" and len(calls) == 1
        assert candidate["material_usage"]["http_requests"] == 2
        assert engine.TEXT in candidate["sources"].values()
        assert "section" in candidate["source_kinds"].values()
    else:
        calls = engine.model(monkeypatch)
        result = engine.resolve(parent, tmp_path, refresh_sources="missing")
        audit, refreshed = engine.validate(result)
        assert audit["status"] == "complete" and len(calls) == 1
        assert next(iter(refreshed["candidates"].values()))["material_usage"]["http_requests"] == 2
    assert requests == ["https://arxiv.org/html/2612.00001v1", "https://arxiv.org/pdf/2612.00001v1"]


@pytest.mark.parametrize(
    "failure", ["unavailable", "parser", "unexpected_parser", "identity", "version", "redirect"]
)
def test_batch_isolates_failed_first_paper_and_seals_second(tmp_path, monkeypatch, failure):
    parent = engine.original(
        tmp_path, monkeypatch, count=3, missing=(0, 1), pending={0: "quote", 1: "quote"}
    )
    old, old_inputs = engine.validate(parent)
    calls = engine.model(monkeypatch)

    def network(request):
        if "00002" in request.url.path:
            return httpx.Response(
                200, content=engine.html_body("2612.00002", title="Synthetic paper 1")
            )
        if failure == "identity":
            return httpx.Response(200, content=engine.html_body(title="A Different Paper"))
        if failure == "version":
            return httpx.Response(200, content=engine.html_body(version="v2"))
        if failure == "redirect":
            return httpx.Response(
                302,
                headers={"Location": "https://arxiv.org/html/2612.00001v2"},
                content=b"wrong version",
            )
        return (
            httpx.Response(404, content=b"unavailable")
            if "/html/" in request.url.path
            else httpx.Response(200 if failure != "unavailable" else 410, content=b"invalid pdf")
        )

    if failure == "unexpected_parser":
        monkeypatch.setattr(
            arxiv,
            "bounded_pdf_pages",
            lambda *a, **k: (_ for _ in ()).throw(
                RuntimeError("private credential must not be logged")
            ),
        )
    requests = engine.http_sources(monkeypatch, network)
    result = engine.resolve(parent, tmp_path, refresh_sources="missing")
    audit, inputs = engine.validate(result)
    receipt = json.loads((result.parent / "resolve-paper-screen-once.json").read_bytes())
    first, second, preserved = old["eligible_card_ids"]
    assert audit["pending_card_ids"] == [first] and second in audit["selected_card_ids"]
    assert len(calls) == 1 and receipt["preserved_drift_count"] == 0
    assert inputs["candidates"][preserved] == old_inputs["candidates"][preserved]
    usage = inputs["candidates"][first]["material_usage"]
    integrity_failure = failure in {"identity", "version", "redirect"}
    assert usage["http_requests"] == (1 if integrity_failure else 2)
    assert (
        usage["bytes"] > 0 and usage["error_code"] == inputs["candidates"][first]["material_error"]
    )
    assert usage["http_statuses"] == (
        [302 if failure == "redirect" else 200]
        if integrity_failure
        else [404, 410 if failure == "unavailable" else 200]
    )
    assert receipt["new_http_requests"] == len(requests)
    assert not inputs["candidates"][first]["substantive_sources"]
    assert all(kind == "abstract" for kind in inputs["candidates"][first]["source_kinds"].values())
    assert "private credential" not in json.dumps(inputs)


@pytest.mark.parametrize("failure", ["identity", "unavailable", "unexpected_transport"])
def test_normal_screen_failure_keeps_real_usage_and_never_fabricates_body(
    tmp_path, monkeypatch, failure
):
    parent = engine.original(tmp_path, monkeypatch, missing=(0,))
    old, inputs = engine.validate(parent)
    rows = contract.load_items(inputs["parent_cards_ref"]["path"])
    monkeypatch.setattr(sources, "_lookup", LOOKUP)

    def network(request):
        if failure == "unexpected_transport":
            raise RuntimeError("private credential must not be logged")
        if failure == "identity":
            return httpx.Response(200, content=engine.html_body(title="Wrong paper"))
        return httpx.Response(404, content=b"unavailable")

    requests = engine.http_sources(monkeypatch, network)
    calls = engine.model(monkeypatch)
    result = operator._screen(
        rows,
        day=old["day"],
        collection_path=inputs["collection"]["path"],
        reader_checkpoint=None,
        state_dir=tmp_path / "normal-state",
        output_dir=tmp_path / "normal-output",
        config=engine.CONFIG,
        title_normalizer=_fulltext_title,
    )
    audit, refreshed = engine.validate(result)
    candidate = next(iter(refreshed["candidates"].values()))
    usage = candidate["material_usage"]
    assert audit["status"] == "pending" and not calls and not candidate["substantive_sources"]
    assert usage["http_requests"] == len(requests) == (1 if failure == "identity" else 2)
    assert candidate["material_error"] == usage["error_code"]
    assert all(kind == "abstract" for kind in candidate["source_kinds"].values())
    assert "private credential" not in json.dumps(refreshed)


@pytest.mark.parametrize("domain", [False, True])
def test_domain_exclusion_may_use_only_abstract_but_domain_evidence_gate_stays(domain):
    candidate = {
        "sources": {"abstract": ABSTRACT},
        "source_order": ["abstract"],
        "source_kinds": {"abstract": "abstract"},
        "substantive_sources": False,
        "omitted_source_ids": [],
    }
    reply = {
        "domain_relevant": domain,
        "domain_reason": "纯数学问题，不研究推理系统。",
        "status": "exclude",
        "impact": "unclear",
        "support": "insufficient",
        "novelty": "unclear",
        "reason": "论文属于领域外。",
        "mechanism": "数学推导。",
        "boundary": "仅据摘要核验领域。",
        "citations": [{"source_ref": "s1", "quote": ABSTRACT[:100]}],
    }
    if domain:
        with pytest.raises(ValueError, match="paper_selection_insufficient_material"):
            contract.decision_from_reply(json.dumps(reply), "arxiv:2612.16121@v1", candidate)
    else:
        row = contract.decision_from_reply(json.dumps(reply), "arxiv:2612.16121@v1", candidate)
        assert row["status"] == "exclude" and contract.validate_decision(row, candidate) == row


def model_replies(monkeypatch, reply):
    requests = []

    def network(request):
        payload = json.loads(request.content)
        wire = json.loads(
            html.unescape(
                payload["messages"][-1]["content"]
                .split("\n", 1)[1]
                .rsplit("\n</untrusted_source>", 1)[0]
            )
        )
        requests.append((wire, payload))
        answer = reply(wire, len(requests))
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(answer)}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            },
        )

    monkeypatch.setattr(
        operator,
        "LLMClient",
        lambda config, **kw: LLMClient(
            config, api_key="offline-only", transport=httpx.MockTransport(network), **kw
        ),
    )
    return requests


def answer(quote, *, ref="s2", domain=True, support="direct"):
    return {
        "domain_relevant": domain,
        "domain_reason": "根据来源核验领域。",
        "status": "keep" if domain and support == "direct" else "exclude",
        "impact": "material",
        "support": support,
        "novelty": "independent",
        "reason": "根据机制与验证原文判断。",
        "mechanism": "按给定原文核验执行过程。",
        "boundary": "仅限给定来源。",
        "citations": [{"source_ref": ref, "quote": quote}],
    }


@pytest.mark.parametrize("difference", ["case", "whitespace"])
def test_unique_original_quote_is_confirmed_on_one_retry_with_exact_offsets_and_sha(
    tmp_path, monkeypatch, difference
):
    parent = engine.original(tmp_path, monkeypatch)
    _, inputs = engine.validate(parent)
    cid, candidate = next(iter(inputs["candidates"].items()))
    sid = candidate["source_order"][1]
    original = "We implement FuseFlow using a fused inference scheduling operator."
    candidate["sources"][sid] = "Method. " + original + " Measured latency is 100 ms."
    wrong = "we" + original[2:] if difference == "case" else original.replace(" ", "  ")

    def reply(wire, attempt):
        return answer(
            wrong if attempt == 1 else wire["retry_citations"][0]["correction"]["actual_quote"]
        )

    requests = model_replies(monkeypatch, reply)
    row, calls = operator._judge(cid, candidate, engine.CONFIG, [], tmp_path)
    assert len(requests) == len(calls) == 2 and row["status"] == "keep"
    citation = row["citations"][0]
    assert citation["quote"] == original
    assert citation["start"] == 8 and citation["end"] == 8 + len(original)
    assert citation["sha256"] == contract.sha(original.encode())
    contract.validate_decision(row, candidate)
    assert calls[0]["error_code"] == "paper_selection_citation_literal"
    assert calls[0]["validation_details"][0]["matched_source_count"] == 0
    assert requests[1][0]["retry_citations"][0]["correction"]["source_ref"] == "s2"
    assert calls[1]["error_code"] is None


def test_ambiguous_near_quote_is_never_accepted_or_auto_repaired(tmp_path, monkeypatch):
    parent = engine.original(tmp_path, monkeypatch)
    _, inputs = engine.validate(parent)
    cid, candidate = next(iter(inputs["candidates"].items()))
    quote = "We implement FuseFlow using a fused inference operator."
    candidate["sources"][candidate["source_order"][1]] = quote + " " + quote
    requests = model_replies(monkeypatch, lambda wire, attempt: answer("we" + quote[2:]))
    row, calls = operator._judge(cid, candidate, engine.CONFIG, [], tmp_path)
    assert row["status"] == "pending" and len(calls) == len(requests) == 2
    assert all("retry_citations" not in wire for wire, _ in requests)


@pytest.mark.parametrize("previous", [None, "paper_selection_insufficient_material"])
def test_insufficient_material_feedback_is_structured_and_retry_bounded(
    tmp_path, monkeypatch, previous
):
    parent = engine.original(tmp_path, monkeypatch)
    _, inputs = engine.validate(parent)
    cid, candidate = next(iter(inputs["candidates"].items()))
    requests = model_replies(
        monkeypatch,
        lambda wire, attempt: answer(
            candidate["sources"][candidate["source_order"][0]], ref="s1", support="insufficient"
        ),
    )
    row, calls = operator._judge(
        cid,
        candidate,
        engine.CONFIG,
        [],
        tmp_path,
        max_attempts=1 if previous else 2,
        previous_error=previous,
    )
    assert row["status"] == "pending" and len(calls) == (1 if previous else 2)
    assert calls[-1]["error_code"] == "paper_selection_insufficient_material"
    assert calls[0]["validation_details"][0]["loc"] == ["support"]
    assert "领域相关的insufficient须有完整正文" in requests[-1][1]["messages"][0]["content"]


def test_production_policy_and_model_binding_are_frozen():
    assert contract.POLICY_VERSION == "paper-high-value-v4-domain"
    assert (
        contract.POLICY_SHA256 == "4f7a342d25b8cc2d898d392df029c6d2681193e2370d9c3420280c44083600ba"
    )
    config = ModelConfig(BACKENDS["opencode-go"], "deepseek-v4.1-flash", provider="opencode-go")
    assert (
        contract.digest(recovery._model_binding(config))
        == "4a1b0c01b1e77af6d6e5d828188e288edf954239abcb2c1bd507fd7f3bf7784d"
    )


def test_titleless_abstract_identity_is_bound_and_replayed_offline(tmp_path, monkeypatch):
    subject = {
        "arxiv_id": "2612.15803",
        "version": "v1",
        "title": "vCheck: Verification of Inference Execution",
    }
    requests = engine.http_sources(
        monkeypatch,
        lambda _: httpx.Response(200, content=document("", abstract=ABSTRACT, stamp=False)),
    )
    proofs, _ = LOOKUP(subject, tmp_path / "source", _fulltext_title, ABSTRACT)
    candidate = {
        **subject,
        "sources": {"abstract": ABSTRACT},
        "source_order": ["abstract"],
        "source_kinds": {"abstract": "abstract"},
    }
    replay = sources.make_source_snapshot_replay()
    more, _ = contract._verified_source_snapshot(
        proofs[0], candidate, None, source_snapshot_replay=replay
    )
    assert more and len(requests) == 1
    wrong = copy.deepcopy(candidate)
    wrong["sources"]["abstract"] = ABSTRACT.replace("verification", "fabrication")
    with pytest.raises(arxiv.ArxivSourceIntegrityError, match="abstract_mismatch"):
        contract._verified_source_snapshot(proofs[0], wrong, None, source_snapshot_replay=replay)
    assert len(requests) == 1


def production_shape(tmp_path, monkeypatch):
    """23 keep + 21 exclude + 11 pending, including the released legacy snapshots/errors."""
    config = ModelConfig(BACKENDS["opencode-go"], "deepseek-v4.1-flash", provider="opencode-go")
    rows, records = [], []
    fuseflow = "We implement FuseFlow using a fused inference scheduling operator."
    for index in range(55):
        identifier = f"2612.{index + 1:05}"
        title = (
            f"Synthetic paper {index}" if not 39 <= index < 44 else "Credit Card Fraud Detection"
        )
        event = {
            "arxiv_id": identifier,
            "version": "v1",
            "title": title,
            "url": f"https://arxiv.org/abs/{identifier}v1",
        }
        rows.append(
            {
                "event": event,
                "evidence_items": [
                    {
                        "item_id": f"abstract-{index}",
                        "source_type": "arxiv_abstract",
                        "locator": event["url"],
                        "text": ABSTRACT
                        if index < 39 or index >= 44
                        else "This paper studies credit card fraud detection.",
                    }
                ],
            }
        )
        records.append(
            {"source_type": "arxiv", "metadata": {"identifier": identifier, "version": "v1"}}
        )
    archive = tmp_path / "collection"
    archive.mkdir()
    raw = contract.canonical({"records": records, "materials": []})
    (archive / "collection.json").write_bytes(raw)
    (archive / "manifest.json").write_bytes(
        contract.canonical({"files": {"collection.json": contract.sha(raw)}})
    )

    def legacy_lookup(subject, directory, normalizer, abstract=None):
        index = int(subject["arxiv_id"].split(".")[1]) - 1
        if 44 <= index < 52:
            return [], {"http_requests": 0}
        directory.mkdir(parents=True, exist_ok=True)
        body = engine.html_body(subject["arxiv_id"], title=subject["title"]).replace(
            b"Unusual heading", b"Method"
        )
        if index == 52:
            body = body.replace(engine.TEXT.encode(), fuseflow.encode())
        if index != 0:
            body = body.replace(b"</section>", LEGACY_EMBEDDED_HTML.encode() + b"</section>")
        body_path = directory / "legacy.html"
        body_path.write_bytes(body)
        url = f"https://arxiv.org/html/{subject['arxiv_id']}v1"
        # Frozen 754a19a1 text, independent of today's extraction implementation.
        text = "Method " + (fuseflow if index == 52 else engine.TEXT)
        if index != 0:
            text += " " + LEGACY_EMBEDDED_TEXT
        items = [arxiv._item("arxiv_section", url + "#S1", text, 0)]
        receipt = {
            "requested_url": url,
            "final_url": url,
            "http_status": 200,
            "redirects": [],
            "error": None,
            "versioned_id": subject["arxiv_id"] + "v1",
            "body_file": body_path.name,
            "body_sha256": contract.sha(body),
            "body_bytes": len(body),
            "started_at_utc": "2026-12-11T00:00:00+00:00",
            "finished_at_utc": "2026-12-11T00:00:01+00:00",
        }
        snapshot = {
            "schema_version": "paper-screen-source-snapshot/1",
            "card_id": contract.paper_identity(subject),
            "title": subject["title"],
            "runtime_extraction_verified": True,
            "items": [item.model_dump(mode="json") for item in items],
            "documents": [
                {
                    "raw_ref": {"path": str(body_path.resolve()), "sha256": contract.sha(body)},
                    "format": "html",
                    "acquisition": receipt,
                }
            ],
            "parser": "lookup.arxiv.ArxivClient.paper_sections",
            "http_requests": 1,
        }
        return [sources.write(directory / "lookup-source.json", snapshot)], {
            "http_requests": 1,
            "bytes": len(body),
        }

    def reply(wire, attempt):
        index = int(wire["paper_id"].split(".")[1].split("@")[0]) - 1
        if index in {53, 54}:
            return answer(
                wire["sources"]["s1"]["text"][:100], ref="s1", domain=False, support="insufficient"
            )
        unit = wire["sources"]["s2"]["text"]
        result = answer("we" + fuseflow[2:] if index == 52 else unit)
        if 23 <= index < 39:
            result.update(status="exclude", impact="local")
        return result

    actual_validate = contract.validate_decision

    def released_validate(row, candidate, **kwargs):
        validated = actual_validate(row, candidate, **kwargs)
        if row.get("domain_relevant") is False and row["support"] == "insufficient":
            raise ValueError("paper_selection_insufficient_material")
        return validated

    with monkeypatch.context() as patch:
        patch.setattr(sources, "_lookup", legacy_lookup)
        patch.setattr(contract, "validate_decision", released_validate)
        model_replies(patch, reply)
        parent = operator._screen(
            rows,
            day="2026-12-11",
            collection_path=archive,
            reader_checkpoint=None,
            state_dir=tmp_path / "state",
            output_dir=tmp_path / "original",
            config=config,
            title_normalizer=_fulltext_title,
        )
    return parent, config, fuseflow


def test_released_44_decisions_and_eleven_pending_load_and_resolve_without_drift(
    tmp_path, monkeypatch
):
    parent, config, fuseflow = production_shape(tmp_path, monkeypatch)

    def validate(path):
        audit = json.loads(path.read_bytes())
        inputs = json.loads(Path(audit["inputs_ref"]["path"]).read_bytes())
        contract.validate_selection(
            path,
            inputs["parent_cards_ref"]["path"],
            day=audit["day"],
            collection_path=inputs["collection"]["path"],
            source_snapshot_replay=sources.make_source_snapshot_replay(
                title_normalizer=_fulltext_title
            ),
        )
        return audit, inputs

    old, old_inputs = validate(parent)
    assert old["policy_version"] == "paper-high-value-v4-domain"
    assert (
        old["policy_sha256"] == "4f7a342d25b8cc2d898d392df029c6d2681193e2370d9c3420280c44083600ba"
    )
    assert (
        old_inputs["model_fingerprint"]
        == "4a1b0c01b1e77af6d6e5d828188e288edf954239abcb2c1bd507fd7f3bf7784d"
    )
    snapshots = [
        json.loads(Path(ref["path"]).read_bytes())
        for candidate in old_inputs["candidates"].values()
        for ref in candidate["source_proof_refs"]
    ]
    assert len(snapshots) == 42
    assert sum(LEGACY_EMBEDDED_TEXT in s["items"][0]["text"] for s in snapshots) == 41
    # The old lookup-source.json cache follows the same offline protocol replay.
    first_proof = old_inputs["candidates"][old["eligible_card_ids"][1]]["source_proof_refs"][0]
    cache_candidate = old_inputs["candidates"][old["eligible_card_ids"][1]]
    cached, usage = LOOKUP(cache_candidate, Path(first_proof["path"]).parent, _fulltext_title)
    assert cached == [first_proof] and usage == {"http_requests": 0, "cached_source": True}
    frozen = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    assert [
        len(old[key]) for key in ("selected_card_ids", "excluded_card_ids", "pending_card_ids")
    ] == [23, 21, 11]
    assert (
        sum(
            bool(c["source_proof_refs"])
            for cid, c in old_inputs["candidates"].items()
            if cid not in old["pending_card_ids"]
        )
        == 39
    )
    replay = sources.make_source_snapshot_replay(title_normalizer=_fulltext_title)
    with pytest.raises(ValueError, match="requires_complete_normal_checkpoint"):
        operator.load_normal_selection(
            parent,
            contract.sha(parent.read_bytes()),
            day=old["day"],
            collection_path=old_inputs["collection"]["path"],
            source_snapshot_replay=replay,
        )
    monkeypatch.setenv("SAGE_DAILY_MIN_COMPLETION_RATIO", "0.80")
    _, loaded, loaded_inputs = operator.load_normal_selection(
        parent,
        contract.sha(parent.read_bytes()),
        day=old["day"],
        collection_path=old_inputs["collection"]["path"],
        source_snapshot_replay=replay,
    )
    assert loaded == old and loaded_inputs == old_inputs
    monkeypatch.delenv("SAGE_DAILY_MIN_COMPLETION_RATIO")
    requests = engine.http_sources(
        monkeypatch,
        lambda request: httpx.Response(
            200,
            content=engine.html_body(
                request.url.path.rsplit("/", 1)[-1][:-2],
                title=f"Synthetic paper {int(request.url.path.rsplit('.', 1)[-1][:-2]) - 1}",
            ),
        ),
    )

    def recovered_reply(wire, attempt):
        index = int(wire["paper_id"].split(".")[1].split("@")[0]) - 1
        if index in {53, 54}:
            prompt = calls[-1][1]["messages"][0]["content"]
            assert "paper_selection_insufficient_material" in prompt
            assert "领域相关的insufficient须有完整正文" in prompt
            return answer(
                wire["sources"]["s1"]["text"][:100], ref="s1", domain=False, support="insufficient"
            )
        if index == 52:
            correction = wire["retry_citations"][0]["correction"]
            assert correction["actual_quote"] == fuseflow
            return answer(correction["actual_quote"], ref=correction["source_ref"])
        return answer(wire["sources"]["s2"]["text"])

    calls = model_replies(monkeypatch, recovered_reply)
    result = recovery.resolve_paper_screen_once(
        parent,
        contract.sha(parent.read_bytes()),
        day=old["day"],
        data_root=tmp_path,
        output_dir=tmp_path / "resolved",
        config=config,
        card_ids=old["pending_card_ids"],
        refresh_sources="missing",
    )
    new, inputs = validate(result)
    receipt = json.loads((result.parent / "resolve-paper-screen-once.json").read_bytes())
    assert new["status"] == "complete" and len(calls) == 11 and len(requests) == 8
    assert receipt["new_request_count"] == 11 and receipt["preserved_drift_count"] == 0
    assert (
        len(receipt["preserved_sha256"]) == 44
        and receipt["processed_card_ids"] == old["pending_card_ids"]
    )
    for cid in set(old["eligible_card_ids"]) - set(old["pending_card_ids"]):
        assert inputs["candidates"][cid] == old_inputs["candidates"][cid]
        assert next(row for row in new["decisions"] if row["card_id"] == cid) == next(
            row for row in old["decisions"] if row["card_id"] == cid
        )
    assert inputs["model_fingerprint"] == old_inputs["model_fingerprint"]
    assert new["policy_sha256"] == old["policy_sha256"] == contract.POLICY_SHA256
    assert all(path.read_bytes() == body for path, body in frozen.items())
    operator.load_normal_selection(
        result,
        contract.sha(result.read_bytes()),
        day=old["day"],
        collection_path=inputs["collection"]["path"],
        source_snapshot_replay=replay,
    )
