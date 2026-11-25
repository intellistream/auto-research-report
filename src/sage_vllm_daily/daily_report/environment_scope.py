"""Keep exact boolean defaults linked to a changed, selected runtime branch."""

import ast
import io
import re
import tokenize
from collections import defaultdict
from dataclasses import dataclass

_FLAG = r"VLLM_[A-Z0-9_]+"
_WITNESS = ":runtime-env:"
_ADDED = re.compile(r"(?m)^\+(?!\+)([^\r\n]*)")
_LAMBDA = re.compile(rf"""^\s*["']({_FLAG})["']\s*:\s*lambda\s*:""")
_ANNOTATION = re.compile(rf"^\s*({_FLAG})\s*:\s*bool\s*=\s*(True|False)\s*(?:#.*)?$")
_BRANCH = re.compile(r"^\s*(?:if|elif)\s+([a-z_]\w*)\s*(?:and\b|or\b|:)")
_ASSIGNMENT = re.compile(r"^\s*([a-z_]\w*)\s*=\s*([a-z_]\w*)\(")
_IMPORT = re.compile(
    r"(?m)^[+ ][ \t]*from ([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*) import "
    r"(\((?:\r?\n[+ ][^\r\n)]*){1,14}\)|[^\r\n]+)"
)
_HELPER = re.compile(r"(?m)^\+def ([A-Za-z_]\w*)\(")
_STOP = re.compile(r"(?m)^\+(?:def |class )|^@@ ")
_RETURN_END = re.compile(r"(?m)^\+    \)[ \t]*(?=\r?$)")
_HUNK = re.compile(r"(?m)^@@[^\r\n]*?@@(?:[ \t]*def ([A-Za-z_]\w*)\()?")


@dataclass(frozen=True)
class _Span:
    path: str
    start: int
    quote: str

    def render(self):
        return f"{self.path} [patch {self.start}:{self.start + len(self.quote)}]\n{self.quote}"


def _literal_default(node, flag):
    """Interpret simple getenv parsers without evaluating Python source."""
    literals = {"0", "1"}
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "bool":
        call = node.args[0] if len(node.args) == 1 and not node.keywords else None
        if not (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "int"
            and len(call.args) == 1
            and not call.keywords
        ):
            return None
        getenv, accepted = call.args[0], {"1"}
    elif isinstance(node, ast.Compare) and len(node.ops) == 1:
        right = node.comparators[0]
        if (
            isinstance(node.ops[0], ast.Eq)
            and isinstance(right, ast.Constant)
            and right.value == "1"
        ):
            getenv, accepted = node.left, {"1"}
        elif (
            isinstance(node.ops[0], ast.In)
            and isinstance(right, (ast.Tuple, ast.List))
            and all(
                isinstance(item, ast.Constant) and isinstance(item.value, str)
                for item in right.elts
            )
            and isinstance(node.left, ast.Call)
            and not (node.left.args or node.left.keywords)
            and isinstance(node.left.func, ast.Attribute)
            and node.left.func.attr == "lower"
        ):
            getenv, accepted = node.left.func.value, {item.value for item in right.elts}
            literals |= {"false", "true"}
        else:
            return None
    else:
        return None
    if not (
        isinstance(getenv, ast.Call)
        and isinstance(getenv.func, ast.Attribute)
        and getenv.func.attr == "getenv"
        and isinstance(getenv.func.value, ast.Name)
        and getenv.func.value.id == "os"
        and len(getenv.args) == 2
        and not getenv.keywords
        and all(isinstance(arg, ast.Constant) and isinstance(arg.value, str) for arg in getenv.args)
    ):
        return None
    key, default = (arg.value for arg in getenv.args)
    if key == flag and default.lower() in literals:
        return default.lower() in accepted
    return None


def _definitions(text, path):
    added = list(_ADDED.finditer(text))
    annotations = defaultdict(list)
    for line in added:
        if match := _ANNOTATION.fullmatch(line[1]):
            annotations[match[1]].append(match[2] == "True")
    for index, line in enumerate(added):
        if not (match := _LAMBDA.match(line[1])):
            continue
        flag = match[1]
        lines = []
        last = line
        for row in added[index : index + 6]:
            if lines and text[last.end() : row.start()] not in {"\n", "\r\n"}:
                break
            last = row
            lines.append(row[1].lstrip())
            try:
                entry = ast.parse("{" + "\n".join(lines) + "}", mode="eval").body
            except SyntaxError:
                continue
            if not (
                isinstance(entry, ast.Dict)
                and len(entry.values) == 1
                and isinstance(entry.values[0], ast.Lambda)
            ):
                break
            enabled = _literal_default(entry.values[0].body, flag)
            if enabled is not None and all(value == enabled for value in annotations[flag]):
                yield flag, enabled, _Span(path, line.start(), text[line.start() : row.end()])
            break


