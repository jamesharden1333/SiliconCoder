"""Read-only 30-second status aggregation for the existing workflow queue."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import time


def read(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def rows(path):
    try:
        return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
    except (OSError, ValueError):
        return []


def write(path, content):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(content)
    tmp.replace(path)


def update(directory):
    queue = read(directory/'queue.json', {})
    result = {'updated_at': datetime.now(timezone.utc).isoformat(), 'refresh_seconds': 30,
              'queue_status': queue.get('status'), 'scheduler_error': queue.get('scheduler_error'), 'software': []}
    for entry in queue.get('entries', []):
        root = Path(entry['run_root'])
        state = read(root/'workflow_status.json', {})
        progress = read(root/'planning/progress.json', {})
        filtering = read(root/'filter_review_report.json', {})
        accepted = rows(root/'planning/accepted.jsonl')
        counts = dict(Counter(p.get('task_type') for p in accepted))
        errors = sorted(root.rglob('*.error.json'), key=lambda p: p.stat().st_mtime) if root.exists() else []
        successes = (len(list(root.rglob('*.response.json'))) +
                     sum(read(f, {}).get('engine') == 'codex' and 'response' in read(f, {})
                         for f in root.rglob('result.json'))) if root.exists() else 0
        status = entry['status']
        if status == 'completed' and errors and not successes:
            status = 'blocked_provider'
        result['software'].append(dict(
            software=entry['name'], status=status, stage=state.get('current_stage', 'not_started'),
            input_summaries=entry['input_summaries'], eligible=filtering.get('eligible'),
            excluded=filtering.get('excluded'), duplicates=filtering.get('duplicates'),
            routed=progress.get('routed', 0), accepted=len(accepted), counts=counts,
            pending_dependencies=len(rows(root/'planning/pending_dependencies.jsonl')),rejected=len(rows(root/'planning/rejected.jsonl')), successful_responses=successes,
            error_attempts=len(errors), latest_error=read(errors[-1], {}).get('message') if errors else None,
            pid=entry.get('pid'), run_root=str(root), error=entry.get('error'),
            behavioral_validation='not_run'))
    write(directory/'status.json', json.dumps(result, ensure_ascii=False, indent=2)+'\n')
    lines = ['# 全软件 Plan 实时状态', '', '更新时间（UTC）：'+result['updated_at'],
             '', '每 30 秒刷新。错误数为历史请求失败次数，可能已重试恢复；Plan 接受不等于行为验证通过。', '',
             '| 软件 | 状态 | 当前阶段 | 输入 | 筛选保留 | 路由 | 补全 | Debug | 模块 | 功能 | 待补依赖 | 拒绝 | 调用错误次数 |',
             '|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    for r in result['software']:
        c=r['counts']
        values=[r['software'],r['status'],r['stage'],r['input_summaries'],r['eligible'],r['routed'],
                c.get('code_completion',0),c.get('debug',0),c.get('module_implementation',0),
                c.get('feature_implementation',0),r['pending_dependencies'],r['rejected'],r['error_attempts']]
        lines.append('| '+' | '.join('—' if v is None else str(v) for v in values)+' |')
    lines += ['', '## 运行目录', '']
    lines += ['- '+r['software']+': `'+r['run_root']+'`' for r in result['software']]
    if result['scheduler_error']:
        lines += ['', '调度器错误：'+result['scheduler_error']]
    write(directory/'STATUS.md', '\n'.join(lines)+'\n')
    return queue.get('status') == 'finished'


if __name__ == '__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--queue',type=Path,required=True);parser.add_argument('--once',action='store_true')
    args=parser.parse_args()
    while True:
        done=update(args.queue)
        if args.once or done:
            break
        time.sleep(30)
