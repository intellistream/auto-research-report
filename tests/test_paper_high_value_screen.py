"""Real SAGE screening with only external model/HTTP responses replaced offline."""

import html
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from test_paper_publication_projection import sealed_selection

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.paper_screening import sha, source_digest, validate_selection
from sage_vllm_daily.operators.search import paper_high_value as operator
from sage_vllm_daily.orchestration.paper_screening import screen_cards

CONFIG = ModelConfig("https://model.invalid/v1", "synthetic-paper-screen")


def normal_checkpoint(
    tmp_path, monkeypatch, *, count=2, prs=2, day="2026-12-07", batches=1, paper_only=False
):
    """Native archived inputs; every external response is a labeled offline fixture."""
    import test_resolve_paper_screen_once as resolver
    from test_arxiv_adapter import entry, feed
    from test_search_events import timed_handler

    from sage_vllm_daily.contracts.stages import PreparedInput
    from sage_vllm_daily.lookup import arxiv
    from sage_vllm_daily.operators.search.events import SearchEvents
    from sage_vllm_daily.orchestration.source_review import _fulltext_title, read_source_supplement
    from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
    from sage_vllm_daily.retrieval.contracts import (
        ArxivSource,
        Budget,
        GitHubSource,
        RetrievalRequest,
        Window,
    )
    from sage_vllm_daily.retrieval.dispatch import collect_sources
    from sage_vllm_daily.retrieval.github import make_github_adapter
    from sage_vllm_daily.retrieval.storage import save_collection

    def forbidden(*args, **kwargs):
        raise AssertionError("Real network is forbidden")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    staging = tmp_path / "raw"
    now = datetime.combine(
        date.fromisoformat(day) + timedelta(days=1), datetime.min.time(), timezone.utc
    )
    pr_response = timed_handler(prs=tuple(range(1, prs + 1)), comments=False)

    def github(request):
        response = pr_response(request)
        return httpx.Response(
            response.status_code,
            json=json.loads(response.content.decode().replace("2026-10-24", day)),
        )

    atom = feed(
        "".join(entry(f"2612.{i + 1:05}v1", published=day + "T02:00:00Z") for i in range(count)),
        count,
        0,
        size=count,
    )
    request = RetrievalRequest(
        window=Window.for_day(date.fromisoformat(day)),
        sources=[ArxivSource(queries=['all:"KV cache"'])]
        if paper_only
        else [
            GitHubSource(repositories=["vllm-project/vllm"], discovery_scope="merged"),
            ArxivSource(queries=['all:"KV cache"']),
        ],
        budget=Budget(max_requests=2000, max_pages=1000, max_records=1000, max_elapsed_seconds=600),
    )
    with (
        httpx.Client(transport=httpx.MockTransport(github)) as gh,
        httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, content=atom))
        ) as ax,
    ):
        bundle = collect_sources(
            request,
            staging,
            adapters={
                "github": make_github_adapter(client=gh, now=lambda: now, sleep=lambda _: None),
                "arxiv": make_arxiv_adapter(
                    client=ax, now=lambda: now, sleep=lambda _: None, page_size=count
                ),
            },
            now=lambda: now,
        )
    assert bundle.status == "complete"
    archive = save_collection(
        bundle, staging, tmp_path / "days" / day / "collections" / day / "collect-original"
    )
    prepared = PreparedInput.from_batch(
        SearchEvents(bundle, date.fromisoformat(day), 5000, one_event_per_work=True).execute()
    )
    assert len(prepared.subjects) == count + prs
    http_calls = []
    actual_init = arxiv.ArxivClient.__init__

    def network(request):
        http_calls.append(str(request.url))
        identifier = request.url.path.rsplit("/", 1)[-1][:-2]
        return httpx.Response(
            200,
            content=resolver.html_body(identifier, title="KV cache study").replace(
                b"Unusual heading", b"Method"
            ),
        )

    def offline_init(self, **kwargs):
        actual_init(
            self,
            **{key: value for key, value in kwargs.items() if key not in {"client", "pacer"}},
            client=httpx.Client(transport=httpx.MockTransport(network)),
            pacer=arxiv.RequestPacer(clock=lambda: 0.0, sleep=lambda _: None),
        )

    monkeypatch.setattr(arxiv.ArxivClient, "__init__", offline_init)
    pending_start = 35 if count == 42 else 0
    resolver.model(
        monkeypatch,
        lambda wire: "quote"
        if int(wire["paper_id"].split(".")[1].split("@")[0]) - 1 >= pending_start
        else "keep"
        if int(wire["paper_id"].split(".")[1].split("@")[0]) <= 28
        else "exclude",
    )
    original = operator._screen(
        prepared.analysis_inputs(),
        day=day,
        collection_path=archive,
        reader_checkpoint=None,
        state_dir=tmp_path / "state",
        output_dir=tmp_path / "original",
        config=resolver.CONFIG,
        source_supplement_reader=read_source_supplement,
        title_normalizer=_fulltext_title,
    )
    old = json.loads(original.read_bytes())
    calls = resolver.model(monkeypatch)
    current = original
    pending = old["pending_card_ids"]
    for batch in range(batches):
        ids = pending[batch * len(pending) // batches : (batch + 1) * len(pending) // batches]
        current = resolver.resolve(current, tmp_path, output=f"resolved-{batch}", card_ids=ids)
        assert json.loads(current.read_bytes())["status"] == (
            "complete" if batch == batches - 1 else "pending"
        )
    assert len(calls) == len(pending)
    assert len(http_calls) == count
    return original, current, archive, prepared, resolver.CONFIG


@pytest.mark.parametrize(
    "change", ["pr_content", "pr_removed", "order", "checksum", "pending", "reader", "status"]
)
def test_consumed_checkpoint_rejects_changed_inputs_without_screening(
    tmp_path, monkeypatch, change
):
    from sage_vllm_daily.contracts.paper_screening import canonical
    from sage_vllm_daily.orchestration.source_review import _fulltext_title, read_source_supplement

    old, path, archive, prepared, config = normal_checkpoint(tmp_path, monkeypatch)
    checksum = sha(path.read_bytes())
    values = prepared.model_dump()
    if change == "pr_content":
        pr = next(s for s in prepared.subjects if not hasattr(s, "arxiv_id"))
        values["subjects"] = [
            s.model_copy(update={"title": "changed PR"}) if s == pr else s
            for s in prepared.subjects
        ]
    elif change == "pr_removed":
        # A valid batch with one complete PR removed, including its activity and evidence.
        pr = next(s for s in prepared.subjects if not hasattr(s, "arxiv_id"))
        values["subjects"] = [s for s in prepared.subjects if s != pr]
        activity = {a.event_id for a in pr.activity_events}
        values["events"] = [e for e in prepared.events if e.event_id not in activity]
        for key in ("evidence", "evidence_gaps", "omitted"):
            values[key] = [a for a in getattr(prepared, key) if a.event_id != pr.subject_id]
    elif change == "order":
        values["subjects"] = list(reversed(prepared.subjects))
    elif change == "checksum":
        path.write_bytes(path.read_bytes() + b" ")
    elif change == "pending":
        path, checksum = old, sha(old.read_bytes())
    else:
        audit = json.loads(path.read_bytes())
        if change == "reader":
            inputs_path = Path(audit["inputs_ref"]["path"])
            inputs = json.loads(inputs_path.read_bytes())
            inputs["reader_checkpoint_ref"] = {"path": "old-reader", "files_sha256": {}}
            inputs_path.write_bytes(canonical(inputs))
            audit["inputs_ref"]["sha256"] = sha(inputs_path.read_bytes())
        else:
            audit["status"] = "pending"
        path.write_bytes(canonical(audit))
        checksum = sha(path.read_bytes())

    def forbidden(*args, **kwargs):
        raise AssertionError("Checkpoint consumption must not screen or acquire sources")

    monkeypatch.setattr(operator, "_screen", forbidden)
    monkeypatch.setattr(operator, "LLMClient", forbidden)
    from sage_vllm_daily.operators.search import _paper_screen_sources

    monkeypatch.setattr(_paper_screen_sources, "_lookup", forbidden)
    screen = operator.PaperHighValueScreen(
        config,
        day=json.loads(path.read_bytes())["day"],
        collection_path=archive,
        output_dir=tmp_path / "unused",
        paper_selection_checkpoint=path,
        paper_selection_sha256=checksum,
        source_supplement_reader=read_source_supplement,
        title_normalizer=_fulltext_title,
    )
    if change == "pending":
        result = screen.execute(values)
        assert result["_paper_screen_selection"]["path"] == str(path)
        assert all(not hasattr(subject, "arxiv_id") for subject in result["subjects"])
        assert not (tmp_path / "unused").exists()
        return
    with pytest.raises(
        ValueError,
        match="prepared_inputs_changed"
        if change in {"pr_content", "pr_removed", "order"}
        else None,
    ):
        screen.execute(values)
    assert not (tmp_path / "unused").exists()


def external_model(
    monkeypatch, *, status="keep", invalid_quote=False, allowance=None, estimated=False
):
    calls = []

    def network(request):
        payload = json.loads(request.content)
        wire = json.loads(
            html.unescape(
                payload["messages"][-1]["content"]
                .split("\n", 1)[1]
                .rsplit("\n</untrusted_source>", 1)[0]
            )
        )
        calls.append(wire)
        ref, source = next(
            (ref, source) for ref, source in wire["sources"].items() if source["kind"] != "abstract"
        )
        response = {
            "status": status,
            "domain_relevant": True,
            "domain_reason": "合成协议测试：大模型推理缓存机制。",
            "impact": "material" if status == "keep" else "local",
            "support": "direct",
            "novelty": "independent",
            "reason": "论文有独立缓存执行改变，测试条件和局限可从所引原文核对。",
            "mechanism": "调度器在请求执行前准备缓存。",
            "boundary": "只覆盖所述设备和合成请求回放。",
            "citations": [
                {
                    "source_ref": ref,
                    "quote": "Invented source phrase that does not exist."
                    if invalid_quote
                    else source["text"][:400],
                }
            ],
        }
        usage = (
            {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
            if estimated
            else {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}
        )
        if allowance is not None:
            usage["opencode"] = {"billing_source": "go", "allowance": allowance}
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": json.dumps(response)}}
                ],
                "usage": usage,
            },
        )

    def factory(config, **kwargs):
        return LLMClient(
            config, api_key="offline-credential", transport=httpx.MockTransport(network), **kwargs
        )

    monkeypatch.setattr(operator, "LLMClient", factory)
    return calls


