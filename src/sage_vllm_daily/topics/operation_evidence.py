"""Conservative checks for explicitly reversed quantization operations.

This is a contradiction guard, not a general semantic reviewer. It requires an
explicit source operation, a recognizable common tensor object, and an opposite
affirmative operation on that same object in the summary. Mixed or unmentioned
source operations are left to independent review.
"""

import re
from collections import defaultdict

_ACTION = re.compile(
    r"(?<![A-Za-z])(?:de[- ]?)?quant(?:iz|is)(?:e[sd]?|ing|ation)\b|[去反]?量化",
    re.I,
)
_OBJECTS = (
    ("query", re.compile(r"\bquer(?:y|ies)\b|\bQ\b|查询", re.I)),
    ("weights", re.compile(r"\bweights?\b|权重", re.I)),
    (
        "kv_cache",
        re.compile(
            r"(?<![A-Za-z])KV(?:[-_ ]*cache)?(?![A-Za-z])|\bkey[- ]value\b|键值(?:缓存)?", re.I
        ),
    ),
    ("keys", re.compile(r"\bkeys?\b|\bK\b|键张量|缓存键", re.I)),
    ("values", re.compile(r"\bvalues?\b|\bV\b|值张量|缓存值", re.I)),
)
_NEGATED = re.compile(
    r"(?:无需|无须|不必|不用|不做|不进行|不需要|不执行|不再|不是|并非|并不|"
    r"未曾|没有|避免|跳过|禁止)[^，,；;。]{0,12}$|"
    r"未(?:(?:对|将|把|做|进行|执行)[^，,；;。]{0,12})?\s*$|"
    r"\b(?:not|never|without|no|avoid(?:s|ing)?|skip(?:s|ping)?)\s+(?:\w+\s+){0,2}$|"
    r"\bnon[- ]?$",
    re.I,
)
_NOT_ONLY = re.compile(r"\bnot\s+only\s*$", re.I)


def _claims(text, *, source):
    for clause in re.split(r"[。；;\n.!?]+", text):
        actions = list(_ACTION.finditer(clause))
        for index, action in enumerate(actions):
            prefix = clause[max(0, action.start() - 30) : action.start()]
            if _NEGATED.search(prefix) and not _NOT_ONLY.search(prefix):
                continue
            operation = action.group().casefold()
            direction = "dequantize" if operation.startswith(("de", "去", "反")) else "quantize"
            # Verb objects follow the action in source prose. Nominal phrases
            # ("query dequantization") and Chinese summaries also precede it.
            forward = source and not operation.endswith(("ation", "量化"))
            end = actions[index + 1].start() if index + 1 < len(actions) else len(clause)
            options = []
            for name, pattern in _OBJECTS:
                for match in pattern.finditer(clause, 0, end):
                    if forward and match.start() < action.end():
                        continue
                    distance = max(match.start() - action.end(), action.start() - match.end(), 0)
                    if distance <= 64:
                        options.append((distance, match.start(), name))
            if options:
                _, _, name = min(options)
                quote_start = max(0, action.start() - 80)
                yield name, direction, clause[quote_start : quote_start + 240].strip()


def direction_conflicts(progress, source):
    """Return only explicit same-object opposite-direction contradictions."""
    facts = defaultdict(dict)
    for name, direction, quote in _claims(source.get("summary", ""), source=True):
        facts[name][direction] = quote
    conflicts = []
    for field in ("problem", "optimization", "effects_and_limits"):
        seen = set()
        for name, direction, quote in _claims(progress.get(field, ""), source=False):
            known = facts.get(name, {})
            if len(known) != 1 or direction in known or (name, direction) in seen:
                continue
            seen.add((name, direction))
            source_direction, source_quote = next(iter(known.items()))
            conflicts.append(
                {
                    "field": field,
                    "object": name,
                    "sourceOperation": source_direction,
                    "candidateOperation": direction,
                    "sourceQuote": source_quote,
                    "candidateQuote": quote,
                }
            )
    return conflicts
