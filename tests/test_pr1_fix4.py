"""Review4 regression tests at the original input and deployment boundaries."""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import test_reader_publication as fixtures
from test_daily_report_deployment import scheduler
from test_pr1_fix1_scheduler import EXPORT_FAILURES, ROOT, damage_export, digest, gate, read, write
from test_pr1_fix1_scheduler import native_run as native_run_fixture
from test_pr1_fix2 import _check_written, _reader_runs, assert_exports_omit
from test_production_daily_report import DAY
from test_reader_projection_nonblocking import seal

from sage_vllm_daily.daily_report.checkpoint_assembly import assemble_from_checkpoint
from sage_vllm_daily.daily_report.reader_delivery import (
    ReaderReviewProtocol,
    _display_numbers_anchored,
    _validate_display_evidence,
    reader_evidence_number_gaps,
    review_passages,
)
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report
from sage_vllm_daily.review.rules import extract_numbers

card, pipeline, native_run = fixtures.card, fixtures.pipeline, native_run_fixture

PLAIN = (
    "接收端在八张卡上复用已有缓存块。",
    "接收端在 8 张卡上复用已有缓存块。",
    "复用缓存块耗时三分钟。",
    "复用缓存块耗时 3 分钟。",
)
GRAPHICS = tuple(text.replace("张卡", "块显卡") for text in PLAIN)
HARDWARE = tuple(
    f"接收端在{n}张 H100 {unit}上复用已有缓存块。" for unit in ("显卡", "卡") for n in ("八", " 8 ")
)
SHORT = (
    "接收端在八张 H100 上复用已有缓存块。",
    "接收端在 8 张 H100 上复用已有缓存块。",
    "复用缓存在八张 H100 上完成。",
    "复用缓存在 8 张 H100 上完成。",
)
RATIOS = (
    "缓存复用吞吐量为基线的三倍。",
    "缓存复用吞吐量为基线的 3 倍。",
    "接收端的吞吐量是基线的三倍。",
    "接收端的吞吐量是基线的 3 倍。",
)
HIGHER = (
    "缓存复用吞吐量上升至基线的三倍。",
    "缓存复用吞吐量上升至基线的 3 倍。",
    "接收端的吞吐量增加到基线的三倍。",
    "接收端的吞吐量增加到基线的 3 倍。",
)
TWICE = tuple(text.replace("三倍", "两倍").replace("3 倍", "2 倍") for text in RATIOS)
THROUGHPUT = "Throughput is two times as high as baseline"
MEMORY = "Memory usage is three times as high as baseline"
DUAL = f"{THROUGHPUT}, while {MEMORY.lower()}."
REVERSED = f"{MEMORY}, while {THROUGHPUT.lower()}."
VENDOR = tuple(text.replace("H100", "英伟达 H100") for text in HARDWARE)
MEMORY_RATIOS = tuple(text.replace("吞吐量", "内存占用") for text in RATIOS)
WITH_MEMORY = "Throughput is twofold with a threefold increase in memory usage."
THROUGHPUT_PAIR = "Throughput: baseline 10 req/s -> 30 req/s."


