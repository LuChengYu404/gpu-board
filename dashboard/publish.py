#!/usr/bin/env python3
"""Send local telemetry to a NAS dashboard. Never receives or executes tasks."""
import argparse
import http.client
import json
import math
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import time
from urllib.parse import urlsplit

from report import _sample


def _destination(url):
    # Reject ambiguous authority strings before normalizing the URL.
    if any(ch.isspace() or ord(ch) < 32 or ch in "@?#\\\x7f" for ch in url):
        raise ValueError
    parts = urlsplit(url)
    if (parts.scheme not in ("https", "http") or parts.path not in ("", "/")
            or not re.fullmatch(r"(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?",
                                parts.netloc) or parts.port == 0):
        raise ValueError
    if parts.scheme == "http":
        if parts.hostname not in ("127.0.0.1", "localhost"):
            raise ValueError
        # Do not resolve localhost via DNS for plain HTTP.
        return ("http", "127.0.0.1", parts.port)
    return ("https", parts.hostname, parts.port)


def _local_path(value):
    if not value or "://" in value or value.startswith(("//", "\\\\")):
        raise argparse.ArgumentTypeError("请指定本机路径")
    return Path(value).expanduser()


def _payload(node_id, port, *, progress_dir=None, gpu_only=False):
    raw = _sample(node_id)
    if port is None and progress_dir is None and not gpu_only:
        return raw
    data = json.loads(raw)
    if gpu_only:
        # Keep the wire schema while withholding host counters.
        for name in ("cpu_pct", "ram_used_gib", "ram_total_gib"):
            data[name] = None
    if progress_dir is not None:
        from progress import read_progress
        progress = read_progress(progress_dir)
        if progress and progress["updated_at"] <= data["sampled_at"] + 10:
            data["progress"] = progress
    if port is not None:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                data["port_open"] = True
        except OSError:
            data["port_open"] = False
    return json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")


def _post(destination, node_id, token_file, port, *, progress_dir=None, gpu_only=False, relay=None):
    # Reread on every sample so the token can be rotated without a restart.
    token = token_file.read_text(encoding="ascii").rstrip("\r\n")
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
        raise ValueError
    scheme, host, dest_port = destination
    # Direct HTTPS uses system trust roots unless a private CA is supplied.
    connection = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    ca = os.getenv("GPU_BOARD_CA_FILE")
    options = {}
    if scheme == "https" and ca:
        options["context"] = ssl.create_default_context(cafile=str(_local_path(ca)))
    if relay is not None:
        if scheme != "https" or not ca:
            raise ValueError("中继需要 HTTPS 和 GPU_BOARD_CA_FILE")
        from relay import BoardConnection
        connection = BoardConnection
        options["relay"] = relay
    payload = _payload(node_id, port, progress_dir=progress_dir, gpu_only=gpu_only)
    client = connection(host, dest_port, timeout=8, **options)
    try:
        client.request("POST", "/api/report/" + node_id, body=payload, headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + token,
        })
        with client.getresponse() as response:
            return response.status == 200
    finally:
        client.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="从算力机单向上报资源，不接收命令。", allow_abbrev=False)
    parser.add_argument("--id", required=True, help="看板中的节点 ID")
    parser.add_argument("--url", required=True, help="HTTPS 站点根地址或本机 HTTP 隧道地址")
    parser.add_argument("--token-file", type=_local_path, required=True, help="本节点上报密钥文件")
    parser.add_argument("--interval", help="循环间隔秒数。省略时仅发送一次")
    parser.add_argument("--port", help="可选，仅测试本机 127.0.0.1 的 TCP 端口")
    parser.add_argument("--gpu-only", action="store_true", help="不发送 CPU 和主机内存指标")
    parser.add_argument("--progress-dir", type=_local_path, help="从本机目录读取训练进度")
    parser.add_argument("--relay-config", type=_local_path, help="可选的受限 SSH 中继配置文件")
    args, extra = parser.parse_known_args(argv)
    if extra or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", args.id):
        parser.error("节点 ID 无效或存在不支持的参数")
    if args.interval is not None and not re.fullmatch(r"[1-9][0-9]{0,5}", args.interval):
        parser.error("间隔应为 1 至 999999 的整数秒")
    if args.port is not None:
        if not re.fullmatch(r"[1-9][0-9]{0,4}", args.port) or int(args.port) > 65535:
            parser.error("端口应为 1 至 65535 的整数")
        args.port = int(args.port)
    try:
        destination = _destination(args.url)
    except ValueError:
        parser.error("请使用不含凭据的 HTTPS 根地址，或仅在 127.0.0.1、localhost 使用 HTTP")

    relay = None
    if args.relay_config is not None:
        if destination[0] != "https" or not os.getenv("GPU_BOARD_CA_FILE"):
            parser.error("中继需要 HTTPS 和 GPU_BOARD_CA_FILE")
        from relay import load_relay
        try:
            relay = load_relay(args.relay_config)
        except (OSError, ValueError, TypeError, RecursionError, RuntimeError):
            parser.error("中继配置无效，请检查文件与字段")
        if (destination[1], destination[2] or 443) != (relay.host, relay.port):
            parser.error("URL 与中继固定目的地址不一致")

    # Anchor to the first start. A slow sample or request skips missed ticks.
    interval = int(args.interval or 0)
    next_start = time.monotonic()
    while True:
        try:
            sent = _post(destination, args.id, args.token_file, args.port,
                         progress_dir=args.progress_dir, gpu_only=args.gpu_only, relay=relay)
        except Exception:
            # Never print request headers, server responses, or raw exceptions.
            sent = False
        if not sent:
            print("上报失败，请检查本机采集、节点密钥、网络和接收端配置。", file=sys.stderr)
        if not interval:
            return 0 if sent else 1
        next_start += interval
        now = time.monotonic()
        if next_start < now:
            next_start += math.ceil((now - next_start) / interval) * interval
        time.sleep(next_start - now)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
