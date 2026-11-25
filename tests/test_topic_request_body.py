"""Bound request reads even when clients omit a length or drip-feed chunks."""

import asyncio

import pytest

pytest.importorskip("fastapi")

from fastapi import HTTPException
from starlette.requests import Request

from sage_vllm_daily.topics import api


def request(chunks, *, headers=(), delay=0):
    remaining = iter(chunks)

    async def receive():
        await asyncio.sleep(delay)
        chunk = next(remaining, None)
        return {"type": "http.request", "body": chunk or b"", "more_body": chunk is not None}

    return Request(
        {"type": "http", "headers": [(b"content-type", b"application/json"), *headers]},
        receive,
    )


def test_fragmented_query_without_content_length_is_accepted():
    result = asyncio.run(api._parameters(request([b'{"query":', b'"KV cache","days":30}'])))
    assert result.query == "KV cache"
    assert result.days == 30


def test_chunked_body_is_limited_cumulatively():
    with pytest.raises(HTTPException) as error:
        asyncio.run(api._parameters(request([b" " * 1024] * 3)))
    assert error.value.status_code == 413


@pytest.mark.parametrize("length", [b"2049", b"9" * 10000])
def test_declared_oversize_is_rejected_without_reading_body(length):
    async def unread():
        pytest.fail("an oversized declared body must not be read")

    oversized = request([], headers=[(b"content-length", length)])
    oversized._receive = unread
    with pytest.raises(HTTPException) as error:
        asyncio.run(api._parameters(oversized))
    assert error.value.status_code == 413


def test_duplicate_declared_lengths_are_rejected():
    with pytest.raises(HTTPException) as error:
        asyncio.run(api._parameters(request([], headers=[(b"content-length", b"0")] * 2)))
    assert error.value.status_code == 400


@pytest.mark.parametrize("length", [b"-1", b"abc", b"", b"1.5"])
def test_invalid_declared_length_is_rejected(length):
    with pytest.raises(HTTPException) as error:
        asyncio.run(api._parameters(request([], headers=[(b"content-length", length)])))
    assert error.value.status_code == 400


def test_drip_feed_does_not_reset_total_body_deadline(monkeypatch):
    monkeypatch.setattr(api, "MAX_REQUEST_BODY_SECONDS", 0.04)
    with pytest.raises(HTTPException) as error:
        asyncio.run(api._parameters(request([b" "] * 100, delay=0.01)))
    assert error.value.status_code == 408
