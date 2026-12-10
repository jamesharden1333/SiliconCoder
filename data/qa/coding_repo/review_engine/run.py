"""Streaming open-category verifier, stdlib only. Existing snapshot is read-only."""
import argparse,collections,concurrent.futures,datetime,hashlib,json,os,pathlib,threading,time,urllib.request,urllib.error
try:
 from .contract import STAGES,SAMPLING,digest,input_errors,bundle,schema,validate,aggregate,materialize_offsets
 from .prompts.prompts import prompt
except ImportError:
 from contract import STAGES,SAMPLING,digest,input_errors,bundle,schema,validate,aggregate,materialize_offsets
 from prompts.prompts import prompt
import sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[2]))
from coding_repo import usage as accounting
ROOT=pathlib.Path(__file__).resolve().parent
LOCK=threading.Lock();ACTIVE={}
def read(p):return json.loads(pathlib.Path(p).read_text(encoding='utf-8-sig'))
def save(p,v):
 p=pathlib.Path(p);p.parent.mkdir(parents=True,exist_ok=True);tmp=p.with_name(p.name+'.'+str(threading.get_ident())+'.tmp');tmp.write_text(json.dumps(v,ensure_ascii=False,indent=2),encoding='utf-8');os.replace(tmp,p)
def now():return datetime.datetime.now(datetime.timezone.utc).isoformat()
def fetch_models(base,key):
 req=urllib.request.Request(base.rstrip('/')+'/models',headers={'Authorization':'Bearer '+key})
 with urllib.request.urlopen(req,timeout=45) as r:return json.load(r)
def request_body(item,stage,model,effort,max_tokens):
 return {'model':model,'messages':[{'role':'system','content':prompt(stage,item.get('task',{}).get('software'))},{'role':'user','content':json.dumps(bundle(item,stage),ensure_ascii=False)}],**SAMPLING,'chat_template_kwargs':{'enable_thinking':True,**({'reasoning_effort':effort} if effort!='default' else {})},'max_tokens':max_tokens,'stream':True,'stream_options':{'include_usage':True},'response_format':{'type':'json_schema','json_schema':{'name':'open_qa_'+stage,'strict':True,'schema':schema(stage)}}}
def task_fingerprint(item,body,deployment,code):return digest({'input':item,'request':body,'deployment':deployment,'implementation':code})
def reusable(record,fp,item,stage):
 if not isinstance(record,dict) or record.get('fingerprint')!=fp or record.get('status')!='valid' or record.get('finish_reason')!='stop':return False
 try:return record.get('review_sha256')==digest(record['review']) and not validate(record['review'],bundle(item,stage),stage)
 except (ValueError,TypeError,KeyError,AttributeError):return False

def streamed_call(url,key,body,folder,timeout,identity):
 start=time.monotonic();content=[];reasoning=[];finish=None;usage=None;model=None;first_token=None;first_content=None;last_write=start;events=0
 receipt=accounting.start(folder,body["model"],url, "rereview" if "rereview" in pathlib.Path(folder).parts else "review",identity,folder/"response.json")
 req=urllib.request.Request(url.rstrip('/')+'/chat/completions',data=json.dumps(body,ensure_ascii=False).encode(),headers={'Content-Type':'application/json','Authorization':'Bearer '+key})
 try:
  with urllib.request.urlopen(req,timeout=timeout) as response:
   for line in response:
    elapsed=time.monotonic()-start
    if elapsed>timeout:raise TimeoutError('wall_timeout')
    if not line.startswith(b'data:'):continue
    raw=line[5:].strip()
    if raw==b'[DONE]':break
    if not raw:continue
    part=json.loads(raw);events+=1
    if part.get('error'):raise ValueError('upstream_error:'+str(part['error'])[:300])
    if part.get('model'):model=part['model']
    if part.get('usage'):usage=part['usage']
    if part.get('choices'):
     ch=part['choices'][0];delta=ch.get('delta',{});a=delta.get('content') or '';r=delta.get('reasoning_content') or delta.get('reasoning') or ''
     if isinstance(a,str) and a:
      content.append(a)
      if first_content is None:first_content=elapsed
     if isinstance(r,str) and r:reasoning.append(r)
     if (a or r) and first_token is None:first_token=elapsed
     if ch.get('finish_reason'):finish=ch['finish_reason']
    if time.monotonic()-last_write>=10:
     save(folder/'partial.json',{'content':''.join(content),'reasoning':''.join(reasoning),'seconds':elapsed,'finish_reason':finish,'usage':usage});last_write=time.monotonic()
     with LOCK:ACTIVE[identity].update(seconds=elapsed,content_chars=sum(map(len,content)),reasoning_chars=sum(map(len,reasoning)))
 except BaseException as exc:
  accounting.finish(receipt,usage,finish,type(exc).__name__)
  failure=type(exc).__name__+': '+str(exc)[:600]
  if isinstance(exc,urllib.error.HTTPError):
   try:failure+=' '+exc.read(1500).decode('utf-8','replace')
   except OSError:pass
  save(folder/'response.json',{'content':''.join(content),'reasoning':''.join(reasoning),'finish_reason':finish,'usage':usage,'model':model,'seconds':time.monotonic()-start,'ttft_any_s':first_token,'ttft_content_s':first_content,'error':failure,'stream_events':events});raise
 accounting.finish(receipt,usage,finish, 'non_stop_finish' if finish!='stop' else None)
 result={'content':''.join(content),'reasoning':''.join(reasoning),'finish_reason':finish,'usage':usage,'model':model,'seconds':time.monotonic()-start,'ttft_any_s':first_token,'ttft_content_s':first_content,'stream_events':events};save(folder/'response.json',result);return result