def _reads(line):
    tokens = []
    try:
        tokens.extend(tokenize.generate_tokens(io.StringIO(line.lstrip()).readline))
    except (tokenize.TokenError, IndentationError):
        pass
    return {
        flag.string
        for index, (name, dot, flag) in enumerate(zip(tokens, tokens[1:], tokens[2:]))
        if name.type == tokenize.NAME
        and name.string == "envs"
        and dot.string == "."
        and (not index or tokens[index - 1].string != ".")
        and flag.type == tokenize.NAME
        and re.fullmatch(_FLAG, flag.string)
    }


def _import(text, helper):
    paths = []
    for match in _IMPORT.finditer(text):
        statement = re.sub(r"(?m)^[+ ]", "", match[0]).lstrip()
        try:
            parsed = ast.parse(statement).body[0]
        except (SyntaxError, IndexError):
            continue
        if isinstance(parsed, ast.ImportFrom) and any(
            alias.name == helper and alias.asname is None for alias in parsed.names
        ):
            paths.append((match[1].replace(".", "/") + ".py", match))
    return paths[0] if len(paths) == 1 else None


def _hunk_context(text, offset):
    matches = list(_HUNK.finditer(text, 0, offset))
    return (matches[-1][1] or matches[-1].start()) if matches else None


def _helper_proof(alias, use_start, path, text, files, flags):
    assignments = [
        (line, call[2])
        for line in _ADDED.finditer(text)
        if (call := _ASSIGNMENT.match(line[1])) and call[1] == alias
    ]
    if len(assignments) != 1:
        return None
    assignment, helper = assignments[0]
    if not (
        assignment.start() < use_start
        and _hunk_context(text, assignment.start()) == _hunk_context(text, use_start)
    ):
        return None
    if len(re.findall(rf"(?m)^[+ ][ \t]*{re.escape(alias)}[ \t]*=(?!=)", text)) != 1:
        return None
    if not (imported := _import(text, helper)) or imported[0] not in files:
        return None
    module, import_span = imported
    source = files[module]
    definitions = [line for line in _HELPER.finditer(source) if line[1] == helper]
    if len(definitions) != 1:
        return None
    definition = definitions[0]
    stop = _STOP.search(source, definition.end())
    end = stop.start() if stop else len(source)
    reads = [
        (name, line)
        for line in _ADDED.finditer(source, definition.end(), end)
        for name in _reads(line[1]) & flags
    ]
    if len(reads) != 1:
        return None
    flag, use = reads[0]
    start = source.rfind("\n+    return (", definition.end(), use.start()) + 1
    closing = _RETURN_END.search(source, use.end(), end)
    if not start or closing is None or closing.end() - start > 480:
        return None
    finish = closing.end()
    signature_end = source.find("\n", definition.end())
    return flag, (
        _Span(path, import_span.start(), import_span[0]),
        _Span(path, assignment.start(), assignment[0]),
        _Span(module, definition.start(), source[definition.start() : signature_end]),
        _Span(module, start, source[start:finish]),
    )


def retained_environment_default(material_id, files, selected):
    """Append at most one exact proof, leaving the normal patch selection intact."""
    definitions = defaultdict(list)
    for path, text in files.items():
        if path.rsplit("/", 1)[-1] == "envs.py":
            for name, _, span in _definitions(text, path):
                definitions[name].append(span)
    flags = {name for name, spans in definitions.items() if len(spans) == 1}
    if not flags:
        return None
    by_path = {key.removeprefix(material_id + ":"): text for key, text in selected}
    proofs = {}
    for path, excerpt in by_path.items():
        if path not in files or path.rsplit("/", 1)[-1] == "envs.py":
            continue
        text = files[path]
        for line in _ADDED.finditer(excerpt):
            start = text.find(line[0])
            if start < 0 or text.find(line[0], start + 1) >= 0:
                continue
            use = _Span(path, start, line[0])
            for name in _reads(line[1]) & flags:
                proofs[name] = (use,)
            if (branch := _BRANCH.match(line[1])) and (
                linked := _helper_proof(
                    branch[1],
                    start,
                    path,
                    text,
                    files,
                    flags,
                )
            ):
                name, chain = linked
                proofs.setdefault(name, (use, *chain))
    if len(proofs) != 1:
        return None
    name, spans = next(iter(proofs.items()))
    declaration = definitions[name][0]
    if declaration.quote in by_path.get(declaration.path, ""):
        return None
    value = "\n\n".join(span.render() for span in (declaration, *spans))
    return (material_id + _WITNESS + name, value) if len(value) <= 1500 else None


def is_environment_default_source(source_id):
    return _WITNESS in source_id


def environment_default_witnesses(sources):
    """Expose literal defaults for auditing, without asserting other branch conditions."""
    result = {}
    for source_id, text in sources.items():
        if is_environment_default_source(source_id):
            name = source_id.rsplit(_WITNESS, 1)[1]
            matches = [enabled for flag, enabled, _ in _definitions(text, "") if flag == name]
            if len(matches) == 1:
                result[name] = {"enabled": matches[0], "source_id": source_id}
    return result
