"""Development prototype: separate author claims, reviewer claims and measurements.

Only reads automatic EvidenceItems. No reference article or oracle fact file.
No production Card or review-pass behavior is changed.
"""
import argparse
import json
import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import Literal

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1] / 'auto-research-report'
sys.path.insert(0, str(REPO / 'src'))
from pydantic import Field
from auto_brief import RecordingClient
from auto_brief_v2 import Metric, COMMON, MEASURE
from sage_vllm_daily.agents.harness import AgentHarness, Budget, RoleConfig, Trace
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.schemas import Contract, NonEmptyText


class Fact(Contract):
    text: NonEmptyText
    basis: Literal['author_report', 'reviewer_report', 'inference']
    span_ids: list[NonEmptyText] = Field(min_length=1)


class Author(Contract):
    location: list[Fact]
    problem: list[Fact]
    mechanism: list[Fact]
    scope: list[Fact]
    correctness_checks: list[Fact]


class Finding(Contract):
    observation: NonEmptyText
    category: Literal['implementation_gap', 'test_coverage', 'other']
    documented_conditions: str | None
    span_ids: list[NonEmptyText] = Field(min_length=1)


class Reviews(Contract):
    findings: list[Finding]


class Experiment(Contract):
    label: NonEmptyText
    conditions: NonEmptyText
    protocol: str | None
    metrics: list[Metric] = Field(min_length=1)
    span_ids: list[NonEmptyText] = Field(min_length=1)


class Measurements(Contract):
    experiments: list[Experiment]


AUTHOR = COMMON + '''
只读作者正文，按以下清单逐项摘录。不得概括成“已验证有效”或丢掉数量。
location：用一句话定位执行动作与对象，避免把方法当定位。
problem：来源支持的旧方案资源占用；由性能前后对比推断的资源关系标 inference，不推断并发/精度/速度。
mechanism：新动作（谁操作什么对象）、保留的行为分别写，最多4条；并列改动分开，不写成共同证明的收益。
scope：默认开关、运行方式、格式、配置支持范围，最多3条；作者陈述不代表代码已验证。
correctness_checks：逐组给硬件/并行配置、检查类型和实际数量；单元测试和端到端提示词不能混为一个计数。必须保留原文的提示词数量。不可改写成所有负载精度通过。
每项 text 用简体中文。span_ids 精确引用行，不能引用整份文档。'''

REVIEW = COMMON + '''
每条评论只摘录一个原文明确指出的核心观察。不要推导实验无效、整体不安全或独立收益不能确认等新结论。
observation 保留条件与具体缺少的行为；建议与代码块中的修改不是已实现动作，不把建议收录为现状。
category=test_coverage 仅用于原文直接讨论测试未走到某分支、测试没有调用生产路径等覆盖问题。
documented_conditions 仅摘录该评论明确说“文档要求/限定”的配置，其他为 null。
findings 最多5条。全部为评审报告，未经代码核实；不在这里裁定真假。用简体中文，span_ids 引用支撑观察的原文行。'''

MEASUREMENT = MEASURE + '''
此 schema 不含 tested_revision。不同实验与源码/依赖版本的绑定留给独立核验，不能把提到的任意提交自动绑定。
conditions 只给硬件/并行/格式等本组条件，protocol 保留本组预热和采样办法。span_ids 包含组标题与 protocol 对应的行。
每项指标引用自己的行，实验上下文不得跨小节引用其他硬件组。'''


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--repeat', type=int, required=True)
    args = parser.parse_args()
    dest = ROOT / f'brief-v3-{args.repeat}.json'
    if dest.exists(): raise ValueError('Refusing to overwrite a trial')
    source = json.loads((ROOT / 'improved-source.json').read_text(encoding='utf-8'))
    cfg = replace(ModelConfig.from_env('a100'), max_tokens=3500)
    trace = Trace()
    budget = Budget(card_id='a7-auto-brief', max_tokens=30000, max_tool_calls=0, max_seconds=120)
    record = {'jobs': [], 'brief': {}, 'errors': [], 'version_binding': 'not_attempted; source versions are not verified experiment revisions'}
    for name, schema, prompt, kinds in [
        ('author', Author, AUTHOR, ['pr_body']),
        ('review', Reviews, REVIEW, ['review_comment']),
        ('measure', Measurements, MEASUREMENT, ['pr_body']),
    ]:
        spans = {}; sources = []
        for item in source['evidence']:
            if item['source_type'] not in kinds: continue
            blocks = []
            for line in item['text'].splitlines():
                if not line.strip(): continue
                key = f'{name}:s{len(spans)+1}'
                spans[key] = {'item_id': item['item_id'], 'locator': item['locator'], 'text': line}
                blocks.append({'span_id': key, 'text': line})
            sources.append({'item_id': item['item_id'], 'locator': item['locator'], 'spans': blocks})
        payload = {'evidence': sources}
        job = {'job': name, 'prompt': prompt, 'input': payload, 'schema': schema.model_json_schema(), 'span_sources': spans, 'result': None, 'error': None}
        try:
            with RecordingClient(cfg, trace=trace, roles={'research': RoleConfig(temperature=0.1, max_tokens=3500)}) as client:
                try:
                    result = AgentHarness(client, max_retries=0).run_structured('research', prompt, json.dumps(payload, ensure_ascii=False), schema, budget).model_dump(mode='json')
                    def check_ids(value):
                        if isinstance(value, dict):
                            for k, v in value.items():
                                if k == 'span_ids' and not set(v) <= spans.keys(): raise ValueError('Unknown source ID')
                                check_ids(v)
                        elif isinstance(value, list):
                            for v in value: check_ids(v)
                    check_ids(result)
                    if name == 'measure':
                        for exp in result['experiments']:
                            for metric in exp['metrics']:
                                row = '\n'.join(spans[s]['text'] for s in metric['span_ids'])
                                for k in ('before', 'after', 'value'):
                                    n = metric[k]
                                    if n is not None and not re.search(r'(?<![\d.])' + re.escape(n) + r'(?![\d.])', row): raise ValueError('Metric absent from its own row')
                    job['result'] = result
                    record['brief'].update(result)
                finally: job['raw_responses'] = client.responses
        except Exception as exc:
            job['error'] = type(exc).__name__
            record['errors'].append({'job': name, 'error': type(exc).__name__})
        record['jobs'].append(job)
    record['usage'] = budget.used; record['trace'] = trace.records
    dest.write_text(json.dumps(trace.clean(record), ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'run': dest.name, 'errors': record['errors'], 'usage': budget.used}), flush=True)


if __name__ == '__main__': main()
