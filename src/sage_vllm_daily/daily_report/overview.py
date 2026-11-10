"""Compose a reader overview from actions already present in the report."""

import re

_TOPICS = tuple((name, re.compile(pattern, re.I)) for name, pattern in (
    ("计算图捕获与回放", r"(?:计算图|CUDA\s*图|全图捕获|图捕获|图回放|图重放)"),
    ("缓存交接与复用", r"(?:前缀|缓存|检查点|卸载)"),
    ("模型加载与启动", r"(?:权重|重载|加载模型|启动|预热)"),
    ("请求准入与调度", r"(?:请求|准入|调度|排队)"),
    ("输入处理", r"(?:输入|预填充|编码器|图像|视频)"),
    ("稀疏注意力与索引", r"(?:稀疏|MLA|索引器)"),
    ("并行计算与通信", r"(?:并行|切分|分片|通信|归约)"),
    ("算子执行与量化", r"(?:量化|内核|算子|融合|矩阵)"),
    ("生成与输出", r"(?:解码|输出|解析|流式|采样)"),
    ("资源预留与回收", r"(?:显存|缓冲区|工作区|资源|内存|回收)"),
))


def _topics(entry):
    return {name for name, pattern in _TOPICS if pattern.search(entry["title"])}


def select_themes(entries, planned=(), limit=2):
    """Use the plan where it groups related actions, and prefer distinct themes."""
    remaining = list(entries)
    groups = []
    used = set()
    for _ in range(limit):
        if not remaining:
            break
        available = {id(entry) for entry in remaining}
        topics = [name for name, _ in _TOPICS if name not in used]
        pool = next((
            group for group in planned if len([e for e in group if id(e) in available]) >= 2
            and any(sum(name in _topics(e) and id(e) in available for e in group) >= 2 for name in topics)
        ), remaining)
        candidates = {
            name: [e for e in pool if id(e) in available and name in _topics(e)] for name in topics
        }
        topic = max(candidates, key=lambda name: len(candidates[name]), default=None)
        match = candidates.get(topic, [])
        group = (match if len(match) >= 2 else remaining)[:2]
        if topic and len(match) >= 2:
            used.update(set.intersection(*(_topics(entry) for entry in group)))
        groups.append(group)
        selected = {id(entry) for entry in group}
        remaining = [entry for entry in remaining if id(entry) not in selected]
    return groups


def render_overview(groups):
    """Only the grouping varies. The action and its object travel together."""
    paragraphs = []
    for index, group in enumerate(groups):
        shared = set.intersection(*(_topics(entry) for entry in group))
        topic = next((name for name, _ in _TOPICS if name in shared), None)
        titles = [entry["title"].strip().rstrip("。！？") for entry in group]
        method = group[0].get("optimization", "").split("。", 1)[0].strip()
        if (topic and 12 <= len(method) <= 55 and not method.startswith(("它", "该", "原", "同时"))
                and not re.search(r"[；\n]|\d+(?:\.\d+)?\s*(?:[%％倍]|[毫微纳]?秒)", method)):
            lead = f"{topic}方面，"
            joiner = "，" if re.match(r"(?:改用|改为|将|把|新增|按|用|让)", method) else "。"
            detail = f"{titles[0]}{joiner}{method}。"
            if len(titles) > 1:
                detail += "相关改动还包括" + "、".join(titles[1:]) + "。"
            paragraphs.append(lead + detail)
            continue
        if topic:
            lead = f"{topic}方面，"
        else:
            lead = "本日的改动包括" if index == 0 else "另有改动涉及"
        paragraphs.append(lead + "、".join(titles) + "。")
    return "\n\n".join(paragraphs)
