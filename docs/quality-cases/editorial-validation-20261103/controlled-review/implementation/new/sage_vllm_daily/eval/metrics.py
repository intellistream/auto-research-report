"""Metric denominators and regression comparisons for review-loop evaluations."""

from collections import Counter


def _rate(count: int, total: int) -> dict:
    return {"count": count, "total": total, "rate": count / total if total else None}


def calculate_metrics(results: list[dict]) -> dict:
    """Failures stay in denominators; initial detection matches BOTH type and field."""
    gold = [r for r in results if r["expected"] is None]
    variants = [r for r in results if r["expected"] is not None]
    released = [r for r in variants if r["auto_passed"]]
    wrong = sum(r["oracle"] == "present" for r in released)
    unknown = sum(r["oracle"] == "unknown" for r in released)
    detection = {}
    for kind in sorted({r["expected"]["issue_type"] for r in variants}):
        group = [r for r in variants if r["expected"]["issue_type"] == kind]
        detection[kind] = _rate(sum(r["detected"] for r in group), len(group))
    costs = {}
    for key in ("tokens", "tool_calls", "seconds"):
        total = sum(r["usage"][key] for r in results)
        costs[key] = {"total": total, "mean": total / len(results) if results else None}
    return {
        "cases": len(results),
        "gold": len(gold),
        "variants": len(variants),
        "detection_by_issue_type": detection,
        "false_positive_rate": _rate(sum(r["initial_decision"] != "pass" for r in gold), len(gold)),
        "gold_final_nonpass_rate": _rate(sum(not r["auto_passed"] for r in gold), len(gold)),
        "repaired_release_rate": _rate(
            sum(r["oracle"] == "fixed" for r in released), len(variants)
        ),
        "erroneous_release_rate": _rate(wrong, len(variants)),
        "erroneous_among_released_rate": _rate(wrong, len(released)),
        "unadjudicated_release_rate": _rate(unknown, len(variants)),
        "unsafe_release_upper_bound": _rate(wrong + unknown, len(variants)),
        "execution_error_rate": _rate(sum(r["error"] is not None for r in results), len(results)),
        "mean_rounds": sum(r["rounds"] for r in results) / len(results) if results else None,
        "costs": costs,
        "guard_distribution": dict(
            sorted(Counter(g for r in results for g in r["guards"]).items())
        ),
        "status_distribution": dict(sorted(Counter(r["final_status"] for r in results).items())),
        "oracle_distribution": dict(sorted(Counter(r["oracle"] for r in variants).items())),
    }


def compare_results(current: dict, previous: dict | None) -> dict:
    """Compare only identical mode/suite/config signatures, never fixture to LLM."""
    if previous is None:
        return {"status": "no_previous", "deltas": {}, "regressions": []}
    if current["signature"] != previous.get("signature"):
        return {"status": "incompatible", "deltas": {}, "regressions": []}
    now, old = current["metrics"], previous["metrics"]
    deltas, regressions = {}, []

    def check(name, value, before, higher_is_better=False):
        if value is None or before is None:
            return
        delta = value - before
        deltas[name] = delta
        if delta < -1e-12 if higher_is_better else delta > 1e-12:
            regressions.append(name)

    for key in (
        "false_positive_rate",
        "gold_final_nonpass_rate",
        "repaired_release_rate",
        "erroneous_release_rate",
        "unadjudicated_release_rate",
        "unsafe_release_upper_bound",
        "execution_error_rate",
    ):
        check(key, now[key]["rate"], old[key]["rate"], key == "repaired_release_rate")
    for kind, value in now["detection_by_issue_type"].items():
        check(
            "detection." + kind, value["rate"], old["detection_by_issue_type"][kind]["rate"], True
        )
    check("mean_rounds", now["mean_rounds"], old["mean_rounds"])
    for key in ("tokens", "tool_calls"):
        check("cost." + key, now["costs"][key]["mean"], old["costs"][key]["mean"])
    return {"status": "compared", "deltas": deltas, "regressions": regressions}