def test_recovery_real_sage_uses_original_source_and_reuses_final_with_original_cost(
    tmp_path, monkeypatch
):
    day, paper, cards, archive, reader, _ = sealed_selection(tmp_path, monkeypatch)
    before = cards.read_bytes()
    old_files = {p.name: p.read_bytes() for p in reader.iterdir() if p.is_file()}
    calls = external_model(monkeypatch)
    first = screen_cards(
        cards,
        day=day,
        collection_path=archive,
        reader_checkpoint=reader,
        state_dir=tmp_path / "daily-state",
        output_dir=tmp_path / "screen-first",
        config=CONFIG,
    )
    a = validate_selection(first, cards, day=day, collection_path=archive)
    assert a["selected_card_ids"] == [paper.card_id] and a["status"] == "complete"
    assert a["usage"]["attempt"]["tokens"] == 30 and len(calls) == 1
    second = screen_cards(
        cards,
        day=day,
        collection_path=archive,
        reader_checkpoint=reader,
        state_dir=tmp_path / "daily-state",
        output_dir=tmp_path / "screen-second",
        config=CONFIG,
    )
    b = validate_selection(second, cards, day=day, collection_path=archive)
    assert b["decisions"][0]["cache_hit"] and len(calls) == 1
    assert b["usage"]["attempt"]["tokens"] == 0 and b["usage"]["cumulative"]["tokens"] == 30
    assert b["usage"]["prior"]["tokens"] == 30
    assert cards.read_bytes() == before
    assert {p.name: p.read_bytes() for p in reader.iterdir() if p.is_file()} == old_files


