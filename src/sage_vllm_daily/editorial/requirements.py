"""Program-owned necessary coverage rules; never model-declared completeness."""

import re

from sage_vllm_daily.contracts.editorial import (
    BoundText,
    CoverageRequirement,
    SourceRef,
    TestPathObligation,
)

PRECISION = r"\b(?:BF16|FP16|FP32|FP8|INT8|INT4)\b"
PARALLEL = r"\b(?:TP|DP|PP|EP|CP)[= ]?\d+\b"
# A deliberately closed grammar: uppercase configuration symbols, nonnegative
# integers, and equality/chained equality only. This is not general entailment.
EQUALITY = re.compile(
    r"(?<![A-Za-z0-9_!<>=])(?:[A-Z][A-Z0-9_]*|\d+)(?:\s*={1,2}\s*(?:[A-Z][A-Z0-9_]*|\d+))+(?![A-Za-z0-9_=]|\.\d)"
)
NEGATION = re.compile(
    r"不(?:要求|支持|需要|适用)|无需|禁止|不能|\b(?:not\s+(?:required|supported|allowed|necessary)|does\s+not\s+require|do\s+not\s+require|unsupported|without)\b",
    re.I,
)

# Deliberately closed source grammar: an affirmative observation about tests,
# one independently reconstructed object, and one explicitly uninvoked callable.
# Suggestions, guards, arbitrary test verbs and cross-line relationships are not
# recognized. Unknown object names retain their source spelling, not a guessed
# translation. This is a necessary coverage check, never semantic approval.
_TEST_PATH = re.compile(
    r"(?P<actual>(?:The added |The |These |Unit )?tests reconstruct "
    r"(?:the )?(?P<object>[A-Za-z][A-Za-z0-9_ -]{0,79}?) independently) "
    r"rather than invoking `(?P<function>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\(\))`[.!]?",
    re.I,
)
_OBJECT_FORMS = {
    "permutation": ["排列", "置换"],
    "layout": ["布局"],
    "mapping": ["映射"],
}


def recognized_test_paths(text, source_id):
    """Yield exact sentence excerpts and their closed test-path obligations."""
    for sentence in re.split(r"(?<=[.!?。])\s+", text):
        sentence = sentence.strip()
        match = _TEST_PATH.fullmatch(sentence)
        if match is None:
            continue
        object_text = match["object"]
        yield (
            sentence,
            TestPathObligation(
                source_id=source_id,
                actual_path_quote=match["actual"],
                object_text=object_text,
                object_forms=[*_OBJECT_FORMS.get(object_text.lower(), []), object_text],
                function=match["function"],
            ),
        )


def test_path_text_covers(text, obligation):
    """Recognize complete Chinese observation templates, not arbitrary prose.

    Full matching is intentional: substring searches would accept suggestions,
    double negation or a later contradictory invocation. Unrecognized faithful
    paraphrases remain reviewable coverage gaps rather than implicit approvals.
    """
    objects = "|".join(re.escape(form) for form in obligation.object_forms)
    function = re.escape(obligation.function)
    pattern = (
        r"(?:新增的?|添加的|这些|现有的?|所添加的)?测试\s*"
        r"(?:独立|自行)(?:重建|重新构建|重新构造)(?:了)?\s*"
        rf"(?:{objects})\s*[,，;；]\s*(?:而|并|但|且)?\s*"
        rf"(?:未|没有)\s*(?:直接)?调用\s*`?{function}`?\s*[。.!]?"
    )
    return re.fullmatch(pattern, text.strip()) is not None


def conditions_cover(text, required):
    """True/False for an equality requirement; None for ordinary literal text."""
    if not EQUALITY.fullmatch(required.strip()):
        return None
    parent = {}

    def root(value):
        parent.setdefault(value, value)
        if parent[value] != value:
            parent[value] = root(parent[value])
        return parent[value]

    negative = []
    for sentence in re.split(r"[。;；\n]|\.(?!\d)", text):
        for match in re.finditer(
            r"\b([A-Z][A-Z0-9_]*)\s*(?:!=|≠|<>)\s*([A-Z][A-Z0-9_]*|\d+)\b", sentence
        ):
            negative.append(set(match.groups()))
        for match in EQUALITY.finditer(sentence):
            members = re.split(r"\s*={1,2}\s*", match.group())
            if (
                NEGATION.search(sentence)
                or re.search(r"\bnot\s*$", sentence[: match.start()], re.I)
                or re.search(r"\bor\b|或者|或", sentence, re.I)
            ):
                negative.append(set(members))
                continue
            for member in members[1:]:
                parent[root(member)] = root(members[0])
    wanted = re.split(r"\s*={1,2}\s*", required.strip())
    symbols = {w for w in wanted if not w.isdigit()}
    if any(symbols.intersection(members) for members in negative):
        return False
    if any(w not in parent for w in wanted) or len({root(w) for w in wanted}) != 1:
        return False
    # Different explicit values in one connected equality component are a
    # contradiction, including DP=0 followed elsewhere by DP=1.
    for component in {root(w) for w in wanted}:
        if len({int(w) for w in parent if w.isdigit() and root(w) == component}) > 1:
            return False
    return True


