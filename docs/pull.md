# 从 NAS 主动查询 GPU

NAS 能直接通过 SSH 访问算力机时，可以在 NAS 上运行独立的采集器。它每隔几秒向每台机器请求一次 `gpu-status`，再通过 HTTPS 把快照写入看板。每台机器独立计时，超时会跳过错过的采样。无法建立这条 SSH 路径的机器仍可使用[主动上报](collector.md)。每个设备 ID 日常只保留一个采集来源。

## 1. 在 NAS 上准备配置

先按[看板安装说明](../README.md)登记设备。下面用 `worker` 和 `service` 两个示例 ID。所有真实配置和凭据均放在 NAS 的私有目录或受保护的卷里。不要把它们放进镜像、Git 或 CI。

| 容器内文件 | 内容 |
| --- | --- |
| `/config/collector.json` | 按[示例配置](../examples/collector.example.json)填写看板 HTTPS 根地址、轮询间隔秒数及设备列表 |
| `/config/board.crt` | 已核对指纹的看板公有证书或签发它的 CA 证书，PEM 格式 |
| `/vault/worker` | 仅供采集器连接该节点的 SSH 私钥 |
| `/vault/worker.token` | 看板初始化生成的 `node-worker.key` 内容，只能写入该设备的状态 |

每台机器都要有各自的 `/vault/<id>` 和 `/vault/<id>.token`。新装时在 NAS 上生成独立的 Ed25519 密钥对，给每台算力机分发对应的公钥。私钥与令牌权限设为 `0600`，目录设为 `0700`，所有者须与容器内读取文件的用户匹配。采集器只挂载配置和凭据两个只读目录，无需看板数据库、管理令牌、Agent 令牌或 Docker 套接字。

示例 IP 和公钥占位符需要全部替换。看板 URL 的主机名或 IP 必须与证书匹配。每台机器的 `host_key` 填服务器的 SSH 主机公钥，通常从该机可信控制台读取 `/etc/ssh/ssh_host_ed25519_key.pub` 的前两列，格式为 `ssh-ed25519 <Base64>`。不要填入 NAS 的登录公钥或末尾的注释。

## 2. 在算力机上限制授权

在 Linux 算力机安装 Python 3、OpenSSH 服务端和 NVIDIA 驱动。使用权限受限的本地账号，确认它能运行 `/usr/bin/nvidia-smi`。从可信版本中安装探针和依赖，保留下面的相对目录。仅允许管理员修改这些脚本和上级目录。

```text
/opt/gpu-board/
  probes/snapshot.py
  dashboard/probe.py
  dashboard/progress.py
  dashboard/publish.py
  dashboard/report.py
  dashboard/validation.py
  dashboard/remote_gpu.py  # 可选，启用远程 GPU 时安装
```

若要展示训练平台提供的 Colab 快照，请参阅[远程 GPU 扩展](remote-gpu.md)。已有节点可以保留原有强制命令。

将下面这一行追加到该账号的 `~/.ssh/authorized_keys`，保留原有授权。将 `from` 替换成服务器实际看到的 NAS 出口地址，末尾替换成该机器对应的 NAS 登录公钥。经过 NAT 时，多个客户端可能共用同一个出口，仍需独立密钥和固定命令。

```text
from="192.0.2.10",restrict,command="/usr/bin/timeout 4 /usr/bin/python3 -ISB /opt/gpu-board/probes/snapshot.py --id worker" ssh-ed25519 REPLACE_WITH_WORKER_LOGIN_KEY
```

该授权禁用交互终端与转发，探针只接受完整的 `gpu-status` 字符串。ID 和可选参数由设备管理员固定在强制命令里。客户端无法指定命令参数、路径或节点 ID。若只需 GPU 和训练进度，可将示例中的 `--id worker` 改为 `--id service --gpu-only --progress-dir /srv/example/outputs`。请给采集账号授予必要的日志只读权限，并在看板登记相应的 `experiment`。探针按[进度格式](collector.md#进度格式)提取阶段和数值，原始日志与权重留在本机。

需要在看板禁用派发和占用的节点，在设备配置中同时设置 `monitor_only: true` 和 `policy: reserved`。这项策略与 SSH 密钥的权限分别生效。

## 3. 启动并验证

下面是独立采集项目的 Compose 示例。将配置和凭据分别放在项目旁的 `private/config/` 与 `private/vault/`。已有独立卷时保留原卷并以只读方式挂载。选择与看板相同的正式版本，确认看板地址可从容器内访问。

```yaml
services:
  collector:
    image: ghcr.io/luchengyu404/gpu-board:collector-v1.2.0
    restart: unless-stopped
    init: true
    read_only: true
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    tmpfs: ["/tmp:rw,noexec,nosuid,nodev,size=8m"]
    volumes:
      - ./private/config:/config:ro
      - ./private/vault:/vault:ro
```

运行 `docker compose up -d` 和 `docker compose logs collector`。检查每台机器连续出现 `accepted`，再核对看板的设备 ID、GPU 标识、`sampled_at` 和可选训练进度。迁移旧上报时，确认新路径正常后再停用相应的旧定时任务，等最后一轮结束再撤销旧中继授权。

容器健康检查反映轮询循环是否在运行。即使某台机器关机，其他机器也能继续采样。检查设备在线状态时请以看板中的最新采样为准。遇到 `ssh` 错误先检查网络、主机公钥和来源限制，遇到 `snapshot` 检查节点 ID 和时钟，遇到 `board` 或 HTTP 错误检查证书、看板地址与节点令牌。

升级 NAS 采集镜像不会修改算力机的脚本。若已有探针接受相同的固定命令、返回兼容的 JSON，升级时可以直接沿用。需要更新探针时，在对应算力机单独核验并安装。
