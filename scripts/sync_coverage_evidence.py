"""Keep the standalone deployment gate's deterministic evidence rules native-exact.

The deployment gate is shipped alone, so it cannot import the application package.
Only the dependency closure of the native display validator is mirrored; this
build-time script never imports the application or changes its rules. Run with
--write after a native rule change, or without arguments to check for drift.
"""

import argparse
import ast
import builtins
import copy
import symtable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BEGIN = "# BEGIN NATIVE EVIDENCE MIRROR (scripts/sync_coverage_evidence.py)"
END = "# END NATIVE EVIDENCE MIRROR"
COVERAGE_BEGIN = "# BEGIN NATIVE COVERAGE MIRROR (scripts/sync_coverage_evidence.py)"
COVERAGE_END = "# END NATIVE COVERAGE MIRROR"
MODULES = {
    "device": "daily_report/prose.py",
    "exact": "agents/research.py",
    "quantity": "review/rules.py",
    "runtime": "daily_report/runtime_settings.py",
    "claim": "daily_report/reader_delivery.py",
}
IMPORTS = {
    ("device", "_ACCELERATOR_MODEL"): ("quantity", "_ACCELERATOR_MODEL"),
    ("device", "_ACCELERATOR_PREFIX"): ("quantity", "_ACCELERATOR_PREFIX"),
    ("claim", "_ACCELERATOR_MODEL"): ("quantity", "_ACCELERATOR_MODEL"),
    ("claim", "_ACCELERATOR_PREFIX"): ("quantity", "_ACCELERATOR_PREFIX"),
    ("claim", "_NAMED_ACCELERATOR"): ("quantity", "_NAMED_ACCELERATOR"),
    ("claim", "_DEVICE_COUNT_UNIT"): ("quantity", "_DEVICE_COUNT_UNIT"),
    ("claim", "_DEVICE_HOUR_UNIT"): ("quantity", "_DEVICE_HOUR_UNIT"),
    ("claim", "_DEVICE_SUFFIX"): ("quantity", "_DEVICE_SUFFIX"),
    ("claim", "_MEASUREMENT_UNIT"): ("quantity", "_UNIT"),
    ("claim", "_RUNTIME_DECLARATION"): ("runtime", "_DECLARATION"),
    ("claim", "_CARDINALS"): ("quantity", "_CARDINALS"),
    ("claim", "_numbers"): ("exact", "_numbers"),
    ("claim", "_normalized_ratios"): ("exact", "_normalized_ratios"),
    ("claim", "_without_inexact_multipliers"): ("exact", "_without_inexact_multipliers"),
    ("claim", "extract_numbers"): ("quantity", "extract_numbers"),
    ("claim", "_rounded"): ("quantity", "_rounded"),
    ("claim", "_canonical"): ("quantity", "_canonical"),
    ("claim", "_metric"): ("quantity", "_metric"),
    ("claim", "_direction"): ("quantity", "_direction"),
    ("claim", "_table_cells"): ("quantity", "_table_cells"),
    ("claim", "_number_supported"): ("quantity", "_number_supported"),
    ("claim", "_pair_supports"): ("quantity", "_pair_supports"),
    ("claim", "_pairs"): ("quantity", "_pairs"),
    ("claim", "_ARCHITECTURE_NAME"): ("device", "_ARCHITECTURE_NAME"),
    ("claim", "_accelerator_singular"): ("device", "_accelerator_singular"),
}
STDLIB = {"re", "unicodedata", "dataclass", "replace", "Decimal"}


def _definitions(tree):
    definitions = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            definitions[node.name] = [node]
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    definitions.setdefault(target.id, []).append(node)
        elif isinstance(node, ast.For):
            # Unit-scale initialization writes only the selected _SCALES dict.
            for target in ast.walk(node):
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.ctx, ast.Store)
                    and isinstance(target.value, ast.Name)
                ):
                    definitions.setdefault(target.value.id, []).append(node)
        elif (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and isinstance(node.value.func.value, ast.Name)
            and node.value.func.attr == "update"
        ):
            definitions.setdefault(node.value.func.value.id, []).append(node)
    return definitions


class _Mirror(ast.NodeTransformer):
    def __init__(self, names):
        self.names = names

    def visit_Name(self, node):
        node.id = self.names.get(node.id, node.id)
        return node

    def visit_FunctionDef(self, node):
        node.name = self.names.get(node.name, node.name)
        node.returns = None
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            arg.annotation = None
        return self.generic_visit(node)

    def visit_ClassDef(self, node):
        node.name = self.names.get(node.name, node.name)
        return self.generic_visit(node)


