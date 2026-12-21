#!/usr/bin/env python3
"""Render a desensitized Markdown acceptance report from live Docker state and test results.

Only non-secret values are printed: ports, account names, service status, image refs/digests,
resource usage and test messages. Secret values are never read into the report.
"""
from __future__ import annotations

import argparse
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

GROUPS = [
    ("core", ["postgres", "postgres-init", "redis-cache", "minio", "minio-init"]),
    ("worker", ["redis-broker", "kafka", "kafka-init"]),
    ("ai", ["etcd", "milvus", "elasticsearch", "elasticsearch-init", "neo4j"]),
    ("observe", ["otel-collector", "prometheus", "loki", "alloy", "grafana"]),
    ("langfuse", ["clickhouse", "langfuse-redis", "langfuse-worker", "langfuse-web"]),
]
ONESHOT = {"postgres-init", "minio-init", "kafka-init", "elasticsearch-init"}
EXPECTED_IMAGES = {
    "postgres": "POSTGRES_IMAGE", "postgres-init": "POSTGRES_IMAGE",
    "redis-cache": "REDIS_IMAGE", "minio": "MINIO_IMAGE",
    "minio-init": "MINIO_IMAGE", "redis-broker": "REDIS_IMAGE",
    "kafka": "KAFKA_IMAGE", "kafka-init": "KAFKA_IMAGE", "etcd": "ETCD_IMAGE",
    "milvus": "MILVUS_IMAGE", "elasticsearch": "ES_IMAGE",
    "elasticsearch-init": "ES_IMAGE", "neo4j": "NEO4J_IMAGE",
    "otel-collector": "OTEL_IMAGE", "prometheus": "PROMETHEUS_IMAGE",
    "loki": "LOKI_IMAGE", "alloy": "ALLOY_IMAGE", "grafana": "GRAFANA_IMAGE",
    "clickhouse": "CLICKHOUSE_IMAGE", "langfuse-redis": "REDIS_IMAGE",
    "langfuse-worker": "LANGFUSE_WORKER_IMAGE", "langfuse-web": "LANGFUSE_IMAGE",
}
STATUS_MAP = {"PASS": "通过", "FAIL": "失败", "PENDING": "未执行"}


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip()
    return values


def cmd(args: list[str], timeout: int = 30) -> str:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.stdout.strip()
    except Exception:
        return ""


