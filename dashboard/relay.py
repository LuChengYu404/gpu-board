"""Optional end-to-end HTTPS over a preconfigured, fixed-destination SSH relay."""
from dataclasses import dataclass
import http.client
import json
from pathlib import Path
import re
import socket
import ssl
import subprocess

from validation import _unique_keys


@dataclass(frozen=True)
class Relay:
    host: str
    port: int
    command: tuple


def _local_file(base, value):
    if not isinstance(value, str) or not value or value.startswith("//") or "://" in value:
        raise ValueError("需要本机文件")
    path = (base / value).resolve(strict=True)
    # OpenSSH expands tokens in filenames and interprets spaces as separators.
    if not re.fullmatch(r"/[a-zA-Z0-9_.@/-]+", str(path)) or not path.is_file():
        raise ValueError("请使用本机普通文件与不含空格的简单路径")
    return str(path)


def load_relay(path):
    """Read local settings only. No executable, SSH option or remote command in JSON."""
    path = Path(path)
    if str(path).startswith("//") or not path.is_file() or path.stat().st_size > 8192:
        raise ValueError("中继配置无效")
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    keys = {"board_host", "board_port", "ssh_host", "ssh_port", "ssh_user",
            "known_hosts", "identity_file"}
    if not isinstance(data, dict) or set(data) != keys:
        raise ValueError("中继配置字段无效")
    for name in ("board_host", "ssh_host"):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", data[name]):
            raise ValueError("主机名无效")
    for name in ("board_port", "ssh_port"):
        if type(data[name]) is not int or not 1 <= data[name] <= 65535:
            raise ValueError("端口无效")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", data["ssh_user"]):
        raise ValueError("SSH 用户名无效")
    known = _local_file(path.parent, data["known_hosts"])
    identity = _local_file(path.parent, data["identity_file"])
    args = ["/usr/bin/ssh", "-F", "/dev/null", "-T"]
    for option in (
        "BatchMode=yes", "IdentityAgent=none", "IdentitiesOnly=yes",
        "StrictHostKeyChecking=yes", "GlobalKnownHostsFile=/dev/null",
        "UserKnownHostsFile=" + known, "UpdateHostKeys=no", "VerifyHostKeyDNS=no",
        "ClearAllForwardings=yes", "ForwardAgent=no", "ForwardX11=no",
        "AddKeysToAgent=no", "PermitLocalCommand=no", "ControlMaster=no",
        "ControlPath=none", "PasswordAuthentication=no", "KbdInteractiveAuthentication=no",
        "ConnectTimeout=4", "ServerAliveInterval=8", "ServerAliveCountMax=2",
    ):
        args.extend(["-o", option])
    args.extend(["-i", identity, "-p", str(data["ssh_port"]),
                 data["ssh_user"] + "@" + data["ssh_host"], "nas-board"])
    return Relay(data["board_host"].lower(), data["board_port"], tuple(args))


class BoardConnection(http.client.HTTPSConnection):
    """Transport TLS bytes over SSH stdio. Credentials stay inside TLS."""

    def __init__(self, host, port, *, relay, context, timeout=8):
        if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
            raise ValueError("需要严格 TLS 验证")
        super().__init__(host, port, context=context, timeout=timeout)
        if (self.host, self.port) != (relay.host, relay.port):
            raise ValueError("中继目的地址不匹配")
        self._command = relay.command
        self._child = None

    def connect(self):
        if self._tunnel_host:
            raise ValueError("不支持代理")
        left, right = socket.socketpair()
        try:
            with right:
                self._child = subprocess.Popen(self._command, stdin=right, stdout=right,
                                               stderr=subprocess.DEVNULL)
            left.settimeout(self.timeout)
            self.sock = self._context.wrap_socket(left, server_hostname=self.host)
        except BaseException:
            left.close()
            self.close()
            raise

    def close(self):
        try:
            super().close()
        finally:
            if self._child is not None:
                child, self._child = self._child, None
                try:
                    child.wait(timeout=0.45)
                except subprocess.TimeoutExpired:
                    child.terminate()
                    try:
                        child.wait(timeout=0.4)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
