"""Keep production layering and supported legacy imports intact during refactors."""

import ast
import importlib
import importlib.util
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "sage_vllm_daily"
PREFIX = "sage_vllm_daily."
LEGACY = ("workflow", "workflows", "pipeline", "review.graph")
ALIASES = {
    "workflow.contracts": "contracts.research",
    "workflow.improvement": "contracts.improvement",
    "workflow.tasks": "retrieval.tasks",
    "workflow.routing": "review.decision",
    "workflow.export": "devtools.export_contracts",
}


def imports(path):
    """Resolve ordinary and relative imports, including from-package imports."""
    relative = path.relative_to(PACKAGE).with_suffix("")
    parts = list(relative.parts)
    package = PREFIX.rstrip(".") + "." + ".".join(parts[:-1])
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                module = importlib.util.resolve_name("." * node.level + module, package)
            yield module
            yield from (module + "." + alias.name for alias in node.names)


def under(module, prefix):
    return module == prefix or module.startswith(prefix + ".")


def test_production_dependency_direction():
    violations = []
    for path in PACKAGE.rglob("*.py"):
        relative = path.relative_to(PACKAGE).as_posix()
        if relative.startswith("workflow/") or relative in {"pipeline.py", "review/graph.py"}:
            continue
        forbidden = list(LEGACY)
        if relative.startswith("operators/"):
            forbidden += ["orchestration", "devtools", "cli", "retrieval.cli"]
        elif relative.startswith("contracts/"):
            forbidden += [
                "operators",
                "orchestration",
                "runtime",
                "devtools",
                "cli",
                "retrieval.cli",
            ]
        elif relative.startswith("orchestration/"):
            forbidden += ["devtools", "cli", "retrieval.cli"]
        for module in imports(path):
            if any(under(module, PREFIX + name) for name in forbidden) or (
                relative.startswith("contracts/") and under(module, "sage")
            ):
                violations.append(f"{relative}: {module}")
    assert not violations, "Dependency boundary violations:\n" + "\n".join(violations)


@pytest.mark.parametrize("old,new", ALIASES.items())
def test_protocol_compatibility_exports_share_the_canonical_objects(old, new):
    legacy = importlib.import_module(PREFIX + old)
    canonical = importlib.import_module(PREFIX + new)
    assert legacy.__all__
    for name in legacy.__all__:
        assert getattr(legacy, name) is getattr(canonical, name)
    # The compatibility module may export names, but never define another model or function.
    tree = ast.parse(Path(legacy.__file__).read_text(encoding="utf-8"))
    assert not any(isinstance(n, (ast.ClassDef, ast.FunctionDef)) for n in ast.walk(tree))


def test_public_graph_compatibility_exports_share_canonical_objects():
    from sage_vllm_daily import pipeline
    from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
    from sage_vllm_daily.orchestration.daily import run_pipeline
    from sage_vllm_daily.orchestration.review import build_card_review_graph
    from sage_vllm_daily.review import graph
    from sage_vllm_daily.runtime.card import CardMessage

    assert pipeline.run_pipeline is run_pipeline
    assert pipeline.AnalyzeEvents is AnalyzeEvents
    assert graph.build_card_review_graph is build_card_review_graph
    assert graph.CardMessage is CardMessage
