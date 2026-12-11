# 管理员部署指南

## 单容器部署

新安装请参阅 [Container Manager 部署](../README.md#在-container-manager-部署)。

## 已有 ACR Compose 部署

服务端默认项目名为 `jrm-share-server-acr`，数据库初始化和 Caddy 配置包含在 Compose 文件内。保留 Docker 的 `pgdata`、三个 `*_credentials`、`caddydata` 和 `caddyconfig` 数据卷。凭据卷由首次启动自动生成，随数据库备份一起安全保管。PostgreSQL 和 Caddy 的官方 AMD64 镜像副本使用服务端仓库的 `postgres-17-alpine` 与 `caddy-2-alpine` 标签。如有自管镜像，可用 `JRM_POSTGRES_IMAGE`、`JRM_CADDY_IMAGE` 覆盖。旧的源码部署继续使用它原来的 Compose 项目和卷。迁移时先执行数据库及数据卷备份。

## IP 直连与 HTTPS 端口

在 Compose 部署的 `.env` 中填写 `JRM_DOMAIN`（IP 或域名，省略端口）及 `JRM_HTTPS_PORT`（默认 443）。Compose 部署仅发布 HTTPS 端口。Caddy 从 `JRM_DOMAIN` 自动选取无 SNI 连接使用的证书。Caddy 容器内 HTTPS 端口固定为 443。

IP 直连使用 `JRM_TLS_DIRECTIVE="tls internal"`。启动后导出根证书：

```bash
docker compose exec -T gateway cat /data/caddy/pki/authorities/local/root.crt > jrm-share-root.crt
```

通过可信渠道把根证书交给访问设备。客户端在「代理与自定义 CA」粘贴其 PEM 内容，管理员浏览器使用访问设备的受信任根证书存储。访问地址为 `https://IP:端口`，管理页面加 `/admin/`。如果使用公网域名和公开证书，保持 Caddy 的公网 TLS 配置，并确保公网 443 可达以完成 TLS-ALPN 验证。

## 从源码构建及部署服务器

1. 在服务器安装 Docker 和 Compose，并为 Docker 配置 NVIDIA Container Toolkit。用宿主机驱动和 CUDA 兼容表核对实际 Jasna 安装包。准备 Jasna v0.12.3 可执行文件、模型和已授权配置。参考 [Jasna 云端部署](https://github.com/Kruk2/jasna/blob/v0.12.3/docs/en/cloud.md) 和 [CLI 文档](https://github.com/Kruk2/jasna/blob/v0.12.3/docs/en/cli.md)。
2. 设置域名的 A 或 AAAA 记录指向宿主机。公网需能访问 TCP 80 和 443 以便 Caddy 完成重定向和证书验证。在 `deploy/server/.env` 填写 `JRM_DOMAIN`、`JRM_JASNA_DIR`、`JRM_JASNA_CONFIG` 和可选的 `JRM_GPU_DEVICE`。删除错误的 AAAA 记录或正确配置 IPv6。
3. Worker 的 UID/GID 是 10001。允许它读取并遍历 Jasna 程序、模型及所需激活文件目录。优先用宿主机 ACL 赋予最小权限，保持程序目录和激活目录的只读挂载。若实际安装需要向模型缓存写入，单独挂载仅限 Worker 的必要目录。必要时用 `JRM_WORKER_BASE` 指定兼容的带 Python 3.13、APT 和相应运行库的 Debian Trixie 基础镜像。默认 Worker 镜像提供 Python、FFmpeg 和运行库，GPU 驱动库由 NVIDIA 容器运行时注入。
4. 使用下列命令生成数据库密码、启动源码版 Compose，之后进入 HTTPS 管理页按容器日志中的初始化码创建管理员。三个数据库角色分别用于 PostgreSQL 初始化、应用和 Worker。配置文件的业务项仅在初始化时导入，后续通过 Web 修改和导出。域名、端口、Jasna 程序路径、挂载及设备映射需要重建受影响容器。
5. 在「Jasna 环境」执行环境检测。CUDA 数值来自 NVIDIA 驱动，模型及实际 NVENC 编码需要用视频实跑验证。Jasna 若合法授权流程确需出站网络，按环境设置防火墙允许必要目的地，并在命令中叠加 `-f deploy/server/compose.egress.yaml`。做法应匹配已授权的部署方式。
6. Admin 后台支持通过 `JRM_ADMIN_CIDRS` 限制公网访问网段，填写用空格分隔的 IPv4/IPv6 CIDR，再重建网关。Admin HTTPS 会话需要浏览器信任证书。已有网关可终止 TLS，再通过 Docker 私网反代 `server:8080`，保持原 Host、确认可信转发链并独立限制 `/admin` 与 `/api/v1/admin`。使用现有证书时可替换 Caddyfile，配置 `tls /证书路径 /密钥路径`，仅给 Gateway 只读挂载。

```bash
cp deploy/server/.env.example deploy/server/.env
# 编辑 deploy/server/.env 后执行
./scripts/server-secrets.sh
docker compose -f deploy/server/compose.yaml up -d --build
docker compose -f deploy/server/compose.yaml logs server
```

## 用户模型权限

在「用户管理」创建或编辑账户，按修复、检测、二次修复、整片放大和补帧分组勾选模型。「允许全部」也包含将来新增的模型。修复或检测一项都没选时，用户无法提交任务。其他分组可以关闭处理。LTX 自动分配同时需要所选 LTX 模型和 BasicVSR++ 权限。

默认开放当前 Jasna 支持的全部视频处理参数。「系统设置」中的启用参数留空即可。已配置的参数限制和用户允许列表会继续生效。用户只能选择自己有权使用的模型，提交和排队执行前都会校验权限。升级后在「Jasna 环境」点击「检查环境」，核对 GPU、版本和权重。权重文件存在仅表明已发现文件，实际推理还取决于授权、运行库及可用显存。

## 日常管理

- 在「系统设置」开启或关闭主机指标采集，并设置 CPU、内存和网络采样间隔。GPU、Worker 和任务状态继续用于运行状态与调度。
- 在「用户管理」创建受邀账户，按需要设置有效期、处理功能、模型和资源配额。签发的令牌只显示一次，应通过可信通道交付对应用户。
- 在「存储管理」检测孤立目录、重试清理失败，并可填写原因后主动删除未接收成果。默认单工作区串行调度。增加工作区数可流水上传，GPU 执行仍为一。磁盘阈值与空间预估倍数同时应用。
- 每日配额采用 UTC。GPU 用时按运行时间累计，排队时间不计费。GPU 开始前检查剩余配额，执行时间到限时终止。上传流量以服务器持久化的字节计。下载流量以网关调用链交付的字节计，客户端断开时最后一个分块可能已记账。
- 账户级流量和总 GPU 配额可以在管理页面调整。普通用户可以下载自身成果并查看自身状态。启用维护时可停止接收任务，选择完成现有任务或取消未完成任务。
- 审计日志按设定保留天数清理。成本统计使用管理员填写的估算费率。

## 构建与发布

```bash
JRM_VERSION=1.4.0 ./scripts/images.sh build all
JRM_CLIENT_PLATFORMS=linux/arm64 JRM_IMAGE_PREFIX=validation/ ./scripts/images.sh build client
```

推送时先登录指定的 ACR。用户名及密码可通过 Actions Secrets 或 Docker 凭据助手提供，避免在命令行中写入明文密码。

```bash
ACR_REGISTRY=registry.cn-hangzhou.aliyuncs.com ACR_NAMESPACE=test_lib JRM_VERSION=1.4.0 \
  ./scripts/images.sh publish all
```

`publish` 默认推送客户端 amd64 和 arm64，Server、Worker 和单容器服务端推送 amd64。单容器标签为 `jrm-share-server:standalone-版本`。Client 版本标签为 `jrm-share:1.4.0`。已有 ACR Compose 部署使用 `jrm-share-server:server-1.4.0` 与 `jrm-share-server:worker-1.4.0`。仅构建或发布 Server 时，可用 `JRM_WORKER_VERSION` 指定配套 Worker 版本。稳定版本也输出主次版本标签。设置 `JRM_PUBLISH_LATEST=1` 才更新各组件的 latest 标签。脚本输出镜像摘要。GitHub Actions 支持手动构建与发布，`v1.0.0` 形态的 tag 触发发布。设置 `ACR_REGISTRY`、`ACR_NAMESPACE`、`ACR_USERNAME` 和 `ACR_PASSWORD` 四个 Secrets。镜像地址和版本写入 Compose 的 `JRM_*_IMAGE` 环境变量。

发布后先备份，再执行 `docker compose pull` 与 `docker compose up -d`。更新 Server 和 Worker 时使用同一版本。私有客户端镜像可单独分发仅有拉取权限的凭据。