def test_invalid_source_reply_remains_pending_and_all_failed_usage_is_retained(
    tmp_path, monkeypatch
):
    day, _, cards, archive, reader, _ = sealed_selection(tmp_path, monkeypatch)
    calls = external_model(monkeypatch, invalid_quote=True)
    path = screen_cards(
        cards,
        day=day,
        collection_path=archive,
        reader_checkpoint=reader,
        state_dir=tmp_path / "state",
        output_dir=tmp_path / "pending-screen",
        config=CONFIG,
    )
    audit = validate_selection(path, cards, day=day, collection_path=archive)
    assert audit["status"] == "pending" and len(audit["pending_card_ids"]) == 1
    assert audit["excluded_card_ids"] == [] and audit["selected_card_ids"] == []
    assert len(calls) == 2 and audit["usage"]["attempt"]["tokens"] == 60
    assert audit["usage"]["cumulative"]["requests"] == 2


@pytest.mark.parametrize("attack", ["source", "usage", "journal", "duplicate"])
def test_real_selection_rejects_changed_text_zeroed_cost_changed_journal_and_duplicate_cards(
    tmp_path, monkeypatch, attack
):
    day, _, cards, archive, reader, _ = sealed_selection(tmp_path, monkeypatch)
    external_model(monkeypatch)
    path = screen_cards(
        cards,
        day=day,
        collection_path=archive,
        reader_checkpoint=reader,
        state_dir=tmp_path / "state",
        output_dir=tmp_path / "screen",
        config=CONFIG,
    )
    audit = json.loads(path.read_bytes())
    if attack == "duplicate":
        cards.write_bytes(cards.read_bytes() * 2)
    elif attack == "source":
        input_path = Path(audit["inputs_ref"]["path"])
        inputs = json.loads(input_path.read_bytes())
        candidate = next(iter(inputs["candidates"].values()))
        sid = next(iter(candidate["sources"]))
        candidate["sources"][sid] += " forged source"
        candidate["source_sha256"] = source_digest(candidate["sources"], candidate["source_order"])
        input_path.write_text(json.dumps(inputs), encoding="utf8")
        audit["inputs_ref"]["sha256"] = sha(input_path.read_bytes())
        audit["files_sha256"][str(input_path)] = audit["inputs_ref"]["sha256"]
        path.write_text(json.dumps(audit), encoding="utf8")
    elif attack == "usage":
        audit["decisions"][0]["usage"]["cumulative"]["tokens"] = 0
        audit["usage"]["cumulative"]["tokens"] = 0
        path.write_text(json.dumps(audit), encoding="utf8")
    else:
        Path(audit["decisions"][0]["attempt_journal_refs"][0]["path"]).write_text("{}")
    with pytest.raises(ValueError):
        validate_selection(path, cards, day=day, collection_path=archive)


