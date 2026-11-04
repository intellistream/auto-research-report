"""Verify runs, combine only infrastructure-only recoveries, publish review artifacts."""
import gzip
import hashlib
import json
from pathlib import Path
import shutil
import sys

sys.path.insert(0, str(Path('scripts').resolve()))
from evaluate_report_sections import summarize, measure
from evaluate_report_pair import write_json

BASE = Path('../research/2026-11-03-section-evaluation')
DEST = Path('docs/quality-cases/report-sections-20261103')


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def main():
    labels = read(BASE / 'prepared/evaluator_labels.json')
    runs = {}
    for name in ['production', 'recovery', 'budget-diagnostic', 'budget-recovery']:
        runs[name] = summarize(BASE / name, labels)
        write_json(BASE / name / 'assessment.json', runs[name])
    original = {r['case_id']: r for r in runs['production']['rows']}
    recovered = {r['case_id']: r for r in runs['recovery']['rows']}
    provenance = []
    for case_id, replacement in recovered.items():
        folder = BASE / 'production/cases' / case_id
        before = read(folder / 'result.json')
        responses = [read(f) for f in (folder / 'model-http').glob('*.json')]
        assert before['initial'] is None and responses and all(r['status_code'] == 429 for r in responses)
        assert case_id in original
        original[case_id] = replacement
        provenance.append({'case_id': case_id, 'original': 'production', 'effective': 'recovery',
                           'rule': 'No accepted initial, exclusively HTTP429 responses; no HTTP200 output rerolled'})
    rows = list(original.values())
    effective = {'scope': 'Operational first-usable-attempt view; original failures remain archived, not a new independent run.',
                 'overall': measure(rows),
                 'by_day': {d: measure([r for r in rows if r['day'] == d]) for d in sorted({r['day'] for r in rows})},
                 'attempt_selection': provenance, 'rows': rows}
    # Inspect complete final state and raw statuses, independently of the scorer counts.
    details = []
    for row in rows:
        name = 'recovery' if row['case_id'] in recovered else 'production'
        folder = BASE / name / 'cases' / row['case_id']
        result = read(folder / 'result.json')
        detail = {'case_id': row['case_id'], 'attempt': name,
                  'http_statuses': [read(f)['status_code'] for f in sorted((folder / 'model-http').glob('*.json'))],
                  'initial_reason': ((result.get('initial') or {}).get('report_section') or {}).get('reason'),
                  'terminal_guard': result.get('review_log', [{}])[-1].get('guard') if result.get('review_log') else None,
                  'terminal_reason': (result.get('review_log', [{}])[-1].get('verdict') or {}).get('escalate_reason') if result.get('review_log') else None,
                  'executed_nodes': [s['node'] for s in result.get('steps', [])],
                  'report_content_present_initial': bool((result.get('initial') or {}).get('report_content')),
                  'report_content_present_final': bool((result.get('final') or {}).get('report_content'))}
        details.append(detail)
    effective['execution_details'] = details
    write_json(BASE / 'effective-assessment.json', effective)
    wide_rows = {r['case_id']: r for r in runs['budget-diagnostic']['rows']}
    wide_provenance = []
    for row in runs['budget-recovery']['rows']:
        case_id = row['case_id']
        folder = BASE / 'budget-diagnostic/cases' / case_id
        before = read(folder / 'result.json')
        responses = [read(f) for f in (folder / 'model-http').glob('*.json')]
        assert before['initial'] is None and responses and all(r['status_code'] == 429 for r in responses)
        assert case_id in wide_rows
        wide_rows[case_id] = row
        wide_provenance.append({'case_id': case_id, 'original': 'budget-diagnostic', 'effective': 'budget-recovery'})
    wide = {'scope': 'Seven-case wide-budget diagnostic; separate fresh initial draws, not causal budget estimate.',
            'overall': measure(list(wide_rows.values())), 'attempt_selection': wide_provenance,
            'rows': list(wide_rows.values())}
    write_json(BASE / 'budget-effective-assessment.json', wide)
    DEST.mkdir(parents=True, exist_ok=True)
    for name in ['production', 'recovery', 'budget-diagnostic', 'budget-recovery']:
        root = BASE / name
        # Full raw HTTP, source handoff, intermediate cards, traces, and matching implementation.
        files = {p.relative_to(root).as_posix(): p.read_bytes().decode('utf-8')
                 for p in sorted(root.rglob('*')) if p.is_file()}
        raw = json.dumps(files, ensure_ascii=False, sort_keys=True).encode('utf-8')
        (DEST / (name + '-artifacts.json.gz')).write_bytes(gzip.compress(raw, mtime=0))
        write_json(DEST / (name + '-assessment.json'), runs[name])
    for relative in ['effective-assessment.json', 'budget-effective-assessment.json', 'initial-failure-diagnosis.json', 'source-review.md',
                     'diagnose_initial.py', 'publish_assessment.py', 'run_budget_diagnostic.py', 'run_budget_recovery.py']:
        shutil.copyfile(BASE / relative, DEST / relative)
    for p in (BASE / 'prepared').rglob('*'):
        if p.is_file():
            dest = DEST / 'prepared' / p.relative_to(BASE / 'prepared')
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, dest)
    inventory = {p.relative_to(DEST).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in sorted(DEST.rglob('*')) if p.is_file() and p.name != 'sha256.json'}
    write_json(DEST / 'sha256.json', inventory)
    print(json.dumps({'overall': effective['overall'], 'by_day': effective['by_day'],
                      'wide_budget': wide['overall'],
                      'artifact_bytes': sum(p.stat().st_size for p in DEST.rglob('*') if p.is_file())}, ensure_ascii=False,indent=2))


if __name__ == '__main__':
    main()
