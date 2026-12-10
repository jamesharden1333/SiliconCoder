"""Start and stop the model replicas used for repair generation."""
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import signal
import socket
import shutil
import subprocess
import time
import urllib.request

import review as review

ROOT=Path(__file__).resolve().parent
MODEL=os.environ.get('MODEL_DIR', './model')
NAME=os.environ.get('SERVED_MODEL_NAME', 'siliconcoder')


def save(name,value):review.save(ROOT/name,value)


def read(name):return review.read(ROOT/name)


def now():return datetime.now(timezone.utc).isoformat()


def http(url,body=None,timeout=30):
    req=urllib.request.Request(url,data=json.dumps(body).encode() if body is not None else None,
        headers={'Content-Type':'application/json'})
    return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=timeout)


def start_servers():
    config=read('config.json')
    if (ROOT/'servers.json').exists():raise RuntimeError('Server launch already recorded')
    check=subprocess.run(['nvidia-smi','--query-compute-apps=pid','--format=csv,noheader'],capture_output=True,text=True,check=True)
    if check.stdout.strip():raise RuntimeError('GPU compute processes appeared; refusing to share without checking')
    # The caller owns the ordinary-user GPU processes. No cluster resources are modified.
    servers=[];processes={}
    for index in range(config['replicas']):
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
            sock.bind(('127.0.0.1',config['base_port']+index))
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
            sock.bind(('127.0.0.1',config.get('nccl_base_port',18650)+index))
    def await_ready(targets):
        deadline=time.monotonic()+1800
        while time.monotonic()<deadline:
            healthy=[]
            for server in targets:
                if processes[server['index']].poll() is not None:
                    raise RuntimeError(f"Replica {server['index']} exited; inspect server log")
                try:
                    with http(server['base_url']+'/models',timeout=3) as response:models=json.load(response)
                    if NAME in [v['id'] for v in models['data']]:healthy.append(server['index'])
                except (OSError,ValueError):pass
            save('service_status.json',{'at':now(),'state':'ready' if len(healthy)==config['replicas'] else 'starting',
                'ready':healthy,'replicas':config['replicas']})
            if len(healthy)==len(targets):return
            time.sleep(10)
        raise RuntimeError('Inference services did not become ready within 30 minutes')
    for index in range(config['replicas']):
        port=config['base_port']+index;env=os.environ.copy()
        runtime=Path(config['runtime_python']).parent.parent
        cuda_home=runtime/'lib/python3.10/site-packages/nvidia/cu13'
        env['CUDA_HOME']=str(cuda_home)
        env['PATH']=os.pathsep.join([str(runtime/'bin'),str(cuda_home/'bin'),env.get('PATH','')])
        if not shutil.which('ninja',path=env['PATH']):raise RuntimeError('Missing ninja in inference runtime PATH')
        if not shutil.which('nvcc',path=env['PATH']):raise RuntimeError('Missing CUDA compiler in inference runtime PATH')
        tp=config.get('tensor_parallel',1)
        env.update(CUDA_VISIBLE_DEVICES=','.join(str(index*tp+i) for i in range(tp)),OMP_NUM_THREADS='4',TOKENIZERS_PARALLELISM='false',
            PYTHONHASHSEED='42',SGLANG_ALLOW_EMBEDDED_TOKENIZER_MISMATCH='1',
            TRITON_CACHE_DIR=f'/tmp/{NAME}-triton-{index}',
            TORCHINDUCTOR_CACHE_DIR=f'/tmp/{NAME}-inductor-{index}')
        command=[config['runtime_python'],'-m','sglang.launch_server','--model-path',MODEL,
            '--served-model-name',NAME,'--host','127.0.0.1','--port',str(port),'--tp',str(tp),
            '--nccl-port',str(config.get('nccl_base_port',18650)+index),
            '--dtype','bfloat16','--context-length',str(config['context_length']),
            '--mem-fraction-static','0.85','--max-running-requests',str(config['inference_workers_per_replica']),
            '--cuda-graph-max-bs',str(config['inference_workers_per_replica']),
            '--chunked-prefill-size','4096','--reasoning-parser','qwen3','--random-seed','42']
        command.extend(['--sampling-backend',config.get('sampling_backend','pytorch'),
            '--enforce-disable-flashinfer-allreduce-fusion'])
        with (ROOT/f'server-{index}.log').open('x') as log:
            process=subprocess.Popen(command,env=env,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
        servers.append({'index':index,'pid':process.pid,'port':port,'base_url':f'http://127.0.0.1:{port}/v1','command':command})
        processes[index]=process
        save('servers.json',{'at':now(),'model':NAME,'replicas':servers})
        if index==0 and config.get('first_replica_preflight',True):await_ready(servers)
    await_ready(servers)
    return servers


def stop_servers():
    if not (ROOT/'servers.json').exists():return
    stopped=[]
    for server in read('servers.json')['replicas']:
        pid=server['pid'];proc=Path('/proc')/str(pid)
        try:
            command=(proc/'cmdline').read_bytes().replace(b'\0',b' ').decode()
            if proc.stat().st_uid!=os.getuid() or NAME not in command or 'sglang.launch_server' not in command:continue
            os.killpg(pid,signal.SIGTERM);stopped.append(pid)
        except (FileNotFoundError,ProcessLookupError):pass
    save('servers_stop.json',{'at':now(),'terminated_owned_process_groups':stopped})