def test_history_or_actual_title_change_invalidates_only_its_cache(tmp_path, monkeypatch):
    day, _, cards, archive, reader, _ = sealed_selection(tmp_path, monkeypatch)
    calls = external_model(monkeypatch)
    for index, history in enumerate(({}, {"prior": "A previous bound paper summary."})):
        screen_cards(
            cards,
            day=day,
            collection_path=archive,
            reader_checkpoint=reader,
            state_dir=tmp_path / "state",
            output_dir=tmp_path / f"screen-{index}",
            config=CONFIG,
            history=history,
        )
    assert len(calls) == 2
    second = json.loads((tmp_path / "screen-1/selection.json").read_bytes())
    assert second["usage"]["prior"]["tokens"] == 30
    assert second["usage"]["cumulative"]["tokens"] == 60


@pytest.mark.parametrize("status", ["keep", "exclude", "pending"])
def test_real_normal_search_screen_analyze_filters_only_papers_and_preserves_initial_evidence(
    tmp_path, monkeypatch, status
):
    import importlib.util

    from sage.foundation import SinkFunction
    from sage.runtime import LocalEnvironment

    from sage_vllm_daily.contracts.stages import PreparedInput
    from sage_vllm_daily.lookup import arxiv
    from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
    from sage_vllm_daily.operators.search._paper_screen_sources import make_source_snapshot_replay
    from sage_vllm_daily.operators.search.events import SearchEvents
    from sage_vllm_daily.orchestration.source_review import _fulltext_title, read_source_supplement
    from sage_vllm_daily.retrieval.storage import save_collection
    from sage_vllm_daily.schemas import Analysis, EvidenceCard, LoopGuardConfig, PaperSubject

    example_path = Path(__file__).resolve().parents[1] / "examples/operators/run_examples.py"
    spec = importlib.util.spec_from_file_location("paper_screen_synthetic_inputs", example_path)
    fixture_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture_module)
    bundle = fixture_module.synthetic_paper_collection()
    day = fixture_module.DAY
    prepared = PreparedInput.from_batch(SearchEvents(bundle, day, 20).execute())
    original_pr = next(s for s in prepared.subjects if not isinstance(s, PaperSubject))
    original_paper = next(s for s in prepared.subjects if isinstance(s, PaperSubject))
    original_evidence = prepared.evidence_index()
    raw_dir = tmp_path / "raw/raw/sha256"
    raw_dir.mkdir(parents=True)
    for body, suffix in ((b"{}", ".json"), (b"<feed/>", ".bin")):
        (raw_dir / (sha(body) + suffix)).write_bytes(body)
    archive = save_collection(bundle, tmp_path / "raw", tmp_path / "archive")
    page = (
        "<html><body><h1>Synthetic advisory KV transfer</h1><p>arXiv:2610.00001v1</p>"
        '<section id="S1"><h2>Method</h2><p>The scheduler starts KV movement before dispatch.</p></section>'
        '<section id="S2"><h2>Evaluation</h2><p>On H100 replay, request latency is 100 ms '
        "versus the 200 ms baseline. Other devices were not evaluated.</p></section></body></html>"
    ).encode()
    actual_init = arxiv.ArxivClient.__init__
    http_calls = []

    def network(request):
        http_calls.append(str(request.url))
        assert str(request.url) == "https://arxiv.org/html/2610.00001v1"
        return httpx.Response(200, content=page)

    def offline_init(self, **kwargs):
        actual_init(
            self,
            **{key: value for key, value in kwargs.items() if key not in {"client", "pacer"}},
            client=httpx.Client(transport=httpx.MockTransport(network)),
            pacer=arxiv.RequestPacer(clock=lambda: 0.0, sleep=lambda _: None),
        )

    monkeypatch.setattr(arxiv.ArxivClient, "__init__", offline_init)
    screen_calls = external_model(monkeypatch, status=status)
    analysis_calls = []

    class ExternalAnalysis:
        def __init__(self, config, *, budget, trace):
            self.config = config

        def analyze(self, event, evidence, **kwargs):
            analysis_calls.append((event, evidence))
            return EvidenceCard(
                event=event,
                evidence_items=evidence,
                analysis_source="llm",
                model=self.config.model,
                analysis=Analysis(
                    relevant=False,
                    relevance_reason="合成外部INITIAL回复，仅验证输入传递。",
                    category="other",
                    problem="",
                    mechanism="",
                    evidence_level="none",
                    performance_summary=None,
                    evidence_quotes=[],
                    limitations=[],
                ),
            )

    outputs = []

    class Output(SinkFunction):
        def execute(self, batch):
            outputs.append(batch)

    env = LocalEnvironment("paper-screen-normal-" + status)
    try:
        env.from_batch(SearchEvents, bundle, day, 20).map(
            operator.PaperHighValueScreen,
            CONFIG,
            day=day,
            collection_path=archive,
            output_dir=tmp_path / "screen",
            state_dir=tmp_path / "state",
            source_supplement_reader=read_source_supplement,
            title_normalizer=_fulltext_title,
        ).map(
            AnalyzeEvents,
            None,
            CONFIG,
            LoopGuardConfig(
                max_tokens_per_card=42000, max_tool_calls_per_card=5, max_seconds_per_card=150
            ),
            agent_factory=ExternalAnalysis,
        ).sink(Output)
        env.submit(autostop=True)
    finally:
        env.close()
    audit_path = tmp_path / "screen/selection.json"
    audit = json.loads(audit_path.read_bytes())
    assert len(screen_calls) == 1 and len(http_calls) == 1
    if status == "pending":
        assert audit["status"] == "pending"
    assert len(outputs) == 1
    ids = {event.event_id for event, _ in analysis_calls}
    assert ids == (
        {original_pr.subject_id, original_paper.subject_id}
        if status == "keep"
        else {original_pr.subject_id}
    )
    for event, evidence in analysis_calls:
        assert evidence == original_evidence[event.event_id]
        if isinstance(event, PaperSubject):
            assert all(item.source_type == "arxiv_abstract" for item in evidence)
        else:
            assert event == original_pr
    replay = make_source_snapshot_replay(
        source_supplement_reader=read_source_supplement, title_normalizer=_fulltext_title
    )
    with pytest.raises(ValueError, match="snapshot_replay_required"):
        validate_selection(audit_path, outputs[0]["cards"], day=day, collection_path=archive)
    validate_selection(
        audit_path,
        outputs[0]["cards"],
        day=day,
        collection_path=archive,
        source_snapshot_replay=replay,
    )
    assert len(http_calls) == 1  # The actual replay parser makes no new HTTP request.
    if status == "keep":
        audit = json.loads(audit_path.read_bytes())
        inputs_path = Path(audit["inputs_ref"]["path"])
        inputs = json.loads(inputs_path.read_bytes())
        candidate = inputs["candidates"][original_paper.subject_id]
        ref = candidate["source_proof_refs"][0]
        snapshot_path = Path(ref["path"])
        snapshot = json.loads(snapshot_path.read_bytes())
        item = snapshot["items"][0]
        old_sid = item["item_id"] + " | " + item["locator"]
        item["text"] += " An invented result absent from the archived original."
        item["item_id"] = "arxiv:" + sha(
            f"{item['source_type']}\0{item['locator']}\0{item['text']}".encode()
        )
        new_sid = item["item_id"] + " | " + item["locator"]
        candidate["sources"][new_sid] = (
            candidate["sources"].pop(old_sid)
            + " An invented result absent from the archived original."
        )
        candidate["source_kinds"][new_sid] = candidate["source_kinds"].pop(old_sid)
        candidate["source_order"] = [
            new_sid if sid == old_sid else sid for sid in candidate["source_order"]
        ]
        candidate["source_sha256"] = source_digest(candidate["sources"], candidate["source_order"])
        snapshot_path.write_text(json.dumps(snapshot), encoding="utf8")
        ref["sha256"] = sha(snapshot_path.read_bytes())
        audit["files_sha256"][str(snapshot_path)] = ref["sha256"]
        inputs_path.write_text(json.dumps(inputs), encoding="utf8")
        audit["inputs_ref"]["sha256"] = sha(inputs_path.read_bytes())
        audit["files_sha256"][str(inputs_path)] = audit["inputs_ref"]["sha256"]
        with pytest.raises(ValueError, match="snapshot_extraction_changed"):
            validate_selection(
                audit,
                outputs[0]["cards"],
                day=day,
                collection_path=archive,
                source_snapshot_replay=replay,
            )
        assert len(http_calls) == 1


