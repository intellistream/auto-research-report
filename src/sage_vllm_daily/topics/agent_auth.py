"""Strict header-only Bearer authentication for the independent Agent service.

AGENT_RESEARCH_API_KEYS is a JSON object mapping logical owner IDs to a secret
or a nonempty list of secrets. Lists allow overlapping secrets during rotation.
Every secret must have 32--512 ASCII token characters, at least 12 distinct
characters, and no repeated short pattern. Generate with secrets.token_urlsafe(32).
Any invalid entry disables the entire registry, without logging configuration.
"""

import hmac
import json
import os
import re
from collections.abc import Mapping
from hashlib import sha256

from fastapi import HTTPException, Request

MAX_AUTHORIZATION_BYTES = 1024
_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*")
_BEARER = re.compile(rb"Bearer ([A-Za-z0-9._~+/-]+=*)")


def _unique_owners(pairs):
    result = {}
    for owner, secrets in pairs:
        if owner in result:
            raise ValueError("Invalid Agent key configuration")
        result[owner] = secrets
    return result


class AgentKeyRegistry:
    """Fail-closed registry storing only fixed-size hashes, never raw secrets."""

    def __init__(self, keys: Mapping[str, str | list[str]] | None = None):
        entries = []
        seen = set()
        try:
            if not isinstance(keys, Mapping) or not keys:
                raise ValueError
            for owner, values in keys.items():
                if not isinstance(owner, str) or not _OWNER.fullmatch(owner):
                    raise ValueError
                secrets = [values] if isinstance(values, str) else values
                if not isinstance(secrets, list) or not secrets:
                    raise ValueError
                for secret in secrets:
                    if (
                        not isinstance(secret, str)
                        or not 32 <= len(secret) <= 512
                        or not _TOKEN.fullmatch(secret)
                        or len(set(secret)) < 12
                        or re.fullmatch(r"(.{1,16})\1+", secret)
                    ):
                        raise ValueError
                    digest = sha256(secret.encode("ascii")).digest()
                    if digest in seen:
                        raise ValueError
                    seen.add(digest)
                    entries.append((owner, digest))
        except ValueError:
            entries = []
        self._entries = tuple(entries)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None):
        environ = os.environ if environ is None else environ
        try:
            keys = json.loads(
                environ.get("AGENT_RESEARCH_API_KEYS", ""), object_pairs_hook=_unique_owners
            )
        except (ValueError, TypeError, RecursionError):
            keys = None
        return cls(keys)

    @property
    def configured(self) -> bool:
        return bool(self._entries)

    def __call__(self, request: Request) -> str:
        if not self.configured:
            raise HTTPException(503, "Service Unavailable")
        headers = [
            value for name, value in request.scope["headers"] if name.lower() == b"authorization"
        ]
        if len(headers) == 1 and len(headers[0]) <= MAX_AUTHORIZATION_BYTES:
            match = _BEARER.fullmatch(headers[0])
            if match is not None and len(match[1]) <= 512:
                candidate = sha256(match[1]).digest()
                owner = None
                # Compare every entry, even after a match. Hashing also makes
                # comparisons independent of the configured secrets' lengths.
                for key_id, digest in self._entries:
                    matched = hmac.compare_digest(candidate, digest)
                    if matched:
                        owner = key_id
                if owner is not None:
                    return owner
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Bearer"})
