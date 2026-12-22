#!/usr/bin/env python3
"""Query a GPU board and manage advisory startup holds. No job execution."""
import argparse
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import stat
import sys
import time
from urllib.parse import urlsplit


class BoardError(RuntimeError):
    """Messages safe to show to the user, never raw transport errors."""


def connect(url):
    """Only accept an HTTPS origin or local loopback HTTP. Never follow redirects."""
    if any(c.isspace() or ord(c) < 32 or c in "@?#\\\x7f" for c in url):
        raise ValueError
    dest = urlsplit(url)
    if (not re.fullmatch(r"(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?", dest.netloc)
            or dest.path not in ("", "/") or dest.port == 0):
        raise ValueError
    ca = os.environ.get("GPU_BOARD_CA_FILE")
    if dest.scheme == "https":
        context = ssl.create_default_context(cafile=str(Path(ca).expanduser()) if ca else None)
        return http.client.HTTPSConnection(dest.hostname, dest.port, timeout=8, context=context)
    if not ca and dest.scheme == "http" and dest.hostname in ("127.0.0.1", "localhost"):
        return http.client.HTTPConnection("127.0.0.1", dest.port, timeout=8)
    raise ValueError


def private_text(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), encoding="ascii") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 4096:
            raise ValueError
        if os.name == "posix" and info.st_mode & 0o077:
            raise BoardError("请将本地令牌和占用凭据的权限限制为仅本人可读写。")
        return stream.read(4097).strip()


def request(url, key, path, body=None):
    client = connect(url)
    try:
        token = private_text(key)
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
            raise ValueError
        client.request("POST" if body is not None else "GET", path,
                       body=json.dumps(body).encode() if body is not None else None,
                       headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                                "Cache-Control": "no-cache"})
        with client.getresponse() as response:
            if response.status != 200:
                raise BoardError(f"看板返回 HTTP {response.status}，请复查权限和最新状态。")
            raw = response.read(2**20 + 1)
            if len(raw) > 2**20:
                raise ValueError
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError
            return result
    finally:
        client.close()


def snapshot(url, key):
    data = request(url, key, "/status.json")
    if (data.get("mode") != "live" or type(data.get("now")) is not int
            or abs(time.time() - data["now"]) > 20 or not isinstance(data.get("devices"), list)):
        raise BoardError("需要实时快照，请检查时钟和看板连接。")
    if "ticket" in data or any("ticket" in row for row in data["devices"]):
        raise ValueError
    return data


def selectable(data, node, short):
    matches = [row for row in data["devices"] if row["id"] == node]
    if len(matches) != 1:
        raise BoardError("无法唯一识别设备。")
    row = matches[0]
    if row.get("monitor_only") is not False:
        raise BoardError("只读设备或权限未知，禁止派发。")
    if (row["online"] is not True or row["valid_until"] <= data["now"]
            or not -5 <= data["now"] - row["sampled_at"] < 120
            or not (row["policy"] == "open" or (row["policy"] == "short" and short is True))):
        raise BoardError("设备离线、数据过期或当前策略不允许此任务。")
    return row


def idle(gpu):
    # While a hold is active candidate_indices is empty. Recheck the exact GPU.
    return (gpu["no_compute_process"] is True and gpu["compute_pids"] == []
            and type(gpu["util"]) is int and 0 <= gpu["util"] <= 5
            and type(gpu["free_mib"]) is int and gpu["free_mib"] > 0
            and type(gpu["observed_idle_seconds"]) is int and gpu["observed_idle_seconds"] >= 65
            and isinstance(gpu["uuid"], str)
            and re.fullmatch(r"GPU-[A-Za-z0-9-]{1,80}", gpu["uuid"]) is not None)


def hold(args, url, key, receipt):
    row = selectable(snapshot(url, key), args.id, args.short)
    if (row["eligible"] is not True or row["claim"] is not None
            or row["revision"] != args.revision or not 1 <= args.minutes <= 30):
        raise BoardError("请复查候选状态、版本号和申请时长。")
    choices = [g["uuid"] for g in row["gpus"] if g["index"] in row["candidate_indices"] and idle(g)]
    gpu = args.gpu if args.gpu is not None else (choices[0] if len(choices) == 1 else None)
    if choices.count(gpu) != 1:
        raise BoardError("请用 --gpu 指定一张连续空闲的候选卡的完整 GPU UUID。")

    receipt.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Reserve the filename before contacting the board so duplicate owners cannot overwrite a ticket.
    try:
        fd = os.open(receipt, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise BoardError("本地已有同名凭据，请检查原占用或另取运行名。") from None
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            out = request(url, key, "/api/hold", dict(id=args.id, owner=args.owner,
                          minutes=args.minutes, short=args.short, revision=args.revision))
            claim = out["claim"]
            if (out["id"] != args.id or set(claim) != {"owner", "expires"}
                    or claim["owner"] != args.owner or type(claim["expires"]) is not int
                    or not re.fullmatch(r"[A-Za-z0-9_-]{43}", out["ticket"])):
                raise ValueError
            public = dict(id=args.id, gpu=gpu, claim=claim, revision=args.revision + 1)
            json.dump(dict(public, url=url, short=args.short, ticket=out["ticket"]), stream)
        return public
    except Exception:
        receipt.unlink(missing_ok=True)
        raise


def run(args):
    url = os.environ["GPU_BOARD_URL"]
    key = Path(os.environ["GPU_BOARD_TOKEN_FILE"]).expanduser()
    if args.action == "status":
        return snapshot(url, key)
    if (args.action not in ("hold", "check", "release")
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", args.id)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", args.owner)):
        raise ValueError
    folder = Path(os.environ.get("GPU_BOARD_STATE_DIR", key.parent / "holds")).expanduser()
    receipt = folder / (args.id + "." + args.owner + ".json")
    if args.action == "hold":
        return hold(args, url, key, receipt)
    record = json.loads(private_text(receipt))
    if (record["url"] != url or record["id"] != args.id or record["claim"]["owner"] != args.owner
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", record["ticket"])):
        raise ValueError
    if args.action == "check":
        state = snapshot(url, key)
        row = selectable(state, args.id, record["short"])
        matches = [g for g in row["gpus"] if g["uuid"] == record["gpu"]]
        if (row["claim"] != record["claim"] or row["revision"] != record["revision"]
                or row["claim"]["expires"] <= state["now"] + 15
                or len(matches) != 1 or not idle(matches[0])):
            raise BoardError("占用有变、将到期或目标 GPU 不可用，禁止启动。")
        return dict(row, target_gpu=record["gpu"])
    out = request(url, key, "/api/release", dict(id=args.id, ticket=record["ticket"]))
    if out.get("released") is not True:
        raise ValueError
    receipt.unlink()
    return dict(id=args.id, released=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="GPU 看板客户端")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status", help="只读获取设备和实验进度")
    for name in ("hold", "check", "release"):
        p = sub.add_parser(name)
        p.add_argument("id")
        p.add_argument("--owner", required=True, help="本次唯一运行名")
        if name == "hold":
            p.add_argument("--revision", type=int, required=True)
            p.add_argument("--minutes", type=int, default=5, help="占用 1 至 30 分钟")
            p.add_argument("--gpu", help="目标 GPU UUID，多张候选卡时必填")
            p.add_argument("--short", action="store_true", help="声明本次为可中断的短作业")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(run(args), ensure_ascii=False, indent=2, allow_nan=False))
    except BoardError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (ValueError, OSError, KeyError, TypeError, RuntimeError, http.client.HTTPException):
        print("无法确认状态，请检查看板地址、证书、令牌文件及占用凭据。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
