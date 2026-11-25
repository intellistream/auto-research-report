"""Author-stated limits attached to one comparison in an archived PR body."""

import re
from bisect import bisect_right

from sage_vllm_daily.editorial.measurement_provenance import OTHER_REVISION
from sage_vllm_daily.operators.search.screen_input import _sentences, measurement_comparisons

POLICY = "author-comparison-scope-v1"
_SECTION = re.compile(
    r"(?im)^[ \t]*(?:#{1,6}[ \t]+\S|<summary\b|</details\s*>"
    r"|\*\*[^*\r\n]+\*\*(?:[ \t]+\([^\r\n]+\)[.]?)?[ \t]*:?[ \t]*\r?$"
    r"|`[^`\r\n]+`[ \t]+(?:alone|in isolation)[ \t]*[,:(])"
)
_OLDER = re.compile(
    rf"{OTHER_REVISION.pattern}|\bhistorical (?:performance evidence|microbenchmarks?)\b"
    r"|\bpre[- ]rebase implementation\b"
    r"|\b(?:measurements?|benchmarks?|results?|numbers|timings?|performance evidence)\b[^\r\n.!?]{0,45}"
    r"\b(?:from|describe|on) (?:the |an? )?(?:previous|earlier) (?:revision|head|commit|build)\b"
    r"|\bat the (?:previous|earlier) (?:revision|head|commit|build) of this PR\b"
    r"|\b(?:not (?:run )?from this branch)\b"
    r"|\b(?:measured|benchmarked|recorded) before (?:the )?(?:last|latest|final) (?:commit|rebase)\b"
    r"|\b(?:not|never) (?:been )?re[- ]?run on (?:the )?current head\b"
    r"|\b(?:rows?|results?|measurements?) (?:were |are )?measured at [^\r\n.!?]{0,100}"
    r"\bre[- ]?measure\b[^\r\n.!?]{0,110}\bcurrent head\b",
    re.I,
)
_FIXTURE = re.compile(r"\b(?:dummy|synthetic|virtual|random) (?:weights|checkpoint)\b", re.I)
_SUBSTITUTE_HARDWARE = re.compile(
    r"\b(?:memory )?(?:capped|limited) to (?:an? |the )?[\w-]+(?:'s|’s)\b"
    r"|\b(?:I|we) (?:have )?(?:not run|did not run) this on [^\r\n;.!?]{1,80}\bhardware\b",
    re.I,
)
_MARKERS = (
    ("earlier_revision", _OLDER),
    ("fixture_weights", _FIXTURE),
    ("substitute_hardware", _SUBSTITUTE_HARDWARE),
)
_BACK_REFERENCE = re.compile(r"\b(?:these are historical|(?:numbers|results|rows) above)\b", re.I)
_FIXTURE_FORECAST = re.compile(r"\b(?:would|could)\b", re.I)
_MAX_MARKERS = 4


def _author_markers(body):
    seen = set()
    for kind, pattern in _MARKERS:
        for match in pattern.finditer(body):
            start = body.rfind("\n", 0, match.start()) + 1
            end = body.find("\n", match.end())
            line = body[start : end if end != -1 else len(body)].rstrip("\r")
            for left, right in _sentences(line):
                if not left <= match.start() - start < right:
                    continue
                # Keep the author's sentence when it fits. Never manufacture a quote.
                a, b = start + left, start + right
                if b - a > 420:
                    a, b = match.span()
                quote = body[a:b]
                if kind == "fixture_weights" and _FIXTURE_FORECAST.search(line[left:right]):
                    break
                key = kind, a, b
                if key not in seen:
                    seen.add(key)
                    yield {
                        "kind": kind,
                        "start": a,
                        "end": b,
                        "quote": quote,
                        **(
                            {"table_row": True, "row_start": start, "row_end": start + len(line)}
                            if line.lstrip().startswith("|")
                            else {}
                        ),
                    }
                break


def comparison_scope_hints(body, quote, offset):
    """Bind only explicit limits in the same source field and document section."""
    if not isinstance(body, str) or body[offset : offset + len(quote)] != quote:
        return []
    comparisons = measurement_comparisons(quote, offset, include_relative=True)
    if not comparisons:
        return []
    headings = [m.start() for m in _SECTION.finditer(body)]
    markers = list(_author_markers(body))
    hints = []
    for comparison in comparisons:
        start, end = comparison["start"], comparison["end"]
        section = bisect_right(headings, start)
        local = []
        for marker in markers:
            if bisect_right(headings, marker["start"]) != section:
                continue
            if marker.get("table_row") and not start <= marker["start"] < end:
                continue
            if marker["start"] >= end and not _BACK_REFERENCE.search(marker["quote"]):
                continue
            if start - marker["end"] <= 1000 and marker["start"] - end <= 300:
                local.append(marker)
        if local:
            hints.append(
                {
                    "comparison_start": start,
                    "comparison_end": end,
                    "author_limits": sorted(
                        local, key=lambda m: (abs(start - m["end"]), m["start"])
                    )[:_MAX_MARKERS],
                }
            )
    return hints[:_MAX_MARKERS]
