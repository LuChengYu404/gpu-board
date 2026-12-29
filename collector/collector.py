"""Pull a fixed, read-only SSH snapshot per device and forward it to the board."""
import argparse
import base64
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlsplit

VERSION = os.getenv('BOARD_VERSION', 'dev')
CONFIG, VAULT, TMP = Path('/config'), Path('/vault'), Path('/tmp')
MAX_BYTES = 65536
CAPABILITY = b"gpu-board/remote-gpu-v1\n"


def require(condition):
    if not condition:
        raise ValueError('Invalid collector input')


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def valid_host(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 253 or '%' in value:
        return False
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return all(re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', s)
                   for s in value.split('.'))


def validate(config):
    require(isinstance(config, dict) and set(config) == {'url', 'interval', 'nodes'})
    url, interval, nodes = config['url'], config['interval'], config['nodes']
    require(isinstance(url, str) and not re.search(r'[\x00-\x20\x7f@?#\\]', url))
    dest = urlsplit(url)
    require(dest.scheme == 'https' and dest.path in ('', '/') and valid_host(dest.hostname)
            and dest.port != 0 and not dest.netloc.endswith(':'))
    require(type(interval) is int and 1 <= interval <= 3600)
    require(isinstance(nodes, list) and 1 <= len(nodes) <= 128)
    seen = set()
    for node in nodes:
        require(isinstance(node, dict) and set(node) == {'id', 'host', 'port', 'user', 'host_key'})
        name = node['id']
        require(isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,62}', name)
                and name not in seen)
        seen.add(name)
        require(valid_host(node['host']) and type(node['port']) is int and 1 <= node['port'] <= 65535)
        require(isinstance(node['user'], str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]{0,62}', node['user']))
        key = node['host_key']
        require(isinstance(key, str) and re.fullmatch(r'ssh-ed25519 [A-Za-z0-9+/]{68}', key))
        require(base64.b64decode(key.split()[1], validate=True).startswith(
            b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20'))
    return dest, interval, nodes


def token(name):
    value = (VAULT / (name + '.token')).read_text(encoding='ascii').rstrip('\r\n')
    require(re.fullmatch(r'[A-Za-z0-9_-]{32,128}', value))
    return value


def command(node):
    name, host, port = node['id'], node['host'], node['port']
    identity = VAULT / name
    require(identity.is_file() and not identity.stat().st_mode & 0o077)
    token(name)  # catch missing credentials even when a node is switched off
    known = TMP / ('known-' + name)
    address = host if port == 22 else f'[{host}]:{port}'
    known.write_text(address + ' ' + node['host_key'] + '\n', encoding='ascii')
    return [
        '/usr/bin/ssh', '-T', '-F', '/dev/null', '-oBatchMode=yes', '-oIdentitiesOnly=yes',
        '-oIdentityAgent=none', '-oStrictHostKeyChecking=yes', '-oUserKnownHostsFile=' + str(known),
        '-oGlobalKnownHostsFile=/dev/null', '-oUpdateHostKeys=no', '-oHostKeyAlgorithms=ssh-ed25519',
        '-oClearAllForwardings=yes', '-oForwardAgent=no', '-oServerAliveInterval=3',
        '-oServerAliveCountMax=2', '-oConnectTimeout=3', '-oControlMaster=auto', '-oControlPersist=20',
        '-S', str(TMP / ('ssh-' + name)), '-p', str(port), '-i', str(identity),
        '-l', node['user'], host, 'gpu-status',
    ]


def read_snapshot(argv):
    # The container's size-limited tmpfs also bounds unexpected remote output.
    with tempfile.TemporaryFile(dir=TMP) as output:
        subprocess.run(argv, input=CAPABILITY, stdout=output, stderr=subprocess.DEVNULL,
                       timeout=4, check=True)
        output.seek(0)
        return output.read(MAX_BYTES + 1)


def snapshot(name, raw):
    require(0 < len(raw) <= MAX_BYTES)
    data = json.loads(raw.decode('utf8'), object_pairs_hook=unique)
    require(isinstance(data, dict) and data.get('id') == name and type(data.get('online')) is bool)
    stamp = data.get('sampled_at')
    require(type(stamp) is int and -5 <= time.time() - stamp <= 10)
    return data


def publish(dest, context, name, raw):
    connection = http.client.HTTPSConnection(dest.hostname, dest.port, timeout=2, context=context)
    try:
        headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token(name)}
        connection.request('POST', '/api/report/' + name, raw, headers)
        response = connection.getresponse()
        if response.status != 200:
            return response.status
        require(json.loads(response.read(4096)).get('accepted') is True)
        return 200
    finally:
        connection.close()


def poll(name, argv, dest, context, interval, beats):
    deadline, good = time.monotonic(), 0
    while True:
        stage = 'ssh'
        try:
            raw = read_snapshot(argv)
            stage = 'snapshot'
            data = snapshot(name, raw)
            stage = 'board'
            status = publish(dest, context, name, raw)
            if status == 409 and 'remote_gpus' in data:
                # During a rollback a legacy board can reject the optional extension.
                base = {k: v for k, v in data.items() if k != 'remote_gpus'}
                body = json.dumps(base, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
                if len(body) <= MAX_BYTES:
                    status = publish(dest, context, name, body)
            stage = 'HTTP-' + str(status)
            require(status == 200)
            (TMP / ('ok-' + name)).touch()
            good += 1
            if good <= 20 or good % 60 == 0:
                print(f"{name} {data['sampled_at']} accepted {good} online {data['online']}")
        except Exception as exc:
            # Never print remote output, command lines, tokens or HTTP bodies.
            print(f'{name} {int(time.time())} {stage} {type(exc).__name__}')
            good = 0
        beats[name] = now = time.monotonic()
        deadline += interval
        if deadline < now:
            deadline += (int((now - deadline) // interval) + 1) * interval
        time.sleep(max(0, deadline - now))


def settings():
    source, ca = os.getenv('COLLECTOR_JSON'), os.getenv('COLLECTOR_CA_PEM')
    if source is None and ca is None:
        source = (CONFIG / 'collector.json').read_text(encoding='utf8')
        ca = (CONFIG / 'board.crt').read_text(encoding='ascii')
    require(source and ca and ca.strip().startswith('-----BEGIN CERTIFICATE-----')
            and ca.strip().endswith('-----END CERTIFICATE-----') and 'PRIVATE KEY' not in ca)
    dest, interval, nodes = validate(json.loads(source, object_pairs_hook=unique))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=ca.strip() + '\n')
    return dest, interval, nodes, context


def run():
    os.umask(0o077)
    dest, interval, nodes, context = settings()
    beats = {}
    threads = [threading.Thread(target=poll, daemon=True,
                                args=(node['id'], command(node), dest, context, interval, beats))
               for node in nodes]
    print(f'GPU collector {VERSION} nodes={len(nodes)} interval={interval}s')
    start = time.monotonic()
    for worker in threads:
        worker.start()
    while all(worker.is_alive() for worker in threads):
        # An offline node finishes its check too. Only a stalled loop fails liveness.
        oldest = min(beats.get(node['id'], start) for node in nodes)
        if time.monotonic() - oldest > interval + 20:
            return 1
        if len(beats) == len(nodes):
            (TMP / 'collector-alive').touch()
        time.sleep(2)
    return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--healthcheck', action='store_true')
    args = parser.parse_args()
    if args.healthcheck:
        try:
            age = time.time() - (TMP / 'collector-alive').stat().st_mtime
            return 0 if 0 <= age < 15 else 1
        except OSError:
            return 1
    try:
        return run()
    except Exception as exc:
        print('Collector startup failed:', type(exc).__name__)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
