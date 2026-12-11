"""Reject application graphs and training objectives before spending reading slots."""

import re

from .query_plan import has_inference_system_intent


def _target_text(value):
    value = re.sub(r"[\u2010-\u2015]", "-", " ".join(value.split()))
    value = re.sub(r"\btraining[ -]free\b", "", value, flags=re.I)
    value = re.sub(
        r"\bwithout\b[^,;:.]{0,60}\b(?:fine[ -]?tuning|training)\b", "", value, flags=re.I
    )
    value = re.sub(
        r"\bpost[ -]?training\s+(?:(?:model|weight[ -]only)\s+)?quantization\b",
        "quantization",
        value,
        flags=re.I,
    )
    # Measurements/comparators describe evidence, not a second serving target.
    value = re.sub(
        r"\b(?:inference|serving)\s+(?:(?:kernel|runtime|performance|inference|serving)\s+)?"
        r"(?:profiling|profiles?|telemetry|evidence|traces?|benchmarks?|benchmarking|"
        r"evaluations?|metrics?|logs?|measurements?|accuracy|quality)\b",
        "",
        value,
        flags=re.I,
    )
    return re.split(
        r"\b(?:against|versus|baselines?|guided by|evidence from|with|using|via|by|from)\b",
        value,
        maxsplit=1,
        flags=re.I,
    )[0]


def _inference_target(title, abstract, *, system_only=False):
    targets = [_target_text(title)]
    for sentence in re.split(r"[.!?;。；！？\n]", abstract):
        target = _target_text(sentence)
        # Compression/management is a serving objective even when achieved by
        # a trained architecture; bare KV-cache mentions remain insufficient.
        if re.search(
            r"\bkv[ -]cache\s+(?:compression|management|reduction|offload|reuse)\b", target, re.I
        ):
            targets.append(target)
        if re.search(
            r"\b(?:we|our (?:method|system|framework|goal)|this (?:work|paper))\s+"
            r"(?:(?:jointly|also|aim to)\s+)?"
            r"(?:optimi[sz]e|accelerate|improve|reduce|serve|present|propose|develop|design|target)\b|"
            r"\s*(?:我们|本文|本系统).{0,12}(?:优化|提升|改进|降低|设计|提出)",
            sentence,
            re.I,
        ):
            targets.append(target)
    goal = (
        r"\b(?:serving|prefill|decod(?:e|ing)|kv[ -]cache|(?:CUDA|ACL)[ -]graphs?)\b|"
        r"\binference\s+(?:latency|throughput|memory|systems?|runtime|compil\w*|schedul\w*)\b|"
        r"预填充|解码|(?:模型|LLM)服务|图捕获|图重放|KV.{0,2}缓存|推理(?:时延|吞吐|内存|系统|运行时)"
        if system_only
        else r"\b(?:inference|serving|prefill|decod(?:e|ing)|kv[ -]cache|(?:CUDA|ACL)[ -]graphs?)\b|"
        r"推理|预填充|解码|(?:模型|LLM)服务|图捕获|图重放|KV.{0,2}缓存"
    )
    return any(
        re.search(
            goal,
            target,
            re.I,
        )
        for target in targets
    )


def paper_scope_rejection(paper, plan):
    if isinstance(plan, dict):
        from types import SimpleNamespace

        plan = SimpleNamespace(
            originalQuery=plan.get("originalQuery", ""),
            concepts=[SimpleNamespace(terms=c.get("terms", [])) for c in plan.get("concepts", [])],
        )
    if not has_inference_system_intent(plan):
        return None
    title = paper.get("title", "")
    abstract = paper.get("abstract", paper.get("summary", ""))
    text = title + " " + abstract
    inference_target = _inference_target(title, abstract)
    knowledge_object = re.search(
        r"\b(?:knowledge[ -](?:bases?|graphs?|triples?|triplets?)|RDF[ -]triples?|KBQA|KGQA)\b|"
        r"知识库|知识图谱|三元组",
        text,
        re.I,
    )
    question_answering = re.search(
        r"\b(?:question[ -]answering|KBQA|KGQA)\b|\banswer\w*\b.{0,80}\b(?:questions?|queries)\b|"
        r"\b(?:answer|response) (?:accuracy|quality)\b|问答|回答.{0,10}(?:问题|查询)",
        text,
        re.I,
    )
    # Running an LLM to answer KB questions is not itself a serving objective.
    if (
        knowledge_object
        and question_answering
        and not _inference_target(title, abstract, system_only=True)
    ):
        return "paper_outside_inference_systems"
    # These describe the object being optimized, not the mere word 'graph'.
    applications = (
        r"property[ -]graph|text[ -]to[ -]gremlin|graph question answering|"
        r"dynamic text[ -]attributed graphs?|link prediction|graph of reasons|"
        r"database performance anomal|SQL (?:performance|diagnos)|"
        r"(?:mixed[ -]integer|MIP) optim|optimisation[ -]based applications|"
        r"cryptograph|proof protocols?|verifiable inference|Lean verif|"
        r"属性图|知识图谱问答|数据库.*诊断|密码.*证明"
    )
    if re.search(applications, title, re.I) or re.search(
        r"(?:we (?:study|propose|present|address)|our (?:goal|task)|研究目标|本文).{0,100}(?:"
        + applications
        + r")",
        abstract,
        re.I,
    ):
        return "paper_outside_inference_systems"
    # Training goals can be explicit only in the abstract. Scheduling policies
    # and MoE routing alone are not training; look for learning/update targets.
    training = re.search(
        r"\b(?:pre[ -]?training|post[ -]?training|fine[ -]?tuning|training|GRPO|RL|"
        r"reinforcement learning|policy[ -](?:learning|gradients?|optimi[sz]ation|loss)|"
        r"learning(?:\s+\w+){0,3}\s+polic(?:y|ies)|gradient updates?|optimizer steps?|"
        r"reward (?:maximi[sz]ation|updates?|learning)|"
        r"(?:updat(?:e|es|ing)|optimi[sz](?:e|es|ing))\s+(?:(?:policy|model|reward)\s+)?(?:gradients?|rewards?))\b|"
        r"强化学习|训练|策略学习|策略梯度|奖励.{0,8}(?:优化|更新)",
        " ".join(_target_text(part) for part in [title, *re.split(r"[.!?;。；！？\n]", abstract)]),
        re.I,
    )
    if training and not inference_target:
        return "paper_training_only"
    limitations = abstract + " " + " ".join(paper.get("limitations", []))
    if re.search(
        r"(?:not (?:about|an?|studying)|outside|unrelated to|do(?:es)? not (?:study|address))\s*"
        r"(?:LLM |language model )?inference systems?|"
        r"(?:不属于|不研究|不涉及).{0,12}(?:LLM|大模型|语言模型)?推理系统",
        limitations,
        re.I,
    ):
        return "paper_outside_inference_systems"
    return None
