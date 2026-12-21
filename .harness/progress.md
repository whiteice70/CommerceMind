# CommerceMind 开发进度交接

## 2026-12-21 17:20 (GMT+8) — M0-01 / 20261221-172015-m0-01

- **任务与轮次**：`M0-01` / `20261221-172015-m0-01` / 2026-12-21 17:20:15 +08:00
- **前置复核**：`INF-01` 已有验收回执 `infra/reports/acceptance-cm_dev-latest.md`（2026-12-20 23:49 版，86 通过 / 0 失败 / 2 未执行）；当前 `cm_dev` 18 常驻容器运行中、4 个一次性 init 容器 `Exited (0)`；未修改 `infra/`、`.env`、容器或数据卷。
- **状态**：`passed`
- **基线**：本轮开始时无 Git 仓库（`git status` 返回 not a git repository），按 Harness 第 02 节记录目录快照：`.harness/runs/20261221-172015-m0-01/baseline-files.txt`、`baseline.md`。开工前工作区仅 `infra/`、本轮复制的 `docs/` 三份 V2.6.1 文档与 `.workbuddy/`；无应用代码/测试/验证脚本。未发现 `cm_mvp` 目录或容器。
- **实际修改**：
  - `AGENTS.md`、`.gitignore`
  - `docs/CommerceMind-Design-v2.6.1.md`、`docs/CommerceMind-Harness-v2.6.1.md`、`docs/CommerceMind-Tasks-v2.6.1.json`（从用户提供文件复制）
  - `backend/pyproject.toml`、`backend/requirements.lock`
  - `backend/app/__init__.py`、`backend/app/api/__init__.py`、`backend/app/core/__init__.py`、`backend/app/core/config.py`、`backend/app/main.py`
  - `scripts/doctor.py`、`scripts/verify.py`
  - `tests/conftest.py`、`tests/unit/test_health.py`、`tests/unit/test_doctor.py`、`tests/unit/test_verify_contract.py`
  - `.harness/state.json`、`.harness/progress.md`
- **环境**：用户新建 conda 环境 `D:\conda3\envs\commercemind\python.exe`（Python 3.12.4）；安装 `fastapi==0.168.3`、`uvicorn==0.58.0`、`pydantic==2.14.4`、`pydantic-settings==2.16.4`、`httpx==0.29.0`、`pytest==9.2.0`。模型目录已存在 `embedding/bge-m3`、`reranker/bge-reranker-large`（本轮未加载/未调用 GPU，不据此声称模型推理已验收）。使用 `MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0`，未调用付费 API。
- **验证**：
  1. `D:\conda3\envs\commercemind\python.exe scripts\doctor.py --target core --json` → exit 0；4 项必检均 PASS（Python 3.12.4、依赖齐全、必需文件存在、127.0.0.1:8080 空闲）。证据：`.harness/runs/20261221-172015-m0-01/doctor.json`、`doctor.exit`。
  2. `D:\conda3\envs\commercemind\python.exe scripts\verify.py --task M0-01 --run-id 20261221-172015-m0-01` → exit 0；`tests=15, passed=15, failed=0, errors=0, skipped=0, duration≈13s`。证据：`.harness/runs/20261221-172015-m0-01/report.md`、`report.json`、`junit.xml`、`pytest-output.txt`、`commands.log`。
  3. 覆盖范围（真实执行 pytest）：`/health/live` 无外部依赖返回 200 且仅 `{"status":"ok"}`；响应不含环境秘密；`doctor` 必检/端口冲突/缺依赖/未知目标/旧 Python 拒绝；`verify` 零收集、失败子进程、跳过必测、低于最小用例数均不通过；未知 task 返回退出码 2。
  4. 测试警告：Starlette TestClient 提示 `httpx` deprecation warning（不影响通过，未升级为功能失败）。
