"""Read-only, multi-GPU telemetry from a local node or trusted SSH alias."""
import csv
import math
import re
import shlex
import subprocess
import sys

_QUERY = "--query-gpu=index,uuid,name,memory.total,memory.used,utilization.gpu,power.draw,temperature.gpu"
_APPS = "--query-compute-apps=gpu_uuid,pid"
_FORMAT = "--format=csv,noheader,nounits"
_HOST = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,252}")
_UUID = re.compile(r"GPU-[A-Za-z0-9-]{1,80}")


def _commands(system, port):
    """Return argv. Only a range-checked integer port may vary in these scripts."""
    if system == "windows":
        # cmd's && only emits a success marker on exit 0. No PowerShell variables
        # to expand when SSH itself uses PowerShell as its login shell.
        script = (
            "Write-Output 'CM_READY'; "
            f"cmd.exe /d /c 'nvidia-smi.exe {_QUERY} {_FORMAT} && echo CM_END_GPU'; "
            "Write-Output 'CM_PIDS'; "
            f"cmd.exe /d /c 'nvidia-smi.exe {_APPS} {_FORMAT} && echo CM_END_PIDS'; "
        )
        if port is not None:
            script += (
                f"try {{ [System.Net.Sockets.TcpClient]::new('127.0.0.1',{port}).Close(); "
                "Write-Output 'CM_PORT 1' } catch { Write-Output 'CM_PORT 0' }; "
            )
        return ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script + "exit 0"]

    script = f"""
    echo CM_READY
    if command -v nvidia-smi >/dev/null 2>&1; then
        nvidia-smi {_QUERY} {_FORMAT} 2>/dev/null && echo CM_END_GPU
        echo CM_PIDS
        nvidia-smi {_APPS} {_FORMAT} 2>/dev/null && echo CM_END_PIDS
    else
        echo CM_NO_SMI
    fi
    awk '/^MemTotal:|^MemAvailable:/ {{print $1,$2}}' /proc/meminfo
    for sample in 1 2; do
        awk '/^cpu / {{print "CM_CPU",$2,$3,$4,$5,$6,$7,$8,$9;exit}}' /proc/stat
        if [ "$sample" = 1 ]; then sleep 0.2; fi
    done
    """
    if port is not None:
        # Connect and close. No model requests or authentication data.
        script += f"""
        python3 -I -S -B -c 'import socket
with socket.socket() as sock:
    sock.settimeout(1)
    print("CM_PORT", int(sock.connect_ex(("127.0.0.1", {port})) == 0))'
        """
    return ["sh", "-c", script + "\nexit 0"]


def _ssh(host, system, argv, timeout):
    command = subprocess.list2cmdline(argv) if system == "windows" else shlex.join(argv)
    return ["ssh", "-T", "-a", "-x", "-S", "none",
            "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "UpdateHostKeys=no", "-o", "ClearAllForwardings=yes",
            "-o", "AddKeysToAgent=no", "-o", "PermitLocalCommand=no",
            "-o", "ConnectionAttempts=1", "-o", f"ConnectTimeout={math.ceil(timeout)}",
            host, command]


def _number(raw, cast=int):
    try:
        value = cast(raw.strip())
        return value if math.isfinite(value) else None
    except (ValueError, OverflowError):
        return None


def _devices(lines):
    """Never expose partial inventories or ambiguous device IDs as free GPUs."""
    if lines.count("CM_END_GPU") != 1:
        return []
    devices = []
    indices, uuids = set(), set()
    for line in lines[:lines.index("CM_END_GPU")]:
        if not line:
            continue
        row = next(csv.reader([line], skipinitialspace=True))
        if len(row) != 8 or not re.fullmatch(r"[0-9]{1,6}", row[0].strip()):
            return []
        index, uuid = int(row[0]), row[1].strip()
        if not _UUID.fullmatch(uuid) or index in indices or uuid in uuids:
            return []
        indices.add(index)
        uuids.add(uuid)
        devices.append({
            "index": index, "uuid": uuid, "name": row[2].strip()[:120] or None,
            "total_mib": _number(row[3]), "used_mib": _number(row[4]),
            "util": _number(row[5]), "power_w": _number(row[6], float),
            "temp_c": _number(row[7]), "compute_pids": None,
        })
    return sorted(devices, key=lambda gpu: gpu["index"])


def _processes(devices, lines):
    """Assign PIDs only after validating the entire result of the second query."""
    if not devices or lines.count("CM_PIDS") != 1 or lines.count("CM_END_PIDS") != 1:
        return None
    start, stop = lines.index("CM_PIDS"), lines.index("CM_END_PIDS")
    if not lines.index("CM_END_GPU") < start < stop:
        return None
    groups = {gpu["uuid"]: set() for gpu in devices}
    for line in lines[start+1:stop]:
        if not line:
            continue
        row = next(csv.reader([line], skipinitialspace=True))
        if (len(row) != 2 or row[0].strip() not in groups
                or not re.fullmatch(r"[1-9][0-9]{0,11}", row[1].strip())):
            return None
        groups[row[0].strip()].add(int(row[1]))
    for gpu in devices:
        gpu["compute_pids"] = sorted(groups[gpu["uuid"]])
    return sorted(set().union(*groups.values()))


