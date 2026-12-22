"""Wire format shared by the board and telemetry clients."""
import re

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_MAX_BYTES = 65536
_HOST_FIELDS = ("cpu_pct", "ram_used_gib", "ram_total_gib")
_GPU_FIELDS = ("index", "uuid", "name", "total_mib", "used_mib", "util",
               "power_w", "temp_c", "compute_pids")
_ERRORS = ("未取得 GPU 数据", "GPU 计算进程未知", "部分指标不可用", "本机采集失败")


def _require(condition):
    if not condition:
        raise ValueError("上报数据无效")


def _number(value, low, high, integer=False):
    if value is not None:
        _require(type(value) is int or (not integer and type(value) is float))
        _require(low <= value <= high)


def _validate(data, node_id):
    _require(type(data) is dict and data.keys() == {
        "id", "sampled_at", "online", "gpus", "error", *_HOST_FIELDS})
    _require(_ID.fullmatch(node_id) and data["id"] == node_id)
    _require(type(data["sampled_at"]) is int and data["sampled_at"] > 0)
    _require(type(data["online"]) is bool)
    _require(data["error"] is None or data["error"] in _ERRORS)
    _number(data["cpu_pct"], 0, 100)
    _number(data["ram_total_gib"], 0.01, 2**24)
    _number(data["ram_used_gib"], 0, data["ram_total_gib"] or 2**24)
    devices = data["gpus"]
    _require(type(devices) is list and len(devices) <= 64)
    _require(data["online"] or not devices)
    indices, uuids = set(), set()
    for gpu in devices:
        _require(type(gpu) is dict and gpu.keys() == set(_GPU_FIELDS))
        index, uuid, name = gpu["index"], gpu["uuid"], gpu["name"]
        _require(type(index) is int and 0 <= index < 1000000 and index not in indices)
        _require(re.fullmatch(r"GPU-[A-Za-z0-9-]{1,80}", uuid) and uuid not in uuids)
        indices.add(index)
        uuids.add(uuid)
        _require(name is None or (type(name) is str and 0 < len(name) <= 120 and name.isprintable()))
        _number(gpu["total_mib"], 1, 2**30, integer=True)
        _number(gpu["used_mib"], 0, gpu["total_mib"] or 2**30, integer=True)
        _number(gpu["util"], 0, 100, integer=True)
        _number(gpu["power_w"], 0, 100000)
        _number(gpu["temp_c"], -100, 250, integer=True)
        pids = gpu["compute_pids"]
        if pids is not None:
            _require(type(pids) is list and len(pids) <= 1024)
            _require(all(type(pid) is int and 0 < pid < 10**12 for pid in pids))
            _require(len(pids) == len(set(pids)))


def _unique_keys(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result
