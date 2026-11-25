"""Keep overview claims within their approved report fields and cited scope."""

import re

_DISK = re.compile(r"落盘|磁盘|固态盘|硬盘|非易失(?:介质|存储)|\b(?:disk|SSD|NVMe)\b", re.I)
_GAIN = r"(?:降低|缩短|压低|减少|减小|改善)"
_GAIN_BEFORE = re.compile(_GAIN + r"[^，,；;。！？]{0,12}$")
_GAIN_AFTER = re.compile(r"^[^，,；;。！？]{0,27}(?:下降|降低|缩短|减少|降至|降到|变短)")
_BARE_GAIN = re.compile(
    _GAIN + r"(?:了)?\s*(?:(?:显存|内存)(?:占用)?(?:和|与|及|以及|、)\s*)?"
    r"(?:(?:总体|整体)的?)?(?:延迟|时延)"
    r"|(?:^|[，,])\s*(?:总体|整体)?(?:延迟|时延)(?:也)?(?:下降|降低|缩短)"
)
_NOT_OBSERVED = re.compile(
    r"未(?:给出|提供|报告|测量|实测|验证|证明|测试|跑过)|尚未|没有(?:测|验证|结果|对照)"
    r"|无法(?:确认|证明)|不足以(?:确认|证明)|不(?:能)?代表"
    r"|仅(?:预计|估计)|(?:预计|有望|旨在|目标是|计划|为的是)"
    r"|(?:没有|未(?:见|观察到)?)(?:降低|下降|缩短|改善)"
)
_STABLE = re.compile(r"^[^，,；;。！？]{0,14}(?:不变|持平|无变化|未变|相近|仅有波动)")
_DURATION_CHANGE = re.compile(
    r"(?:由|从)\s*(?:约\s*)?\d+(?:\.\d+)?\s*(?:毫秒|微秒|秒|分钟|ms\b|us\b|s\b)"
    r"\s*(?:降|减|缩短)(?:至|到|为)"
)
_SCOPES = {
    "first_token": re.compile(
        r"首(?:字|个?词元|个?令牌|\s*token)(?:的)?(?:等待|延迟|时延|时间|耗时)|\bTTFT\b",
        re.I,
    ),
    "token_interval": re.compile(
        r"(?:词元|令牌)间隔|每(?:个)?输出(?:词元|令牌)(?:的)?(?:耗时|时间|时延|延迟)|\b(?:ITL|TPOT)\b",
        re.I,
    ),
    "request": re.compile(
        r"(?:端到端|整次请求|完整请求|请求响应|整体服务)(?:的)?(?:延迟|时延|耗时|用时|时间)"
    ),
    "startup": re.compile(
        r"(?:引擎|服务|进程|模型)(?:的)?(?:启动|初始化|就绪|加载)(?:的)?(?:延迟|时延|耗时|用时|时间)?"
        r"|(?:启动|初始化|加载)(?:的)?(?:延迟|时延|耗时|用时|时间)"
    ),
}
_LATENCY_LABELS = {
    "first_token": "首词元等待",
    "token_interval": "词元间隔或每个输出词元耗时",
    "request": "端到端请求耗时",
    "startup": "启动阶段耗时",
    "bare": "请求延迟",
}
_CLAUSE_BREAK = re.compile(r"[，；;。！？\r\n]|,(?!\d)")
_ROUTE = re.compile(
    r"分流|切换|分别(?:走|用|采用)|(?:选|挑)(?:择|用)?[^，。；]{0,12}(?:算子|内核|路径|预算图)"
)
_AXES = {
    "可见历史长度": re.compile(
        r"逻辑可见(?:的)?\s*(?:KV|键值)\s*(?:缓存\s*)?长度"
        r"|(?:历史|已缓存|已见|可见|已有)[^，。；]{0,6}(?:词元数|前缀(?:长度|长短)|缓存长度)",
        re.I,
    ),
    "当前块长度": re.compile(
        r"(?:当前|本次)?(?:分块|输入块|该块)(?:的)?(?:长度|长短|大小|词元数)"
        r"|短块[^，。；]{0,9}长块|长块[^，。；]{0,9}短块",
    ),
    "整批大小": re.compile(
        r"(?:整批|全批|批次)(?:的)?(?:大小|预算|词元总数|总词元数)|批内总词元数"
    ),
    "单项大小": re.compile(r"(?:单张|每张|单个|每个)(?:图片|图像|样本)(?:的)?(?:大小|长度|词元数)"),
}
_GATE = re.compile(
    r"(?:仅|只)(?:当|在)(?P<condition>[^，；。！？\r\n]{4,76}?)(?:时|的调用中|的配置下)"
    r"(?:才|启用|生效|成立|走|使用|适用)"
)
_ALTERNATE = re.compile(
    r"否则|(?:其他|其余|不满足|未开启|未启用)[^。；]{0,28}(?:仍|保持|沿用|回退)"
)
_SHAPE_GATE = re.compile(r"形状[^，；。]{0,12}(?:匹配|模式条件|条件)|布局[^，；。]{0,10}匹配")
_SHAPE_RETAINED = re.compile(
    r"形状|布局匹配|符合(?:条件|要求)|满足(?:条件|要求)|适用(?:的)?(?:形状|模式|配置|场景)"
)
_SWITCH_GATE = re.compile(
    r"(?:启用|开启|打开)\s*(?P<name>[\u3400-\u9fffA-Za-z0-9 /_-]{2,22}?)(?:且|并|时|$)"
)
_ACTION = re.compile(
    r"打分|选择|筛选|写入|复制|合并|分片|回传|草稿数|主机|内核|重放|捕获|预留|"
    r"传输|搬运|分配|计算|投影|握手|缓存|专家|路由|读取|索引"
)
_SERVICE_GAIN = re.compile(
    r"(?:整机|端到端|全链路|服务)[^，,；;。！？]{0,10}"
    r"(?:提速|加速|(?:吞吐|性能)[^，,；;。！？]{0,7}(?:提高|提升|改善|上升))"
    r"|(?:提高|提升|改善)[^，,；;。！？]{0,6}(?:整机|端到端|全链路|服务)(?:的)?(?:吞吐|性能)"
)
_LOCAL_MEASUREMENT = re.compile(
    r"(?:微基准|专项测量|隔离(?:试验|测试|用例)|局部(?:内核|算子|显存)|(?:元数据|内核)阶段)"
)
_SERVICE_LIMIT = re.compile(
    r"(?:整机|端到端|全链路|服务|自然步间隔|解码吞吐)[^，。；]{0,18}"
    r"(?:变化很小|变化不大|基本不变|未(?:测|验证|发现明显变化)|没有明显变化|无明显改善)"
    r"|(?:未给出|未实测|未测量|未验证|不代表|并非)[^，。；]{0,12}(?:整机|端到端|全链路|服务)"
    r"|并非生产前后对照"
)
_SERVICE_DENIAL = re.compile(
    r"(?:没有|未(?:见|发现|能)?)(?:提高|提升|加速|提速|改善)"
    r"|(?:不能|不可|不足以|无法)(?:说明|证明|认为|归为|视为|认定)"
)
_HARDWARE_LABEL = r"(?:gfx\d{3,4}|sm[_ ]?\d{2,3}|mi\d{3}[a-z]?)"
_HARDWARE = re.compile(rf"(?<![a-z0-9]){_HARDWARE_LABEL}(?![a-z0-9])", re.I)
_EXCLUSIVE_HARDWARE = re.compile(rf"^\s*[-*]\s*({_HARDWARE_LABEL})\s+only\s*[;.]?\s*$", re.I)
_HARDWARE_PREFIX = re.compile(
    rf"^\s*(?:仅在|只在|在)?\s*{_HARDWARE_LABEL}\s*(?:上|下|部署中)\s*$", re.I
)
_CHINESE_WIDTHS = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "六": 6,
    "八": 8,
    "十六": 16,
    "三十二": 32,
    "六十四": 64,
}
_TP_WIDTH = r"(?<![a-z0-9])TP\s*(\d+)(?![a-z0-9])"
_PARALLEL_WIDTH = re.compile(
    rf"{_TP_WIDTH}|(\d+|六十四|三十二|十六|[一二两三四六八])\s*(?:路|卡)",
    re.I,
)
_TENSOR_PARALLEL = re.compile(rf"张量并行|{_TP_WIDTH}", re.I)
_PARALLEL_EXPANSION = re.compile(
    r"放宽|放开|扩展|扩大|新增支持|改走|也(?:能|可)?(?:走|采用|启用|支持|使用)"
)
_RETAINED_LIMIT = re.compile(
    r"仍(?:然)?\s*(?:限|只|仅)|限制[^，。；]{0,10}(?:不变|保留)|保留[^，。；]{0,10}限制"
)
_HARDWARE_SCOPE = re.compile(
    r"(?:适用|受支持|受限|限定)(?:的)?(?:硬件|架构|设备)"
    r"|(?:满足|符合)(?:硬件|架构|设备)(?:条件|要求)|支持(?:此|该)路径的(?:硬件|架构|设备)"
)


