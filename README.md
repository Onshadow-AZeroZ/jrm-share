# JRM Share

JRM Share（Jasna Remote Manager Share）把本地视频管理和远程单 GPU 计算分开。管理员签发受邀令牌，用户从本地客户端选取视频、配置处理参数、验收并保存成果。

[1.5 Native Worker 安装、切换与回退](docs/native-worker.md) · [1.4 传输设置与 BBR 指南](docs/transfer-1.4.md)

## 在 Container Manager 部署

在「容器」页面选择镜像并创建容器。在高级设置填写端口、挂载和环境变量，启用自动重启。服务器和客户端可以部署在不同的机器上。 [Container Manager 创建容器说明](https://kb.synology.com/en-my/DSM/help/ContainerManager/docker_container?version=7)

### GPU 服务端

镜像为 `registry.cn-hangzhou.aliyuncs.com/test_lib/jrm-share-server:standalone-1.5.0`。私有仓库需要在容器管理器里登录。该镜像包含 API、Worker、PostgreSQL 和 HTTPS 网关。宿主机需要 Linux AMD64、NVIDIA Container Toolkit、已激活的 Jasna v0.12.3 和模型。容器管理器需能把 NVIDIA GPU 分配给容器。

| 设置 | 填写内容 |
| --- | --- |
| 端口 | 宿主机 `8443/TCP` → 容器 `8443/TCP` |
| 环境变量 | `JRM_ADDRESS` 填浏览器使用的服务器 IP，例如 `192.168.1.50` |
| 数据挂载 | 空的可写目录 → `/data` |
| Jasna 挂载 | Jasna 安装目录 → `/opt/jasna`，只读 |
| 模型及配置挂载 | Jasna 配置目录 → `/run/jasna-config`，只读 |
| GPU | 分配一块 NVIDIA GPU，沿用宿主机已有驱动和 Toolkit |

启动后，从 `/data` 对应的宿主机目录取得 `jrm-root-ca.crt`。也可以在容器日志里复制「JRM HTTPS 根证书」下的完整 PEM 文本（含 BEGIN 和 END 行），用文本编辑器保存为 `jrm-root-ca.crt`。从自己的容器取得证书后，将它导入访问设备的受信任根证书库。打开 `https://服务器IP:8443/admin/`，用日志里的「JRM 初始化码」设置管理员用户名和密码。初始化完成后，后续访问直接登录。监控、任务队列设置、用户权限和访问令牌可在管理页配置。

新地址或端口按每台服务器单独配置。可以使用不同的宿主机端口，容器端口保持 `8443/TCP`。保留整个 `/data`，其中包含数据库、任务工作区及 HTTPS 证书。升级已有 Compose 部署前先做数据库备份，原 PostgreSQL 和工作区卷不会自动导入到单容器安装。

### 客户端

在 Container Manager 拉取 `azeroz/jrm-client:1.5.1`（AMD64），然后创建容器。也可以使用阿里云镜像 `registry.cn-hangzhou.aliyuncs.com/test_lib/jrm-share:1.5.1`。

| 设置 | 填写内容 |
| --- | --- |
| 端口 | 宿主机 `9080/TCP` → 容器 `8080/TCP` |
| 数据 | 专用可写目录 → `/data`，保留此目录供升级使用 |
| 视频 | 视频目录 → `/media/videos`，需要写回成果时使用读写挂载 |

默认保留镜像的运行用户，容器启动时会直接使用挂载目录。已有旧容器可保留原数据和视频挂载，重新创建时移除手动设置的 UID/GID。容器默认以 root 运行，适合在可信局域网内使用。

打开 `http://NAS的IP:9080/`，首次访问直接创建本地账户。升级时沿用原 `/data` 和已有账户，把容器端口改为 `8080`。客户端网页请仅在可信局域网访问，并在部署后及时创建账户。

在「设置」添加视频目录 `videos`，再到「服务器」填入服务端 HTTPS 地址和管理员签发的令牌。服务端使用内部 CA 时，在该服务器连接里上传**服务端**的根证书。

### 发布客户端到 Docker Hub

在 GitHub 仓库 Actions 设置中，添加变量 `DOCKERHUB_CLIENT_IMAGE`（例如 `你的命名空间/jrm-share`），以及密钥 `DOCKERHUB_USERNAME` 和有仓库写权限的 `DOCKERHUB_TOKEN`。运行 **Build and publish images** 工作流，填入版本并勾选 **Publish the client to Docker Hub**。发布包含 AMD64 和 ARM64 的客户端镜像。 [Docker Hub 发布配置](https://docs.docker.com/build/ci/github-actions)

## 文档

- [管理员部署、本地构建与更新](docs/admin.md)
- [客户端使用](docs/client.md)
- [安全边界及实现说明](docs/security.md)
- [故障排查和备份恢复](docs/operations.md)
- [验收及已知限制](docs/validation.md)
- [服务端 OpenAPI](docs/openapi-server.json)
- [客户端 OpenAPI](docs/openapi-client.json)