def _read_metrics(result, lines, port):
    devices = _devices(lines)
    result["gpus"] = devices
    result["compute_pids"] = _processes(devices, lines)
    if devices:
        # Preserve the original single-device view and aggregate process list.
        result["gpu"] = {k: v for k, v in devices[0].items() if k not in ("uuid", "compute_pids")}
    errors = []
    memory, samples = {}, []
    for line in lines:
        parts = line.split()
        if len(parts) == 2 and parts[0] in ("MemTotal:", "MemAvailable:") and parts[1].isdigit():
            memory[parts[0]] = int(parts[1])
        if len(parts) == 9 and parts[0] == "CM_CPU" and all(x.isdigit() for x in parts[1:]):
            ticks = list(map(int, parts[1:]))
            samples.append((sum(ticks), ticks[3] + ticks[4]))
        if port is not None and line in ("CM_PORT 0", "CM_PORT 1"):
            result["port_open"] = line == "CM_PORT 1"
    if len(samples) == 2:
        total = samples[1][0] - samples[0][0]
        idle = samples[1][1] - samples[0][1]
        if total > 0 and 0 <= idle <= total:
            result["cpu_pct"] = round(100 * (total - idle) / total, 1)
    if "MemTotal:" in memory:
        total = memory["MemTotal:"]
        result["ram_total_gib"] = round(total / 1048576, 2)
        if 0 <= memory.get("MemAvailable:", -1) <= total:
            result["ram_used_gib"] = round((total - memory["MemAvailable:"]) / 1048576, 2)
    if not devices and not ("CM_NO_SMI" in lines and (memory or samples)):
        errors.append("未取得 GPU 数据")
    if devices and result["compute_pids"] is None:
        errors.append("GPU 计算进程未知")
    if port is not None and result["port_open"] is None:
        errors.append("未取得端口状态")
    result["error"] = "，".join(errors) or None


def _probe(node, timeout, local):
    result = dict.fromkeys(("online", "gpu", "compute_pids", "cpu_pct", "ram_used_gib",
                            "ram_total_gib", "port_open", "error"))
    result["gpus"] = []
    try:
        system = node.get("os", "windows" if local and sys.platform == "win32" else "linux")
        port = node.get("port")
        if system not in ("linux", "windows"):
            raise ValueError
        if port is not None and (type(port) is not int or not 1 <= port <= 65535):
            raise ValueError
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError
        args = _commands(system, port)
        if not local:
            host = node.get("host")
            if not host:
                result["error"] = "未配置 SSH 别名"
                return result
            if not isinstance(host, str) or not _HOST.fullmatch(host):
                raise ValueError
            args = _ssh(host, system, args, timeout)
        proc = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                              encoding="utf-8", errors="replace", timeout=timeout, check=False)
        lines = [line.strip() for line in proc.stdout.splitlines()]
        if proc.returncode != 0 or "CM_READY" not in lines:
            if local:
                result["error"] = "本地采集命令不可用"
                return result
            result["online"] = False if proc.returncode == 255 else None
            reason = proc.stderr.lower()
            if "host key" in reason or "identification has changed" in reason:
                result["error"] = "SSH 主机身份未核验"
            elif "permission denied" in reason:
                result["error"] = "SSH 身份认证失败"
            elif proc.returncode == 255:
                result["error"] = "SSH 连接失败"
            else:
                result["error"] = "远端采集命令不可用"
            return result
        result["online"] = True
        _read_metrics(result, lines[lines.index("CM_READY") + 1:], port)
    except subprocess.TimeoutExpired:
        result.update(online=False, error="本地探测超时" if local else "SSH 探测超时")
    except FileNotFoundError:
        result["error"] = "未找到采集所需的命令行工具" if local else "未找到 SSH 客户端"
    except (AttributeError, ValueError, TypeError, OverflowError):
        result["error"] = "采集数据格式错误" if result["online"] else "节点配置无效"
    except Exception:
        # Do not leak connection details or raw SSH diagnostics into the dashboard.
        result["error"] = "采集失败"
    return result


def probe_node(node, timeout=8) -> dict:
    """SSH probe. port_open is TCP only. A GPU's unknown compute_pids is None."""
    return _probe(node, timeout, local=False)


def probe_local(node, timeout=8) -> dict:
    """Local Linux or Windows probe. Does not access SSH, including any host alias."""
    return _probe(node, timeout, local=True)
