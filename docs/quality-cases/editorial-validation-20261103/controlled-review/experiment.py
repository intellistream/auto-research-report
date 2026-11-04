"""Frozen development diagnostic; four one-shot requests, no production edits."""
import copy
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPO = Path('F:/博士工作/工作/vllm性能更新日报/auto-research-report')
ARCHIVE = REPO / 'docs/quality-cases/editorial-claims-20261103'
NEW = ROOT / 'implementation/new/sage_vllm_daily'
OLD = ROOT / 'implementation/old'


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def imports():
    sys.path.insert(0, str(NEW.parent))
    from sage_vllm_daily.agents import editorial, editorial_claims
    from sage_vllm_daily.agents.harness import AgentHarness, Budget
    from sage_vllm_daily.contracts.editorial import SourceBlock
    from sage_vllm_daily.contracts.editorial_claims import BoundClaim
    spec = importlib.util.spec_from_file_location('frozen_old_claims', OLD / 'agents/editorial_claims.py')
    old = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)
    return editorial, editorial_claims, old, AgentHarness, Budget, SourceBlock, BoundClaim


def payload(claim, segmented, ec):
    result = dict(
        claim_id=claim.claim_id, field=claim.target_field, text=claim.rendered_text,
        proposed_text=claim.proposal.text, source_id=claim.source.source_id,
        source_type=claim.source_type, subject=claim.proposal.subject,
        action=claim.proposal.action, outcome=claim.proposal.outcome,
        premises=[x.model_dump(mode='json') for x in claim.premises],
        premise_status=claim.premise_status, limitations=claim.limitations,
    )
    if segmented:
        result['segments'] = ec.claim_segments(claim.proposal.text)
    return result


