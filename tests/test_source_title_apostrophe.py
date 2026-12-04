"""Synthetic same-version source titles; only typographic apostrophes may differ."""

import pytest
from test_source_review_recovery import card, sha
from test_source_supplement_formats import archive

from sage_vllm_daily.orchestration import source_review as recovery


def source(tmp_path, metadata, rendered, *, version="v1"):
    item = card(1)
    item.event.title = metadata
    body = (
        f"<html>arXiv:2612.00001{version}<h1>{rendered}</h1>"
        '<section id="S1"><h2>Results</h2><p>Complete synthetic results.</p>'
        "</section></html>"
    ).encode()
    files, spec = archive(tmp_path, item, body)
    return item, body, files, spec


@pytest.mark.parametrize(
    "metadata,rendered",
    [
        ("Author's Memory Model 2", "Author’s Memory Model 2"),
        ("Author’s Memory Model 2", "Author's Memory Model 2"),
        ("Authors' Memory Model 2", "Authors’ Memory Model 2"),
    ],
)
def test_same_title_apostrophe_preserves_source_identity(tmp_path, metadata, rendered):
    item, body, files, spec = source(tmp_path, metadata, rendered)
    entries, proof = recovery.read_source_supplement(item, tmp_path, files, spec)
    assert len(entries) == 1
    assert proof["raw_source_sha256"] == sha(body)
    assert proof["http_receipt_sha256"] == files["http.json"]
    assert (tmp_path / "synthetic.html").read_bytes() == body
    assert rendered.encode() in body


@pytest.mark.parametrize(
    "rendered",
    [
        "Author’s Cache Model 2",  # changed word
        "Author’s Memory Model 3",  # changed number
        "author’s Memory Model 2",  # changed case
        "Authors Memory Model 2",  # omitted apostrophe
        "Author′s Memory Model 2",  # prime is not an apostrophe
        "Author`s Memory Model 2",  # grave accent is not an apostrophe
        "Author“s Memory Model 2",  # double quote is not an apostrophe
    ],
)
def test_apostrophe_equivalence_does_not_hide_other_title_changes(tmp_path, rendered):
    item, _, files, spec = source(tmp_path, "Author's Memory Model 2", rendered)
    with pytest.raises(recovery.SourceReviewError, match="title differs"):
        recovery.read_source_supplement(item, tmp_path, files, spec)


def test_apostrophe_equivalence_preserves_version_binding(tmp_path):
    item, _, files, spec = source(
        tmp_path, "Author's Memory Model 2", "Author’s Memory Model 2", version="v2"
    )
    with pytest.raises(recovery.SourceReviewError, match="version declaration differs"):
        recovery.read_source_supplement(item, tmp_path, files, spec)


def test_apostrophe_equivalence_preserves_raw_source_hash_binding(tmp_path):
    item, _, files, spec = source(tmp_path, "Author's Memory Model 2", "Author’s Memory Model 2")
    path = tmp_path / "synthetic.html"
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(recovery.SourceReviewError, match="fingerprint differs"):
        recovery.read_source_supplement(item, tmp_path, files, spec)
