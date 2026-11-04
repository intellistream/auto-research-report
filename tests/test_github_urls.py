import httpx
import pytest

from sage_vllm_daily.github_urls import base_repository_id, pagination_url
from sage_vllm_daily.lookup import github


def test_numeric_pagination_requires_verified_base_repository():
    endpoint = "/repos/vllm-project/vllm/issues/42/comments"
    url = "https://api.github.com/repositories/123/issues/42/comments?per_page=100&page=2"
    assert (
        pagination_url(url, endpoint, 123)
        == "https://api.github.com" + endpoint + "?per_page=100&page=2"
    )
    for identity in (None, 321, True):
        with pytest.raises(ValueError):
            pagination_url(url, endpoint, identity)
    for wrong in (url.replace("/42/", "/43/"), url.replace("api.github.com", "evil.invalid")):
        with pytest.raises(ValueError):
            pagination_url(wrong, endpoint, 123)
    assert (
        base_repository_id(
            {"base": {"repo": {"full_name": "other/repo", "id": 123}}}, "vllm-project/vllm"
        )
        is None
    )


def test_body_lookup_preserves_cutoff_and_records_filtered_read():
    from datetime import datetime, timezone

    data = {
        "created_at": "2026-10-30T00:00:00Z",
        "updated_at": "2026-11-02T00:00:00Z",
        "body": "New results",
    }
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data))
    ) as client:
        report = github.RetrievalReport()
        assert (
            github.pr_body(
                "vllm-project/vllm",
                42,
                retrieved_round=1,
                client=client,
                as_of=datetime(2026, 11, 1, tzinfo=timezone.utc),
                report=report,
            )
            == []
        )
        assert report.filtered_bodies == 1
        result = github.pr_body("vllm-project/vllm", 42, retrieved_round=1, client=client)
        assert result[0].text == "New results" and result[0].source_type == "pr_body"