def _gain_scopes(text):
    scopes = set()
    for clause in _CLAUSE_BREAK.split(text):
        if _NOT_OBSERVED.search(clause):
            continue
        if _BARE_GAIN.search(clause):
            scopes.add("bare")
        for kind, pattern in _SCOPES.items():
            for match in pattern.finditer(clause):
                before, after = clause[: match.start()], clause[match.end() :]
                suffix_gain = (
                    _DURATION_CHANGE.match(after)
                    if kind == "startup" and not re.search(r"延迟|时延|耗时|用时|时间", match[0])
                    else _GAIN_AFTER.match(after)
                )
                if not _STABLE.match(after) and (_GAIN_BEFORE.search(before) or suffix_gain):
                    scopes.add(kind)
    return scopes


def _routing_axes(text):
    return {
        axis
        for clause in _CLAUSE_BREAK.split(text)
        if _ROUTE.search(clause)
        for axis, marker in _AXES.items()
        if marker.search(clause)
    }


def _service_gain(text):
    return any(
        _SERVICE_GAIN.search(clause)
        and not (_NOT_OBSERVED.search(clause) or _SERVICE_DENIAL.search(clause))
        for clause in _CLAUSE_BREAK.split(text)
    )


def _parallel_widths(text):
    widths = set()
    for tp, width in _PARALLEL_WIDTH.findall(text):
        label = tp or width
        widths.add(int(label) if label.isdecimal() else _CHINESE_WIDTHS[label])
    return widths