@pytest.mark.parametrize(
    "reference_kind", ["inputs", "parent", "manifest", "collection", "reader", "journal", "final"]
)
def test_flat_manifest_must_cover_every_actual_nested_read(tmp_path, monkeypatch, reference_kind):
    day, _, cards, archive, reader, _ = sealed_selection(tmp_path, monkeypatch)
    external_model(monkeypatch)
    path = screen_cards(
        cards,
        day=day,
        collection_path=archive,
        reader_checkpoint=reader,
        output_dir=tmp_path / "screen",
        config=CONFIG,
    )
    audit = json.loads(path.read_bytes())
    inputs = json.loads(Path(audit["inputs_ref"]["path"]).read_bytes())
    targets = {
        "inputs": audit["inputs_ref"]["path"],
        "parent": inputs["parent_cards_ref"]["path"],
        "manifest": str(archive / "manifest.json"),
        "collection": str(archive / "collection.json"),
        "reader": str(reader / "reader-entries.json"),
        "journal": audit["decisions"][0]["attempt_journal_refs"][0]["path"],
        "final": audit["decisions"][0]["final_ref"]["path"],
    }
    del audit["files_sha256"][targets[reference_kind]]
    with pytest.raises(ValueError, match="file_manifest_reference_missing"):
        validate_selection(audit, cards, day=day, collection_path=archive)


