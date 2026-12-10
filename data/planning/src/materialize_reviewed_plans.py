#!/usr/bin/env python3
"""Materialize explicit Codex decisions; no classification, routing, or planning heuristics."""
from __future__ import annotations
# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from prompt_templates import PROMPTS
from planner_common import prompt_with_packet, _source_segments
from software_context import SOFTWARE_DEBUG_PRESETS, software_preamble

KINDS=tuple(PROMPTS)
def debug_types(software):
 return {tuple(candidate.split('/',1)) for preset in SOFTWARE_DEBUG_PRESETS[software] for candidate in preset['candidate_types']}
def digest(s): return hashlib.sha256(s.encode('utf-8')).hexdigest()
def read(p):return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]
def write(p,rows):
 p.parent.mkdir(parents=True,exist_ok=True)
 temp=p.with_suffix(p.suffix+'.tmp')
 temp.write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in rows))
 temp.replace(p)
def obj(p,d):p.parent.mkdir(parents=True,exist_ok=True);p.write_text(json.dumps(d,ensure_ascii=False,indent=2)+'\n')
def main():
 ap=argparse.ArgumentParser(description=__doc__)
 ap.add_argument('--decisions',type=Path,required=True);ap.add_argument('--output',type=Path,required=True)
 ap.add_argument('--summaries',type=Path,required=True);ap.add_argument('--source-cache',type=Path,required=True)
 ap.add_argument('--per-task',type=int,default=10);args=ap.parse_args()
 all_summaries=read(args.summaries);summaries={r['file_path']:(i,r) for i,r in enumerate(all_summaries)}
 classes=read(args.decisions/'classifications.jsonl');by_path={r['file_path']:r for r in classes}
 assert len(classes)==len(by_path),'duplicate classifications'
 decisions=read(args.decisions/'routing.jsonl');selected={r['file_path']:r for r in decisions if r['is_suitable']}
 assert len(decisions)==len({r['file_path'] for r in decisions}),'duplicate routing'
 source_cache={}
 def source(path):
  if path not in source_cache:
   i,meta=summaries[path];s=(args.source_cache/f'{i}{Path(path).suffix}').read_bytes().decode('utf-8',errors='replace')
   assert digest(s)==meta['source_sha256'],f'source mismatch {path}'
   source_cache[path]=s
  return source_cache[path]
 support_path=args.decisions/'supporting_sources.json'
 support=json.loads(support_path.read_text()) if support_path.exists() else {}
 plans=[];prompts={k:[] for k in KINDS};report=[]
 for kind in KINDS:
  rows=read(args.decisions/f'{kind}.plans.jsonl');assert len(rows)==args.per_task,(kind,len(rows))
  for p in rows:
   path=p['seed_file'];s=source(path);lines=s.splitlines(keepends=True);cid=by_path[path]['cluster_id']
   assert p['task_type']==kind and p['software']=='slang' and p['cluster_id']==cid
   assert selected[path]['selected_for_task']==kind and p['is_suitable'] and p['unsuitable_reason'] is None
   if kind!='debug': assert len(p['verification']) >= (5 if kind=='feature_implementation' else 4)
   public_source=s
   if kind=='feature_implementation':
    mats=p['retrieval_materials'];assert len(mats)==3 and len({m['file_path'] for m in mats})==3
    assert mats[0]['file_path']==path and p['difficulty']=='hard'
    assert {x['material_id'] for x in p['material_learnings']}=={x['material_id'] for x in mats}
    packet={'task_type':kind,'materials':[{**m,'source_excerpt':_source_segments(source(m['file_path']),160_000)} for m in mats]}
    for m in mats:assert digest(source(m['file_path']))==m['source_sha256']
    public_source=None
   else:
    gt=p['ground_truth'];assert gt['source_file']==path and gt['source_sha256']==digest(s)
    def check_excerpt(g):
     a,b=g['line_start'],g['line_end'];assert 1<=a<=b<=len(lines)
     raw=''.join(lines[a-1:b]);assert raw==g['correct_code_excerpt'];assert digest(raw)==g['correct_code_sha256']
     return a,b
    if kind=='debug':
     ms=gt['mutations'];assert 1<=len(ms)<=3;assert len(ms)==p['bug_count']==gt['bug_count']
     allowed=debug_types(p['software'])
     spans=[]
     for m in ms:
      a,b=check_excerpt(m);spans.append((a,b));assert m['correct_code_excerpt']!=m['buggy_code_excerpt']
      assert digest(m['buggy_code_excerpt'])==m['buggy_code_sha256']
      assert (m['family'],m['subtype']) in allowed
     families=[m['family'] for m in ms];subtypes=[m['subtype'] for m in ms]
     assert p['debug_families']==families and p['debug_family']==families[0]
     assert p['debug_subtypes']==subtypes and p['debug_subtype']==subtypes[0]
     spans.sort();assert all(spans[i][1]<spans[i+1][0] for i in range(len(spans)-1))
     for m in sorted(ms,key=lambda x:x['line_start'],reverse=True):
      lines[m['line_start']-1:m['line_end']]=[m['buggy_code_excerpt']]
     public_source=''.join(lines);assert digest(public_source)==gt['buggy_source_sha256']
    elif kind=='code_completion':
     a,b=check_excerpt(gt);assert 8<=b-a+1<=40;assert 'TODO' in gt['blank_replacement']
     public_source=''.join(lines[:a-1])+gt['blank_replacement']+''.join(lines[b:])
    else:
     a,b=check_excerpt(gt);sc=p['scaffold_contract'];x,y=sc['remove_body_line_start'],sc['remove_body_line_end']
     assert a<x<=y<b and gt['target_symbol']['name']==p['focus_symbols'][0]['name']
     public_source=''.join(lines[:x-1])+'  /* TODO: implement the preserved interface */\n'+''.join(lines[y:])
    packet={'task_type':kind,'seed_id':p['seed_id'],'seed':{**summaries[path][1],'source_excerpt':_source_segments(s,160_000)}}
   supporting=[{'file_path':f,'source_sha256':digest(source(f)),'source_excerpt':_source_segments(source(f),160_000)} for f in support.get(path,[])]
   if supporting:packet['supporting_sources']=supporting
   if kind!='feature_implementation':
    p['execution_requirements']={'language':Path(path).suffix,'supporting_source_files':[x['file_path'] for x in supporting],'toolchain_status':'python_standard_library' if Path(path).suffix=='.py' else 'not_prepared','note':'Python标准库；外部工具通过mock检查控制逻辑，实际工具需另行准备。' if Path(path).suffix=='.py' else '随包附已取得的依赖源码；编译型目标仍需原仓库构建宏、包封装和第三方依赖。这里只完成规划和源码证据校验，不声明源码包可独立构建。'}
   prompts[kind].append({'task_id':p['task_id'],'seed_id':p['seed_id'],'prompt':prompt_with_packet(PROMPTS[kind],'MATERIAL_PACKET' if kind=='feature_implementation' else 'SOURCE_PACKET',packet,preamble=software_preamble('slang'))})
   plans.append((p,public_source));report.append({'task_id':p['task_id'],'source_evidence':'passed','structural_checks':'passed','behavioral_validation':'not_run'})
 assert len({p['task_id'] for p,_ in plans})==len(plans)
 assert len({p['seed_file'] for p,_ in plans})==len(plans)==len(selected)
 # All assertions above complete before publishing artifacts.
 args.output.mkdir(parents=True,exist_ok=True)
 write(args.output/'classifications.jsonl',classes);write(args.output/'routing.jsonl',decisions)
 candidates=[{**summaries[r['file_path']][1],**r,'classification_confidence':r['confidence']} for r in classes]
 write(args.output/'candidates.jsonl',candidates)
 subprocess.run([sys.executable,str((Path(__file__).resolve().parents[1] / 'routing/select_task_seeds.py')),'--candidates',str(args.output/'candidates.jsonl'),'--routing',str(args.output/'routing.jsonl'),'--output-dir',str(args.output/'seeds'),'--per-task',str(args.per_task)],check=True)
 for kind in KINDS:
  write(args.output/f'{kind}.jsonl',[p for p,_ in plans if p['task_type']==kind]);write(args.output/'prompts'/f'{kind}.jsonl',prompts[kind])
  assert len(read(args.output/'seeds'/f'{kind}_seeds.jsonl'))==args.per_task
 review=['# Slang：四类各10条规划样例','', '本批由 Codex 审查50份候选/材料，选出40个不重复seed。功能分类只覆盖本批，未宣称已完成全部22,710条摘要的分类。', '', 'GT、源码哈希、变异重建、连续空缺和题型数量由程序校验；编译/仿真验收仍是规划，不是已执行结果。', '', '## 样例目录','']
 public_fields=('task_id','software','task_type','title','task_description','expected_behavior','difficulty','verification','constraints','focus_symbols','target_scope','feature_scope','execution_requirements')
 for p,ps in plans:
  tid=p['task_id'];obj(args.output/'private'/f'{tid}.json',p)
  public={k:p[k] for k in public_fields if k in p}
  if p['task_type']=='debug':public['focus_symbols']=[{k:v for k,v in x.items() if k!='declaration_line'} for x in public['focus_symbols']]
  if ps is not None:
   sp=args.output/'public'/tid/Path(p['seed_file']).name;sp.parent.mkdir(parents=True,exist_ok=True);sp.write_text(ps);public['source_file']=sp.name
  obj(args.output/'public'/tid/'task.json',public)
  review.append(f"- **{p['task_type']}**：[ {p['title']} ](private/{tid}.json) — [公开题面](public/{tid}/task.json)")
  md=[f"# {p['title']}",'',p['task_description'],'','## 预期行为','',p['expected_behavior']]
  if kind!='debug': md += ['', '## 验证方案', ''] + ['- '+x for x in p['verification']]
  (args.output/'public'/tid/'README.md').write_text('\n'.join(md)+'\n')
 for path,s in source_cache.items():
  out=args.output/'source_snapshots'/path;out.parent.mkdir(parents=True,exist_ok=True);out.write_text(s)
 write(args.output/'source_manifest.jsonl',[{'file_path':p,'source_sha256':digest(s),'snapshot':'source_snapshots/'+p} for p,s in sorted(source_cache.items())])
 obj(args.output/'validation_report.json',{'generated_at':datetime.now(timezone.utc).isoformat(),'counts':dict(Counter(p['task_type'] for p,_ in plans)),'classified':len(classes),'source_snapshots':len(source_cache),'selected_seeds':len(selected),'rejected_candidates':sum(not r['is_suitable'] for r in decisions),'api_calls':0,'checks':report,'scope':'40 review samples; whole-corpus classification not completed','behavioral_validation':'not_run; original repository toolchains and dependencies may be required'})
 (args.output/'README.md').write_text('\n'.join(review)+'\n')
 print('PASS: 40 plans, unique seeds, source/GT hashes, mutation reconstruction, single blanks, complete symbol ranges, 3 materials per feature.')
if __name__=='__main__':main()
