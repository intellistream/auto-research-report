"""Strict abstract parsing with official TeX-to-Unicode display equivalents."""

from html import escape

import pytest

from sage_vllm_daily.collectors.arxiv_abs import parse_arxiv_abs

IDENTIFIER = "2612.02898"


def page(*, title="Serving study", heading=None, abstract="Study.", shown=None):
    heading = title if heading is None else heading
    shown = abstract if shown is None else shown
    return (
        f"<html><title>[{IDENTIFIER}v1] {escape(heading)}</title>"
        f'<meta property="og:url" content="https://arxiv.org/abs/{IDENTIFIER}v1">'
        f'<meta name="citation_arxiv_id" content="{IDENTIFIER}">'
        f'<meta name="citation_title" content="{escape(title, quote=True)}">'
        f'<meta name="citation_abstract" content="{escape(abstract, quote=True)}">'
        '<meta name="citation_author" content="Example Author">'
        f'<h1 class="title">Title: {escape(heading)}</h1>'
        f'<blockquote class="abstract">Abstract: {escape(shown)}</blockquote>'
        '<td class="subjects"><span class="primary-subject">Computing (cs.DC)</span></td>'
        '<div class="submission-history">[v1] Tue, 1 Dec 2026 23:37:33 UTC</div>'
        f'<a href="/pdf/{IDENTIFIER}v1">PDF</a></html>'
    ).encode()


@pytest.mark.parametrize(
    "fields",
    [
        {"title": r"$\mu$Smith", "heading": "$μ$Smith"},
        {"abstract": r"$\beta$-H\"{o}lder activation.", "shown": "$\\beta$-Hölder activation."},
    ],
    ids=["mu-title", "umlaut-abstract"],
)
def test_official_display_equivalents_preserve_original_metadata(fields):
    result = parse_arxiv_abs(page(**fields), IDENTIFIER, "v1", html_parser_version=2)
    assert result.title == fields.get("title", "Serving study")
    assert result.abstract == fields.get("abstract", "Study.")
    assert result.arxiv_id == IDENTIFIER and result.version == "v1"
    assert result.categories == ("cs.DC",)


@pytest.mark.parametrize(
    "fields",
    [
        {"title": r"$\mu$Smith", "heading": "$μ$Smith"},
        {"abstract": r"H\"{o}lder.", "shown": "Hölder."},
    ],
)
def test_legacy_parser_keeps_exact_text_contract(fields):
    with pytest.raises(ValueError, match="visible text and metadata disagree"):
        parse_arxiv_abs(page(**fields), IDENTIFIER, "v1")


@pytest.mark.parametrize(
    "fields",
    [
        {"title": r"$\mu$Smith", "heading": "$u$Smith"},
        {"title": r"$\mug$Smith", "heading": "$μg$Smith"},
        {"title": r"$\mu$ Smith", "heading": "$μ$Smith"},
        {"abstract": r"H\"{o}lder at 2 ms.", "shown": "Hölder at 3 ms."},
        {"abstract": r"H\"{o}lder.", "shown": "Hòlder."},
        {"abstract": r"H\"{o}lder.", "shown": "Holder."},
        {"abstract": r"$\mu=1$.", "shown": "$μ=-1$."},
        {"abstract": r"$\mu<1$.", "shown": "$μ>1$."},
    ],
)
def test_rendering_equivalence_cannot_hide_changed_scientific_text(fields):
    with pytest.raises(ValueError, match="visible text and metadata disagree"):
        parse_arxiv_abs(page(**fields), IDENTIFIER, "v1", html_parser_version=2)


def test_rendering_equivalence_does_not_relax_identity_or_history():
    body = page(title=r"$\mu$Smith", heading="$μ$Smith")
    with pytest.raises(ValueError, match="identity differs"):
        parse_arxiv_abs(body, "2612.02751", "v1", html_parser_version=2)
    with pytest.raises(ValueError, match="version-history timestamps"):
        parse_arxiv_abs(
            body.replace(b"[v1] Tue,", b"[v2] Tue,"),
            IDENTIFIER,
            "v1",
            html_parser_version=2,
        )
