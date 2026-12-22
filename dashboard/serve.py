"""Container entry point. Device inventory is always supplied at runtime."""
import hashlib
import ipaddress
import os
from pathlib import Path
import ssl
import subprocess
from urllib.parse import urlsplit

from server import Hub, make_server


def main():
    os.umask(0o077)
    store = Path('/data')
    cert, key = store / 'server.pem', store / 'tls.key'
    origin = os.environ['BOARD_ORIGIN']
    ip = ipaddress.IPv4Address(urlsplit(origin).hostname)
    blocks = ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '127.0.0.0/8')
    if origin != f'https://{ip}:8787' or not any(ip in ipaddress.ip_network(b) for b in blocks):
        raise ValueError('Expected https://<private IPv4>:8787')
    hub = Hub(Path('/config/devices.json'), store)
    if not cert.exists() and not key.exists():
        subprocess.run(['openssl','req','-x509','-newkey','ec','-pkeyopt','ec_paramgen_curve:P-256',
                        '-nodes','-days','365','-subj','/CN=GPU-Board-NAS',
                        '-addext','subjectAltName=IP:'+str(ip),
                        '-addext','basicConstraints=critical,CA:FALSE',
                        '-addext','extendedKeyUsage=serverAuth',
                        '-keyout',str(key),'-out',str(cert)],check=True)
    os.environ['BOARD_TLS_CERT'] = str(cert)
    os.environ['BOARD_TLS_KEY'] = str(key)
    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    with make_server(hub, '0.0.0.0', 8787, origin) as server:
        print('GPU Board | Certificate SHA256', hashlib.sha256(der).hexdigest(), flush=True)
        server.serve_forever()


if __name__ == '__main__':
    main()
