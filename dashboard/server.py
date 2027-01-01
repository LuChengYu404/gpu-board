"""Single-user GPU board. No execution, SSH client, or Git operations."""
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import sqlite3
import threading
import time
from urllib.parse import urlsplit

from board import describe, html, POLICIES, FRESH
from history import History, ROUTES
from marks import Marks
from remote_gpu import describe_remote, verified
from validation import _validate, _unique_keys

NODE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,62}')


def load_devices(config):
    data=json.loads(config.read_text(encoding='utf8'),object_pairs_hook=_unique_keys)
    result = {}
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("设备记录必须是对象")
        key = item.get("id")
        fields = {"id", "name", "model", "policy", "note", "port", "monitor_only", "experiment"}
        if (not isinstance(key, str) or not NODE.fullmatch(key) or key in result
                or not isinstance(item.get("policy"), str) or item["policy"] not in POLICIES
                or set(item) - fields):
            raise ValueError("设备编号、策略或字段无效")
        for field in ("name", "model", "note"):
            value = item.get(field, "")
            if not isinstance(value, str) or len(value) > 100:
                raise ValueError("显示字段必须是至多 100 字符的文本")
        if "port" in item and (type(item["port"]) is not int or not 0 < item["port"] < 65536):
            raise ValueError("端口无效")
        read_only = item.get("monitor_only", False)
        if type(read_only) is not bool or (read_only and item["policy"] != "reserved"):
            raise ValueError("只读设备须指定 reserved 策略")
        exp = item.get("experiment")
        if exp is not None and (
            not isinstance(exp, dict) or set(exp) != {"name", "period"}
            or not isinstance(exp["name"], str) or not 1 <= len(exp["name"].strip()) <= 80
            or type(exp["period"]) is not int or not 1 <= exp["period"] <= 10**9
        ):
            raise ValueError("请配置实验名和有效的验证步数间隔")
        result[key] = item
    return result



def check_progress(p,stamp):
    names={'stage','step','loss','updated_at','last_dev_step','last_dev_ema','best_ema','lr','seconds_per_step'}
    if not isinstance(p,dict) or set(p)!=names or p['stage'] not in ('training','validating','starting','stopped','complete','yield','waiting','unknown'):
        raise ValueError('invalid progress')
    for key in ('step','updated_at','last_dev_step'):
        if p[key] is None and key=='last_dev_step':continue
        if type(p[key]) is not int or not 0<=p[key]<2**53: raise ValueError('invalid integer')
    if not 0<p['updated_at']<=stamp+10: raise ValueError('bad timestamp')
    for key in ('loss','last_dev_ema','best_ema','lr','seconds_per_step'):
        if p[key] is not None and (type(p[key]) not in (int,float) or not 0<=p[key]<1e12):
            raise ValueError('invalid metric')
    return p

