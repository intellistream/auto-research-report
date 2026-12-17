"""Stdlib-only auth redaction, also loaded by the portable journal contract."""

import base64
import binascii
import re

_HEADER = re.compile(r"(?i)\b(?:proxy-)?authorization\s*[:=][^\r\n]+")
_SCHEME = re.compile(r"(?i)\b(Bearer|Basic)\s+([^\s\"'<>]+)")


# One vocabulary for structured fields and inline assignments. Do not match
# plural token counters or model parameters such as max_tokens.
_QUALIFIED = re.compile(
    r"authorization|headers|api.?key|secret|password|credentials?|access.?token", re.I
)
_KEY = (
    rf"{_QUALIFIED.pattern}|proxy[._ -]?authorization|x[._ -]?api[._ -]?key"
    r"|(?:(?:auth|api|refresh|session|bearer|secret|id|github|oauth)[._ -]?)?token"
    r"|client[._ -]?secret|(?:set[._ -]?)?cookie"
)
_FIELD = re.compile(_KEY, re.I)
_ASSIGNMENT = re.compile(rf"\b(?:{_KEY})\s*[:=][^\r\n]*", re.I)
_OPAQUE = re.compile(
    # Match a URL scheme once, never rescan each suffix of a long model string.
    r"(?i)(?<![a-z0-9+.-])[a-z0-9+.-]+://[^\s/]+@"
    r"|\b(?-i:(?=[A-Za-z0-9]*[A-Z])(?=[A-Za-z0-9]*[a-z])(?=[A-Za-z0-9]*[0-9])[A-Za-z0-9]{32,})\b"
    r"|\beyJ[\w-]+\.[\w-]+\.[\w-]+|\b(?:sk-|gh[pousr]_)[\w-]{8,}"
)


def sensitive_key(key):
    # Retain the original Trace policy for qualified names such as request_headers.
    return bool(_FIELD.fullmatch(key.strip()) or _QUALIFIED.search(key))


def sensitive_text(value):
    return bool(_ASSIGNMENT.search(value) or _OPAQUE.search(value))


def redact_sensitive(value):
    return _OPAQUE.sub("[redacted]", _ASSIGNMENT.sub("[redacted]", redact_auth(value)))


def _prose(match):
    scheme, word = match.group(1, 2)
    # Chinese prose often attaches punctuation/the next sentence without a space;
    # these delimiters are not legal authentication-token characters.
    word = re.split(r"[。，；：！？）】]", word, maxsplit=1)[0]
    word = word.rstrip(".,;:!?)]}。，；：！？）】")
    # Keep conventional auth schemes conservative, including short/opaque tokens.
    # Only lowercase prose is exempt; header and registered-secret redaction still
    # run first. Token punctuation, mixed case and long opaque strings are not prose.
    if scheme not in {"basic", "bearer"} or not re.fullmatch(r"[a-z]{1,23}", word):
        return False
    if scheme == "bearer":
        return word == "of"
    try:
        decoded = base64.b64decode(word + "=" * (-len(word) % 4), validate=True)
    except (ValueError, binascii.Error):
        decoded = b""
    # Even an all-lowercase Basic credential can encode a username:password pair.
    return b":" not in decoded


def redact_auth(value):
    value = _HEADER.sub("[redacted]", value)
    return _SCHEME.sub(lambda match: match[0] if _prose(match) else "[redacted]", value)


def legacy_redact_auth(value):
    """Exact pre-fix transform, only for source-anchored historical replay."""
    return _SCHEME.sub("[redacted]", _HEADER.sub("[redacted]", value))
