"""Reject application graphs and training objectives before spending reading slots."""

import re

from .query_plan import has_inference_system_intent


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
    training_title = re.sub(
        r"\bpost[ -]training\s+(?:(?:model|weight[ -]only)\s+)?quantization\b",
        "quantization",
        title,
        flags=re.I,
    )
    training = re.search(
        r"\b(?:RL|GRPO|reinforcement learning|post[ -]training)\b", training_title, re.I
    )
    joint = re.search(
        r"(?:training|RL)\s*(?:and|&|/)\s*(?:inference|serving)|"
        r"(?:inference|serving)\s*(?:and|&|/)\s*(?:training|RL)",
        title,
        re.I,
    )
    serving_target = re.search(
        r"(?:serving|inference|decoding).{0,50}(?:RL|rollouts)|"
        r"(?:RL|rollouts).{0,30}(?:serving|inference|decoding)",
        title,
        re.I,
    )
    if (
        training
        and not joint
        and not serving_target
        and re.search(
            r"GRPO|optimizer step|gradient|post[ -]training|reinforcement learning|RL training",
            text,
            re.I,
        )
    ):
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