def work(item,stage,args,deployment,code,key):
 identity=item['entry']['key']+'/'+stage;body=request_body(item,stage,args.model,args.effort,args.max_tokens);fp=task_fingerprint(item,body,deployment,code);folder=pathlib.Path(args.out)/'stages'/item['entry']['key']/stage/fp;resultpath=folder/'result.json'
 if resultpath.exists():
  previous=read(resultpath)
  if reusable(previous,fp,item,stage):return {**previous,'cache_reused':True}
 existing=list(folder.glob('attempt-*/result.json'));completed_attempts=max([int(p.name.split('-')[1]) for p in folder.glob('attempt-*') if p.is_dir()] or [0])
 if completed_attempts>=args.attempts:
  prior=read(resultpath) if resultpath.exists() else read(sorted(existing)[-1]) if existing else {'key':item['entry']['key'],'stage':stage,'status':'interrupted_retry_exhausted','fingerprint':fp};return {**prior,'cache_reused':False,'retry_exhausted':True}
 with LOCK:ACTIVE[identity]={'started_at':now(),'seconds':0,'stage':stage,'key':item['entry']['key']}
 try:
  result={}
  for attempt in range(completed_attempts+1,args.attempts+1):
   callfolder=folder/('attempt-'+str(attempt).zfill(3))
   # A process crash can leave an unfinished request. Never overwrite its receipts.
   if callfolder.exists():callfolder=folder/('attempt-'+str(attempt).zfill(3)+'-interrupted-'+str(time.time_ns()))
   save(callfolder/'request.json',body);start=time.monotonic()
   result={'key':item['entry']['key'],'stage':stage,'fingerprint':fp,'input_sha256':digest(item),'request_sha256':digest(body),'deployment_sha256':digest(deployment),'model':args.model,'effort':args.effort,'attempt':attempt,'call_path':str(callfolder.relative_to(pathlib.Path(args.out))),'cache_reused':False,'started_at':now()}
   try:
    response=streamed_call(args.target_url,key,body,callfolder,args.timeout,identity);result.update({k:response.get(k) for k in ('finish_reason','usage','seconds','ttft_any_s','ttft_content_s')});result['response_sha256']=digest(response);result['returned_model']=response['model']
    if response['finish_reason']!='stop':raise ValueError('non_stop_finish:'+str(response['finish_reason']))
    if response['model']!=args.model:raise ValueError('returned_model_mismatch')
    # Strict schema mode: no fence stripping, text repair, or silent null filling.
    review=materialize_offsets(json.loads(response['content']),bundle(item,stage));errors=validate(review,bundle(item,stage),stage);result.update(status='invalid_review' if errors else 'valid',review=review,review_sha256=digest(review),validation_errors=errors)
   except Exception as exc:result.update(status='review_error',error=type(exc).__name__+': '+str(exc)[:600],seconds=time.monotonic()-start)
   save(callfolder/'result.json',result);save(resultpath,result)
   if result['status']=='valid':break
   if args.stop_file and pathlib.Path(args.stop_file).exists():break
  result['retry_exhausted']=result.get('status')!='valid' and result.get('attempt',0)>=args.attempts
  save(resultpath,result);return result
 finally:
  with LOCK:ACTIVE.pop(identity,None)