@pytest.mark.parametrize(
    "source,texts,expected",
    [
        ("", PLAIN, 16),
        ("", GRAPHICS, 16),
        ("On 8 GPUs, reuse takes 3 minutes.", PLAIN, 20),
        ("On 3 GPUs, reuse takes 8 ms.", PLAIN, 16),
        ("On 3 H100 GPUs, reuse takes 8 ms.", HARDWARE, 16),
        ("On 8 H100 GPUs, reuse takes 3 minutes.", PLAIN[:2] + GRAPHICS[:2], 20),
        ("On 8 H100 GPUs, reuse takes 3 minutes.", HARDWARE, 20),
        ("On 8 GPUs, reuse takes 3 minutes.", HARDWARE, 16),
        ("On 3 H100 GPUs and 8 A100 GPUs, reuse takes 5 ms.", HARDWARE, 16),
        ("On 3 H100 GPUs, reuse takes 8 ms.", SHORT, 16),
        ("On 8 H100 GPUs and 3 A100 GPUs, reuse takes 5 ms.", HARDWARE, 20),
        ("On 8 H100 GPUs, reuse takes 3 ms.", SHORT, 20),
        ("On 8 H100s, reuse takes 3 ms.", HARDWARE, 20),
        ("On 8x H100, reuse takes 3 ms.", HARDWARE, 20),
        ("On 8 L40S GPUs.", tuple(t.replace("H100", "L40S") for t in HARDWARE), 20),
        ("On 8 L40S GPUs.", tuple(t.replace("H100", "L40") for t in HARDWARE), 16),
        ("Throughput is 3 times as high as baseline.", RATIOS, 20),
        ("Throughput is three times as high as baseline.", RATIOS, 20),
        ("Throughput is threefold compared to baseline.", RATIOS, 20),
        ("Throughput is three-fold compared to baseline.", RATIOS, 20),
        ("The test ran 3 times.", RATIOS, 16),
        ("Throughput is nearly threefold compared to baseline.", RATIOS, 16),
        ("Throughput is almost three times as high as baseline.", RATIOS, 16),
        ("Throughput increased 2-3x.", RATIOS, 16),
        ("Throughput is three times lower than before.", HIGHER, 16),
        (DUAL, TWICE, 20),
        (REVERSED, TWICE, 20),
        ("Throughput increased three-fold.", HIGHER, 20),
        (DUAL, RATIOS, 16),
        (REVERSED, RATIOS, 16),
        ("Throughput decreased three-fold.", HIGHER, 16),
        ("Throughput did not increase three-fold.", HIGHER, 16),
        (
            "Throughput is 2-3x.",
            tuple(t.replace("三倍", "2–3 倍").replace("3 倍", "2–3倍") for t in RATIOS),
            20,
        ),
        (
            "We saw threefold and tenfold reductions.",
            (
                "两项结果的变化幅度分别为三倍和十倍。",
                "两项结果的变化幅度分别为 3 倍和 10 倍。",
                "两项读数分别为三倍和十倍。",
                "两项读数分别为 3 倍和 10 倍。",
            ),
            20,
        ),
        ("The test ran on 1 H100 GPU for 8 hours, consuming 8 H100-hours.", HARDWARE, 16),
        ("The test ran on 1 H100 GPU for 8 hours, consuming 8 H100 GPU-hours.", HARDWARE, 16),
        ("The test ran on 8 H100 GPUs for 1 hour, consuming 8 H100 GPU-hours.", HARDWARE, 20),
        ("On 3 NVIDIA H100 GPUs and 8 NVIDIA A100 GPUs, reuse takes 5 ms.", VENDOR, 16),
        ("On 3 NVIDIA H100 GPUs, reuse takes 8 ms.", VENDOR, 16),
        ("On 8 NVIDIA H100 GPUs, reuse takes 5 ms.", VENDOR, 20),
        ("Throughput increased 2x with 3x memory usage.", RATIOS, 16),
        (WITH_MEMORY, RATIOS, 16),
        (WITH_MEMORY, TWICE, 20),
        (WITH_MEMORY, MEMORY_RATIOS, 20),
        ("Throughput went down three-fold.", HIGHER, 16),
        ("Throughput was three times as low as baseline.", HIGHER, 16),
        ("吞吐量并不是基线的三倍。", RATIOS, 16),
        ("Throughput increased three-fold without increasing memory usage.", HIGHER, 20),
        ("Throughput increased three-fold without any accuracy loss.", HIGHER, 20),
        ("Throughput increased three-fold, without any accuracy loss.", HIGHER, 20),
        (THROUGHPUT_PAIR + " Memory usage increased 2x.", HIGHER, 20),
        ("Throughput did not increase three-fold. " + THROUGHPUT_PAIR, HIGHER, 16),
        (THROUGHPUT_PAIR, HIGHER, 20),
        ("On an 8-H100 configuration, reuse takes 5 ms.", HARDWARE, 20),
        ("Latency increased three-fold. " + THROUGHPUT_PAIR, HIGHER, 20),
        ("Latency increased three-fold.", HIGHER, 16),
        ("Throughput increased 2x. " + THROUGHPUT_PAIR, HIGHER, 16),
    ],
    ids=[
        "absent",
        "graphics",
        "plain",
        "crossed",
        "model-crossed",
        "model-omitted",
        "model-kept",
        "model-invented",
        "wrong-model-count",
        "short-crossed",
        "right-model-count",
        "short-matched",
        "plural",
        "multiplied",
        "suffix",
        "suffix-dropped",
        "numeric",
        "words",
        "fold",
        "hyphen",
        "repetitions",
        "nearly",
        "almost",
        "range-as-exact",
        "lower",
        "dual-right",
        "reversed-right",
        "increased",
        "dual-wrong",
        "reversed-wrong",
        "decreased",
        "negated",
        "range-kept",
        "neutral",
        "model-hours",
        "gpu-hours",
        "real-devices",
        "vendor-crossed",
        "vendor-time",
        "vendor-correct",
        "with-numeric",
        "with-crossed",
        "with-throughput",
        "with-memory",
        "went-down",
        "as-low",
        "negative-cn",
        "without-memory",
        "without-loss",
        "without-comma",
        "pair-unrelated",
        "pair-negated",
        "pair-alone",
        "hyphenated-count",
        "same-value-unrelated",
        "latency-only",
        "pair-conflict",
    ],
)
def test_review4_quantity_exports(native_run, monkeypatch, source, texts, expected):
    import xml.etree.ElementTree as ET

    monkeypatch.setitem(fixtures.SOURCES, "body", fixtures.SOURCES["body"] + " " + source)
    run = native_run(
        20, field_overrides={16 + i: {"effects_and_limits": text} for i, text in enumerate(texts)}
    )
    assert run.failure is None
    for folder in _reader_runs(run):
        _check_written(folder, run, expected)
        manifest = read(folder / "manifest.json")
        assert manifest["written_cards"] == expected and manifest["expected_cards"] == 20
        assert manifest["publication_ready"] is False
        assert len(read(folder / "report.json")["numbers"]) == expected
        if expected == 16:
            assert manifest["status"] == "internal_partial"
            assert_exports_omit(folder, texts)
            assert set(run.ids[16:]) <= {row["card_id"] for row in manifest["review_checklist"]}
        else:
            assert manifest["delivery_result"]["state"] == "reviewable"
            with ZipFile(folder / "report.docx") as docx:
                word = "".join(ET.fromstring(docx.read("word/document.xml")).itertext())
            for body in (
                word,
                (folder / "report.json").read_text("utf8"),
                (folder / "report.md").read_text("utf8"),
            ):
                assert all(text in body for text in texts)


