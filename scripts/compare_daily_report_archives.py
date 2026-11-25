"""Compare dated Word reports by their primary entry links and frozen search plans.

When an entry cites several PRs, its first labeled PR link is the comparison
identity. The other links remain in the output as related PRs.
"""

import argparse
import io
import json
import re
import statistics
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from zipfile import ZipFile

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PR = re.compile(r"https://github\.com/(vllm-project/vllm(?:-ascend)?)/pull/(\d+)(?:[?#].*)?$")
ENTRY = re.compile(r"^([AVP]\d+)\s")
CHAPTER = re.compile(r"^[一二三四五六七八九十]+\s")
FIELDS = {"问题", "优化方法", "效果与边界"}


def report(blob):
    entries, summary = {}, []
    number, chapter = None, None
    with ZipFile(io.BytesIO(blob)) as doc:
        links = {
            r.attrib["Id"]: r.attrib["Target"]
            for r in ET.fromstring(doc.read("word/_rels/document.xml.rels"))
            if r.attrib.get("TargetMode") == "External"
        }
        for p in ET.fromstring(doc.read("word/document.xml")).iter(W + "p"):
            text = "".join(t.text or "" for t in p.iter(W + "t")).strip()
            if CHAPTER.match(text):
                chapter, number = text, None
            elif match := ENTRY.match(text):
                number = match[1]
                if number in entries:
                    raise ValueError(f"Duplicate entry {number}")
                entries[number] = {"chapter": chapter, "title": text[match.end() :], "fields": {}}
            elif chapter == "一 本日归纳" and text:
                summary.append(text)
            elif number and (field := text.partition("："))[0] in FIELDS:
                entries[number]["fields"][field[0]] = field[2]
                if field[0] == "效果与边界":
                    primary = []
                    for link in p.iter(W + "hyperlink"):
                        url = links.get(link.get(REL + "id"), "")
                        label = "".join(t.text or "" for t in link.iter(W + "t")).strip()
                        if (m := PR.fullmatch(url)) and re.fullmatch(
                            r"(?:vLLM(?: Ascend)?|Ascend)\s*#" + m[2], label, re.I
                        ):
                            primary.append(f"github:pull:{m[1]}:{m[2]}")
                    if primary:
                        entries[number]["pr"] = primary[0]
                        if len(primary) > 1:
                            entries[number]["related_prs"] = list(dict.fromkeys(primary[1:]))
    prs = {row["pr"]: row for row in entries.values() if "pr" in row}
    if len(prs) != sum("pr" in row for row in entries.values()):
        raise ValueError("Duplicate primary PR within a day")
    missing = [n for n, row in entries.items() if not n.startswith("P") and "pr" not in row]
    if missing:
        raise ValueError(f"No unambiguous PR links for entries {missing}")
    return prs, sum(n.startswith("P") for n in entries), summary


def compare(manual, automatic, archive):
    rows, pairs = [], []
    with ZipFile(manual) as human, ZipFile(automatic) as system:
        names = {Path(n).name: n for n in human.namelist() if n.endswith(".docx")}
        counterpart = {Path(n).name: n for n in system.namelist() if n.endswith(".docx")}
        if names.keys() != counterpart.keys():
            raise ValueError("Report dates differ between archives")
        for name, doc in sorted(names.items()):
            stamp = re.search(r"(\d{8})\.docx$", name)[1]
            day = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}"
            gold, papers, _ = report(human.read(doc))
            actual, system_papers, summary = report(system.read(counterpart[name]))
            plan = json.loads((archive / day / "search-plan" / "selection-plan.json").read_bytes())
            found = {item["record_id"] for item in plan["inventory"]}
            selected = set(plan["selected_records"])
            receipts = {receipt["record_id"]: receipt for receipt in plan["receipts"]}
            if not actual.keys() <= selected <= found:
                raise ValueError(f"{day} report does not reconcile with archived selection")
            gold_states = Counter()
            skipped = {}
            for key in gold:
                gold_states[
                    "same_pr"
                    if key in actual
                    else "collected_only"
                    if key in selected
                    else "discovered_only"
                    if key in found
                    else "outside_discovery"
                ] += 1
                if key in found and key not in selected:
                    receipt = receipts.get(key, {})
                    ranking = receipt.get("shortlist") or {}
                    skipped[key] = {
                        "relevance": receipt.get("verdict"),
                        "ranking_status": ranking.get("status"),
                        "ranking_outcome": ranking.get("outcome"),
                        "reason": ranking.get("reason") or receipt.get("reason"),
                    }
            rows.append(
                {
                    "day": day,
                    "manual_prs": len(gold),
                    "system_prs": len(actual),
                    "manual_papers": papers,
                    "system_papers": system_papers,
                    "empty_verified_summary": not summary
                    or any("没有已核实" in p for p in summary),
                    "manual_pr_outcomes": dict(gold_states),
                    "manual_prs_skipped_at_collection": skipped,
                }
            )
            for key in sorted(gold.keys() & actual.keys()):
                pairs.append({"day": day, "pr": key, "manual": gold[key], "system": actual[key]})
    return rows, pairs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manual", type=Path)
    parser.add_argument("automatic", type=Path)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    rows, pairs = compare(args.manual, args.automatic, args.archive)
    args.output.write_text(
        json.dumps({"days": rows, "pairs": pairs}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    totals = Counter()
    outcomes = Counter()
    for row in rows:
        totals.update({k: v for k, v in row.items() if isinstance(v, int)})
        outcomes.update(row["manual_pr_outcomes"])
    print(dict(totals))
    print(dict(outcomes))
    if pairs:
        print(
            "Matched entries in same chapter:",
            sum(p["manual"]["chapter"] == p["system"]["chapter"] for p in pairs),
        )
        for version in ("manual", "system"):
            print(
                version,
                "matched median field characters",
                {
                    f: statistics.median(len(p[version]["fields"].get(f, "")) for p in pairs)
                    for f in sorted(FIELDS)
                },
            )


if __name__ == "__main__":
    main()