class Hub:
    def __init__(self,config,storage):
        self.devices=load_devices(config)
        storage.mkdir(exist_ok=True,parents=True)
        digests=json.loads((config.parent/'auth.json').read_text(), object_pairs_hook=_unique_keys)
        required = {"admin", "agent"} | {"node-" + k for k in self.devices}
        if (not isinstance(digests, dict) or set(digests) != required
            or not all(isinstance(v, str) and re.fullmatch(r'[a-f0-9]{64}',v) for v in digests.values())
            or len(set(digests.values())) != len(digests)):
            raise ValueError("Invalid authorization config")
        self.admin=digests['admin']
        self.agent=digests['agent']
        self.publishers={k:digests['node-'+k] for k in self.devices}
        self.since={}
        self.marks=Marks(storage/'labels.sqlite3')
        self.history=History(storage/'history.sqlite3')
        self.lock=threading.RLock()
        self.metrics={}

    def receive(self,key,data):
        node=self.devices[key]
        port=data.pop('port_open',None)
        if port is not None and (type(port) is not bool or not node.get('port')):
            raise ValueError('端口状态错误')
        progress=data.pop('progress',None)
        if not node.get('experiment') and progress is not None:
            raise ValueError('unexpected progress source')
        raw_remotes = data.pop('remote_gpus', [])
        _validate(data,key)
        remotes = verified(raw_remotes, data['sampled_at'])
        if progress is not None: progress=check_progress(progress,data['sampled_at'])
        stamp=data['sampled_at']
        with self.lock:
            if not -5<=int(time.time())-stamp<FRESH or stamp<self.metrics.get(key,{}).get('sampled_at',0):
                raise ValueError('报告过期或乱序')
            last=self.metrics.get(key,{}).get('sampled_at',0)
            previous=self.since.get(key,{}) if stamp-last <= 55 else {}
            self.since[key]={g['uuid']:previous.get(g['uuid'],stamp)
                              for g in data['gpus'] if data['online'] and
                              g['compute_pids']==[] and type(g['util']) is int and g['util']<=5 and
                              type(g['total_mib']) is int and type(g['used_mib']) is int and
                              0<=g['used_mib']<g['total_mib']}
            self.metrics[key]={**data,'port_open':port,'progress':progress,'remote_gpus':remotes}
        # Do not hold the scheduling lock or reject reports on a history I/O error.
        try:
            self.history.record(data)
        except sqlite3.Error:
            print('GPU history write failed', flush=True)
        return {'accepted':True}

    def row(self,key):
        n=self.devices[key]
        m=self.metrics.get(key,{'online':False,'error':'等待设备上报'})
        mark=self.marks.get(key,n['policy'],n.get('note',''))
        row=describe(n,m,m.get('sampled_at'),mark,int(time.time()))
        row.update(monitor_only=n.get('monitor_only',False),experiment=n.get('experiment'),
                   progress=m.get('progress') if row['online'] else None)
        if row['monitor_only']:
            row.update(eligible=False,policy='reserved',candidate_indices=[])
            if row['online']: row['reason']='只读监控'
            return row
        for gpu in row["gpus"]:
            start=self.since.get(key,{}).get(gpu["uuid"])
            gpu["observed_idle_seconds"]=max(0,row["sampled_at"]-start) if start else 0
        if row["eligible"]:
            row["candidate_indices"]=[g["index"] for g in row["gpus"] if
                g["no_compute_process"] and g["observed_idle_seconds"]>=65]
            if not row["candidate_indices"]:
                row.update(eligible=False,reason="等待连续空闲 65 秒")
        return row

    def status(self):
        with self.lock:
            rows=[self.row(k) for k in self.devices]
            now = int(time.time())
            remotes = [describe_remote(item, key, self.metrics[key]['sampled_at'], now)
                       for key in self.devices
                       for item in self.metrics.get(key, {}).get('remote_gpus', [])]
            return dict(mode='live', now=now, devices=rows, remote_gpus=remotes,
                        version=os.environ.get('BOARD_VERSION', 'dev'))

    def change(self,operation,body):
        with self.lock:
            key=body['id']
            n=self.devices[key]
            if n.get('monitor_only'): raise ValueError('monitor only')
            if operation=='mark':
                self.marks.edit(key,body['policy'],body['note'],body['revision'])
                return {'saved':True}
            if operation=='hold':
                row=self.row(key)
                if not row['eligible'] or row['revision']!=body['revision']:
                    raise ValueError('设备不可用或标记变化')
                ticket=self.marks.take(key,body['owner'],body.get('minutes',5),body['revision'],
                                       n['policy'],n.get('note',''),short=body.get('short') is True)
                return {'id':key,'ticket':ticket,'claim':self.row(key)['claim']}
            if operation=='release':
                self.marks.release(key,body['ticket'])
                return {'released':True}
            raise ValueError('未知操作')


def _tls_context():
    cert, key = os.getenv('BOARD_TLS_CERT'), os.getenv('BOARD_TLS_KEY')
    if cert is None and key is None:
        return None
    if not cert or not key:
        raise ValueError('请同时指定 BOARD_TLS_CERT 和 BOARD_TLS_KEY')
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    return context