def bind_explicit_conditions(record, blocks):
    """Recover unambiguous literal group-header conditions, not missing workloads."""
    result = record.model_copy(deep=True)
    headers = [
        b
        for b in blocks
        if b.text.strip().endswith((":", "：")) or b.text.lstrip().startswith(("#", "**"))
    ]
    for field, pattern in (("parallelism", PARALLEL), ("precision", PRECISION)):
        candidates = [(m.group(), b) for b in headers for m in re.finditer(pattern, b.text)]
        if getattr(result, field) is None and len({v for v, _ in candidates}) == 1:
            value, block = candidates[0]
            setattr(
                result,
                field,
                BoundText(
                    value=value, evidence=[SourceRef(source_id=block.source_id, quote=block.text)]
                ),
            )
    return result


def prose_requirements(catalog):
    from sage_vllm_daily.editorial.facts import build_inventory, facts_for_field, prose_blocks

    requirements = []
    seen = set()
    inventory = build_inventory(catalog)
    scope_ids = {ref.source_id for f in facts_for_field(inventory, "scope") for ref in f.evidence}
    test_ids = {
        ref.source_id for f in facts_for_field(inventory, "validation") for ref in f.evidence
    }

    def append(block, target, tokens, aliases):
        tokens = [t for t in dict.fromkeys(tokens) if (target, t.casefold()) not in seen]
        if not tokens:
            return
        seen.update((target, t.casefold()) for t in tokens)
        requirements.append(
            CoverageRequirement(
                requirement_id=f"{block.source_id}:{target}",
                target_field=target,
                description="保留来源明确给出的条件或检查范围；仍需核验语义",
                evidence=[SourceRef(source_id=block.source_id, quote=block.text)],
                required_text=tokens,
                accepted_forms={k: v for k, v in aliases.items() if k in tokens},
            )
        )

    for block in prose_blocks(catalog)[0]:
        text = block.text
        if block.source_type == "review_comment":
            for index, (sentence, obligation) in enumerate(
                recognized_test_paths(text, block.source_id)
            ):
                requirements.append(
                    CoverageRequirement(
                        requirement_id=f"{block.source_id}:test-path:{index}",
                        target_field="attribution",
                        description=(
                            "呈现实际测试步骤及未调用的函数；在同一条中文断言中写明："
                            f"测试独立重建{obligation.object_forms[0]}，"
                            f"未调用 `{obligation.function}`。"
                            "不能用分支名称或拆 PR 建议替代这一观察；仍需核验语义。"
                        ),
                        evidence=[SourceRef(source_id=block.source_id, quote=sentence)],
                        required_text=[obligation.function],
                        test_path=obligation,
                    )
                )
        target, tokens, aliases = None, [], {}
        if block.source_id in scope_ids and re.search(
            r"require|documented contract|default|文档.*限定", text, re.I
        ):
            target = "scope"
            tokens = re.findall(
                r"Model Runner V\d+|" + PRECISION + r"|\b[A-Z]{2,}(?:=[A-Z0-9]+)+", text
            )
            default = re.search(r"disabled by default", text, re.I)
            if default:
                tokens.append(default.group())
                aliases[default.group()] = ["默认关闭", "默认禁用"]
        prompts = re.search(r"\b(\d+)\s+(prompts)\b", text, re.I)
        if prompts and block.source_id in test_ids:
            target, tokens = "validation", [prompts[1], prompts[2]]
            aliases = {prompts[2]: ["提示词", "提示"]}
        if tokens:
            append(block, target, tokens, aliases)
        target, tokens, aliases = None, [], {}
        if block.source_type == "review_comment" and re.match(r"\s*\[P[12]\]", text):
            # Keep reviewer observations out of the old-problem field. This does
            # not decide whether the review is correct or the suggestion applied.
            target = (
                "attribution"
                if re.search(r"branch|test coverage|tests reconstruct", text, re.I)
                else "delivery"
            )
            tokens = [
                m.group(1) or m.group()
                for m in re.finditer(r"\b[A-Z]{2,}(?:[-/][A-Z]{2,})+\b|`([A-Z]{2,})`", text)
            ]
            if not tokens:
                observation = re.split(
                    r"\balthough\b|\bdocumented\b", text, maxsplit=1, flags=re.I
                )[0]
                tokens = [t for t in re.findall(r"\b[A-Z]{2,}\b", observation) if t != "PR"]
            if target == "attribution":
                tokens = re.findall(r"\b(?:ETP|TP|DP|PP|EP)\b", text)
            aliases = {}
        if tokens:
            append(block, target, tokens, aliases)
    return requirements
