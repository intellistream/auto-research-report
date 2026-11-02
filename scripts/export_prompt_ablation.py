"""Export descriptive metrics and a blinded local human editing packet."""

import argparse
import hashlib
import html
import json
import random
from pathlib import Path


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def summarize(manifest, results):
    summary = {}
    for arm in manifest["treatments"]:
        counts = dict(
            expected=len(manifest["cases"]) * manifest["repeats"],
            completed=0,
            missing=0,
            execution_error=0,
            passed=0,
            changed_analysis=0,
            tokens=0,
        )
        for case in manifest["cases"]:
            original = load(Path(case["input"]))
            for repeat in range(manifest["repeats"]):
                path = results / f"{case['id']}-{repeat}-{arm}.json"
                if not path.exists():
                    counts["missing"] += 1
                    continue
                row = load(path)
                counts["completed"] += 1
                counts["tokens"] += row.get("usage", {}).get("tokens", 0)
                final = row.get("final_card")
                node_error = any(x.get("guard") == "node_error" for x in row.get("review_log", []))
                failed = bool(row.get("error") or node_error or not final)
                counts["execution_error"] += failed
                counts["passed"] += bool(not failed and final["review_status"] == "auto_passed")
                counts["changed_analysis"] += bool(
                    final and final["analysis"] != original["analysis"]
                )
        summary[arm] = counts
    return {
        "scope": "descriptive development pilot; edits are not automatically improvements",
        "initial_attempts": manifest["initial_attempts"],
        "initial_failures": manifest["initial_failures"],
        "arms": summary,
        "human_edit_seconds": None,
        "human_quality_verdict": "pending",
    }


def packet(manifest, results):
    rng = random.Random(20261102)
    rows, key = [], {}
    for case in manifest["cases"]:
        source = load(Path(case["input"]))
        for repeat in range(manifest["repeats"]):
            candidate = results / f"{case['id']}-{repeat}-new.json"
            if not candidate.exists():
                continue
            new = load(candidate)
            for comparator in ("no_loop", "old"):
                other_path = results / f"{case['id']}-{repeat}-{comparator}.json"
                other = (
                    {"final_card": source}
                    if comparator == "no_loop"
                    else (load(other_path) if other_path.exists() else {})
                )
                candidates = [(comparator, other), ("new", new)]
                rng.shuffle(candidates)
                token = hashlib.sha256(f"{case['id']}:{repeat}:{comparator}".encode()).hexdigest()[
                    :12
                ]
                texts = []
                for _, record in candidates:
                    final = record.get("final_card")
                    texts.append(
                        json.dumps(final["analysis"], ensure_ascii=False, indent=2)
                        if final
                        else "本次未产生有效文稿"
                    )
                rows.append(
                    dict(
                        id=token,
                        source=source["event"]["body"],
                        title=source["event"]["title"],
                        left=texts[0],
                        right=texts[1],
                    )
                )
                key[token] = {
                    "case": case["id"],
                    "repeat": repeat,
                    "left": candidates[0][0],
                    "right": candidates[1][0],
                }
    rng.shuffle(rows)
    return rows, key


PAGE = """<!doctype html><meta charset="utf-8"><title>日报文案盲评</title>
<style>body{font:16px system-ui;max-width:1200px;margin:32px auto;padding:16px;background:#f4f6fa}
article{background:white;padding:24px;margin:24px 0;border-radius:12px}pre{white-space:pre-wrap;overflow-wrap:anywhere;font:14px/1.6 system-ui}
.pair{display:grid;grid-template-columns:1fr 1fr;gap:24px}textarea{width:100%;min-height:90px}button,select{padding:8px;margin:6px}label{display:block;margin:12px 0}</style>
<h1>日报文案盲评</h1><p>开发集实验，不代表独立验收。先核对原始材料，判断事实与边界，再比较可读性。
“开始修改”后才计时；暂停时不计时。改写结果、耗时和评分保存在本浏览器，可下载 JSON。无人操作时不产生人工耗时。</p>
<button onclick="download()">下载评审记录</button><main id="root"></main>
<script>const rows=__ROWS__; const storageKey='daily-ablation-'+__ID__;
let answers={};try{answers=JSON.parse(localStorage.getItem(storageKey)||'{}')}catch(e){}let active={};
function save(){try{localStorage.setItem(storageKey,JSON.stringify(answers))}catch(e){}}
function set(id,k,v){answers[id]??={};answers[id][k]=v;save()}
function start(id){if(!active[id])active[id]=performance.now()}
function pause(id){if(active[id]){answers[id]??={};answers[id].edit_seconds=(answers[id].edit_seconds||0)+(performance.now()-active[id])/1000;delete active[id];save()}}
function download(){Object.keys(active).forEach(pause);let a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify({answers,scope:'human entries only'},null,2)],{type:'application/json'}));a.download='human-review.json';a.click();URL.revokeObjectURL(a.href)}
function el(tag,text){let x=document.createElement(tag);if(text!==undefined)x.textContent=text;return x}
for(const row of rows){let box=el('article');box.append(el('h2',row.id+' '+row.title));let d=el('details');d.append(el('summary','查看冻结的原始材料'),el('pre',row.source));box.append(d);let pair=el('div');pair.className='pair';for(const side of ['left','right']){let col=el('section');col.append(el('h3',side==='left'?'左稿':'右稿'),el('pre',row[side]));pair.append(col)}box.append(pair);
for(const [field,label,options] of [['edit_base','计时修改以哪份稿为起点',['未评','左稿','右稿']],['preferred','总体选择',['未评','左稿','右稿','相当','两份均不可用']],['factual_error','事实错误在哪一稿',['未评','无','左稿','右稿','两份都有','无法判断']],['lost_boundary','条件或反例丢失',['未评','无','左稿','右稿','两份都有','无法判断']]]){let l=el('label',label);let s=el('select');for(let value of options)s.append(el('option',value));s.value=answers[row.id]?.[field]||'未评';s.onchange=()=>set(row.id,field,s.value);l.append(s);box.append(l)}
let note=el('textarea');note.placeholder='指出具体错误、证据位置及保留理由';note.value=answers[row.id]?.notes||'';note.oninput=()=>set(row.id,'notes',note.value);box.append(note);
for(const [label,fn] of [['开始修改',start],['暂停计时',pause]]){let b=el('button',label);b.onclick=()=>fn(row.id);box.append(b)}let edit=el('textarea');edit.placeholder='填写修订后的文案，并在备注说明从左稿还是右稿开始';edit.value=answers[row.id]?.edited_text||'';edit.oninput=()=>set(row.id,'edited_text',edit.value);box.append(edit);document.getElementById('root').append(box)}
document.addEventListener('visibilitychange',()=>{if(document.hidden)Object.keys(active).forEach(pause)});
</script>"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    manifest = load(args.manifest)
    args.output.mkdir(parents=True, exist_ok=True)
    for name, value in [("summary", summarize(manifest, args.results))]:
        (args.output / (name + ".json")).write_text(
            json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    rows, key = packet(manifest, args.results)
    encoded = (
        json.dumps(rows, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    page = PAGE.replace("__ROWS__", encoded).replace(
        "__ID__", json.dumps(hashlib.sha256(encoded.encode()).hexdigest()[:12])
    )
    (args.output / "blind-review.html").write_text(page, encoding="utf-8")
    (args.output / "unblind-key.json").write_text(json.dumps(key, indent=2), encoding="utf-8")
    print(html.escape(str(args.output)))


if __name__ == "__main__":
    main()
