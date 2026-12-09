"""Real December 7/8 scope regressions; model replies are offline protocol doubles."""

import html
import json
from pathlib import Path

import httpx
import pytest
from test_domain_gate_nonblocking import candidate
from test_paper_high_value_screen import CONFIG, normal_checkpoint

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.contracts import paper_screening as contract
from sage_vllm_daily.operators.search import paper_high_value as operator
from sage_vllm_daily.operators.search._paper_screen_sources import make_source_snapshot_replay

FIXTURES = Path(__file__).parent / "fixtures"
SAMPLES = json.loads(
    (FIXTURES / "paper-domain-20261207-08-strict.json").read_text(encoding="utf8")
)["papers"]
V3 = json.loads((FIXTURES / "paper-screen-policy-v3.json").read_text(encoding="utf8"))
POSITIVE = [s for s in SAMPLES if s["domain_relevant"]]
NEGATIVE = [s for s in SAMPLES if not s["domain_relevant"]]


def sample_candidate(sample, *, fulltext=False):
    c = candidate(sample)
    if fulltext:
        excerpt = sample["section_excerpt"]
        c["sources"][excerpt["locator"]] = excerpt["text"]
        c["source_order"].append(excerpt["locator"])
        c["source_kinds"][excerpt["locator"]] = "section"
        c["substantive_sources"] = True
    c["source_sha256"] = contract.source_digest(c["sources"], c["source_order"])
    return c


def offline_judge(monkeypatch, *, relevant):
    requests = []

    def reply(request):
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
            (ref, s)
            for ref, s in wire["sources"].items()
            if not relevant or s["kind"] != "abstract"
        )
        answer = {
            "domain_relevant": relevant,
            "domain_reason": "离线契约测试：目标模型的推理系统。"
            if relevant
            else "离线契约测试：核心贡献不属于LLM/VLM推理系统。",
            "status": "keep" if relevant else "exclude",
            "impact": "material" if relevant else "unclear",
            "support": "direct" if relevant else "partial",
            "novelty": "independent" if relevant else "unclear",
            "reason": "离线回复仅验证筛选契约与来源绑定，不代表真实模型判断。",
            "mechanism": "真实归档节选的协议回放。",
            "boundary": "只验证离线契约，不测量外部模型的判断准确率。",
            "citations": [{"source_ref": ref, "quote": source["text"][:400]}],
        }
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(answer, ensure_ascii=False)},
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            },
        )

    monkeypatch.setattr(
        operator,
        "LLMClient",
        lambda config, **kwargs: LLMClient(
            config, api_key="offline-scope", transport=httpx.MockTransport(reply), **kwargs
        ),
    )
    return requests


@pytest.mark.parametrize("sample", SAMPLES, ids=lambda s: s["arxiv_id"])
def test_real_title_abstract_triage_is_auditable_and_conservative(tmp_path, monkeypatch, sample):
    monkeypatch.setattr(
        operator, "_judge", lambda *a, **k: pytest.fail("Abstract triage must not call the model")
    )
    c = sample_candidate(sample)
    row = operator.screen_one_candidate(
        "arxiv:" + sample["arxiv_id"] + "@v1",
        c,
        fingerprint="a" * 64,
        directory=tmp_path,
        config=None,
        history={},
    )
    if sample["gate0"] == "exclude":
        assert row["status"] == "exclude" and row["domain_relevant"] is False
        assert row["domain_category"] == sample["category"]
        assert row["domain_category"] in row["domain_reason"]
        assert "标题" in row["domain_reason"] and "仅据标题摘要" in row["domain_reason"]
        assert row["citations"][0]["quote"] == sample["abstract"][:1200]
    else:
        assert row["status"] == "pending" and row["domain_relevant"] is not False
        if not sample["domain_relevant"]:
            assert row["domain_relevant"] is None and "豁免硬排除" in row["domain_reason"]
    assert "未" in row["boundary"]
    assert row["usage"]["attempt"]["requests"] == 0
    contract._validate_journal(row["attempt_journal_refs"][0], "a" * 64, None, candidate=c)


