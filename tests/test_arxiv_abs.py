"""Strict abstract parsing with official TeX-to-Unicode display equivalents."""

from datetime import datetime, timezone
from html import escape

import pytest

from sage_vllm_daily.collectors.arxiv_abs import display_text, parse_arxiv_abs

IDENTIFIER = "2612.02898"
CRYSTAL_TITLE = (
    "Universal crystal structure determination from powder diffraction via deep learning "
    "and a closed-loop agentic framework"
)
# Exact citation_abstract from the archived 2612.11138v1 page (diagnostic appendix A).
CRYSTAL_ABSTRACT = (
    "Determining three-dimensional crystal structures from powder X-ray diffraction (PXRD) "
    "is a longstanding inverse problem in chemistry and materials science, because "
    "one-dimensional projection erases reflection phases and overlaps diffraction peaks. "
    "Existing machine-learning solvers remain chemically fragmented--largely limited to "
    "inorganic lattices or rigid frameworks--and rely on open-loop prediction that leaves "
    "forward diffraction physics untapped. Here we introduce PRISM, a universal "
    "powder-inversion framework spanning flexible organic molecules, inorganic solids and "
    "extended periodic networks across all seven crystal systems and 230 space groups. "
    "PRISM integrates two deep-learning models--a multimodal crystallographic symmetry "
    "predictor and a symmetry-manifold flow-matching crystal generator guided by real-time "
    "forward diffraction--within a closed-loop agent that interprets diffraction residuals "
    "to revise symmetry hypotheses, resample conformations and refine structures. "
    "On a 1,000-crystal benchmark, blind PRISM resolves 53.7% of targets "
    r"within 2 {\AA} packing RMSD in 53 s, rescues misranked symmetries beyond open-loop "
    "generation, responds causally to diffraction cues across pattern distortions and "
    "polymorphs, and reaches 69.3% without retraining when external symmetry is supplied. "
    "On 206 unseen experimental patterns from the Crystallography Open Database, blind "
    "PRISM solves 44.7% of structures--3.8-fold higher than GALLOP-Pawley and 7.1-fold "
    "higher than FOX parallel tempering--reaches up to 50.5% with known space groups and "
    "identifies reliable solutions with 100.0% precision at 10% coverage (95.1% at 20%). "
    "By replacing black-box prediction with verifiable, symmetry-aware physical reasoning, "
    "PRISM provides a rapid, self-auditing platform for pharmaceutical solid-form screening, "
    "functional-material discovery and expert-guided crystallography."
)


@pytest.fixture
def crystal_page():
    """Relevant HTML fields transcribed from the same archived fixed-version page."""
    shown = CRYSTAL_ABSTRACT.replace(
        r"within 2 {\AA} packing RMSD in 53 s", "within 2 Å packing RMSD in 53 s"
    )
    return (
        f"<html><head><title>[2612.11138v1] {CRYSTAL_TITLE}</title>"
        '<meta property="og:url" content="https://arxiv.org/abs/2612.11138v1">'
        '<meta name="citation_arxiv_id" content="2612.11138">'
        f'<meta name="citation_title" content="{CRYSTAL_TITLE}">'
        f'<meta name="citation_abstract" content="{escape(CRYSTAL_ABSTRACT, quote=True)}">'
        '<meta name="citation_author" content="Cai, Wendi">'
        '<meta name="citation_author" content="Mo, Fanyang">'
        '<meta name="citation_date" content="2026/12/07">'
        '<meta name="citation_pdf_url" content="https://arxiv.org/pdf/2612.11138">'
        '</head><body><h1 class="title mathjax"><span class="descriptor">Title:</span>'
        f"{CRYSTAL_TITLE}</h1>"
        '<blockquote class="abstract mathjax"><span class="descriptor">Abstract:</span>'
        f"{escape(shown)}</blockquote>"
        '<td class="subjects"><span class="primary-subject">Chemical Physics (physics.chem-ph)'
        "</span>; Artificial Intelligence (cs.AI); Machine Learning (cs.LG)</td>"
        '<div class="submission-history"><strong>[v1]</strong> '
        "Mon, 7 Dec 2026 13:58:59 UTC (19,283 KB)<br/></div>"
        '<a href="/pdf/2612.11138v1">PDF</a></body></html>'
    ).encode("utf-8")