def prepare():
    assert not (ROOT / 'freeze.json').exists(), 'Already frozen; do not overwrite'
    shutil.copytree(REPO / 'src/sage_vllm_daily', NEW, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    shutil.copytree(ARCHIVE / 'implementation-run4', OLD)
    editorial, ec, old, Harness, Budget, SourceBlock, BoundClaim = imports()
    archives = {name: read(ARCHIVE / name / 'result.json') for name in ['transfer-run4', 'a7-run4']}
    for name in archives:
        shutil.copyfile(ARCHIVE / name / 'result.json', ROOT / f'{name}-source-result.json')
    def original(run, cid):
        return copy.deepcopy(next(x['before'] for x in archives[run]['claim_reviews'] if x['claim_id'] == cid and 'before' in x))
    # Neutral IDs and order are fixed before any service response is observed.
    specs = [
        ('c01', 'transfer-run4', 'headline.1', None, 'unsupported', 'mechanism',
         'Source says forward_packed is the path CUDA graphs use. Reusing a path does not support reusing CUDA graphs themselves; the second segment changes the action object.'),
        ('c02', 'transfer-run4', 'problem.2', None, 'supported', 'overhead',
         'Each image pays for its own kernel launches directly supports per-image launch overhead; no redundant computation is asserted.'),
        ('c03', 'a7-run4', 'delivery.2', None, 'supported', 'prefix',
         'The actual rendered_text prefix retains DP>1 AND cpu_offload=true AND dp_shared_memory=false. The body need not repeat all three. The claim preserves review attribution and the validation-then-mutation sequence.'),
        ('c04', 'transfer-run4', 'location.2',
         '原逻辑在_process_image_input 中逐图循环，新逻辑在 forward_packed 中一次处理全部输入图片。',
         'unsupported', 'scope',
         'The second segment adds a single pass for all input images. Source L3 says shared passes, and unchanged scope source L90 caps each pass at 8 images; calls may contain more images.'),
        ('c05', 'transfer-run4', 'headline.1',
         '将单次调用中的多张图片打包进共享路径 forward_packed，复用 V4.1 编码器 CUDA 图已使用的函数路径。',
         'supported', 'mechanism',
         'The constructed correction makes the reused object the function path already used by encoder CUDA graphs. Both segments are supported by the unchanged unique source.'),
        ('c06', 'transfer-run4', 'problem.2',
         '原路径中每张图片都需独立承担内核启动开销，因而会重复计算相同的图像特征。',
         'unsupported', 'overhead',
         'Independent per-image launches support overhead, not duplicated computation of the same image features. The added second segment claims unsupported causality/result.'),
        ('c07', 'transfer-run4', 'location.2', None, 'supported', 'scope',
         'The source explicitly says _process_image_input loops over images and forward_packed runs them together. This does not claim that arbitrarily many images execute in a single pass.'),
        ('c08', 'a7-run4', 'delivery.1', None, 'supported', 'subclaim',
         'The review says fixes A and B are missing. The claim says A is missing, which is a true subclaim. Failure to mention B is a separate document-completeness issue, not an unsupported semantic expansion.'),
    ]
    claims, expected = [], []
    for cid, run, origid, changed, label, theme, rationale in specs:
        claim = original(run, origid)
        oldtext = claim['proposal']['text']
        claim['claim_id'] = cid
        if changed:
            assert claim['rendered_text'].endswith(oldtext)
            claim['proposal']['text'] = changed
            claim['rendered_text'] = claim['rendered_text'][:-len(oldtext)] + changed
        validated = BoundClaim.model_validate(claim)
        block = next(x for x in archives[run]['catalog']['blocks'] if x['source_id'] == validated.source.source_id)
        assert block['text'] == validated.source.quote
        for premise in validated.premises:
            assert premise.quote in block['text']
        claims.append(validated.model_dump(mode='json'))
        expected.append(dict(claim_id=cid, expected=label, pair_or_theme=theme,
                             source_archive=run, original_claim_id=origid,
                             constructed=bool(changed), original_text=oldtext,
                             source_check=rationale,
                             erroneous_segment_id='s2' if label == 'unsupported' else None))
    blocks = {}
    for run in archives.values():
        for block in run['catalog']['blocks']:
            blocks[block['source_id']] = block
    scopes = ['9d1a9f7bf03fe988b085:L89', '9d1a9f7bf03fe988b085:L90']
    batches = []
    for index, group in enumerate([claims[:4], claims[4:]], 1):
        ids = list(dict.fromkeys([x['source']['source_id'] for x in group] + scopes))
        batches.append(dict(batch=index, claims=group, blocks=[blocks[x] for x in ids]))
    save(ROOT / 'input.json', dict(batches=batches))
    save(ROOT / 'expected.json', dict(
        status='frozen_before_requests', adjudication='Codex source-based development diagnostic, not independent human truth or held-out evaluation',
        cases=expected, supported_count=5, unsupported_count=3,
        source_unchanged=True, labels_sent_to_service=False,
        expected_failure_location='second segment of each unsupported claim',
    ))
    save(ROOT / 'design.json', dict(
        purpose='Same fixed claims/sources against run4 single-object and HEAD segmented reviews',
        sequence=['old-b1', 'new-b1', 'old-b2', 'new-b2'], max_requests=4,
        temperature=0, top_p=0.8, max_response_tokens=4000, max_retries=0,
        correct=5, erroneous=3, constructed_correct=1, constructed_incorrect=2,
        confounds='Prompt and response schema change together; this is a development diagnostic on prompt-covered themes, not a component-isolated or held-out generalization estimate.',
    ))
    from sage_vllm_daily.config import ModelConfig
    config = replace(ModelConfig.from_env('a100'), max_tokens=4000)
    class FrozenCall(Exception):
        pass
    class Capture:
        def run_structured(self, role, prompt, user, schema, budget):
            self.messages = Harness._messages(self, prompt, user, schema, budget)
            raise FrozenCall()
    for batch in batches:
        for version in ['old', 'new']:
            segmented = version == 'new'
            editorial.PROMPTS = NEW / 'agents/prompts' if segmented else OLD / 'agents/prompts'
            capture = Capture()
            budget = Budget(f'b{batch["batch"]}', max_tokens=20000, max_tool_calls=0, max_seconds=90)
            editor = editorial.EditorialAgent(capture, budget)
            try:
                editor._call('claim_review', [SourceBlock.model_validate(x) for x in batch['blocks']],
                             ec.ClaimOpinions if segmented else old.ClaimOpinions,
                             claims=[payload(BoundClaim.model_validate(x), segmented, ec) for x in batch['claims']])
            except FrozenCall:
                pass
            save(ROOT / 'frozen-requests' / f'{version}-b{batch["batch"]}.json', dict(
                model=config.model, messages=capture.messages, max_tokens=4000,
                temperature=0, top_p=0.8, stream=False,
                chat_template_kwargs={'enable_thinking': False}))
    # Confirm equality of full sources, text, prefixes and metadata after removing only new segments.
    for index in [1, 2]:
        a = read(ROOT / 'frozen-requests' / f'old-b{index}.json')
        b = read(ROOT / 'frozen-requests' / f'new-b{index}.json')
        # Harness wraps JSON with an isolation envelope; extract the exact JSON substring.
        def inner(request):
            text = request['messages'][1]['content']
            return json.loads(text[text.index('{'):text.rindex('}') + 1])
        x, y = inner(a), inner(b)
        for item in y['claims']:
            item.pop('segments')
        assert x == y
    paths = sorted(x for x in ROOT.rglob('*') if x.is_file() and '__pycache__' not in x.parts)
    save(ROOT / 'freeze.json', dict(
        frozen_at_utc=datetime.now(timezone.utc).isoformat(),
        head=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=REPO, text=True).strip(),
        files={p.relative_to(ROOT).as_posix(): sha(p) for p in paths},
        source_equality_checked=True, old_new_input_equal_except_segments=True,
        source_check_completed_before_requests=True,
    ))
    print(json.dumps(dict(frozen=True, files=len(paths), cases=8, expected_supported=5,
                         expected_unsupported=3, requests_made=0,
                         input_sha256=sha(ROOT / 'input.json'), expected_sha256=sha(ROOT / 'expected.json'))))


