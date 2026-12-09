"""Minimal LaTeXML table shapes; no runtime archive or paper-specific fixture."""

import pytest

from sage_vllm_daily.lookup import arxiv

URL = "https://arxiv.org/html/2612.00001v1"


def tables(html):
    return list(arxiv._tables(arxiv._HTML(html).root, URL))


def span_row(*cells, header=False):
    kind = "ltx_td ltx_th ltx_th_column" if header else "ltx_td"
    return (
        '<span class="ltx_tr">'
        + "".join(f'<span class="{kind}">{cell}</span>' for cell in cells)
        + "</span>"
    )


def span_table(rows, *, number="2", anchor="S6.T2"):
    return (
        f'<figure id="{anchor}" class="ltx_table">'
        f"<figcaption>Table {number}: Synthetic measured results.</figcaption>"
        '<div class="ltx_flex_figure"><p><span class="ltx_text">'
        '<span class="ltx_tabular ltx_guessed_headers">'
        + rows
        + "</span></span></p></div></figure>"
    )


def test_explicit_span_header_body_preserve_real_columns_and_anchor():
    html = span_table(
        '<span class="ltx_thead">'
        + span_row("Configuration", "Req/s", "TTFT p50 (s)", "Peak (MiB)", header=True)
        + '</span><span class="ltx_tbody">'
        + span_row("Candidate", "0.135", "3", "3,919")
        + span_row("Baseline", "0.144", "362", "5,691")
        + "</span>"
    )
    assert tables(html) == [
        (
            URL + "#T2",
            "Table 2\nTable 2: Synthetic measured results.\n"
            f"HTML anchor: {URL}#S6.T2\n"
            "Configuration | Req/s | TTFT p50 (s) | Peak (MiB)\n"
            "Candidate | 0.135 | 3 | 3,919\nBaseline | 0.144 | 362 | 5,691",
        )
    ]


def test_span_capacity_column_and_percentage_do_not_change_units_or_cells():
    html = span_table(
        span_row("Cap", "Configuration", "Req/s", "TTFT≤10 s", "s/token", header=True)
        + span_row("2 GiB", "Candidate", "0.051", "1%", "0.48")
        + span_row("3 GiB", "Baseline", "0.055", "3%", "0.07"),
        number="3",
        anchor="S6.T3",
    )
    locator, text = tables(html)[0]
    assert locator == URL + "#T3"
    assert "Cap | Configuration | Req/s | TTFT≤10 s | s/token" in text
    assert "2 GiB | Candidate | 0.051 | 1% | 0.48" in text
    assert "3 GiB | Baseline | 0.055 | 3% | 0.07" in text


def test_span_rowspan_colspan_attributes_are_preserved_without_invention():
    html = span_table(
        '<span class="ltx_tr"><span class="ltx_td" rowspan="2">Model-A</span>'
        '<span class="ltx_td" colspan="2">Results</span></span>'
        + span_row("Latency (ms)", "Decode (tok/s)")
        + span_row("3.5", "6.5")
    )
    assert "Model-A [rowspan=2] | Results [colspan=2]" in tables(html)[0][1]


@pytest.mark.parametrize(
    "html",
    [
        '<span class="ltx_tabular">' + span_row("x", "3") + "</span>",
        '<figure class="ltx_equation"><span class="ltx_tabular">'
        + span_row("x", "3")
        + "</span></figure>",
        '<figure class="ltx_table"><figcaption>Unnumbered results</figcaption>'
        '<span class="ltx_tabular">' + span_row("x", "3") + "</span></figure>",
        '<figure class="ltx_table" id="S6.T2"><figcaption>Table 2: Results.</figcaption>'
        + span_row("x", "3")
        + "</figure>",
        '<span class="ltx_tabular"><figcaption>Table 2: Results.</figcaption>'
        + span_row("x", "3")
        + "</span>",
    ],
)
def test_arbitrary_spans_and_unlabelled_layout_grids_do_not_become_tables(html):
    assert tables(html) == []


@pytest.mark.parametrize("nested", ["span", "table"])
def test_nested_grid_rows_are_not_repeated_as_outer_rows(nested):
    inner = (
        '<span class="ltx_tabular">' + span_row("Nested", "999") + "</span>"
        if nested == "span"
        else "<table><tr><td>Nested</td><td>999</td></tr></table>"
    )
    html = span_table(span_row("Method", "Latency (ms)") + span_row(inner, "3"))
    entries = tables(html)
    assert len(entries) == 1
    lines = entries[0][1].splitlines()
    assert len(lines) == 5  # Label, caption, anchor, header, one outer data row.
    assert lines[-1] == "Nested999 | 3"  # Existing _text behaviour stays unchanged.
    assert "Nested | 999" not in lines


def test_duplicate_number_across_native_and_span_tables_keeps_both():
    html = span_table(span_row("x", "3")) + (
        '<figure class="ltx_table" id="S7.T2"><figcaption>Table 2: Other.</figcaption>'
        "<table><tr><td>x</td><td>4</td></tr></table></figure>"
    )
    items = tables(html)
    assert len(items) == 2 and items[0][0] != items[1][0]
    assert "x | 3" in items[0][1] and "x | 4" in items[1][1]


def test_native_table_and_dotted_number_contract_are_unchanged():
    html = (
        '<section id="A1"><figure class="ltx_table" id="A1.T1">'
        "<figcaption>Table A.1: Native results.</figcaption>"
        '<table><thead><tr><th rowspan="2">Method</th><th>Latency (ms)</th></tr></thead>'
        "<tbody><tr><td>Patch</td><td>3.5</td></tr></tbody></table></figure></section>"
    )
    assert tables(html) == [
        (
            URL + "#TA.1",
            f"Table A.1\nTable A.1: Native results.\nHTML anchor: {URL}#A1.T1\n"
            "Method [rowspan=2] | Latency (ms)\nPatch | 3.5",
        )
    ]
