"""Bind model pipeline placement to an applied intermediate-tensor change."""

import re

_PIPELINE = re.compile(
    r"\b(?:pipeline[- ](?:parallel(?:ism)?|boundar(?:y|ies)|stages?)|PP (?:stages?|ranks?))\b", re.I
)
_INTERMEDIATE = re.compile(r"\bintermediate (?:tensors?|(?:receive )?buffers?)\b", re.I)
_TRANSPORT = re.compile(r"\b(?:send\w*|receiv\w*|pass\w*|carr\w*|cop(?:y|ies|ied))\b", re.I)
_SEPARATE_PD = re.compile(
    r"\b(?:P/D|disaggregated prefill|prefill[- ]decode disaggregation)\b", re.I
)
_DRAFT_ONLY = re.compile(
    r"\b(?:draft(?:er)?|speculative)[- ](?:only|path|model|decoder|verification)\b", re.I
)
_MODEL = re.compile(r"^(?:vllm(?:/model_executor)?|vllm_ascend)/models/.+\.py$")
_RUNNER = re.compile(r"^(?:vllm(?:/v1)?|vllm_ascend)/worker/(?:[^/]+/)*model_runner\.py$")
_CONNECTOR = re.compile(r"(?:^|/)(?:kv_transfer|kv_connector)(?:/|\.py$)")
_SUPPORT = {"docs", "tests", "test", "examples", "benchmarks"}
_HUNK = re.compile(r"(?m)^@@[^\r\n]*?@@(?:[^\r\n]*)")
_RETURN = re.compile(r"(?m)^\+([ \t]+)return IntermediateTensors\(")
_RECEIVE = re.compile(
    r"(?m)^\+[ \t]+[a-zA-Z_]\w*\(intermediate_tensors,[ \t]*self\.(\w+)\)[ \t]*(?=\r?$)"
)
_INTERMEDIATE_ALLOCATOR = re.compile(r"(?m)^\+[ \t]+def make_empty_intermediate_tensors\(")
_RUNNER_CHECK = re.compile(
    r"(?m)^\+[ \t]+self(?:\.[a-zA-Z_]\w*)+\([ \t]*\r?\n"
    r"\+[ \t]+intermediate_tensors\.tensors,[ \t]+self\.intermediate_tensors\.tensors[ \t]*(?=\r?$)"
)


def _body_support(sources, record_id):
    for source_id, text in sources.items():
        if not source_id.startswith(record_id + ":body:"):
            continue
        for part in re.split(r"\r?\n[ \t]*\r?\n", text):
            if (
                _PIPELINE.search(part)
                and _INTERMEDIATE.search(part)
                and _TRANSPORT.search(part)
                and not (_SEPARATE_PD.search(part) or _DRAFT_ONLY.search(part))
            ):
                return True
    return False


def _files(sources):
    files = {}
    for source_id, text in sources.items():
        material, _, path = source_id.rpartition(":")
        if ":files:" not in material or not text.startswith(path + "\n"):
            continue
        if path.endswith(".py") and not (_SUPPORT & set(path.split("/")[:-1])):
            files[source_id] = (material, path, text)
    return files


def _forward_hunk(text, offset):
    last = next(reversed(list(_HUNK.finditer(text, 0, offset))), None)
    return bool(last and re.search(r"\bdef forward\(", last[0]))


def _forward_witness(text):
    for send in _RETURN.finditer(text):
        if not _forward_hunk(text, send.start()):
            continue
        limit = min(len(text), send.end() + 400)
        following = _HUNK.search(text, send.end(), limit)
        close = re.compile(rf"(?m)^\+{re.escape(send[1])}\)[ \t]*(?=\r?$)").search(
            text,
            send.end(),
            following.start() if following else limit,
        )
        if not close:
            continue
        payload = text[send.end() : close.start()]
        for receive in _RECEIVE.finditer(text):
            field = re.search(
                rf"(?m)^\+[ \t]*\*\*\{{[^\r\n]*\bself\.{re.escape(receive[1])}\.items\(\)",
                payload,
            )
            if field and _forward_hunk(text, receive.start()):
                begin = min(send.start(), receive.start())
                end = max(close.end(), receive.end())
                if end - begin <= 1200:
                    return text[begin:end]
    return None


def _allocation_witness(text, runner_texts):
    if not any(_RUNNER_CHECK.search(runner) for runner in runner_texts):
        return None
    for allocator in _INTERMEDIATE_ALLOCATOR.finditer(text):
        end = min(len(text), allocator.end() + 700)
        boundary = re.compile(r"(?m)^@@ |^\+[ \t]+def ").search(text, allocator.end(), end)
        if boundary:
            end = boundary.start()
        if _RETURN.search(text, allocator.end(), end):
            return text[allocator.start() : end]
    return None


def pipeline_intermediate_placement(sources):
    """Confirm Decode only for a proved change to ordinary model stage state."""
    from sage_vllm_daily.daily_report.reader import reader_source_hash

    files = _files(sources)
    for source_id, (material, path, text) in files.items():
        if not _MODEL.fullmatch(path) or not _body_support(
            sources, material.split(":files:", 1)[0]
        ):
            continue
        siblings = [
            (other_path, other_text)
            for owner, other_path, other_text in files.values()
            if owner == material
        ]
        if any(_CONNECTOR.search(other_path) for other_path, _ in siblings):
            continue
        runners = [
            other_text for other_path, other_text in siblings if _RUNNER.fullmatch(other_path)
        ]
        quote = _forward_witness(text) or _allocation_witness(text, runners)
        if quote:
            return {
                "section_id": "decode",
                "reason": "直接改变模型流水线阶段间的中间张量或接收缓冲，属于常规模型执行。",
                "source_id": source_id,
                "quote": quote,
                "source_sha256": reader_source_hash(sources),
            }
    return None
