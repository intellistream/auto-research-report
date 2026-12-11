"""Synthetic fixed-version HTML/PDF regressions; no production paper fixtures."""

import io
import json

import pytest
from test_source_review_recovery import NOW, card, sha

from sage_vllm_daily.lookup import arxiv
from sage_vllm_daily.orchestration import source_review as recovery


def archive(tmp_path, item, body, *, pdf=False, fragments=None):
    name = "synthetic.pdf" if pdf else "synthetic.html"
    url = f"https://arxiv.org/{'pdf' if pdf else 'html'}/{item.event.arxiv_id}v1"
    (tmp_path / name).write_bytes(body)
    receipt = [
        {
            "requested_url": url,
            "final_url": url,
            "versioned_id": item.event.arxiv_id + "v1",
            "http_status": 200,
            "redirects": [],
            "error": None,
            "body_file": name,
            "body_sha256": sha(body),
            "body_bytes": len(body),
            "started_at_utc": NOW.isoformat(),
            "finished_at_utc": NOW.isoformat(),
        }
    ]
    raw = json.dumps(receipt).encode()
    (tmp_path / "http.json").write_bytes(raw)
    return {name: sha(body), "http.json": sha(raw)}, {
        "body": name,
        "http_receipts": "http.json",
        "locators": fragments or ["S1"],
    }


@pytest.mark.parametrize(
    "metadata,rendered",
    [
        (
            "Linear: Exact Inference from Measurement",
            "<span>Linear:<br></span>Exact Inference<br>from Measurement",
        ),
        ("Memory-Compute Trade-off", "Memory–Compute Trade-off"),
        (r"$\mu$Smith: Specialized Engines", "µSmith: Specialized Engines"),
        ("JS$^2$: A System", "JS2: A System"),
    ],
)
def test_same_rendered_title_with_original_source_bytes(tmp_path, metadata, rendered):
    item = card(1)
    item.event.title = metadata
    body = f'<html>arXiv:2612.00001v1<h1>{rendered}</h1><section id="S1"><h2>1 Results</h2><p>Synthetic complete section.</p></section></html>'.encode()
    files, spec = archive(tmp_path, item, body)
    entries, proof = recovery.read_source_supplement(item, tmp_path, files, spec)
    assert len(entries) == 1 and not entries[0].truncated
    assert proof["raw_source_sha256"] == sha(body)
    assert (tmp_path / "synthetic.html").read_bytes() == body


@pytest.mark.parametrize("rendered", ["Different paper", "Synthetic paper 2", "synthetic paper 1"])
def test_typographic_comparison_does_not_ignore_words_numbers_or_case(tmp_path, rendered):
    item = card(1)
    body = f'<html>arXiv:2612.00001v1<h1>{rendered}</h1><section id="S1"><h2>Results</h2><p>Complete.</p></section></html>'.encode()
    files, spec = archive(tmp_path, item, body)
    with pytest.raises(recovery.SourceReviewError, match="title differs"):
        recovery.read_source_supplement(item, tmp_path, files, spec)


def table(label, anchor):
    return f'<figure class="ltx_table" id="{anchor}"><figcaption>Table {label}: synthetic results</figcaption><table><tr><td>100</td></tr></table></figure>'


def test_dotted_appendix_labels_do_not_collide_with_main_tables(monkeypatch):
    root = arxiv._HTML(
        '<section id="S1">'
        + table("1", "S1.T1")
        + '</section><section id="A1">'
        + table("A.1", "A1.T1")
        + table("B.1", "A2.T1")
        + "</section>"
    ).root
    url = "https://arxiv.org/html/2612.00001v1"
    entries = dict(arxiv._tables(root, url))
    assert list(entries) == [url + "#T1", url + "#TA.1", url + "#TB.1"]
    assert arxiv._table_context_locators(root, url, [1]) == {url + "#S1"}
    with arxiv.ArxivClient() as client:
        monkeypatch.setattr(client, "_html", lambda *args: (url, root))
        selected = client.paper_tables("2612.00001", "v1", table_numbers=[1])
    assert [entry.locator for entry in selected] == [url + "#T1"]


