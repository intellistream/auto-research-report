"""Offline full-text evidence checks, including real PDF extraction workers."""

import hashlib
import io
import time

import httpx
import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from sage_vllm_daily.topics import paper_fulltext as fulltext
from sage_vllm_daily.topics.verification import Deadline

PAPER = {
    "arxivId": "2611.12345",
    "baseId": "2611.12345",
    "version": "v3",
    "title": "Cache Reuse for Efficient Inference",
    "url": "https://arxiv.org/abs/2611.12345v3",
    "authors": ["Research Author"],
    "publishedAt": "2026-11-23T00:00:00Z",
    "summary": "Abstract-only evidence must not be substituted for the paper.",
}
PINNED = "2611.12345v3"
INTRODUCTION = (
    "This paper studies request-local workspace reuse and explicit buffer ownership. "
    "A request retains an allocation until completion, then releases it. "
    "The comparison fixes inputs, model settings, and the request sequence. "
) * 4


def html_paper(*, title=PAPER["title"], identity=PINNED, abstract_only=False, close=True):
    body = (
        "<h2>Abstract</h2><p>" + INTRODUCTION + "</p>"
        if abstract_only
        else "<h2>Introduction</h2><p>" + INTRODUCTION + "</p>"
        "<h2>Method and Results</h2><p>The implementation separates lifetime from replay state.</p>"
        "<figure><img alt='Buffer lifetime diagram'><figcaption>Figure 1: Explicit ownership.</figcaption></figure>"
        "<table><caption>Table 1: Controlled settings</caption><tr><th>Mode</th><th>Allocation</th></tr>"
        "<tr><td>Reuse</td><td>Request-local</td></tr></table>"
    )
    return (
        f"<html><head><meta name='citation_title' content='{title}'>"
        f"<link rel='canonical' href='https://arxiv.org/html/{identity}'>"
        "<title>Website title is not the article identity</title></head><body>"
        "<nav>Site navigation to ignore</nav><article class='ltx_document'>"
        f"<h1>{title}</h1><script>IGNORE_THIS_SCRIPT</script><style>IGNORE_STYLE</style>"
        "<nav>IGNORE_INTERNAL_NAV</nav>" + body + ("</article></body></html>" if close else "")
    ).encode()


def pdf_paper(
    *,
    title=PAPER["title"],
    metadata_title=None,
    pages=2,
    blank=False,
    partial_scan=False,
    identity=PINNED,
):
    writer = PdfWriter()
    writer.add_metadata({"/Title": metadata_title or title})
    font = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    for index in range(pages):
        page = writer.add_blank_page(width=612, height=792)
        if blank or (partial_scan and index):
            continue
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        heading = title if not index else "Appendix"
        lines = [
            f"BT /F1 18 Tf 50 750 Td ({heading}) Tj ET",
            f"BT /F1 10 Tf 50 720 Td (arXiv:{identity}) Tj ET",
        ]
        for line in range(12):
            lines.append(
                f"BT /F1 10 Tf 50 {690 - line * 14} Td (Request ownership and workspace reuse preserve buffer lifetime and release boundaries.) Tj ET"
            )
        stream = DecodedStreamObject()
        stream.set_data("\n".join(lines).encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def fetch(handler, *, paper=None, deadline=None, **client_options):
    with httpx.Client(transport=httpx.MockTransport(handler), **client_options) as client:
        return fulltext.fetch_full_text(client, paper or PAPER, deadline or Deadline(30))


def pdf_fallback(raw):
    def handler(request):
        return (
            httpx.Response(404)
            if "/html/" in request.url.path
            else httpx.Response(200, content=raw, headers={"Content-Type": "application/pdf"})
        )

    return handler


def test_html_is_complete_version_pinned_and_keeps_sections_tables_and_captions():
    raw = html_paper()
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=raw, headers={"Content-Type": "text/html"})

    result = fetch(handler)
    text = "\n\n".join(block["text"] for block in result["blocks"])
    assert result["status"] == "available" and result["coverage"] == "complete"
    assert result["identityVerified"] and result["textComplete"]
    assert result["readStatus"] == "not_read"
    assert result["format"] == "html"
    assert [str(request.url) for request in requests] == [f"https://arxiv.org/html/{PINNED}"]
    assert result["canonicalUrl"] == result["url"] == str(requests[0].url)
    assert result["rawSha256"] == result["sha256"] == hashlib.sha256(raw).hexdigest()
    assert result["rawBytes"] == len(raw)
    assert result["textSha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert "Figure 1: Explicit ownership." in text and "Table 1: Controlled settings" in text
    assert "Reuse | Request-local" in text
    assert "IGNORE" not in text and "Site navigation" not in text
    assert {block["section"] for block in result["blocks"]} >= {"Title", "Introduction"}
    assert all(block["page"] is None and block["id"] for block in result["blocks"])
    assert result["visualLimitations"]
    assert PAPER["summary"] not in text


def test_request_does_not_inherit_credentials_cookies_or_untrusted_paper_url():
    calls = []

    def handler(request):
        calls.append(request)
        assert request.url.host == "arxiv.org" and request.url.scheme == "https"
        assert "authorization" not in request.headers and "cookie" not in request.headers
        return httpx.Response(200, content=html_paper())

    result = fetch(
        handler,
        paper={**PAPER, "url": "http://127.0.0.1/private"},
        headers={"Authorization": "Bearer must-not-leak"},
        auth=("private", "password"),
        cookies={"session": "must-not-leak"},
        follow_redirects=True,
    )
    assert result["status"] == "available" and len(calls) == 1


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"arxivId": "https://private.invalid/paper"}, "invalid_arxiv_identity"),
        ({"version": None}, "version_required"),
        ({"version": "v0"}, "invalid_arxiv_version"),
        ({"arxivId": PINNED, "version": "v2"}, "conflicting_arxiv_version"),
        ({"baseId": "2611.99999"}, "conflicting_arxiv_identity"),
    ],
)
def test_invalid_or_unpinned_identity_never_sends_http(changes, reason):
    def forbidden(request):
        pytest.fail("Invalid identifiers must be rejected before network access")

    result = fetch(forbidden, paper={**PAPER, **changes})
    assert result["status"] == "unavailable" and result["failureReason"] == reason


