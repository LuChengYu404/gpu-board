"""Turn telemetry and operator labels into candidate information."""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
POLICIES = {'open':'允许实验', 'short':'仅短任务', 'reserved':'推理保留', 'paused':'暂停使用'}
FRESH = 120


def describe(n, m, sampled_at, mark, now):
    # A "candidate" still needs a workload-specific capacity check on the host.
    fresh = sampled_at is not None and -5 <= now-sampled_at < FRESH
    online = m.get('online') is True and fresh
    gpus = []
    for g in m.get('gpus',[]) if online else []:
        total,used = g.get('total_mib'),g.get('used_mib')
        valid = type(total) is int and type(used) is int and 0<=used<total
        free = total-used if valid else None
        idle = valid and g.get('compute_pids')==[] and type(g.get('util')) is int
        gpus.append({**g, 'free_mib':free, 'no_compute_process':idle})
    policy = mark['policy']
    if not online:
        reason = '状态已过期' if sampled_at is not None and not fresh else m.get('error') or '未连接'
    elif policy in ('reserved','paused'):
        reason = POLICIES[policy]
    elif mark['claim']:
        reason = '已临时占用'
    elif not gpus:
        reason = '无显卡数据'
    elif not any(g['no_compute_process'] for g in gpus):
        reason = '有计算进程' if all(g.get('compute_pids') for g in gpus) else '显卡状态待核实'
    else:
        reason = ''
    if sampled_at is not None and not fresh:
        m={'error':'状态已过期，等待新上报'}
    return dict(id=n['id'],name=n.get('name',n['id']),model=n.get('model','GPU'),
                source='report',sampled_at=sampled_at,
                valid_until=sampled_at+FRESH if sampled_at is not None else None,
                online=online,error=m.get('error'),gpus=gpus,port=n.get('port'),
                port_open=m.get('port_open') if online else None,
                cpu_pct=m.get('cpu_pct') if online else None,
                ram_used_gib=m.get('ram_used_gib') if online else None,
                ram_total_gib=m.get('ram_total_gib') if online else None,
                **mark,eligible=not reason,reason=reason,
                candidate_indices=[g['index'] for g in gpus if not reason and g['no_compute_process']])


def html(data, csrf=''):
    initial=json.dumps(dict(data=data,csrf=csrf),ensure_ascii=False).replace('<',r'\u003c')
    return (HERE/'view.html').read_text(encoding='utf-8').replace('/*BOOT*/null',initial)
