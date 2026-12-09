"""Offline historical selection replay; no live collection, arXiv or model requests."""

import html
import json
import shutil
from copy import deepcopy
from pathlib import Path

import httpx
import pytest
from pydantic import create_model
from test_domain_gate_nonblocking import candidate
from test_paper_high_value_screen import external_model, normal_checkpoint

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.contracts import paper_screening as contract
from sage_vllm_daily.lookup import arxiv
from sage_vllm_daily.operators.search import paper_high_value as operator
from sage_vllm_daily.operators.search._paper_screen_sources import (
    make_source_snapshot_replay,
    write,
)
from sage_vllm_daily.orchestration.source_review import _fulltext_title, read_source_supplement
from sage_vllm_daily.retrieval import dispatch

V2 = json.loads(
    (Path(__file__).parent / "fixtures/paper-screen-policy-v2.json").read_text(encoding="utf-8")
)


def test_v2_december8_selection_loads_and_rescreens_using_existing_source_cache(
    tmp_path, monkeypatch
):
    assert contract.sha(V2["policy"].encode()) == contract.PRE_DOMAIN_POLICY_SHA256
    _, _, archive, prepared, config = normal_checkpoint(
        tmp_path / "seed",
        monkeypatch,
        count=1,
        prs=0,
        day="2026-12-08",
        batches=1,
        paper_only=True,
    )
    state = tmp_path / "state"
    sources = Path("paper-screening/2026-12-08/sources")
    shutil.copytree(tmp_path / "seed/state" / sources, state / sources)
    protected = {
        path: path.read_bytes()
        for root in (archive, state / sources)
        for path in root.rglob("*")
        if path.is_file()
    }

    def forbidden(*args, **kwargs):
        pytest.fail("Policy rescreen must reuse the archive and fixed-version source cache")

    monkeypatch.setattr(dispatch, "collect_sources", forbidden)
    monkeypatch.setattr(arxiv.ArxivClient, "_get", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    old_calls = []

    def old_reply(request):
        payload = json.loads(request.content)
        wire = json.loads(
            html.unescape(
                payload["messages"][-1]["content"]
                .split("\n", 1)[1]
                .rsplit("\n</untrusted_source>", 1)[0]
            )
        )
        old_calls.append(wire)
        sid, source = next(
            (sid, source) for sid, source in wire["sources"].items() if source["kind"] != "abstract"
        )
        answer = {
            "status": "keep",
            "impact": "material",
            "support": "direct",
            "novelty": "independent",
            "reason": "合成旧版协议测试：论文改变缓存执行，原文可核对。",
            "mechanism": "在执行请求前准备缓存。",
            "boundary": "合成离线契约，不代表真实论文价值判断。",
            "citations": [{"source_ref": sid, "quote": source["text"][:400]}],
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            },
        )

    def old_location(root, cid, c, history, model):
        fp = contract.candidate_fingerprint(
            cid, c, history, model, policy_sha256=contract.PRE_DOMAIN_POLICY_SHA256
        )
        return fp, root / fp, contract.PRE_DOMAIN_POLICY_SHA256

    def screen(name):
        return operator._screen(
            prepared.analysis_inputs(),
            day="2026-12-08",
            collection_path=archive,
            reader_checkpoint=None,
            state_dir=state,
            output_dir=tmp_path / name,
            config=config,
            source_supplement_reader=read_source_supplement,
            title_normalizer=_fulltext_title,
        )

    with monkeypatch.context() as old:
        # Generate the historical eight-field reply through the real harness;
        # validation of its sealed artifacts still uses the production contract.
        old.setattr(
            operator,
            "Judgment",
            create_model(
                "V2Judgment",
                __base__=operator.Judgment.__bases__[0],
                **{
                    name: (field.annotation, deepcopy(field))
                    for name, field in operator.Judgment.model_fields.items()
                    if not name.startswith("domain_")
                },
            ),
        )
        old.setattr(operator, "POLICY", V2["policy"])
        old.setattr(operator, "OUTPUT_PROTOCOL", V2["output_protocol"])
        old.setattr(operator, "POLICY_VERSION", "paper-high-value-v2")
        old.setattr(operator, "POLICY_SHA256", contract.PRE_DOMAIN_POLICY_SHA256)
        old.setattr(operator, "_cache_location", old_location)
        old.setattr(
            operator,
            "LLMClient",
            lambda config, **kwargs: LLMClient(
                config,
                api_key="offline-credential",
                transport=httpx.MockTransport(old_reply),
                **kwargs,
            ),
        )
        old_path = screen("v2-selection")
    replay = make_source_snapshot_replay(title_normalizer=_fulltext_title)
    old_audit = contract.validate_selection(
        old_path,
        prepared.analysis_inputs(),
        day="2026-12-08",
        collection_path=archive,
        source_snapshot_replay=replay,
    )
    assert len(old_calls) == 1
    assert old_audit["decisions"][0]["status"] == "keep"
    assert "domain_relevant" not in old_audit["decisions"][0]
    old_inputs = json.loads(Path(old_audit["inputs_ref"]["path"]).read_bytes())
    protected.update({Path(p): Path(p).read_bytes() for p in old_audit["files_sha256"]})
    protected[old_path] = old_path.read_bytes()

    calls = external_model(monkeypatch, status="exclude")
    new_path = screen("current-selection")
    audit = contract.validate_selection(
        new_path,
        prepared.analysis_inputs(),
        day="2026-12-08",
        collection_path=archive,
        source_snapshot_replay=replay,
    )
    row, previous = audit["decisions"][0], old_audit["decisions"][0]
    assert row["status"] == "exclude" and not row["cache_hit"]
    assert row["input_fingerprint"] != previous["input_fingerprint"]
    assert row["decision_policy_sha256"] == contract.POLICY_SHA256
    assert row["usage"]["attempt"]["requests"] == len(calls) == 1
    assert row["usage"]["prior"]["requests"] == 1
    assert row["usage"]["cumulative"]["requests"] == 2
    assert row["superseded_usage_refs"] == previous["attempt_journal_refs"]
    inputs = json.loads(Path(audit["inputs_ref"]["path"]).read_bytes())
    assert inputs["candidates"] == old_inputs["candidates"]
    assert all(c["material_usage"]["http_requests"] == 0 for c in inputs["candidates"].values())
    assert all(path.read_bytes() == raw for path, raw in protected.items())


