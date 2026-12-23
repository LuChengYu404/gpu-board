"""Exercise a network-isolated collector with disposable, offline fixtures."""
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
from uuid import uuid4


def docker(*args):
    return subprocess.check_output(['docker', *args], text=True, timeout=60).strip()


def check(image, version='dev'):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        vault = root / 'vault'
        vault.mkdir()
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'fixture',
                        '-f', str(vault / 'offline')], check=True, timeout=20)
        host_key = ' '.join((vault / 'offline.pub').read_text().split()[:2])
        token = secrets.token_urlsafe(32)
        (vault / 'offline.token').write_text(token)
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt',
                        'ec_paramgen_curve:P-256', '-nodes', '-days', '1', '-subj',
                        '/CN=fixture', '-keyout', str(root / 'temp.key'),
                        '-out', str(root / 'board.crt')],
                       stderr=subprocess.DEVNULL, timeout=20, check=True)
        config = dict(url='https://127.0.0.1:8787', interval=1, nodes=[
            dict(id='offline', host='127.0.0.1', port=1, user='test', host_key=host_key)])
        args = ['--network=none', '--platform=linux/amd64', '--read-only', '--cap-drop=ALL',
                '--security-opt=no-new-privileges:true', '--init',
                '--tmpfs', '/tmp:rw,noexec,nosuid,nodev,size=8m',
                '-v', str(vault) + ':/vault:ro',
                '-e', 'COLLECTOR_JSON=' + json.dumps(config),
                '-e', 'COLLECTOR_CA_PEM=' + (root / 'board.crt').read_text()]
        name = 'gpu-board-collector-check-' + uuid4().hex[:12]
        cid = docker('run', '-d', '--name', name, '--health-interval=2s',
                     '--health-timeout=10s', *args, image)
        try:
            end = time.monotonic() + 60
            while time.monotonic() < end:
                state = json.loads(docker('inspect', '-f', '{{json .State}}', cid))
                if not state['Running']:
                    raise RuntimeError('Collector unexpectedly exited')
                if state['Health']['Status'] == 'healthy':
                    break
                time.sleep(1)
            else:
                raise RuntimeError('Offline device prevented collector liveness')
            logs = docker('logs', cid)
            assert f'GPU collector {version} nodes=1 interval=1s' in logs
            assert ' ssh CalledProcessError' in logs and token not in logs
            assert docker('exec', cid, 'python3', '-IB', '/app/collector.py', '--version') == version
        finally:
            docker('rm', '-f', cid)
    print('Collector image passed version, configuration and offline device checks.')


if __name__ == '__main__':
    check(*sys.argv[1:])
