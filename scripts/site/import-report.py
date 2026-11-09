"""Import versioned delivered reports into the separate read-only website repository."""

import argparse
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
# The site lives in its own repository; override with --public-dir or SITE_PUBLIC_DIR.
PUBLIC = Path(
    os.environ.get(
        "SITE_PUBLIC_DIR", ROOT.parent / "auto-research-report-website/public/data"
    )
)
ARTIFACTS = {"word": "report.docx", "markdown": "report.md", "flow": "flow.png"}


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def safe_url(url):
    p = urlsplit(url)
    if p.scheme not in {"http", "https"} or not p.netloc or p.username or p.password:
        raise ValueError("unsafe_source_url")
    if any(c.isspace() for c in url):
        raise ValueError("unsafe_source_url")
    return url


def source_file(directory, manifest, name, *, required=False):
    path = directory / name
    if not path.is_file():
        if required:
            raise ValueError("missing_artifact:" + name)
        return None
    if path.is_symlink() or path.resolve().parent != directory.resolve():
        raise ValueError("artifact_outside_source")
    expected = manifest.get("artifacts", {}).get(name)
    if not expected or sha(path) != expected:
        raise ValueError("artifact_hash_mismatch:" + name)
    return path


def entries(report):
    return [e for c in report.chapters for g in c.groups for e in g.entries]


def validate_report(report):
    from sage_vllm_daily.contracts.daily_report import DailyReportInput
    from sage_vllm_daily.daily_report.adapter import adapt_cards
    from sage_vllm_daily.daily_report.assembly import validate_report as validate

    # Reuse upstream adapters/checks without relabelling ordinary cards as drafts.
    cards = [e.card for e in entries(report)]
    normal, pending = [], []
    for card in cards:
        if card.needs_review:
            pending.append(card.model_dump(mode="json"))
            continue
        if card.source_type == "paper":
            if not card.work_id.startswith("paper:"):
                raise ValueError("paper_identity_mismatch")
            origin = {"kind": "paper", "identifier": card.work_id[6:]}
        else:
            import re

            match = re.fullmatch(
                r"github:(vllm-project/vllm(?:-ascend)?)#([1-9][0-9]*)", card.work_id
            )
            if not match:
                raise ValueError("github_identity_mismatch")
            origin = {"kind": "github_pr", "repository": match[1], "pr_number": int(match[2])}
        normal.append(
            {
                "card_id": card.card_id,
                "origin": origin,
                "report_content": card.content.model_dump(mode="json"),
            }
        )
    probe = DailyReportInput(
        schema_version="daily-report-input/0.2",
        day=report.day,
        synthetic=report.synthetic,
        coverage_notice=report.coverage_notice,
        cards=normal,
        pending_cards=pending,
    )
    adapted = adapt_cards(probe)
    validate(report, adapted)


def refresh_pending_layout(source, report, source_hash):
    """Explicit new presentation version, NOT a replay-cache override or semantic revision."""
    from sage_vllm_daily.contracts.daily_report import DailyReportInput, GroupReply
    from sage_vllm_daily.orchestration.daily_report import run_daily_report

    rows = entries(report)
    if not rows or not all(e.card.needs_review for e in rows) or report.summary:
        raise ValueError("layout_refresh_requires_all_pending_draft")
    projection = []
    for row in rows:
        data = row.card.model_dump(mode="json")
        content = data["content"]
        expected = [] if data["source_type"] == "paper" else [content["chapter"]]
        if content["diagram_nodes"] not in ([], expected):
            raise ValueError("layout_refresh_cannot_reclassify")
        content["diagram_nodes"] = expected
        projection.append(data)
    prepared = ROOT / "outputs/site-import-prepared" / source_hash
    output = prepared / "current-layout"
    marker = prepared / "layout-provenance.json"
    if output.exists():
        if (
            not marker.is_file()
            or read(marker).get("source_report_sha256") != source_hash
            or read(marker).get("new_report_sha256") != sha(output / "report.json")
        ):
            raise ValueError("layout_refresh_output_already_exists")
        return output
    batch = DailyReportInput(
        schema_version="daily-report-input/0.2",
        day=report.day,
        synthetic=report.synthetic,
        coverage_notice=report.coverage_notice,
        cards=[],
        pending_cards=projection,
    )
    write(prepared / "delivered-input.json", batch.model_dump(mode="json"))
    groups = {
        chapter.key: {
            "intro": chapter.intro,
            "groups": []
            if chapter.key == "papers"
            else [
                {"title": g.title, "card_ids": [e.card.card_id for e in g.entries]}
                for g in chapter.groups
            ],
        }
        for chapter in report.chapters
    }

    class DeliveredLayout:
        # Existing *delivered* prose/groups are input, not stale model responses.
        # No responses attribute, no new model/cache claims or altered review receipts.
        def group(self, chapter, cards):
            return GroupReply.model_validate(groups[chapter], strict=True)

        def summarize(self, cards):
            raise ValueError("pending_draft_must_not_generate_summary")

    run_daily_report(prepared / "delivered-input.json", output, DeliveredLayout())
    updated = read(output / "report.json")
    old = report.model_dump(mode="json")
    # Only the current diagram positions and their generated table may change.
    for version in (old, updated):
        version.pop("diagram_numbers", None)
        for chapter in version["chapters"]:
            for group in chapter["groups"]:
                for entry in group["entries"]:
                    entry["card"]["content"].pop("diagram_nodes", None)
    if old != updated:
        raise ValueError("layout_refresh_changed_delivered_content")
    write(
        marker,
        {
            "source_report_sha256": source_hash,
            "source_report_schema": report.schema_version,
            "operation": "pending-diagram-layout-only",
            "model_calls": 0,
            "semantic_review": "unchanged",
            "new_report_sha256": sha(output / "report.json"),
        },
    )
    return output


