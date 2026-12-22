# 从离线镜像迁移

只需迁移一次。后续切换版本可直接使用私有镜像仓库，不用再导入 tar。

## 先准备配置和退路

1. 记录当前项目名、镜像标签、绑定地址、数据卷实际名称和服务端证书指纹，保存原 Compose 并备份数据卷。保留现有离线镜像。不要清空原项目、删除数据卷或启动第二个同时写入相同数据库的服务。
2. 在可信电脑上准备独立的配置目录。若旧版在镜像中内置了 `/app/devices.json` 与 `/app/auth.json`，从原构建目录取出这两个文件。先核对设备 ID 和认证角色。旧摘要兼容此版，保留原文件即可。**不要重新初始化生产凭据。**
3. 原先由代码指定的只读设备，必须在对应设备项显式加入 `"monitor_only":true` 并设置 `"policy":"reserved"`。如需进度，加入 `"experiment":{"name":"实验名称","period":1000}`，按实际验证步数替换示例。配置更新后，已有的上报协议、证书和角色凭据可继续使用。
4. 将两个配置文件放到 NAS 上的独立非公开目录，保证容器 UID 10001 可以读取，按只读方式挂载到 `/config`。只复制这两个配置文件，算力机和 Agent 的密钥留在使用方。

## 连接私有镜像仓库

按 [GitHub 官方说明](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)为有包读取权限的账户准备仅含 `read:packages` 的 classic PAT。在 Docker 客户端的镜像仓库登录界面使用 `ghcr.io`、GitHub 用户名和该令牌。不要将令牌贴入 Compose、Git、聊天或命令历史。先确认 Docker 主机能拉取目标标签，再切换服务。若 Docker 管理界面不支持保存私有仓库凭据，应先解决认证问题再迁移。

## 一次切换

在原项目中编辑 Compose。保留项目名称、原地址、`BOARD_ORIGIN` 和 `board_data:/data`。镜像改为 `ghcr.io/luchengyu404/gpu-board:stable`，并在该服务现有的 `volumes` 中增加一条使用 NAS 实际绝对路径的挂载，例如 `/path/to/board-config:/config:ro`。可对照 [compose.yaml](../compose.yaml)，不要让默认的回环地址覆盖现有绑定。

重新部署原项目，检查服务日志中的证书指纹仍与迁移前一致。刷新页面，等待节点上报，核对设备、人工标记、只读限制、Agent 状态查询与训练进度。重建后空闲观察期会重新计时。指纹异常时先停止切换并核实原卷是否正确挂载。

## 之后更新和回退

1. 确认版本工作流已成功。跟随 `stable` 时，在原项目中勾选拉取镜像并重新部署。固定版本时先把镜像标签换成目标版本。
2. 若有命令行管理权限，在相同 Compose 项目和环境下可运行 `docker compose pull board && docker compose up -d --no-deps board`。
3. 若新版异常，改回此前已验证的版本标签或 digest，保留原卷和配置。首次迁移异常时恢复原 Compose 和离线镜像，取消拉取远端。生产更新前先确认目标版本与当前数据库结构兼容。
