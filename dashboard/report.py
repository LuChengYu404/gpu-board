"""Collect the minimal telemetry snapshot accepted by the board."""
import json
import time
import probe
from validation import _ID, _HOST_FIELDS, _GPU_FIELDS, _ERRORS, _MAX_BYTES, _require, _validate


def _sample(node_id):
    sampled_at = int(time.time())
    raw = probe.probe_local({})
    online = raw["online"] is True
    error = raw.get("error")
    if not online:
        error = "本机采集失败"
    elif error is not None and error not in _ERRORS:
        error = "部分指标不可用"
    # Project known fields both at the host level and on every GPU.
    data = {key: raw.get(key) if online else None for key in _HOST_FIELDS}
    data.update(id=node_id, sampled_at=sampled_at, online=online, error=error,
                gpus=[{k: gpu[k] for k in _GPU_FIELDS} for gpu in raw["gpus"]] if online else [])
    _validate(data, node_id)
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    _require(len(payload) <= _MAX_BYTES)
    return payload
