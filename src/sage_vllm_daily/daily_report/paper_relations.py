"""Conservative source-triggered guards for observed paper relation errors.

These guards cover explicit known relationships, not general semantic correctness.
They only reject prose; they never rewrite source claims or infer measurements.
"""

import re


def paper_relation_issues(fields, sources):
    source = "\n".join(sources.values())
    method = fields["optimization"]
    effect = fields["effects_and_limits"]
    issues = {}
    if re.search(
        r"second WGMMA operation of iteration j.*overlapped with softmax.*iteration j\s*\+\s*1",
        source,
        re.I | re.S,
    ):
        if re.search(
            r"下一(?:个)?块[^。；]{0,30}(?:矩阵乘|GEMM|WGMMA)[^。；]{0,30}当前块[^。；]{0,15}softmax",
            method,
            re.I,
        ):
            issues["optimization"] = (
                "原文是当前迭代的第二次矩阵乘与下一迭代 softmax 重叠；当前/下一对象写反。"
            )
    if (
        re.search(
            r"10 prefill instances.*10 decoding instances.*20 instances of vLLM",
            source,
            re.I | re.S,
        )
        and "75%" in source
    ):
        local = re.search(r"提前拒绝|早期拒绝|early rejection", method, re.I)
        whole = re.search(r"分离|分布式缓存|缓存调度|整套系统|整体架构", method)
        attributed = re.search(r"整套系统|全系统|整体架构|系统级对照", effect)
        if local and not whole and not attributed and re.search(r"75\s*[%％]", effect):
            issues["effects_and_limits"] = (
                "75% 属于整套系统与 vLLM 的对照，不能归因于提前拒绝这一局部策略。"
            )
    if re.search(r"simulator.*real runs.*error is less than 2%", source, re.I | re.S):
        cross = re.search(r"(?:DistServe.*vLLM|vLLM.*DistServe)", effect, re.I)
        own = re.search(
            r"各(?:自|系统).*模拟.*实测|模拟(?:结果)?与(?:实测|真实运行)|模拟器.*(?:实测|真实运行)",
            effect,
        )
        if cross and not own and re.search(r"(?:不到|小于|少于|低于)\s*2\s*(?:个)?百分点", effect):
            issues["effects_and_limits"] = (
                "小于2个百分点比较的是各系统自己的模拟与实测，并非两个系统之间的差异。"
            )
    return issues
