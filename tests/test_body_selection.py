from sage_vllm_daily.daily_report.body_selection import make_row, select_body, validate_plan


def test_body_selection_retries_unquoted_result_and_keeps_other_decisions():
    rows = [
        make_row(
            card_id,
            "vllm-project/vllm",
            number,
            "Skip a redundant startup calculation",
            [
                {
                    "kind": "pr_body",
                    "source_id": "body",
                    "truncated": False,
                    "text": "Under the opt-out flag the memory estimate is skipped. Startup was 28.0 ms.",
                }
            ],
            {},
        )
        for number, card_id in enumerate(("bad-number", "valid"), 1)
    ]
    evidence_batches = []

    def ask(phase, payload):
        if phase == "body-evidence":
            evidence_batches.append([r["id"] for r in payload])
            return {
                "decisions": [
                    {
                        "id": row["id"],
                        "action": "consider",
                        "reason": "启动少做一次计算。",
                        "claim": "关闭估算时启动耗时为 20.0 ms。"
                        if row["id"] == "bad-number"
                        else "关闭估算时跳过计算，启动耗时为 28 ms。",
                        "evidence": [row["evidence"][0]["id"]],
                    }
                    for row in payload
                ]
            }
        assert payload["decide_ids"] == ["valid"]
        assert "28.0 ms" in payload["cited_evidence"]["valid"][0]["text"]
        return {"decisions": [{"id": "valid", "action": "include", "reason": "证据支持。"}]}

    plan = select_body(rows, ask)
    assert evidence_batches == [["bad-number", "valid"], ["bad-number"]]
    decisions = validate_plan(plan, rows)
    assert decisions["bad-number"].action == "supplement"
    assert decisions["valid"].action == "include"


def test_body_selection_requires_an_admitted_merge_target():
    rows = [
        make_row(
            card_id,
            "vllm-project/vllm",
            number,
            "Cache a recurring lookup",
            [
                {
                    "kind": "pr_body",
                    "source_id": "body",
                    "truncated": False,
                    "text": "Cache the lookup once during setup to avoid recurring scheduling overhead.",
                }
            ],
            {},
        )
        for number, card_id in enumerate(("main", "port"), 1)
    ]

    def ask(phase, payload):
        if phase == "body-evidence":
            return {
                "decisions": [
                    {
                        "id": r["id"],
                        "action": "consider",
                        "reason": "少做重复查找。",
                        "claim": "调度前缓存查询，后续每轮复用。",
                        "evidence": [r["evidence"][0]["id"]],
                    }
                    for r in payload
                ]
            }
        return {
            "decisions": [
                {"id": "main", "action": "ledger", "reason": "今日无需单写。"},
                {"id": "port", "action": "merge", "reason": "同一贡献。", "target": "main"},
            ]
        }

    decisions = validate_plan(select_body(rows, ask), rows)
    assert decisions["main"].action == "ledger"
    assert decisions["port"].action == "supplement"
    assert not decisions["port"].target
