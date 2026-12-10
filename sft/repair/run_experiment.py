"""Reference-assisted R1, native Qwen open-think continuation, independent Answer review."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
import hashlib
import json
import os
from pathlib import Path
import threading
import time
import urllib.request
import review
import review_contract as contract
import server_library as servers

ROOT=Path(__file__).resolve().parent
FIELDS={'error_fragment','violated_requirement','diagnosis','static_counterexample','repair_direction','reflection_text'}
TOKENIZER=None
TOKEN_LOCK=threading.Lock()
PHASE='initializing'
ACTIVE=Counter()
LOCK=threading.Lock()
SNAPSHOT_LOCK=threading.Lock()

def digest(s):return hashlib.sha256(s.encode()).hexdigest()
def save(name,value):review.save(ROOT/name,value)
def read(name):return review.read(ROOT/name)

def frozen():
    manifest=read('manifest.json')
    for name,h in manifest['files'].items():
        if review.sha(ROOT/name)!=h:raise RuntimeError('Frozen file modified: '+name)
    config=read('config.json')
    for name,h in manifest['model_metadata'].items():
        if review.sha(Path(config['model_path'])/name)!=h:raise RuntimeError('Model metadata changed')
    data=read('selection.json')
    assert len(data)==config['expected_samples'] and len({r['sample_id'] for r in data})==len(data)
    for row in data:
        if review.sha(ROOT/'samples'/row['sample_id']/'source.json')!=row['source_input_sha256']:
            raise RuntimeError('Source modified: '+row['sample_id'])
        for name,h in row.get('reused_files',{}).items():
            if review.sha(ROOT/'samples'/row['sample_id']/name)!=h:
                raise RuntimeError('Reused artifact modified: '+row['sample_id']+'/'+name)
    return data,config

def init_tokenizer(config):
    global TOKENIZER
    from transformers import AutoTokenizer
    TOKENIZER=AutoTokenizer.from_pretrained(config['model_path'],local_files_only=True)
    ids={s:TOKENIZER.encode(s,add_special_tokens=False) for s in ['<think>','</think>','<|im_start|>','<|im_end|>']}
    assert all(len(x)==1 for x in ids.values())
    g=review.read(Path(config['model_path'])/'generation_config.json')
    save('tokenizer_audit.json',{'at':review.now(),'class':type(TOKENIZER).__name__,
        'special_tokens':ids,'stop_token_ids':g['eos_token_id'],'effort':config['reasoning_effort']})

def prompt_ids(messages,config):
    with TOKEN_LOCK:
        # Use placeholders to preserve source whitespace instead of template trim().
        replacements={};template_messages=[]
        for i,m in enumerate(messages):
            marker=f'__REPAIR_CONTENT_{i}__'
            assert all(marker not in x['content'] for x in messages)
            replacements[marker]=m['content'];template_messages.append({'role':m['role'],'content':marker})
        text=TOKENIZER.apply_chat_template(template_messages,tokenize=False,add_generation_prompt=True,
            enable_thinking=True,reasoning_effort=config['reasoning_effort'])
        for marker,content in replacements.items():
            assert text.count(marker)==1;text=text.replace(marker,content)
        assert text.endswith('<|im_start|>assistant\n<think>\n')
        return text,TOKENIZER.encode(text,add_special_tokens=False)

def encode(text):
    with TOKEN_LOCK:return TOKENIZER.encode(text,add_special_tokens=False)

def decode(ids):
    with TOKEN_LOCK:return TOKENIZER.decode(ids,skip_special_tokens=False,clean_up_tokenization_spaces=False)

def get_json(url,body=None,timeout=30):
    request=urllib.request.Request(url,data=json.dumps(body).encode() if body is not None else None,
        headers={'Content-Type':'application/json'})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request,timeout=timeout) as response:
        return json.load(response)

def model_call(row,replica,stage,text,ids,max_tokens,config):
    d=ROOT/'samples'/row['sample_id']/stage;d.mkdir(exist_ok=True)
    if (d/'request.json').exists():raise RuntimeError('Request already exists; refusing implicit resampling')
    assert decode(ids)==text
    effective_tokens=min(max_tokens,config['context_length']-len(ids)-64)
    if effective_tokens<1024:
        raise ValueError(f'Context overflow: {len(ids)} leaves {effective_tokens} tokens; no input truncation')
    stops=read('tokenizer_audit.json')['stop_token_ids']
    body={'input_ids':ids,'stream':False,'rid':ROOT.name+'-'+row['sample_id']+'-'+stage,
        'sampling_params':{'temperature':config['temperature'],'top_p':config['top_p'],
            'top_k':config['top_k'],'min_p':0.0,'presence_penalty':0.0,'repetition_penalty':1.0,
            'max_new_tokens':effective_tokens,'sampling_seed':row['seed'],
            'stop_token_ids':stops,'skip_special_tokens':False,'spaces_between_special_tokens':False,'no_stop_trim':True}}
    (d/'rendered_prefix.txt').write_text(text)
    review.save(d/'input_ids.json',ids)
    review.save(d/'request.json',{'at':review.now(),'body':body,'endpoint':replica['base_url'].removesuffix('/v1')+'/generate',
        'checkpoint':config['model_path'],'prefix_sha256':digest(text),'prompt_tokens':len(ids),
        'requested_new_tokens':max_tokens,'effective_new_tokens':effective_tokens,'input_truncated':False})
    raw=get_json(replica['base_url'].removesuffix('/v1')+'/generate',body,3600)
    review.save(d/'raw.json',raw)
    output_ids=raw.get('output_ids')
    if not isinstance(output_ids,list) or not output_ids:raise ValueError('No native output token IDs')
    output=decode(output_ids)
    if output!=raw.get('text'):raise ValueError('Native text and token IDs disagree')
    finish=raw.get('meta_info',{}).get('finish_reason',{})
    if finish.get('type')!='stop':raise ValueError('Incomplete output: '+str(finish))
    close=read('tokenizer_audit.json')['special_tokens']['</think>'][0]
    if output_ids.count(close)!=1:raise ValueError('Expected one native thinking boundary')
    cut=output_ids.index(close);tail=output_ids[cut+1:]
    while tail and tail[-1] in stops:tail=tail[:-1]
    if any(x in stops for x in tail):raise ValueError('Unexpected internal message boundary')
    thought=decode(output_ids[:cut]);answer=decode(tail)
    if not answer.strip():raise ValueError('Empty final content')
    review.save(d/'native_split.json',{'at':review.now(),'thinking':thought,'answer':answer,
        'output_token_ids_sha256':contract.fingerprint(output_ids),'boundary_index':cut,
        'finish_reason':finish,'meta_info':raw.get('meta_info',{}),'native_roundtrip_verified':True})
    return thought,answer

def reflection(row,replica,config):
    d=ROOT/'samples'/row['sample_id'];p=d/'reflection.json'
    if p.exists():return review.read(p)
    with LOCK:ACTIVE['reflection']+=1
    result={'sample_id':row['sample_id'],'status':'failed'};start=time.monotonic()
    try:
        source=review.read(d/'source.json')
        assert set(source)=={'question','previous_reasoning','previous_answer','reference_answer'}
        messages=[{'role':'system','content':(ROOT/'reflection_system.txt').read_text()},
            {'role':'user','content':json.dumps(source,ensure_ascii=False)}]
        text,ids=prompt_ids(messages,config)
        thought,answer=model_call(row,replica,'01_reflection',text,ids,config['reflection_max_tokens'],config)
        def unique(pairs):
            obj={}
            for k,v in pairs:
                if k in obj:raise ValueError('Duplicate reflection key')
                obj[k]=v
            return obj
        obj=json.loads(answer,object_pairs_hook=unique)
        if set(obj)!=FIELDS or not all(isinstance(v,str) for v in obj.values()):raise ValueError('Invalid reflection schema')
        r1=obj['reflection_text']
        if not r1.strip():raise ValueError('Empty R1')
        if any(x in r1 for x in ['<think>','</think>','<|im_start|>','<|im_end|>']):raise ValueError('R1 contains structure tokens')
        quote=obj['error_fragment'];quote_valid=not quote or quote in source['previous_reasoning'] or quote in source['previous_answer']
        (d/'R1.txt').write_text(r1)
        result.update(status='complete',reflection=obj,R1_sha256=digest(r1),exact_error_quote_valid=quote_valid,
            reference_assisted=True,judge_feedback_supplied=False,reference_sha256=row['reference_sha256'])
    except Exception as exc:result['error']=str(exc)[:1800]
    finally:
        result.update(at=review.now(),elapsed_seconds=round(time.monotonic()-start,2));review.save(p,result)
        with LOCK:ACTIVE['reflection']-=1
    return result

def continuation(row,replica,config):
    d=ROOT/'samples'/row['sample_id'];p=d/'continuation.json'
    if p.exists():return review.read(p)
    with LOCK:ACTIVE['continuation']+=1
    result={'sample_id':row['sample_id'],'status':'failed'};start=time.monotonic()
    try:
        r=review.read(d/'reflection.json')
        if r['status']!='complete':raise ValueError('R1 unavailable')
        source=review.read(d/'source.json');r1=(d/'R1.txt').read_text()
        assert digest(r1)==r['R1_sha256']
        t0=source['previous_reasoning']
        if any(tag in t0 for tag in ['<think>','</think>','<|im_start|>','<|im_end|>']):raise ValueError('T0 contains structural tokens')
        base,_=prompt_ids([{'role':'system','content':(ROOT/'continuation_system.txt').read_text()},
            {'role':'user','content':source['question']}],config)
        text=base+t0+'\n\n'+r1+'\n\n';ids=encode(text)
        review.save(d/'continuation_binding.json',{'at':review.now(),'user_equals_Q':True,
            'reference_directly_supplied':False,'reference_information_via_R1':True,
            'standalone_A0_supplied':False,'judge_feedback_supplied':False,
            'T0_sha256':digest(t0),'R1_sha256':digest(r1),'prefix_sha256':digest(text),
            'format_system_prompt_sha256':review.sha(ROOT/'continuation_system.txt'),
            'native_think_open':True,'prompt_tokens':len(ids),'effort':config['reasoning_effort']})
        t1,a1=model_call(row,replica,'02_continuation',text,ids,config['continuation_max_tokens'],config)
        if not t1.strip():raise ValueError('Empty native T1; not a full CoT training example')
        cot=t0+'\n\n'+r1+'\n\n'+t1
        native=contract.fingerprint({'cot':cot,'answer_content':a1})
        payload={'bench':row['bench'],'question':source['question'],'answer':a1}
        contract.validate_payload(payload);review.save(d/'input.json',payload)
        result.update(status='complete',T1=t1,A1=a1,cot=cot,native_pair_sha256=native,
            input_sha256=review.sha(d/'input.json'),answer_equals_A0=a1==source['previous_answer'],
            reference_assisted=True,execution_verified=False)
    except Exception as exc:result['error']=str(exc)[:1800]
    finally:
        result.update(at=review.now(),elapsed_seconds=round(time.monotonic()-start,2));review.save(p,result)
        with LOCK:ACTIVE['continuation']-=1
    return result

def judge(row,config):
    d=ROOT/'samples'/row['sample_id'];receipt=d/'review.json'
    if receipt.exists():return review.read(receipt)
    gen=review.read(d/'continuation.json')
    if gen['status']!='complete':return {'status':'not_reviewable'}
    payload=review.read(d/'input.json');assert review.sha(d/'input.json')==gen['input_sha256']
    body=contract.body_for(payload,config);t=review.transport()
    with LOCK:ACTIVE['review']+=1
    try:
        for attempt in range(1,config['review_attempts']+1):
            if attempt>1:time.sleep(min(30*(attempt-1),90))
            stage=d/'03_review'/f'attempt-{attempt:03d}';stage.mkdir(parents=True,exist_ok=True)
            if (stage/'receipt.json').exists():out=review.read(stage/'receipt.json')
            else:
                if (stage/'request.json').exists():raise RuntimeError('Ambiguous prior review request')
                review.save(stage/'request.json',{'at':review.now(),'body':body,'input_sha256':gen['input_sha256'],
                    'native_pair_sha256':gen['native_pair_sha256']})
                raw=None;out={'sample_id':row['sample_id'],'bench':row['bench'],'attempt':attempt,
                    'native_pair_sha256':gen['native_pair_sha256'],'input_sha256':gen['input_sha256'],
                    'scope':'answer_only','cot_reviewed':False,'execution_verified':False}
                try:
                    raw=t.post_responses_stream(config['provider'],body,stage/'events.sse');review.save(stage/'raw.json',raw)
                    if raw.get('model') not in config['provider']['accepted_models'] or raw.get('status')!='completed':
                        raise ValueError('Incomplete or wrong-model review response')
                    result=contract.validate(t.judge_text(raw,config['provider']['accepted_models']),payload)
                    out.update(status='completed',answer_verdict=result['verdict'],result=result,usage=raw.get('usage',{}))
                except Exception as exc:
                    out.update(status='review_infrastructure_failed' if raw is None or raw.get('status')!='completed' else 'review_contract_failed',
                        error=t.redact(str(exc))[:2000])
                out.update(at=review.now());review.save(stage/'receipt.json',out)
            if out['status']=='completed':break
        review.save(receipt,out);return out
    finally:
        with LOCK:ACTIVE['review']-=1

def _snapshot(data,state=None):
    counts={k:Counter() for k in ['reflection','continuation','review']};accepted=[]
    for row in data:
        d=ROOT/'samples'/row['sample_id']
        for kind in counts:
            p=d/(kind+'.json');r=review.read(p) if p.exists() else {'status':'pending'}
            counts[kind][r.get('answer_verdict') if kind=='review' and r['status']=='completed' else r['status']]+=1
        if (d/'review.json').exists():
            r=review.read(d/'review.json')
            if r.get('answer_verdict')=='pass':
                source=review.read(d/'source.json');g=review.read(d/'continuation.json')
                accepted.append({'sample_id':row['sample_id'],'messages':[{'role':'user','content':source['question']},
                    {'role':'assistant','content':'<think>\n'+g['cot']+'\n</think>\n\n'+g['A1']}]})
    with LOCK:active=dict(ACTIVE)
    result={'at':review.now(),'state':state or PHASE,'total':len(data),**{k:dict(v) for k,v in counts.items()},
        'active':active,'inference_concurrency':64,'review_concurrency':64,'answer_passed':len(accepted)}
    save('summary.json',result)
    review.jsonl(ROOT/'cot.swift.jsonl',[{'messages':r['messages']} for r in accepted])
    review.jsonl(ROOT/'cot.swift.index.jsonl',[{'line':i+1,'sample_id':r['sample_id']} for i,r in enumerate(accepted)])
    return result

def snapshot(data,state=None):
    with SNAPSHOT_LOCK:return _snapshot(data,state)

def main():
    global PHASE
    parser=argparse.ArgumentParser();parser.add_argument('mode',choices=['prepare_tokens','start','canary','full','status','stop']);args=parser.parse_args()
    data,config=frozen();servers.ROOT=ROOT;servers.NAME=config['served_model_name'];servers.MODEL=config['model_path']
    if args.mode=='status':print(json.dumps(snapshot(data),ensure_ascii=False));return
    if args.mode=='stop':servers.stop_servers();return
    lock=(ROOT/'runner.lock').open('a');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    os.umask(0o022)
    if args.mode=='start':
        if not (ROOT/'resource_allocation.json').exists():raise RuntimeError('No GPU allocation recorded')
        try:servers.start_servers()
        except Exception:
            servers.stop_servers();raise
        return
    init_tokenizer(config)
    if args.mode=='prepare_tokens':
        lengths=[]
        for row in data:
            source=read('samples/'+row['sample_id']+'/source.json')
            text,ids=prompt_ids([{'role':'system','content':(ROOT/'reflection_system.txt').read_text()},
                {'role':'user','content':json.dumps(source,ensure_ascii=False)}],config)
            base,bids=prompt_ids([{'role':'system','content':(ROOT/'continuation_system.txt').read_text()},
                {'role':'user','content':source['question']}],config)
            lengths.append({'sample_id':row['sample_id'],'reflection_prompt_tokens':len(ids),
                'reflection_fits':len(ids)+config['reflection_max_tokens']<=config['context_length'],
                'continuation_base_tokens':len(encode(base+source['previous_reasoning']+'\n\n'))})
        review.jsonl(ROOT/'token_lengths.jsonl',lengths)
        save('token_preflight.json',{'at':review.now(),'samples':len(lengths),'reflection_over_limit':sum(not r['reflection_fits'] for r in lengths),
            'max_reflection_prompt':max(r['reflection_prompt_tokens'] for r in lengths),
            'max_T0_prefix':max(r['continuation_base_tokens'] for r in lengths),'truncation':False})
        return
    service=read('servers.json')['replicas']
    for replica in service:
        models=get_json(replica['base_url']+'/models')
        assert config['served_model_name'] in [m['id'] for m in models['data']]
    review.load_key(config)
    if args.mode=='canary':
        selected=read('canary_selection.json')
    else:
        if not (ROOT/'canary_approved.json').exists():raise RuntimeError('Canary inspection not approved')
        selected=data
    PHASE=args.mode+'_reflection';snapshot(data)
    stop_monitor=threading.Event()
    def monitor():
        while not stop_monitor.wait(20):snapshot(data)
    threading.Thread(target=monitor,daemon=True).start()
    try:
        with ThreadPoolExecutor(max_workers=64) as pool:
            jobs=[pool.submit(reflection,row,service[i%len(service)],config) for i,row in enumerate(selected)]
            for job in as_completed(jobs):job.result()
        PHASE=args.mode+'_continuation';snapshot(data)
        with ThreadPoolExecutor(max_workers=64) as gp,ThreadPoolExecutor(max_workers=64) as jp:
            gjobs={gp.submit(continuation,row,service[i%len(service)],config):row for i,row in enumerate(selected)};jjobs=[]
            for job in as_completed(gjobs):
                result=job.result()
                if result['status']=='complete':jjobs.append(jp.submit(judge,gjobs[job],config))
            if args.mode=='full':servers.stop_servers()
            PHASE=args.mode+'_review';snapshot(data)
            for job in as_completed(jjobs):job.result()
        if args.mode=='canary':
            checks=[]
            for row in selected:
                d=ROOT/'samples'/row['sample_id']
                checks.append({'sample_id':row['sample_id'],'reflection':review.read(d/'reflection.json')['status'],
                    'continuation':review.read(d/'continuation.json')['status'],
                    'review':review.read(d/'review.json')['status'] if (d/'review.json').exists() else 'missing'})
            save('canary_result.json',{'at':review.now(),'checks':checks,'ready_for_manual_inspection':all(
                r['reflection']=='complete' and r['continuation']=='complete' and r['review']=='completed' for r in checks)})
        PHASE='canary_awaiting_inspection' if args.mode=='canary' else 'finished'
    except Exception as exc:
        PHASE='needs_attention';save('runner_error.json',{'at':review.now(),'error':str(exc)[:2000]})
        servers.stop_servers();raise
    finally:
        stop_monitor.set();print(json.dumps(snapshot(data),ensure_ascii=False),flush=True)
        if args.mode=='full':save('completion.json',read('summary.json'))

if __name__=='__main__':main()
