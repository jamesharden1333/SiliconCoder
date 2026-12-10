"""Summarize all saved calls, including retries; never infer missing token usage."""
import argparse, collections, json, time
from pathlib import Path

def report(root):
    root = Path(root); receipts=[]; legacy=[]
    for base, dirs, files in __import__('os').walk(root):
        if 'inputs' in dirs: dirs.remove('inputs')
        if 'snapshot' in dirs: dirs.remove('snapshot')
        for name in files:
            f=Path(base)/name
            if f.parent.name=='usage_attempts' and name.endswith('.json'): receipts.append(f)
            elif name=='response.json' or name.endswith('.response.json'): legacy.append(f)
    calls=[json.loads(f.read_text()) for f in receipts]
    covered={c['response_path'] for c in calls}
    for f in legacy:
        if str(f.resolve()) in covered: continue
        try: d=json.loads(f.read_text())
        except (ValueError,OSError): continue
        parts=f.relative_to(root).parts
        stage='rereview' if 'rereview' in parts else 'review' if 'review' in parts else 'repair' if 'repair' in parts else 'generation'
        calls.append(dict(model=d.get('model') or ('kimi-k3' if stage in ('generation','repair') else 'Qwen/Qwen3.8-27B'),provider='historical_unknown',stage=stage,usage=d.get('usage'),seconds=d.get('seconds'),status='historical',finish_reason=d.get('finish_reason')))
    groups={}
    for c in calls:
        key=' / '.join(str(c.get(k,'unknown')) for k in ('model','provider','stage'))
        g=groups.setdefault(key,dict(calls=0,usage_available=0,usage_missing=0,prompt_tokens=0,completion_tokens=0,total_tokens=0,reasoning_tokens=0,request_seconds=0,unfinished=0))
        g['calls']+=1;g['request_seconds']+=c.get('seconds') or 0;g['unfinished']+=c.get('status')=='started'
        u=c.get('usage')
        if not isinstance(u,dict) or not u: g['usage_missing']+=1;continue
        g['usage_available']+=1
        for k in ('prompt_tokens','completion_tokens','total_tokens'):g[k]+=u.get(k) or 0
        g['reasoning_tokens']+=u.get('reasoning_tokens') or (u.get('completion_tokens_details') or {}).get('reasoning_tokens') or 0
    events=root/'controller/events.jsonl';wall=None
    if events.exists():
        starts=[]
        for line in events.open():
            try:d=json.loads(line)
            except ValueError:continue
            if d.get('event')=='started':starts.append(d['time'])
        end=time.time();done=root/'controller/complete.json'
        if done.exists():end=json.loads(done.read_text())['time']
        if starts:wall=end-min(starts)
    result=dict(updated_at=time.time(),groups=groups,experiment_wall_seconds=wall,
                monetary_cost=None,notes=['Missing tokens are unknown, not zero. Historical overwritten retries cannot be recovered.','Reasoning tokens are part of completion tokens, not added again.','Request seconds overlap under concurrency; wall time is separate.','Monetary cost requires provider prices, cache rates, and deployed GPU cost.'])
    (root/'usage_summary.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
    lines=['# 模型用量与耗时','', '| 模型 / provider / 阶段 | 调用记录 | usage缺失 | 输入tokens | 输出tokens | 累计请求秒 |','|---|---:|---:|---:|---:|---:|']
    for k,g in groups.items():lines.append(f"| {k} | {g['calls']} | {g['usage_missing']} | {g['prompt_tokens']} | {g['completion_tokens']} | {g['request_seconds']:.1f} |")
    lines+=['',f'实验墙钟秒数（控制器首次启动至完成或当前）：{wall}', '', 'token 数为已知部分；缺失值不作零消耗。历史被覆盖的重试无法恢复。累计请求时间存在并发重叠，不能当作实验实际用时。金额待配置各模型价格及部署 GPU 成本。']
    (root/'usage_summary.md').write_text('\n'.join(lines));return result

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--run',type=Path,required=True);a=p.parse_args();r=report(a.run)
    print(json.dumps({'groups':len(r['groups']),'wall_seconds':r['experiment_wall_seconds']}))