def _retained_hardware_limits(text):
    limits = set()
    for clause in _CLAUSE_BREAK.split(text):
        if not _RETAINED_LIMIT.search(clause):
            continue
        hardware = set(_HARDWARE.findall(clause.lower()))
        widths = _parallel_widths(clause)
        if len(hardware) == len(widths) == 1:
            limits.add((hardware.pop(), widths.pop()))
    return limits


def _parallel_deployment_issue(claim, row):
    if not _PARALLEL_EXPANSION.search(claim):
        return None
    method = row.get("optimization") or ""
    limits = _retained_hardware_limits(method)
    if len(limits) != 1:
        return None
    restricted, width = next(iter(limits))
    expanded = {
        count for count in _parallel_widths(claim) & _parallel_widths(method) if count > width
    }
    if not expanded:
        return None
    excerpts = tuple(row.get("method_excerpts") or ())
    if not any(
        _TENSOR_PARALLEL.search(text) for text in (method, row.get("problem") or "", *excerpts)
    ):
        return None
    if (restricted, width) in _retained_hardware_limits(claim) or _HARDWARE_SCOPE.search(claim):
        return None
    clauses = _CLAUSE_BREAK.split(claim.lower())
    for index, clause in enumerate(clauses):
        if not expanded & _parallel_widths(clause):
            continue
        previous = clauses[index - 1] if index else ""
        scoped = previous + clause if _HARDWARE_PREFIX.fullmatch(previous) else clause
        if set(_HARDWARE.findall(scoped)) - {restricted}:
            return None
    targets = {
        match[1]
        for excerpt in excerpts
        if _TENSOR_PARALLEL.search(excerpt)
        and expanded & _parallel_widths(excerpt)
        and restricted in excerpt.lower()
        for line in excerpt.lower().splitlines()
        if (match := _EXCLUSIVE_HARDWARE.fullmatch(line))
    } - {restricted}
    old_limit = f"原方法中 {restricted} 仍限 {width} 路。"
    if len(targets) == 1:
        return f"这项并行扩展仅适用 {next(iter(targets))}。{old_limit}"
    return f"{old_limit}请保留扩展到的硬件范围。"