def provenance_projection(source, manifest, report, slug):
    cards = []
    cp = source_file(source, manifest, "cards.jsonl")
    if cp:
        cards = [json.loads(line) for line in cp.read_text().splitlines() if line.strip()]
    events = []
    ep = source_file(source, manifest, "events.jsonl")
    if ep:
        events = [json.loads(line) for line in ep.read_text().splitlines() if line.strip()]
    source_by_id = {}
    for c in cards:
        identity = c.get("card_id") or c.get("event", {}).get("event_id")
        if identity:
            source_by_id[identity] = c
    event_by_id = {e["event_id"]: e for e in events}
    audit_path = source_file(source, manifest, "writing-audit.json")
    audits = {a["card_id"]: a for a in read(audit_path)} if audit_path else {}
    failure_path = source_file(source, manifest, "analysis-failures.json")
    failures = read(failure_path) if failure_path else []
    failure_by_id = {f["event_id"]: f for f in failures}
    evidence, outcomes = {}, {}
    for entry in entries(report):
        identity = entry.card.card_id
        original = source_by_id.get(identity, {})
        event = original.get("event", event_by_id.get(identity, {}))
        source_items = []
        for item in original.get("evidence_items", []):
            url = safe_url(item["locator"])
            text = item["text"]
            source_items.append(
                {
                    "id": item["item_id"],
                    "kind": item["source_type"],
                    "url": url,
                    "excerpt": text[:24000],
                    "truncated": len(text) > 24000,
                    "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                }
            )
        if not source_items and event.get("body") and event.get("url"):
            text = event["body"]
            source_items.append(
                {
                    "id": event["event_id"] + ":body",
                    "kind": "pr_body",
                    "url": safe_url(event["url"]),
                    "excerpt": text[:24000],
                    "truncated": len(text) > 24000,
                    "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                }
            )
        section = (
            original.get("report_section")
            or failure_by_id.get(identity, {}).get("report_section")
            or {}
        )
        audit = audits.get(identity, {})
        evidence[identity] = {
            "excerpt": source_items[0]["excerpt"] if source_items else None,
            "note": "来源摘录按原归档保存；来源存在不表示结论已通过审核。"
            if source_items
            else "未交付可关联的来源摘录。",
            "items": source_items,
            "observed_at": event.get("observed_at"),
            "occurred_at": event.get("occurred_at"),
        }
        outcomes[identity] = {
            "analysis": "failed"
            if identity in failure_by_id
            else "card_delivered"
            if original
            else "not_delivered",
            "review": original.get("final_status") or original.get("review_status"),
            "classification": section.get("status"),
            "classification_receipt": bool(section.get("verification")),
            "writing": audit.get("status"),
            "writing_error": audit.get("error_code"),
        }
    return {
        "id": "run-" + slug,
        "report_id": slug,
        "synthetic": report.synthetic,
        "program_status": manifest.get("status", "not_delivered"),
        "semantic_quality": manifest.get("semantic_quality", "not_assessed"),
        "published": None,
        "discovery": None,
        "analysis_failures": len(failures) if failure_path else manifest.get("analysis_failures"),
        "title_failures": manifest.get("title_failures"),
        "input_sha256": manifest.get("input_sha256", ""),
        "checks": {k: v for k, v in manifest.get("checks", {}).items() if isinstance(v, str)},
        "evidence": evidence,
        "outcomes": outcomes,
        "scope_notice": report.coverage_notice or "仅覆盖本次交付文件，完整发现范围未交付。",
        "source_report_sha256": sha(source / "report.json"),
    }


def import_report(directory, public=PUBLIC, *, refresh_layout=False):
    from sage_vllm_daily.contracts.daily_report import DailyReport

    source = directory.resolve()
    if not source.is_dir():
        raise ValueError("report_directory_missing")
    if not public.parent.is_dir():
        raise ValueError(
            "public_dir_missing: check out the website repository or pass --public-dir"
        )
    manifest = read(source / "manifest.json")
    raw = source_file(source, manifest, "report.json", required=True)
    report = DailyReport.model_validate_json(raw.read_bytes())
    if manifest.get("synthetic") != report.synthetic:
        raise ValueError("manifest_source_kind_mismatch")
    for row in entries(report):
        for link in row.card.content.source_links:
            safe_url(link.url)
    layout_source = None
    original_report_hash = sha(raw)
    if refresh_layout:
        layout_source = refresh_pending_layout(source, report, original_report_hash)
        delivered_manifest = read(layout_source / "manifest.json")
        delivered_report = DailyReport.model_validate_json(
            (layout_source / "report.json").read_bytes()
        )
    else:
        delivered_manifest, delivered_report = manifest, report
    validate_report(delivered_report)
    slug = "r-" + report.day.isoformat() + "-" + sha((layout_source or source) / "report.json")[:12]
    run = provenance_projection(source, manifest, report, slug)
    run["layout_refreshed"] = layout_source is not None
    item = {
        "id": slug,
        "day": report.day.isoformat(),
        "version": slug.rsplit("-", 1)[1],
        "run": run["id"],
        "title": "社区工程日报" if not report.synthetic else "合成报告",
        "scenario": "真实 PR 历史试跑" if not report.synthetic else "合成样例",
        "status": "available",
        "synthetic": report.synthetic,
        "notice": report.coverage_notice or "仅覆盖本次交付范围。",
        "entries": len(entries(report)),
        "pending": sum(e.card.needs_review for e in entries(report)),
        "source_report_sha256": original_report_hash,
        "assets": {},
    }
    public.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".import-", dir=public) as work:
        staging = Path(work)
        for key, filename in {"report": "report.json", **ARTIFACTS}.items():
            artifact = source_file(
                layout_source or source, delivered_manifest, filename, required=key == "report"
            )
            if artifact:
                shutil.copyfile(artifact, staging / filename)
                asset = {"path": f"/data/{slug}/{filename}", "sha256": sha(artifact)}
                if key == "report":
                    item["report"] = asset
                else:
                    item["assets"][key] = asset
        write(staging / "run.json", run)
        item["runData"] = {"path": f"/data/{slug}/run.json", "sha256": sha(staging / "run.json")}
        target = public / slug
        if target.exists():
            if sorted(f.name for f in target.iterdir()) != sorted(
                f.name for f in staging.iterdir()
            ) or any(sha(f) != sha(target / f.name) for f in staging.iterdir()):
                raise ValueError("immutable_report_version_conflict")
        else:
            staging.rename(target)
    index = public / "catalog.json"
    catalog = read(index) if index.exists() else {"schema_version": "site-index/0.1", "items": []}
    if catalog.get("schema_version") != "site-index/0.1":
        raise ValueError("unsupported_site_index")
    catalog["items"] = [i for i in catalog["items"] if i["id"] != slug] + [item]
    catalog["items"].sort(
        key=lambda i: (-int(i["day"].replace("-", "")), i["synthetic"], i["version"], i["id"])
    )
    temporary = public / ".catalog-next.json"
    write(temporary, catalog)
    temporary.replace(index)
    return item


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report-dir", type=Path, required=True)
    parser.add_argument("--public-dir", type=Path, default=PUBLIC)
    parser.add_argument(
        "--refresh-pending-layout",
        action="store_true",
        help="Explicitly re-export all-pending historical draft layout, retaining content",
    )
    args = parser.parse_args()
    try:
        result = import_report(
            args.report_dir, args.public_dir, refresh_layout=args.refresh_pending_layout
        )
    except (ValueError, KeyError, OSError) as error:
        raise SystemExit("Import failed: " + str(error)) from error
    print(
        json.dumps(
            {
                "id": result["id"],
                "day": result["day"],
                "entries": result["entries"],
                "synthetic": result["synthetic"],
            },
            ensure_ascii=False,
        )
    )
