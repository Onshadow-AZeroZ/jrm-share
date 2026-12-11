# 验收记录与已知限制

## 软件验收

本地在 Linux AMD64 上构建 `jrm-share-client:1.0.0`、`jrm-share-server:1.0.0` 和 `jrm-share-worker:1.0.0`。前端执行 TypeScript 检查和 Vite 生产构建。Chromium 冒烟测试通过真实客户端验证登录、媒体选择、创建批次表单和页面导航。Compose 配置和 Caddy 配置可解析。Python 与 npm 依赖审计在运行时均未报告已知漏洞。

```bash
python3 -m pip install -r requirements.txt
python3 -m unittest discover -s tests -p 'test_*.py' -v
npm --prefix web ci
npm --prefix web run build
docker compose -f deploy/client/compose.yaml build
docker compose -f deploy/server/compose.yaml build server worker
./scripts/test-software.sh
```

软件集成测试使用实际 PostgreSQL、Caddy HTTPS、FFmpeg、FFprobe、客户端和服务端镜像。测试夹具代替 Jasna 和 NVIDIA 设备，走与生产相同的任务、进程、传输、校验和文件保存代码。已验证两用户同时提交及单工作区调度、令牌创建和吊销、跨账户资源访问拒绝、未受信 CA 拒绝、幂等提交、错误偏移和超量上传拒绝、分块上传恢复、Range 下载与 SHA-256 校验、重复确认清理、媒体路径与符号链接防护、批量人工验收及三种保存策略。另在上传到一半后重启 PostgreSQL 和 Server，核对持久化偏移并继续上传。重启 Client 后通过 SQLite 在线备份核对三个已保存任务。单元测试模拟原位交换完成后中断并验证恢复。

本机从 Docker Hub 拉取 Caddy 镜像时超时。软件集成测试用 Caddy v2.11.9 官方发布二进制构建了临时验收容器，生产 Compose 仍使用官方 `caddy:2-alpine`。

## 真实 GPU 验收

当前开发环境没有可用 NVIDIA GPU、已部署的 Jasna 或合法激活配置。请在目标服务器上执行真实验收，使用管理员自己授权的测试视频和专用受邀账户。

```bash
docker compose -f deploy/server/compose.yaml exec worker python -m jrmshare.worker --check
python3 -m pip install -r requirements.txt
PYTHONPATH=. python3 scripts/accept_gpu.py https://gpu.example.com ./test-input.mp4 ./test-output.mp4
```

脚本交互读取访问令牌，可加 `--ca ./trusted-root.pem`。验收脚本通过公网 HTTPS 提交任务，上传、等待真实 Worker 验证输出、下载校验并等待服务端清理。再用客户端完成一次实际验收和保存，确认 GPU 会话、编解码、激活目录访问和媒体挂载符合目标环境要求。

## 版本和部署边界

- Jasna v0.12.3 Linux/NVIDIA 离线视频支持六种修复模型、检测、二次修复、整片放大和补帧。实际选项取决于 CLI 帮助、显卡以及账户权限。Windows 专用的 TVAI、DLSS 5 和静态图片 SD 1.5 属于其他运行环境或任务类型。模型路径、GPU 设备、工作目录及外部命令由部署端管理。软件测试通过模拟 CLI 验证参数和调度，真实权重及授权需在 GPU 上验证。
- 真实 GPU、驱动/CUDA 组合及激活未在本机验收。ARM64 客户端的原生构建和启动检查配置在 GitHub Actions，当前本机 Buildx 只有 AMD64。Windows Docker Desktop 与各 NAS 文件系统的挂载行为需要在目标设备上核对。
- 原位替换要求目标目录支持硬链接与 Linux 原子重命名。遇到不支持的网络文件系统，事务保留原文件并报告原因。可在支持这些操作的本地媒体存储上使用保存功能。
- 已过期上传许可的部分文件会回收。GPU 执行没有通用计算断点。Worker 可以恢复已经进入输出验证的完整结果；进程中断且系统无法确认结果时保留失败记录，等待用户显式重试。
- 默认即时清理失败任务的视频工作区。重试失败或已过期任务会重新上传。服务器进度基于识别到的 Jasna 帧日志，无法估算时显示未知。
- 当前未获取阿里云 ACR 凭据，未向 ACR 推送。公网证书签发、真实 HTTP/SOCKS5 代理链路、数十 GiB 压力测试和目标环境的完整故障矩阵未执行。

## 原有 JRM 复用

从原有仓库的 `d0dc80b` 复用了媒体目录遍历、`O_NOFOLLOW` 路径约束、FFprobe 和视频输出验证，沿用了媒体身份校验、原位交换恢复、验收播放器交互和 Jasna CLI 参数经验。传输、受邀认证、多租户权限、GPU 队列和双端部署在 JRM Share 单独实现。旧仓库未改动。