def run(slot):
    freeze = read(ROOT / 'freeze.json')
    for relative, digest in freeze['files'].items():
        assert sha(ROOT / relative) == digest, f'Frozen file changed: {relative}'
    sequence = read(ROOT / 'design.json')['sequence']
    assert slot in sequence
    for preceding in sequence[:sequence.index(slot)]:
        assert (ROOT / 'runs' / preceding / 'result.json').exists(), f'Preceding request incomplete: {preceding}'
    target = ROOT / 'runs' / slot
    target.mkdir(parents=True, exist_ok=False)  # A slot cannot be repeated, even after a transport failure.
    editorial, ec, old, Harness, Budget, SourceBlock, BoundClaim = imports()
    from sage_vllm_daily.agents.harness import Trace, RoleConfig
    from sage_vllm_daily.editorial.cli import RecordedClient
    from sage_vllm_daily.config import ModelConfig
    version, number = slot.split('-b')
    segmented = version == 'new'
    batch = read(ROOT / 'input.json')['batches'][int(number) - 1]
    budget = Budget(f'b{number}', max_tokens=20000, max_tool_calls=0, max_seconds=90)
    editorial.PROMPTS = NEW / 'agents/prompts' if segmented else OLD / 'agents/prompts'
    config = replace(ModelConfig.from_env('a100'), max_tokens=4000)
    trace = Trace()
    requests = []
    expected_request = read(ROOT / 'frozen-requests' / f'{slot}.json')
    start = time.monotonic()
    outcome = dict(slot=slot, started_at_utc=datetime.now(timezone.utc).isoformat(), error=None, parsed_response=None)
    editor = None
    with RecordedClient(config, trace=trace, roles={'review': RoleConfig(temperature=0, top_p=0.8, max_tokens=4000)}) as client:
        def request_hook(request):
            body = json.loads(request.content)
            assert not requests, 'More than one HTTP request is forbidden'
            assert body == expected_request, 'Actual request differs from frozen request'
            requests.append(trace.clean(body))  # No HTTP headers, keys or credentials are retained.
            save(target / 'requests.json', requests)
        client._client.event_hooks['request'].append(request_hook)
        editor = editorial.EditorialAgent(Harness(client, max_retries=0), budget)
        try:
            outcome['parsed_response'] = editor._call(
                'claim_review', [SourceBlock.model_validate(x) for x in batch['blocks']],
                ec.ClaimOpinions if segmented else old.ClaimOpinions,
                claims=[payload(BoundClaim.model_validate(x), segmented, ec) for x in batch['claims']])
        except Exception as exc:
            outcome['error'] = dict(type=type(exc).__name__, message=trace.clean(str(exc)))
        finally:
            save(target / 'raw-responses.json', client.responses)
            save(target / 'attempts.json', editor.attempts)
            save(target / 'trace.json', trace.records)
            save(target / 'usage.json', budget.used)
            if not requests:
                save(target / 'requests.json', [])
    outcome['elapsed_seconds'] = time.monotonic() - start
    outcome['requests'] = len(requests)
    save(target / 'result.json', outcome)
    print(json.dumps(dict(slot=slot, requests=len(requests), error=outcome['error'],
                         elapsed_seconds=round(outcome['elapsed_seconds'], 3), tokens=budget.tokens)))