@pytest.mark.parametrize(
    "unit",
    [
        "H100-hour",
        "H100-hours",
        "H100 GPU-hours",
        "GPU-hours",
        "GPU-hr",
        "NPU-hours",
        "A100-hours",
        "卡时",
        "卡小时",
        "GPU hours",
        "H100 GPU-hrs",
    ],
)
def test_device_hours_are_neither_counts_nor_duration(unit):
    source = f"8 {unit}"
    for extract in (extract_numbers, gate["_quantity_extract_numbers"]):
        assert [(n.value, n.unit) for n in extract(source)] == [(8, "device_hours")]
    for check in (_display_numbers_anchored, gate["_claim_display_numbers_anchored"]):
        assert check("八卡时", source)
        assert not check("八张卡", source)
        assert not check("八小时", source)
        assert not check("八卡时", "8 GPUs")
        assert not check("八张 H100", "3 H100 GPUs, " + source)
        assert check("使用八张卡时", "8 GPUs")


@pytest.mark.parametrize(
    "vendor,model",
    [
        ("英伟达", "H100"),
        ("NVIDIA", "A100"),
        ("Huawei", "910B"),
        ("华为", "910C"),
        ("昇腾", "910B"),
        ("Ascend", "910B"),
        ("华为昇腾", "910C"),
        ("AMD", "MI300X"),
        ("Intel", "H100"),
    ],
)
def test_device_vendor_forms(vendor, model):
    for check in (_display_numbers_anchored, gate["_claim_display_numbers_anchored"]):
        for text in (f"八张{vendor}{model}显卡", f"8 块 {vendor} {model}", f"八颗{vendor} {model}"):
            assert check(text, f"8 {vendor}{model} GPUs")
            assert check(text, f"8 {model} GPUs")
            assert not check(text, f"3 {vendor} {model} GPUs and 8 L40S GPUs")
            assert not check(text, f"3 {vendor}{model} GPUs, 8 ms")
        assert not check(f"八张某厂 {model} 显卡", f"3 {model} GPUs, 8 ms")