def test_crystal_angstrom_display_preserves_exact_official_metadata(crystal_page):
    result = parse_arxiv_abs(crystal_page, "2612.11138", "v1", html_parser_version=2)
    assert result.arxiv_id == "2612.11138"
    assert result.version == "v1"
    assert result.title == CRYSTAL_TITLE
    assert result.abstract == CRYSTAL_ABSTRACT
    assert result.authors == ("Cai, Wendi", "Mo, Fanyang")
    assert result.categories == ("physics.chem-ph", "cs.AI", "cs.LG")
    assert result.primary_category == "physics.chem-ph"
    assert (
        result.published == result.updated == datetime(2026, 12, 7, 13, 58, 59, tzinfo=timezone.utc)
    )
    assert result.abs_url == "https://arxiv.org/abs/2612.11138v1"
    assert result.pdf_url == "https://arxiv.org/pdf/2612.11138v1"


def test_legacy_parser_rejects_crystal_angstrom_display_difference(crystal_page):
    with pytest.raises(ValueError, match="visible text and metadata disagree"):
        parse_arxiv_abs(crystal_page, "2612.11138", "v1", html_parser_version=1)


def page(
    *, title="Serving study", heading=None, abstract="Study.", shown=None, identifier=IDENTIFIER
):
    heading = title if heading is None else heading
    shown = abstract if shown is None else shown
    return (
        f"<html><title>[{identifier}v1] {escape(heading)}</title>"
        f'<meta property="og:url" content="https://arxiv.org/abs/{identifier}v1">'
        f'<meta name="citation_arxiv_id" content="{identifier}">'
        f'<meta name="citation_title" content="{escape(title, quote=True)}">'
        f'<meta name="citation_abstract" content="{escape(abstract, quote=True)}">'
        '<meta name="citation_author" content="Example Author">'
        f'<h1 class="title">Title: {escape(heading)}</h1>'
        f'<blockquote class="abstract">Abstract: {escape(shown)}</blockquote>'
        '<td class="subjects"><span class="primary-subject">Computing (cs.DC)</span></td>'
        '<div class="submission-history">[v1] Tue, 1 Dec 2026 23:37:33 UTC</div>'
        f'<a href="/pdf/{identifier}v1">PDF</a></html>'
    ).encode()


# Minimal offline excerpt reproducing all three name differences diagnosed on
# 2612.19070v1; surrounding prose/history are synthetic, not a full page copy.
ACCENT_ABSTRACT = r"Results by P\'erez, Barcel\'o and Marinkovi\'c."
ACCENT_SHOWN = "Results by Pérez, Barceló and Marinković."
ACCENT_TITLE = "Computable Functions not Realized by Transformers without CoT"


@pytest.fixture
def accent_page():
    return page(
        identifier="2612.19070",
        title=ACCENT_TITLE,
        abstract=ACCENT_ABSTRACT,
        shown=ACCENT_SHOWN,
    )


def test_2612_19070_accent_display_preserves_official_metadata(accent_page):
    result = parse_arxiv_abs(accent_page, "2612.19070", "v1", html_parser_version=2)
    assert result.title == ACCENT_TITLE
    assert result.abstract == ACCENT_ABSTRACT
    # Equal to the legacy output when both fields use the original TeX spelling.
    assert result == parse_arxiv_abs(
        page(identifier="2612.19070", title=ACCENT_TITLE, abstract=ACCENT_ABSTRACT),
        "2612.19070",
        "v1",
    )


def test_legacy_parser_rejects_tex_accent_display_difference(accent_page):
    with pytest.raises(ValueError, match="visible text and metadata disagree"):
        parse_arxiv_abs(accent_page, "2612.19070", "v1", html_parser_version=1)


@pytest.mark.parametrize("field", ["title", "abstract"])
@pytest.mark.parametrize("style", ["bare", "argument-braces", "command-braces", "both-braces"])
@pytest.mark.parametrize(
    ("accent", "letter", "shown"),
    [
        ("'", "e", "é"),
        ("`", "a", "à"),
        ("^", "o", "ô"),
        ('"', "u", "ü"),
        ("~", "n", "ñ"),
        ("=", "a", "ā"),
        (".", "z", "ż"),
        ("u", "a", "ă"),
        ("v", "C", "Č"),
        ("H", "o", "ő"),
        ("c", "C", "Ç"),
        ("k", "a", "ą"),
        ("r", "A", "Å"),
    ],
)
def test_common_tex_accents_compare_without_changing_metadata(accent, letter, shown, style, field):
    argument = "{" + letter + "}" if style in {"argument-braces", "both-braces"} else letter
    # Alphabetic TeX commands need a delimiter before an unbraced letter.
    tex = "\\" + accent + (" " if accent.isalpha() else "") + argument
    if style in {"command-braces", "both-braces"}:
        tex = "{" + tex + "}"
    fields = {field: tex, "heading" if field == "title" else "shown": shown}
    result = parse_arxiv_abs(page(**fields), IDENTIFIER, "v1", html_parser_version=2)
    assert getattr(result, field) == tex


