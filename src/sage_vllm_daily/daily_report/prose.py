"""Project checked evidence into the three fields of the daily report."""

import re

from sage_vllm_daily.contracts.reader_receipts import (
    READER_EXCEPTION_DETAIL as _EXCEPTION_DETAIL,
)
from sage_vllm_daily.contracts.reader_receipts import READER_FILE_PATH as _FILE_PATH
from sage_vllm_daily.editorial.mechanisms import validate_mechanisms
from sage_vllm_daily.editorial.protected_results import UnitPacket, assemble_results, render_unit
from sage_vllm_daily.review.rules import _ACCELERATOR_MODEL, _ACCELERATOR_PREFIX

_NUMBER = re.compile(r"(?<!\d)[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:\s*[%％])?")
_STANDALONE_NUMBER = re.compile(
    r"(?<![A-Za-z0-9_.])[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:\s*[%％])?"
)
PROSE_FIELDS = ("problem", "optimization", "effects_and_limits")
PLAIN_FIELDS = ("problem", "optimization")
UNWRITTEN_READER_FIELD = "这一栏的中文说明尚未整理完成，具体内容见来源。"
PLAIN_TERMS = frozenset(
    "CPU GPU NPU KV Prefill Decode FP8 FP16 FP32 BF16 INT4 INT8 LoRA CUDA ROCm CANN "
    "Triton PyTorch Python Rust JSON HCCL PCIe NVLink SSD TCP HTTP API RoPE Mamba PLE "
    "vLLM vLLM-Ascend Ascend DeepSeek Qwen GLM Gemma Llama GPT OpenAI MoE KDA GDN DFlash "
    "Mooncake NIXL MiniMax Kimi GPTQ JIT AWQ CT NVFP4 MXFP4 MLA MTP DCP FA3 XPU "
    "SLO TTFT TPOT ITL QPS LRU AITER FlashAttention".split()
)
_PLAIN_TERM_SPELLINGS = frozenset(term.casefold() for term in PLAIN_TERMS)
_LATIN_TERM = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?")
_PAPER_LATIN_TERM = re.compile(
    r"[A-Za-zÀ-ÖØ-öø-ɏ0-9_](?:[A-Za-zÀ-ÖØ-öø-ɏ0-9_.-]*[A-Za-zÀ-ÖØ-öø-ɏ0-9_])?"
)
_MODEL_OR_HARDWARE = re.compile(
    r"(?:DeepSeek|Qwen|GLM|Gemma|Llama|GPT|MiniMax|Kimi)[-0-9][A-Za-z0-9.-]*|"
    r"(?:TP|DP|PP|EP|DEP|PCP|DCP)\d+|[ABHL]\d{1,3}|GB\d{2,3}|\d{3}[ABP]|"
    r"V\d+(?:\.\d+)*|\d+(?:\.\d+)?(?:K|B|KiB|MiB|GiB|KB|MB|GB|ms|us)|W\d+A\d+|(?:FP|BF)\d+x\d+",
    re.I,
)
_ARCHITECTURE_NAME = re.compile(r"MI\d{3}[A-Za-z]{0,2}|gfx\d{2,4}[a-z]?|SM\d{2,3}[a-z]?", re.I)
_BYTE_READING = re.compile(r"(?<![A-Za-z0-9_.])\d[\d,.]*[ \t]*(?:[KMGT](?:i)?B)(?![A-Za-z0-9_./-])")
_QUALIFIED_NAME = re.compile(r"\b(?:[A-Za-z_]\w*\.){2,}([A-Za-z_]\w*)\b")
_NO_TEST_PERFORMED = re.compile(
    r"未测|没(?:有)?测(?:过|量)|"
    r"(?:未|没有)(?:在[^。；，]{1,36})?(?:(?:执行|进行|开展|做)(?:过)?[^。；，]{0,12})?(?:测试|测量|验证)"
)


def _numeric_literals(text, pattern=_NUMBER):
    return {
        re.sub(r"[\s,]", "", n).replace("−", "-").replace("％", "%") for n in pattern.findall(text)
    }


def unexplained_english(text):
    return sorted(
        {
            term
            for term in _LATIN_TERM.findall(_BYTE_READING.sub(" ", text))
            if re.search(r"[A-Za-z_]", term)
            and term.casefold() not in _PLAIN_TERM_SPELLINGS
            and not _MODEL_OR_HARDWARE.fullmatch(term)
        }
    )