SCOPE_TERMS = {
    "other_systems": ["金融/信用卡欺诈"],
    "forecasting": ["气象/台风强度预测"],
    "materials_medicine": ["材料物理/非晶结构"],
    "control_robotics": ["传统控制/机器人操作", "Vision-Language-Action（VLA）"],
    "visual_generation": ["纯视频/图像扩散生成", "稀疏注意力预算或算子加速"],
    "world_model": ["世界模型/3D场景记忆/长程交互蒸馏"],
    "proof_certification": ["密码学/零知识证明", "BF16语言模型证明", "拜占庭推理认证"],
    "agent_application": ["纯智能体应用评测/视觉工具调用裁剪归因/持续学习信念状态", "GPU常驻表"],
    "training_or_evaluation": ["纯训练/微调/对齐/RL算法", "无推理部署或系统加速贡献"],
}


@pytest.mark.parametrize("sample", NEGATIVE, ids=lambda s: s["arxiv_id"])
def test_real_negative_examples_reach_explicit_model_scope_rubric(tmp_path, monkeypatch, sample):
    """Check the actual prompt and strict reply binding, not model semantic accuracy."""
    requests = offline_judge(monkeypatch, relevant=False)
    c = sample_candidate(sample)
    row, calls = operator._judge("arxiv:" + sample["arxiv_id"] + "@v1", c, CONFIG, {}, tmp_path)
    assert len(requests) == len(calls) == 1
    assert row["status"] == "exclude" and row["domain_relevant"] is False
    prompt = requests[0]["messages"][0]["content"]
    assert prompt.startswith(contract.POLICY)
    assert all(term in prompt for term in SCOPE_TERMS[sample["category"]])
    assert "豁免不代表领域通过" in prompt and "边界不明保持pending" in prompt


@pytest.mark.parametrize("sample", POSITIVE, ids=lambda s: s["arxiv_id"])
def test_real_core_system_examples_survive_triage_and_keep_protocol(tmp_path, monkeypatch, sample):
    requests = offline_judge(monkeypatch, relevant=True)
    c = sample_candidate(sample, fulltext=True)
    row = operator.screen_one_candidate(
        "arxiv:" + sample["arxiv_id"] + "@v1",
        c,
        fingerprint="a" * 64,
        directory=tmp_path,
        config=CONFIG,
        history={},
    )
    assert row["status"] == "keep" and row["domain_relevant"] is True
    assert len(requests) == row["usage"]["attempt"]["requests"] == 1
    prompt = requests[0]["messages"][0]["content"]
    for term in (
        "VLM视觉KV量化与循环状态压缩",
        "视觉令牌压缩",
        "LLM线性注意力前向kernel",
        "MoE专家并行",
        "端侧分布式服务",
        "GPU常驻表",
        "会话准入",
    ):
        assert term in prompt
    contract._validate_journal(row["attempt_journal_refs"][0], "a" * 64, None, candidate=c)


@pytest.mark.parametrize(
    "title",
    [
        "Robotic motion control",
        "Clinical evaluation",
        "Credit card fraud detection",
        "Typhoon intensity forecasting",
        "Amorphous materials",
        "Video diffusion attention",
        "World model memory",
        "Zero-knowledge proofs",
        "Agent evaluation",
        "LLM reinforcement learning",
    ],
)
@pytest.mark.parametrize(
    "signal",
    [
        "LLM inference engine",
        "KV cache",
        "speculative decoding",
        "prefill-decode",
        "vLLM",
        "SGLang",
        "VLM quantization kernel",
    ],
)
def test_core_system_signals_protect_every_exclusion_category(title, signal):
    c = candidate({"title": title, "abstract": "We introduce " + signal + " optimizations."})
    assert contract.domain_assessment(c)["domain_relevant"] is not False
    assert contract.domain_exclusion("paper", c) is None


