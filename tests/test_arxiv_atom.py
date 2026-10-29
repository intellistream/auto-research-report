import pytest

from sage_vllm_daily.collectors.arxiv_atom import parse_arxiv_feed

ENTRY = """
<entry>
  <id>http://arxiv.org/abs/2410.12345v2</id>
  <title>Fast LLM Serving</title>
  <summary>Reduces memory traffic.</summary>
  <author><name>Alice Chen</name></author>
  <author><name>Bob Li</name></author>
  <category term="cs.DC"/>
  <category term="cs.LG"/>
  <arxiv:primary_category term="cs.DC"/>
  <published>2024-10-10T10:00:00Z</published>
  <updated>2024-10-11T15:00:00Z</updated>
  <link title="pdf" href="http://arxiv.org/pdf/2410.12345v2"/>
</entry>
"""


def feed(entries="", total=1, start=0, page=10):
    return f"""
    <feed xmlns="http://www.w3.org/2005/Atom"
          xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/"
          xmlns:arxiv="http://arxiv.org/schemas/atom">
      <opensearch:totalResults>{total}</opensearch:totalResults>
      <opensearch:startIndex>{start}</opensearch:startIndex>
      <opensearch:itemsPerPage>{page}</opensearch:itemsPerPage>
      {entries}
    </feed>
    """.encode()


def test_versioned_paper():
    result = parse_arxiv_feed(feed(ENTRY))
    paper = result.papers[0]

    assert result.total_results == 1
    assert paper.arxiv_id == "2410.12345"
    assert paper.version == "v2"
    assert paper.title == "Fast LLM Serving"
    assert paper.authors == ("Alice Chen", "Bob Li")
    assert paper.categories == ("cs.DC", "cs.LG")
    assert paper.primary_category == "cs.DC"
    assert paper.published.isoformat() == "2024-10-10T10:00:00+00:00"
    assert paper.pdf_url == "http://arxiv.org/pdf/2410.12345v2"


def test_unversioned_identity():
    xml = ENTRY.replace("2410.12345v2</id>", "2410.12345</id>")
    paper = parse_arxiv_feed(feed(xml)).papers[0]

    assert paper.arxiv_id == "2410.12345"
    assert paper.version is None


def test_empty_feed():
    result = parse_arxiv_feed(feed(total=0, page=0))
    assert result.total_results == 0
    assert result.papers == ()


def test_malformed_xml():
    with pytest.raises(ValueError):
        parse_arxiv_feed(b"<feed>")

    with pytest.raises(ValueError):
        parse_arxiv_feed(b"<not-feed/>")


def test_api_error_is_not_a_paper():
    invalid = ENTRY.replace(
        "http://arxiv.org/abs/2410.12345v2</id>",
        "http://arxiv.org/api/errors#bad</id>",
    )
    with pytest.raises(ValueError):
        parse_arxiv_feed(feed(invalid))
