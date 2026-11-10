"""The screen-only entry point: it must stop before collection, and report what it spent."""

import json

from sage_vllm_daily.operators.search.planning import screening_cost


def _checkpoint(directory, name, cost, failed=False):
    directory.mkdir(parents=True, exist_ok=True)
    payload = {"input": [], "verdicts": [], "cost": cost}
    suffix = ".failed.json" if failed else ".json"
    (directory / f"screen-{name}{suffix}").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def test_cost_is_read_from_the_checkpoints_the_screen_wrote(tmp_path):
    _checkpoint(tmp_path, "a", {"calls": 1, "prompt_tokens": 900, "completion_tokens": 120})
    _checkpoint(tmp_path, "b", {"calls": 1, "prompt_tokens": 100, "completion_tokens": 30})
    _checkpoint(
        tmp_path,
        "c",
        {"calls": 1, "prompt_tokens": 400, "completion_tokens": 60},
        failed=True,
    )

    cost = screening_cost(tmp_path)

    # The failed call billed 400 prompt tokens and is still in the total. An earlier version
    # skipped failed checkpoints entirely, which under-reported a real run by more than half
    # while making the failure look free.
    assert cost == {
        "calls": 3,
        "prompt_tokens": 1400,
        "completion_tokens": 210,
        "estimated": False,
        "failed_calls": 1,
    }


def test_screen_only_reaches_the_pipeline_and_prints_the_plan_summary(
    tmp_path, monkeypatch, capsys
):
    from sage_vllm_daily import cli

    plan = tmp_path / "plan"
    _checkpoint(plan, "one", {"calls": 2, "prompt_tokens": 10, "completion_tokens": 4})
    (plan / "selection-plan.json").write_text(
        json.dumps(
            {
                "inventory": [{"record_id": "a"}, {"record_id": "b"}, {"record_id": "c"}],
                "selected_records": ["a", "b"],
                "verdicts": [
                    {"record_id": "a", "verdict": "relevant"},
                    {"record_id": "b", "verdict": "uncertain"},
                    {"record_id": "c", "verdict": "irrelevant"},
                ],
                "screening": {"review": {"considered": 1, "requests": 2, "cache_hits": 0}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    captured = {}

    def fake_pipeline(*args, **kwargs):
        captured.update(kwargs)
        return plan

    monkeypatch.setattr(cli, "run_pipeline", fake_pipeline)
    monkeypatch.setattr(
        "sys.argv",
        [
            "sage-daily",
            "run",
            "--collect",
            "--screen-only",
            "--date",
            "2026-11-03",
            "--output",
            str(tmp_path / "out"),
            "--collection-root",
            str(tmp_path / "collections"),
            "--repository",
            "vllm-project/vllm",
        ],
    )

    assert cli.main() == 0
    assert captured["stop_after_screening"] is True

    summary = json.loads(capsys.readouterr().out)
    assert summary["candidates"] == 3
    assert summary["excluded"] == 1
    assert summary["review"]["requests"] == 2
    assert summary["cost"]["calls"] == 2