def snapshot_inputs(args):
 root=pathlib.Path(args.snapshot).resolve();root=root.parent if root.is_file() else root;manifest=read(root/'manifest.json') if (root/'manifest.json').exists() else {};chosen=set(read(args.keys_json)) if args.keys_json else None;items=[];holds=[]
 for path in sorted((root/'inputs').glob('*.json')):
  item=read(path);key=item['entry']['key']
  if chosen is not None and key not in chosen:continue
  if not isinstance(key,str) or not key or key=='complete' or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in key):raise ValueError('Unsafe key')
  expected=manifest.get('files',{}).get(str(path.relative_to(root)).replace('\\','/'))
  if expected and hashlib.sha256(path.read_bytes()).hexdigest()!=expected:raise ValueError('Snapshot file changed: '+key)
  errors=input_errors(item);record={'key':key,'input_sha256':digest(item),'source_file':str(path),'errors':errors,'acceptance_hold':bool(item.get('acceptance_hold')),'unresolved_latest_repair':bool(item.get('unresolved_latest_repair')),'model_eligible':item.get('model_eligible') is not False and not [e for e in errors if e not in ('candidate_evidence_unverified','task_type_mismatch')]}
  if item.get('task',{}).get('software')=='yosys':
   record['model_eligible']=not errors and not any(item.get(f) for f in ('acceptance_hold','unresolved_latest_repair','schema_errors')) and item.get('model_eligible') is not False
  save(pathlib.Path(args.out)/'inputs'/(key+'.json'),item)
  holds.append(record)
  if record['model_eligible']:items.append(item)
  if args.limit and len(items)>=args.limit:break
 if chosen and (chosen-{r['key'] for r in holds}):raise ValueError('Requested keys absent from snapshot')
 if len({r['key'] for r in holds})!=len(holds):raise ValueError('Duplicate snapshot keys')
 return items,holds,manifest