def test_ratio_modifiers_only_affect_their_own_claim():
    for check in (_display_numbers_anchored, gate["_claim_display_numbers_anchored"]):
        for comma in ("", ","):
            source = f"Throughput increased 2x{comma} with 3x memory usage."
            assert check(TWICE[0], source)
            assert check(MEMORY_RATIOS[0], source)
            assert not check(RATIOS[0], source)
            for side_effect in (
                "any accuracy loss",
                "increasing memory usage",
                "a 3x memory increase",
            ):
                source = f"Throughput increased three-fold{comma} without {side_effect}."
                assert check(HIGHER[0], source)
                assert not check(MEMORY_RATIOS[0], source)
        for negative in ("并不是", "并非", "不是", "并未达到"):
            assert not check(RATIOS[0], f"吞吐量{negative}基线的三倍。")
            assert check(RATIOS[0], f"吞吐量为基线的三倍，显存{negative}基线的三倍。")
        assert check(HIGHER[0], "Memory usage increased 2x. " + THROUGHPUT_PAIR)
        assert not check(HIGHER[0], "Memory usage increased 2x. Latency: 10 ms -> 30 ms.")
        assert not check(HIGHER[0], "Throughput increased 2x. " + THROUGHPUT_PAIR)
        assert check(HIGHER[0], "Throughput with 8 GPUs increased three-fold.")
        assert check(HIGHER[0], "Throughput with caching increased three-fold.")
        assert not check(HIGHER[0], "Throughput without increasing three-fold. " + THROUGHPUT_PAIR)


def test_device_counts_belong_to_the_named_device():
    for check in (_display_numbers_anchored, gate["_claim_display_numbers_anchored"]):
        for text in ("八张 H100", "8 块 H100", "八颗 H100", "8 H100 GPUs", "8x H100"):
            for source in ("8 H100s", "8x H100", "8 H100", "八块 H100", "8 H100 GPUs"):
                assert check(text, source)
            for source in ("3 H100 and 8 A100", "8 GPUs and multiple H100s", "3 H100s, 8 ms"):
                assert not check(text, source)
        assert check("八张卡", "3 H100 and 8 A100")
        for config in (
            "H100 GPUs: 8\nA100 GPUs: 3",
            "| H100 GPUs | A100 GPUs | Latency (ms) |\n|---|---|---|\n| 8 | 3 | 200 |",
        ):
            assert check("八张 H100", config)
            assert not check("八张 A100", config)
        assert not check("八张 H100", "H100 GPUs: 8 ms")
        assert check("A100", "multiple A100s")
        assert not check("8 张 L40S", "8 L40 GPUs")
        for model, number in (("A100", 100), ("H100", 100), ("910B", 910), ("RTX 4090", 4090)):
            for unit in ("张卡", "字节", "bytes", "层", ""):
                assert not check(f"{number} {unit}", model)