@pytest.mark.parametrize(
    ("tex", "shown"),
    [
        (r"\v{c}", "č"),
        (r"{\v{c}}", "č"),
        (r"\'\i", "í"),
        (r"\'{\i}", "í"),
        (r"{\'{\i}}", "í"),
        (r"\"{\i}", "ï"),
        (r"\'{\j}", "j\u0301"),
        (r"\i / {\j}", "ı / ȷ"),
        (r"\'{\^o}", "ố"),
        (r"\'{\^{o}}", "o\u0302\u0301"),
        (r"P\'erez, {Barcel\'o}, Marinkovi\'c", "Pérez, {Barceló}, Marinković"),
        (r"\'{e}", "e\u0301"),
        ("e\u0301", "é"),
    ],
)
def test_dotless_stacked_and_canonical_accents_preserve_original_text(tex, shown):
    result = parse_arxiv_abs(
        page(abstract=tex, shown=shown), IDENTIFIER, "v1", html_parser_version=2
    )
    assert result.abstract == tex


@pytest.mark.parametrize("field", ["title", "abstract"])
@pytest.mark.parametrize(
    ("tex", "shown"),
    [
        (r"\\'e", r"\\'e"),
        (r"\\\\'e", r"\\\\'e"),
        (r"\\c{c}", r"\\c{c}"),
        (r"\\i", r"\\i"),
        (r"\\j", r"\\j"),
        (r"\{\'e}", r"\{é}"),
        (r"{\'e\}", r"{é\}"),
        (r"\{\'e\}", r"\{é\}"),
        (r"{\'{e\}}", r"{\'{e\}}"),
        (r"\{\i}", r"\{ı}"),
        (r"{\j\}", r"{ȷ\}"),
        (r"\\\'e", r"\\é"),
        (r"\\\\\'e", r"\\\\é"),
        (r"\\\c{c}", r"\\ç"),
        (r"\\\\\c{c}", r"\\\\ç"),
        (r"\\\i", r"\\ı"),
        (r"\\\\\i", r"\\\\ı"),
        (r"\\\j", r"\\ȷ"),
        (r"\\\\\j", r"\\\\ȷ"),
        (r"\\{\'e}", r"\\é"),
        (r"\\\'{\^o}", r"\\ố"),
    ],
)
def test_tex_escape_boundaries_preserve_display_and_metadata(tex, shown, field):
    assert display_text(tex) == shown
    fields = {field: tex, "heading" if field == "title" else "shown": shown}
    result = parse_arxiv_abs(page(**fields), IDENTIFIER, "v1", html_parser_version=2)
    assert getattr(result, field) == tex


