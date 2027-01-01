"""Private one-session loopback view of the NAS. No persistent service on the Mac."""
import argparse
import base64
from urllib.parse import urlsplit
import http.client
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
import secrets
import ssl
import sys
import time
import webbrowser

def main():
    parser=argparse.ArgumentParser(description="打开带证书校验的本机看板页面")
    parser.add_argument("--url", required=True)
    parser.add_argument("--ca", required=True, type=Path)
    parser.add_argument("--admin-key", required=True, type=Path)
    args=parser.parse_args()
    url=urlsplit(args.url)
    if (url.scheme!="https" or not url.hostname or url.path not in ("","/")
        or url.username is not None or url.password is not None or url.query or url.fragment):
        parser.error("请使用不含凭据的 HTTPS 根地址")
    if args.admin_key.stat().st_mode & 0o077:
        parser.error("请先将管理员密钥设置为仅当前用户可读")
    origin="https://"+url.netloc
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=str(args.ca))
    auth="Basic "+base64.b64encode(b"admin:"+args.admin_key.read_bytes().strip()).decode()
    secret=secrets.token_urlsafe(36)
    cookie='board_'+secrets.token_hex(5)+'='+secrets.token_urlsafe(42)
    start='/open/'+secret
    def remote(path,payload=None,csrf=None):
        headers={'Authorization':auth,'Cache-Control':'no-cache'}
        if payload is not None:
            headers.update({'Content-Type':'application/json','Origin':origin,'X-Board-Key':csrf})
        conn=http.client.HTTPSConnection(url.hostname,url.port,context=context,timeout=6)
        try:
            conn.request('POST' if payload is not None else 'GET',path,payload,headers=headers)
            with conn.getresponse() as r:
                return r.status,r.getheader('Content-Type'),r.getheader('Content-Security-Policy'),r.read(8000000 if path.startswith('/history.json?') else 500000)
        finally: conn.close()
    if remote('/status.json')[0]!=200: raise RuntimeError('认证失败')
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def handle_request(self,post=False):
            if (self.headers.get('Host')!=host or self.headers.get('Sec-Fetch-Site','none') not in ('same-origin','none')):
                return self.send_error(403)
            if not post and self.path==start and not self.server.claimed:
                self.server.claimed=True
                self.send_response(303)
                self.send_header('Cache-Control','no-store')
                self.send_header('Referrer-Policy','no-referrer')
                self.send_header('Set-Cookie',cookie+'; HttpOnly; SameSite=Strict; Path=/')
                self.send_header('Location','/')
                self.end_headers()
                return
            if cookie not in self.headers.get('Cookie','').split('; '):
                return self.send_error(403)
            payload=csrf=None
            if post:
                if self.path!='/mark' or self.headers.get('Origin')!='http://'+host:
                    return self.send_error(403)
                size=self.headers.get('Content-Length','')
                csrf=self.headers.get('X-Board-Key')
                if not csrf or not size.isdigit() or len(size)>4 or not 0<int(size)<=4096:
                    return self.send_error(400)
                payload=self.rfile.read(int(size))
            elif self.path not in ('/','/status.json') and self.path not in (
                    '/history.json?seconds=300','/history.json?seconds=1800',
                    '/history.json?seconds=7200','/history.json?seconds=86400'):
                return self.send_error(404)
            self.server.last=time.monotonic()
            try:
                status,ctype,policy,data=remote(self.path,payload,csrf)
            except Exception:
                return self.send_error(502)
            self.send_response(status)
            self.send_header('Content-Type',ctype)
            self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('X-Frame-Options','DENY')
            self.send_header('Referrer-Policy','no-referrer')
            if policy: self.send_header('Content-Security-Policy',policy)
            self.send_header('Content-Length',str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def do_GET(self): self.handle_request()
        def do_POST(self): self.handle_request(True)
    with ThreadingHTTPServer(('127.0.0.1',0),Handler) as srv:
        srv.last=time.monotonic()
        srv.claimed=False
        srv.timeout=3
        host='127.0.0.1:'+str(srv.server_port)
        print('已连接看板。关闭终端或按 Control+C 可退出查看，上报仍会继续。')
        print('页面连续 30 分钟没有请求会自动退出，再次运行即可打开。')
        webbrowser.open('http://'+host+start)
        while time.monotonic()-srv.last<1800: srv.handle_request()
if __name__=='__main__':
    try: main()
    except KeyboardInterrupt: pass
    except Exception as exc:
        print('连接失败。请确认当前网络能访问看板，或检查证书和凭据。',type(exc).__name__,file=sys.stderr)
        sys.exit(1)