def test_literal_ratio_conflicts_cannot_fall_back_to_an_unrelated_or_derived_ratio():
    for check in (_display_numbers_anchored, gate["_claim_display_numbers_anchored"]):
        for verb in ("increased", "improved", "grew", "rose", "sped up", "boosted"):
            assert check(HIGHER[0], f"Throughput {verb} three-fold.")
        for verb in (
            "decreased",
            "declined",
            "dropped",
            "fell",
            "reduced",
            "slowed",
            "degraded",
            "shrank",
        ):
            assert not check(HIGHER[0], f"Throughput {verb} three-fold.")
        for predicate in (
            "did not increase",
            "does not rise",
            "do not grow",
            "cannot improve",
            "failed to increase",
            "never grew",
            "saw no increase of",
            "without increasing",
        ):
            assert not check(HIGHER[0], f"Throughput {predicate} three-fold.")
        for source in (
            "Throughput did not increase three-fold.",
            "Throughput decreased three-fold.",
            DUAL,
            REVERSED,
            "Throughput increased nearly three-fold.",
        ):
            assert not check(HIGHER[0], source + " Throughput: baseline 10 req/s -> 30 req/s.")
        assert not check(HIGHER[0], "Latency increased three-fold.")
        assert check(HIGHER[0], "Latency increased three-fold. " + THROUGHPUT_PAIR)
        assert check(HIGHER[0], THROUGHPUT_PAIR + " Latency increased three-fold.")
        assert check(HIGHER[0], "Throughput: baseline 10 req/s -> 30 req/s.")
        assert check("吞吐量下降三倍", "Throughput decreased three-fold.")
        assert check("内存上升三倍", DUAL)
        assert check("紧时延目标下只有 0.62 倍", "紧 SLO 下只有 0.62 倍")
        assert not check("紧时延目标下吞吐量为三倍", "Latency increased threefold.")
        assert not check("延迟上升三倍", DUAL)
        assert not check("吞吐量上升三倍", "Twofold and threefold increases.")
        assert not check("吞吐量上升三倍", "Throughput fell three-fold and memory grew three-fold.")
        assert check("吞吐量上升三倍", "Memory fell three-fold and throughput rose three-fold.")
        assert not check("吞吐量上升三倍", "Throughput did not improve 3x. Throughput rose 3x.")
        assert not check("吞吐量为基线的三倍", "吞吐量是两倍，显存是三倍。")
        assert not check("吞吐量上升三倍", "吞吐量未提高三倍。")
        assert check("吞吐量是 2–3 倍", "Throughput is 2-3x.")
        assert not check("吞吐量是 2–3 倍", "Throughput is 1-3x, memory is 2x.")


@pytest.mark.parametrize(
    "model",
    [
        "H100",
        "H200",
        "B200",
        "GB200",
        "A100",
        "A800",
        "H800",
        "L40S",
        "MI300X",
        "MI325X",
        "Ascend 910B",
        "910B",
        "910C",
        "RTX 4090",
        "RTX-4090",
        "NVIDIA H100",
    ],
)
def test_accelerator_identifiers_are_not_amounts(model):
    source = f"On 8 {model} GPUs, reuse takes 3 minutes."
    for extract in (extract_numbers, gate["_quantity_extract_numbers"]):
        assert extract(model) == []
        for text in (f"8 {model} GPUs", f"8 张 {model} 卡", f"8 块 {model} NPU"):
            assert [(n.value, n.unit) for n in extract(text)] == [(8, "device_count")]
    for check in (_display_numbers_anchored, gate["_claim_display_numbers_anchored"]):
        for text in ["八张卡", f"八张 {model} 显卡", f"8 张 {model} 卡", f"8 块 {model} NPU"]:
            assert check(text, source)
            assert not check(text, f"On 3 {model} GPUs, reuse takes 8 ms.")
            assert not check(text, f"{model} throughput increased by 8%.")
        assert not check("八秒", source)
        assert not check(f"八张 {model} 显卡", "On 8 GPUs.")
        assert check("八张卡", f"8×{model}")
        assert not check("8%", source)
        assert not check("8 倍", f"8×{model}")
        for number in (100, 910, 300, 4090):
            assert not check(f"{number} 张卡", source)
            assert not check(f"{number} 层", source)
    for validate in (_validate_display_evidence, gate["_claim_validate_display_evidence"]):
        plain = "On 8 GPUs."
        refs = [dict(source_id="body", start=0, end=len(plain), quote=plain)]
        with pytest.raises((ValueError, ReaderReviewProtocol), match="fact_conflict"):
            validate(f"八张 {model} 显卡", refs, {"body": plain})