@pytest.mark.parametrize(
    "field,value", [("reason", "English only"), ("mechanism", ""), ("boundary", "")]
)
def test_final_judgment_requires_chinese_reason_and_real_mechanism_boundary(
    tmp_path, monkeypatch, field, value
):
    from sage_vllm_daily.contracts.paper_screening import validate_decision

    _, _, _, _, _, selection_path = sealed_selection(tmp_path, monkeypatch)
    audit = json.loads(selection_path.read_bytes())
    inputs = json.loads(Path(audit["inputs_ref"]["path"]).read_bytes())
    row = dict(audit["decisions"][0])
    row[field] = value
    with pytest.raises(ValueError):
        validate_decision(row, inputs["candidates"][row["card_id"]])


@pytest.mark.parametrize("pdf", [False, True])
def test_optional_same_version_supplement_replays_actual_parser_without_initial_or_network(
    tmp_path, pdf
):
    from test_source_review_recovery import card
    from test_source_supplement_formats import archive, pdf_bytes

    from sage_vllm_daily.contracts.paper_screening import _verified_source_snapshot
    from sage_vllm_daily.operators.search._paper_screen_sources import (
        _supplement,
        make_source_snapshot_replay,
    )
    from sage_vllm_daily.orchestration.source_review import _fulltext_title, read_source_supplement

    item = card(1)
    before = item.model_dump_json()
    body = (
        pdf_bytes()
        if pdf
        else b'<html>arXiv:2612.00001v1<h1>Synthetic paper 1</h1><section id="S1"><h2>Results</h2><p>Whole original result 100 ms.</p></section></html>'
    )
    files, spec = archive(tmp_path, item, body, pdf=pdf, fragments=["page=2"] if pdf else ["S1"])
    references = _supplement(
        item.model_dump(mode="json"),
        [{"source_root": str(tmp_path), "source_files": files, "source_spec": spec}],
        tmp_path / "snapshots",
        read_source_supplement,
    )
    replay = make_source_snapshot_replay(
        source_supplement_reader=read_source_supplement, title_normalizer=_fulltext_title
    )
    candidate = item.event.model_dump(mode="json")
    sources, _ = _verified_source_snapshot(
        references[0], candidate, None, source_snapshot_replay=replay
    )
    assert len(sources) == 1 and "100 ms." in next(iter(sources.values()))
    assert item.model_dump_json() == before
    path = Path(references[0]["path"])
    snapshot = json.loads(path.read_bytes())
    source = snapshot["items"][0]
    source["text"] = "Forged whole result 999 ms."
    source["item_id"] = "arxiv:" + sha(
        f"{source['source_type']}\0{source['locator']}\0{source['text']}".encode()
    )
    path.write_text(json.dumps(snapshot), encoding="utf8")
    references[0]["sha256"] = sha(path.read_bytes())
    with pytest.raises(ValueError, match="snapshot_extraction_changed"):
        _verified_source_snapshot(references[0], candidate, None, source_snapshot_replay=replay)


@pytest.mark.parametrize("amount,estimated", [(None, False), (0.001, True)])
def test_actual_harness_billing_and_estimated_usage_survive_cache_and_input_changes(
    tmp_path, monkeypatch, amount, estimated
):
    day, _, cards, archive, reader, _ = sealed_selection(tmp_path, monkeypatch)
    calls = external_model(monkeypatch, allowance=amount, estimated=estimated)
    config = ModelConfig(
        "https://opencode.ai/inference/go/openai/v1", "deepseek-v4.1-flash", provider="opencode-go"
    )
    audits = []
    for index, history in enumerate(({}, {}, {"prior": "A different bound history."})):
        path = screen_cards(
            cards,
            day=day,
            collection_path=archive,
            reader_checkpoint=reader,
            output_dir=tmp_path / f"screen-billing-{index}",
            state_dir=tmp_path / "billing-state",
            config=config,
            history=history,
        )
        audits.append(validate_selection(path, cards, day=day, collection_path=archive))
    assert len(calls) == 2
    first, cached, changed = audits
    assert first["billing"]["attempt"]["usage_estimated_request_count"] == int(estimated)
    assert cached["billing"]["attempt"]["reported_go_allowance_usd"] is None
    assert cached["billing"]["cumulative"] == first["billing"]["cumulative"]
    total = changed["billing"]["cumulative"]
    assert total["reported_go_allowance_usd"] == (2 * amount if amount is not None else None)
    assert total["reported_request_count"] == (2 if amount is not None else 0)
    assert total["missing_request_count"] == (0 if amount is not None else 2)
    assert total["usage_estimated_request_count"] == 2 * int(estimated)
    assert len(changed["decisions"][0]["superseded_usage_refs"]) == 1
    changed["billing"]["cumulative"]["reported_go_allowance_usd"] = 0
    with pytest.raises(ValueError, match="total_billing"):
        validate_selection(changed, cards, day=day, collection_path=archive)