def paper_result_names(text, sources):
    # A numbered original paper table carries method names and metric labels.
    # Keep those labels verbatim so the reader can identify the reported values.
    # Generic English prose and names absent from the evidence still count.
    table_labels = set()
    tables = [source for source in sources if re.match(r"Table [1-9]\d*\r?\n", source)]
    for source in tables:
        for index, line in enumerate(line for line in source.splitlines() if "|" in line):
            cells = line.split("|")
            for cell in cells if index == 0 else cells[:1]:
                label = re.sub(r"\s*(?:[↑↓]|\[colspan=[^\]]+\]).*$", "", cell).strip()
                if _PAPER_LATIN_TERM.fullmatch(label) and not label.islower():
                    table_labels.add(label)
    if tables:
        # Mixed-case, acronyms and model identifier spellings can also occur in
        # the prose around figures. Match complete literal tokens in the source.
        declared = {name for source in sources for name in _LATIN_TERM.findall(source)}
        table_labels.update(
            name
            for name in unexplained_english(text)
            if name in declared
            and name[0].isupper()
            and (any(char.isupper() or char.isdecimal() for char in name[1:]) or "-" in name)
        )
    return table_labels


def without_paper_result_names(text, sources):
    labels = paper_result_names(text, sources)
    return _PAPER_LATIN_TERM.sub(lambda match: "" if match[0] in labels else match[0], text)


def source_terms_readable(text, sources):
    """Allow a short list of literal source names in otherwise Chinese pending prose."""
    sources = tuple(sources)
    terms = unexplained_english(without_paper_result_names(text, sources))
    architectures = {term for term in terms if _ARCHITECTURE_NAME.fullmatch(term)}
    if not terms:
        return True
    other = set(terms) - architectures
    return (
        len(other) <= 2
        and re.search(r"[\u4e00-\u9fff]", text) is not None
        and _FILE_PATH.search(text) is None
        and all(any(term in source for source in sources) for term in other)
        and all(
            any(
                re.search(rf"(?<![\w-]){re.escape(term)}(?![\w-])", source, re.I | re.ASCII)
                for source in sources
            )
            for term in architectures
        )
    )


def _accelerator_singular(term):
    # Tokenisation keeps compact spellings (8-H100, NVIDIAH100) together.
    model = re.fullmatch(rf"(?:\d+[x-])?{_ACCELERATOR_PREFIX}({_ACCELERATOR_MODEL})", term, re.I)
    if model:
        term = model[1]
    # A100s and H100s are plurals. Keep upper-case suffixes and L40S
    # (including its lower-case spelling) as part of the model identifier.
    match = re.fullmatch(r"((?i:GB|[ABHV])\d{3})s?", term)
    return match[1] if match else term


def unsupported_source_literals(text, sources):
    """Known generic vocabulary is safe; concrete identifiers must occur in evidence."""
    sources = tuple(sources)
    declared = {
        _accelerator_singular(term).casefold()
        for source in sources
        for term in _LATIN_TERM.findall(source)
    }
    commands = {
        command
        for command in re.findall(r"(?<![\w-])--[a-z][a-z0-9-]*(?:=[\w.-]+)?", text)
        if not any(command in source for source in sources)
    }
    return sorted(
        commands
        | {
            term
            for term in _LATIN_TERM.findall(text)
            if re.search(r"[A-Za-z]", term)
            and term.casefold() not in _PLAIN_TERM_SPELLINGS
            and _accelerator_singular(term).casefold() not in declared
            and (
                _MODEL_OR_HARDWARE.fullmatch(term)
                or _ARCHITECTURE_NAME.fullmatch(term)
                or "_" in term
                or any(char.isupper() for char in term[1:])
            )
        }
    )


def plain_chinese_fallback(fields):
    return {key: UNWRITTEN_READER_FIELD for key in PLAIN_FIELDS if unexplained_english(fields[key])}