- **证据**：见 `.harness/runs/20261221-172015-m0-01/` 下 `report.md`、`report.json`、`junit.xml`、`pytest-output.txt`、`commands.log`、`doctor.json`、`baseline-files.txt`、`baseline.md`；`backend/requirements.lock`。
- **遗留与风险 / 未执行项**：
  - 未连接真实 PostgreSQL/Redis/Kafka/Milvus/ES/Neo4j/模型或浏览器；M0-01 范围不要求。
  - `INF-01` 原有未验证项保留：Langfuse 真实 Trace 写入、Span 业务落库。
  - 本轮开始时无 Git 仓库（现场无 `.git`）；M0-01 完成后已初始化 Git，提交 `2601301` 并推送到 `https://github.com/whiteice70/CommerceMind` 的 `main`。
  - `.harness/runs/` 已在 `.gitignore` 中排除。
  - 用户提供的 DeepSeek API Key 未写入任何文件/日志/状态；后续需要真实调用时必须先完成配置注入与授权开关，本轮保持禁用。
- **环境/进程**：未启动/停止任何 Docker 容器，未修改 `infra`；`cm_dev` 容器保持既有运行状态；测试只写入临时目录与本 run 证据目录。
- **下一步**：M0-02（异步数据库、迁移、测试栈隔离）与 M0-04（Vue 工作区）均已满足前置（M0-01、INF-01 通过）。建议下一条命令：
  `D:\conda3\envs\commercemind\python.exe scripts\doctor.py --target core`
  随后按 `docs/CommerceMind-Harness-v2.6.1.md` 第 05 节领取 M0-02。

## 2026-12-21 17:39 (GMT+8) — M0-02 / 20261221-173954-m0-02

- **任务与轮次**：`M0-02` 异步数据库、迁移、测试栈隔离 / `20261221-173954-m0-02` / 2026-12-21 17:39:54 +08:00
- **前置复核**：`INF-01`、`M0-01` 均已 passed；`infra/`、`infra/.env`、`infra/.env.test`、`cm_dev` 容器与数据卷未修改。开工时 `cm_dev` 18 个常驻容器运行中；`HEAD=9747a3a`，工作树仅有本轮进行中的改动。
- **状态**：`passed`
- **基线**：`9747a3a`（`main`，工作树在本轮改动前干净）。
- **实际修改**：
  - `backend/app/core/config.py`：新增 `PG_*`/`DATABASE_URL`/`ALEMBIC_DATABASE_URL` 配置与 `sqlalchemy_url()`（运行时 `cm_app`）、`migration_url()`（迁移 `cm_migrator`）；密码使用 `SecretStr`，`repr/str` 不暴露。
  - `backend/app/infrastructure/__init__.py`、`backend/app/infrastructure/db.py`：异步引擎/会话工厂（懒连接）与带超时的 `SELECT 1` 就绪探针。
  - `backend/app/main.py`：lifespan 创建/释放引擎；`/health/live` 保持无外部依赖 200；新增 `/health/ready`（DB 可用 200 `{"status":"ready"}`，否则 503 `{"status":"not_ready"}`）。
  - `backend/alembic.ini`、`backend/migrations/env.py`、`backend/migrations/script.py.mako`、`backend/migrations/versions/0001_baseline.py`：Alembic 异步迁移环境，版本表位于 `commerce` schema；baseline 不建任何业务表。
  - `deploy/compose.test.yaml`、`scripts/teststack.py`：仅覆盖测试项目 `cmh_local` 的 `postgres` 端口到 `127.0.0.1:15432`；`up/stop/status` 仅操作 `core` profile 的 `postgres` 与一次性 `postgres-init`，不删除卷、不触碰 `cm_dev`。
  - `backend/pyproject.toml`、`backend/requirements.lock`：声明并锁定 `SQLAlchemy`、`asyncpg`、`alembic`、`greenlet`。
  - `scripts/verify.py`：新增 M0-02 映射（6 个测试文件、最少 18 个用例、`CMH_TEST_STACK=1`）。
  - `tests/unit/test_db_config.py`、`tests/unit/test_readiness.py`、`tests/integration/test_m0_02_database.py`。
  - `.harness/state.json`、`.harness/progress.md`。