def mirrored_evidence_source():
    definitions = {
        key: _definitions(ast.parse((ROOT / "src/sage_vllm_daily" / path).read_text("utf-8")))
        for key, path in MODULES.items()
    }
    profile = ast.parse((ROOT / "src/sage_vllm_daily/review/profile.py").read_text("utf-8"))
    glossary = next(
        node.value.keywords[0].value.body
        for node in ast.walk(profile)
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "glossary"
    )
    # Only the native default glossary is used by _validate_display_evidence.
    adapter = ast.parse("class _EvidenceProfile:\n    pass").body[0]
    adapter.body = [ast.Assign(targets=[ast.Name(id="glossary", ctx=ast.Store())], value=glossary)]
    selected, pending = {}, [("claim", "_validate_display_evidence")]
    while pending:
        key, name = pending.pop()
        if (key, name) in selected:
            continue
        nodes = definitions[key][name]
        selected[key, name] = nodes
        for node in nodes:
            # Strip function annotations before resolving runtime dependencies.
            node = _Mirror({}).visit(copy.deepcopy(node))
            for ref in ast.walk(node):
                if not isinstance(ref, ast.Name) or not isinstance(ref.ctx, ast.Load):
                    continue
                if ref.id in definitions[key]:
                    pending.append((key, ref.id))
                elif (key, ref.id) in IMPORTS:
                    pending.append(IMPORTS[key, ref.id])
    output = [adapter]
    for key in MODULES:
        names = {name: f"_{key}_{name.lstrip('_')}" for module, name in selected if module == key}
        names.update(
            {
                name: f"_{module}_{original.lstrip('_')}"
                for (owner, name), (module, original) in IMPORTS.items()
                if owner == key
            }
        )
        names["ReportProfile"] = "_EvidenceProfile"
        unique = {
            id(node): node
            for (module, _), nodes in selected.items()
            if module == key
            for node in nodes
        }
        for node in sorted(unique.values(), key=lambda node: node.lineno):
            output.append(_Mirror(names).visit(copy.deepcopy(node)))
    tree = ast.fix_missing_locations(ast.Module(body=output, type_ignores=[]))
    # All external global names must be Python builtins or these stdlib imports.
    if any(isinstance(node, (ast.Import, ast.ImportFrom)) for node in ast.walk(tree)):
        raise ValueError("Runtime imports are forbidden in the evidence mirror")
    source = ast.unparse(tree) + "\n"
    symbols = symtable.symtable(source, "evidence_mirror", "exec")
    defined = {s.get_name() for s in symbols.get_symbols() if s.is_assigned() or s.is_namespace()}
    allowed = defined | STDLIB | set(dir(builtins))

    def check_globals(table):
        for symbol in table.get_symbols():
            if symbol.is_referenced() and symbol.is_global() and symbol.get_name() not in allowed:
                raise ValueError("Non-stdlib mirror dependency: " + symbol.get_name())
        for child in table.get_children():
            check_globals(child)

    check_globals(symbols)
    return source


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    path = ROOT / "deploy/daily-report/coverage_gate.py"
    text = path.read_text("utf-8")
    before, begin, rest = text.partition(BEGIN)
    existing, end, after = rest.partition(END)
    if not begin or not end or BEGIN in rest or END in after:
        raise ValueError("Missing or duplicate evidence mirror markers")
    source = mirrored_evidence_source()
    contract = ast.parse(
        (ROOT / "src/sage_vllm_daily/contracts/paper_screening.py").read_text("utf-8")
    )
    names = {
        "COVERAGE_VERSION",
        "completion_readiness",
        "selection_readiness",
        "disposition_table",
        "delivery_result",
    }
    coverage = (
        ast.unparse(
            ast.Module(
                body=[
                    node
                    for node in contract.body
                    if getattr(node, "name", None) in names
                    or isinstance(node, ast.Assign)
                    and any(getattr(target, "id", None) in names for target in node.targets)
                ],
                type_ignores=[],
            )
        )
        + "\n"
    )
    coverage_before, marker, tail = after.partition(COVERAGE_BEGIN)
    for filename in ("reader_sources.py", "reader_receipts.py", "paper_failures.py"):
        selection_contract = ast.parse(
            (ROOT / "src/sage_vllm_daily/contracts" / filename).read_text("utf-8")
        )
        coverage += (
            ast.unparse(
                ast.Module(
                    body=[
                        node
                        for node in selection_contract.body
                        if isinstance(node, (ast.Assign, ast.FunctionDef))
                    ],
                    type_ignores=[],
                )
            )
            + "\n"
        )
    existing_coverage, end_marker, coverage_after = tail.partition(COVERAGE_END)
    if not marker or not end_marker:
        raise ValueError("Missing coverage mirror markers")
    if args.write:
        path.write_text(
            before
            + BEGIN
            + "\n"
            + source
            + END
            + coverage_before
            + COVERAGE_BEGIN
            + "\n"
            + coverage
            + COVERAGE_END
            + coverage_after,
            encoding="utf-8",
        )
    elif ast.dump(ast.parse(existing)) != ast.dump(ast.parse(source)) or ast.dump(
        ast.parse(existing_coverage)
    ) != ast.dump(ast.parse(coverage)):
        raise SystemExit(
            "Evidence mirror drift: run python scripts/sync_coverage_evidence.py --write"
        )


if __name__ == "__main__":
    main()
