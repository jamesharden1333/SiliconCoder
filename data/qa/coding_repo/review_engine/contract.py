"""Open, evidence-bearing QA review contract; categories are deliberately unrestricted."""
import hashlib,json,re
STAGES=('question','answer','evidence')
SCOPES=('question_contract','gt_answer','gt_answer_format','evidence_gap','context_assembly','other')
SAMPLING={'temperature':1.0,'top_p':0.95,'top_k':20,'min_p':0.0,'presence_penalty':0.0,'repetition_penalty':1.0}
def digest(x):return hashlib.sha256(json.dumps(x,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
def text_hash(x):return hashlib.sha256(x.encode()).hexdigest()
def spans(text,prefix):
 return [{'span_id':prefix+':'+str(i)+':'+text_hash(text[i:i+1200])[:12],'text':text[i:i+1200]} for i in range(0,len(text),1200)]
def bundle(item,stage):
 c=item['candidate'];b={'question':c['question'],'task_type':item['entry']['task_type']}
 if stage!='question':b['answer']=c['answer']
 if stage=='evidence':
  facts=[]
  for i,s in enumerate(item.get('sources',[])):facts+=spans(s['text'],'source'+str(i)+':'+s['sha256'][:12])
  facts+=spans(json.dumps(item.get('task',{}),ensure_ascii=False,sort_keys=True),'contract:'+digest(item.get('task',{}))[:12])
  b['private_spans']=facts
  if item.get('task',{}).get('software')=='yosys':
   catalog=[]
   for i,s in enumerate(item.get('sources',[])):
    catalog.append({'source_index':i,'path':s.get('path'), 'role':s.get('role'), 'material_id':s.get('material_id'), 'sha256':s['sha256'], 'span_ids':[p['span_id'] for p in spans(s['text'],'source'+str(i)+':'+s['sha256'][:12])]})
   b['source_catalog']=catalog
   b['candidate_evidence']=[{'quote':q,'source_indices':[i for i,s in enumerate(item.get('sources',[])) if isinstance(q,str) and q in s['text']]} for q in c.get('evidence',[])]
 return b

def input_errors(item):
 es=[];c=item.get('candidate',{});e=item.get('entry',{});sources=item.get('sources',[])
 for k in ('question','answer'):
  if not isinstance(c.get(k),str) or not c[k].strip():es.append(k+'_not_nonempty_string')
 if c.get('task_type')!=e.get('task_type'):es.append('task_type_mismatch')
 for key,value in [('qa_hash',{'question':c.get('question'),'answer':c.get('answer'),'task_type':e.get('task_type')}),('candidate_sha256',c),('source_hash',sources)]:
  if e.get(key)!=digest(value):es.append(key+'_mismatch')
 if not isinstance(sources,list):return es+['sources_not_list']
 for s in sources:
  if not isinstance(s,dict) or not isinstance(s.get('text'),str) or text_hash(s['text'])!=s.get('sha256'):es.append('source_span_hash_mismatch')
 evidence=c.get('evidence')
 if not isinstance(evidence,list) or not evidence or not all(isinstance(q,str) and q.strip() and any(isinstance(s,dict) and isinstance(s.get('text'),str) and q in s['text'] for s in sources) for q in evidence):es.append('candidate_evidence_unverified')
 if item.get('task',{}).get('software')=='yosys':
  if c.get('status')!='generated' or c.get('missing_evidence')!=[]:es.append('candidate_not_generated')
  if e.get('task_type')=='feature_implementation':
   materials=[s for s in sources if isinstance(s,dict) and s.get('role')=='retrieval_material']
   if len(materials)!=3 or len({s.get('material_id') for s in materials})!=3:es.append('feature_materials_invalid')
   for s in materials:
    if not isinstance(evidence,list) or not any(isinstance(q,str) and q.strip() and q in s.get('text','') for q in evidence):es.append('feature_material_evidence_missing')
 return es

def obj(p):return {'type':'object','properties':p,'required':list(p),'additionalProperties':False}
def string():return {'type':'string'}
def enum(values):return {'type':'string','enum':list(values)}
def arr(items,minimum=0):return {'type':'array','items':items,'minItems':minimum}
def schema(stage):
 artifacts=('question',) if stage=='question' else ('question','answer') if stage=='answer' else ('question','answer','private_span')
 # Visible-field citations are positions, not copied prose.  The runner
 # materializes quote after the model response, which avoids long-copy errors.
 visible=obj({'artifact':enum(tuple(a for a in artifacts if a!='private_span')),
              'start':{'type':'integer','minimum':0},'end':{'type':'integer','minimum':0},
              'span_id':string()})
 private=obj({'artifact':enum(('private_span',)),'quote':string(),'span_id':string()})
 ref={'oneOf':[visible,private] if 'private_span' in artifacts else [visible]}
 check=obj({'id':string(),'category':string(),'status':enum(('supported','defect','unknown','not_applicable')),'reason':string(),'evidence':arr(ref,1)})
 issue=obj({'id':string(),'category':string(),'scope':enum(SCOPES),'severity':enum(('blocking','uncertainty','advisory')),'check_ids':arr(string(),1),'evidence':arr(ref,1),'problem':string(),'fix':string()})
 return obj({'stage':enum((stage,)),'disposition':enum(('clear','issues_found','needs_evidence')),'complete':{'type':'boolean'},'summary':string(),'checks':arr(check,1),'findings':arr(issue),'remaining_concerns':arr(string()),'execution_status':enum(('not_run',))})

def materialize_offsets(review,b):
 """Turn model offsets into exact visible quotes before validation/storage."""
 if not isinstance(review,dict): return review
 out=json.loads(json.dumps(review,ensure_ascii=False))
 fields={'question':b.get('question',''),'answer':b.get('answer','')}
 refs=[]
 for check in out.get('checks',[]) if isinstance(out.get('checks'),list) else []: refs.append(check.get('evidence',[]))
 for finding in out.get('findings',[]) if isinstance(out.get('findings'),list) else []: refs.append(finding.get('evidence',[]))
 for evidence in refs:
  if not isinstance(evidence,list): continue
  for ref in evidence:
   if not isinstance(ref,dict) or ref.get('artifact') not in fields: continue
   start,end=ref.get('start'),ref.get('end');text=fields[ref['artifact']]
   if isinstance(start,int) and isinstance(end,int) and 0<=start<=end<=len(text):
    ref['quote']=text[start:end]
 return out

def meaningful(x):
 return isinstance(x,str) and len(x.strip())>=8 and x.strip().lower() not in {'all good','looks good','all checks pass','no issues found','not applicable','everything is correct','n/a','placeholder','todo'}
def validate(review,b,stage):
 es=[]
 if not isinstance(review,dict):return ['review_not_object']
 if set(review)!=set(schema(stage)['required']):es.append('top_level_fields')
 if review.get('stage')!=stage:es.append('stage_mismatch')
 if review.get('complete') is not True or review.get('remaining_concerns')!=[]:es.append('incomplete_review')
 if not meaningful(review.get('summary')) or len(review.get('summary','').strip())<20:es.append('summary_not_substantive')
 if review.get('execution_status')!='not_run':es.append('fabricated_execution_status')
 checks=review.get('checks');findings=review.get('findings')
 if not isinstance(checks,list) or not checks or not all(isinstance(c,dict) for c in checks):return es+['checks_schema']
 if not isinstance(findings,list) or not all(isinstance(f,dict) for f in findings):return es+['findings_schema']
 def ident(v):return isinstance(v,str) and bool(v.strip())
 ids=[c.get('id') for c in checks]
 if not all(ident(i) for i in ids) or len({str(i) for i in ids})!=len(ids):es.append('check_ids_invalid')
 byid={c['id']:c for c in checks if ident(c.get('id'))};spanmap={s['span_id']:s['text'] for s in b.get('private_spans',[])};seen=set()
 def refs(values):
  if not isinstance(values,list) or not values:es.append('missing_evidence');return
  for r in values:
   if not isinstance(r,dict) or not {'artifact','span_id'}<=set(r):es.append('evidence_schema');continue
   a=r['artifact'];q=r.get('quote');sid=r['span_id']
   if a=='private_span':
    if stage!='evidence' or not isinstance(sid,str) or sid not in spanmap or q!='':es.append('unverified_private_span')
    else:seen.add(a)
   elif a in ('question','answer') and a in b:
    if not isinstance(q,str) or not q.strip() or q not in b[a] or sid!='':es.append('unverified_'+str(a)+'_quote')
    else:seen.add(a)
   else:es.append('hidden_or_unknown_artifact')
 for c in checks:
  if set(c)!= {'id','category','status','reason','evidence'} or not ident(c.get('category')) or not meaningful(c.get('reason')) or c.get('status') not in ('supported','defect','unknown','not_applicable'):es.append('check_schema_or_reason')
  refs(c.get('evidence'))
 linked={'blocking':set(),'uncertainty':set()};finding_ids=[]
 for f in findings:
  finding_ids.append(f.get('id'));severity=f.get('severity');links=f.get('check_ids')
  if set(f)!= {'id','category','scope','severity','check_ids','evidence','problem','fix'} or not all(ident(f.get(k)) for k in ('id','category','scope')) or not all(meaningful(f.get(k)) for k in ('problem','fix')) or severity not in ('blocking','uncertainty','advisory'):es.append('finding_schema')
  refs(f.get('evidence'))
  if not isinstance(links,list) or not links or not all(isinstance(i,str) and i in byid for i in links):es.append('finding_check_links');continue
  if severity in linked:
   linked[severity].update(links);expected='defect' if severity=='blocking' else 'unknown'
   if any(byid[i]['status']!=expected for i in links):es.append('finding_status_mismatch')
 if not all(ident(i) for i in finding_ids) or len({str(i) for i in finding_ids})!=len(finding_ids):es.append('finding_ids_invalid')
 defects={c['id'] for c in checks if ident(c.get('id')) and c.get('status')=='defect'};unknown={c['id'] for c in checks if ident(c.get('id')) and c.get('status')=='unknown'}
 if linked['blocking']!=defects:es.append('unbound_blocking_defect_checks')
 expected='issues_found' if defects else 'needs_evidence' if unknown else 'clear'
 if review.get('disposition')!=expected:es.append('disposition_mismatch')
 if not any(c.get('status')=='supported' for c in checks) and expected=='clear':es.append('vacuous_clear')
 if stage=='question' and 'question' not in seen:es.append('missing_question_citation')
 if stage!='question' and 'answer' not in seen:es.append('missing_answer_citation')
 if stage=='evidence' and spanmap and 'private_span' not in seen:es.append('missing_private_evidence_citation')
 return sorted(set(es))

def aggregate(item,results):
 holds=input_errors(item)
 for field in ('acceptance_hold','unresolved_latest_repair'):
  if item.get(field):holds.append(field)
 if item.get('model_eligible') is False:holds.append('model_ineligible')
 if item.get('schema_errors'):holds.append('snapshot_schema_errors')
 missing=[s for s in STAGES if s not in results]
 state='review_clear'
 if holds:state='acceptance_hold'
 elif missing:state='review_incomplete'
 elif any(r.get('status')!='valid' for r in results.values()):state='review_error'
 elif any(r['review']['disposition']=='issues_found' for r in results.values()):state='needs_repair'
 elif any(r['review']['disposition']=='needs_evidence' for r in results.values()):state='needs_evidence'
 return {'status':state,'holds':sorted(set(holds)),'missing_stages':missing,'execution_status':'execution_unvalidated','release_authorized':False}