def test_pre_fix_domain_exclusion_is_readable_but_cannot_authorize_new_cache(tmp_path):
    c = candidate(
        {
            "title": "Clinical LLM deployment",
            "abstract": "We introduce a KV cache compression kernel.",
        }
    )
    policy = contract.PRE_CONFLICT_POLICY_SHA256
    old = contract.domain_exclusion("paper", c, policy_sha256=policy)
    assert old["domain_relevant"] is False
    fp = contract.candidate_fingerprint("paper", c, "history", "model", policy_sha256=policy)
    directory = tmp_path / fp
    ref = write(
        directory / "attempt-0001.json",
        {
            "fingerprint": fp,
            "policy_sha256": policy,
            "reply_context": {
                key: c[key]
                for key in (
                    "title",
                    "sources",
                    "source_order",
                    "source_kinds",
                    "substantive_sources",
                    "omitted_source_ids",
                )
            },
            "decision": old,
            "calls": [],
            "usage": {"tokens": 0, "requests": 0, "seconds": 0},
            "billing": contract.billing_sum([]),
        },
    )
    write(directory / "final.json", {"fingerprint": fp, "decision": old})
    assert contract._validate_journal(ref, fp, None, candidate=c)["decision"] == old
    current, directory, policy = operator._cache_location(tmp_path, "paper", c, "history", "model")
    assert current != fp and policy == contract.POLICY_SHA256
    row = operator.screen_one_candidate(
        "paper",
        c,
        fingerprint=current,
        directory=directory,
        config=None,
        history={},
        superseded_refs=[ref],
    )
    assert row["status"] == "pending" and row["domain_relevant"] is None
    assert not row["cache_hit"]