- **环境**：`D://conda3//envs//commercemind//python.exe`（Python 3.12.4）；新增依赖安装到同一环境并更新锁文件。测试栈使用 `infra/.env.test` 中已有密钥（不回显、未修改）。
- **验证**：
  1. 首次直接运行集成测试失败：`alembic.ini` 缺少日志配置段导致 `KeyError: 'formatters'`；已补齐标准 `[loggers]/[handlers]/[formatters]` 后复测通过。
  2. `D://conda3//envs//commercemind//python.exe scripts\doctor.py --target core --json` → exit 0；4 项必检 PASS。证据：`.harness/runs/20261221-173954-m0-02/doctor.json`、`doctor.exit`。
  3. `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M0-02 --run-id 20261221-173954-m0-02` → exit 0；`tests=20, passed=20, failed=0, errors=0, skipped=0`（19 单元 + 1 集成）。证据：`.harness/runs/20261221-173954-m0-02/report.md`、`report.json`、`junit.xml`、`pytest-output.txt`、`commands.log`、`teststack-status.txt`。
  4. 集成测试真实连接隔离库 `127.0.0.1:15432`（`cmh_local`）：在新建空库创建 `commerce` schema 后 `alembic upgrade head` 成功，版本为 `0001_baseline`，`commerce` schema 下仅 1 张 `alembic_version` 表（无业务表）；重复 `upgrade head` 仍为同一版本、仍 1 张表；应用以 `cm_app` 连接该库时 `/health/live` 200、`/health/ready` 200。临时测试库在 `finally` 中删除。
  5. 断库场景为单元测试：将 `DATABASE_URL` 指向本机未监听端口，`/health/live` 200、`/health/ready` 503 `{"status":"not_ready"}`。属于连接失败模拟，尚未通过停止真实 PostgreSQL 容器演练。
  6. 测试夹具结束时调用 `teststack.py stop`：`cmh_local-postgres-1` 为 `Exited (0)`，`cmh_local_pgdata` 卷保留。`cm_dev` 仍为 18 个常驻容器运行中（未改动）。
- **证据**：`.harness/runs/20261221-173954-m0-02/`（report.md、report.json、junit.xml、pytest-output.txt、commands.log、doctor.json、doctor.exit、teststack-status.txt）；`backend/requirements.lock`。
- **遗留与风险 / 未执行项**：
  - 未验证 Redis/Kafka/Milvus/ES/Neo4j/模型/浏览器/前端；不在 M0-02 范围。
  - 真实断库演练（停止数据库容器）未执行；真实 Redis 等其它依赖就绪检查未接入 `/health/ready`。
  - `INF-01` 原有待验证项保留：Langfuse 真实 Trace 写入、Span 业务落库。
  - `.harness/runs/` 仍被 `.gitignore` 排除，不进入远端提交；验收证据保留在本机。
  - 用户提供的 DeepSeek API Key 未写入任何文件/日志/状态；`MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0` 保持不变。
- **环境/进程**：未修改或停止任何 `cm_dev` 容器/卷；仅启动并停止隔离测试栈 `cmh_local`（`127.0.0.1:15432`，卷保留）；未修改 `infra/.env`/`infra/.env.test`。
- **下一步**：`M0-04`（Vue 工作区与共享 HTTP 客户端）与 `M1-01`（租户、成员、RLS）前置均已满足；按 Demo A 最短路径建议先做 `M0-04`。复验 M0-02：
  `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M0-02`

## 2026-12-21 17:51 (GMT+8) — M0-04 / 20261221-175101-m0-04