def make_server(hub,bind,port,external=None):
    tls = _tls_context()
    class BoardServer(ThreadingHTTPServer):
        def process_request_thread(self, request, client_address):
            # Never wait for a slow TLS handshake on the accept thread.
            if tls is not None:
                try:
                    request.settimeout(12)
                    request = tls.wrap_socket(request, server_side=True)
                except OSError:
                    request.close()
                    return
            super().process_request_thread(request, client_address)

    token=secrets.token_urlsafe(32)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(12)

        def send(self,data,code=200,page=False,challenge=False):
            out=(data if page else json.dumps(data,ensure_ascii=False,allow_nan=False)).encode()
            self.send_response(code)
            self.send_header('Content-Type',('text/html' if page else 'application/json')+'; charset=utf-8')
            self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('X-Frame-Options','DENY')
            self.send_header('Content-Security-Policy',"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            if challenge:
                self.send_header('WWW-Authenticate','Basic realm="GPU Board"')
            self.send_header('Content-Length',str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def authorized(self,expected):
            actual=self.headers.get('Authorization','')
            return bool(expected and actual.isascii() and secrets.compare_digest(hashlib.sha256(actual.encode("ascii")).hexdigest(),expected))

        def handle_api(self,write):
            route=self.path
            if self.headers.get('Host','').lower() not in permitted:
                return self.send({'error':'host'},403)
            if self.headers.get('Sec-Fetch-Site','none') not in ('none','same-origin'):
                return self.send({'error':'origin'},403)
            origin=self.headers.get('Origin')
            if origin and origin!=permitted[self.headers['Host'].lower()]:
                return self.send({'error':'origin'},403)
            if not write:
                if route not in ('/','/status.json') and route not in ROUTES:
                    return self.send({},404)
                if not self.authorized(hub.admin) and not (route=='/status.json' and self.authorized(hub.agent)):
                    return self.send({'error':'authentication required'},401,challenge=route=='/')
                if route in ROUTES:
                    return self.send(hub.history.read(ROUTES[route],hub.devices))
                status=hub.status()
                if route=='/':
                    return self.send(html(status,token),page=True)
                return self.send(status)
            node=None
            if route=='/mark':
                ok=self.authorized(hub.admin) and origin and self.headers.get('X-Board-Key')==token
            elif route in ('/api/hold','/api/release'):
                ok=self.authorized(hub.agent)
            elif route.startswith('/api/report/'):
                node=route[len('/api/report/'):]
                ok=self.authorized(hub.publishers.get(node))
            else:
                return self.send({},404)
            if not ok:
                return self.send({'error':'forbidden'},403)
            size=int(self.headers.get('Content-Length','0'))
            if (not 0<size<=(65536 if node else 4096) or self.headers.get_content_type()!='application/json'
                or self.headers.get('Transfer-Encoding')):
                return self.send({'error':'invalid payload'},400)
            body=json.loads(self.rfile.read(size).decode(),object_pairs_hook=_unique_keys)
            if not isinstance(body,dict):
                return self.send({},400)
            if node:
                return self.send(hub.receive(node,body))
            return self.send(hub.change(route.split('/')[-1],body))

        def route(self,write):
            try:
                self.handle_api(write)
            except (ValueError,KeyError,TypeError,OverflowError,RecursionError):
                self.send({'error':'invalid, stale or unavailable'},409)
            except (ConnectionError,TimeoutError):
                return
            except Exception:
                self.send({'error':'board unavailable'},503)
        def do_GET(self):
            self.route(False)
        def do_POST(self):
            self.route(True)

    server=BoardServer((bind,port),Handler)
    actual=server.server_port
    scheme = 'https://' if tls is not None else 'http://'
    permitted={host+':'+str(actual):scheme+host+':'+str(actual) for host in ('127.0.0.1','localhost')}
    if tls is not None and actual == 443:
        permitted.update({host:scheme+host for host in ('127.0.0.1','localhost')})
    if external:
        url=urlsplit(external)
        if url.scheme!='https' or not url.hostname or url.username or url.password or url.path not in ('','/') or url.query or url.fragment:
            server.server_close()
            raise ValueError('外部地址需使用 HTTPS 根域名')
        permitted[url.netloc.lower()]='https://'+url.netloc.lower()
    return server


if __name__=='__main__':
    os.umask(0o077)
    parser=argparse.ArgumentParser()
    parser.add_argument('--bind',default='127.0.0.1')
    parser.add_argument('--port',type=int,default=8787)
    parser.add_argument('--storage',type=Path,default=Path('/data'))
    parser.add_argument('--config',type=Path,default=Path('/config/devices.json'))
    args=parser.parse_args()
    hub=Hub(args.config,args.storage)
    with make_server(hub,args.bind,args.port,os.getenv('BOARD_ORIGIN')) as srv:
        print('GPU board listening',srv.server_port,flush=True)
        srv.serve_forever()
