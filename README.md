# GPU Board

[![Tests](https://github.com/LuChengYu404/gpu-board/actions/workflows/image.yml/badge.svg)](https://github.com/LuChengYu404/gpu-board/actions/workflows/image.yml)

轻量的个人 GPU 看板。算力机主动向内网服务上报，浏览器和 Agent 读取同一份状态。NAS 只运行一个容器，使用 SQLite 保存标记和启动占用。项目代码与模型留在各自的工作目录。

| 组件 | 功能 |
| --- | --- |
| [看板](dashboard/) | 显存、利用率、功耗、计算进程、设备策略和训练进度。页面在前台每 5 秒刷新 |
| [采集器](docs/collector.md) | 在算力机上读取 NVIDIA 指标和可选的实验数值。支持独立令牌、HTTPS 和受限 SSH 中继 |
| [GPU Lab Skill](skills/gpu-lab/SKILL.md) | 查看状态、核对候选 GPU、临时占用整机、按提交准备 Git worktree。实验由已有的远程通道启动 |

## 如何发布和更新

[源码仓库](https://github.com/LuChengYu404/gpu-board)和 [GHCR 镜像](https://github.com/LuChengYu404/gpu-board/pkgs/container/gpu-board)均公开。Docker 主机可直接拉取镜像，无需登录 GitHub 或配置个人访问令牌（PAT）。看板仍在内网运行，设备清单、认证信息、证书和运行数据留在部署环境中。

**只有发布正式的 GitHub Release 才会更新 `stable`。** 推送到 `main` 会运行单元测试、Compose 检查和容器测试。单独推送 Git 标签、保存发布草稿或发布预览版都不会更新 `stable`。

先在 [Actions](https://github.com/LuChengYu404/gpu-board/actions) 确认 `main` 最新提交的检查全部通过。选择一个尚未使用且高于当前 `stable` 的版本号，格式为 `vX.Y.Z`。以下两种发布方式任选其一。

- 在 [GitHub Releases](https://github.com/LuChengYu404/gpu-board/releases/new) 创建新标签，目标选 `main`，填写发布说明，保持预发布选项未勾选，点击「Publish release」。
- 在仓库目录运行以下命令，将示例版本号换成本次发布的版本号。

```bash
gh release create v1.0.2 --target main --generate-notes
```

发布工作流会构建并测试 Linux amd64 镜像，通过后将版本标签和 `ghcr.io/luchengyu404/gpu-board:stable` 推送到 GHCR。工作流不访问 NAS。

- 已在 NAS 配置本地自动更新任务时，由 NAS 定期检查 `stable`，发现新镜像后拉取并重建看板服务。默认 Compose 仅运行看板。手动更新时，在绿联 Docker 原项目中重新部署并勾选「拉取最新镜像」。仅重启现有容器不会换镜像。
- 首次从旧版离线镜像切换或需要回退时，请先读[迁移与回退](docs/upgrade.md)。需要固定版本时，可使用版本标签或发布摘要中的镜像 digest。
- 若只有看板页面或服务端更新，无需同步算力机代码。若修改了采集器或 Skill，按需在对应机器更新 Git 工作区并测试兼容性。

## 本地试用

需要 Python 3.10+、Docker Compose v2 和能运行 Linux amd64 容器的 Docker 主机。Apple Silicon 上本地构建也可直接使用本机架构。仅使用 Python 标准库。

```bash
git clone https://github.com/LuChengYu404/gpu-board.git
cd gpu-board
python3 -B tools/init_config.py
docker build -t gpu-board:local .
BOARD_IMAGE=gpu-board:local docker compose up -d
docker compose logs board
```

默认只绑定 `127.0.0.1:8787`。配置工具在忽略提交的 `local/` 下生成两台示例设备和独立凭据。查看页面前，可从本地容器复制公有证书，与启动日志中的 SHA256 指纹核对。

```bash
docker compose cp board:/data/server.pem local/board.crt
openssl x509 -in local/board.crt -noout -fingerprint -sha256
python3 -B tools/open_board.py --url https://127.0.0.1:8787 --ca local/board.crt --admin-key local/keys/admin.key
```

查看工具会自动打开本机页面。它只监听回环地址，核验看板证书，用本机临时会话访问看板。关闭终端会结束查看。请勿向他人转发本机入口。

## 配置设备

在首次启动前，将 `.env.example` 复制为 `.env`，设置 `BOARD_IP` 为 Docker 主机的私网 IPv4 地址。更换已部署的地址前要安排证书更新。编辑 `local/config/devices.json`，按[配置样例](examples/devices.example.json)登记机器，随后运行 `python3 -B tools/init_config.py` 并重启看板服务。重复初始化时保留已有密钥。设备 ID 请保持唯一、稳定，且不要复用旧设备 ID。

- `local/config/` 只存设备清单与认证摘要，作为只读目录挂载到容器的 `/config`。容器用户 UID 10001 需可读。请把上层目录限制为仅管理员可访问。
- `local/keys/` 保存各角色的明文凭据。仅将 `node-<id>.key` 分给对应算力机。Agent 使用 `agent.key`，查看工具使用 `admin.key`。不要把整个密钥目录放进镜像、共享目录或 CI。
- `board_data` 数据卷保存 TLS 证书、私钥和 SQLite 数据库。首次启动会生成有效期 365 天的证书。请在到期前安排轮换并核对新指纹。
- 每张候选卡须无计算进程、利用率不高于 5%、显存数据可用且连续观测空闲至少 65 秒。相邻采样超过 55 秒将重新计时，120 秒未上报视为过期。临时占用只协调遵循协议的 Agent，启动前仍需在目标机复核。
- `policy` 可选 `open`、`short`、`paused`、`reserved`。需要强制只读时，同时设置 `monitor_only: true` 和 `policy: reserved`。即使 GPU 空闲，服务端也会拒绝修改只读设备的标记和申请占用。
- `experiment` 是可选的实验名与验证间隔。进度条只表示当前验证周期。采集器仅支持[约定的日志格式](docs/collector.md)。

## Agent 查询

在可访问看板的主机上设置以下变量。使用内网时，地址应与证书对应。查询只读取状态，完整流程见 [Skill](skills/gpu-lab/SKILL.md)。

```bash
export GPU_BOARD_URL=https://127.0.0.1:8787
export GPU_BOARD_CA_FILE="$PWD/local/board.crt"
export GPU_BOARD_TOKEN_FILE="$PWD/local/keys/agent.key"
python3 -B skills/gpu-lab/scripts/board_client.py status
```

## 开发检查

```bash
python3 -B -m unittest discover -s tests
docker compose config -q
docker build --platform linux/amd64 -t gpu-board:check .
python3 -B tools/test_image.py gpu-board:check
```

测试使用模拟数据和临时配置。容器测试会核验 HTTPS、角色认证、上报接口、标记持久化和重建后的证书复用。无需 GPU 或真实算力机。
