"""Keep explicit operating conditions attached to the action they control."""

import re

_CLAUSE = re.compile(r"[^，,。；;！？\r\n]+")
_SENTENCE = re.compile(r"[^。；;！？\r\n]+")
_BOUND_ACTION = re.compile(r"屏蔽|掩码|截断|裁剪|过滤")
_ITEM_LIMIT = re.compile(
    r"(?:每(?:个|次|条)|各自|自身|较短|本(?:次|条))[^，。；]{0,22}(?:长度|上限|阈值|范围)"
)
_BATCH_LIMIT = re.compile(r"(?:最长|最大|整批|全批)[^，。；]{0,14}(?:长度|上限|阈值|写入|范围)")
_WAIT_AT_USE = re.compile(r"(?:消费|使用|写入)[^。；]{0,22}(?:时|需要)[^。；]{0,12}(?:再|仍)?等待")
_REMOVED_WAIT = re.compile(r"移出关键路径|完全(?:消除|去掉)(?:了)?等待|不再(?:需要)?(?:等待|同步)")
_TRANSFER = re.compile(r"通信|收集|传输|搬运|归约")
_CAN_RELEASE = re.compile(r"(?:可(?:以|能)?|有机会)(?:被)?(?:归还|释放|回收)")
_CLAIMS_RELEASE = re.compile(
    r"(?:把|将)[^。；]{0,20}(?:显存|内存|分配段)[^。；]{0,10}(?:归还|释放|回收)"
)
_PLACE = re.compile(
    r"(?:放回|插回|放入|插入|排在|放在|插到)[^，。；]{0,22}(?:队列|列表|块)"
    r"|按(?:原)?(?:顺序|序)(?:放回|插回|插入)"
)
_RELATIVE_POSITION = re.compile(
    r"(?P<anchor>空(?:闲)?块|未(?:命中|缓存)(?:的)?块|已(?:命中|缓存)(?:的)?块)"
    r"(?:的|之)?(?P<side>[前后])"
)
_PLACEMENT_TITLE = re.compile(r"(?:队列|列表)[^，。；]{0,8}(?:顺序|次序|位置)")
_UNSPLIT_MODE = re.compile(
    r"(?:未(?:被)?|不(?:需要)?|无需)(?:拆分|切分|分段|分片)(?:的)?(?:纯|普通|常规)?解码"
)
_PARALLEL_ROUTE = re.compile(r"(?:走|进入|使用|采用|执行|沿用)[^，。；]{0,14}并行")
_PARALLEL_AXES = {
    "PCP": r"预填充上下文并行|PCP",
    "DCP": r"解码上下文并行|DCP",
    "PP": r"流水(?:线)?并行|PP",
    "TP": r"张量并行|TP",
    "EP": r"专家并行|EP",
    "DP": r"数据并行|DP",
}
_SOURCE_CONDITION = re.compile(r"\bonly (?:for|on|when)\b", re.I)
_SOURCE_DISABLED = re.compile(r"\b(?:without|no)\s+(PCP|DCP|PP|TP|EP|DP)\b", re.I)
_BRANCH_CLAUSE = re.compile(r"[^，,、。；;！？：:\r\n]+")
_NAMED_BRANCH = re.compile(
    r"^\s*(?P<label>[A-Za-z][A-Za-z0-9_-]{2,}|[\u3400-\u9fff]{1,8}(?=模式|场景|路径|后端))"
    r"\s*(?:系列|模式|场景|路径|后端)?(?:下|中|时)?\s*"
    r"(?:前端|工作进程|进程|设备|节点|引擎|线程|缓存|内核|解码器|编码器)?"
    r"(?:仍|只|仅|则|会|改为|改用)(?P<operation>\S.+)"
)
_GENERIC_BRANCH = re.compile(r"^(?:其他|其余|新|旧|原|这|该|现|不同|可选|普通|非|未|超|所有|默认)")
_BRANCH_OPERATION = re.compile(
    r"服务|承接|负责|处理|分发|分配|接收|运行|执行|预填充|存(?:储|放|入|\s*(?:上下文|键值|缓存|数据|KV))|写入|读取|"
    r"同步|握手|协调|保留|跳过|维持|沿用|接管|缓存|只写|仅写|只管|各管|分流"
)
_BRANCH_REFERENCE = re.compile(r"前者|后者|一类|另一类|一种|另一种|一边|另一边|分别|各自")
_PER_UNIT = re.compile(r"(?:每|各)[^，。；]{1,12}(?:一|1)(?:个|台|路|组|名)")
_MEASUREMENT = re.compile(r"实测|测(?:得|试|量)|吞吐|耗时|延迟|成功|准确率|读数|比值")
_LOCAL_HANDSHAKE = re.compile(r"(?:本地|本机|节点内)[^，。；]{0,12}握手")
_SHARED_HANDSHAKE = re.compile(
    r"(?:各|所有|其余|其他)(?:个)?(?:前端|引擎|工作进程|进程|节点|设备)[^，。；]{0,14}"
    r"(?:与|由|随|跟随)[^，。；]{0,14}(?:协调|统筹|握手|调度|同步)"
)
_SHARED_COORDINATION = re.compile(
    r"(?:全局|共享|集中|跨(?:节点|进程|设备))[^，。；]{0,8}(?:协调|统筹|握手|调度|同步)"
    r"|(?:协调|统筹|指挥)[^，。；]{0,12}(?:各|所有|其余|其他|引擎|进程|节点)"
)


