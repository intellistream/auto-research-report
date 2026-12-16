"""Stdlib-only auth redaction, also loaded by the portable journal contract."""

import base64
import binascii
import re

_HEADER = re.compile(r"(?i)\b(?:proxy-)?authorization\s*[:=][^\r\n]+")
_SCHEME = re.compile(r"(?i)\b(Bearer|Basic)\s+([^\s\"'<>]+)")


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