@pytest.mark.parametrize("word", "two three four five six seven eight nine ten".split())
def test_exact_multiplier_grammar(word):
    count = "two three four five six seven eight nine ten".split().index(word) + 2
    for check in (_display_numbers_anchored, gate["_claim_display_numbers_anchored"]):
        for suffix in (
            "fold",
            "-fold",
            " times as high as baseline",
            " times faster than before",
            " times higher than before",
            " times larger than before",
            " times more than before",
        ):
            assert check(f"{count} 倍", word + suffix)
            assert not check(f"{count} 倍", "nearly " + word + suffix)
            assert not check(f"{count} 倍", "not exactly " + word + suffix)
            assert not check(f"{count} 倍", "minus " + word + suffix)
            assert not check(f"{count} 倍", "between one and " + word + suffix)


def test_exact_ratios_do_not_borrow_counts_bounds_or_opposite_directions():
    for check in (_display_numbers_anchored, gate["_claim_display_numbers_anchored"]):
        for source in (
            "3 times",
            "three times",
            "nearly threefold",
            "almost three times as high as baseline",
            "2-3x",
            "2x to 3x",
            "two-fold to three-fold",
            "two to three times higher than baseline",
            "-three-fold",
            "not three times faster than before",
            "three times lower than before",
        ):
            assert not check("吞吐提升三倍", source)
        assert check("负三倍", "minus three-fold")
        assert check("2–3 倍", "2-3x")
        assert not check("吞吐降低三倍", "three times higher than before")


@pytest.mark.parametrize(
    "text,seconds", [("三分二十秒", 200), ("三分半钟", 210), ("3 分 20 秒", 200)]
)
def test_compound_duration_uses_both_parts(text, seconds):
    for check in (_display_numbers_anchored, gate["_claim_display_numbers_anchored"]):
        assert check(text, f"{seconds} seconds")
        assert not check(text, "20 seconds")


def test_citation_repair_matches_device_identity_separately_from_counts():
    sources = {
        "body": "Cache reuse is enabled.",
        "count": "Tests used 100 GPUs.",
        "other": "Tests used A100 GPUs.",
        "device": "Tests used H100 GPUs.",
    }
    _, catalog = review_passages(sources)
    for fact, expected in (("在 H100 上复用缓存。", "p4"), ("在 100 张卡上复用缓存。", "p2")):
        plan = {
            "result": {"scope": "component", "fact": fact, "citations": ["p1"]},
            "boundary": None,
        }
        (gap,) = reader_evidence_number_gaps(plan, sources, catalog=catalog)
        assert gap["candidate_number_matches"] == {expected: ["100"]}
        assert plan["result"]["citations"] == ["p1"]


def test_device_tables_and_unrelated_readings_retain_their_units():
    for check in (_display_numbers_anchored, gate["_claim_display_numbers_anchored"]):
        assert check("八张 RTX-4090 显卡", "8 RTX 4090 GPUs")
        assert not check("八张 RTX-4090 显卡", "8 RTX 3090 GPUs")
        for table in (
            "| GPUs | Latency (ms) |\n|---|---|\n| 8 | 200 |",
            "| Dataset | GPUs | Latency (ms) |\n|---|---|---|\n| cache | 8 | 200 |",
        ):
            for text in ("八张卡", "0.2 秒", "200 毫秒"):
                assert check(text, table)
            assert not check("8 毫秒", table)
            assert not check("200 张卡", table)
        for text, source in (
            ("8 层", "8 layers"),
            ("8 步", "8 steps"),
            ("第 8 层", "layer 8"),
            ("1.5 秒", "+FETCH_TIMEOUT_MS = 1500"),
            ("八张卡", "TP=8\nvllm serve model --tensor-parallel-size=8"),
        ):
            assert check(text, source)


