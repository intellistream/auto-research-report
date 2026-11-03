"""Offline replay of captured initial model responses; no network permitted."""
import json
from pathlib import Path
import sys

import httpx

sys.path.insert(0, str(Path('scripts').resolve()))
from evaluate_report_pair import write_json, clean_body
from sage_vllm_daily.agents import Budget, Trace
from sage_vllm_daily.agents.research import ResearchAgent
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.stages import PreparedInput
from sage_vllm_daily.schemas import LoopGuardConfig


def diagnose(root):
    manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
    rows = []
    for case in manifest['cases']:
        directory = root / 'cases' / case['id']
        saved = directory / 'result.json'
        if not saved.exists():
            continue
        original = json.loads(saved.read_text(encoding='utf-8'))
        raw = [json.loads(f.read_text(encoding='utf-8')) for f in sorted((directory / 'model-http').glob('*.json'))]
        initial = [r for r in raw if r['phase'] == 'initial']
        row = {'case_id': case['id'], 'http_statuses': [r['status_code'] for r in initial],
               'accepted': original.get('initial') is not None,
               'response_report_sections': [], 'validation_feedback': []}
        for record in initial:
            request = json.loads(record['request_body'])
            if 'validation failed' in request['messages'][-1]['content']:
                row['validation_feedback'].append(request['messages'][-1]['content'])
            try:
                response = json.loads(record['wire_text'])['choices'][0]['message']['content']
                obj = json.loads(response)
                row['response_report_sections'].append(obj.get('report_section'))
            except (ValueError, KeyError, IndexError, TypeError):
                row['response_report_sections'].append('unparseable')
        if original.get('initial') is None and initial and any(r['status_code'] == 200 for r in initial):
            prepared = PreparedInput.model_validate_json((root / 'inputs' / case['prepared']).read_bytes())
            event = next(e for e in prepared.events if e.event_id == case['id'])
            evidence = [a.item for a in prepared.evidence if a.event_id == case['id']]
            index = 0
            def respond(request):
                nonlocal index
                if index >= len(initial):
                    raise AssertionError('Replay asked for an uncaptured request')
                record = initial[index]
                # Archived requests pass through the credential sanitizer, including
                # conservative patterns such as ordinary source text "Basic Models".
                actual = json.loads(clean_body(request.content.decode('utf-8'), Trace()))
                captured = json.loads(record['request_body'])
                if actual != captured:
                    row['replay_request_differences'] = {k: {'actual': actual.get(k), 'captured': captured.get(k)}
                                                       for k in actual.keys() | captured.keys() if actual.get(k) != captured.get(k)}
                    raise AssertionError('Replay request drift; see saved differing fields')
                index += 1
                return httpx.Response(record['status_code'], content=record['wire_text'].encode('utf-8'), request=request)
            budget = Budget.from_config(case['id'], LoopGuardConfig(**manifest['guard']), timing='active')
            trace = Trace()
            with httpx.Client(transport=httpx.MockTransport(respond)) as client:
                try:
                    ResearchAgent(ModelConfig(**manifest['config']), client=client,
                                  api_key='offline-replay-only', budget=budget, trace=trace).analyze(event,evidence)
                    row['replay_error'] = None
                except Exception as error:
                    row['replay_error'] = {'type': type(error).__name__, 'detail': trace.clean(str(error))[:1800]}
            row['replayed_responses'] = index
        rows.append(row)
    return rows


if __name__ == '__main__':
    base = Path('../research/2026-11-03-section-evaluation')
    result = {name: diagnose(base / name) for name in ['production','budget-diagnostic','recovery','budget-recovery']}
    write_json(base / 'initial-failure-diagnosis.json', result)
    for name, rows in result.items():
        print(name)
        for row in rows:
            if row.get('replay_error'):
                print(row['case_id'], row['replay_error'])