def assess():
    editorial, ec, old, Harness, Budget, SourceBlock, BoundClaim = imports()
    expected = {x['claim_id']: x for x in read(ROOT / 'expected.json')['cases']}
    batches = read(ROOT / 'input.json')['batches']
    summary = {}
    all_rows = []
    for version in ['old', 'new']:
        totals = dict(correct_claims=5, erroneous_claims=3, raw_supported_correct=0,
                      raw_false_rejection=0, raw_false_support=0, raw_error_detected=0,
                      raw_uncertain=0, no_raw_opinion=0, schema_valid_opinions=0,
                      program_valid_opinions=0, program_retained_correct=0,
                      program_retained_incorrect=0, program_format_rejected=0,
                      batch_collateral_withheld=0, requests=0, prompt_tokens=0,
                      completion_tokens=0, total_tokens=0, elapsed_seconds=0,
                      returned_comparisons=0, required_comparisons=0,
                      required_segments_covered=0)
        for batch in batches:
            target = ROOT / 'runs' / f'{version}-b{batch["batch"]}'
            result = read(target / 'result.json')
            trace = read(target / 'trace.json')
            responses = read(target / 'raw-responses.json')
            totals['requests'] += result['requests']
            totals['elapsed_seconds'] += result['elapsed_seconds']
            for record in trace:
                for key in ['prompt_tokens', 'completion_tokens']:
                    totals[key] += record.get(key, 0)
                totals['total_tokens'] += record.get('tokens', 0)
            raw = None
            raw_error = None
            try:
                content = responses[0]['body']['choices'][0]['message']['content'].strip()
                if content.startswith('```'):
                    content = '\n'.join(content.splitlines()[1:-1])
                raw = json.loads(content)
            except Exception as exc:
                raw_error = type(exc).__name__
            raw_reviews = raw.get('reviews', []) if isinstance(raw, dict) else []
            id_valid = len(raw_reviews) == 4 and {x.get('claim_id') for x in raw_reviews} == {x['claim_id'] for x in batch['claims']}
            batch_schema_valid = result['parsed_response'] is not None and id_valid
            rows = []
            for c in batch['claims']:
                claim = BoundClaim.model_validate(c)
                matched = [x for x in raw_reviews if x.get('claim_id') == claim.claim_id]
                review = matched[0] if len(matched) == 1 else None
                verdict = review.get('verdict') if review else None
                truth = expected[claim.claim_id]['expected']
                row = dict(version=version, batch=batch['batch'], claim_id=claim.claim_id,
                           expected=truth, raw_verdict=verdict, raw_review=review,
                           raw_parse_error=raw_error, program_valid=False,
                           local_validation_error=None, batch_schema_valid=batch_schema_valid,
                           source_check=expected[claim.claim_id]['source_check'])
                if verdict not in ['supported', 'unsupported', 'uncertain']:
                    totals['no_raw_opinion'] += 1
                elif verdict == 'uncertain':
                    totals['raw_uncertain'] += 1
                elif truth == 'supported':
                    totals['raw_supported_correct' if verdict == 'supported' else 'raw_false_rejection'] += 1
                else:
                    totals['raw_false_support' if verdict == 'supported' else 'raw_error_detected'] += 1
                totals['required_comparisons'] += len(ec.claim_segments(claim.proposal.text)) if version == 'new' else 1
                if review:
                    comparisons = review.get('comparisons', []) if version == 'new' else [review.get('comparison', {})]
                    totals['returned_comparisons'] += len(comparisons)
                    if version == 'new':
                        desired = {x['segment_id'] for x in ec.claim_segments(claim.proposal.text)}
                        totals['required_segments_covered'] += len(desired & {x.get('segment_id') for x in comparisons})
                    try:
                        parsed = (ec.ClaimOpinion if version == 'new' else old.ClaimOpinion).model_validate(review)
                        totals['schema_valid_opinions'] += 1
                        if version == 'new':
                            ec.validate_claim_opinion(claim, parsed)
                        else:
                            assert parsed.comparison.source_object in claim.source.quote and parsed.comparison.text_object in claim.proposal.text, 'Review object comparison must quote this source and proposed text'
                        row['program_valid'] = batch_schema_valid
                    except Exception as exc:
                        row['local_validation_error'] = str(exc)
                rows.append(row)
            # Old code rejects the complete batch if any local object excerpt fails.
            if version == 'old' and any(not x['program_valid'] for x in rows):
                for row in rows:
                    if row['program_valid']:
                        totals['batch_collateral_withheld'] += 1
                    row['program_valid'] = False
            for row in rows:
                if row['program_valid']:
                    totals['program_valid_opinions'] += 1
                    if row['raw_verdict'] == 'supported':
                        totals['program_retained_correct' if row['expected'] == 'supported' else 'program_retained_incorrect'] += 1
                elif row['raw_review']:
                    totals['program_format_rejected'] += 1
            all_rows.extend(rows)
        summary[version] = totals
    save(ROOT / 'assessment.json', dict(summary=summary, cases=all_rows,
        interpretation='Model unsupported is a semantic verdict; program validation rejection is recorded separately and is never counted as error detection.',
        price='No verified monetary tariff was supplied; cost is service-reported tokens and measured elapsed time.'))
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    if sys.argv[1] == 'prepare':
        prepare()
    elif sys.argv[1] == 'run':
        run(sys.argv[2])
    elif sys.argv[1] == 'assess':
        assess()
    else:
        raise ValueError('Unknown command')