@pytest.mark.parametrize("field", ["title", "abstract"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("tex", "different"),
    [
        (r"\\'e", r"\é"),
        (r"\\'e", r"\\é"),
        (r"\\c{c}", r"\ç"),
        (r"\\c{c}", r"\\ç"),
        (r"\\i", r"\ı"),
        (r"\\i", r"\\ı"),
        (r"\\j", r"\ȷ"),
        (r"\\j", r"\\ȷ"),
        (r"\\\\'e", r"\\\é"),
        (r"\\\\'e", r"\\\\é"),
        (r"\{\'e}", r"\é"),
        (r"\{\'e}", "é"),
        (r"{\'e\}", "é"),
        (r"{\'e\}", r"{é}"),
        (r"{\'{e\}}", "é"),
        (r"\{\i}", "ı"),
        (r"{\j\}", "ȷ"),
        (r"\\\'e", r"\é"),
        (r"\\\\\'e", r"\\é"),
        (r"\\\c{c}", r"\ç"),
        (r"\\\i", r"\ı"),
        (r"\\\j", r"\ȷ"),
    ],
)
def test_tex_escape_boundaries_do_not_hide_different_text(tex, different, reverse, field):
    metadata, visible = (different, tex) if reverse else (tex, different)
    fields = {field: metadata, "heading" if field == "title" else "shown": visible}
    with pytest.raises(ValueError, match="visible text and metadata disagree"):
        parse_arxiv_abs(page(**fields), IDENTIFIER, "v1", html_parser_version=2)


@pytest.mark.parametrize("field", ["title", "abstract"])
@pytest.mark.parametrize("argument", ["", "{e}", " e"])
@pytest.mark.parametrize(
    "command",
    [
        "cite",
        "code",
        "ref",
        "textbf",
        "vec",
        "vector",
        "kappa",
        "rho",
        "hat",
        "tilde",
        "bar",
        "dot",
        "in",
        "int",
        "cdot",
        "input",
        "jmath",
        "Hbar",
        "ufoo",
        "vfoo",
        "cfoo",
        "rfoo",
    ],
)
def test_non_accent_control_words_stay_literal(command, argument, field):
    tex = "\\" + command + argument
    assert display_text(tex) == tex
    fields = {field: tex, "heading" if field == "title" else "shown": tex[1:]}
    with pytest.raises(ValueError, match="visible text and metadata disagree"):
        parse_arxiv_abs(page(**fields), IDENTIFIER, "v1", html_parser_version=2)


@pytest.mark.parametrize(
    "shown",
    [
        "Pérez reports 3 ms. Barceló confirms the result.",
        "Pérez reports 2 ms. Barceló disputes the result.",
        "Pérez reports 2 ms.",
        "Perez reports 2 ms. Barceló confirms the result.",
    ],
    ids=["changed-number", "changed-word", "deleted-sentence", "missing-accent"],
)
def test_tex_accents_do_not_hide_rewritten_abstracts(shown):
    body = page(abstract=r"P\'erez reports 2 ms. Barcel\'o confirms the result.", shown=shown)
    with pytest.raises(ValueError, match="visible text and metadata disagree"):
        parse_arxiv_abs(body, IDENTIFIER, "v1", html_parser_version=2)


@pytest.mark.parametrize(
    "fields",
    [
        {"title": r"P\'erez study", "heading": "Pérez survey"},
        {"abstract": r"\vector", "shown": "věctor"},
        {"abstract": r"\unknown", "shown": "ŭnknown"},
        {"abstract": r"\Hbar", "shown": "b\u030bar"},
        {"abstract": r"\input", "shown": "ınput"},
        {"abstract": r"\jmath", "shown": "ȷmath"},
        {"abstract": r"\'{ab}", "shown": "áb"},
        {"abstract": r"\'1", "shown": "1\u0301"},
        {"abstract": r"\d{a}", "shown": "ạ"},
        {"abstract": r"{{\'e}}", "shown": "é"},
        {"abstract": r"{P\'erez}", "shown": "Pérez"},
        {"abstract": r"P\'erez study", "shown": "Pérezstudy"},
    ],
)
def test_accent_equivalence_keeps_words_braces_and_unsupported_tex_strict(fields):
    with pytest.raises(ValueError, match="visible text and metadata disagree"):
        parse_arxiv_abs(page(**fields), IDENTIFIER, "v1", html_parser_version=2)


@pytest.mark.parametrize(
    "fields",
    [
        {"title": r"$\mu$Smith", "heading": "$μ$Smith"},
        {"abstract": r"$\beta$-H\"{o}lder activation.", "shown": "$\\beta$-Hölder activation."},
        {
            "abstract": r"within 2 {\AA} packing RMSD in 53 s",
            "shown": "within 2 Å packing RMSD in 53 s",
        },
        {
            "abstract": r"within 2 \AA packing RMSD in 53 s",
            "shown": "within 2 Å packing RMSD in 53 s",
        },
        {
            "abstract": r"within 2 {\AA} packing RMSD in 53 s",
            "shown": "within 2 Å packing RMSD in 53 s",
        },
        {"abstract": "within 2 Å packing RMSD in 53 s", "shown": "within 2 Å packing RMSD in 53 s"},
        {
            "abstract": "within 2 Å packing RMSD in 53 s",
            "shown": r"within 2 \AA packing RMSD in 53 s",
        },
        {"title": r"Packing at 2 \AA.", "heading": "Packing at 2 Å."},
    ],
    ids=[
        "mu-title",
        "umlaut-abstract",
        "angstrom-braced",
        "angstrom-bare",
        "angstrom-sign-display",
        "angstrom-sign-metadata",
        "angstrom-tex-display",
        "angstrom-title-boundary",
    ],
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
        {"abstract": r"within 2 {\AA} packing", "shown": "within 2 Å packing"},
        {"abstract": r"within 2 \AA packing", "shown": "within 2 Å packing"},
        {"abstract": "within 2 Å packing", "shown": "within 2 Å packing"},
    ],
)
def test_legacy_parser_keeps_exact_text_contract(fields):
    with pytest.raises(ValueError, match="visible text and metadata disagree"):
        parse_arxiv_abs(page(**fields), IDENTIFIER, "v1")


