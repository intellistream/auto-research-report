"""Conservative source-triggered guards for observed paper relation errors.

These guards cover explicit known relationships, not general semantic correctness.
They only reject prose; they never rewrite source claims or infer measurements.
"""

import re


def paper_relation_findings(fields, sources):
    source = "\n".join(sources.values())
    method = fields["optimization"]
    effect = fields["effects_and_limits"]
    issues = {}
    for text in sources.values():
        paired_hardware = re.search(
            r"single[- ]node experiments were (?:conducted|performed).*?\bNVIDIA\s+"
            r"(?P<single>[A-Z]+\d+[A-Z]*)\b.*?"
            r"multi[- ]node experiments were (?:conducted|performed).*?\bNVIDIA\s+"
            r"(?P<multi>[A-Z]+\d+[A-Z]*)\b",
            text,
            re.I | re.S,
        )
        if (
            paired_hardware
            and paired_hardware["single"] != paired_hardware["multi"]
            and re.search(r"单节点|单机", effect)
            and re.search(r"双节点|多节点|双机|多机|跨机", effect)
            and re.search(r"加速|提速|吞吐|时延|耗时", effect)
        ):
            comparisons = (
                (r"单节点|单机", paired_hardware["single"]),
                (r"双节点|多节点|双机|多机|跨机", paired_hardware["multi"]),
            )
            if any(
                not re.search(
                    rf"(?:{name})[^，。；]{{0,24}}(?:\b|\dx){device}\b",
                    effect,
                    re.I | re.ASCII,
                )
                for name, device in comparisons
            ):
                issues["comparison"] = (
                    f"论文分别在 {paired_hardware['single']} 和 {paired_hardware['multi']} 上测量，"
                    "请将不同设备配置与单机、跨机读数分别配对。"
                )
        if not re.search(r"(?im)^Table \d+: .*inference speed comparison between .* and ", text):
            continue
        # A complete model comparison cannot by itself measure the effect of
        # reusing one part of the computation. A component-level ablation may.
        local_cache = r"缓存|复用|\bcach\w*\b|\breus\w*\b"
        if (
            re.search(local_cache, fields.get("title_zh", ""), re.I)
            and re.search(local_cache, method, re.I)
            and re.search(
                r"(?:缓存|复用)[^。；，]{0,20}(?:后|使|让|带来|减少)|"
                r"(?:benefit|improvement|speedup)\s+(?:of|from)\s+(?:reus|cach)",
                effect,
                re.I,
            )
            and not re.search(
                r"\b(?:with(?:out)? cach(?:e|ing)|cach(?:e|ing) ablation|reus(?:e|ing) ablation)\b",
                source,
                re.I,
            )
        ):
            issues["attribution"] = (
                "引用表比较的是两个完整模型的推理速度；没有单独测量缓存或复用的收益。"
            )
        ratios = [
            float(match[1])
            for line in text.splitlines()
            if re.match(r"^\s*\d+(?:\.\d+)?\s*[BM]\s*\|", line, re.I)
            and (match := re.search(r"[×x]\s*(\d+(?:\.\d+)?)%", line.split("|")[-1]))
        ]
        if (
            len(ratios) >= 3
            and any(later < earlier for earlier, later in zip(ratios, ratios[1:]))
            and re.search(r"(?:规模|模型)越大[^。；]{0,14}(?:差距|开销|损失)越小", effect)
        ):
            issues["comparison"] = "原表中至少有相邻两档的相对差距扩大。可写总体趋势，并保留例外。"
    if re.search(
        r"second WGMMA operation of iteration j.*overlapped with softmax.*iteration j\s*\+\s*1",
        source,
        re.I | re.S,
    ):
        if re.search(
            r"(?:下一(?:个)?(?:块|轮|迭代)|next\s+(?:tile|block|iteration))[^。；.]{0,40}(?:矩阵乘|matrix multiplication|GEMM|WGMMA)[^。；.]{0,40}(?:当前(?:块|轮|迭代)|current\s+(?:tile|block|iteration))[^。；.]{0,20}softmax",
            method,
            re.I,
        ):
            issues["sequence"] = (
                "原文是当前迭代的第二次矩阵乘与下一迭代 softmax 重叠；当前/下一对象写反。"
            )
    if re.search(
        r"limit the size of expert parallelism\s*\(EP\)\s*to (?:four|4)\b"
        r"[^\n]{0,250}\bscale beyond (?:four|4) GPUs\b"
        r"[^\n]{0,160}\bcombin\w* tensor parallelism",
        source,
        re.I,
    ) and re.search(
        r"(?:专家并行|(?<![A-Za-z])EP(?![A-Za-z]))(?:的?(?:规模|度|卡数))?\s*"
        r"(?:超过|超出|大于|多于)\s*(?:四|4)\s*(?:张\s*)?(?:卡|(?:块\s*)?GPU(?![A-Za-z0-9]))"
        r"|\b(?:expert parallelism|EP)(?: degree| size)?\s+"
        r"(?:exceeds?|above|beyond|over)\s+(?:four|4)\s+GPUs\b",
        method,
        re.I,
    ):
        issues["sequence"] = "原文把专家并行度限制为四。超过四张 GPU 指总卡数，这时才结合张量并行。"
    if (
        re.search(
            r"10 prefill instances.*10 decoding instances.*20 instances of vLLM",
            source,
            re.I | re.S,
        )
        and "75%" in source
    ):
        local = re.search(r"提前拒绝|早期拒绝|early[ -]rejection", method, re.I)
        whole = re.search(
            r"分离|分布式缓存|缓存调度|整套系统|整体架构|disaggregat|whole system", method, re.I
        )
        attributed = re.search(
            r"整套系统|全系统|整体架构|系统级对照|whole system|system-level", effect, re.I
        )
        if local and not whole and not attributed and re.search(r"75\s*[%％]", effect):
            issues["attribution"] = (
                "75% 属于整套系统与 vLLM 的对照，不能归因于提前拒绝这一局部策略。"
            )
    if re.search(r"simulator.*real runs.*error is less than 2%", source, re.I | re.S):
        cross = re.search(r"(?:DistServe.*vLLM|vLLM.*DistServe)", effect, re.I)
        own = re.search(
            r"各(?:自|系统).*模拟.*实测|模拟(?:结果)?与(?:实测|真实运行)|模拟器.*(?:实测|真实运行)|(?:each|own).*simulat.*(?:real|measured)",
            effect,
            re.I,
        )
        if (
            cross
            and not own
            and re.search(
                r"(?:不到|小于|少于|低于)\s*2\s*(?:个)?百分点|less than\s+(?:2|two)\s+percentage points",
                effect,
                re.I,
            )
        ):
            issues["comparison"] = (
                "小于2个百分点比较的是各系统自己的模拟与实测，并非两个系统之间的差异。"
            )
    return issues


def paper_relation_issues(fields, sources):
    return {
        "optimization" if key == "sequence" else "effects_and_limits": note
        for key, note in paper_relation_findings(fields, sources).items()
    }
