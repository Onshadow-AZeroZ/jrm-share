# JRM Share

JRM Share（Jasna Remote Manager Share）把本地视频管理和远程单 GPU 计算分开。管理员签发受邀令牌，用户从本地客户端选取视频、配置处理参数、验收并保存成果。

## 用阿里云镜像首次部署

客户端从 `registry.cn-hangzhou.aliyuncs.com/test_lib/jrm-share` 拉取。Server 和 Worker 共用 `registry.cn-hangzhou.aliyuncs.com/test_lib/jrm-share-server`，通过标签区分。每台主机可以直接从镜像导出对应的 Compose 文件。服务端依赖的官方 PostgreSQL 和 Caddy 镜像也由服务端 ACR 仓库提供。私有仓库需先登录 ACR。

### GPU 服务端

准备 Linux AMD64、Docker Compose 2.23.1 或更新版本、NVIDIA Container Toolkit，以及已激活的 Jasna v0.12.3 和模型。首次部署时填写对外访问的 IP 或域名、HTTPS 端口和两个 Jasna 路径，并放行所选 TCP 端口。以下以 IP 直连和宿主机端口 8443 为例。

```bash
mkdir -p jrm-share-server && cd jrm-share-server
docker login registry.cn-hangzhou.aliyuncs.com
image=registry.cn-hangzhou.aliyuncs.com/test_lib/jrm-share-server:server-1.1.1
docker run --rm --network none --entrypoint cat "$image" /app/compose.yaml > compose.yaml
cat > .env <<'ENV'
JRM_DOMAIN=192.168.1.50
JRM_HTTPS_PORT=8443
JRM_TLS_DIRECTIVE="tls internal"
JRM_JASNA_DIR=/srv/jasna
JRM_JASNA_CONFIG=/srv/jasna-config
ENV
docker compose pull
docker compose up -d --wait --wait-timeout 300
docker compose exec server python -m jrmshare.manage server init-account admin
```

首次启动自动生成数据库凭据。客户端信任 Caddy 根证书后，管理员打开 `https://192.168.1.50:8443/admin/`，可查看总览、配置主机监控、检测 Jasna 环境、管理用户权限及签发或吊销用户访问令牌。任务的参数快照由用户提交后固定。保留数据库、凭据和 Caddy 数据卷。IP 证书信任与端口说明见 [管理员部署指南](docs/admin.md#ip-直连与-https-端口)。

### 客户端

替换 `/srv/videos` 为已存在的宿主机视频目录。Docker Desktop 可填写类似 `C:/Users/你的名字/Videos` 的路径。

```bash
mkdir -p jrm-share-client && cd jrm-share-client
docker login registry.cn-hangzhou.aliyuncs.com
image=registry.cn-hangzhou.aliyuncs.com/test_lib/jrm-share:1.1.0
docker run --rm --network none --entrypoint cat "$image" /app/compose.yaml > compose.yaml
printf '%s\n' 'JRM_MEDIA_DIR=/srv/videos' > .env
docker compose pull
docker compose up -d --wait
docker compose exec client python -m jrmshare.manage client init-account local
```

打开 `http://127.0.0.1:9080`。在「设置」添加挂载目录 `videos`，再到「服务器」填入 HTTPS 地址及管理员签发的令牌。

## 文档

- [管理员部署、本地构建与更新](docs/admin.md)
- [客户端使用](docs/client.md)
- [安全边界及实现说明](docs/security.md)
- [故障排查和备份恢复](docs/operations.md)
- [验收及已知限制](docs/validation.md)
- [服务端 OpenAPI](docs/openapi-server.json)
- [客户端 OpenAPI](docs/openapi-client.json)