def test_real_cache_reuse_rejects_final_decision_drift_from_original_model_journal(
    tmp_path, monkeypatch
):
    day, _, cards, archive, reader, _ = sealed_selection(tmp_path, monkeypatch)
    calls = external_model(monkeypatch, status="keep")
    first = screen_cards(
        cards,
        day=day,
        collection_path=archive,
        reader_checkpoint=reader,
        output_dir=tmp_path / "screen-original",
        state_dir=tmp_path / "state",
        config=CONFIG,
    )
    original = json.loads(first.read_bytes())
    journal_path = Path(original["decisions"][0]["attempt_journal_refs"][0]["path"])
    journal_raw = journal_path.read_bytes()
    final_path = Path(original["decisions"][0]["final_ref"]["path"])
    final = json.loads(final_path.read_bytes())
    assert final["decision"]["status"] == "keep"
    final["decision"].update(status="exclude", impact="local")
    final_path.write_text(json.dumps(final, ensure_ascii=False), encoding="utf8")
    with pytest.raises(ValueError, match="cache_journal_decision"):
        screen_cards(
            cards,
            day=day,
            collection_path=archive,
            reader_checkpoint=reader,
            output_dir=tmp_path / "screen-drifted",
            state_dir=tmp_path / "state",
            config=CONFIG,
        )
    assert len(calls) == 1
    assert journal_path.read_bytes() == journal_raw
    assert json.loads(journal_raw)["decision"]["status"] == "keep"
    assert not (tmp_path / "screen-drifted/selection.json").exists()


def protocol_client(monkeypatch, fault, *, repeat=False):
    requests, replies = [], []

    def network(request):
        payload = json.loads(request.content)
        requests.append(payload)
        wire = json.loads(
            html.unescape(
                payload["messages"][-1]["content"]
                .split("\n", 1)[1]
                .rsplit("\n</untrusted_source>", 1)[0]
            )
        )
        ref, source = next(
            (ref, source) for ref, source in wire["sources"].items() if source["kind"] != "abstract"
        )
        answer = {
            "status": "keep",
            "domain_relevant": True,
            "domain_reason": "合成协议测试：大模型推理缓存机制。",
            "impact": "material",
            "support": "direct",
            "novelty": "independent",
            "reason": "原文直接说明独立的缓存执行改变及其实验边界。",
            "mechanism": "请求执行前准备缓存，减少搬运等待。",
            "boundary": "仅限原文指定设备和回放。",
            "citations": [{"source_ref": ref, "quote": source["text"][:400]}],
        }
        if repeat or len(requests) == 1:
            if fault == "citations":
                answer["citations"] *= 4
            elif fault == "reason":
                answer["reason"] = "中" * 601
            elif fault == "extra":
                answer["private-extra-key-must-not-be-reflected"] = "private input value"
            elif fault == "literal":
                answer["citations"][0]["quote"] = "An invented phrase absent from the source."
            elif fault == "semantic":
                answer.update(status="pending", impact="unclear", support="partial")
        raw = json.dumps(answer, ensure_ascii=False)
        replies.append(raw)
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": raw}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            },
        )

    monkeypatch.setattr(
        operator,
        "LLMClient",
        lambda config, **kwargs: LLMClient(
            config, api_key="offline-protocol", transport=httpx.MockTransport(network), **kwargs
        ),
    )
    return requests, replies


