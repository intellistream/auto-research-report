"""Export only repository-owned synthetic samples; never ingest production data implicitly."""

import hashlib
import json
import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# The site lives in its own repository; override with SITE_PUBLIC_DIR.
TARGET = Path(
    os.environ.get(
        "SITE_PUBLIC_DIR", ROOT.parent / "auto-research-report-website/public/data"
    )
)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def export():
    from sage_vllm_daily.contracts.daily_report import DailyReport

    previous = (
        read(TARGET / "catalog.json") if (TARGET / "catalog.json").exists() else {"items": []}
    )
    catalog = [item for item in previous["items"] if item.get("synthetic") is False]
    for slug, folder, title, version in [
        ("normal", "normal", "完整日报阅读样例", "sample-1"),
        ("pending", "pending", "包含待核查条目的样例", "sample-2"),
    ]:
        source = ROOT / "outputs/site-preview" / folder
        report = read(source / "report.json")
        DailyReport.model_validate(report)
        if report["synthetic"] is not True:
            raise ValueError("Preview exporter accepts synthetic samples only")
        manifest = read(source / "manifest.json")
        entries = [
            entry
            for chapter in report["chapters"]
            for group in chapter["groups"]
            for entry in group["entries"]
        ]
        target = TARGET / slug
        target.mkdir(parents=True, exist_ok=True)

        def copy(name):
            path = source / name
            expected = manifest["artifacts"].get(name)
            if not expected or digest(path) != expected:
                raise ValueError(f"Invalid source artifact: {name}")
            shutil.copyfile(path, target / name)
            return {"path": f"/data/{slug}/{name}", "sha256": digest(path)}

        input_data = read(source / "input.json")
        evidence = {}
        for entry in entries:
            card_id = entry["card"]["card_id"]
            original = next(
                (
                    c
                    for c in input_data["cards"]
                    if c.get("card_id", c.get("event", {}).get("event_id")) == card_id
                ),
                {},
            )
            excerpt = original.get("event", {}).get("body")
            evidence[card_id] = {
                "excerpt": excerpt,
                "note": "合成输入中的原始材料；尚未交付逐条引用定位，不能据此认定结论通过核验。",
            }
        run = {
            "id": f"fixture-{slug}",
            "report_id": slug,
            "synthetic": True,
            "program_status": manifest["status"],
            "semantic_quality": manifest["semantic_quality"],
            "published": None,
            "discovery": None,
            "analysis_failures": manifest["analysis_failures"],
            "title_failures": manifest["title_failures"],
            "input_sha256": manifest["input_sha256"],
            "checks": manifest["checks"],
            "evidence": evidence,
        }
        write(target / "run.json", run)
        catalog.append(
            {
                "id": slug,
                "day": report["day"],
                "version": version,
                "run": run["id"],
                "title": title,
                "scenario": "完整阅读" if slug == "normal" else "待核查展示",
                "status": "available",
                "synthetic": True,
                "notice": report["coverage_notice"],
                "entries": len(entries),
                "pending": sum(e["card"].get("needs_review", False) for e in entries),
                "report": copy("report.json"),
                "assets": {
                    "word": copy("report.docx"),
                    "markdown": copy("report.md"),
                    "flow": copy("flow.png"),
                },
                "runData": {
                    "path": f"/data/{slug}/run.json",
                    "sha256": digest(target / "run.json"),
                },
            }
        )
    for slug, day, status, title, notice in [
        (
            "empty",
            "2026-11-04",
            "zero_candidates",
            "零候选状态演示",
            "合成界面状态：模拟已完整发现且当天合入候选为零；未执行该日期的真实采集。",
        ),
        (
            "not-generated",
            "2026-11-05",
            "not_generated",
            "尚未生成状态演示",
            "合成界面状态：模拟尚未生成报告，不代表真实任务运行状态。",
        ),
        (
            "failed",
            "2026-11-06",
            "failed",
            "生成失败状态演示",
            "合成界面状态：模拟上游产物缺失；没有用旧报告替代该日期，也没有真实错误日志。",
        ),
    ]:
        catalog.append(
            {
                "id": slug,
                "day": day,
                "version": "state-demo",
                "run": f"fixture-{slug}",
                "title": title,
                "scenario": "状态演示",
                "status": status,
                "synthetic": True,
                "notice": notice,
                "entries": 0,
                "pending": 0,
                "assets": {},
            }
        )
    catalog.sort(
        key=lambda i: (-int(i["day"].replace("-", "")), i["synthetic"], i["version"], i["id"])
    )
    write(TARGET / "catalog.json", {"schema_version": "site-index/0.1", "items": catalog})
    print(f"Exported {len(catalog)} synthetic preview records")


if __name__ == "__main__":
    export()
