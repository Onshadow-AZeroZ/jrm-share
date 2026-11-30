# 故障排查、备份与恢复

| 情况 | 操作 |
|---|---|
| 服务端不可连接 | 检查 DNS、80/443、防火墙、证书和 Gateway 日志。对私有 CA，通过可信渠道取得正确 CA 并配置到客户端。 |
| 访问令牌错误或到期 | 管理员重新签发同一用户的令牌。编辑原连接后测试。更换服务器或用户请新增连接。 |
| Jasna 不可用 | 运行 `docker compose -f deploy/server/compose.yaml exec worker python -m jrmshare.worker --check`，检查 GPU 映射、Jasna 版本、工作区权限和模型。必要时核对合法激活所需的出站访问。 |
| 长时间等待上传 | 查看磁盘阈值、当前预约、全局或用户暂停、配额和正在等待下载的成果。未开始上传的许可自动过期；过期后的部分文件会回收。 |
| 远程成果丢失或过期 | 本地原视频和已经保存的成果可继续使用。远程任务结束后可显式重试。 |
| 下载校验失败 | 核对磁盘和连接稳定性。客户端删掉未通过校验的局部文件并重试。服务端保留成果至确认或到期。 |
| 保存后提示恢复 | 查看「任务」或「验收」的保存事务。先排查目标目录权限、重名、磁盘和文件系统对硬链接与 `renameat2` 的支持。保留 `.jrm-*.stage`、`.jrm-*.original`、`.jrm-*.backup`，修复原因后恢复事务。 |
| 工作区恢复失败 | 管理端可查看待清理失败与孤立目录。恢复数据库但缺少工作区时，执行中的任务会在 Worker 重启时核对，缺失成果在下载时报告。 |

常用日志命令

```bash
docker compose -f deploy/server/compose.yaml logs -f gateway server worker
docker compose -f deploy/client/compose.yaml logs -f client
```

## 备份

```bash
./scripts/backup.sh client /secure-backups/client.sqlite3
./scripts/backup.sh server /secure-backups/server.pgcustom
```

SQLite 使用在线备份 API。服务端使用事务一致的 PostgreSQL 自定义转储并保留数据库角色权限。将部署配置、私有 CA、容器网关数据和数据库密码文件另行安全备份。各自主机自行保护 Jasna 激活配置。客户端未验收的成果和续传片段位于数据卷 `/data/artifacts`，需保留时先停止 Client，再与 SQLite 备份一起复制该目录。SQLite 备份包含替换事务状态，恢复事务时需要与媒体磁盘上的对应暂存和恢复文件匹配。

## 恢复

先停止写入并备份现状。脚本的 `--replace-database` 会替换已有数据库，服务端恢复需要原初始化角色和与环境相配的秘密文件。

```bash
./scripts/restore.sh client /secure-backups/client.sqlite3 --replace-database
./scripts/restore.sh server /secure-backups/server.pgcustom --replace-database
```

客户端保留之前 SQLite 的本地恢复文件并失效还原的会话。服务端会在应用启动时应用新版本迁移。恢复故障后可用部署命令重新启动相应服务。