def test_explicit_version_embedded_in_arxiv_id_and_legacy_category_are_supported():
    paper = {**PAPER, "arxivId": "cs/9901001v2", "baseId": "cs/9901001", "version": None}
    result = fetch(
        lambda request: httpx.Response(200, content=html_paper(identity="cs/9901001v2")),
        paper=paper,
    )
    assert result["status"] == "available"
    assert result["url"] == "https://arxiv.org/html/cs/9901001v2"


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.invalid/paper",
        "http://arxiv.org/html/2611.12345v3",
        "https://127.0.0.1/html/2611.12345v3",
        "https://arxiv.org/html/2611.12345v1",
        "https://arxiv.org:bad/html/2611.12345v3",
        "https://arxiv.org/abs/2611.12345v3",
    ],
)
def test_external_insecure_wrong_version_or_abstract_redirect_is_not_followed(location):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={"Location": location})

    result = fetch(handler, follow_redirects=True)
    assert result["status"] == "unavailable" and result["failureReason"] == "unsafe_redirect"
    assert calls == [f"https://arxiv.org/html/{PINNED}"]


def test_same_identity_https_redirect_is_bounded_and_recorded():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return (
            httpx.Response(302, headers={"Location": request.url.path + "/"})
            if len(calls) == 1
            else httpx.Response(200, content=html_paper())
        )

    result = fetch(handler)
    assert result["status"] == "available" and len(calls) == 2
    assert result["resolvedUrl"] == f"https://arxiv.org/html/{PINNED}/"


@pytest.mark.parametrize(
    "raw,reason",
    [
        (html_paper(title="An Entirely Different Scientific Paper"), "title_mismatch"),
        (html_paper(identity="2611.12345v1"), "document_identity_mismatch"),
    ],
)
def test_wrong_document_title_or_version_cannot_be_hidden_by_pdf_fallback(raw, reason):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, content=raw)

    result = fetch(handler)
    assert result["status"] == "unavailable" and not result["identityVerified"]
    assert result["failureReason"] == reason and len(calls) == 1


def test_full_document_id_and_version_verify_when_title_is_unavailable():
    raw = (
        html_paper()
        .decode()
        .replace(f"<meta name='citation_title' content='{PAPER['title']}'>", "")
    )
    raw = raw.replace("<title>Website title is not the article identity</title>", "").replace(
        f"<h1>{PAPER['title']}</h1>", ""
    )
    result = fetch(lambda request: httpx.Response(200, content=raw.encode()))
    assert result["status"] == "available"
    assert result["identity"]["method"] == "arxiv_id_and_version"