def main():
 p=argparse.ArgumentParser();p.add_argument('--snapshot',required=True);p.add_argument('--out',required=True);p.add_argument('--target-url',required=True);p.add_argument('--key-file',required=True);p.add_argument('--model');p.add_argument('--effort',choices=('default','low','medium','xhigh'),default='default');p.add_argument('--workers',type=int,default=256);p.add_argument('--limit',type=int,default=0);p.add_argument('--keys-json');p.add_argument('--stages',default=','.join(STAGES));p.add_argument('--max-tokens',type=int,default=32768);p.add_argument('--timeout',type=int,default=1800);p.add_argument('--attempts',type=int,default=2);p.add_argument('--stop-file');p.add_argument('--deployment-json');p.add_argument('--deployment-revision',default='unspecified');p.add_argument('--server-thinking-cap',type=int,default=16384);p.add_argument('--dry-run',action='store_true');args=p.parse_args()
 if min(args.workers,args.max_tokens,args.timeout,args.attempts)<=0 or args.limit<0:raise ValueError('Invalid positive argument')
 args.target_url=args.target_url.rstrip('/');args.out=str(pathlib.Path(args.out).resolve());source=pathlib.Path(args.snapshot).resolve();source=source.parent if source.is_file() else source;out=pathlib.Path(args.out)
 if source==out or source in out.parents or out in source.parents:raise ValueError('Use a separate output tree')
 stages=tuple({'qa':'answer','evidence_contract':'evidence'}.get(s,s) for s in args.stages.split(','))
 if not stages or len(set(stages))!=len(stages) or set(stages)-set(STAGES):raise ValueError('Invalid stages')
 if (out/'manifest.json').exists():
  previous=read(out/'manifest.json');current=read(source/'manifest.json') if (source/'manifest.json').exists() else {}
  if previous.get('snapshot_sha256')!=digest(current) or previous.get('effort')!=args.effort:raise ValueError('Snapshot/effort lane mismatch before input writes')
 items,records,snapmanifest=snapshot_inputs(args);deployment=read(args.deployment_json) if args.deployment_json else {};deployment.update(target_url=args.target_url,revision=args.deployment_revision,server_thinking_cap=args.server_thinking_cap)
 code={str(f.relative_to(ROOT)):hashlib.sha256(f.read_bytes()).hexdigest() for f in ROOT.rglob('*') if f.suffix in ('.py','.txt')}
 if not args.model and args.dry_run:args.model='UNRESOLVED_DRY_RUN'
 key=''
 if not args.dry_run:
  key=pathlib.Path(args.key_file).read_text(encoding='utf-8').strip();models=fetch_models(args.target_url,key);save(out/'models.json',models);ids=[m['id'] for m in models['data']]
  if not args.model:
   if len(ids)!=1:raise ValueError('Specify --model when endpoint lists multiple IDs')
   args.model=ids[0]
  if args.model not in ids:raise ValueError('Requested model absent')
 manifest={'engine':'open-qa-v2','created_at':now(),'snapshot_sha256':digest(snapmanifest),'selected_inputs':records,'effort':args.effort,'model':args.model,'deployment':deployment,'code_sha256':code,'sampling':SAMPLING,'max_tokens':args.max_tokens,'workers':args.workers,'stages':stages,'attempts':args.attempts,'execution_status':'execution_unvalidated','visibility':'Q only / QA only / QA plus private verified span facts','model_eligible_selected':len(items),'excluded_selected':len(records)-len(items)}
 compatibility=digest({k:manifest[k] for k in ('snapshot_sha256','effort','model','deployment')})
 if (out/'manifest.json').exists() and read(out/'manifest.json').get('compatibility_sha256')!=compatibility:raise ValueError('Output lane incompatible; choose a new directory')
 manifest['compatibility_sha256']=compatibility;save(out/'manifest.json',manifest);save(out/'manifests'/(str(time.time_ns())+'.json'),manifest);save(out/'input_status.json',records)
 save(out/'aggregates'/'complete.json',{'status':'planned' if args.dry_run else 'running','expected_snapshot_count':snapmanifest.get('count'),'selection_count':len(records),'records':0})
 if args.dry_run:print(json.dumps({'eligible':len(items),'excluded':len(records)-len(items),'planned_requests':len(items)*len(stages),'network_calls':0}));return
 jobs=iter((item,stage) for item in items for stage in stages);bykey=collections.defaultdict(dict);results=[];start=time.monotonic();last_progress=start-10;draining=False;exhausted=False
 with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
  pending={}
  while pending or not exhausted:
   draining=draining or bool(args.stop_file and pathlib.Path(args.stop_file).exists())
   while not draining and len(pending)<args.workers and not exhausted:
    try:item,stage=next(jobs)
    except StopIteration:exhausted=True;break
    future=pool.submit(work,item,stage,args,deployment,code,key);pending[future]=(item,stage)
   if draining:exhausted=True
   ready,_=concurrent.futures.wait(pending,timeout=10,return_when=concurrent.futures.FIRST_COMPLETED) if pending else (set(),set())
   for future in ready:
    item,stage=pending.pop(future)
    try:result=future.result()
    except Exception as exc:result={'key':item['entry']['key'],'stage':stage,'status':'worker_error','error':type(exc).__name__+': '+str(exc)[:500]}
    results.append(result);bykey[item['entry']['key']][stage]=result;save(out/'latest'/item['entry']['key']/(stage+'.json'),result)
   if time.monotonic()-last_progress>=10 or (exhausted and not pending):
    with LOCK:active=dict(ACTIVE)
    progress={'time':now(),'completed_stages':len(results),'total_stages':len(items)*len(stages),'active_requests':len(active),'pending_workers':len(pending),'seconds':time.monotonic()-start,'draining':draining,'statuses':dict(collections.Counter(r['status'] for r in results)),'cache_reused':sum(r.get('cache_reused',False) for r in results)};save(out/'progress.json',progress);save(out/'active.json',active)
    print(json.dumps(progress),flush=True)
    last_progress=time.monotonic()
 for item in items:
  for stage in STAGES:
   if stage in bykey[item['entry']['key']]:continue
   saved=out/'latest'/item['entry']['key']/(stage+'.json')
   if saved.exists():
    prior=read(saved);expected=task_fingerprint(item,request_body(item,stage,args.model,args.effort,args.max_tokens),deployment,code)
    if reusable(prior,expected,item,stage):bykey[item['entry']['key']][stage]=prior

 rows=[]
 eligible_bykey={item['entry']['key']:item for item in items}
 for record in records:
  item=eligible_bykey.get(record['key']) or read(out/'inputs'/(record['key']+'.json'));decision=aggregate(item,bykey[item['entry']['key']])
  row={'key':item['entry']['key'],'status':decision['status'],'entry':item['entry'],'input_sha256':digest(item),'decision':decision,'stage_results':bykey[item['entry']['key']]}
  rows.append(row);save(out/'aggregates'/(record['key']+'.json'),row)
 save(out/'reviews.json',rows);save(out/'summary.json',{'completed_at':now(),'rows':len(rows),'excluded_input_rows':len(records)-len(items),'decisions':dict(collections.Counter(r['status'] for r in rows)),'draining':draining,'execution_status':'execution_unvalidated','release_authorized':False})
 (out/'reviews.jsonl').write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in rows),encoding='utf-8')
 full=not draining and len(records)==snapmanifest.get('count') and set(stages)==set(STAGES)
 save(out/'aggregates'/'complete.json',{'status':'complete' if full else 'drained' if draining else 'partial_complete','records':len(rows),'expected_snapshot_count':snapmanifest.get('count'),'selection_count':len(records),'snapshot_manifest_sha256':hashlib.sha256((source/'manifest.json').read_bytes()).hexdigest(),'snapshot_manifest_canonical_sha256':digest(snapmanifest),'terminal_stages':len(results),'model_eligible':len(items),'excluded':len(records)-len(items),'execution_status':'execution_unvalidated','completed_at':now()})
if __name__=='__main__':
 main()
 from scripts.report_yosys_usage import report
 report(pathlib.Path(sys.argv[sys.argv.index('--out')+1]))
