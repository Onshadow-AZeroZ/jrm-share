# JRM Share 1.4 传输及升级

## 升级单容器服务端

在 Ubuntu GPU 服务器上操作。示例沿用容器名 `jrm-server`、宿主机端口 `8443` 和单块 NVIDIA GPU。先等待运行中的任务完成，确认没有其他容器共用 `/data`。如果实际端口或 GPU 映射不同，沿用原配置。镜像需为 AMD64。

```bash
set -e
umask 077
name=jrm-server
image=registry.cn-hangzhou.aliyuncs.com/test_lib/jrm-share-server:standalone-1.4.0
sudo docker pull "$image"
address=$(sudo docker inspect "$name" --format '{{range .Config.Env}}{{println .}}{{end}}' |
  sed -n 's/^JRM_ADDRESS=//p')
data=$(sudo docker inspect "$name" --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}')
test -n "$address" && test -n "$data" && sudo test -d "$data" || exit 1
sudo docker stop -t 120 "$name"
sudo docker cp -a "$name:/data/." - > "$HOME/jrm-server-before-1.4.tar"
sudo docker rename "$name" "$name-1.3-backup"
sudo docker run -d --name "$name" --restart unless-stopped \
  --gpus all -p 8443:8443 -e JRM_ADDRESS="$address" \
  --volumes-from "$name-1.3-backup" "$image"
sudo docker exec "$name" nvidia-smi
```

如私有 ACR 拉取失败，先执行 `sudo docker login registry.cn-hangzhou.aliyuncs.com`。备份文件包含数据库、TLS 私钥和其他服务数据，务必限制权限，避免放进共享目录。可另行备份 Jasna 安装与激活配置。服务启动后确认 `https://服务器IP:8443/admin/` 可登录，并在「Jasna 环境」检查 GPU。旧容器只作配置参考，切勿让它与新版同时运行。删除旧容器时不要删共享数据。

群晖客户端在 Container Manager 下载 `azeroz/jrm-client:1.4.0`，停止旧容器后用新镜像创建容器，复用原有端口、`/data` 和 `/media/videos` 映射。建议先备份整个客户端 `/data`。已有分离部署用户使用相同 Compose 项目及同一份环境配置，将 `JRM_SERVER_IMAGE`、`JRM_WORKER_IMAGE` 分别切换到 `server-1.4.0`、`worker-1.4.0`，再执行 `docker compose pull` 和 `docker compose up -d`。

### 回退

暂停新版服务。用升级前的备份恢复至一个干净的数据目录，再用原来的启动参数、镜像和该目录创建旧版容器。如果旧容器挂载的是绑定目录且准备重新使用它，可先保存升级后的数据副本，再替换绑定目录。旧版镜像没有向下迁移脚本，1.4 的未完成分段及升级后新增的任务不会出现在升级前快照中。保留备份，避免同时启动两个 Worker 或两个数据库实例。

## 配置与诊断

在客户端「服务器 → 编辑 → 传输设置」分别配置上传、下载。默认使用自动并发，最多 8 条连接。可改为单连接，或为手动并行指定最多 16 条连接。默认逻辑分段 32 MiB，可在 4–128 MiB 内调整，服务端会限制超出范围的值。同一上传会话续传使用原分段计划。普通用户可以保留所有默认值。

「服务器 → 网络诊断」支持指定每方向的数据量、连接数，以及使用当前代理配置或强制直连。建议先用同一客户端、同一代理路径和 16 MiB 测一次单连接，再测四连接。报告展示实际吞吐量、HTTP 版本、可观测的连接时间和本机 Socket 的拥塞控制算法。不支持获取的指标会显示未知。建议根据实测生成，设置由用户手动应用。测速每次消耗约两倍所选数据量，并计入账户流量。服务端可在「系统设置」关闭测速。

也可在客户端网络所在设备运行下列命令。以开源源码目录为当前工作目录，Python 环境安装项目依赖。令牌使用短期测速账户的访问令牌，不放进命令行参数。

```bash
read -rs -p 'JRM 测试令牌: ' JRM_TEST_TOKEN
export JRM_TEST_TOKEN
PYTHONPATH=. python3 scripts/benchmark-transfer.py https://SERVER_IP:8443 \
  --ca ./jrm-root-ca.crt --size 64 --connections 4
unset JRM_TEST_TOKEN
```

测速走应用的常规 HTTPS 入口并验证证书，排除了视频落盘和完整文件校验。完整业务路径还应使用相同视频做实际上传和处理。公网比较需要记录客户端位置、代理、网络时间窗口、各方向并发和数据大小。

## 可选的 Docker BBR 配置

默认安装无需 BBR。先在 Linux 宿主机检查内核是否支持。

```bash
sysctl -n net.ipv4.tcp_available_congestion_control
```

若支持 BBR，创建单容器服务端时，可在 `docker run` 参数中加入 `--sysctl net.ipv4.tcp_congestion_control=bbr`。请保留原本参数并重建容器。已有分离部署在原 Compose 文件之后叠加 `deploy/server/bbr.compose.yaml`。使用 host 网络时不要设置容器的网络 sysctl。宿主机不支持 BBR 或 Docker 拒绝此参数时，去掉该参数即可恢复部署。详见 [Docker 的命名空间 sysctl 说明](https://docs.docker.com/reference/cli/docker/container/run/#configure-namespaced-kernel-parameters-sysctls-at-runtime---sysctl)。

在传输进行时用 `sudo scripts/network-status.sh jrm-server` 检查三个层面。脚本分别显示宿主机默认算法、容器默认算法以及活跃 HTTPS TCP 连接详情。默认值不能代表已建立连接的算法。分离部署传入实际 Caddy 容器名。BBR 只影响配置所在一端发送的 TCP 数据，服务器端配置主要改善服务器发送方向。

## 持久化与兼容边界

- 1.3 客户端可继续使用顺序上传和 Range 下载。1.4 客户端遇到 1.3 服务端会自动使用旧协议，并复用控制及数据连接。升级前已写入部分字节的顺序上传会继续使用顺序模式。
- 新的上传分段各自校验 SHA-256。服务端确认前同步输入文件数据并提交分段记录。Worker 对完整文件验证长度和 SHA-256 后才允许进入 GPU 队列。
- 本地下载通过 Range 和 ETag 绑定不可变成果。在文件数据同步后写入 SQLite 检查点。完整校验失败会丢弃损坏的本地副本，保留服务器成果供重新下载。
- PostgreSQL 和 SQLite 启动时执行增量迁移。取消会清理上传工作区。没有有效网络进展的上传达到现有的许可时限后会归还预约，并清理该上传的临时数据。已完整上传的任务可在客户端离线时继续处理。
- 默认直连，除非显式配置代理或开启环境代理继承。自定义 CA 和服务器身份校验继续生效。数据连接使用 HTTP/1.1，每个并发流独占一条 TCP 连接。控制请求可协商 HTTP/2。
- 流量保护在服务端生效。上传限速和账户配额覆盖所有分段；下载提前计入至多一个 4 MiB 发送窗口。若窗口内连接中断，计费可能略高于实际交付。断点进度以已持久化的字节表示。
