# CommerceMind 本地基础设施部署包（V2.2）

本目录只部署数据库、中间件、可观测性与 Langfuse，不包含电商业务代码，不调用付费大模型 API。
所有配置与脚本均已生成；`.env`、`.env.test` 在本机生成独立随机密钥，**不会在终端或报告里打印密钥值**。

> 当前套件尚未启动基础设施容器；请先按下面步骤拉取镜像，再启动、验收并生成实测报告。

## 1. 前置条件

- Windows + Docker Desktop，使用 WSL 2 Linux 容器（`docker context show` 应为 `desktop-linux`）
- Docker Compose v2（`docker compose version`）
- Git Bash（本机为 `D:\git\Git\bin\bash.exe`）或 WSL bash；Python 3.10+（`python` 可用即可）
- 建议 Docker 引擎可用内存不少于 12 GiB；脚本会在估算空闲内存低于 2 GiB 时暂停继续加组
- 至少预留 60 GB 磁盘给镜像与数据卷

## 2. 快速开始

> **PowerShell 用户注意**：在 PowerShell 里直接输入 `bash scripts/...` 往往启动的是 **WSL bash**（输出路径会是 `/mnt/e/...`）。WSL NAT 模式不能使用 Windows 的 `127.0.0.1` 代理，可能出现“wsl: 检测到 localhost 代理配置，但未镜像到 WSL”，并导致拉取全部失败。请使用 `cm.ps1`，或者打开 Git Bash 终端。

### 方式 A：PowerShell（推荐）

```powershell
cd E:\Study\CommerceMind\infra

.\scripts\cm.ps1 pull          # docker compose --profile "*" pull（与 Dify 官方一致的 Compose 拉取方式）
.\scripts\cm.ps1 pull --check  # 只列出需要拉取的镜像
.\scripts\cm.ps1 preflight     # 预检
.\scripts\cm.ps1 start all     # 分组按序启动（core -> worker -> ai -> observe -> langfuse）
.\scripts\cm.ps1 verify        # 实测并生成脱敏报告
```

若提示执行策略限制，可改用 `powershell -ExecutionPolicy Bypass -File .\scripts\cm.ps1 pull`。
`pull` 动作等价于在 `infra` 目录直接执行 `docker compose --profile "*" pull`，完全交给 Docker Compose 显示拉取进度；已存在的本地镜像会被跳过，只补拉缺失镜像。
也可以按 Dify 官方方式手动执行：

```powershell
cd E:\Study\CommerceMind\infra
docker compose --profile "*" pull
```

### 方式 B：Git Bash 终端

```bash
cd /e/Study/CommerceMind/infra

# 1) 按 Dify 官方方式用 Compose 拉取全部镜像（Compose 显示进度）
bash scripts/pull-images.sh

# 2) 预检（版本、已有项目/卷、端口、环境变量格式；不打印密钥）
bash scripts/preflight.sh

# 3) 分组启动：core -> worker -> ai -> observe -> langfuse（也可直接 bash scripts/start.sh all）
bash scripts/start.sh core
bash scripts/start.sh worker
bash scripts/start.sh ai
bash scripts/start.sh observe
bash scripts/start.sh langfuse

# 4) 实测验收并生成脱敏报告
bash scripts/verify.sh

# 5) 二次启动幂等验证（确认不改密、不丢数据、无重复创建冲突）
bash scripts/start.sh all
bash scripts/verify.sh
```

验收报告输出到：

- `reports/acceptance-cm_dev-<时间戳>.md`
- `reports/acceptance-cm_dev-latest.md`

每次分组启动后的资源快照写入 `reports/resources-cm_dev-<group>-<时间>.txt`。

## 3. 拉取失败时

