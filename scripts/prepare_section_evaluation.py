"""Freeze URL-matched Word labels separately from verbatim historical PR inputs.

Offline only. Diagnostic day was used to develop the taxonomy; heldout means
different PR identities, not an untouched taxonomy or a randomized population.
"""

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from evaluate_report_pair import adapt_case, digest, indexed, write_json

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from sage_vllm_daily.contracts.stages import PreparedInput  # noqa: E402
from sage_vllm_daily.schemas import Snapshot  # noqa: E402

NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PR = re.compile(r"https://github\.com/vllm-project/(vllm(?:-ascend)?)/pull/(\d+)(?:[/?#].*)?$")
HISTORICAL_SECTIONS = (
    ("startup_model_prep", "三 服务启动与模型准备"),
    ("request_scheduling", "四 请求接入与调度"),
    ("prefill", "五 Prefill 输入上下文处理"),
    ("pd_cache_handoff", "六 P/D 分离部署的缓存交接"),
    ("decode", "七 Decode 常规生成"),
    ("speculative_decoding", "八 推测解码"),
    ("output_reclamation", "九 输出返回与资源回收"),
    ("papers", "十 论文"),
)
DAYS = ("2026-11-02", "2026-11-01")


def word_labels(path, day):
    """Use only actual document hyperlinks under fixed headings, never infer IDs."""
    with zipfile.ZipFile(path) as archive:
        document = ET.fromstring(archive.read("word/document.xml"))
        relationships = ET.fromstring(archive.read("word/_rels/document.xml.rels"))
    links = {r.attrib["Id"]: r.attrib["Target"] for r in relationships}
    headings = {title: key for key, title in HISTORICAL_SECTIONS}
    section, entry = None, None
    labels, papers = {}, []
    for position, paragraph in enumerate(document.findall(".//w:p", NS)):
        text = "".join(n.text or "" for n in paragraph.findall(".//w:t", NS)).strip()
        style = paragraph.find("w:pPr/w:pStyle", NS)
        if text in headings:
            section, entry = headings[text], None
        elif style is not None and style.get(f"{{{NS['w']}}}val") == "3":
            section, entry = None, None
        if re.match(r"^[AV]\d+\s", text):
            entry = text
        if section == "papers" and re.match(r"^P\d+\s", text):
            papers.append({"day": day, "entry": text, "source_paragraph": position})
        for hyperlink in paragraph.findall(".//w:hyperlink", NS):
            target = links.get(hyperlink.get(f"{{{REL}}}id"), "")
            match = PR.fullmatch(target)
            if not match or section in {None, "papers"}:
                continue
            if entry is None:
                raise ValueError(f"PR link without entry at paragraph {position}")
            repo, number = match.group(1), int(match.group(2))
            identity = (repo, number)
            row = {
                "id": f"{day}-{repo}-{number}",
                "day": day,
                "repository": "vllm-project/" + repo,
                "pr_number": number,
                "url": f"https://github.com/vllm-project/{repo}/pull/{number}",
                "expected_section": section,
                "entry": entry,
                "source_paragraph": position,
            }
            if identity in labels and labels[identity]["entry"] != entry:
                raise ValueError(f"Repeated PR assigned to different Word entries: {identity}")
            labels[identity] = row
    return labels, papers


def select_heldout(labels, diagnostic, count=9):
    """Round robin sections, ascending repo/PR within each; no source-success filtering."""
    pools = {
        section: sorted(
            k for k, v in labels.items() if k not in diagnostic and v["expected_section"] == section
        )
        for section, _ in dict(HISTORICAL_SECTIONS).items()
        if section != "papers"
    }
    result = []
    while len(result) < count and any(pools.values()):
        for pool in pools.values():
            if pool and len(result) < count:
                result.append(pool.pop(0))
    return sorted(result)