def entry_writer_material(material):
    if not material.get("reader_view"):
        return material
    fields = dict(material["fields"])
    for key in PLAIN_FIELDS:
        # Keep the full evidence for review. The writer needs the action and its
        # outcome, not the implementation coordinates or the raw error payload.
        text = _EXCEPTION_DETAIL.sub(r"\1", fields[key])
        text = _FILE_PATH.sub(r"\1", text)
        fields[key] = _QUALIFIED_NAME.sub(r"\1", text)
    return {
        **material,
        "fields": fields,
        **({"allowed_reader_terms": sorted(PLAIN_TERMS)} if material.get("plain_chinese") else {}),
    }


def dense_prose_fields(draft):
    return {
        key: draft[key]
        for key in ("problem", "optimization")
        if key in draft and len(draft[key]) > 120
    }


def entry_prose_material(title, fields, packet, effects_ids, *, reader_view=False):
    effects = [unit for unit in packet.units if unit.unit_id in effects_ids]
    summarized = {}
    projected = {}
    repeated = []
    for unit in effects:
        if unit.repeated is None:
            continue
        series = unit.repeated
        old, new = series.baseline.values, series.candidate.values
        if not reader_view or not (max(old) < min(new) or max(new) < min(old)):
            repeated.append(series.model_dump(mode="json"))
            continue
        # Use observed extrema only when every run supports the same direction.
        ranges = []
        for arm in (old, new):
            low, high = min(arm), max(arm)
            value = format(low, "f") if low == high else f"{low:f}–{high:f}"
            ranges.append(f"{value} {series.unit}")
        summarized[unit.unit_id] = ranges
    if summarized:
        fields = dict(fields)
        for unit in effects:
            if unit.unit_id in summarized:
                baseline, candidate = summarized[unit.unit_id]
                series = unit.repeated
                view = unit.model_copy(
                    update={
                        "kind": "statement",
                        "repeated": None,
                        "predicate": f"每组测量 {len(series.baseline.values)} 次，{series.baseline.label} 为 {baseline}，{series.candidate.label} 为 {candidate}",
                    }
                )
                projected[unit.unit_id] = render_unit(view)
                fields["effects_and_limits"] = fields["effects_and_limits"].replace(
                    render_unit(unit), projected[unit.unit_id], 1
                )
    protected = [unit for unit in effects if unit.kind != "statement" or unit.caveats]
    contexts = {unit.context_id for unit in protected}
    protected_text = [projected.get(unit.unit_id) or render_unit(unit) for unit in protected]
    for context in packet.contexts:
        if context.context_id in contexts:
            protected_text.extend(context.conditions)
            protected_text.append(context.version_boundary or "")
    return {
        "title": title,
        "fields": fields,
        "required_effect_numbers": sorted(_numeric_literals("\n".join(protected_text))),
        "repeated_measurements": repeated,
        **({"reader_view": True, "measurement_ranges": summarized} if reader_view else {}),
    }


def validate_entry_prose(draft, material, *, partial=False):
    fields = material["fields"]
    reader_view = material.get("reader_view", False)
    keys = fields.keys() | {"title_zh"} if reader_view else fields.keys()
    if (
        not isinstance(draft, dict)
        or not draft
        or (not draft.keys() <= keys if partial else draft.keys() != keys)
    ):
        raise ValueError("invalid entry prose fields")
    for key, text in draft.items():
        if (
            not isinstance(text, str)
            or not text.strip()
            or any(
                token in text
                for token in ("\n", "\r", "```", "http://", "https://", "需要人工核查")
            )
            or text.lstrip().startswith(("问题：", "优化方法：", "效果与边界：", "#"))
        ):
            raise ValueError("entry prose must be plain single paragraphs")
        if key == "title_zh":
            if (
                len(text) > 60
                or not re.search(r"[\u4e00-\u9fff]", text)
                or re.search(r"[\[\]。！？]", text)
                or not _numeric_literals(text)
                <= _numeric_literals(material["title"] + " " + " ".join(fields.values()))
            ):
                raise ValueError("invalid Chinese reader title")
            continue
        if material.get("plain_chinese") and key in PLAIN_FIELDS and unexplained_english(text):
            raise ValueError("entry prose has unexplained English in the reader fields")
        before, after = _numeric_literals(fields[key]), _numeric_literals(text)
        if (
            reader_view
            and _NO_TEST_PERFORMED.search(text)
            and not _NO_TEST_PERFORMED.search(fields[key])
        ):
            raise ValueError("entry prose asserts a test was not performed")
        required = (
            set(material["required_effect_numbers"])
            if key == "effects_and_limits" and "required_effect_numbers" in material
            else _numeric_literals(fields[key], _STANDALONE_NUMBER)
            if reader_view
            else before
        )
        if not required <= after <= before:
            raise ValueError("entry prose changed numeric literals")
    if "effects_and_limits" not in draft:
        return draft
    effect = draft["effects_and_limits"]
    for baseline, candidate in material.get("measurement_ranges", {}).values():
        if baseline not in effect or candidate not in effect:
            raise ValueError("entry prose changed observed measurement ranges")
    for series in material["repeated_measurements"]:
        for arm in (series["baseline"], series["candidate"]):
            readings = r"\s*[/、]\s*".join(re.escape(value) for value in arm["values"])
            if not re.search(r"(?<![\d.])" + readings + r"\s*" + re.escape(series["unit"]), effect):
                raise ValueError("entry prose changed repeated readings or unit")
    return draft


