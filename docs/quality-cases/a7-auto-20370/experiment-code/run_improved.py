"""A7 automatic-source diagnostic; no hand-authored facts are read."""
import argparse
import hashlib
import json
import sys
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

ROOT=Path(__file__).resolve().parent
REPO=ROOT.parents[1]/'auto-research-report'
sys.path.insert(0,str(REPO/'src'))
from auto_brief import extract
from sage_vllm_daily.agents import Budget, Trace
from sage_vllm_daily.agents.search import SearchAgent
from sage_vllm_daily.agents.research import ResearchAgent
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.stages import PreparedInput
from sage_vllm_daily.lookup.github import PRBodyObservation
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
from sage_vllm_daily.operators.search.events import SearchEvents
from sage_vllm_daily.retrieval.contracts import CollectionBundle
from sage_vllm_daily.schemas import EvidenceItem,LoopGuardConfig,RawEvent,ReviewIssue


def write(path,data):path.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')


def prepare(cfg):
    output=ROOT/'improved-source.json'
    if output.exists():raise ValueError('Output already exists')
    bundle=CollectionBundle.model_validate_json((ROOT/'capture/collection.json').read_bytes())
    prepared=PreparedInput.from_batch(SearchEvents(bundle,date(2026,10,30),max_events=100).execute())
    write(ROOT/'prepared-improved.json',prepared.model_dump(mode='json'))
    event=prepared.events[0]
    one=prepared.model_copy(update={'events':[event],'evidence':[a for a in prepared.evidence if a.event_id==event.event_id],'omitted':[a for a in prepared.omitted if a.event_id==event.event_id],'evidence_gaps':[a for a in prepared.evidence_gaps if a.event_id==event.event_id]})
    guard=LoopGuardConfig(max_rounds=2,max_tokens_per_card=45000,max_tool_calls_per_card=6,max_seconds_per_card=150)
    batch=one.apply_to({}); record={'initial_candidates':[],'error':None}
    class Observed(ResearchAgent):
        def _run(self,*args,**kwargs):
            result=super()._run(*args,**kwargs);record['initial_candidates'].append(result.model_dump(mode='json'));return result
    try:
        AnalyzeEvents(None,cfg,guard,agent_factory=Observed).execute(batch)
        card=batch['cards'][0];record['initial_card']=card.model_dump(mode='json')
        body_file=ROOT/'capture/body-history.json'
        # The capture file was just produced by GitHub GraphQL, not by the oracle
        # pilot. Its filesystem mtime records this local retrieval, never edit time.
        observed=datetime.fromtimestamp(body_file.stat().st_mtime,timezone.utc)
        observation=PRBodyObservation.from_graphql(json.loads(body_file.read_text('utf-8')),captured_at=observed)
        record['body_observation']=observation.model_dump(mode='json')
        record['body_raw_sha256']=hashlib.sha256(body_file.read_bytes()).hexdigest()
        cutoff=datetime.fromisoformat('2026-10-30T15:59:59+00:00')
        hints=[]
        types={a.item.source_type for a in one.evidence}
        if 'pr_body' not in types:hints.append(('pr_body','首轮没有可引用的正文，核查截止日前的方案与实验。'))
        if one.omitted or any(a.truncated for a in one.evidence):hints.append(('pr_review_comments','核查同日完整评审中的配置、机制与收益归因异议。'))
        if 'diff' not in types:hints.append(('pr_files','核查代码动作；如果无法恢复截止时diff，记录未能独立验证，不把文件名当作实现。'))
        issues=[ReviewIssue(issue_id=f'coverage-{i}',card_id=card.card_id,field='limitations',claim=q,reason=q,issue_type='evidence_gap',target='search',search_hint=hint,severity='major',source='rule') for i,(hint,q) in enumerate(hints)]
        budget=batch['budgets'][event.event_id];trace=batch['trace']
        with budget.processing(),SearchAgent(cfg,budget=budget,trace=trace,as_of=cutoff,github_body_observation=observation) as search:
            added,outcomes=search.search(card,issues,1)
        merged={i.locator:i for i in card.evidence_items};merged.update({i.locator:i for i in added})
        record['event']=event.model_dump(mode='json');record['evidence']=[i.model_dump(mode='json') for i in merged.values()]
        record['search_issues']=[i.model_dump(mode='json') for i in issues]
        record['search_outcomes']=[i.model_dump(mode='json') for i in outcomes]
        record['search_added']=[i.model_dump(mode='json') for i in added]
    except Exception as exc:record['error']=type(exc).__name__
    record['trace']=batch['trace'].records;record['usage']=batch['budgets'][event.event_id].used
    write(output,batch['trace'].clean(record))
    print(json.dumps({'error':record['error'],'evidence':len(record.get('evidence',[])),'usage':record['usage']}),flush=True)


def main():
    p=argparse.ArgumentParser();p.add_argument('stage',choices=['prepare','extract']);p.add_argument('--repeat',type=int,default=1);a=p.parse_args()
    cfg=replace(ModelConfig.from_env('a100'),max_tokens=5500)
    if a.stage=='prepare':prepare(replace(cfg,max_tokens=2500));return
    path=ROOT/f'brief-{a.repeat}.json'
    if path.exists():raise ValueError('Output exists')
    source=json.loads((ROOT/'improved-source.json').read_text('utf-8'))
    if source['error']:raise ValueError('Source preparation failed')
    event=RawEvent.model_validate(source['event']);items=[EvidenceItem.model_validate(i) for i in source['evidence']]
    coverage=[r for r in source['trace'] if r.get('kind')=='search_coverage']
    trace=Trace();budget=Budget(card_id=event.event_id,max_tokens=24000,max_tool_calls=0,max_seconds=85)
    record=extract(event,items,coverage,cfg,budget,trace,path)
    print(json.dumps({'run':path.name,'error':record['error'],'usage':record['usage']}),flush=True)


if __name__=='__main__':main()