@pytest.mark.parametrize("receipt", [False, True])
@pytest.mark.parametrize("scenario", [None, *EXPORT_FAILURES])
def test_frozen_partial_does_not_schedule_another_generation(
    tmp_path, monkeypatch, receipt, scenario
):
    # Real b85df967 offline run. Only the local input path in diagnostics and the
    # two corresponding diagnostic digests were redacted when packing this archive.
    archive = ROOT / "tests/fixtures/daily-report/b85df967-internal-partial.zip"
    day = DAY.isoformat()
    root = tmp_path / "days" / day
    with ZipFile(archive) as data:
        data.extractall(root)
    output = root / "generate"
    folder = output / day / "live-case/daily-report"
    old_scope = folder / "legacy-paper-failure-scope.json"
    assert (
        digest(old_scope.read_bytes())
        == "2cb4ac8666288acb9caa672979fd2cab47673defcfacc246150bb6b1b96eb372"
    )
    assert "date_basis" not in read(old_scope)
    assert read(folder / "manifest.json")["written_cards"] == 16
    before = {file.name: digest(file.read_bytes()) for file in folder.iterdir()}
    with pytest.raises(ValueError, match="legacy_paper_failure_scope_binding"):
        assemble_from_checkpoint(folder, tmp_path / "replay", day=DAY)
    with pytest.raises(scheduler.GateError):
        scheduler.check_program_output(output, day, root, require_arxiv=True)
    with pytest.raises(scheduler.GateError, match="Legacy paper failure scope differs"):
        scheduler.check_program_output(output, day, root, require_arxiv=True, allow_internal=True)
    if scenario:
        damage_export(folder, scenario)

    font = tmp_path / "font.ttf"
    font.write_bytes(b"offline")
    controller = scheduler.Scheduler(
        scheduler.Config(
            tmp_path,
            ROOT,
            font,
            tmp_path / "env",
            (sys.executable, "entrypoint.py"),
            start_date=DAY,
            arxiv_inference=True,
        )
    )
    now = datetime(2026, 10, 25, 8, tzinfo=timezone.utc)
    attempt = root / "attempts/attempt-0001"
    attempt.mkdir(parents=True)
    record = dict(
        status="running",
        job_id="frozen-run",
        command=["python", "run", "--arxiv-inference"],
        output_root=str(output),
        attempt_dir=str(attempt),
        started_at=scheduler.stamp(now - timedelta(hours=2)),
        attempts=[{}],
        automatic_attempts=1,
        source_qa="pending",
        resume={},
    )
    if receipt:
        write(
            attempt / "result.json",
            dict(job_id=record["job_id"], day=day, returncode=0, finished_at=scheduler.stamp(now)),
        )
    monkeypatch.setattr(scheduler, "process_alive", lambda *args: False)
    monkeypatch.setattr(scheduler, "private_environment", lambda path: {})
    calls = []
    monkeypatch.setattr(
        scheduler.subprocess,
        "Popen",
        lambda *args, **kwargs: calls.append(args) or SimpleNamespace(pid=0, wait=lambda: 0),
    )
    controller.reconcile(record, day, now)
    if scenario:
        assert record["status"] == "failed" and record["retry_after"]
        assert "candidate" not in record
    else:
        assert record["status"] == "review_blocked" and "retry_after" not in record
        assert (
            record["source_qa"] == "pending"
            and "Legacy paper failure scope differs" in record["last_error"]
        )
        assert Path(record["candidate"]["report_dir"]) == folder
        assert "candidate_coverage_proof" not in record["candidate"]
    if receipt:
        assert record["last_exit_code"] == record["attempts"][-1]["returncode"] == 0
    else:
        assert record["last_exit_code"] is None and "returncode" not in record["attempts"][-1]
        assert record["attempts"][-1]["exit_receipt"] == "missing"
        assert "exit receipt is missing" in record["last_error"]
    controller.save(
        dict(schema_version=1, generator_commit=scheduler.FROZEN_COMMIT, days={day: record})
    )
    result = controller.run_once(now=now + timedelta(seconds=901))
    if scenario:
        assert result["status"] == "failed" and len(calls) == 1
        return
    assert result["status"] == "not_due"
    assert not calls and controller.load()["days"][day] == record
    assert record["automatic_attempts"] == 1 and len(record["attempts"]) == 1
    assert before == {file.name: digest(file.read_bytes()) for file in folder.iterdir()}


