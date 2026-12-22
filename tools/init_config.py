"""Create local-only credentials and a read-only server config. No network access."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'dashboard'))
from server import load_devices


def digest(name, secret):
    header = (b'Basic ' + base64.b64encode(b'admin:' + secret)
              if name == 'admin' else b'Bearer ' + secret)
    return hashlib.sha256(header).hexdigest()


def write_config(path, data):
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False, encoding='utf8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write('\n')
        os.fchmod(f.fileno(), 0o644)
    os.replace(f.name, path)


def initialize(source, folder):
    devices = load_devices(source)
    config, keys = folder/'config', folder/'keys'
    names = ['admin', 'agent'] + ['node-' + k for k in devices]
    if len({n.casefold() for n in names}) != len(names):
        raise ValueError('请勿使用仅大小写不同的设备 ID')
    if any(p.is_symlink() for p in (folder, config, keys)):
        raise ValueError('拒绝使用软链接作为配置目录')
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    keys.mkdir(mode=0o700, exist_ok=True)
    config.mkdir(mode=0o755, exist_ok=True)
    folder.chmod(0o700)
    keys.chmod(0o700)
    config.chmod(0o755)  # The unprivileged container sees only this subtree.
    auth = config/'auth.json'
    prior = json.loads(auth.read_text()) if auth.exists() else {}
    hashes = {}
    for name in names:
        path = keys/(name+'.key')
        if path.is_symlink():
            raise ValueError('拒绝使用软链接作为密钥')
        if not path.exists():
            if name in prior:
                raise ValueError('已登记的密钥缺失，请先还原备份，避免覆盖现有认证配置')
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'wb') as f:
                f.write(secrets.token_urlsafe(32).encode()+b'\n')
        secret = path.read_bytes().strip()
        if not re.fullmatch(rb'[a-zA-Z0-9_-]{32,128}', secret):
            raise ValueError('密钥格式无效')
        path.chmod(0o600)
        hashes[name] = digest(name, secret)
        if name in prior and prior[name] != hashes[name]:
            raise ValueError('本地密钥与原配置不一致，拒绝覆盖')
    if len(set(hashes.values())) != len(hashes):
        raise ValueError('不得复用凭据')
    write_config(auth, hashes)
    write_config(config/'devices.json', list(devices.values()))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='在独立目录初始化配置。已有密钥将保留。')
    parser.add_argument('--devices', type=Path, default=ROOT/'examples/devices.example.json')
    parser.add_argument('--out', type=Path, default=ROOT/'local')
    args = parser.parse_args()
    if args.out.resolve() in {ROOT, Path.home(), Path.cwd(), Path('/')}:
        parser.error('请使用单独的私有目录')
    if args.out.exists() and not (args.out/'config').exists() and any(args.out.iterdir()):
        parser.error('请使用新的空目录或先前的初始化目录')
    if args.devices == ROOT/'examples/devices.example.json' and (args.out/'config/devices.json').exists():
        args.devices = args.out/'config/devices.json'
    initialize(args.devices, args.out)
    print('配置已生成。仅挂载 config 子目录。请在本机保管 keys 目录。')
