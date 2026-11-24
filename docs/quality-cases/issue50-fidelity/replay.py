"""Replay the Issue #50 acceptance baseline without model or retrieval calls."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "fixtures"
CASES = {
    "direct_pass": (("review_loop", "test_one_round_pass_is_offline_and_nonmutating"),),
    "search_revise_pass": (("review_loop", "test_search_evidence_rewrite_then_pass"),),
    "no_new_evidence": (("review_loop", "test_search_exhaustion_counts_actual_new_locators"),),
    "contradiction_cannot_fix": (
        ("review_loop", "test_contradicted_claim_that_cannot_be_repaired_stays_pending"),
    ),
    "missing_or_wrong_source": (
        ("review_graph", "test_a_gap_without_added_evidence_keeps_blocking"),
        ("review_graph", "test_evidence_from_another_pull_request_does_not_clear_the_gap"),
    ),
    "budget_timeout": (("review_loop", "test_budget_before_review"),),
    "protocol_error": (("review_graph", "test_node_exception_is_terminal"),),
    "unconfirmed_classification": (
        ("production_daily_report", "test_pending_not_promoted_and_visible"),
    ),
    "invalid_classification_support": (
        ("section_classifier", "test_invalid_support_cannot_confirm"),
    ),
    "preserve_candidate_when_reclassification_fails": (
        ("section_classifier", "test_second_transport_failure_retains_candidate"),
    ),
    "writing_failure": (
        (
            "production_daily_report",
            "test_writer_failure_included_as_draft_with_diagnostics_and_raw_bytes",
        ),
    ),
    "stale_receipt": (
        ("production_writer", "test_stale_body_stripped_and_receipt_cannot_be_reused"),
    ),
    "failed_title": (
        (
            "daily_display_v2",
            "test_title_failure_stays_partial_even_when_inventory_is_fully_included",
        ),
    ),
    "initial_analysis_failure": (
        ("production_daily_report", "test_legacy_typed_input_discloses_initial_failure_count"),
    ),
}


def read_json(path):
    return json.loads(path.read_bytes())


def read_rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def entries(report):
    return {
        item["card"]["card_id"]: item
        for chapter in report["chapters"]
        for group in chapter["groups"]
        for item in group["entries"]
    }


def check_index(index):
    actual = {
        path.relative_to(ROOT).as_posix()
        for path in [*FIXTURES.rglob("*"), ROOT / "adjudication.md"]
        if path.is_file()
    }
    expected = set(index["files"])
    require(
        actual == expected,
        f"Fixture inventory: missing={sorted(expected - actual)}, "
        f"extra={sorted(actual - expected)}",
    )
    for name, record in index["files"].items():
        observed = sha256(ROOT / name)
        require(
            observed == record["sha256"],
            f"SHA-256 mismatch in {name}: expected {record['sha256']}, got {observed}",
        )


def check_inputs():
    source = FIXTURES / "production"
    manifest = read_json(source / "provenance.json")
    require(sha256(source / "snapshot.json") == manifest["source_sha256"], "Snapshot hash")
    events = {event["event_id"]: event for event in read_json(source / "snapshot.json")["events"]}
    cards = {card["event"]["event_id"]: card for card in read_rows(source / "cards.jsonl")}
    logs = read_json(source / "review-rounds.json")
    require(
        set(events) == set(cards) == {row["card_id"] for row in logs},
        "Card/event/log set",
    )
    for card_id, event in events.items():
        rounds = [row for row in logs if row["card_id"] == card_id]
        require([row["round"] for row in rounds] == list(range(1, len(rounds) + 1)), card_id)
        for previous, current in zip(rounds, rounds[1:]):
            require(
                previous["after"]["analysis"] == current["before"]["analysis"],
                f"{card_id}: gap between review rounds",
            )
        stages = [card for row in rounds for card in (row["before"], row["after"])]
        stages.append(cards[card_id])
        for card in stages:
            require(card["event"] == event, f"{card_id}: event changed")
            (evidence,) = card["evidence_items"]
            require(
                not evidence["truncated"]
                and evidence["locator"] == event["url"]
                and evidence["text"] == event["body"],
                f"{card_id}: evidence drift or truncation",
            )
        require(
            stages[-2]["analysis"] == stages[-1]["analysis"],
            f"{card_id}: analysis drift",
        )
        for row in rounds:
            for claim in row["verdict"]["claim_checks"]:
                require(
                    set(claim["evidence_item_ids"])
                    <= {e["item_id"] for e in row["after"]["evidence_items"]},
                    f"{card_id}: unresolved evidence reference",
                )
    return cards, logs


def check_report(report_dir, cards, logs):
    source = FIXTURES / "production"
    expected = {
        **{name: source / name for name in ("cards.jsonl", "report.json", "report.md")},
        **{
            name: FIXTURES / "expected" / name
            for name in ("pending.json", "analysis-failures.json")
        },
    }
    for name, path in expected.items():
        require(
            sha256(report_dir / name) == sha256(path),
            f"Replay drift in {name}; compare with {path.relative_to(ROOT)}",
        )
    report = read_json(report_dir / "report.json")
    older = entries(read_json(FIXTURES / "comparison" / "report.json"))
    current = entries(report)
    pending = {row["card_id"]: row for row in read_json(report_dir / "pending.json")}
    markdown = (report_dir / "report.md").read_text(encoding="utf-8")
    require(
        len(report["chapters"]) == 9 and len(re.findall(r"^## ", markdown, re.M)) == 11,
        "Expected nine content chapters and eleven Markdown sections",
    )
    require(markdown.count("需要人工核查。") == len(cards), "Missing Markdown review marker")
    require(
        set(cards) == set(current) == set(older) == set(pending),
        "Report or pending identities",
    )
    manifest = read_json(report_dir / "manifest.json")
    require(
        manifest["selected_cards"] == 0 and manifest["pending_cards"] == len(cards),
        "Promotion",
    )
    require(manifest["generation_mode"] == "ReplayGenerator", "Expected frozen responses")
    require(not (report_dir / "model.trace.jsonl").exists(), "Unexpected model trace")
    require(manifest["status"] == "partial_draft", "Expected pending draft")
    require(manifest["semantic_quality"] == "not_assessed", "Unexpected semantic verdict")
    require(
        manifest["checks"]["markdown_word_text_sources_image"] == "passed",
        "Export drift",
    )
    require(
        not read_json(report_dir / "analysis-failures.json"),
        "Unexpected initial failure",
    )
    results = []
    audits = {row["card_id"]: row for row in read_json(source / "writing-audit.json")}
    costs = read_json(source / "stage-costs.json")
    for card_id, card in cards.items():
        item = current[card_id]
        content = item["card"]["content"]
        require(
            item["card"]["needs_review"] and pending[card_id]["status"] == card["review_status"],
            f"{card_id}: changed review state",
        )
        require(
            {link["url"] for link in content["source_links"]} == {card["event"]["url"]},
            f"{card_id}: changed source URL",
        )
        require(
            content["body"] is None and pending[card_id]["body"] is None,
            f"{card_id}: unverified body published as verified",
        )
        diagram_numbers = [
            number for group in report["diagram_numbers"].values() for number in group
        ]
        require(diagram_numbers.count(item["number"]) == 1, f"{card_id}: diagram")
        rounds = [row for row in logs if row["card_id"] == card_id]
        audit = audits[card_id]
        results.append(
            {
                "card_id": card_id,
                "source": card["event"]["url"],
                "review_status": card["review_status"],
                "section_status": card["report_section"]["status"],
                "report_number": item["number"],
                "old_problem": older[card_id]["card"]["content"]["problem"],
                "replay_problem": content["problem"],
                "historical_cost": costs[card_id],
                "writer": {key: audit[key] for key in ("status", "error_code", "calls", "usage")},
                "review_rounds": len(rounds),
                "escalate_reason": rounds[-1]["verdict"]["escalate_reason"],
            }
        )
    return results


def check_holdout():
    from sage_vllm_daily.review.profile import ReportProfile
    from sage_vllm_daily.review.rules import rule_review
    from sage_vllm_daily.schemas import EvidenceCard

    archive = read_json(FIXTURES / "holdout" / "vllm-63927.json")
    initial = archive["initial"]
    (evidence,) = initial["evidence_items"]
    source = read_json(FIXTURES / "holdout" / "source.json")
    require(
        not evidence["truncated"] and evidence == source,
        "Holdout source incomplete",
    )
    arms = {}
    for name in ("one_review", "one_local_repair", "full_loop"):
        arm = archive[name]
        require(
            arm["card"]["evidence_items"] == initial["evidence_items"],
            "Holdout source drift",
        )
        arms[name] = {k: arm[k] for k in ("status", "guard", "round", "usage", "review_tokens")}
    # Remove the historical inference-v1 classification only for this rule-layer probe.
    current = EvidenceCard.model_validate({**initial, "report_section": None})
    issues = rule_review(current, profile=ReportProfile())
    return {
        "source": initial["event"]["url"],
        "historical_arms": arms,
        "current_rule_issues": [issue.model_dump(mode="json") for issue in issues],
    }


def run_terminal_matrix(repo, output, env):
    xml = output / "terminal-matrix.xml"
    targets = [
        f"tests/test_{module}.py::{name}" for group in CASES.values() for module, name in group
    ]
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-o",
        "addopts=",
        "-q",
        "--junitxml",
        str(xml),
        *targets,
    ]
    with (output / "terminal-matrix.log").open("wb") as log:
        status = subprocess.run(command, cwd=repo, env=env, stdout=log, stderr=subprocess.STDOUT)
    records = list(ElementTree.parse(xml).iter("testcase")) if xml.is_file() else []
    result = {}
    failed = []
    for scenario, group in CASES.items():
        result[scenario] = {}
        for module, name in group:
            instances = [
                {
                    "test": node.get("name"),
                    "passed": all(
                        node.find(key) is None for key in ("error", "failure", "skipped")
                    ),
                }
                for node in records
                if node.get("classname", "").split(".")[-1] == f"test_{module}"
                and node.get("name", "").split("[")[0] == name
            ]
            result[scenario][name] = instances
            if not instances or not all(instance["passed"] for instance in instances):
                failed.append(f"{scenario}/{name}")
    write_json(output / "terminal-matrix.json", result)
    require(
        status.returncode == 0 and not failed,
        f"Terminal matrix failed (pytest {status.returncode}): {', '.join(failed)}. "
        "See terminal-matrix.log and terminal-matrix.json.",
    )
    return len(records)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# Block socket connections before loading the production CLI. Pytest's existing
# deny_real_network fixture guards the separately executed terminal tests.
OFFLINE_CLI = """
import socket