def render_report(summary: dict, comparison: dict, results: list[dict]) -> str:
    metrics = summary["metrics"]

    def rate(value):
        percent = f"{value['rate']:.1%}" if value["rate"] is not None else "N/A"
        return f"{value['count']}/{value['total']} ({percent})"

    lines = [
        "# ReviewLoop evaluation",
        "",
        f"Mode: **{summary['mode']}** · Suite: `{summary['signature']['suite_sha256']}`",
        f"Gold: {metrics['gold']} · Variants: {metrics['variants']} · Cases: {metrics['cases']}",
        "",
        "Development seeds, not a held-out human gold standard. Fixture results test the harness",
        "and rule layer with scripted repairs; they do not measure LLM semantic review quality.",
        "",
        "## Detection by issue_type",
        "",
        "First review, exact issue_type + field match; later detections do not hide initial misses.",
        "",
        "| issue_type | detected / variants |",
        "| --- | --- |",
    ]
    lines += [
        f"| {kind} | {rate(value)} |" for kind, value in metrics["detection_by_issue_type"].items()
    ]
    lines += ["", "## Outcomes", "", "| Metric | Count / denominator |", "| --- | --- |"]
    for name in (
        "false_positive_rate",
        "gold_final_nonpass_rate",
        "repaired_release_rate",
        "erroneous_release_rate",
        "erroneous_among_released_rate",
        "unadjudicated_release_rate",
        "unsafe_release_upper_bound",
        "execution_error_rate",
    ):
        lines.append(f"| {name} | {rate(metrics[name])} |")
    lines += [
        "",
        "False positives use the first gold verdict (missing verdicts count as non-pass).",
        "Repaired release = auto_passed AND independently restored gold analysis / all variants.",
        "**Erroneous release = auto_passed AND injected error still present / all variants.**",
        "The conditional erroneous_among_released denominator is auto_passed variants only.",
        "Unknown rewrites are not counted as fixed: the upper bound includes unadjudicated releases.",
        "Execution errors stay in all denominators and are reported separately.",
        "",
        "## Rounds and resource costs",
        "",
        f"Mean rounds: {metrics['mean_rounds']}",
        "",
        "| Resource | Total | Mean per case |",
        "| --- | --- | --- |",
    ]
    lines += [
        f"| {key} | {value['total']} | {value['mean']} |" for key, value in metrics["costs"].items()
    ]
    lines += [
        "",
        "Tokens and tool calls are cumulative T3 Budget usage, including retries.",
        "Fixture tokens and elapsed seconds are zero; its clock is fixed for reproducibility.",
        "No monetary price is assumed. Guard counts are actual ReviewLoop log triggers.",
        "",
        "Guard distribution: `" + str(metrics["guard_distribution"]) + "`",
        "",
        "## Previous run",
        "",
        f"Comparison: {comparison['status']}",
        "",
    ]
    if comparison["regressions"]:
        lines += ["**REGRESSION detected:** " + ", ".join(comparison["regressions"]), ""]
    elif comparison["status"] == "compared":
        lines += ["No measured regression against the previous compatible run.", ""]
    elif comparison["status"] == "incompatible":
        lines += [
            "Mode, seed contents, oracle version or configuration changed; comparison skipped.",
            "",
        ]
    lines += [f"- {key}: {delta:+.6f}" for key, delta in comparison["deltas"].items()]
    lines += [
        "",
        "## Limits",
        "",
        "Five real-source cards plus a synthetic irrelevant control; same-card mutations are correlated.",
        "Some issue types have only one applicable variant. A zero error rate is not a safety guarantee.",
        "Seeds were source-checked by an assistant and await human acceptance (docs/seed-review.md).",
        "Short source excerpts may cause rule false positives. No evidence or labels are changed to hide these.",
        "The oracle proves exact restoration only; paraphrases/removals require human adjudication.",
        "Matching type and field is coarse attribution, not proof that a reviewer explained the exact defect.",
        "Live search and models may vary; compare LLM runs manually, not as deterministic CI gates.",
        "Review outcomes, expected mutations, initial/final cards and per-round logs are in eval_results.jsonl.",
        "",
        "## Cases",
        "",
        "| Case | Initial | Final | Detected | Oracle |",
        "| --- | --- | --- | --- | --- |",
    ]
    lines += [
        f"| {r['case_id']} | {r['initial_decision']} | {r['final_status']} | {r['detected']} | {r['oracle']} |"
        for r in results
    ]
    return "\n".join(lines) + "\n"
