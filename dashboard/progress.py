"""Read a bounded, numeric summary of local training progress."""
import argparse
from datetime import datetime
import json
import math
from pathlib import Path

_LIMIT = 32 * 1024
_STAGES = ("training", "validating", "starting", "stopped", "complete", "yield", "waiting")


def _record(line):
    try:
        value = json.loads(line)
        return value if isinstance(value, dict) else {}
    except (ValueError, RecursionError):
        return {}


def _read(path, limit):
    if path.is_symlink() or not path.is_file():
        return b""
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    return raw if len(raw) <= limit else b""


def _metric(value):
    if type(value) in (int, float) and 0 <= value < 1e12 and math.isfinite(value):
        return float(value)
    return None


def _step(value):
    return value if type(value) is int and 0 <= value < 2**53 else None


def _timestamp(row):
    value = row.get("time", row.get("updated_at"))
    try:
        if isinstance(value, str):
            value = int(datetime.strptime(value, "%Y-%m-%d %H:%M:%S").timestamp())
        return _step(value) or None
    except (ValueError, OSError, OverflowError):
        return None


def _tail(path):
    try:
        if path.is_symlink() or not path.is_file():
            return ()
        with path.open("rb") as stream:
            start = max(0, stream.seek(0, 2) - _LIMIT)
            stream.seek(start)
            lines = stream.read(_LIMIT).splitlines()
            return reversed(lines[1:] if start else lines)
    except OSError:
        return ()


def _history(folder, step):
    try:
        history = json.loads(_read(folder / "history.json", 128 * 1024))
    except (OSError, ValueError, RecursionError):
        return {}, None
    if not isinstance(history, list):
        return {}, None
    metrics = {}
    for row in history:
        if isinstance(row, dict):
            t, score = _step(row.get("step")), _metric(row.get("ema"))
            if t is not None and t <= step and score is not None:
                metrics[t] = score
    if not metrics:
        return {}, None
    previous = max(metrics)
    return {"step": previous, "ema": metrics[previous]}, min(metrics.values())


def read_progress(root):
    """Publish only known fields. A missing or incomplete snapshot is optional."""
    folder = Path(root)
    try:
        status = _record(_read(folder / "status.json", _LIMIT))
    except OSError:
        return None
    step, updated = _step(status.get("step")), _timestamp(status)
    if updated is None:
        return None
    if step is None:
        step = _step(status.get("resume_step"))
    stage = status.get("stage")
    if stage == "validated":
        stage = "waiting"
    stage = stage if stage in _STAGES else "unknown"
    dev = status.get("last_dev")
    dev = dev if isinstance(dev, dict) else {}
    best = status.get("best_ema", status.get("best"))
    best = _metric(best.get("mae") if isinstance(best, dict) else best)
    if stage == "complete" and step is None:
        try:
            final = _record(_read(folder / "complete.json", _LIMIT))
            step = _step(final.get("step"))
        except OSError:
            pass
    loss, lr = _metric(status.get("loss")), _metric(status.get("lr"))
    durations = {}
    for line in _tail(folder / "train.jsonl"):
        row = _record(line)
        t, stamp = _step(row.get("t", row.get("step"))), _timestamp(row)
        if t is None or stamp is None:
            continue
        if step is None and stamp <= updated:
            step = t
        # A newer log line must never revive a stopped or validating run.
        if stage == "training" and (step is None or t >= step) and stamp >= updated:
            step, updated = t, stamp
            if _metric(row.get("loss")) is not None:
                loss = float(row["loss"])
            if _metric(row.get("lr")) is not None:
                lr = float(row["lr"])
        if t == step and stamp <= updated and stage in ("validating", "waiting", "stopped", "complete"):
            if loss is None:
                loss = _metric(row.get("loss"))
            if lr is None:
                lr = _metric(row.get("lr"))
        seconds = _metric(row.get("seconds"))
        if step is not None and t <= step and stamp <= updated and seconds:
            durations.setdefault(t, seconds)
            if len(durations) == 50:
                break
    if step is None:
        return None
    if not dev and stage in ("validating", "waiting", "stopped", "complete"):
        dev, historical_best = _history(folder, step)
        if best is None:
            best = historical_best
    average = _metric(sum(durations.values()) / len(durations)) if durations else None
    return dict(stage=stage, step=step, loss=loss, updated_at=updated,
                last_dev_step=_step(dev.get("step")), last_dev_ema=_metric(dev.get("ema")),
                best_ema=best, lr=lr, seconds_per_step=average)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="预览允许发送的本地进度字段")
    parser.add_argument("directory", type=Path)
    print(json.dumps(read_progress(parser.parse_args().directory), allow_nan=False))