def test_already_available_fulltext_core_signals_also_require_review():
    c = candidate({"title": "Clinical evaluation", "abstract": "An evaluation study."})
    assert contract.domain_exclusion("paper", c) is not None
    c["sources"]["method"] = "We introduce a KV cache kernel for LLM inference."
    c["source_kinds"]["method"] = "section"
    assert contract.domain_assessment(c)["domain_relevant"] is None
    assert contract.domain_exclusion("paper", c) is None


@pytest.mark.parametrize(
    "title,abstract,v3_domain",
    [
        ("Robotic agents: dLLM serving", "We optimize dLLM serving and parallel decoding.", False),
        (
            "World models: dLLM parallel decoding",
            "We implement dLLM parallel decoding and throughput scheduling.",
            None,
        ),
        (
            "Visual token compression for VLMs in robotic agents",
            "We compress visual tokens in VLM inference, reducing token counts and latency without retraining.",
            False,
        ),
        (
            "Robotic agents: dLLMs serving",
            "We optimize dLLMs serving and parallel decoding.",
            False,
        ),
        (
            "World models: dLLMs parallel decoding",
            "We implement dLLMs parallel decoding and throughput scheduling.",
            None,
        ),
    ],
)
def test_audit_core_system_probes_require_model_review(
    tmp_path, monkeypatch, title, abstract, v3_domain
):
    c = candidate({"title": title, "abstract": abstract})
    assert contract.domain_assessment(c)["domain_relevant"] is None
    assert contract.domain_exclusion("paper", c) is None
    assert (
        contract.domain_assessment(c, policy_sha256=contract.V3_POLICY_SHA256)["domain_relevant"]
        is v3_domain
    )
    row = operator.screen_one_candidate(
        "paper", c, fingerprint="a" * 64, directory=tmp_path, config=None, history={}
    )
    assert row["status"] == "pending" and row["domain_relevant"] is None
    assert row["usage"]["attempt"]["requests"] == 0
    contract._validate_journal(row["attempt_journal_refs"][0], "a" * 64, None, candidate=c)

    def review(*args, **kwargs):
        raise RuntimeError("model_gate_reached")

    monkeypatch.setattr(operator, "_judge", review)
    c["substantive_sources"] = True
    with pytest.raises(RuntimeError, match="model_gate_reached"):
        operator.screen_one_candidate(
            "paper",
            c,
            fingerprint="b" * 64,
            directory=tmp_path / "fulltext",
            config=None,
            history={},
        )


@pytest.mark.parametrize("tokens", ["visual tokens", "vision tokens"])
@pytest.mark.parametrize("operation", ["compress", "prune", "merge"])
def test_vlm_token_operations_protect_robotics_background(tokens, operation):
    c = candidate(
        {
            "title": "VLM inference for robotic agents",
            "abstract": f"We {operation} {tokens} during VLM inference.",
        }
    )
    assert contract.domain_assessment(c)["domain_relevant"] is None
    assert contract.domain_exclusion("paper", c) is None


@pytest.mark.parametrize("tokens", ["visual token", "vision token", "visual-token", "vision-token"])
@pytest.mark.parametrize("operation", ["compression", "pruning", "merging"])
def test_vlm_token_mechanism_names_protect_robotics_background(tokens, operation):
    c = candidate(
        {
            "title": f"{tokens} {operation} for VLMs in robotic agents",
            "abstract": "We reduce the VLM input length.",
        }
    )
    assert contract.domain_assessment(c)["domain_relevant"] is None
    assert contract.domain_exclusion("paper", c) is None


