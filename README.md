# JRM Share

JRM Share（Jasna Remote Manager Share）把本地视频管理和远程单 GPU 计算分开。管理员签发受邀令牌，用户通过本地 Docker 客户端选择视频、配置处理参数、断点传输、验收和保存成果。服务器在收到已校验的接收确认后清理工作区。

## 首次部署

服务端需要 Linux AMD64、Docker Compose v2、NVIDIA Container Toolkit、与驱动兼容的 Jasna v0.12.3 安装和模型。Jasna 安装、升级与激活由服务器所有者完成。

```bash
cp deploy/server/.env.example deploy/server/.env
# 编辑 deploy/server/.env 中的域名、Jasna 目录和 GPU 映射。
./scripts/server-secrets.sh
docker compose -f deploy/server/compose.yaml up -d --build
docker compose -f deploy/server/compose.yaml exec server python -m jrmshare.manage server init-account admin
docker compose -f deploy/server/compose.yaml exec worker python -m jrmshare.worker --check
```

打开 `https://配置的域名/admin/`，登录并创建受邀用户与访问令牌。

```bash
cp deploy/client/.env.example deploy/client/.env
# 在 deploy/client/.env 中设置宿主机视频目录。
docker compose -f deploy/client/compose.yaml up -d --build
docker compose -f deploy/client/compose.yaml exec client python -m jrmshare.manage client init-account local
```

打开 [本地客户端](http://127.0.0.1:9080)。在「设置」添加挂载的媒体目录，在「服务器」填入 HTTPS 地址和令牌并测试，然后从「文件」创建处理批次。

- [管理员部署与更新](docs/admin.md)
- [客户端使用](docs/client.md)
- [安全边界及实现说明](docs/security.md)
- [故障排查和备份恢复](docs/operations.md)
- [验收及已知限制](docs/validation.md)
- [服务端 OpenAPI](docs/openapi-server.json)
- [客户端 OpenAPI](docs/openapi-client.json)