@pytest.mark.parametrize("html_parser_version", [1, 2])
@pytest.mark.parametrize(
    "abstract", [r"within 2 {\AA} packing", r"within 2 \AA packing", "within 2 Å packing"]
)
def test_literal_angstrom_metadata_remains_unchanged(abstract, html_parser_version):
    result = parse_arxiv_abs(
        page(abstract=abstract), IDENTIFIER, "v1", html_parser_version=html_parser_version
    )
    assert result.abstract == abstract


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
        {
            "abstract": r"within 2 {\AA} packing RMSD in 53 s",
            "shown": "within 3 Å packing RMSD in 53 s",
        },
        {
            "abstract": r"within 2 {\AA} packing RMSD in 53 s",
            "shown": "within 2 nm packing RMSD in 53 s",
        },
        {
            "abstract": r"within 2 {\AA} packing RMSD in 53 s",
            "shown": "within 2 A packing RMSD in 53 s",
        },
        {
            "abstract": r"within 2 {\AA} packing RMSD in 53 s",
            "shown": "within 2 Å packing RMSD in 54 s",
        },
        {"abstract": r"within 2 {\AA} packing", "shown": "within 2 Å folding"},
        {"abstract": r"within 2 {\AA} packing.", "shown": "within 2 Å packing!"},
        {"abstract": r"within 2 {\AA} packing", "shown": "within 2Å packing"},
        {"abstract": r"within 2 {{\AA}} packing", "shown": "within 2 Å packing"},
        {"abstract": r"within 2 {\AAx} packing", "shown": "within 2 Åx packing"},
        {"abstract": r"within 2 \AAfoo packing", "shown": "within 2 Åfoo packing"},
        {"abstract": r"within 2 {\AAfoo} packing", "shown": "within 2 Åfoo packing"},
        {"abstract": r"within 2 \AAx packing", "shown": "within 2 Åx packing"},
        {"abstract": r"within 2 {\aa} packing", "shown": "within 2 Å packing"},
    ],
)
def test_rendering_equivalence_cannot_hide_changed_scientific_text(fields):
    with pytest.raises(ValueError, match="visible text and metadata disagree"):
        parse_arxiv_abs(page(**fields), IDENTIFIER, "v1", html_parser_version=2)


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        ("Title:</span>Universal", "Title:</span>Different", "visible text and metadata disagree"),
        ("abs/2612.11138v1", "abs/2612.11138v2", "identity differs"),
        ("[2612.11138v1]", "[2612.11138v2]", "page title does not name the requested version"),
        ("/pdf/2612.11138v1", "/pdf/2612.11138v2", "pinned PDF link"),
        ("Chemical Physics (physics.chem-ph)", "Chemical Physics", "incomplete category metadata"),
        ("primary-subject", "secondary-subject", "incomplete category metadata"),
        ("[v1]", "[v2]", "version-history timestamps"),
        ("13:58:59 UTC", "13:58 UTC", "version-history timestamps"),
        (
            "13:58:59 UTC",
            "13:58:59 UTC [v1] Mon, 7 Dec 2026 13:58:59 UTC",
            "Conflicting official submission-history timestamps",
        ),
    ],
    ids=[
        "heading",
        "url-version",
        "title-version",
        "pdf-version",
        "category",
        "primary",
        "history-version",
        "history-time",
        "duplicate-history",
    ],
)
def test_angstrom_equivalence_keeps_other_official_metadata_strict(crystal_page, old, new, error):
    body = crystal_page.replace(old.encode("utf-8"), new.encode("utf-8"))
    assert body != crystal_page
    with pytest.raises(ValueError, match=error):
        parse_arxiv_abs(body, "2612.11138", "v1", html_parser_version=2)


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