def _implementation_issues(claim, method):
    original = _routing_axes(method)
    if len(original) == 1 and (substituted := _routing_axes(claim) - original):
        expected = next(iter(original))
        wrong = "、".join(axis for axis in _AXES if axis in substituted)
        yield f"原方法按{expected}选路径，本句把分流依据写成{wrong}。保留判定对象，可省去具体阈值。"
    expected_actions = set(_ACTION.findall(method))
    written_actions = set(_ACTION.findall(claim))
    if len(expected_actions & written_actions) < 2:
        return
    for gate in _GATE.finditer(method):
        if not _ALTERNATE.search(method, gate.end(), gate.end() + 90):
            continue
        condition = gate["condition"]
        if _SHAPE_GATE.search(condition) and not _SHAPE_RETAINED.search(claim):
            yield "此动作有明确的形状或模式门槛，其他配置仍走原路径。例句保留适用条件，不必复述参数。"
        if switch := _SWITCH_GATE.search(condition):
            label = switch["name"].strip()
            stated = re.search(
                rf"(?:启用|开启|打开)\s*{re.escape(label)}|{re.escape(label)}(?:开关)?已开", claim
            )
            if not stated:
                yield f"此动作要求启用{label}。复述动作时保留这个启用条件。"


def overview_scope_issues(claim, approved_fields):
    """Object to explicit claims beyond the permitted entries, without adding a model call."""
    entries = tuple(approved_fields)
    if not entries:
        return ()
    issues = []
    if _DISK.search(claim) and not any(
        _DISK.search(row.get(field) or "")
        for row in entries
        for field in ("title", "title_zh", "problem", "optimization", "effects_and_limits")
    ):
        issues.append(
            "本句写到落盘或磁盘，但允许引用的条目没有该存储介质。按条目写具体的中间结果、缓冲或搬运。"
        )
    requested = _gain_scopes(claim)
    if requested and all(row.get("effects_and_limits") for row in entries):
        supported = set().union(*(_gain_scopes(row["effects_and_limits"]) for row in entries)) - {
            "bare"
        }
        if supported & {"first_token", "token_interval", "request"}:
            supported.add("bare")
        missing = requested - supported
        if missing:
            labels = "、".join(label for key, label in _LATENCY_LABELS.items() if key in missing)
            issues.append(
                f"允许引用的效果栏没有支持所称的{labels}下降。按已写明的指标及范围陈述，或只写省去的工作。"
            )
    if len(entries) == 1:
        row = entries[0]
        issues.extend(_implementation_issues(claim, row.get("optimization") or ""))
        if issue := _parallel_deployment_issue(claim, row):
            issues.append(issue)
        effect = row.get("effects_and_limits") or ""
        if (
            _service_gain(claim)
            and _LOCAL_MEASUREMENT.search(effect)
            and _SERVICE_LIMIT.search(effect)
            and not _service_gain(effect)
        ):
            issues.append(
                "原文区分局部测量与服务结果。本句保留测量的具体环节，不把局部收益扩大到整机或服务。"
            )
    return tuple(issues)
