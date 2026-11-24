"""Frozen, finite sample reports: no card loop versus the production card nodes.

prepare/render are offline. Only run contacts the configured model, serially.
The archive adapter supplies PreparedInput; this is not SearchEvents discovery,
real SearchAgent retrieval, a full-day coverage claim, or write-entry integration.
"""

import argparse
import base64
import hashlib
import html
import json
import re
import sys
from dataclasses import asdict, replace
from datetime import date, datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
DAYS = ("2026-10-28", "2026-11-01")
REPOSITORIES = ("vllm", "vllm-ascend")
SCOPE = (
    "确定性抽样日报：每日期、每仓库按 PR 编号排序取前两条，不代表全日覆盖。"
    "仅比较冻结首轮后的默认 card 环路；固定正文证据，不评估真实 Search。"
    "PreparedInput 来自本地历史归档适配，不宣称执行 SearchEvents 发现。"
    "opt-in write-entry/editorial claim loop 未集成；全部稿件仍需人工核验。"
)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def object_digest(value):
    return digest(json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def moment(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Source time must include a timezone")
    return parsed


def local_path(root, relative):
    path = (root / relative).resolve()
    if Path(relative).is_absolute() or not path.is_relative_to(root.resolve()):
        raise ValueError("Artifact path escapes its directory")
    return path


def implementation_fingerprints():
    paths = [ROOT / "pyproject.toml", Path(__file__).resolve()]
    paths += sorted(p for p in (ROOT / "src").rglob("*") if p.suffix in {".py", ".md"})
    return {p.relative_to(ROOT).as_posix(): digest(p.read_bytes()) for p in paths}


def indexed(rows):
    result = {}
    for row in rows:
        key = (row["repo"], row["number"])
        if key in result:
            raise ValueError("Duplicate source PR identity")
        result[key] = row
    return result


def adapt_case(day, selected, candidate, history, observed_at):
    """Accept only exact archived bodies and a dated event inside this day."""
    from sage_vllm_daily.collectors.snapshot import daily_window
    from sage_vllm_daily.contracts.stages import EvidenceAttachment
    from sage_vllm_daily.schemas import EvidenceItem, RawEvent

    start, end = daily_window(date.fromisoformat(day))
    repository = "vllm-project/" + selected["repo"]
    number = selected["number"]
    url = f"https://github.com/{repository}/pull/{number}"
    for row in (selected, candidate, history):
        if (row["repo"], row["number"], row["url"]) != (selected["repo"], number, url):
            raise ValueError("Source identity mismatch")
        if row["title"] != selected["title"]:
            raise ValueError("Archived titles disagree")
    edited = moment(selected["body_asof"])
    if edited >= end:
        raise ValueError("Selected body is newer than the report cutoff")
    origin = selected["body_origin"]
    if origin == "current-before-cutoff":
        body = history["body"]
        if moment(history.get("lastEditedAt") or history["createdAt"]) != edited:
            raise ValueError("Body timestamp does not match the history archive")
    elif origin == "historical-edit":
        edits = history["userContentEdits"]
        if edits["pageInfo"]["hasNextPage"]:
            raise ValueError("Historical edit archive is incomplete")
        eligible = [node for node in edits["nodes"] if moment(node["editedAt"]) < end]
        if not eligible:
            raise ValueError("No historical body before the cutoff")
        latest = max(eligible, key=lambda node: moment(node["editedAt"]))
        if moment(latest["editedAt"]) != edited:
            raise ValueError("Selected historical body is not the latest archived edit")
        body = latest["diff"]
    else:
        raise ValueError("Unsupported archived body origin")
    if not body.strip() or body != selected["body"]:
        raise ValueError("Selected body is not verbatim archived source text")

    events = []
    # One event per PR, with an explicit, stable precedence; no guessed edit event.
    for label, kind, value in (
        ("merged", "merged", history.get("mergedAt")),
        ("closed", "closed", history.get("closedAt")),
        ("created", "opened", history.get("createdAt")),
        ("updated", "updated", candidate.get("updated_at")),
    ):
        if label in candidate["events"] and value and start <= moment(value) < end:
            events.append((kind, moment(value)))
    if not events:
        raise ValueError("No dated candidate event inside the report day")
    kind, occurred_at = events[0]
    state = {"OPEN": "open", "MERGED": "merged", "CLOSED": "closed"}[history["state"]]
    case_id = f"{day}-{selected['repo']}-{number}"
    event = RawEvent(
        event_id=case_id,
        repository=repository,
        pr_number=number,
        title=selected["title"],
        url=url,
        event_type=kind,
        occurred_at=occurred_at,
        observed_at=observed_at,
        status=state,
        body=body,
        provenance="github",
    )
    body_sha = digest(body.encode("utf-8"))
    material_id = f"archive:{case_id}:body:{body_sha[:12]}"
    attachment = EvidenceAttachment(
        event_id=case_id,
        record_id=f"{repository}:{number}",
        material_id=material_id,
        response_id=None,
        sha256=body_sha,
        item=EvidenceItem(
            item_id=material_id,
            source_type="pr_body",
            locator=url + "#body",
            text=body,
            retrieved_at=observed_at,
            retrieved_round=0,
        ),
    )
    return (
        event,
        attachment,
        {
            "id": case_id,
            "day": day,
            "repository": repository,
            "pr_number": number,
            "body_origin": origin,
            "body_asof": selected["body_asof"],
            "body_sha256": body_sha,
            "event_sha256": object_digest(event.model_dump(mode="json")),
        },
    )


def prepare(research_root, output):
    from sage_vllm_daily.contracts.stages import PreparedInput
    from sage_vllm_daily.schemas import Snapshot

    if output.exists():
        raise ValueError("Preparation output already exists")
    observed_at = datetime.now(timezone.utc)
    artifacts, cases = {}, []
    for day in DAYS:
        names = (
            f"selected-asof-{day.replace('-', '')}.json",
            "candidates.json",
            "history-raw.json",
        )
        data = []
        for name in names:
            raw = (research_root / day / name).read_bytes()
            artifacts[f"sources/{day}/{name}"] = raw
            data.append(indexed(json.loads(raw)))
        selected, candidates, histories = data
        events, evidence = [], []
        for repository in REPOSITORIES:
            chosen = sorted(key for key in selected if key[0] == repository)[:2]
            if len(chosen) != 2:
                raise ValueError("Each day requires two selected PRs per repository")
            for key in chosen:
                event, attachment, case = adapt_case(
                    day, selected[key], candidates[key], histories[key], observed_at
                )
                events.append(event)
                evidence.append(attachment)
                case["prepared"] = f"prepared/{day}.json"
                cases.append(case)
        prepared = PreparedInput(
            snapshot=Snapshot(collection_complete=True, collection_notes=[SCOPE], events=events),
            events=events,
            evidence=evidence,
            body_semantics="single_material",
        )
        artifacts[f"prepared/{day}.json"] = (prepared.model_dump_json(indent=2) + "\n").encode()
    implementation = implementation_fingerprints()
    for relative, expected in implementation.items():
        raw = (ROOT / relative).read_bytes()
        if digest(raw) != expected:
            raise ValueError("Implementation changed during preparation")
        artifacts["implementation/" + relative] = raw
    manifest = {
        "schema_version": "report-pair-1",
        "scope": SCOPE,
        "selection": "fixed dates; ascending PR number; first two per repository; no output filtering",
        "observed_at": observed_at.isoformat(),
        "observation_time_basis": "local reread of archived sources, not an original HTTP capture time",
        "source_state_basis": "state recorded in history-raw; no current GitHub refresh",
        "source_files_are": "pre-existing parsed archives, not newly captured HTTP responses",
        "cases": cases,
        "files": {name: digest(raw) for name, raw in artifacts.items()},
        "implementation_sha256": implementation,
    }
    output.mkdir(parents=True, exist_ok=False)
    for relative, raw in artifacts.items():
        target = local_path(output, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    write_json(output / "manifest.json", manifest)
    return manifest


def verify_prepared(path, *, verify_code=True):
    manifest = read_json(path / "manifest.json")
    if manifest["schema_version"] != "report-pair-1":
        raise ValueError("Unknown preparation schema")
    if verify_code and manifest["implementation_sha256"] != implementation_fingerprints():
        raise ValueError("Implementation changed after prepare; freeze it before preparing again")
    for relative, expected in manifest["files"].items():
        if digest(local_path(path, relative).read_bytes()) != expected:
            raise ValueError("Prepared source or handoff changed")
    return manifest


def clean_body(value, trace):
    """Sanitize nested/escaped model data, without persisting auth headers."""
    value = trace.clean(value)
    if isinstance(value, dict):
        return {clean_body(k, trace): clean_body(v, trace) for k, v in value.items()}
    if isinstance(value, list):
        return [clean_body(v, trace) for v in value]
    if isinstance(value, str):
        decoded = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), value)
        if trace.contains_secret(decoded):
            return "[redacted]"
        try:
            nested = json.loads(value)
        except ValueError:
            return value
        cleaned = clean_body(nested, trace)
        if cleaned != nested:
            return json.dumps(cleaned, ensure_ascii=False)
    return value


class HTTPArchive:
    """Write each response before the runtime can reject its protocol or budget."""

    def __init__(self, directory, trace):
        self.directory, self.trace = directory, trace
        self.phase = "initial"
        self.count = 0

    def __call__(self, response):
        self.count += 1
        record = {"phase": self.phase, "status_code": response.status_code}
        try:
            wire = response.read()
            text = response.text
            cleaned = clean_body(text, self.trace)
            saved = cleaned.encode("utf-8") if cleaned != text else wire
            record.update(
                response_sha256=digest(wire),
                wire_text=cleaned,
                wire_base64=base64.b64encode(saved).decode("ascii"),
                saved_body_sha256=digest(saved),
                redacted=cleaned != text,
                request_body=clean_body(response.request.content.decode("utf-8"), self.trace),
            )
        except Exception as error:
            record["read_error"] = type(error).__name__
            raise
        finally:
            write_json(self.directory / f"{self.count:04d}.json", record)


def drive_card_loop(batch, config, guard, http, api_key):
    """Serial execution of the same nodes/back edge used by the default graph."""
    from sage_vllm_daily.agents import LLMClient
    from sage_vllm_daily.agents.research import ResearchAgent
    from sage_vllm_daily.operators.analysis.explode import ExplodeCards
    from sage_vllm_daily.operators.report.collect import CollectCards
    from sage_vllm_daily.operators.review.research import ResearchAgentNode
    from sage_vllm_daily.operators.review.review import ReviewAgentNode
    from sage_vllm_daily.operators.review.routing import MergeRework
    from sage_vllm_daily.operators.review.search import SearchAgentNode
    from sage_vllm_daily.review.fakes import FixtureSearcher
    from sage_vllm_daily.review.llm_reviewer import LLMReviewer
    from sage_vllm_daily.review.loop import CompositeReviewer
    from sage_vllm_daily.runtime.card import _BudgetReviewer, is_terminal

    card = batch["cards"][0]
    budget, trace = batch["budgets"][card.card_id], batch["trace"]
    searcher = FixtureSearcher(never_find=True, budget=budget)
    researcher = ResearchAgent(config, client=http, api_key=api_key, budget=budget, trace=trace)
    with LLMClient(config, client=http, api_key=api_key, trace=trace) as client:
        reviewer = CompositeReviewer(_BudgetReviewer(LLMReviewer(client), budget))
        nodes = (
            MergeRework(guard),
            ReviewAgentNode(guard, agent=reviewer, section_agent=researcher.section_classifier()),
            SearchAgentNode(guard, agent=searcher),
            ResearchAgentNode(guard, agent=researcher),
        )
        message = ExplodeCards("pair-" + card.card_id, guard).execute(batch)[0]
        while not is_terminal(message):
            for node in nodes:
                if is_terminal(message):
                    break
                message = node.execute(message)
        result = CollectCards().execute(message)
    return result["cards"][0], result["review_log"], searcher.calls


def run_case(
    prepared,
    case,
    output,
    config,
    guard,
    api_key,
    *,
    phase="initial",
    frozen_initial=None,
    transport=None,
):
    from sage_vllm_daily.agents import Budget, Trace
    from sage_vllm_daily.agents.research import ResearchAgent
    from sage_vllm_daily.contracts.stages import AnalyzedBatch
    from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents, InitialAnalysisFailed
    from sage_vllm_daily.runtime.card import GraphTrace
    from sage_vllm_daily.schemas import EvidenceCard

    output.mkdir(parents=True, exist_ok=False)
    event = next(event for event in prepared.events if event.event_id == case["id"])
    one = prepared.model_copy(
        update={
            "events": [event],
            "evidence": [a for a in prepared.evidence if a.event_id == event.event_id],
            "evidence_gaps": [a for a in prepared.evidence_gaps if a.event_id == event.event_id],
            "omitted": [a for a in prepared.omitted if a.event_id == event.event_id],
        },
        deep=True,
    )
    batch = one.apply_to({})
    archive = HTTPArchive(output / "raw-http", Trace(secrets=(api_key,)))
    archive.phase = phase
    record = {
        "case": case,
        "phase": phase,
        "initial_card": None,
        "no_loop": None,
        "current_loop": None,
        "error": None,
        "review_log": [],
        "initial_usage": None,
        "search_calls": 0,
        "budget_restarted_after_initial": phase == "loop",
    }
    try:
        with httpx.Client(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            event_hooks={"response": [archive]},
        ) as http:

            def factory(configuration, *, budget, trace):
                archive.trace = trace
                trace.add_secret(api_key)
                return ResearchAgent(
                    configuration, client=http, api_key=api_key, budget=budget, trace=trace
                )

            if phase == "initial":
                AnalyzeEvents(None, config, guard, agent_factory=factory).execute(batch)
                initial = batch["cards"][0].model_dump(mode="json")
                record["initial_usage"] = dict(batch["budgets"][event.event_id].used)
                write_json(output / "initial-card.json", archive.trace.clean(initial))
                write_json(
                    output / "analyzed.json",
                    archive.trace.clean(AnalyzedBatch.from_batch(batch).model_dump(mode="json")),
                )
            else:
                initial = frozen_initial["initial_card"]
                record["initial_usage"] = frozen_initial["usage"]
                if initial is None:
                    # A first-stage failure remains a failure in both arms, never a reroll.
                    record["error"] = frozen_initial["error"]
                else:
                    card = EvidenceCard.model_validate(initial)
                    if object_digest(initial) != frozen_initial["initial_card_sha256"]:
                        raise ValueError("Frozen initial card hash mismatch")
                    if card.event != event or card.evidence_items != [a.item for a in one.evidence]:
                        raise ValueError("Frozen initial card changed its event or evidence")
                    batch["cards"] = [card]
                    batch["trace"] = GraphTrace(secrets=(api_key,))
                    batch["budgets"] = {
                        event.event_id: Budget.from_config(event.event_id, guard, timing="active")
                    }
                    archive.trace = batch["trace"]
                    record["loop_input_sha256"] = object_digest(card.model_dump(mode="json"))
            record["initial_card"] = initial
            record["no_loop"] = json.loads(json.dumps(initial))
            if initial is not None:
                record["initial_card_sha256"] = object_digest(initial)
                if phase == "loop":
                    final, log, searches = drive_card_loop(batch, config, guard, http, api_key)
                    record.update(
                        current_loop=final.model_dump(mode="json"),
                        review_log=log,
                        search_calls=searches,
                    )
    except InitialAnalysisFailed as error:
        record["error"] = {"stage": "initial", "type": type(error).__name__}
        write_json(
            output / "analysis-failure.json",
            archive.trace.clean(error.checkpoint.model_dump(mode="json")),
        )
    except Exception as error:
        record["error"] = {"stage": archive.phase, "type": type(error).__name__}
    finally:
        trace = batch.get("trace", archive.trace)
        budget = batch.get("budgets", {}).get(event.event_id)
        record["usage"] = budget.used if budget else None
        if phase == "loop":
            record["combined_usage"] = {
                key: (record["initial_usage"] or {}).get(key, 0)
                + (record["usage"] or {}).get(key, 0)
                for key in ("tokens", "tool_calls", "seconds")
            }
        record["http_responses"] = archive.count
        record["trace"] = trace.records
        record = clean_body(record, trace)
        write_json(output / "result.json", record)
        trace.write_jsonl(output / "trace.jsonl")
    return record


def verify_run_artifacts(path, manifest):
    for relative, expected in manifest.get("artifacts_sha256", {}).items():
        if digest(local_path(path, relative).read_bytes()) != expected:
            raise ValueError("Run artifact changed")


def run(input_path, output, config, guard, api_key, *, phase="initial", transport=None):
    from sage_vllm_daily.contracts.stages import PreparedInput

    if phase not in {"initial", "loop"}:
        raise ValueError("Unknown experiment phase")
    initial_run = None
    prepared_path = input_path
    if phase == "loop":
        initial_run = read_json(input_path / "manifest.json")
        if initial_run.get("phase") != "initial" or initial_run["status"] not in {
            "completed",
            "completed_with_failures",
        }:
            raise ValueError("Loop requires a completed, frozen initial stage")
        if initial_run["completed"] != [case["id"] for case in initial_run["cases"]]:
            raise ValueError("Initial stage must account for every selected case")
        if initial_run["config"] != asdict(config):
            raise ValueError("Use the same model and transport configuration in both stages")
        verify_run_artifacts(input_path, initial_run)
        prepared_path = input_path / "inputs"
        if (
            digest((prepared_path / "manifest.json").read_bytes())
            != initial_run["prepared_manifest_sha256"]
        ):
            raise ValueError("Initial stage input manifest changed")
    manifest = verify_prepared(prepared_path)
    if output.exists():
        raise ValueError("Run output already exists; attempts are never overwritten or resumed")
    output.mkdir(parents=True, exist_ok=False)
    for relative in ["manifest.json", *manifest["files"]]:
        target = local_path(output / "inputs", relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(local_path(prepared_path, relative).read_bytes())
    if initial_run is not None:
        for relative in ["manifest.json", *initial_run["artifacts_sha256"]]:
            target = local_path(output / "initial-snapshot", relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(local_path(input_path, relative).read_bytes())
    record = {
        "scope": SCOPE,
        "phase": phase,
        "status": "running",
        "prepared_manifest_sha256": digest((prepared_path / "manifest.json").read_bytes()),
        "implementation_sha256": manifest["implementation_sha256"],
        "config": asdict(config),
        "guard": guard.model_dump(mode="json"),
        "case_count": len(manifest["cases"]),
        "experimental_retries": 0,
        "agent_protocol_retries": "unchanged production defaults (bounded by the shared card budget)",
        "execution": "serial; initial completes all cases before loop can start; one AnalyzeEvents invocation per PR",
        "budget_semantics": "separate active budget per stage; loop restarts its budget; not production resume; initial and loop usage retained separately",
        "initial_manifest_sha256": digest((input_path / "manifest.json").read_bytes())
        if initial_run
        else None,
        "search": "FixtureSearcher never_find; no retrieval/network search; no call when no search issue",
        "report": "shared full-analysis evaluation template; no report-level model revision",
        "cases": manifest["cases"],
        "completed": [],
        "failures": [],
    }
    write_json(output / "manifest.json", record)
    for case in manifest["cases"]:
        prepared = PreparedInput.model_validate_json(
            local_path(output / "inputs", case["prepared"]).read_bytes()
        )
        result = run_case(
            prepared,
            case,
            output / "cases" / case["id"],
            config,
            guard,
            api_key,
            phase=phase,
            frozen_initial=read_json(output / "initial-snapshot/cases" / case["id"] / "result.json")
            if initial_run
            else None,
            transport=transport,
        )
        record["completed"].append(case["id"])
        if result["error"]:
            record["failures"].append({"case_id": case["id"], **result["error"]})
        write_json(output / "manifest.json", record)
        print(
            json.dumps({"case": case["id"], "error": result["error"]}, ensure_ascii=False),
            flush=True,
        )
    record["status"] = "completed_with_failures" if record["failures"] else "completed"
    record["implementation_unchanged"] = (
        record["implementation_sha256"] == implementation_fingerprints()
    )
    if not record["implementation_unchanged"]:
        record["status"] = "invalid_implementation_changed"
    record["artifacts_sha256"] = {
        p.relative_to(output).as_posix(): digest(p.read_bytes())
        for base in (output / "cases", output / "initial-snapshot")
        for p in sorted(base.rglob("*"))
        if p.is_file()
    }
    write_json(output / "manifest.json", record)
    return record


LABELS = {
    "relevant": "性能相关",
    "relevance_reason": "相关性理由",
    "category": "分类",
    "problem": "问题",
    "mechanism": "机制",
    "evidence_level": "证据等级",
    "performance_summary": "性能证据",
    "limitations": "限制",
    "evidence_quotes": "原文引句",
}


def quoted(value):
    text = "未提供" if value is None else str(value)
    return "\n".join("> " + html.escape(line, quote=False) for line in text.splitlines() or [""])


def render(run_path, output):
    """Expose every selected card and field, including failures and unpassed prose."""
    from sage_vllm_daily.contracts.stages import PreparedInput

    manifest = read_json(run_path / "manifest.json")
    inputs = verify_prepared(run_path / "inputs", verify_code=False)
    if (
        digest((run_path / "inputs/manifest.json").read_bytes())
        != manifest["prepared_manifest_sha256"]
    ):
        raise ValueError("Run input manifest changed")
    verify_run_artifacts(run_path, manifest)
    if output.exists():
        raise ValueError("Report output already exists")
    output.mkdir(parents=True, exist_ok=False)
    rows = []
    for case in inputs["cases"]:
        path = run_path / "cases" / case["id"] / "result.json"
        result = read_json(path) if path.exists() else {"error": {"stage": "run", "type": "NotRun"}}
        prepared = PreparedInput.model_validate_json(
            local_path(run_path / "inputs", case["prepared"]).read_bytes()
        )
        event = next(e for e in prepared.events if e.event_id == case["id"])
        row = {"case": case, "event": event.model_dump(mode="json"), "result": result}
        rows.append(row)
        source = output / "sources" / (case["id"] + ".md")
        source.parent.mkdir(exist_ok=True)
        source.write_text(
            f"# {event.title}\n\n来源：{event.url}\n\n正文 SHA-256：{case['body_sha256']}\n\n"
            f"归档版本：{case['body_asof']}（{case['body_origin']}）\n\n"
            + quoted(event.body)
            + "\n",
            encoding="utf-8",
        )
    for day in DAYS:
        daily = [row for row in rows if row["case"]["day"] == day]
        for arm in ("no_loop", "current_loop"):
            title = "无环路" if arm == "no_loop" else "当前 card 环路"
            lines = [
                f"# {day} 样本性能日报 · {title}",
                "",
                SCOPE,
                "",
                "本稿统一展示完整分析；未放行内容仍是待核实草稿，不因展示而获得自动批准。",
                "",
                f"预定 {len(daily)} 条；全部保留，包括执行失败、判定不相关和未放行条目。",
                "",
                f"执行阶段：{manifest['phase']}。环路阶段预算重新开始，初稿成本单列；本实验不是生产断点续跑。",
                "",
            ]
            for repository, heading in (("vllm-ascend", "Ascend 进展"), ("vllm", "上游 vLLM 进展")):
                lines += [f"## {heading}", ""]
                for row in daily:
                    if row["case"]["repository"] != "vllm-project/" + repository:
                        continue
                    event, result = row["event"], row["result"]
                    card = result.get(arm)
                    lines += [
                        f"### #{event['pr_number']} {html.escape(event['title'])}",
                        "",
                        f"[原始 PR]({event['url']}) · [冻结原文](../sources/{row['case']['id']}.md)",
                        "",
                        f"- 事件：{event['event_type']}，{event['occurred_at']}",
                        f"- 执行状态：{'已产生分析' if card else '未产生有效分析'}",
                    ]
                    if result.get("error"):
                        lines += [
                            f"- 本次错误：{result['error']['stage']} / {result['error']['type']}"
                        ]
                    if not card:
                        if manifest["phase"] == "initial" and arm == "current_loop":
                            lines += ["", "初稿阶段已冻结，此阶段尚未执行环路。", ""]
                        else:
                            lines += ["", "此条保留在分母中；没有重新抽样或替换结果。", ""]
                        continue
                    lines += [
                        f"- 审核状态：{card['review_status']}；终态：{card['final_status']}；轮数：{card['round']}",
                        "",
                    ]
                    for name, value in card["analysis"].items():
                        lines += [f"**{LABELS.get(name, name)}**", ""]
                        if isinstance(value, list):
                            lines += [quoted(item) + "\n" for item in value] or [quoted("无")]
                        else:
                            lines += [quoted(value)]
                        lines += [""]
            lines += [
                "## 论文",
                "",
                "本实验未纳入论文材料。",
                "",
                "## 核验与证据",
                "",
                "原始卡片、环路审查记录、HTTP 响应与错误保留在运行目录。"
                "两臂采用同一模板，未把未放行条目改为已批准，也未隐藏其分析。",
                "",
            ]
            folder = output / day
            folder.mkdir(exist_ok=True)
            (folder / (arm + ".md")).write_text("\n".join(lines), encoding="utf-8")
            write_json(
                folder / (arm + ".json"),
                {
                    "scope": SCOPE,
                    "day": day,
                    "arm": arm,
                    "entries": [
                        {
                            "case": r["case"],
                            "card": r["result"].get(arm),
                            "error": r["result"].get("error"),
                        }
                        for r in daily
                    ],
                },
            )
    write_json(
        output / "manifest.json",
        {
            "scope": SCOPE,
            "run_manifest_sha256": digest((run_path / "manifest.json").read_bytes()),
            "run_status": manifest["status"],
            "case_count": len(rows),
            "days": list(DAYS),
        },
    )
    return rows


def main(argv=None):
    from sage_vllm_daily.config import BACKENDS

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare", help="Offline: freeze deterministic archive inputs")
    prep.add_argument("--research-root", type=Path, default=ROOT.parent / "research")
    prep.add_argument("--output", type=Path, required=True)
    execute = commands.add_parser("run", help="ONLINE: one serial bounded attempt per selected PR")
    execute.add_argument("--input", type=Path, required=True)
    execute.add_argument("--output", type=Path, required=True)
    execute.add_argument(
        "--phase",
        choices=["initial", "loop"],
        default="initial",
        help="initial consumes prepare output; loop consumes a completed initial run",
    )
    execute.add_argument("--backend", choices=tuple(BACKENDS), default=None)
    execute.add_argument("--max-rounds", type=int, default=2)
    execute.add_argument("--max-tokens", type=int, default=32000)
    execute.add_argument("--max-seconds", type=int, default=120)
    execute.add_argument("--max-tool-calls", type=int, default=4)
    execute.add_argument(
        "--max-response-tokens",
        type=int,
        help="Optional explicit override; default ModelConfig is unchanged",
    )
    export = commands.add_parser("render", help="Offline: export both complete sample reports")
    export.add_argument("--input", type=Path, required=True)
    export.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            prepare(args.research_root, args.output)
        elif args.command == "render":
            render(args.input, args.output)
        else:
            from sage_vllm_daily.config import ModelConfig, personal_api_key
            from sage_vllm_daily.schemas import LoopGuardConfig

            if args.max_response_tokens is not None and args.max_response_tokens <= 0:
                raise ValueError("Response token limit must be positive")
            config = ModelConfig.from_env(args.backend)
            if args.max_response_tokens is not None:
                config = replace(config, max_tokens=args.max_response_tokens)
            guard = LoopGuardConfig(
                max_rounds=args.max_rounds,
                max_tokens_per_card=args.max_tokens,
                max_tool_calls_per_card=args.max_tool_calls,
                max_seconds_per_card=args.max_seconds,
            )
            result = run(
                args.input, args.output, config, guard, personal_api_key(config), phase=args.phase
            )
            return 0 if result["status"] == "completed" else 2
    except Exception as error:
        print(
            f"Report-pair {args.command} failed ({type(error).__name__}); inspect local artifacts.",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
