from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents


def build_analysis_stage(batches, annotations, config, guard, **dependencies):
    return batches.map(AnalyzeEvents, annotations, config, guard, **dependencies)
