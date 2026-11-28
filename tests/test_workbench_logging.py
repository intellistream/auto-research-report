"""Private text in library messages or exceptions cannot reach production logs."""

import io
import logging
import logging.config

from sage_vllm_daily.workbench.logging import MetadataOnlyFormatter


def test_metadata_only_formatter_discards_oauth_urls_private_bodies_and_tracebacks():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(MetadataOnlyFormatter())
    logger = logging.Logger("controlled-secret-check")
    logger.addHandler(handler)
    logger.info("HTTP Request GET /auth/github/callback?code=%s", "PRIVATE_AUTH_CODE")
    logger.info("research=%s query=%s cookie=%s", "PRIVATE_NAME", "PRIVATE_BODY", "PRIVATE_COOKIE")
    try:
        raise RuntimeError("PRIVATE_EXCEPTION_BODY")
    except RuntimeError:
        logger.exception("untrusted diagnostic PRIVATE_DIAGNOSTIC")
    result = stream.getvalue()
    assert "runtime_event" in result
    assert "PRIVATE_" not in result
    assert "Traceback" not in result
    assert "callback" not in result