- 拉取方式与 Dify 官方一致：`docker compose pull`，进度由 Docker Compose 显示；脚本会跳过本地已有的 MinIO 服务，避免镜像源对 `minio/minio:latest` 返回 403 时中断其他镜像拉取。
- `minio-init` 直接复用 MinIO 服务镜像（本机已有的 `minio/minio:latest` 内含 `mc` 与 shell），不需要任何本地构建镜像；只有本地没有 MinIO 镜像时才会把 `minio`/`minio-init` 纳入 Compose 拉取。
- 若 Compose 在 PowerShell 中只显示普通文字而不是进度条，这是 `docker compose` 的终端渲染差异，不影响拉取；镜像齐全后直接执行 `start`。
- 若看到 `wsl: 检测到 localhost 代理配置，但未镜像到 WSL`，说明你在 PowerShell 中调用了 WSL 的 `bash`；改用 `.\scripts\cm.ps1 pull` 即可。
- 单个镜像拉取失败时可手动重试（Compose 下次只会补拉缺失镜像）：

  ```powershell
  .\scripts\cm.ps1 pull
  ```

- Langfuse 镜像默认使用 Docker Hub 上的同版本标签（`.env` 中 `LANGFUSE_IMAGE=langfuse/langfuse:4.101.0`、`LANGFUSE_WORKER_IMAGE=langfuse/langfuse-worker:4.101.0`），会走国内镜像加速；必须保持 Web 与 Worker 版本一致。
- 如果 Docker Hub 源不可用，也可以改回官方源（同样保持版本一致）：

  ```dotenv
  LANGFUSE_IMAGE=docker.langfuse.com/langfuse/langfuse:4.101.0
  LANGFUSE_WORKER_IMAGE=docker.langfuse.com/langfuse/langfuse-worker:4.101.0
  ```

  镜像源可用性以本机实际拉取结果为准，实际 `RepoDigest` 以 `docker image inspect` 为准（验收报告会读取）。

- MinIO 镜像使用 `minio/minio:latest`（本机已有，2025-09 构建，内含 `mc`）；`minio-init` 与 `minio` 共用同一镜像，无需额外构建。

## 4. 访问入口（仅绑定 127.0.0.1）

| 用途 | 开发地址 | 账号名（不含口令） |
|---|---|---|
| Langfuse Web | http://127.0.0.1:3000 | 首次访问自行注册（未设置 `LF_INIT_EMAIL` 自动建号） |
| Grafana | http://127.0.0.1:3001 | `cm_admin` |
| Prometheus | http://127.0.0.1:9090 | 无认证（仅本机回环） |
| MinIO 控制台 | http://127.0.0.1:9001 | `cm_root` |
| MinIO S3 API（预签名） | http://127.0.0.1:9100 | 服务账号 `cm-docs` / `cm-milvus` / `cm-lf` |
| Neo4j Browser | http://127.0.0.1:7474 | `neo4j` |

数据库、Redis、Kafka、etcd、Milvus、Elasticsearch、ClickHouse、OTLP、Loki、Alloy、Langfuse Worker 均**不映射宿主机端口**，只在 Compose 项目私有网络内通过服务 DNS 访问；Neo4j Bolt 7687 也不映射宿主机。

## 5. 文件与密钥

- `.env`：开发环境密钥与参数（20 个独立随机密钥）。
- `.env.test`：测试环境配置（项目 `cmh_local`，`APP_ENV=test`，端口 13000/13001/19090/19001/19100/17474，独立随机密钥）；本轮只生成并解析，不启动测试栈。
- `.env.example`：模板（无密钥值）；密钥字段留空，由 `python scripts/gen-env.py` 生成。
- `images.lock`（可选）：如需固定摘要，可执行 `docker image inspect` 自行记录；验收报告始终从实际镜像实时读取 digest。
- `.gitignore`：忽略 `.env`、`.env.*`（放行 `.env.example`）、`images.lock`、`logs/*.log`、`reports/*`（放行 `.gitkeep`）、`secrets/`、`.harness/`、`__pycache__/`。

