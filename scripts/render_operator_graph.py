"""Render the compatibility snapshot graph with a stable horizontal SVG layout.

Run with Python's standard library: python scripts/render_operator_graph.py
The 兼容快照链的算子接线 section of docs/architecture.md supplies node labels
and topology. Update the layout when those connections change.
"""

import html
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "docs/architecture.md"
OUTPUT = ROOT / "docs/images/current-operator-graph.svg"
MAIN = [
    "SnapshotSource",
    "SelectDailyEvents",
    "AnalyzeEvents",
    "ExplodeCards",
    "ReworkCards",
    "MergeRework",
    "ReviewAgentNode",
    "TerminalCards",
    "CollectCards",
    "RenderDraft",
    "ReportReviewLoopOperator",
    "SaveRun",
]
REWORK = ["ReworkCards_1", "SearchAgentNode", "ResearchAgentNode"]
BYPASS = "TerminalCards_1"


def render():
    architecture = SOURCE.read_text(encoding="utf-8")
    snapshot_graph = architecture.split("## 兼容快照链的算子接线\n", 1)[1].split("\n## ", 1)[0]
    source = re.search(r"```mermaid\n(.*?)\n```", snapshot_graph, re.S)[1]
    labels = dict(re.findall(r'^\s*(\w+)(?:\[|\{\{)"(.*?)"', source, re.M))
    expected_nodes = set(MAIN + REWORK + [BYPASS])
    if set(labels) != expected_nodes:
        raise ValueError("Operator set changed; update the SVG layout")
    edges = set()
    for line in source.splitlines():
        if "-->" in line or "-." in line:
            ids = re.split(r'\s*-->\s*|\s*-\.\s*"[^"]*"\s*\.->\s*', line.strip())
            edges.update(zip(ids, ids[1:]))
    expected_edges = set(zip(MAIN, MAIN[1:])) | {
        (MAIN[6], REWORK[0]),
        (REWORK[0], REWORK[1]),
        (REWORK[1], REWORK[2]),
        (REWORK[2], MAIN[5]),
        (MAIN[3], BYPASS),
        (BYPASS, MAIN[8]),
    }
    if edges != expected_edges:
        raise ValueError("Operator connections changed; update the SVG routes")

    width, height, node_w, node_h = 2150, 650, 150, 76
    positions = {name: (36 + i * 174, 300) for i, name in enumerate(MAIN)}
    positions.update({name: (36 + (i + 6) * 174, 448) for i, name in enumerate(REWORK)})
    positions[BYPASS] = (36 + 6 * 174, 116)
    colors = {
        "source": ("#eff6ff", "#93c5fd", "#1e40af"),
        "map": ("#f8fafc", "#cbd5e1", "#334155"),
        "agent": ("#fffbeb", "#fbbf24", "#92400e"),
        "filter": ("#fff7ed", "#fdba74", "#9a3412"),
        "sink": ("#ecfdf5", "#6ee7b7", "#065f46"),
    }
    agents = {
        "AnalyzeEvents",
        "ReviewAgentNode",
        "SearchAgentNode",
        "ResearchAgentNode",
        "ReportReviewLoopOperator",
    }
    filters = {"ReworkCards", "ReworkCards_1", "TerminalCards", BYPASS}
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-labelledby="title description">',
        '<title id="title">Auto Research Report 横向算子图</title>',
        '<desc id="description">16 个执行算子，17 条连接。主流程从左向右；上方为审查关闭或空批次旁路，下方为补查、重写及下一轮审查反馈。</desc>',
        "<style>text{font-family:Segoe UI,Microsoft YaHei,PingFang SC,Arial,sans-serif}</style>",
        '<rect width="100%" height="100%" rx="16" fill="#ffffff"/>',
        "<defs>",
    ]
    for name, color in [("main", "#94a3b8"), ("rework", "#d97706")]:
        out.append(
            f'<marker id="{name}" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto" markerUnits="userSpaceOnUse"><path d="M0 0 L8 4 L0 8Z" fill="{color}"/></marker>'
        )
    out.append("</defs>")

    def text(x, y, value, size=14, color="#64748b", weight="400", anchor="start"):
        out.append(
            f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}" font-weight="{weight}" text-anchor="{anchor}">{html.escape(value)}</text>'
        )

    def route(points, kind="main", dashed=False):
        color = "#d97706" if kind == "rework" else "#94a3b8"
        dash = ' stroke-dasharray="6 5"' if dashed else ""
        points = " ".join(f"{x},{y}" for x, y in points)
        out.append(
            f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="1.8" stroke-linejoin="round"{dash} marker-end="url(#{kind})"/>'
        )

    text(36, 47, "Auto Research Report", 25, "#0f172a", "700")
    text(36, 76, "当前算子图 · 正常流程从左向右，逐卡审查后汇总出稿", 15)
    for index, label, start, end in [
        ("01", "输入与首次分析", 0, 3),
        ("02", "卡片审查", 4, 7),
        ("03", "汇总与出稿", 8, 11),
    ]:
        x = positions[MAIN[start]][0]
        right = positions[MAIN[end]][0] + node_w
        text(x, 253, index, 15, "#94a3b8", "600")
        text(x + 30, 253, label, 17, "#334155", "600")
        out.append(f'<path d="M{x} 269 H{right}" stroke="#e2e8f0"/>')
    for left, right in zip(MAIN, MAIN[1:]):
        x, y = positions[left]
        nx, ny = positions[right]
        route([(x + node_w, y + node_h / 2), (nx, ny + node_h / 2)])
    x, y = positions[MAIN[3]]
    bx, by = positions[BYPASS]
    cx, cy = positions[MAIN[8]]
    route([(x + 75, y), (x + 75, by + 38), (bx, by + 38)], dashed=True)
    route([(bx + node_w, by + 38), (cx + 138, by + 38), (cx + 138, cy)], dashed=True)
    text(bx - 22, by + 26, "仅特殊情况", 13, anchor="end")
    x, y = positions[MAIN[6]]
    rx, ry = positions[REWORK[0]]
    route([(x + 75, y + node_h), (rx + 75, ry)], "rework")
    text(x + 88, 417, "需返工", 13, "#b45309")
    for left, right in zip(REWORK, REWORK[1:]):
        x, y = positions[left]
        nx, ny = positions[right]
        route([(x + node_w, y + 38), (nx, ny + 38)], "rework")
    x, y = positions[REWORK[-1]]
    mx, my = positions[MAIN[5]]
    route(
        [(x + 75, y + node_h), (x + 75, 566), (mx + 75, 566), (mx + 75, my + node_h)],
        "rework",
        True,
    )
    text((x + mx) / 2 + 75, 591, "返回下一轮审查 · card_rework", 14, "#b45309", anchor="middle")

    for name, (x, y) in positions.items():
        kind = (
            "source"
            if name == MAIN[0]
            else "sink"
            if name == MAIN[-1]
            else "agent"
            if name in agents
            else "filter"
            if name in filters
            else "map"
        )
        fill, stroke, ink = colors[kind]
        out.append(f'<g id="{name}"><title>{name}</title>')
        if kind == "filter":
            points = f"{x + 12},{y} {x + node_w - 12},{y} {x + node_w},{y + 38} {x + node_w - 12},{y + node_h} {x + 12},{y + node_h} {x},{y + 38}"
            out.append(f'<polygon points="{points}" fill="{fill}" stroke="{stroke}"/>')
        else:
            out.append(
                f'<rect x="{x}" y="{y}" width="{node_w}" height="{node_h}" rx="9" fill="{fill}" stroke="{stroke}"/>'
            )
        lines = [re.sub("<[^>]+>", "", item) for item in labels[name].split("<br/>")]
        text(x + 75, y + (27 if len(lines) > 2 else 31), lines[0], 15, ink, "600", "middle")
        for i, line in enumerate(lines[1:]):
            text(
                x + 75,
                y + (47 if len(lines) > 2 else 54) + i * 16,
                line,
                11.5,
                ink,
                anchor="middle",
            )
        out.append("</g>")
    for i, (kind, label) in enumerate(
        [
            ("source", "数据源"),
            ("map", "确定性处理"),
            ("agent", "分析 / 审查"),
            ("filter", "过滤分支"),
            ("sink", "输出"),
        ]
    ):
        x = 36 + i * 154
        fill, stroke, _ = colors[kind]
        out.append(
            f'<rect x="{x}" y="620" width="12" height="12" rx="3" fill="{fill}" stroke="{stroke}"/>'
        )
        text(x + 20, 631, label, 12)
    text(
        2114,
        631,
        "16 个算子 / 并行度 1 · 报告审查在算子内部循环 · 输出仍需人工审核",
        12,
        anchor="end",
    )
    out.append("</svg>")
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"Rendered {len(labels)} operators and {len(edges)} connections: {OUTPUT}")


if __name__ == "__main__":
    render()