@pytest.mark.parametrize(
    "raw",
    [
        html_paper(abstract_only=True),
        html_paper(close=False),
        html_paper().replace(b"</article>", b""),
        html_paper(abstract_only=True).replace(b"<h2>Abstract</h2>", b""),
    ],
)
def test_abstract_only_or_truncated_html_remains_partial_when_pdf_is_missing(raw):
    result = fetch(
        lambda request: httpx.Response(200, content=raw)
        if "/html/" in request.url.path
        else httpx.Response(404)
    )
    assert result["status"] == "unavailable" and result["coverage"] == "partial"
    assert not result["textComplete"] and result["readStatus"] == "not_read"
    assert result["blocks"] and result["textSha256"]
    assert result["failureReason"].startswith("html_")


def test_missing_html_falls_back_to_real_pdf_text_with_page_provenance():
    raw = pdf_paper()
    result = fetch(pdf_fallback(raw))
    assert result["status"] == "available" and result["format"] == "pdf"
    assert result["coverage"] == "complete" and result["identityVerified"]
    assert result["rawSha256"] == hashlib.sha256(raw).hexdigest()
    assert result["url"] == f"https://arxiv.org/pdf/{PINNED}"
    assert result["pageCount"] == 2
    assert {block["page"] for block in result["blocks"]} == {1, 2}
    assert all(block["section"].startswith("Page ") for block in result["blocks"])
    assert result["attempts"][0]["reason"] == "http_404"


@pytest.mark.parametrize(
    "raw,reason",
    [
        (pdf_paper(title="A Different Paper"), "title_mismatch"),
        (pdf_paper(title="A Different Paper", metadata_title=PAPER["title"]), "title_mismatch"),
        (pdf_paper(identity="2611.12345v1"), "document_identity_mismatch"),
        (pdf_paper(blank=True), "pdf_no_extractable_text"),
        (pdf_paper(partial_scan=True), "pdf_partly_scanned_or_incomplete"),
        (pdf_paper()[:-20], "pdf_invalid_or_truncated"),
    ],
)
def test_wrong_scanned_or_truncated_pdf_never_becomes_complete_evidence(raw, reason):
    result = fetch(pdf_fallback(raw))
    assert result["status"] == "unavailable" and not result["textComplete"]
    assert result["failureReason"] == reason
    assert result["coverage"] != "complete"


def test_pdf_page_limit_does_not_silently_read_a_prefix(monkeypatch):
    monkeypatch.setattr(fulltext, "MAX_PAGES", 1)
    result = fetch(pdf_fallback(pdf_paper(pages=2)))
    assert result["status"] == "unavailable" and result["failureReason"] == "pdf_page_limit"
    assert result["coverage"] == "partial" and result["pageCount"] == 2


@pytest.mark.parametrize("declared_length", [False, True])
def test_byte_limit_rejects_declared_and_streamed_oversized_html(monkeypatch, declared_length):
    monkeypatch.setattr(fulltext, "MAX_BYTES", 512)

    def handler(request):
        if "/pdf/" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(
            200,
            content=html_paper(),
            headers={"Content-Length": "10000"} if declared_length else {},
        )

    result = fetch(handler)
    assert result["status"] == "unavailable" and result["failureReason"] == "byte_limit"
    assert result["coverage"] == "partial" and not result["rawComplete"]
    assert result["rawSha256"] is None


def test_text_and_block_limits_cannot_be_reported_as_complete(monkeypatch):
    monkeypatch.setattr(fulltext, "MAX_BLOCKS", 1)
    result = fetch(
        lambda request: httpx.Response(200, content=html_paper())
        if "/html/" in request.url.path
        else httpx.Response(404)
    )
    assert result["status"] == "unavailable" and result["failureReason"] == "block_limit"
    assert result["coverage"] == "partial"


def test_character_limit_and_chunk_bound_preserve_honest_coverage(monkeypatch):
    monkeypatch.setattr(fulltext, "MAX_BLOCK_CHARS", 300)
    result = fetch(lambda request: httpx.Response(200, content=html_paper()))
    assert result["status"] == "available"
    assert all(len(block["text"]) <= 300 for block in result["blocks"])
    monkeypatch.setattr(fulltext, "MAX_TEXT_CHARS", 500)
    result = fetch(
        lambda request: httpx.Response(200, content=html_paper())
        if "/html/" in request.url.path
        else httpx.Response(404)
    )
    assert result["status"] == "unavailable" and result["failureReason"] == "text_limit"
    assert not result["textComplete"]