- **任务与轮次**：`M0-04` Vue 工作区与共享 HTTP 客户端 / `20261221-175101-m0-04` / 2026-12-21 17:51:01 +08:00
- **前置复核**：`INF-01`、`M0-01`、`M0-02` 均为 passed；`infra/`、`infra/.env`、`infra/.env.test`、`cm_dev` 容器/卷与数据库未改动；`cmh_local-postgres-1` 保持 `Exited (0)`。`HEAD=17096e3`，开工时工作树干净。
- **状态**：`passed`
- **基线**：`17096e3`（`main`，工作树在本轮改动前干净）。
- **实际修改**：
  - `frontend/package.json`、`frontend/pnpm-workspace.yaml`、`frontend/pnpm-lock.yaml`：pnpm 工作区（`apps/*`、`packages/*`），固定 `packageManager=pnpm@12.30.1`、Node `>=22.12.0`；pnpm 12 安装时按供应链接策略在 `pnpm-workspace.yaml` 追加 `minimumReleaseAgeExclude`（@volar/@vue/language-core、vite、vue-tsc）；未执行 `pnpm approve`。
  - `frontend/packages/http-client/`（`@commercemind/http-client`）：Axios 共享客户端 `createHttpClient`（`GET/POST/PUT`、默认 `/api/v1`、15s 超时），统一 `ApiError`（code/message/request_id/status/retryable），`normalizeApiError` 支持嵌套 `error`、顶层、FastAPI `detail` 对象、`X-Request-ID` 头回退、非 JSON 响应、超时、断网与取消；5xx 使用通用文案且不暴露上游内部消息；密码/Token 不写入存储。
  - `frontend/apps/consumer/`（`@commercemind/consumer`）：Vue 3 + TypeScript + Vite + Pinia + Vue Router 消费者入口；开发端口 `127.0.0.1:8080`（代理 `/api` 到 `127.0.0.1:8000`），Pinia 错误 store，`ApiErrorBanner` 展示错误码、`request_id`、可重试标记与关闭按钮，`HomeView` 提供模拟 503 按钮。
  - 模拟错误通过 `services/demoClient.ts` 的 Axios 适配器返回 503（`DEPENDENCY_UNAVAILABLE`，`request_id=req-sim-7f3a9c21`），走真实共享客户端规范化链路；不依赖后端接口。
  - `scripts/verify.py`：新增 M0-04 前端验收分支（按包执行 `vitest run --reporter=junit`、读取 JUnit 计数、`typecheck`、消费者 `build` 并校验 `dist/index.html` 非空），保留既有 pytest 分支与 `evaluate_pytest_result` 行为。
  - `AGENTS.md`：补充前端 pnpm 命令约定。
  - `.harness/state.json`、`.harness/progress.md`。
  - 未修改后端业务代码、`infra/`、数据库、容器或数据卷；未新增后端/前端运行时依赖到 conda 环境。
