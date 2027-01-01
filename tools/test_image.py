"""Prove a fresh image accepts a report, rejects an anonymous read and reuses TLS."""
import base64
import http.client
import json
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from init_config import initialize, ROOT


def docker(*args):
    return subprocess.check_output(['docker', *args], text=True, timeout=60).strip()


def check(image, version='dev'):
    ident = 'gpu-board-check-' + uuid4().hex[:12]
    with tempfile.TemporaryDirectory(dir=ROOT) as path:
        local = Path(path)
        initialize(ROOT/'examples/devices.example.json', local)
        volume = docker('volume', 'create', ident)
        try:
            for iteration in range(2):
                cid = docker('run', '-d', '--platform', 'linux/amd64', '--read-only', '--cap-drop=ALL',
                             '--security-opt=no-new-privileges:true', '--init', '-p', '127.0.0.1::8787',
                             '-v', str(local/'config')+':/config:ro', '-v', volume+':/data',
                             '-e', 'BOARD_ORIGIN=https://127.0.0.1:8787', image)
                try:
                    port = int(docker('port', cid, '8787/tcp').split(':')[-1])
                    for n in range(50):
                        if 'Certificate SHA256' in docker('logs', cid):
                            break
                        time.sleep(.2)
                    else:
                        raise RuntimeError('No certificate announcement')
                    if iteration == 0:
                        pem = docker('exec', cid, 'cat', '/data/server.pem')
                    else:
                        assert pem == docker('exec', cid, 'cat', '/data/server.pem')
                    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                    ctx.load_verify_locations(cadata=pem)
                    def request(route, role=None, body=None, extra=None):
                        headers={'Host':'127.0.0.1:8787','Content-Type':'application/json',**(extra or {})}
                        if role:
                            key = (local/'keys'/(role+'.key')).read_text().strip()
                            headers['Authorization'] = ('Basic '+base64.b64encode(('admin:'+key).encode()).decode()
                                                        if role=='admin' else 'Bearer '+key)
                        c = http.client.HTTPSConnection('127.0.0.1',port,timeout=5,context=ctx)
                        try:
                            c.request('GET' if body is None else 'POST',route,
                                      None if body is None else json.dumps(body),headers)
                            with c.getresponse() as r:
                                return r.status, r.read().decode()
                        finally:
                            c.close()
                    assert request('/status.json')[0]==401
                    code, html = request('/', 'admin')
                    assert code == 200 and 'GPU 看板' in html
                    code, payload = request('/status.json','agent')
                    assert code==200
                    status = json.loads(payload)
                    assert status['version'] == version
                    rows = {row['id']:row for row in status['devices']}
                    assert not rows['worker']['online'] and rows['service']['monitor_only']
                    history = '/history.json?seconds=300'
                    assert request(history)[0] == 401
                    assert request(history, 'agent')[0] == 401
                    assert 'trendControls' in html
                    if iteration == 0:
                        import re
                        csrf=re.search(r'"csrf":\s*"([a-zA-Z0-9_-]+)"',html)[1]
                        assert request('/mark','admin',{'id':'worker','policy':'paused','note':'test','revision':0},
                                       {'X-Board-Key':csrf,'Origin':'https://127.0.0.1:8787'})[0]==200
                        body=dict(id='worker',sampled_at=int(time.time()),online=True,gpus=[],cpu_pct=None,
                                  ram_used_gib=None,ram_total_gib=None,error=None)
                        assert request('/api/report/worker','node-worker',body)[0]==200
                        remote=json.loads((ROOT/'examples/remote-gpu.example.json').read_text())
                        now=int(time.time())
                        remote['sampled_at']=remote['account']['sampled_at']=now
                        remote['session']['updated_at']=remote['gpu']['sampled_at']=now
                        gpu=dict(index=0, uuid='GPU-test', name='test', total_mib=8192, used_mib=256,
                                 util=86, power_w=90, temp_c=52, compute_pids=[])
                        body.update(sampled_at=now,remote_gpus=[remote],gpus=[gpu])
                        assert request('/api/report/worker','node-worker',body)[0]==200
                        item=json.loads(request('/status.json','agent')[1])['remote_gpus'][0]
                        assert item['status']=='allocated' and item['monitor_only'] and not item['eligible']
                        assert item['gpu']['util']==remote['gpu']['util']
                    else:
                        assert rows['worker']['policy']=='paused'
                    code, payload = request(history, 'admin')
                    assert code == 200 and json.loads(payload)['series'][0]['points'][0][2] == 86
                finally:
                    docker('rm','-f',cid)
        finally:
            docker('volume','rm',volume)
    print('Container checks passed with TLS, node authentication and persistent labels.')


if __name__ == '__main__':
    check(*sys.argv[1:])
