"""Compose a reader overview from actions already present in the report."""

import re

from sage_vllm_daily.daily_report.prose import unexplained_english

_IMPLEMENTATION_DETAIL = re.compile(
    r"(?<![A-Za-z0-9_.])(?:--[A-Za-z][A-Za-z0-9-]*|[a-z][a-z0-9]*_[a-z0-9_]+|"
    r"\d+(?:\.\d+)?\s*(?:[KMG](?:i?B)?(?![A-Za-z0-9])|(?:个\s*)?词元|tokens?\b))"
    r"|(?:CUDA|CANN|HIP|ROCm)\s+\d+\.\d+|(?:不足|超过|达到|少于|大于)\s*\d+\s*(?:个|条|路|张|块)"
    r"|(?:利用率|占用率|并行度|块(?:大小|尺寸)|批(?:大小|尺寸)|并发上限|队列深度)[^。；，]{0,12}\s*\d"
    r"|(?<![A-Za-z0-9_.])\d[\d,]*(?:\.\d+)?\s*(?:个\s*)?(?:(?:BF|FP|INT)\d+\s*)?(?:数值|元素|值)"
    r"|(?:从|由)\s*[\d一二两三四五六七八九十百]+\s*(?:行|列|块)\s*(?:改为|增至|降至|变为)"
    r"|(?:这些|上述|以上|这组)(?:数字|读数|数据)"
)
_BOUNDARY_SIGNALS = {
    "opt_in": re.compile(
        r"可选开关|默认关闭|需(?:要)?显式(?:启用|开启)|需(?:要)?手动(?:启用|开启)"
    ),
    "unreproduced": re.compile(
        r"(?:此前|先前|旧版本|旧版|主线|改动前)"
        r"(?:(?!修复后|改动后|新版本|新版)[^。！？]){0,70}(?:未能?|尚未|没有)[^，。！？]{0,22}复现"
        r"|而非修复确定"
    ),
}
_ARCHITECTURE_PATH = re.compile(
    r"(?:架构|平台|设备)(?:上|下)?(?:自动|默认)?(?:选用|启用|采用|使用|切换(?:到|为))"
    r"[^。！？]{1,55}(?:其他|其余|否则)[^。！？]{0,36}(?:仍(?:走|用|保持)|保持原|回退)"
)
_MODE_CONDITION = re.compile(r"^(?:在)?(?:启用|开启)[^，,；;。！？]{2,26}(?:时|后)[，,]")
_MODE_ALTERNATIVE = re.compile(
    r"(?:显式|手动|关闭|未开启|未启用)[^，,；;。！？]{1,24}(?:仍按原|仍走|保持原|不变|回退)"
)
IMPLEMENTATION_PATH_REVIEW = (
    "\nimplementation_path 是同一来源明确写出的新路径和仍走的另一条路径。"
    "先把条件和它所限制的具体动作对应起来。例子写这项改动的运行方式或效果时，"
    "必须保留决定新路径能否生效的架构、模式或开关；即使未写‘全部’，省略后会让读者"
    "误以为另一条明确保持原样的路径也变了，就退回并指出最短可用的限定。"
    "可换用日常中文，不要求源码名、完整配置或实测设备清单。"
    "主题只概括不同工作各自减少的开销时，不要求罗列每个条件，也不能把单项条件套给其他工作。"
    "仅测过某个设置不等于其他设置不支持，全文仍是依据。"
)
STRUCTURED_OVERVIEW_WRITE = "\n并列的两项写入 lead_parts，分别填各自例子的来源。"
EXAMPLE_BOUND_THEME_WRITE = (
    "\n主题先写读者遇到的具体障碍、重复工作或运行取舍。"
    "同段举两项时，只有两条正文各自都能说明同一个问题，才把它写成共同 lead。"
    "重要方向各不相同时，可分段各写一个，也可将独立任务写成可选的 lead_parts。"
    '用 lead_parts 时 lead 为 null，各项为 {"source_id":"s1","text":"本例的工程问题"}，'
    "数量、顺序和出处与 examples 一一对应。"
    "例子用日常中文说清对象、改动动作和它消除的工作或恢复的能力。"
    "内部布局和数据类型名可换成读者能理解的作用，保留决定动作能否生效的条件。"
)
EXAMPLE_BOUND_THEME_REVIEW = (
    "\ntheme 的 part 每句只允许一个实际例子的来源。"
    "按该来源独立核对整句的工程问题、对象和因果关系。"
    "同一主题句在多个 part 出现时，每条都须支持相同的具体问题。"
    "句中另有其他来源才能说明的任务或代价时，指出应拆开哪一项。"
)


def structured_lead(lead, parts, example_ids):
    """Build the displayed lead and bind each claim to exactly one example."""
    if parts is None:
        return lead, [(source_id, lead) for source_id in example_ids]
    from sage_vllm_daily.daily_report.reader import paragraph as reader_paragraph

    if not isinstance(parts, list) or len(parts) != len(example_ids) or not parts:
        raise ValueError("parallel lead must cover the displayed examples")
    checked = []
    for part, source_id in zip(parts, example_ids, strict=True):
        if (
            not isinstance(part, dict)
            or part.keys() != {"source_id", "text"}
            or part["source_id"] != source_id
            or not isinstance(part["text"], str)
        ):
            raise ValueError("parallel lead source does not match its example")
        text = reader_paragraph(part["text"]).strip().rstrip("。！？；，")
        if len(text) < 4 or re.search(r"[。！？；\n]", text):
            raise ValueError("parallel lead must contain a complete short clause")
        checked.append((source_id, text))
    return "，".join(text for _, text in checked), checked