再次运行 `python scripts/gen-env.py` 只会补齐缺失字段/空密钥，不会覆盖已有非空值；文件内容未变时不会重写。
若角色已存在但 `.env` 缺失或改写导致初始化校验失败，脚本会报错退出而不会重置密码或删除卷；请从备份恢复原 `.env`。

> Windows 下 `chmod 600` 可能不生效。建议对 `.env`、`.env.test` 使用 NTFS ACL 限制为当前用户、SYSTEM、Administrators；在 Linux/WSL 下保持文件 `0600`、目录 `0700`。

## 6. 启动与资源策略

- 默认 `restart: "no"`，日志 `json-file` 10 MB × 3（可在 `.env` 调整 `LOG_MAX_SIZE`、`LOG_MAX_FILE`）。
- 无固定 `container_name`，所有卷由 Compose 按项目名自动加前缀（如 `cm_dev_pgdata`、`cmh_local_pgdata`），开发/测试互不共享。
- 分组启动按 core → worker → ai → observe → langfuse；每组会等待常驻服务 healthcheck 为 healthy、一次性初始化任务退出码为 0。
- 资源不足时 `start.sh` 返回码 3 并暂停继续加组；此前已启动的服务保持运行，数据卷保留。可用 `stop.sh` 停掉非核心组（只 stop，不删除容器和卷）。
- 禁止使用 `docker compose down -v`、`docker volume prune` 或删除数据卷。

## 7. 已执行的初始化（幂等）

- **PostgreSQL 16**：`cm_admin`（初始化/维护超级用户）、`cm_migrator`（迁移身份，拥有 `commerce` schema）、`cm_app`（非超级用户、无 BYPASSRLS、无 DDL、仅经默认权限获得 DML）、`cm_langfuse`（拥有独立 `langfuse` 库，不能连接 `commercemind`）。
- **Redis**：`redis-cache`（192 MB、allkeys-lru、无快照、无 AOF）；`redis-broker`（256 MB、noeviction、AOF）；`langfuse-redis`（256 MB、noeviction、AOF），三者口令与用途独立。
- **MinIO**：私有桶 `cm-documents`、`cm-vectors`、`cm-langfuse`；用户 `cm-docs`、`cm-milvus`、`cm-lf` 各自只能访问对应桶；`cm_root` 仅初始化/维护。
- **Kafka 3.9.1（KRaft 单节点）**：固定 `CLUSTER_ID`；业务主题 `product.events`、`inventory.events`、`order.events`、`knowledge.events`、`agent.completed`（3 分区）与 `index.failed.dlq`（1 分区），副本 1；`--if-not-exists`，不修改已有主题。
- **etcd**：无认证，只在私有网络，无宿主机端口。
- **Milvus 2.6.27 Standalone**：使用 `cm-milvus` 凭证访问 `cm-vectors` 桶，固定前缀 `milvus-data`，嵌入式 Woodpecker MQ。
- **Elasticsearch 8**：开启认证，单节点，1 GB JVM 堆；初始化任务创建受限角色 `cm_search_role` 与用户 `cm_search`（仅 `cm-*` 索引），已存在则不改密。
- **Neo4j 5.26 Community**：256–512 MB 堆、256 MB 页缓存，开启认证，仅浏览器 7474 绑定回环。
- **可观测性**：OTel Collector 接收 OTLP 4317/4318，批处理 + 内存保护，内部指标 8888 被 Prometheus 抓取；Prometheus 留存 7 天；Grafana 预配 Prometheus/Loki 数据源且关闭匿名访问；Loki 文件系统单机、留存 72 小时并开启 compactor 清理；Alloy 只读挂载 `./logs`，不挂 Docker socket。
- **Langfuse**：`langfuse-web` 与 `langfuse-worker` 固定同一版本 `4.101.0`；独立 ClickHouse 与 Redis；复用 PostgreSQL 的 `langfuse` 库和 MinIO 的 `cm-langfuse` 桶；不启用 AI Gateway。