@pytest.mark.parametrize(
    "case",
    [
        "historical",
        "native",
        "utc",
        "other_paper",
        "wrong_version",
        "wrong_paper",
        "wrong_time",
        "v2_first",
        "v2_last",
        "v2_wrong_metadata",
    ],
)
def test_submission_event_identity_in_all_three_entry_points(native_run, tmp_path, case):
    run = native_run(20, mixed=True, legacy_failure=True)
    assert run.failure is None
    original = read(run.source.with_name("events.jsonl"))
    same = dict(original, event_id="arxiv:2610.00002:first_submission:2026-10-24T00:00:00+08:00")
    other = dict(
        original,
        event_id="arxiv:2610.00001@v1",
        arxiv_id="2610.00001",
        url="https://arxiv.org/abs/2610.00001v1",
        title="Synthetic KV serving study",
    )
    v2 = dict(
        original,
        event_id="arxiv:2610.00002@v2",
        version="v2",
        url="https://arxiv.org/abs/2610.00002v2",
    )
    rows = {
        "historical": [original],
        "native": [same],
        "utc": [dict(same, event_id="arxiv:2610.00002:first_submission:2026-10-23T16:00:00Z")],
        "other_paper": [other, original],
        "wrong_version": [dict(original, event_id=v2["event_id"])],
        "wrong_paper": [dict(original, event_id=other["event_id"])],
        "wrong_time": [
            dict(same, event_id="arxiv:2610.00002:first_submission:2026-10-24T00:00:01+08:00")
        ],
        "v2_first": [v2, original],
        "v2_last": [original, v2],
        "v2_wrong_metadata": [original, dict(other, event_id=v2["event_id"])],
    }[case]
    for folder in (run.source.parent, run.folder):
        (folder / "events.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf8"
        )
    seal(run.folder, read(run.folder / "manifest.json"))

    def generate():
        return run_daily_report(
            run.source,
            tmp_path / "generated",
            run.writer(),
            day=DAY,
            source_collection_path=run.archive,
            direct_reader_writing=True,
        )

    def assemble():
        return assemble_from_checkpoint(run.folder, tmp_path / "assembled", day=DAY)

    def verify(folder):
        return gate["validate_coverage_files"](folder, run.root, run.archive, allow_internal=True)

    if case in {"historical", "native", "utc", "other_paper"}:
        for output in (run.folder, generate(), assemble()):
            assert verify(output)["paper_counts"]["pending"] == 1
            manifest = read(output / "manifest.json")
            assert manifest["status"] == "internal_partial"
            assert manifest["written_cards"] == manifest["expected_cards"] == 20
            assert manifest["screen_coverage"]["total"] == 2
    else:
        reason = (
            "legacy_paper_failure_event_missing_or_duplicate"
            if case.startswith("v2_")
            else "legacy_paper_failure_date_or_identity"
        )
        with pytest.raises(DailyReportFailed, match="input") as error:
            generate()
        assert str(error.value.__context__) == reason
        assert not (tmp_path / "generated/report.json").exists()
        with pytest.raises(ValueError, match=reason):
            assemble()
        with pytest.raises(ValueError, match="Legacy paper failure attribution"):
            verify(run.folder)