def test_byte_budget_is_shared_across_html_and_pdf_fallback(monkeypatch):
    raw_html, raw_pdf = html_paper(abstract_only=True), pdf_paper()
    monkeypatch.setattr(fulltext, "MAX_BYTES", len(raw_html) + len(raw_pdf) - 1)
    requests = []

    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(200, content=raw_html if "/html/" in request.url.path else raw_pdf)

    result = fetch(handler)
    assert result["status"] == "unavailable" and not result["textComplete"]
    assert len(requests) == 2
    assert result["attempts"][-1]["reason"] == "byte_limit"


def test_pdf_character_limit_applies_inside_isolated_parser(monkeypatch):
    monkeypatch.setattr(fulltext, "MAX_TEXT_CHARS", 500)
    result = fetch(pdf_fallback(pdf_paper()))
    assert result["status"] == "unavailable" and result["failureReason"] == "text_limit"


def test_pdf_parse_budget_is_enforced_without_waiting_for_a_worker(monkeypatch):
    monkeypatch.setattr(fulltext, "MAX_FETCH_SECONDS", 0.02)
    started = time.monotonic()
    result = fetch(pdf_fallback(pdf_paper()))
    assert time.monotonic() - started < 3
    assert result["status"] == "unavailable"
    assert result["failureReason"] in {"pdf_parse_time_limit", "time_limit"}


def test_rate_limit_or_denied_access_does_not_attempt_to_bypass_with_pdf():
    for status in (429, 403, 401):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(status, headers={"Retry-After": "0"})

        result = fetch(handler)
        assert result["status"] == "unavailable" and result["failureReason"] == f"http_{status}"
        assert len(calls) == (2 if status == 429 else 1)
        assert all("/pdf/" not in request.url.path for request in calls)


def test_expired_deadline_and_network_failures_are_explicit():
    def timeout(request):
        raise httpx.ReadTimeout("offline timeout", request=request)

    result = fetch(timeout)
    assert result["status"] == "unavailable" and result["failureReason"] == "network_error"
    assert len(result["attempts"]) == 2
    result = fetch(
        lambda request: pytest.fail("Expired deadline must not send HTTP"),
        deadline=Deadline(0.000001),
    )
    assert result["status"] == "unavailable" and result["failureReason"] == "time_limit"


def title_dom_cases():
    """Minimal structures reproducing the two captured LaTeXML failures."""
    cases = []
    for name, title in (
        ("mathml-document-title", "Efficient FP8xFP4 Workspace Reuse"),
        ("smallcaps-front-matter", "Taking Buffers off the Host for Inference"),
    ):
        raw = html_paper(title=title).decode()
        raw = raw.replace(f"<meta name='citation_title' content='{title}'>", "")
        raw = raw.replace(f"<link rel='canonical' href='https://arxiv.org/html/{PINNED}'>", "")
        if name == "mathml-document-title":
            document_title = title.replace(
                "x",
                r'<math alttext="\times"><semantics><mo>×</mo><annotation encoding="application/x-tex">\times</annotation></semantics></math>',
            )
            raw = raw.replace(
                f"<h1>{title}</h1>", f"<h1 class='ltx_title_document'>{document_title}</h1>"
            )
        else:
            raw = raw.replace(
                f"<h1>{title}</h1>",
                "<div class='ltx_para ltx_noindent ltx_align_center'><p class='ltx_p'>"
                f"<span class='ltx_text ltx_font_smallcaps'>{title}</span></p></div>",
            )
            raw = raw.replace(
                "<title>Website title is not the article identity</title>",
                "<title>1Introduction</title>",
            )
        cases.append(
            {
                "name": name,
                "paper": {**PAPER, "title": title},
                "raw": raw.encode(),
                "sourceUrl": f"https://arxiv.org/html/{PINNED}",
            }
        )
    return cases


DOM_CASES = title_dom_cases()


@pytest.mark.parametrize("case", DOM_CASES, ids=[case["name"] for case in DOM_CASES])
def test_arxiv_title_structures_verify_without_replacing_source_bytes(case):
    raw = case["raw"]
    requests = []

    def handler(request):
        requests.append(str(request.url))
        assert str(request.url) == case["sourceUrl"]
        return httpx.Response(200, content=raw)

    result = fetch(handler, paper=case["paper"])

    assert requests == [case["sourceUrl"]]
    assert result["status"] == "available" and result["coverage"] == "complete"
    assert result["identityVerified"] and result["identity"]["method"] == "title"
    assert fulltext._title(result["identity"]["documentTitle"]) == fulltext._title(
        case["paper"]["title"]
    )
    assert result["identity"]["documentTitle"] != "1Introduction"
    assert result["rawSha256"] == result["sha256"] == hashlib.sha256(raw).hexdigest()
    assert result["rawBytes"] == len(raw)
    assert result["characters"] >= fulltext.MIN_TEXT_CHARS and result["readStatus"] == "not_read"
    assert "\\times" not in result["identity"]["documentTitle"]