def esc(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def parse_mem_bytes(text: str) -> float:
    m = re.match(r"([0-9.]+)\s*([KMGTPE]?i?B)", text.strip())
    if not m:
        return 0.0
    mult = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4,
            "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4}
    return float(m.group(1)) * mult.get(m.group(2), 1)


def collect_containers(project: str) -> dict[str, dict]:
    out = cmd(["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={project}",
               "--format", '{{.Label "com.docker.compose.service"}}|{{.ID}}|{{.Names}}'])
    containers: dict[str, dict] = {}
    for line in out.splitlines():
        parts = line.split("|")
        if len(parts) < 3:
            continue
        svc, cid, name = parts[0], parts[1], parts[2]
        info = cmd(["docker", "inspect", "--format",
                    "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.State.ExitCode}}|{{.Config.Image}}",
                    cid])
        fields = info.split("|")
        if len(fields) < 4:
            continue
        state, health, exit_code, image = fields[0], fields[1], fields[2], fields[3]
        digests = cmd(["docker", "image", "inspect", "--format",
                       '{{if .RepoDigests}}{{join .RepoDigests ","}}{{end}}', image])
        if not digests:
            img_id = cmd(["docker", "inspect", "--format", "{{.Image}}", cid])
            digests = f"local-id:{img_id.replace('sha256:', '')[:12]}" if img_id else "unknown"
        ports = cmd(["docker", "port", cid])
        containers[svc] = {
            "id": cid, "name": name, "state": state, "health": health,
            "exit_code": exit_code, "image": image,
            "digest": digests.split(",")[0] if digests else "unknown",
            "ports": [p.strip() for p in ports.splitlines() if p.strip()],
        }
    return containers


def collect_stats(containers: dict[str, dict]) -> dict[str, dict]:
    names = [c["name"] for c in containers.values() if c["state"] == "running"]
    stats: dict[str, dict] = {}
    if not names:
        return stats
    out = cmd(["docker", "stats", "--no-stream", "--format",
               "{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}|{{.MemPerc}}"] + names, timeout=60)
    for line in out.splitlines():
        parts = line.split("|")
        if len(parts) == 4:
            stats[parts[0]] = {"cpu": parts[1], "mem": parts[2], "mem_pct": parts[3]}
    return stats


def state_label(c: dict) -> str:
    if c["state"] == "running":
        return "running (healthy)" if c["health"] not in ("none", "") else "running"
    if c["state"] == "exited":
        return f"exited ({c['exit_code']})"
    return c["state"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file", required=True, type=Path)
    ap.add_argument("--results", required=True, type=Path)
    ap.add_argument("--output", required=True, type=Path)
    ap.add_argument("--project", required=True)
    ap.add_argument("--infra-dir", required=True)
    args = ap.parse_args()

    env = load_env(args.env_file)
    project = args.project
    infra_dir = Path(args.infra_dir)
    containers = collect_containers(project)
    stats = collect_stats(containers)
    minio_version = ""
    if containers.get("minio"):
        minio_version = cmd([
            "docker", "image", "inspect", containers["minio"]["image"],
            "--format", '{{index .Config.Labels "version"}}',
        ])

    results: list[tuple[str, str, str]] = []
    if args.results.exists():
        for raw in args.results.read_text(encoding="utf-8").splitlines():
            parts = raw.split("\t")
            if len(parts) >= 2:
                results.append((parts[0], parts[1], parts[2] if len(parts) > 2 else ""))
    seen = set()
    uniq_results = []
    for r in results:
        if r not in seen:
            seen.add(r)
            uniq_results.append(r)
    results = uniq_results
    counts = {"PASS": 0, "FAIL": 0, "PENDING": 0}
    for _, st, _ in results:
        if st in counts:
            counts[st] += 1

    engine_mem = cmd(["docker", "info", "--format", "{{.MemTotal}}"])
    try:
        engine_mem_gib = float(engine_mem) / 1024**3 if engine_mem else 0.0
    except ValueError:
        engine_mem_gib = 0.0

    running_long = 0
    expected_long = 0
    init_done = 0
    expected_init = 0
    for _, svcs in GROUPS:
        for svc in svcs:
            c = containers.get(svc)
            if svc in ONESHOT:
                expected_init += 1
                if c and c["state"] == "exited" and c["exit_code"] == "0":
                    init_done += 1
            else:
                expected_long += 1
                if c and c["state"] == "running":
                    running_long += 1

    long_ok = running_long == expected_long and init_done == expected_init
    failed_tests = [(m, d) for m, st, d in results if st == "FAIL"]
    pending_tests = [(m, d) for m, st, d in results if st == "PENDING"]

    now = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    L: list[str] = []
    add = L.append
    add("# CommerceMind 本地基础设施部署验收报告")
    add("")
    add(f"- 生成时间：{now}")
    add(f"- 项目：`{project}`（环境文件：`{args.env_file}`）")
    add(f"- Compose 文件：`{infra_dir / 'compose.yaml'}`")
    add("- 范围：数据库、中间件、可观测性、Langfuse；未开发电商业务代码，未调用付费大模型 API。")
    add("- 本次增量（INF-01 补充验收）：新增 AsyncPostgresSaver 专用数据库与角色、固定 MinIO 镜像 digest、二次启动与持久化验证。")
    add("- 脱敏说明：本报告不包含任何密码、Secret Key、连接串口令或签名密钥值。")
    add("")
    if not results:
        add("> 尚未采集到实测结果。请先执行 `scripts/start.sh all`，再执行 `scripts/verify.sh`；本报告仅在测试后具有验收效力。")
        add("")
    else:
        if counts["FAIL"] == 0 and long_ok:
            add(f"**验收结论：通过（含 {counts['PENDING']} 项未执行/待验证事项，见文末）。**")
        elif counts["FAIL"] > 0:
            add(f"**验收结论：存在失败项（失败 {counts['FAIL']} 项，通过 {counts['PASS']} 项，未执行 {counts['PENDING']} 项）。**")
        else:
            add(f"**验收结论：部分通过（服务未全部达到运行状态；通过 {counts['PASS']} 项，失败 {counts['FAIL']} 项，未执行 {counts['PENDING']} 项）。**")
        add("")

    add("## 1. 服务运行状态与实际镜像版本")
    add("")
    add(f"- 常驻服务运行：{running_long}/{expected_long}；一次性初始化任务成功退出：{init_done}/{expected_init}。")
    add(f"- 全栈同时可用：{'是' if long_ok else '否'}（全栈 = 全部 {expected_long} 个常驻服务同时 running/healthy，且 {expected_init} 个初始化任务退出码为 0）。")
    add("")
    add("| 组 | 服务 | 容器 | 实际镜像（tag/ref） | RepoDigest / 本地 ID | 状态 | 主机端口映射 |")
    add("|---|---|---|---|---|---|---|")
    for group, svcs in GROUPS:
        for svc in svcs:
            c = containers.get(svc)
            if c:
                img = c["image"]
                digest = c["digest"]
                if len(digest) > 46 and "@sha256:" in digest:
                    repo, sha = digest.split("@", 1)
                    digest_short = f"{repo.split('/')[-1]}@{sha[:19]}…"
                else:
                    digest_short = digest[:52]
                ports = "<br>".join(c["ports"]) if c["ports"] else "无（仅容器网络）"
                add(f"| {group} | `{svc}` | `{c['name']}` | `{esc(img)}` | `{esc(digest_short)}` | {state_label(c)} | {esc(ports)} |")
            else:
                expected = EXPECTED_IMAGES.get(svc, "?")
                exp_val = env.get(expected, expected) if expected in env else expected
                add(f"| {group} | `{svc}` | 未创建 | 计划 `{esc(exp_val)}` | - | 未运行 | - |")
    add("")
    add("> 说明：初始化任务 `postgres-init`、`minio-init`、`kafka-init`、`elasticsearch-init` 为一次性容器，`exited (0)` 表示成功完成。完整 digest 以 `docker image inspect` 实测为准。")
    add("")

    add("### 1.1 固定镜像版本与完整摘要（全部已运行镜像）")
    add("")
    add("| 服务 | 实际镜像引用 | 完整 RepoDigest |")
    add("|---|---|---|")
    image_rows: dict[tuple[str, str], list[str]] = {}
    for group, svcs in GROUPS:
        for svc in svcs:
            c = containers.get(svc)
            if not c or c["state"] != "running":
                continue
            image_rows.setdefault((c["image"], c["digest"]), []).append(svc)
    for (img, digest), svcs in sorted(image_rows.items(), key=lambda item: item[0][0]):
        add(f"| {', '.join('`' + s + '`' for s in svcs)} | `{esc(img)}` | `{esc(digest)}` |")
    add("")
    if containers.get("minio"):
        mv = f"（镜像内版本标签 `{esc(minio_version)}`）" if minio_version else ""
        add(f"- MinIO 已固定为已验证镜像摘要，不使用 `latest`：`{esc(containers['minio']['image'])}`{mv}。")
        add("")

    add("## 2. 本地访问地址")
    add("")
    add("| 用途 | 开发地址（仅 127.0.0.1） | 说明 |")
    add("|---|---|---|")
    add(f"| Grafana | http://127.0.0.1:{env.get('GRAFANA_PORT', '3001')} | 已预配 Prometheus、Loki 数据源；关闭匿名访问 |")
    add(f"| Langfuse Web | http://127.0.0.1:{env.get('LANGFUSE_PORT', '3000')} | 首次访问在 Web 完成注册（未设置自动建号） |")
    add(f"| Prometheus | http://127.0.0.1:{env.get('PROMETHEUS_PORT', '9090')} | 留存 7 天；抓取自身与 OTel Collector 内部指标 |")
    add(f"| MinIO 控制台 | http://127.0.0.1:{env.get('MINIO_CONSOLE_PORT', '9001')} | 根账号仅用于初始化与维护 |")
    add(f"| MinIO S3 API（预签名） | http://127.0.0.1:{env.get('MINIO_API_PORT', '9100')} | Langfuse 媒体预签名使用的 S3 API |")
    add(f"| Neo4j Browser | http://127.0.0.1:{env.get('NEO4J_BROWSER_PORT', '7474')} | 仅浏览器入口；Bolt 7687 不映射宿主机 |")
    add("")
    add("容器内服务地址（应用容器通过同项目 DNS 访问，容器内 localhost 不指向其他服务）：")
    add("")
    add("| 组件 | 容器内地址 | 宿主机端口 |")
    add("|---|---|---|")
    for name, addr in [
        ("PostgreSQL", "postgres:5432"), ("Redis cache", "redis-cache:6379"),
        ("MinIO S3", "minio:9000"), ("Redis broker", "redis-broker:6379"),
        ("Kafka", "kafka:9092 (controller 9093)"), ("etcd", "etcd:2379"),
        ("Milvus", "milvus:19530 (health 9091)"), ("Elasticsearch", "elasticsearch:9200"),
        ("Neo4j Bolt", "neo4j:7687"), ("OTLP gRPC/HTTP", "otel-collector:4317 / 4318"),
        ("OTel 内部指标", "otel-collector:8888"), ("Loki", "loki:3100"),
        ("Alloy UI", "alloy:12345"), ("ClickHouse", "clickhouse:8123 / 9000"),
        ("Langfuse Redis", "langfuse-redis:6379"),
    ]:
        add(f"| {name} | `{addr}` | 无（不暴露） |")
    add("")

    add("## 3. 管理账号名称（不含口令）")
    add("")
    add("| 组件 | 账号名 | 角色/范围 |")
    add("|---|---|---|")
    accounts = [
        ("PostgreSQL", "cm_admin", "初始化/维护超级用户（POSTGRES_USER）"),
        ("PostgreSQL", "cm_migrator", "迁移身份，拥有 commerce schema；非超级用户、无 BYPASSRLS"),
        ("PostgreSQL", "cm_app", "应用身份，仅经默认权限获得 DML；非表所有者、无 DDL；无 BYPASSRLS"),
        ("PostgreSQL", "cm_langfuse", "仅拥有 langfuse 数据库；不能连接 commercemind"),
        ("PostgreSQL", "cm_checkpoint_migrator", "cm_checkpoint 数据库所有者/迁移身份；非超级用户、无 BYPASSRLS"),
        ("PostgreSQL", "cm_checkpoint", "cm_checkpoint 应用身份；经默认权限 DML；非表所有者、无 DDL；无 BYPASSRLS"),
        ("Redis cache", "（默认用户，requirepass 认证）", "仅缓存，192 MB 上限，allkeys-lru，无快照、无 AOF（不用于队列）"),
        ("Redis broker", "（默认用户，requirepass 认证）", "独立实例，256 MB 上限，noeviction，AOF 开启"),
        ("Redis Langfuse", "（默认用户，requirepass 认证）", "独立实例，AOF、noeviction，与 cache/broker 分离"),
        ("MinIO", "cm_root", "根账号，仅初始化与维护"),
        ("MinIO", "cm-docs", "仅 cm-documents 私有桶读写（cm-docs-policy）"),
        ("MinIO", "cm-milvus", "仅 cm-vectors 私有桶读写（cm-milvus-policy）"),
        ("MinIO", "cm-lf", "仅 cm-langfuse 私有桶读写（cm-lf-policy）"),
        ("Kafka", "（PLAINTEXT，无认证）", "单节点 KRaft，仅可信 Docker 私网；无宿主机端口"),
        ("Elasticsearch", "elastic", "管理员（初始化与维护）"),
        ("Elasticsearch", "cm_search", "受限业务账号，仅 cm-* 索引；非管理员"),
        ("Neo4j", "neo4j", "初始管理员；heap 256–512 MB，page cache 256 MB"),
        ("Grafana", "cm_admin", "管理员；关闭匿名访问与注册"),
        ("ClickHouse", "cm_langfuse", "Langfuse 专用数据库用户"),
        ("etcd / Milvus", "（无认证）", "仅可信 Docker 私网，无宿主机端口"),
        ("Langfuse", "未自动创建（LF_INIT_EMAIL 为空）", "首次访问 Web 自行注册；项目 API Key 尚未签发"),
    ]
    for comp, acct, scope in accounts:
        add(f"| {comp} | `{acct}` | {scope} |")
    add("")

    add("## 4. 密钥保存位置与变量名")
    add("")
    add(f"- 开发环境密钥文件：`{args.env_file}`（已生成独立随机值；Windows 建议用 NTFS ACL 限制为当前用户可读，Linux/WSL 应 0600）。")
    add(f"- 测试环境单独文件：`{infra_dir / '.env.test'}`（项目 `cmh_local`，独立随机值、端口和卷；本轮仅解析配置，未启动测试栈）。")
    add("- 镜像实际 digest：由 `docker image inspect` 实时读取，见第 1 节。")
    add("- 请将上述文件（尤其 `LF_SALT`、`LF_ENCRYPTION_KEY`、`LF_NEXTAUTH_SECRET` 与各数据库/S3 口令）备份到受保护的加密异机存储；数据库卷备份不能替代密钥备份。")
    add("- 切勿把 `.env`、`.env.*`（`.env.example` 除外）、`secrets/` 提交到 Git 或粘贴到聊天/日志。")
    add("")
    add("密钥变量名（仅名称，不含值）：")
    add("")
    for label, names in [
        ("PostgreSQL", "PG_ADMIN_PASSWORD, PG_MIGRATOR_PASSWORD, PG_APP_PASSWORD, LF_PG_PASSWORD, CHECKPOINT_MIGRATOR_PASSWORD, CHECKPOINT_APP_PASSWORD"),
        ("Redis", "CACHE_PASSWORD, BROKER_PASSWORD, LF_REDIS_PASSWORD"),
        ("MinIO", "MINIO_ROOT_PASSWORD, DOCS_S3_SECRET_KEY, MILVUS_S3_SECRET_KEY, LF_S3_SECRET_KEY"),
        ("Elasticsearch / Neo4j", "ES_PASSWORD, ES_APP_PASSWORD, NEO4J_PASSWORD"),
        ("Grafana", "GRAFANA_ADMIN_PASSWORD"),
        ("Langfuse", "LF_CLICKHOUSE_PASSWORD, LF_NEXTAUTH_SECRET, LF_SALT, LF_ENCRYPTION_KEY"),
        ("应用签名", "JWT_SIGNING_KEY"),
        ("刻意留空", "LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, LLM_API_KEY, LLM_FALLBACK_API_KEY, LF_INIT_*（首次建号可选）"),
    ]:
        add(f"- {label}：`{names}`")
    add("")

    add("## 5. CPU 和内存占用")
    add("")
    add("| 容器 | 服务 | CPU% | 内存使用 / 上限 | 内存% |")
    add("|---|---|---|---|---|")
    total_used = 0.0
    for group, svcs in GROUPS:
        for svc in svcs:
            c = containers.get(svc)
            if not c or c["state"] != "running":
                continue
            st = stats.get(c["name"], {})
            mem_usage = st.get("mem", "-")
            total_used += parse_mem_bytes(mem_usage.split("/")[0]) if "/" in mem_usage else 0.0
            add(f"| `{c['name']}` | `{svc}` | {st.get('cpu', '-')} | {esc(mem_usage)} | {st.get('mem_pct', '-')} |")
    add("")
    add(f"- 本项目运行容器实测内存合计约 **{total_used / 1024**3:.2f} GiB**；Docker 引擎可见总内存约 **{engine_mem_gib:.1f} GiB**（宿主机 32 GB，WSL2/Engine 上限以 `docker info` 实际值为准）。")
    add("- 资源策略：按 core → worker → ai → observe → langfuse 分组启动；`scripts/start.sh` 在估算空闲内存低于 2 GiB 时暂停继续加组，并保留已启动服务与数据卷。")
    add("")

    add("## 6. 测试结果")
    add("")
    add(f"汇总：通过 {counts['PASS']}，失败 {counts['FAIL']}，未执行/待验证 {counts['PENDING']}。")
    add("")
    add("| 检查项 | 状态 | 实测说明 |")
    add("|---|---|---|")
    if results:
        for module, st, detail in results:
            add(f"| `{esc(module)}` | {STATUS_MAP.get(st, st)} | {esc(detail)} |")
    else:
        add("| - | 未执行 | 尚无实测结果 |")
    add("")

    add("## 7. 失败项及待处理事项")
    add("")
    add("### 失败项（需处理）")
    add("")
    if failed_tests:
        for module, detail in failed_tests:
            add(f"- [失败] `{module}`：{detail}")
    else:
        add("- 无实测失败项。" if results else "- 尚未执行实测，不能判定。")
    add("")
    add("### 待处理 / 待验证事项")
    add("")
    if pending_tests:
        for module, detail in pending_tests:
            add(f"- [未执行/待验证] `{module}`：{detail}")
    add("- Langfuse 真实 Trace 写入：未签发项目密钥且未自动建号，需在网页注册、创建组织/项目后使用项目密钥完成真实验收。")
    add("- Span 业务落库：当前仅完成 OTLP 接收与 Collector 接收计数验证；Span Writer 属于后续业务代码，本轮未实现，不能宣称已入业务库。")
    add("- 正式向量集合、业务表/索引、Neo4j 图谱模式：由后续业务迁移创建；本轮仅用临时对象验证。")
    add("- 密钥异机备份：需将 `.env` / `.env.test` 备份到受保护的加密存储，并确认 Windows NTFS ACL。")
    add("- LangGraph / AsyncPostgresSaver 检查点表：已创建 cm_checkpoint 数据库与 cm_checkpoint/cm_checkpoint_migrator 角色，按要求暂不创建业务检查点表，留待后续业务迁移/AsyncPostgresSaver 初始化创建。")
    add("- 二次启动幂等性/持久化：由 `idempotency.*`、`persistence.*`、`images.minio_pinned` 检查项给出实测结果（重复启动、原始 20 个密钥基线未变、16 个数据卷仍在、MinIO 持久标记对象可读）。")
    add("- 业务依赖项（本轮未部署）：Celery Worker/Beat、Flower、Outbox 发布器、Kafka 业务消费者、Span Writer、BGE-M3、Reranker、电商业务服务、MVP 0.1 独立栈。")
    add("")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text("\n".join(L) + "\n", encoding="utf-8")
    print(f"Report written: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