def _named_branches_omitted(candidate, original):
    labels = {
        match["label"].casefold()
        for clause in _BRANCH_CLAUSE.findall(original)
        if (match := _NAMED_BRANCH.match(clause))
        and not _GENERIC_BRANCH.match(match["label"])
        and _BRANCH_OPERATION.search(match["operation"])
    }
    if len(labels) < 2:
        return False
    clauses = [
        clause for clause in _BRANCH_CLAUSE.findall(candidate) if not _MEASUREMENT.search(clause)
    ]
    # Recognize concrete branches even when the brief uses pronouns or per-unit assignments.
    # Abstain on partial coverage and leave that judgement to the source reviewer.
    return not (
        sum(bool(_PER_UNIT.search(clause)) for clause in clauses) >= 2
        or any(
            _BRANCH_OPERATION.search(clause)
            and (
                _BRANCH_REFERENCE.search(clause)
                or sum(
                    bool(_BRANCH_OPERATION.search(clause.casefold().partition(label)[2]))
                    for label in labels
                )
                == 1
            )
            for clause in clauses
        )
    )


def parallel_scope_conflict(display, excerpts):
    """Identify a written exclusion of a different parallel axis than the cited exclusion."""
    written = {
        axis
        for axis, label in _PARALLEL_AXES.items()
        if re.search(
            rf"(?:无|没有|不带|(?:未|不)(?:启用|开启|使用))\s*(?:{label})(?![A-Za-z\d])",
            display,
            re.I,
        )
    }
    if len(written) != 1:
        return None
    cited = {
        axis.upper()
        for quote in excerpts
        for clause in re.split(r"[.;\r\n]", quote)
        if _SOURCE_CONDITION.search(clause)
        for axis in _SOURCE_DISABLED.findall(clause)
    }
    if len(cited) == 1 and cited != written:
        return f"原文明确限制的是 {next(iter(cited))}，请核对并行方式，保留限制所对应的动作。"
    return None


def method_scope_conflict(candidate, original, *, complete_entry=False, title=""):
    """Reject only explicit changes of operand, synchronization, placement or routing."""
    original_clauses = _CLAUSE.findall(original)
    clauses = _CLAUSE.findall(candidate)
    item_actions = {
        action[0]
        for clause in original_clauses
        if _ITEM_LIMIT.search(clause)
        for action in _BOUND_ACTION.finditer(clause)
    }
    if any(
        _BATCH_LIMIT.search(clause)
        and not _ITEM_LIMIT.search(clause)
        and {action[0] for action in _BOUND_ACTION.finditer(clause)} & item_actions
        for clause in clauses
    ):
        return "程序按各项自身的边界处理。批内最大值承担另一项作用，不能拿来替代逐项边界。"
    if (
        _WAIT_AT_USE.search(original)
        and _TRANSFER.search(candidate)
        and _REMOVED_WAIT.search(candidate)
    ):
        return "原方法在使用结果时仍等待通信完成。可以说明提前发起或与计算重叠。"
    if not complete_entry:
        if (
            _CAN_RELEASE.search(original)
            and _CLAIMS_RELEASE.search(candidate)
            and not _CAN_RELEASE.search(candidate)
        ):
            return "原方法使符合条件的空闲内存可以归还。概括时保留这一条件。"
        return None
    positions = {
        (match["anchor"].replace("空闲块", "空块"), match["side"])
        for clause in original_clauses
        if _PLACE.search(clause)
        for match in _RELATIVE_POSITION.finditer(clause)
    }
    if len(positions) == 1 and (_PLACE.search(candidate) or _PLACEMENT_TITLE.search(title)):
        placed = {
            (match["anchor"].replace("空闲块", "空块"), match["side"])
            for match in _RELATIVE_POSITION.finditer(candidate)
        }
        if not positions <= placed:
            anchor, side = next(iter(positions))
            return f"保留放回的位置关系，具体在{anchor}的{side}面。"
    if any(
        _UNSPLIT_MODE.search(clause) and _PARALLEL_ROUTE.search(clause)
        for clause in _SENTENCE.findall(original)
    ) and not any(
        _UNSPLIT_MODE.search(clause) and _PARALLEL_ROUTE.search(clause)
        for clause in _SENTENCE.findall(candidate)
    ):
        return "保留未拆分的解码也进入并行路径这一项改动。"
    branches_omitted = _named_branches_omitted(candidate, original)
    shared_omitted = (
        _LOCAL_HANDSHAKE.search(original)
        and _SHARED_HANDSHAKE.search(original)
        and _LOCAL_HANDSHAKE.search(candidate)
        and not (_SHARED_HANDSHAKE.search(candidate) or _SHARED_COORDINATION.search(candidate))
    )
    if branches_omitted and shared_omitted:
        return "写明各模式各自处理什么，并保留与本地握手分开的共同协调方式。"
    if branches_omitted:
        return "写明各分支各自的动作或处理范围。效果里只列分支的测试读数不能说明实际做法。"
    if shared_omitted:
        return "原方法同时说明本地握手和多个进程的共同协调。保留后者的参与方和职责。"
    return None