## 8. 验收内容（`scripts/verify.sh`）

- PostgreSQL：`cm_app` 登录与角色属性、不能建表；`cm_migrator` 建表；`cm_app` 通过默认权限读写、不能 DROP；`cm_langfuse` 只能连接自己的库。
- Redis cache：无认证被拒；SET/GET/TTL/DEL；maxmemory/policy/appendonly/save。
- MinIO：三个账号各自桶读写；跨桶读取被拒；匿名 GET 被拒（三个桶均私有）。
- Redis broker：认证、读写、noeviction、AOF 与 AOF 目录。
- Kafka：6 个业务主题存在且分区/副本正确；独立临时主题收发同一条带随机编号的消息后删除。
- etcd：健康 + 临时 key put/get/del。
- Elasticsearch：集群健康、`cm_search` 写读临时索引、越权访问非 `cm-*` 索引返回 403、清理临时索引。
- Milvus：临时集合（1024 维、COSINE）写入两条向量、搜回 `id=1`、删除临时集合。
- Neo4j：临时节点创建/查询/删除并确认残留为 0。
- 可观测：Prometheus 健康与 targets up；Grafana 健康与数据源连通；合成日志写入 `logs/synthetic.log` 后经 Alloy → Loki 查回；从容器内发送 OTLP/HTTP 测试 Span 并核对 Collector 接收计数。
- Langfuse：Web 健康、登录页；Worker 健康；PostgreSQL/ClickHouse 迁移表与临时表读写；独立 Redis 读写与策略；真实 Trace 写入标记为未执行/待验证。
- 边界：管理入口仅 127.0.0.1；数据存储/Collector 等无宿主机端口；`.env.test` 配置可解析且 dev/test 项目名、端口、20 个密钥互不相同。

## 9. 已知待处理事项

1. **镜像拉取**：先运行 `.\scripts\cm.ps1 pull`；镜像齐全前 `start.sh` 会安全退出，不会启动半套服务。
2. **Langfuse 真实 Trace 写入**：首次访问 `http://127.0.0.1:3000` 注册用户并创建组织/项目后，把签发的项目密钥交给后续后端；不要伪造 `LANGFUSE_PUBLIC_KEY/SECRET_KEY`。
3. **Span 落业务库**：当前只有 OTLP 接收与 Collector 内部计数，没有 Span Writer 与业务表，不能宣称 Span 已入业务库。
4. **正式向量集合/业务表/图谱模式**：由后续业务迁移创建；本轮验收只使用并清理临时对象。
5. **密钥备份与权限**：请将 `.env`、`.env.test` 加密备份到异机，并确认 Windows NTFS ACL。
6. **宿主机与引擎内存差异**：宿主机 32 GB，Docker 引擎可见约 15.5 GiB（WSL 2 上限），不要一次加组，也不要自行修改宿主机全局配置。
7. **可选/占位**：`LLM_API_KEY`、`LLM_FALLBACK_API_KEY` 保持为空，`ALLOW_PAID_LLM=0`、`MODEL_MODE=fixture`；本轮不调用任何付费模型。

## 10. 常用命令

```powershell
cd E:\Study\CommerceMind\infra
.\scripts\cm.ps1 start all
.\scripts\cm.ps1 verify
.\scripts\cm.ps1 stop langfuse   # 仅停止指定组（保留容器和卷）
.\scripts\cm.ps1 stop all        # 逆序停止全部组（保留容器和卷）
```

排障时仅查看单个服务日志，例如：

```powershell
docker compose --env-file .env -p cm_dev --project-directory E:/Study/CommerceMind/infra `
  -f E:/Study/CommerceMind/infra/compose.yaml logs --tail 80 <service>
```

不要把完整 `docker compose config` 输出、`.env` 或容器 `inspect` 的 Env 发到聊天或写入报告。