- **环境**：Node `v22.22.2`、npm `10.9.7`、corepack `0.34.6`、pnpm `12.30.1`（`corepack pnpm`）；npm registry 为 `https://registry.npmmirror.com`。前端依赖精确锁定于 `frontend/pnpm-lock.yaml`（Vue 3.5.48、Vite 8.4.5、TypeScript 5.9.3、Pinia 4.1.1、Vue Router 5.7.6、Axios 1.22.0、Vitest 5.1.2、@vue/test-utils 2.6.0、jsdom 31.3.0、vue-tsc 3.4.4）。安装共 183 包，`frontend/node_modules` 与 `dist/` 均被 `.gitignore` 忽略。
- **验证**：
  1. `D://conda3//envs//commercemind//python.exe scripts\doctor.py --target core --json` → exit 0；4 项必检 PASS。证据：`.harness/runs/20261221-175101-m0-04/doctor.json`、`doctor.exit`。
  2. `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M0-04 --run-id 20261221-175101-m0-04` → exit 0；`tests=15, passed=15, failed=0, errors=0, skipped=0, duration≈7.9s`。证据：`.harness/runs/20261221-175101-m0-04/report.md`、`report.json`、`junit-http-client.xml`、`junit-consumer.xml`、`vitest-http-client.txt`、`vitest-consumer.txt`、`typecheck-http-client.txt`、`build-consumer.txt`、`commands.log`。
     - `typecheck:@commercemind/http-client` exit 0。
     - `tests:@commercemind/http-client`：12/12 通过（成功 GET、POST 幂等键与 JSON、嵌套 503 规范化且隐藏内部消息、X-Request-ID 回退、FastAPI detail、非 JSON 502、缺失 request_id、超时、断网、取消、ApiError 透传与序列化、未知异常）。
     - `tests:@commercemind/consumer`：3/3 通过（jsdom + @vue/test-utils；入口渲染、点击模拟 503 后显示 `DEPENDENCY_UNAVAILABLE` 与 `request_id=req-sim-7f3a9c21`、关闭按钮清除）。
     - `build+typecheck:@commercemind/consumer` exit 0；`vite build` 产出 `dist/index.html` 412B、CSS 2798B、JS 160455B；构建产物中可检出 `req-sim-7f3a9c21` 与 `request_id` 字符串。
  3. 回归：`D://conda3//envs//commercemind//python.exe -m pytest tests/unit -q` → 19 passed（含 `verify.py` 合同测试）。证据：`.harness/runs/20261221-175101-m0-04/backend-unit-regression.txt`。
  4. `git check-ignore` 确认 `frontend/node_modules`、`frontend/apps/consumer/dist` 被忽略；`frontend/` 未提交真实密钥。
- **证据**：`.harness/runs/20261221-175101-m0-04/`；`frontend/pnpm-lock.yaml`；`frontend/apps/consumer/dist/index.html`（本地构建产物）。
- **遗留与风险 / 未执行项**：
  - 本轮未连接真实后端 HTTP 服务、真实浏览器（无 Playwright/Chromium 运行）、SSE 流或登录/租户接口；模拟 503 由 Axios 适配器驱动，真实接口联调由 M1-03 及后续任务验收。
  - 仅创建消费者入口；商家端、平台端入口尚未创建（按任务最小范围，不预建空壳）。
  - pnpm 12 提示 `vue-router` 的 `skills` 内容待批准；未执行 `pnpm approve`，不影响安装、测试和构建，后续如确认无风险再处理。
  - `INF-01` 原有待验证项保留：Langfuse 真实 Trace 写入、Span 业务落库。
  - 用户提供的 DeepSeek API Key 未写入任何文件/日志/状态；`MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0` 保持不变。
- **环境/进程**：未启动/停止任何 Docker 容器；未修改 `cm_dev`、`cmh_local` 数据或卷；新增前端构建仅在 `frontend/` 下产生被忽略的 `node_modules`、`dist`。
- **下一步**：`M1-01`（租户、成员、RLS）前置 `M0-02` 已通过，按 Demo A 最短依赖路径建议下一项做 `M1-01`；`M0-03`（错误响应、CI、OTLP 到业务 Span Writer）也已满足前置，可后续安排。复验 M0-04：
  `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M0-04`

## 2026-12-21 18:00 (GMT+8) — M1-01 / 20261221-180025-m1-01