def validate_effect_selection(selection, units, required):
    if (
        not isinstance(selection, list)
        or not selection
        or any(not isinstance(unit_id, str) for unit_id in selection)
        or len(set(selection)) != len(selection)
        or not required <= set(selection) <= set(units)
    ):
        raise ValueError("invalid effects unit selection")
    return selection


def three_field_prose(content, mechanisms, *, select_effects=None):
    validate_mechanisms(mechanisms, content.packet)
    roles = {frame.unit_id: frame.behavior_role for frame in mechanisms}
    buckets = {"problem": [], "optimization": [], "effects_and_limits": []}
    for unit in content.packet.units:
        role = roles.get(unit.unit_id)
        field = (
            "problem"
            if role == "prior_behavior"
            else "optimization"
            if role in {"pr_change", "proposal", "legacy_change"}
            else "effects_and_limits"
        )
        buckets[field].append(unit)
    missing = {
        "problem": "当前已核对材料未单独说明原有问题。",
        "optimization": "当前已核对材料未单独说明本次优化方法。",
        "effects_and_limits": "当前已核对材料未单独说明效果与适用边界。",
    }
    fields, mapping = {}, {}
    for field, units in buckets.items():
        intro = content.intro if field == "problem" else ""
        if units:
            ids = {unit.context_id for unit in units}
            packet = UnitPacket(
                sources=content.packet.sources,
                contexts=[c for c in content.packet.contexts if c.context_id in ids],
                units=units,
            )
            assembly = assemble_results(intro, packet)
            if (
                field == "effects_and_limits"
                and select_effects
                and len(units) > 3
                and len(assembly.text) > 400
            ):
                contexts = {context.context_id: context for context in packet.contexts}
                by_id = {unit.unit_id: unit for unit in units}
                required = {
                    unit.unit_id
                    for unit in units
                    if unit.kind != "statement"
                    or roles.get(unit.unit_id) in {"unchanged", "workaround"}
                    or unit.caveats
                    or (
                        roles.get(unit.unit_id) not in {"validation", "existing_behavior"}
                        and contexts[unit.context_id].version_boundary
                    )
                }
                if required != by_id.keys():
                    selection = select_effects(
                        {
                            "problem": fields["problem"],
                            "optimization": fields["optimization"],
                            "required_unit_ids": [
                                u.unit_id for u in units if u.unit_id in required
                            ],
                            "units": [
                                {
                                    "unit_id": span.unit_id,
                                    "role": roles.get(span.unit_id),
                                    "text": assembly.text[span.start : span.end],
                                    "test_conditions": contexts[
                                        by_id[span.unit_id].context_id
                                    ].conditions,
                                    "version_boundary": contexts[
                                        by_id[span.unit_id].context_id
                                    ].version_boundary,
                                }
                                for span in assembly.spans
                            ],
                        }
                    )
                    retained = set(validate_effect_selection(selection, by_id, required))
                    units = [unit for unit in units if unit.unit_id in retained]
                    # Preserve the original per-unit qualifiers and ordering.
                    assembly = assemble_results(intro, packet.model_copy(update={"units": units}))
            fields[field] = assembly.text
        else:
            fields[field] = "\n\n".join(filter(None, [intro, missing[field]]))
        mapping[field] = [u.unit_id for u in units]
    return fields, mapping
