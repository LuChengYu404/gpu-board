"""Linux SSH forced command. Only the administrator supplies the local arguments."""
import argparse
import os
from pathlib import Path
import re
import sys


def main():
    # Never split, evaluate or pass through the client's requested command.
    if os.environ.get("SSH_ORIGINAL_COMMAND") != "gpu-status":
        return 64
    os.environ.clear()
    os.environ.update(PATH="/usr/bin:/bin", LANG="C.UTF-8")
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--id", required=True)
    parser.add_argument("--gpu-only", action="store_true")
    parser.add_argument("--progress-dir", type=Path)
    parser.add_argument("--remote-gpu-file", type=Path, action="append", default=[])
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", args.id):
        return 64
    if args.progress_dir is not None and not args.progress_dir.is_absolute():
        return 64

    # Use the same field filtering as the push client, without its network calls.
    dashboard = Path(__file__).resolve().parents[1] / "dashboard"
    os.chdir(dashboard)
    sys.path.insert(0, str(dashboard))
    from publish import _payload
    from validation import _MAX_BYTES
    raw = _payload(args.id, None, progress_dir=args.progress_dir, gpu_only=args.gpu_only)
    if args.remote_gpu_file:
        from remote_gpu import MAX_SOURCES, attach, requested
        if len(args.remote_gpu_file) > MAX_SOURCES or not all(p.is_absolute() for p in args.remote_gpu_file):
            return 64
        if requested():
            raw = attach(raw, args.remote_gpu_file)
    if len(raw) > _MAX_BYTES:
        return 1
    sys.stdout.buffer.write(raw)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        # No traceback, server paths or raw diagnostics on the SSH channel.
        sys.exit(1)