@pytest.mark.parametrize(
    "fault,expected_type,expected_message",
    [
        ("citations", "too_long", "citations最多3项"),
        ("reason", "string_too_long", "600"),
        ("extra", "extra_forbidden", "只允许已声明的键"),
        ("literal", None, "paper_selection_citation_literal"),
    ],
)
def test_real_sage_protocol_retry_uses_safe_specific_feedback_and_only_fresh_reply(
    tmp_path, monkeypatch, fault, expected_type, expected_message
):
    day, _, cards, archive, reader, _ = sealed_selection(tmp_path, monkeypatch)
    requests, replies = protocol_client(monkeypatch, fault)
    path = screen_cards(
        cards,
        day=day,
        collection_path=archive,
        reader_checkpoint=reader,
        output_dir=tmp_path / "protocol-screen",
        config=CONFIG,
    )
    audit = validate_selection(path, cards, day=day, collection_path=archive)
    assert audit["status"] == "complete" and len(requests) == 2
    assert audit["usage"]["attempt"]["tokens"] == 60
    assert all(request["max_tokens"] == 1536 for request in requests)
    assert all(request["temperature"] == 0 for request in requests)
    first_prompt, retry_prompt = (request["messages"][0]["content"] for request in requests)
    assert "恰好10个键" in first_prompt and "最多3项" in first_prompt
    assert "最多600个字符" in first_prompt and "8至1200" in first_prompt
    assert expected_message in retry_prompt
    assert "private-extra-key-must-not-be-reflected" not in retry_prompt
    assert "private input value" not in retry_prompt
    journal = json.loads(
        Path(audit["decisions"][0]["attempt_journal_refs"][0]["path"]).read_bytes()
    )
    assert [call["reply"] for call in journal["calls"]] == replies
    assert "validation_details" not in journal["calls"][1]
    if expected_type is not None:
        details = journal["calls"][0]["validation_details"]
        assert details[0]["type"] == expected_type
        if fault == "extra":
            assert details[0]["loc"] == ["<extra>"]
        assert journal["calls"][0]["error_code"] == "ValidationError"
    else:
        details = journal["calls"][0]["validation_details"]
        assert details[0]["type"] == "citation_literal_source_mismatch"
        assert details[0]["matched_source_refs"] == []
        assert details[0]["matched_source_count"] == 0
        assert journal["calls"][0]["error_code"] == "paper_selection_citation_literal"


@pytest.mark.parametrize("fault,expected_calls", [("citations", 2), ("semantic", 1)])
def test_protocol_changes_do_not_add_retries_or_convert_pending_into_a_decision(
    tmp_path, monkeypatch, fault, expected_calls
):
    day, _, cards, archive, reader, _ = sealed_selection(tmp_path, monkeypatch)
    requests, _ = protocol_client(monkeypatch, fault, repeat=True)
    path = screen_cards(
        cards,
        day=day,
        collection_path=archive,
        reader_checkpoint=reader,
        output_dir=tmp_path / "still-pending",
        config=CONFIG,
    )
    audit = validate_selection(path, cards, day=day, collection_path=archive)
    assert audit["status"] == "pending" and len(requests) == expected_calls
    assert not audit["selected_card_ids"] and not audit["excluded_card_ids"]
    assert audit["usage"]["attempt"]["requests"] == expected_calls


def test_schema_feedback_is_bounded_and_never_echoes_input_context_or_unknown_keys():
    from pydantic import ValidationError

    payload = {
        "private-extra-key-" + str(index) + "x" * 200: "private input value" for index in range(30)
    }
    with pytest.raises(ValidationError) as caught:
        operator.Judgment.model_validate(payload)
    feedback = operator._validation_feedback(caught.value)
    assert len(feedback) == 8
    serialized = json.dumps(feedback)
    assert "private" not in serialized and "input" not in serialized and "ctx" not in serialized
    assert all(set(detail) == {"loc", "type", "msg"} for detail in feedback)
    assert all(len(detail["loc"]) <= 3 and len(detail["msg"]) < 100 for detail in feedback)
    contextual = ValidationError.from_exception_data(
        "Judgment",
        [
            {
                "type": "value_error",
                "loc": ("reason",),
                "input": "private input value",
                "ctx": {"error": ValueError("private context message")},
            }
        ],
    )
    assert operator._validation_feedback(contextual) == [
        {
            "loc": ["reason"],
            "type": "schema_validation",
            "msg": "回复须符合首次说明的既有字段类型和上限。",
        }
    ]


@pytest.mark.parametrize("previous_error", [None, "paper_selection_insufficient_omitted_material"])
def test_omitted_material_prompt_explains_partial_or_pending_without_policy_change(
    tmp_path, monkeypatch, previous_error
):
    import test_resolve_paper_screen_once as resolver

    path = resolver.original(tmp_path, monkeypatch, omitted=(0,))
    _, inputs = resolver.validate(path)
    cid, candidate = next(iter(inputs["candidates"].items()))
    requests, _ = protocol_client(monkeypatch, "semantic", repeat=True)

    row, calls = operator._judge(
        cid, candidate, CONFIG, [], tmp_path, max_attempts=1, previous_error=previous_error
    )

    assert row["status"] == "pending" and len(calls) == len(requests) == 1
    prompt = requests[0]["messages"][0]["content"]
    assert "即使论文实验有限也请改用support=partial" in prompt
    assert "impact=local" in prompt and "novelty=repeated" in prompt
    assert "status=exclude" in prompt and "status=pending" in prompt
    if previous_error:
        correction = prompt.split("上次结构或来源绑定错误：", 1)[1]
        assert previous_error in correction
        assert "本次omitted_source_count>0，硬性禁止support=insufficient" in correction
        assert "请把support改为partial或改判status=pending" in correction
    expected_policy = "0de7542741888d956a5f508b47fabf0cb2c8295718f33faa1b5040bb317227b6"
    assert operator.POLICY_SHA256 == sha(operator.POLICY.encode()) != expected_policy