@pytest.mark.parametrize("case", DOM_CASES, ids=[case["name"] for case in DOM_CASES])
@pytest.mark.parametrize("wrong_id", ["2611.99999v3", "2611.12345v2"])
def test_document_title_does_not_override_explicit_wrong_identifier(case, wrong_id):
    raw = case["raw"]
    raw = raw.replace(
        b"</head>", f"<meta name='citation_arxiv_id' content='{wrong_id}'></head>".encode(), 1
    )
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, content=raw)

    result = fetch(handler, paper=case["paper"])
    assert result["status"] == "unavailable" and not result["identityVerified"]
    assert result["failureReason"] == "document_identity_mismatch"
    assert len(calls) == 1


@pytest.mark.parametrize("case", DOM_CASES, ids=[case["name"] for case in DOM_CASES])
def test_actual_document_title_mismatch_remains_fatal_after_normalization(case):
    raw = case["raw"]
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, content=raw)

    result = fetch(
        handler, paper={**case["paper"], "title": "A Different Paper About Cache Eviction"}
    )
    assert result["status"] == "unavailable" and result["failureReason"] == "title_mismatch"
    assert len(calls) == 1


@pytest.mark.parametrize(
    "math",
    [
        r'<math alttext="\times"><semantics><mo>×</mo><annotation encoding="application/x-tex">\times</annotation></semantics></math>',
        r'<math aria-label="\times"></math>',
        r'<math alttext="\times"><semantics><annotation encoding="application/x-tex">\times</annotation></semantics></math>',
    ],
)
def test_mathml_title_uses_one_representation_and_only_exact_operator_equivalence(math):
    paper = {**PAPER, "title": "FP8xFP4 Buffer Reuse"}
    raw = (
        html_paper(title=paper["title"])
        .decode()
        .replace("<h1>FP8xFP4 Buffer Reuse</h1>", "<h1>FP8" + math + "FP4 Buffer Reuse</h1>")
        .encode()
    )
    result = fetch(lambda request: httpx.Response(200, content=raw), paper=paper)
    assert result["status"] == "available" and result["identityVerified"]


@pytest.mark.parametrize("wrong", ["FP8+FP4 Buffer Reuse", "FP8×FP8 Buffer Reuse"])
def test_different_mathematical_operator_or_operand_is_not_a_title_match(wrong):
    paper = {**PAPER, "title": "FP8xFP4 Buffer Reuse"}
    raw = html_paper(title=wrong)
    result = fetch(lambda request: httpx.Response(200, content=raw), paper=paper)
    assert result["status"] == "unavailable" and result["failureReason"] == "title_mismatch"


def test_section_title_in_head_is_unparsed_identity_and_can_use_safe_pdf_fallback():
    raw = html_paper().decode()
    raw = raw.replace(f"<meta name='citation_title' content='{PAPER['title']}'>", "")
    raw = raw.replace(f"<link rel='canonical' href='https://arxiv.org/html/{PINNED}'>", "")
    raw = raw.replace(f"<h1>{PAPER['title']}</h1>", "")
    raw = raw.replace(
        "<title>Website title is not the article identity</title>", "<title>1Introduction</title>"
    ).encode()
    pdf = pdf_paper()
    result = fetch(
        lambda request: httpx.Response(200, content=raw if "/html/" in request.url.path else pdf)
    )
    assert result["status"] == "available" and result["format"] == "pdf"
    assert result["attempts"][0]["reason"] == "identity_unverified"


def test_explicit_document_heading_conflicts_with_metadata_even_if_one_matches():
    raw = html_paper().replace(
        f"<h1>{PAPER['title']}</h1>".encode(),
        b"<h1 class='ltx_title_document'>A Different Paper</h1>",
    )
    result = fetch(lambda request: httpx.Response(200, content=raw))
    assert result["status"] == "unavailable" and result["failureReason"] == "title_mismatch"


def test_metadata_document_title_has_priority_over_numbered_section_headings():
    raw = html_paper().replace(
        f"<h1>{PAPER['title']}</h1>".encode(), b"<h1 class='ltx_title_section'>1 Introduction</h1>"
    )
    result = fetch(lambda request: httpx.Response(200, content=raw))
    assert result["status"] == "available" and result["identity"]["documentTitle"] == PAPER["title"]