- **任务与轮次**：`M1-01` 租户、成员、RLS / `20261221-180025-m1-01`（F17 独立验收轮次 `20261221-180025-m1-01-f17`）/ 2026-12-21 18:00:25 +08:00
- **前置复核**：`INF-01`、`M0-01`、`M0-02`、`M0-04` 均为 passed；`infra/`、`.env`、`.env.test`、`cm_dev` 容器/卷与数据库未改动；`cmh_local-postgres-1` 原为 `Exited (0)`，测试夹具启动隔离库后已停止。`HEAD=8c987dd`，开工时工作树干净。
- **状态**：`passed`
- **基线**：`8c987dd`（`main`，工作树在本轮改动前干净）。
- **实际修改**：
  - `backend/migrations/versions/0002_iam_tenants_members_rls.py`：新增 `iam` schema；创建 `iam.tenants`、`iam.users`、`iam.memberships`、`iam.security_events`；对 `tenants`/`memberships`/`users` 启用并 `FORCE ROW LEVEL SECURITY`；策略基于 `iam.current_tenant_id()`（事务内 `app.tenant_id`，缺失返回 NULL、非法 UUID 直接报错）；成员表读写均带 `WITH CHECK`；`users` 仅当前租户成员可见、仅可 UPDATE，无 INSERT/DELETE 授权；`security_events` 不对 `cm_app` 开放直接读写，只能通过 `SECURITY DEFINER` 函数 `iam.record_security_event(...)` 写入脱敏事件；`iam` schema 对 `cm_app` 仅授予 USAGE 及必要表/函数权限，并设置后续表/序列/函数默认权限；`downgrade()` 按对象逆序清理。
  - `backend/app/iam/tenant.py`：`TenantContext`、`TenantContextError`（`TENANT_CONTEXT_MISSING` / `TENANT_CONTEXT_INVALID`）、`build_tenant_context` UUID 校验、`apply_tenant_context`/`clear_tenant_context` 使用参数化 `set_config(..., true)` 绑定事务级 `app.tenant_id`/`app.user_id`、`get_current_tenant_id`。
  - `backend/app/iam/audit.py`：`record_security_event` 调用 `iam.record_security_event`，只记录事件类型、原因、request_id、租户/成员 UUID，不写 prompt/载荷/凭证。
  - `backend/app/iam/guard.py`：`TenantGuard.require_context` 在缺失或非法上下文时先用独立短事务记录 `tenant_context_rejected` 安全事件再抛出异常（记录失败不掩盖原始拒绝）；`record_write_rejected` 记录 `tenant_write_rejected`。
  - `backend/app/iam/repository.py`：`list_current_tenant`、`list_current_members`、`add_member`，均要求当前事务上下文并把 `tenant_id` 绑定为当前租户，RLS 作为最终边界。
  - `backend/app/iam/__init__.py`：导出上述接口。
  - `scripts/verify.py`：新增 M1-01 映射与 `FAULT_SPECS["F17"]`，支持 `verify.py --fault F17` 的三阶段故障验收并生成独立报告；未知 task/fault 仍返回退出码 2。
  - `tests/integration/conftest.py`：抽出共享 `isolated_test_env` 会话夹具；`tests/integration/test_m0_02_database.py` 改为动态读取 Alembic head（不再硬编码 `0001_baseline`），移除重复夹具。
  - `tests/unit/test_tenant_context.py`（10 个用例）、`tests/integration/test_m1_01_tenants_rls.py`（6 个用例，含 F17 正常/注入/恢复）。
  - `.harness/state.json`、`.harness/progress.md`。
