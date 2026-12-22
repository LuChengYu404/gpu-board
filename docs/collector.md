# 算力机主动上报

将整个 `dashboard/` 目录放在算力机上，保留 `validation.py` 等同级模块。在其上一级目录运行下面的命令。把示例地址、节点 ID 和本地路径换成实际值，密钥文件仅供本节点读取。

```bash
export GPU_BOARD_CA_FILE="$PWD/private/board.crt"
python3 dashboard/publish.py --id worker --url https://192.168.50.10:8787 \
  --token-file ./private/node-worker.key --interval 5
```

地址中的示例私网 IP 要替换为服务端的 `BOARD_IP`，证书应包含该 IP 并核对过指纹。

省略 `--interval` 时只上报一次。循环时跳过错过的采样，不补发。HTTPS 默认验证系统信任链和主机名。私有 CA 可设置 `GPU_BOARD_CA_FILE=/path/to/ca.pem`。仅允许本机回环地址使用 HTTP。

- `--gpu-only` 将 CPU 和主机内存字段设为空值。
- `--port 9000` 只测试本机 TCP 能否连接。看板的设备配置需设置对应 `port`。
- `--progress-dir ./run` 从本地记录读取进度。看板的设备配置需包含 `"experiment":{"name":"示例训练","period":100}`，其中 `period` 是验证间隔步数。

## 进度格式

`status.json` 示例为 `{"stage":"training","step":42,"time":"2025-01-01 12:34:56","loss":0.5}`。时间使用本机时区，也可用整数 Unix 秒。可选的 `train.jsonl` 每行包含 `t` 或 `step`、`time` 和训练指标。验证历史 `history.json` 为含 `step` 和 `ema` 的对象数组。完成后可从 `complete.json` 补读步数。使用 `python3 dashboard/progress.py ./run` 预览上报字段。原始日志和权重留在本机。

## 可选的受限 SSH 中继

仅当已有专用 SSH 账号、核验过的主机密钥，以及只允许固定命令 `nas-board` 接通看板 TLS 端口的中继时使用。保留 HTTPS 地址，设置 `GPU_BOARD_CA_FILE`，并追加 `--relay-config ./private/relay.json`。中继模式需要类 Unix 系统和 `/usr/bin/ssh`。脚本不会更改远端授权。

```json
{
  "board_host": "192.168.50.10",
  "board_port": 8787,
  "ssh_host": "relay.example",
  "ssh_port": 22,
  "ssh_user": "reporter",
  "known_hosts": "known_hosts",
  "identity_file": "relay_key"
}
```

地址和端口必须与看板 URL 一致。两个 SSH 文件路径相对于配置文件解析，请使用无空格的本地路径。密钥与配置保存在仓库外。
