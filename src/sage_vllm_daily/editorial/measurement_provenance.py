"""Literal evidence that a comparison belongs to a different implementation or branch."""

import re

_IMPLEMENTATION = r"(?:build|implementation|operator|code|kernel|version|revision|commit|head)"
_CURRENT = r"(?:this|(?:the\s+)?current)\s+(?:PR|patch|change|head)\b"
BEFORE_FINAL_REWORK = re.compile(
    r"\b(?:measured|benchmarked|recorded|collected)\s+before\s+(?:the\s+)?final\s+"
    r"(?:[\w-]+[ \t]+){0,5}(?:refactor|rework|revision|rewrite)\b",
    re.I,
)

OTHER_REVISION = re.compile(
    rf"\b(?:tested|benchmarked|measured)\b[^\r\n.!?]{{0,55}}\b{_IMPLEMENTATION}\s+(?:was|is)\s+not\s+"
    rf"(?:part\s+of|included\s+in|used\s+by|tested\s+on)\s+{_CURRENT}"
    rf"|\bnot\s+the\s+(?:[\w-]+[ \t]+){{0,2}}{_IMPLEMENTATION}\s+"
    rf"(?:used|included|shipped)\s+(?:by|in|with)\s+{_CURRENT}"
    rf"|\b(?:measurements?|benchmarks?|results?|timings?)\s+(?:were|was|are|is)\s+not\s+"
    rf"(?:(?:measured|collected|recorded|run|obtained)\s+(?:on|with|from)|from)\s+{_CURRENT}"
    r"|\b(?:measurements?|benchmarks?|results?|numbers|data|timings?)\b"
    r"[^\r\n.!?]{0,55}\b(?:collected|recorded|obtained|measured|taken|run|gathered)\b"
    r"[^\r\n.!?]{0,140}\bbefore\s+(?:porting|rebasing)\b"
    r"|\b(?:measured|benchmarked|collected|recorded)\s+before\s+(?:the\s+)?"
    r"(?:[\w-]+[ \t]+){0,3}(?:changes?|fix(?:es)?|rework)\s+(?:from|during|in)\s+(?:the\s+)?review\b"
    rf"|{BEFORE_FINAL_REWORK.pattern}",
    re.I,
)
