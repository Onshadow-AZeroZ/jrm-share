# JRM Share 1.5 Native Worker

适合宿主机已能原生运行 Jasna v0.12.3 的 Linux AMD64 服务器。Server 容器运行 HTTPS、API、账号、传输和 PostgreSQL。Native Worker 使用宿主机现有的非 root Jasna 账户。Client 可继续使用原服务器 HTTPS 地址和令牌。

## 准备与安装

先在后台暂停新任务领取并等待 GPU 任务完成。使用正在运行的 1.4 容器时，先记录容器名、原数据绑定目录、原 IP、端口和 BBR 设置，然后停容器并备份整个 `/data`。保留旧镜像和原启动配置。示例使用可写的 `/srv/jrm-share/data`，与 1.4 绑定挂载保持一致。

在宿主机安装 Python 3、venv、FFmpeg 和 NVIDIA 驱动。Native Worker 不要求 GPU 容器配置。安装脚本检查运行账户、Jasna 可执行文件、激活目录和 GPU。脚本会设置 JRM 工作区和运行目录的专用共享组。

从 1.5 源码目录或解包后的 Native Worker 发布包运行。保持 Jasna 安装目录、模型与激活资料位于该用户原来的路径。

```bash
read -r -p '拥有已激活 Jasna 的宿主机用户名: ' JRM_NATIVE_USER
sudo ./scripts/install-native-worker.sh "$JRM_NATIVE_USER" /srv/jrm-share/data /srv/jrm-share/runtime
```

如果旧版安装包在依赖安装时出现 `No module named pip`，安装 Ubuntu 的 `python3-venv` 后执行 `sudo /opt/jrm-native-worker/venv/bin/python -m ensurepip --upgrade`，再重新运行安装。新版安装包会尝试自动补齐已有虚拟环境里的 pip。

默认使用该用户的 `~/jasna/jasna` 和 `~/jasna-config`。可以在上述命令追加两个实参指定实际的可执行文件和配置目录。准备好的配置在 `/etc/jrm-native-worker.env`。由管理员维护的可选代理或缓存变量可以放在 root 私有的 `/etc/jrm-native-worker.local.env`，更新脚本会沿用。重建容器和服务之前先空队列。

## 启动 Server 与 Worker

备份完成并停止旧容器后，可将其改名为 `jrm-server-1.4-backup` 腾出容器名。保持原来的地址。下面命令只发布 TCP 8443。

```bash
read -r -p '服务端原来的访问 IP 或域名: ' JRM_SERVER_ADDRESS
JRM_NATIVE_UID=$(id -u "$JRM_NATIVE_USER")
JRM_SERVER_IMAGE=registry.cn-hangzhou.aliyuncs.com/test_lib/jrm-share-server:standalone-1.5.0
sudo docker pull "$JRM_SERVER_IMAGE"

sudo docker run -d --name jrm-server --restart unless-stopped \
  -p 8443:8443 \
  -e JRM_ADDRESS="$JRM_SERVER_ADDRESS" -e JRM_WORKER_MODE=native \
  -e JRM_NATIVE_UID="$JRM_NATIVE_UID" -e JRM_WORKER_SOCKET=/worker-ipc/worker.sock \
  -v /srv/jrm-share/data:/data \
  -v /srv/jrm-share/runtime:/worker-ipc \
  "$JRM_SERVER_IMAGE"

sudo systemctl start jrm-native-worker
sudo systemctl status jrm-native-worker
sudo journalctl -u jrm-native-worker -n 50
```

在原 admin 页确认「Jasna 环境」显示 Native Worker 在线，再恢复队列。新装服务器按 README 的首次登录流程创建管理员。升级后复用原 `/data` 会保留账号、CA 和服务端身份。容器健康检查验证 HTTPS，Worker 离线状态在管理页单独显示。

已有 BBR 配置可沿用 `--sysctl net.ipv4.tcp_congestion_control=bbr`。用 `sysctl -n net.ipv4.ip_forward` 和 `sudo scripts/network-status.sh jrm-server` 查看宿主转发、容器默认算法和实际连接。GCE 上启用 BBR 时只加载管理员准备的目标配置文件，避免全局 `sysctl --system` 重载 GCE 转发设置。

切回 1.5 Docker Worker 前先排空任务，停止 Native Worker，然后以原有 GPU 和 Jasna 挂载参数重建 Server 容器。复用 `/data`。默认运行模式为 Docker。两个 Worker 模式共享同一工作区锁及数据库单 GPU 约束。外部 Jasna 管理程序也应停止，以免争用这块 GPU。

## 维护与回退

- 更新 Worker 时，先暂停领取并排空 GPU。解包新版后执行 `sudo ./scripts/update-native-worker.sh`。
- 停用 Worker 服务可运行 `sudo ./scripts/uninstall-native-worker.sh`。脚本保留任务数据、安装文件和配置以便恢复。
- 退回 1.4 时，先停止 Native Worker 和新版 Server，然后使用升级前的完整数据备份与旧镜像。在干净目录恢复备份后切换绑定挂载。备份之后产生的任务和执行记录保存在 1.5 数据中。
- Server 与 Worker 使用 Unix Socket、受限目录和 Linux 对端 UID 校验。宿主机 worker 只需通过工作区与运行目录访问任务，不需要数据库端口、数据库凭据或 TLS 私钥。Native 安装假设常规 Linux rootful Docker（容器 UID 没有重映射）和未被其他服务占用的共享 GID 10001。

## 运行日志与调度

用户从任务详情查看自己的 stdout、stderr；管理员还可查看执行参数、退出码、账户、GPU 和各项诊断。服务器按执行尝试存放脱敏日志，浏览器按文件偏移恢复并跟踪增量。配置、代理握手记录和 Jasna 许可证标识可能被屏蔽。日志单次执行约 2 MiB，上限后仅继续解析进度。其他日志按七天清理，积累过多时优先清理已结束的旧文件。

新装默认自动流水线。保留原来仅配置一个工作区的旧安装为串行，需要时可在「系统设置」选择自动模式并提高工作区上限。GPU 同时只执行一个任务。上传、文件验证、GPU 和下载各自推进。失败的有效输入默认保留 24 小时，可直接重试或更改安全参数后复用。失败保留时间、上传与下载任务上限可在设置页修改。