@pytest.mark.parametrize(
    "title,abstract,category",
    [
        (
            "Video diffusion generation",
            "Sparse attention and visual token compression accelerate video generation.",
            "visual_generation",
        ),
        (
            "Robotics VLA",
            "We compress visual tokens for a vision-language-action policy.",
            "control_robotics",
        ),
        (
            "Zero-knowledge Byzantine certification",
            "Cryptographic proofs of BF16 inference.",
            "proof_certification",
        ),
        (
            "Video diffusion generation",
            "We optimize diffusion inference with parallel decoding and throughput scheduling.",
            "visual_generation",
        ),
    ],
)
def test_pure_non_target_probes_still_exclude_without_model(
    tmp_path, monkeypatch, title, abstract, category
):
    monkeypatch.setattr(
        operator,
        "_judge",
        lambda *a, **k: pytest.fail("Pure non-target probes must not call the model"),
    )
    c = candidate({"title": title, "abstract": abstract})
    row = operator.screen_one_candidate(
        "paper", c, fingerprint="a" * 64, directory=tmp_path, config=None, history={}
    )
    assert row["status"] == "exclude" and row["domain_relevant"] is False
    assert row["domain_category"] == category
    assert row["usage"]["attempt"]["requests"] == 0
    contract._validate_journal(row["attempt_journal_refs"][0], "a" * 64, None, candidate=c)


@pytest.mark.parametrize("example", V3["assessments"], ids=lambda e: e["candidate"]["title"])
def test_v3_title_abstract_assessments_replay_byte_for_byte(example):
    assert (
        contract.domain_assessment(example["candidate"], policy_sha256=contract.V3_POLICY_SHA256)
        == example["assessment"]
    )


def test_v3_policy_provenance_and_scope_change():
    assert contract.sha(V3["policy"].encode()) == V3["policy_sha256"] == contract.V3_POLICY_SHA256
    assert contract.POLICY_SHA256 != contract.V3_POLICY_SHA256
    braid = next(s for s in SAMPLES if s["arxiv_id"] == "2612.08121")
    c = sample_candidate(braid)
    assert (
        contract.domain_assessment(c, policy_sha256=contract.V3_POLICY_SHA256)["domain_relevant"]
        is True
    )
    assert contract.domain_assessment(c)["domain_relevant"] is False


def test_twenty_five_core_papers_all_survive_real_selection_and_map_projection(
    tmp_path, monkeypatch
):
    import test_arxiv_adapter as adapter

    from sage_vllm_daily.orchestration.source_review import _fulltext_title, read_source_supplement

    original_entry = adapter.entry

    def core_entry(*args, **kwargs):
        return original_entry(*args, **kwargs).replace(
            "<summary>Abstract text</summary>",
            "<summary>LLM inference engine with KV cache prefill and decode scheduling.</summary>",
        )

    monkeypatch.setattr(adapter, "entry", core_entry)
    _, path, archive, prepared, config = normal_checkpoint(
        tmp_path, monkeypatch, count=25, prs=0, day="2026-12-08", paper_only=True
    )
    audit = contract.validate_selection(
        path,
        prepared.analysis_inputs(),
        day="2026-12-08",
        collection_path=archive,
        source_snapshot_replay=make_source_snapshot_replay(title_normalizer=_fulltext_title),
    )
    assert len(audit["eligible_card_ids"]) == len(audit["selected_card_ids"]) == 25
    assert not audit["pending_card_ids"] and not audit["excluded_card_ids"]
    assert len(audit["decisions"]) == 25 and all(r["status"] == "keep" for r in audit["decisions"])
    screen = operator.PaperHighValueScreen(
        config,
        day="2026-12-08",
        collection_path=archive,
        output_dir=tmp_path / "projection",
        paper_selection_checkpoint=path,
        paper_selection_sha256=contract.sha(path.read_bytes()),
        source_supplement_reader=read_source_supplement,
        title_normalizer=_fulltext_title,
    )
    batch = screen.execute(prepared.apply_to())
    assert len(batch["subjects"]) == len(batch["events"]) == 25
    assert "不设篇数或机构配额" in contract.POLICY