def _implementation_path_quotes(sentences):
    if architecture := next((s for s in sentences if _ARCHITECTURE_PATH.search(s)), None):
        return (architecture,)
    condition = next((s for s in sentences if _MODE_CONDITION.search(s)), None)
    alternate = next((s for s in sentences if _MODE_ALTERNATIVE.search(s)), None)
    return tuple(dict.fromkeys((condition, alternate))) if condition and alternate else ()


def overview_boundary_cues(sources, source_notes):
    """Quote explicit limits only from sources allowed for each overview sentence."""
    by_source = {}
    for source_id, text in sources.items():
        cues = {}
        sentences = tuple(match[0].strip() for match in re.finditer(r"[^。！？\n]+[。！？]?", text))
        for sentence in sentences:
            for kind, pattern in _BOUNDARY_SIGNALS.items():
                if kind not in cues and pattern.search(sentence):
                    cues[kind] = {"kind": kind, "source_id": source_id, "quote": sentence}
        by_source[source_id] = [
            *cues.values(),
            *(
                {"kind": "implementation_path", "source_id": source_id, "quote": quote}
                for quote in _implementation_path_quotes(sentences)
            ),
        ]
    result = {}
    for key, allowed in source_notes.items():
        cues = [cue for source_id in allowed for cue in by_source.get(source_id, ())]
        if cues:
            result[key] = cues
    return result


def implementation_detail(text):
    """The overview describes operating choices. Exact settings stay in the entry."""
    return (
        bool(_IMPLEMENTATION_DETAIL.search(text))
        or sum(term.isupper() for term in unexplained_english(text)) > 1
    )


_TOPICS = tuple(
    (name, re.compile(pattern, re.I))
    for name, pattern in (
        ("计算图捕获与回放", r"(?:计算图|CUDA\s*图|全图捕获|图捕获|图回放|图重放)"),
        ("模型加载与启动", r"(?:权重|重载|加载模型|检查点加载|加载检查点|启动|预热)"),
        ("请求准入与调度", r"(?:准入|调度|排队)"),
        ("缓存交接与复用", r"(?:前缀(?:复用|命中)|缓存|Mamba\s*检查点|卸载|同机传输|NIXL)"),
        ("稀疏注意力与索引", r"(?:稀疏|MLA|索引器)"),
        ("输入处理", r"(?:输入|预填充|编码器|图像|视频)"),
        ("并行计算与通信", r"(?:并行|切分|分片|通信|归约)"),
        ("算子执行与量化", r"(?:量化|内核|算子|融合|矩阵)"),
        ("生成与输出", r"(?:解码|输出|解析|流式|采样)"),
        ("资源预留与回收", r"(?:显存|缓冲区|工作区|资源|内存|回收)"),
    )
)


def _topic(entry):
    return next((name for name, pattern in _TOPICS if pattern.search(entry["title"])), None)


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

        def best(pool):
            candidates = [
                [entry for entry in pool if id(entry) in available and _topic(entry) == name]
                for name in topics
            ]
            return max(candidates, key=len, default=[])

        def planned_group(pool):
            if not pool:
                return []
            head = pool[0]
            topic = _topic(head)
            if id(head) not in available or topic in used:
                return []
            if topic or len(pool) == 1:
                return [
                    entry for entry in pool if id(entry) in available and _topic(entry) == topic
                ]
            group = best(pool)
            return group if len(group) >= 2 else []

        match = next((group for pool in planned if (group := planned_group(pool))), None)
        if match is None:
            group = best(remaining)
            match = group if len(group) >= 2 else remaining
        group = match[:2]
        used.update(_topic(entry) for entry in group)
        groups.append(group)
        selected = {id(entry) for entry in group}
        remaining = [entry for entry in remaining if id(entry) not in selected]
    return groups


def render_overview(groups):
    """Only the grouping varies. The action and its object travel together."""
    paragraphs = []
    for index, group in enumerate(groups):
        topic = _topic(group[0])
        if any(_topic(entry) != topic for entry in group):
            topic = None
        titles = [entry["title"].strip().rstrip("。！？") for entry in group]
        readable = [title for title in titles if not implementation_detail(title)]
        if readable and len(readable) != len(titles):
            group = [entry for entry, title in zip(group, titles, strict=True) if title in readable]
            titles = readable
        method = group[0].get("optimization", "").split("。", 1)[0].strip()
        if (
            topic
            and 12 <= len(method) <= 55
            and not method.startswith(("它", "该", "原", "同时"))
            and not implementation_detail(method)
            and not re.search(
                r"[；\n]|\b[a-z][a-z0-9]*_[a-z0-9_]+\b|\d+(?:\.\d+)?\s*(?:[%％倍]|[毫微纳]?秒)",
                method,
            )
        ):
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
