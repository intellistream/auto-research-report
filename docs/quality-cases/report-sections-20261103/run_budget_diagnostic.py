import sys
from pathlib import Path
sys.path.insert(0,str(Path("scripts").resolve()))
from evaluate_report_sections import run
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.schemas import LoopGuardConfig
run(Path("../research/2026-11-03-section-evaluation/budget-diagnostic-input"),
    Path("../research/2026-11-03-section-evaluation/budget-diagnostic"),
    ModelConfig.from_env("a6000"),
    LoopGuardConfig(max_rounds=8,max_tokens_per_card=100000,max_tool_calls_per_card=16,max_seconds_per_card=240),1)