def prepare(workspace, output, heldout_count=9):
    if output.exists():
        raise ValueError("Output already exists; use a fresh directory to preserve the freeze")
    documents, all_labels, excluded_papers = {}, {}, []
    for day in DAYS:
        path = workspace / f"性能优化日报_{day.replace('-', '')}.docx"
        all_labels[day], papers = word_labels(path, day)
        excluded_papers.extend(papers)
        documents[day] = {"path": str(path.resolve()), "sha256": digest(path.read_bytes())}
    chosen = {
        DAYS[0]: sorted(all_labels[DAYS[0]]),
        DAYS[1]: select_heldout(all_labels[DAYS[1]], all_labels[DAYS[0]], heldout_count),
    }
    observed_at = datetime.now(timezone.utc)
    artifacts, cases, labels, sources = {}, [], [], {}
    for day in DAYS:
        archives = []
        for name in (
            f"selected-asof-{day.replace('-', '')}.json",
            "candidates.json",
            "history-raw.json",
        ):
            path = workspace / "research" / day / name
            raw = path.read_bytes()
            sources[f"{day}/{name}"] = {"path": str(path.resolve()), "sha256": digest(raw)}
            archives.append(indexed(json.loads(raw)))
        selected, candidates, histories = archives
        events, evidence = [], []
        relative = f"inputs/{day}.json"
        for key in chosen[day]:
            label = all_labels[day][key]
            labels.append(label)
            case = {k: label[k] for k in ("id", "day", "repository", "pr_number", "url")}
            case["split"] = "diagnostic" if day == DAYS[0] else "heldout"
            try:
                event, attachment, provenance = adapt_case(
                    day, selected[key], candidates[key], histories[key], observed_at
                )
                events.append(event)
                evidence.append(attachment)
                case.update(provenance)
                case.update(status="ready", prepared=relative)
            except (KeyError, ValueError) as error:
                case.update(
                    status="source_failure", prepared=None, error=f"{type(error).__name__}: {error}"
                )
            cases.append(case)
        prepared = PreparedInput(
            snapshot=Snapshot(
                collection_complete=True,
                events=events,
                collection_notes=[
                    "Frozen finite archived PR evaluation sample; "
                    "complete only for available selected bodies, "
                    "not full-day discovery."
                ],
            ),
            events=events,
            evidence=evidence,
            body_semantics="single_material",
        )
        artifacts[relative] = (prepared.model_dump_json(indent=2) + "\n").encode("utf-8")
    evaluator = {
        "schema_version": "section-evaluator-labels-1",
        "documents": documents,
        "cases": labels,
        "excluded_papers": excluded_papers,
        "usage": "Evaluator only: never pass document prose, headings or positions to model.",
    }
    artifacts["evaluator_labels.json"] = (
        json.dumps(evaluator, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    manifest = {
        "schema_version": "section-evaluation-1",
        "cases": cases,
        "observed_at": observed_at.isoformat(),
        "observation_time_basis": "Local archive reread, not original HTTP capture time.",
        "source_state_basis": "history-raw archived state, no current GitHub refresh.",
        "selection": "All diagnostic PRs; heldout round-robin taxonomy sections, ascending repo/PR; "
        "exclude diagnostic identities; select before source validation.",
        "scope": "PR runtime only; papers excluded. Diagnostic date informed taxonomy development. "
        "Heldout date is identity-disjoint but not an unbiased generalization benchmark.",
        "coverage": {
            day: dict(Counter(r["expected_section"] for r in labels if r["day"] == day))
            for day in DAYS
        },
        "excluded_paper_count": len(excluded_papers),
        "source_failures_in_denominator": True,
        "sources": sources,
        "files": {name: digest(raw) for name, raw in artifacts.items()},
        "preparer_sha256": digest(Path(__file__).read_bytes()),
        "adapter_sha256": digest((ROOT / "scripts/evaluate_report_pair.py").read_bytes()),
    }
    output.mkdir(parents=True, exist_ok=False)
    for relative, raw in artifacts.items():
        path = output / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    write_json(output / "manifest.json", manifest)
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=ROOT.parent)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--heldout-count", type=int, default=9)
    args = parser.parse_args()
    result = prepare(args.workspace.resolve(), args.output.resolve(), args.heldout_count)
    print(
        json.dumps(
            {
                "cases": len(result["cases"]),
                "coverage": result["coverage"],
                "failures": [c for c in result["cases"] if c["status"] != "ready"],
            },
            ensure_ascii=True,
            indent=2,
        )
    )