- **环境/迁移影响**：未新增 Python/Node 依赖，未修改 `infra/`、`.env` 或数据卷。新增迁移 `0002_iam_tenants_members_rls`，仅作用于隔离测试临时库与后续部署；当前 `cm_dev` 业务库 `commercemind` 未执行该迁移，未重置任何数据库。
- **验证**：
  1. `D://conda3//envs//commercemind//python.exe scripts\doctor.py --target core --json` → exit 0；4 项必检 PASS。证据：`.harness/runs/20261221-180025-m1-01/doctor.json`、`doctor.exit`。
  2. `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M1-01 --run-id 20261221-180025-m1-01` → exit 0；`tests=37, passed=37, failed=0, errors=0, skipped=0, duration≈38s`。覆盖：29 个单元测试（含 10 个租户上下文用例）、M0-02 集成回归 1 项、M1-01 集成 7 项（6 个功能/边界用例 + F17）。
     - 功能/边界用例：迁移 head 与 RLS 强制标志；缺上下文三表均返回 0 行且写入被 `42501` 拒绝、`cm_app` 不能直接读 `security_events`；TenantGuard 缺失/非法上下文拒绝并落库 `tenant_context_rejected`；同一 `AsyncConnection`（同一 `pg_backend_pid`）在同一物理连接上 A→B→A 交替读取各自租户/成员/用户且上一事务上下文不泄漏；跨店 UPDATE/DELETE 影响 0 行、跨店成员 INSERT 被 `42501` 拒绝、合法成员写入成功并产生 `tenant_write_rejected` 事件；仓储读取按当前上下文过滤，缺上下文返回 `TENANT_CONTEXT_MISSING`。
  3. `D://conda3//envs//commercemind//python.exe scripts\verify.py --fault F17 --run-id 20261221-180025-m1-01-f17` → exit 0；`tests=1, passed=1, failed=0, skipped=0`。正常基线 → 注入缺失上下文（guard 拒绝并记录 `tenant_context_rejected`）与跨店写入（RLS `42501`、记录 `tenant_write_rejected`、管理视角确认数据未变）→ 恢复后双店读取正常、2 条安全事件保留。证据：`.harness/runs/20261221-180025-m1-01-f17/report.md`、`report.json`、`junit.xml`、`pytest-output.txt`。
  4. 回归复验：`scripts\verify.py --task M0-02 --run-id 20261221-180125-m0-02-r2` → exit 0；`tests=20, passed=20, failed=0, skipped=0`（空库升到新 head、`commerce` schema 仅 `alembic_version`、ready 200/503 保持）。证据：`.harness/runs/20261221-180125-m0-02-r2/`。
  5. 所有临时测试数据库在测试 `finally` 中删除；`cmh_local` 测试栈由夹具停止，数据卷保留；`cm_dev` 未操作。
- **证据**：`.harness/runs/20261221-180025-m1-01/`、`.harness/runs/20261221-180025-m1-01-f17/`、`.harness/runs/20261221-180125-m0-02-r2/`；`backend/migrations/versions/0002_iam_tenants_members_rls.py`；`backend/app/iam/`；`tests/integration/test_m1_01_tenants_rls.py`；`tests/unit/test_tenant_context.py`。
- **遗留与风险 / 未执行项**：
  - F17 本轮仅覆盖数据库事务租户上下文、成员与安全事件路径；模型上下文、缓存、检索候选与订单归属层的跨店隔离按设计由 M4/M6 等后续任务扩展复验。
  - 尚未实现登录/注册、密码哈希、JWT、刷新轮换与 RBAC 接口（属 M1-02/M1-03）；`iam.users` 当前仅支持成员可见/更新，用户创建与凭证字段由 M1-02 迁移补充。
  - 迁移尚未应用到 `cm_dev` 的 `commercemind` 业务库（本轮仅按任务在隔离测试库验证）；后续接入应用启动/部署流程时需按迁移流程执行，不得重置已有数据库。
  - `INF-01` 原有待验证项保留：Langfuse 真实 Trace 写入、Span 业务落库。
  - 用户提供的 DeepSeek API Key 未写入任何文件/日志/状态；`MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0` 保持不变。
- **环境/进程**：未修改或停止任何 `cm_dev` 容器/卷；测试夹具启动并停止 `cmh_local-postgres-1`（卷 `cmh_local_pgdata` 保留）；所有临时库已删除。
- **下一步**：`M1-02`（bcrypt、JWT、轮换、RBAC）前置 `M1-01` 已通过，按 Demo A 最短路径建议下一项做 `M1-02`。复验命令：
  `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M1-01`
  `D://conda3//envs//commercemind//python.exe scripts\verify.py --fault F17`