def blocked(*args, **kwargs):
    raise AssertionError("network access is disabled during fixture replay")

socket.socket.connect = socket.socket.connect_ex = socket.create_connection = blocked
from sage_vllm_daily.cli import main
raise SystemExit(main())
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New output directory")
    parser.add_argument("--font-file", type=Path, help="CJK font for Word diagram")
    args = parser.parse_args()
    repo = ROOT.parents[2]
    output = args.output.resolve()
    try:
        output.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        print(exc, file=sys.stderr)
        return 1

    result = {}
    try:
        index = read_json(ROOT / "index.json")
        check_index(index)
        cards, logs = check_inputs()
        head, source_tree, config_tree = subprocess.check_output(
            ["git", "rev-parse", "HEAD", "HEAD:src", "HEAD:config"],
            cwd=repo,
            text=True,
        ).splitlines()
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain", "--", "src", "config", "tests"],
            cwd=repo,
            text=True,
        )
        require(not dirty, "Commit src, config and test changes before replaying")
        result["code"] = {"commit": head, "source_tree": source_tree, "config_tree": config_tree}
        result["report_baseline"] = index["report_baseline"]
        result["matches_report_baseline"] = (
            source_tree == index["report_baseline"]["source_tree"]
            and config_tree == index["report_baseline"]["config_tree"]
        )
        result["index_sha256"] = sha256(ROOT / "index.json")

        source = FIXTURES / "production"
        report_dir = output / "report"
        env = {**os.environ, "PYTHONPATH": str(repo / "src"), "PYTHONUTF8": "1"}
        command = [
            sys.executable,
            "-c",
            OFFLINE_CLI,
            "assemble-report",
            "--input",
            str(source / "cards.jsonl"),
            "--responses",
            str(source / "responses.json"),
            "--writing-audit",
            str(source / "writing-audit.json"),
            "--analysis-failures",
            str(source / "analysis-failures.json"),
            "--date",
            read_json(source / "provenance.json")["report_date"],
            "--output",
            str(report_dir),
        ]
        if args.font_file:
            command.extend(("--font-file", str(args.font_file.resolve())))
        subprocess.run(command, cwd=repo, env=env, check=True)
        result["cards"] = check_report(report_dir, cards, logs)
        result["historical_grouping_cost"] = {
            tag: read_json(FIXTURES / folder / "grouping-cost.json")
            for folder, tag in index["historical_report_commits"].items()
        }
        sys.path.insert(0, str(repo / "src"))
        result["holdout"] = check_holdout()
        manifest = read_json(report_dir / "manifest.json")
        result["report_replay"] = {
            "mode": manifest["generation_mode"],
            "status": manifest["status"],
            "checks": manifest["checks"],
            "artifacts": manifest["artifacts"],
            "model_calls": 0,
            "tool_calls": 0,
        }
        result["terminal_tests_passed"] = run_terminal_matrix(repo, output, env)
        result["status"] = "passed"
    except (OSError, ValueError, subprocess.CalledProcessError, ElementTree.ParseError) as exc:
        result.update(status="failed", error=str(exc))
        print(exc, file=sys.stderr)
    write_json(output / "result.json", result)
    return int(result["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