def test_duplicate_appendix_labels_keep_unique_locators_and_original_anchors():
    root = arxiv._HTML(table("A.1", "A1.T1") + table("A.1", "A2.T1")).root
    url = "https://arxiv.org/html/2612.00001v1"
    entries = list(arxiv._tables(root, url))
    # Released 77acdb0 retains repeated display labels with unique locators.
    assert [locator for locator, _ in entries] == [url + "#TA.1", url + "#TA.1-2"]
    assert "HTML anchor: " + url + "#A1.T1" in entries[0][1]
    assert "HTML anchor: " + url + "#A2.T1" in entries[1][1]


def pdf_bytes(
    *, version="v1", title="Synthetic paper 1", long_page=False, watermark=True, metadata_title=None
):
    pytest.importorskip("pypdf")
    canvas = pytest.importorskip("reportlab.pdfgen.canvas")
    output = io.BytesIO()
    document = canvas.Canvas(output, invariant=1)
    document.setTitle(metadata_title if metadata_title is not None else title)
    document.drawString(50, 750, title)
    document.saveState()
    document.translate(20, 200)
    document.rotate(90)
    if watermark:
        document.drawString(0, 0, "arXiv:2612.00001" + version)
    document.restoreState()
    document.showPage()
    for index in range(30 if long_page else 1):
        document.drawString(
            30,
            750 - index * 20,
            "Whole synthetic page result " + ("x" * 600 if long_page else "100 ms."),
        )
    document.save()
    return output.getvalue()


def test_pdf_replays_whole_physical_page_and_rotated_version(tmp_path):
    item = card(1)
    body = pdf_bytes()
    files, spec = archive(tmp_path, item, body, pdf=True, fragments=["page=2"])
    entries, proof = recovery.read_source_supplement(item, tmp_path, files, spec)
    assert len(entries) == 1
    assert entries[0].locator == "https://arxiv.org/pdf/2612.00001v1#page=2"
    assert entries[0].text == "Whole synthetic page result 100 ms."
    assert not entries[0].truncated
    assert proof["selected_physical_pages"] == [2]
    assert proof["physical_page_count"] == 2
    assert proof["new_http_requests"] == 0
    assert (tmp_path / "synthetic.pdf").read_bytes() == body


def test_pdf_metadata_cannot_substitute_for_the_first_page_version(tmp_path):
    item = card(1)
    body = pdf_bytes(watermark=False, metadata_title="Synthetic paper 1 arXiv:2612.00001v1")
    files, spec = archive(tmp_path, item, body, pdf=True, fragments=["page=2"])
    with pytest.raises(recovery.SourceReviewError, match="version declaration differs"):
        recovery.read_source_supplement(item, tmp_path, files, spec)


@pytest.mark.parametrize(
    "failure",
    [
        "version",
        "title",
        "missing_page",
        "duplicate_page",
        "not_page",
        "limit",
        "not_pdf",
        "redirect",
    ],
)
def test_pdf_identity_selection_and_context_gates_remain_strict(tmp_path, failure):
    item = card(1)
    body = pdf_bytes(
        version="v2" if failure == "version" else "v1",
        title="Different paper" if failure == "title" else "Synthetic paper 1",
        long_page=failure == "limit",
    )
    if failure == "not_pdf":
        body = b"Not a PDF"
    fragments = {
        "missing_page": ["page=3"],
        "duplicate_page": ["page=2", "page=2"],
        "not_page": ["S2"],
    }.get(failure, ["page=2"])
    files, spec = archive(tmp_path, item, body, pdf=True, fragments=fragments)
    if failure == "redirect":
        receipt = json.loads((tmp_path / "http.json").read_bytes())
        receipt[0]["redirects"] = ["https://arxiv.org/pdf/2612.00001v2"]
        raw = json.dumps(receipt).encode()
        (tmp_path / "http.json").write_bytes(raw)
        files["http.json"] = sha(raw)
    with pytest.raises(recovery.SourceReviewError):
        recovery.read_source_supplement(item, tmp_path, files, spec)
