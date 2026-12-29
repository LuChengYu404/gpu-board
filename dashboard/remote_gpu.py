"""Bounded, read-only remote GPU telemetry. No credentials, URLs or task identifiers."""
import json
import os
from pathlib import Path
import select
import stat
import sys

from validation import _MAX_BYTES, _require, _unique_keys

CAPABILITY = b"gpu-board/remote-gpu-v1\n"
MAX_SOURCES = 4
MAX_FILE = 8192
ACCELERATORS = ("T4", "L4", "A100", "H100", "G4", "CPU", "TPU", "other")
PHASES = ("waiting", "requesting", "starting", "training", "evaluating",
          "transferring", "idle", "releasing", "check", "unknown")
TRACKS = ("base", "synthetic", "adapted", "direct_mix", "real_only")


def _count(n, limit=10**9):
    _require(type(n) is int and 0 <= n <= limit)


def _metric(n, low, high):
    _require(type(n) in (float, int) and low <= n <= high)


def _stamp(v, limit):
    _require(type(v) is int and 0 < v <= limit + 5)


def _shape(value, keys):
    _require(type(value) is dict and set(value) == set(keys.split()))


def _validate_one(item, stamp):
    _shape(item, "provider slot sampled_at account queue session gpu")
    _require(item["provider"] == "colab")
    _count(item["slot"], 99)
    _require(item["slot"] > 0)
    ts = item["sampled_at"]
    _stamp(ts, stamp)
    account = item["account"]
    _shape(account, "status sampled_at assignments balance_cu rate_cu_h accelerators")
    _stamp(account["sampled_at"], ts)
    _require(account["status"] in ("ok", "auth", "unavailable", "refreshing"))
    models = account["accelerators"]
    _require(type(models) is list and len(models) <= 16 and all(m in ACCELERATORS for m in models))
    if account["status"] == "ok":
        _count(account["assignments"], 1000)
        _require(len(models) <= account["assignments"])
        for field in ("balance_cu", "rate_cu_h"):
            if account[field] is not None:
                _metric(account[field], 0, 10**9)
    else:
        _require(not models and all(account[k] is None for k in ("balance_cu", "rate_cu_h", "assignments")))

    queue = item["queue"]
    if queue is not None:
        _shape(queue, "ready running done failed drain")
        for field in ("ready", "running", "done", "failed"):
            _count(queue[field])
        _require(type(queue["drain"]) is bool)

    session = item["session"]
    if session is not None:
        _shape(session, "phase updated_at track step steps")
        _stamp(session["updated_at"], ts)
        _require(session["phase"] in PHASES)
        _require(session["track"] is None or session["track"] in TRACKS)
        if session["steps"] is not None:
            _count(session["steps"])
            _require(session["steps"] > 0)
        if session["step"] is not None:
            _count(session["step"], session["steps"] or 10**9)

    gpu = item["gpu"]
    if gpu is not None:
        _shape(gpu, "sampled_at model util used_mib total_mib")
        _stamp(gpu["sampled_at"], ts)
        _require(gpu["model"] in ACCELERATORS and gpu["model"] not in ("CPU", "TPU"))
        if gpu["util"] is not None:
            _count(gpu["util"], 100)
        if gpu["total_mib"] is None:
            _require(gpu["used_mib"] is None)
        else:
            _count(gpu["total_mib"], 2**30)
            _require(gpu["total_mib"] > 0)
            if gpu["used_mib"] is not None:
                _count(gpu["used_mib"], gpu["total_mib"])


def verified(items, stamp):
    """Discard invalid extensions, never a usable physical host report."""
    if type(items) is not list or len(items) > MAX_SOURCES:
        return []
    result, seen = [], set()
    for item in items:
        try:
            _validate_one(item, stamp)
        except (TypeError, ValueError, OverflowError):
            continue
        key = (item["provider"], item["slot"])
        if key not in seen:
            result.append(item)
            seen.add(key)
    return result


def _read_file(path):
    fd = os.open(Path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= MAX_FILE)
        raw = os.read(fd, MAX_FILE + 1)
        _require(len(raw) == info.st_size)
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    finally:
        os.close(fd)


def attach(raw, paths):
    """Read only administrator-selected local files. Never relay unfiltered bytes."""
    data = json.loads(raw)
    items = []
    for path in paths[:MAX_SOURCES]:
        try:
            items.append(_read_file(path))
        except (OSError, ValueError, RecursionError, OverflowError):
            continue
    sources = verified(items, data["sampled_at"])
    if not sources:
        return raw
    data["remote_gpus"] = sources
    enriched = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    return enriched if len(enriched) <= _MAX_BYTES else raw


def requested():
    """A fixed capability line on stdin. Old SSH collectors get their original schema."""
    try:
        fd = sys.stdin.fileno()
        if select.select([fd], [], [], 0.15)[0]:
            return os.read(fd, len(CAPABILITY) + 1) == CAPABILITY
    except (OSError, ValueError, AttributeError):
        pass
    return False


def describe_remote(item, source, host_stamp, now):
    """Separate clocks for the host, queue snapshot, cached account and VM signals."""
    account = item["account"]
    local_expiry = min(host_stamp, item["sampled_at"]) + 120
    local_ok = now < local_expiry
    idle = account["status"] == "ok" and account["assignments"] == 0
    account_expiry = account["sampled_at"] + (900 if idle else 180)
    account_ok = local_ok and now < account_expiry
    status = account["status"] if account_ok else "expired"
    if status == "ok":
        status = "unallocated" if idle else "allocated"
    queue = item["queue"] if local_ok else None
    session = item["session"] if local_ok else None
    if session and now >= session["updated_at"] + 120:
        session = dict(session, phase="unknown", track=None, step=None, steps=None)
    gpu = item["gpu"] if local_ok else None
    if gpu and (now >= gpu["sampled_at"] + 90 or
                (status == "unallocated" and account["sampled_at"] >= gpu["sampled_at"])):
        gpu = None
    return dict(provider=item["provider"], slot=item["slot"], source=source,
                monitor_only=True, eligible=False, status=status,
                sampled_at=item["sampled_at"], valid_until=local_expiry,
                account_at=account["sampled_at"], account_valid_until=account_expiry,
                account=account if account_ok else None, queue=queue, session=session, gpu=gpu)
