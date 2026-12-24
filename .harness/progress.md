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

## 2026-12-21 18:30 (GMT+8) — M1-02 / 20261221-183003-m1-02

- **任务与轮次**：`M1-02` bcrypt、JWT、轮换、RBAC / `20261221-183003-m1-02` / 2026-12-21 18:30:03 +08:00
- **前置复核**：`INF-01`、`M0-01`、`M0-02`、`M0-04`、`M1-01` 均为 passed；`infra/`、`.env`、`.env.test`、`cm_dev` 容器/卷与数据库未改动；开工时 `HEAD=680765b` 工作树干净。
- **状态**：`passed`
- **基线**：`680765b`（`main`）。
- **实际修改**：
  - `backend/migrations/versions/0003_iam_auth_sessions_rbac.py`：`iam.users` 增加 `password_hash`、`password_changed_at` 与哈希长度约束；新增 `iam.auth_sessions`（user_id、tenant_id、session_version、status、revoked_at/reason）与 `iam.refresh_tokens`（主键 `token_hash`，仅存 SHA-256 十六进制摘要；`rotated_at`、`revoked_at`、`replaced_by_hash`；格式/过期约束）；两张认证表为全局认证基础设施、不对浏览器暴露、回收 `cm_app` 的 DELETE 权限；为 `cm_migrator` 增加受限 `app.auth_lookup` 行级策略，仅由 `SECURITY DEFINER` 函数在事务内临时开启，供 `cm_app` 执行登录前查询：`iam.auth_find_user_by_email(text)`（最小用户/哈希/状态）与 `iam.auth_memberships_for_user(uuid)`（成员、租户与角色）；业务表 `tenants`/`memberships`/`users` 的强制 RLS 不变。
  - `backend/app/core/config.py`：新增 `jwt_signing_key`（`SecretStr`）、`jwt_issuer`、`jwt_audience`、`access_token_ttl_sec`（默认 900）、`refresh_token_ttl_sec`（默认 2,592,000）、`bcrypt_rounds`（默认 12）；无内置默认签名密钥。
  - `backend/app/iam/passwords.py`：bcrypt `hash_password`/`verify_password`（`$2b$`、随机盐、4–31 rounds 校验、空/超 72 UTF-8 字节拒绝、畸形哈希安全返回 False）。
  - `backend/app/iam/tokens.py`：`JwtTokenService`（签名密钥至少 32 字节，缺失/过短抛 `TokenConfigurationError`；HS256；`iss/aud/sub/tid/sid/sv/role/token_use/jti/iat/exp` 完整声明；严格算法/签发者/受众/过期/结构校验；区分 `INVALID_ACCESS_TOKEN` 与 `ACCESS_TOKEN_EXPIRED`）；`generate_refresh_token`/`hash_refresh_token`（48 字节随机 URL-safe 原始令牌 + SHA-256 摘要）。
  - `backend/app/iam/rbac.py`：`Role`（consumer/operator/support/tenant_admin/platform_admin）、`Permission` 与最小权限矩阵（运营可导入/发布但不可读私聊或管理成员；客服可领取/结单并读本店会话；租户管理员可管成员与运营权限；平台管理员仅平台跨租户只读权限；消费者仅本人导购/购物车/订单/建单权限）；`has_permission`/`permissions_for` 对未知值安全返回 False/空集。
  - `backend/app/iam/authorization.py`：`AccessDeniedError`、`OwnedResource`、`require_permission`、`is_own_resource`、`authorize_own_resource(context, resource, role, permission)`；统一非枚举化拒绝码 `AUTHENTICATION_REQUIRED`/`PERMISSION_DENIED`/`RESOURCE_NOT_VISIBLE`，要求上下文用户、租户、资源所有者一致且权限满足。
  - `backend/app/iam/auth_service.py`：`AuthService`（`authenticate` 用 bcrypt 校验且状态非 active 拒绝；`list_memberships`；`create_session` 校验活跃成员与启用租户后签发 JWT 与刷新令牌，仅存摘要；`refresh` 行锁串行轮换，旧令牌 `rotated_at` 非空再次提交即判定重放，撤销整会话/全部令牌并递增 `session_version`、写入 `refresh_token_replay` 安全事件，提交后再抛 `RefreshTokenReplayError`；过期/已撤销返回对应错误；成员被移除/租户停用/角色变更时刷新会撤销会话或重签新角色；`logout` 幂等撤销会话；`validate_access_token` 校验 JWT 并检查会话状态、版本、用户/租户与当前成员角色一致，旧令牌立即失效）。
  - `backend/app/iam/__init__.py` 导出新接口；`backend/pyproject.toml` 与 `backend/requirements.lock` 锁定 `bcrypt==5.1.0`、`PyJWT==2.15.1`。
  - `scripts/verify.py`：新增 M1-02 验收映射（10 个单元文件 + 3 个集成文件，最少 100 用例，`CMH_TEST_STACK=1`）。
  - `tests/unit/test_passwords.py`、`tests/unit/test_tokens.py`、`tests/unit/test_rbac.py`、`tests/unit/test_authorization.py`、`tests/integration/test_m1_02_auth_rotation.py`；`tests/integration/test_m1_01_tenants_rls.py` 更新迁移后 iam 表集合与 RLS 断言。
  - `.harness/state.json`、`.harness/progress.md`。
- **环境/迁移影响**：在 `commercemind` conda 环境安装 `bcrypt==5.1.0`、`PyJWT==2.15.1`（清华源）并写入锁文件；未修改 `infra/`、`.env` 或数据卷。新增迁移 `0003_iam_auth_sessions_rbac` 仅在隔离测试临时库执行；`cm_dev` 的 `commercemind` 库未迁移、未重置。
- **验证**：
  1. `D://conda3//envs//commercemind//python.exe scripts\doctor.py --target core --json` → exit 0；4 项必检 PASS。证据：`.harness/runs/20261221-183003-m1-02/doctor.json`、`doctor.exit`。
  2. `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M1-02 --run-id 20261221-183003-m1-02` → exit 0；`tests=104, passed=104, failed=0, errors=0, skipped=0, duration≈46.7s`（91 单元 + 13 集成）。证据：`.harness/runs/20261221-183003-m1-02/report.md`、`report.json`、`junit.xml`、`pytest-output.txt`、`commands.log`。
     - 单元：bcrypt 哈希/校验、空/超长/非法 rounds、畸形哈希；JWT 签发/解码/过期/篡改/错误密钥/签发者/受众/错误 `token_use`/错误算法；刷新令牌随机与摘要；RBAC 角色权限矩阵允许与拒绝、未知角色/权限；本人资源授权（同租户同用户通过；异租户/异用户/缺认证/缺资源/无权限分别拒绝并返回稳定错误码）。
     - 集成（隔离 `cmh_local` 临时库，真实 Alembic head、真实 bcrypt 与 PostgreSQL）：大小写不敏感邮箱登录与错误密码/未知邮箱拒绝；成员列表与跨店/无成员建会话拒绝；JWT 声明、TTL、会话版本校验；数据库仅保存 64 位 SHA-256 刷新令牌摘要，原始令牌不落库；`refresh` 轮换产生新令牌并替换旧哈希；旧刷新令牌重放抛 `RefreshTokenReplayError`，会话撤销、版本 +1、全部令牌失效并落库 `refresh_token_replay/rotated_token_reused` 安全事件，旧/新访问令牌均被 `validate_access_token` 拒绝；过期刷新令牌被拒且不轮换；登出幂等撤销并拒绝访问/刷新；成员角色由 consumer 改 support 后旧访问令牌失效、刷新得到 support；删除成员后刷新触发 `membership_unavailable` 撤销会话并记录 `auth_session_revoked`。
  3. 回归复验：`verify.py --task M1-01`（run `20261221-183100-m1-01-r2`）→ 37/37；`verify.py --fault F17`（run `20261221-183231-f17-r2`）→ 1/1；`verify.py --task M0-02`（run `20261221-183137-m0-02-r3`）→ 20/20；均已保存报告与 doctor 证据。
  4. 测试临时库全部在 `finally` 删除；`cmh_local-postgres-1` 测试夹具结束后 `Exited (0)`，数据卷保留；`cm_dev` 18 个常驻容器保持运行未改动。
- **证据**：`.harness/runs/20261221-183003-m1-02/`、`.harness/runs/20261221-183100-m1-01-r2/`、`.harness/runs/20261221-183231-f17-r2/`、`.harness/runs/20261221-183137-m0-02-r3/`；`backend/migrations/versions/0003_iam_auth_sessions_rbac.py`；`backend/app/iam/`；`tests/integration/test_m1_02_auth_rotation.py`；`tests/unit/test_passwords.py`、`test_tokens.py`、`test_rbac.py`、`test_authorization.py`；`backend/requirements.lock`。
- **遗留与风险 / 未执行项**：
  - 通用本人资源授权以 `OwnedResource` 与单元测试验证；真实订单归属、订单查询/售后归属在 M6-01 等后续任务验收。
  - 登录/切店 HTTP 接口、浏览器 Cookie（HttpOnly/Secure/SameSite）、来源校验/CSRF、登录响应与会话版本控制的 HTTP 层行为属于 M1-03，本轮未实现/未验证真实浏览器。
  - `platform_admin` 跨租户明细限时授权与审计尚未实现，仅权限矩阵保留只读权限位。
  - 迁移 `0003` 尚未应用到 `cm_dev` 的 `commercemind` 业务库；未重置任何数据库。
  - `INF-01` 原有待验证项保留：Langfuse 真实 Trace 写入、Span 业务落库。
  - 用户提供的 DeepSeek API Key 未写入任何文件/日志/状态；`MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0` 保持不变。
- **环境/进程**：未启动/停止任何 `cm_dev` 容器；测试夹具启动并停止 `cmh_local-postgres-1`；临时测试库已删除。
- **下一步**：`M1-03`（登录切店和版本控制）前置 M1-02 与 M0-04 均已通过，按 Demo A 最短路径下一步做 M1-03。复验命令：
  `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M1-02`

## 2026-12-21 18:44 (GMT+8) — M1-03 / 20261221-184407-m1-03

- **任务与轮次**：`M1-03` 登录切店和版本控制 / `20261221-184407-m1-03` / 2026-12-21 18:44:07 +08:00
- **前置复核**：`INF-01`、`M0-01`、`M0-02`、`M0-04`、`M1-01`、`M1-02` 均为 passed；`infra/`、`.env`、`.env.test`、`cm_dev` 容器/卷与数据库未改动；开工时 `HEAD=d25778e` 工作树干净。
- **状态**：`passed`
- **基线**：`d25778e`（`main`）。
- **实际修改**：
  - `backend/app/iam/csrf.py`：`CsrfTokenService` 以派生 HMAC 密钥对当前刷新令牌生成 CSRF 令牌（HMAC-SHA256 十六进制），刷新令牌轮换时 CSRF 自动轮换；密钥至少 32 字节；`verify` 使用常量时间比较。
  - `backend/app/iam/auth_service.py`：新增 `switch_tenant(session_id, user_id, tenant_id, current_session_version)`——事务行锁读取会话，核对活跃状态/用户/当前版本，验证目标店铺活跃成员，原子更新 `tenant_id`、`session_version + 1`，撤销该会话全部旧刷新令牌并签发新刷新令牌与新访问令牌；旧版本请求/旧令牌失败，不能覆盖新店。
  - `backend/app/core/config.py`：新增 `auth_allowed_origins`（默认 `http://127.0.0.1:8080,http://localhost:8080`）、`auth_cookie_secure=True`、`auth_cookie_samesite=lax` 与 `allowed_origins()` 解析。
  - `backend/app/api/errors.py`：统一错误信封 `{"error": {code, message, request_id, retryable}}`、`X-Request-ID`、401 `WWW-Authenticate: Bearer`、`Cache-Control: no-store`；请求校验错误映射 422 `VALIDATION_ERROR`。
  - `backend/app/api/auth.py`：新增 `/api/v1/auth/login`、`/refresh`、`/switch`、`/logout`、`GET /session`。
    - 登录：bcrypt 校验；多店账户未指定店铺返回 `requires_store_selection` 与店铺列表；单店自动选择；指定 `tenant_id` 校验活跃成员后创建会话并签发 JWT；刷新 Cookie `cm_refresh` 为 HttpOnly、Secure、SameSite=lax、Path=/api/v1/auth；CSRF Cookie `cm_csrf` 为 Secure、SameSite=lax、Path=/、非 HttpOnly；响应返回 access_token、csrf_token、session_version、active_tenant、stores。
    - 刷新/切店/登出：校验 Origin/Referer 白名单与 CSRF（Cookie+请求头+对刷新令牌的 HMAC）；刷新/切店成功轮换刷新令牌与 CSRF；登出撤销会话并清理 Cookie；撤销/过期/重放返回 401 并清理失效 Cookie。
    - 会话查询：Bearer 访问令牌经 `validate_access_token` 校验签名、会话状态、版本、用户/租户与成员角色，返回角色权限与当前店铺。
  - `backend/app/main.py`：`create_app(settings=None)` 可注入 Settings；lifespan 构造 JWT/CSRF/AuthService，配置缺失时认证端点返回 503 `AUTH_NOT_CONFIGURED` 而 `/health/live` 等仍可用；请求 ID 中间件（透传合法 `X-Request-ID` 或生成新值）与认证路径 `Cache-Control: no-store`；挂载 auth 路由与错误处理器；既有 M0-01/M0-02 测试无需 JWT 密钥仍通过。
  - `frontend/apps/consumer/src/services/authApi.ts`：认证 API 封装（login/refresh/switchTenant/logout/getSession，Bearer 与 X-CSRF-Token 请求头）。
  - `frontend/apps/consumer/src/stores/auth.ts`：Pinia 认证 store（anonymous/selecting_store/authenticated），保存 user/stores/activeTenant/sessionVersion/accessToken/csrfToken；`login/refresh/switchTenant/logout/handleAuthError` 与 `beginRequest/commitIfCurrent`；切店/登出/刷新/撤权时递增 `epoch`，旧 epoch 响应与错误一律丢弃（`staleResponsesIgnored` 计数），撤权/登出/会话失效清空私有状态；切店前保存旧令牌快照，不把密码存入 store。
  - `frontend/apps/consumer/src/stores/error.ts`：抽出 `toUiError`；`AuthPanel.vue` 提供登录表单、选店列表、当前店铺/会话版本、切店按钮与退出登录；`HomeView.vue` 集成面板；`styles.css` 补充样式。
  - `scripts/verify.py`：新增 `fullstack` 验收 runner（pytest + 前端 Vitest JUnit + 类型检查 + 生产构建合并为一份报告）；新增 M1-03 映射（11 个单元文件 + 4 个集成文件，`backend_min_tests=110`，`frontend_min_tests=18`，总 `min_tests=134`）。
  - `tests/unit/test_csrf.py`、`tests/integration/test_m1_03_auth_http.py`、`frontend/apps/consumer/tests/auth.spec.ts`。
  - `.harness/state.json`、`.harness/progress.md`。
- **环境/迁移影响**：未新增 Python/Node 依赖，无新数据库迁移（head 仍为 `0003_iam_auth_sessions_rbac`）；未修改 `infra/`、`.env` 或数据卷；`cm_dev` 业务库未迁移、未重置。
- **验证**：
  1. `D://conda3//envs//commercemind//python.exe scripts\doctor.py --target core --json` → exit 0；4 项必检 PASS。证据：`.harness/runs/20261221-184407-m1-03/doctor.json`、`doctor.exit`。
  2. `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M1-03 --run-id 20261221-184407-m1-03` → exit 0；**138/138 通过**（后端 pytest 118：99 单元 + 19 集成；前端 20：http-client 12 + consumer 8；类型检查与生产构建通过），耗时约 69.8s。证据：`.harness/runs/20261221-184407-m1-03/report.md`、`report.json`、`junit.xml`、`pytest-output.txt`、`junit-http-client.xml`、`junit-consumer.xml`、`vitest-*.txt`、`typecheck-http-client.txt`、`build-consumer.txt`、`commands.log`。
     - HTTP 集成（隔离 `cmh_local` 临时库 + FastAPI TestClient HTTPS 基址）：多店账户登录返回选店列表且不签发令牌；密码错误 401 统一错误信封含 request_id/X-Request-ID/Cache-Control；未知店铺 403；指定店铺登录返回 JWT 并设置 HttpOnly+Secure+SameSite=lax 刷新 Cookie 与 CSRF Cookie；`/session` 返回店铺/角色/权限；单店账户自动选择；刷新轮换刷新令牌/CSRF 并签发新访问令牌；旧刷新令牌重放返回 401 `REFRESH_TOKEN_REPLAY`，随后新访问令牌被 401 `ACCESS_TOKEN_REVOKED` 拒绝；缺失/错误 CSRF 或非白名单/缺失 Origin 均 403；登出需 CSRF，成功清理 Cookie 并使旧访问令牌与刷新令牌失效；切店从店铺 A(consumer, v1) 到店铺 B(operator, v2) 递增会话版本并更换令牌，旧访问令牌查询/切店均 401 且不能覆盖新店 B，旧刷新 Cookie 被拒且会话保持 B；成员被移除后旧访问令牌 401、刷新返回 403 `MEMBERSHIP_UNAVAILABLE` 并清 Cookie；缺少签名密钥时登录 503 `AUTH_NOT_CONFIGURED` 且 `/health/live` 仍 200。
     - 前端 Vitest：多店登录选择流程、切店启动即失效旧 epoch 并丢弃旧店铺迟到响应、登出清空私有状态并丢弃迟到响应、撤权错误清理会话且旧 epoch 错误不能清理新店、刷新令牌在 epoch 内更新；验证 store 状态不包含明文密码。
  3. 回归复验：`verify.py --task M1-02`（run `20261221-184531-m1-02-r2`）→ 104/104；`verify.py --task M0-04`（run `20261221-184618-m0-04-r2`）→ 20/20；M0-01/M0-02/M1-01/M1-02 的单元与集成测试均在 M1-03 的 118 项后端测试内重新执行并通过。
  4. 测试临时库全部 `finally` 删除；`cmh_local-postgres-1` 已停止、卷保留；`cm_dev` 18 个常驻容器保持运行未改动。
- **证据**：`.harness/runs/20261221-184407-m1-03/`、`.harness/runs/20261221-184531-m1-02-r2/`、`.harness/runs/20261221-184618-m0-04-r2/`；`backend/app/api/auth.py`、`backend/app/api/errors.py`、`backend/app/iam/csrf.py`、`backend/app/iam/auth_service.py`、`frontend/apps/consumer/src/stores/auth.ts`、`frontend/apps/consumer/src/components/AuthPanel.vue`、`tests/integration/test_m1_03_auth_http.py`、`frontend/apps/consumer/tests/auth.spec.ts`。
- **遗留与风险 / 未执行项**：
  - 未运行真实浏览器/端到端点击与真实 HTTPS 域名 Cookie；Cookie 属性、Origin/CSRF 与登录切店流程通过 FastAPI TestClient（HTTPS 基址）和前端 Vitest/jsdom 验证，真实浏览器流程由 M4-04 等后续任务验收。
  - 未实现 SSE 聊天、业务资源（订单/购物车/会话）接口及真实订单归属（M4-04/M6-01）；前端“旧响应不可见”以认证 store 的 epoch 守卫与单测验证，后续私有业务 store 必须复用 `beginRequest/commitIfCurrent`。
  - `platform_admin` 跨租户明细限时授权与审计、登录速率限制/账号锁定、密码重置/修改尚未实现。
  - 迁移 `0003` 尚未应用到 `cm_dev` 的 `commercemind` 业务库；未重置任何数据库。
  - `INF-01` 原有待验证项保留：Langfuse 真实 Trace 写入、Span 业务落库。
  - 用户提供的 DeepSeek API Key 未写入任何文件/日志/状态；`MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0` 保持不变。
- **环境/进程**：未启动/停止任何 `cm_dev` 容器；测试夹具启动并停止 `cmh_local-postgres-1`；临时测试库已删除。
- **下一步**：`M1-04`（独立 Saver 迁移和连接池）前置 M1-02 已通过，按 Demo A 最短路径下一步做 M1-04。复验命令：
  `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M1-03`


## 2026-12-21 19:06 (GMT+8) — M1-04 / 20261221-190106-m1-04

- **任务与轮次**：`M1-04` 独立 Saver 迁移和连接池 / `20261221-190106-m1-04` / 2026-12-21 19:01:06 +08:00
- **前置复核**：`INF-01`、`M0-01`、`M0-02`、`M0-04`、`M1-01`、`M1-02`、`M1-03` 均为 passed；开工时 `HEAD=b49c9bf` 工作树干净；`infra/`、`.env`、`.env.test`、`cm_dev` 容器/卷与数据库未重置。
- **状态**：`passed`
- **基线**：`b49c9bf`（`main`）。
- **实际修改**：
  - `backend/app/core/config.py`：新增独立检查点配置 `CHECKPOINT_DB_HOST/PORT/DB/DB_USER/APP_PASSWORD/MIGRATOR_USER/MIGRATOR_PASSWORD/POOL_MIN_SIZE/POOL_MAX_SIZE/POOL_TIMEOUT_SEC/CONNECT_TIMEOUT_SEC`；兼容别名 `CHECKPOINT_DB_NAME`、`CHECKPOINT_DB_PASSWORD`、`CHECKPOINT_APP_USER`；主/别名双写冲突或应用角色与迁移角色相同时拒绝启动，错误消息不包含任何密钥值；`SecretStr` 掩码；提供 `checkpoint_app_conninfo()` / `checkpoint_migrator_conninfo()`；池范围强制 `1 <= min <= max <= 4`。
  - `backend/app/agent/checkpoint.py`：
    - `create_checkpoint_pool`：psycopg 3 异步池，`autocommit=True`、`dict_row`、`prepare_threshold=0`，连接超时与池等待有界，默认/上限 1–4；未打开池不发网络连接。
    - `open_checkpoint_runtime`：打开池、构造 `AsyncPostgresSaver`，启动仅通过公开 Saver API 执行固定探针图读写验证（`verify_checkpoint_read_write`，用后调用 `adelete_thread` 清理），不执行任何 DDL；失败关闭池并抛 `CheckpointStartupError`。
    - `ThreadAuthorizer`：所有读写先解析租户上下文并生成服务端作用域线程键 `cm:<tenant_hex>:<thread_id>`；`cm_thread_owners` 注册表原子占用并校验归属，跨店访问抛 `CrossTenantThreadError`，缺失/非法租户抛 `MissingTenantContextError`，均通过可注入 `SecurityEventSink` 记录脱敏安全事件（`checkpoint_cross_tenant_denied` / `checkpoint_tenant_context_missing`），审计失败不削弱拒绝。
    - `AuthorizedGraph`：图封装层统一注入服务端线程键，拒绝调用方在 `configurable.thread_id` 中覆盖；封装 `ainvoke` / `aget_state` / `aupdate_state` / `aget_state_history`。
    - `build_probe_graph` 为确定性单节点固定探针图。
  - `backend/app/agent/checkpoint_migration.py`：独立迁移模块。仅允许以 `CHECKPOINT_MIGRATOR_USER` 身份运行（先校验 `current_user`），执行 `await AsyncPostgresSaver.setup()`；创建 `cm_thread_owners` 注册表；显式撤销 PUBLIC/应用角色的库/模式 CREATE 权限，授予运行角色 CONNECT/TEMPORARY、public USAGE、Saver 运行表 SELECT/INSERT/UPDATE/DELETE、只读 `checkpoint_migrations`、仅追加 `cm_thread_owners`（禁止 UPDATE/DELETE），并配置迁移角色默认权限；通过 `has_*_privilege` 验证运行角色 DML 生效、DDL 为否、无越权写账本/注册表；重复执行幂等且不破坏已有断点。
  - `scripts/migrate_checkpoint.py`：独立迁移 CLI，支持 `--env-file`（只读取未在进程中设置的 `CHECKPOINT_*`），输出脱敏 JSON 摘要；Windows 下使用 SelectorEventLoop；配置校验错误只打印错误消息文本不含输入值。
  - `backend/pyproject.toml`、`backend/requirements.lock`：新增并锁定 `langgraph==1.3.5`、`langgraph-checkpoint-postgres==3.3.0`、`psycopg[binary,pool]==3.3.10`（`psycopg-pool==3.3.4`）及其锁定传递依赖；`pip check` 通过。
  - `scripts/verify.py`：新增 `M1-04` 任务映射（17 个测试文件、`min_tests=150`）；新增 `F13` 故障映射；`F17` 映射扩展为事务隔离 + Saver 线程隔离两项测试。
  - `tests/unit/test_checkpoint_config.py`（29 项）：检查点默认配置、兼容别名生效与冲突拒绝（含密钥不泄露断言）、池边界与角色分离、DSN 构造/密钥掩码、线程键校验与隔离、`AuthorizedGraph` 作用域注入及拒绝调用方 `thread_id`。
  - `tests/integration/test_m1_04_checkpoint_saver.py`（6 项，隔离 `cmh_local` 临时库）：从零迁移与幂等、运行角色 DML 成功/DDL 与内部表越权写入被拒、表属主为迁移角色；连接池 4 上限/超时/释放恢复及 `autocommit`/`dict_row`；固定图跨三次独立运行时实例/重启读回同一租户线程并保留后续字段；跨店与缺失/非法租户上下文被拒且 `iam.security_events` 落库、租户 A 状态不受影响；F13 注入（撤销运行角色写权限）后断点不前进/无未提交状态/恢复后从上一提交点单写推进；CLI 迁移真实子进程幂等与冲突拒绝且不泄露密钥。
  - `.harness/state.json`、`.harness/progress.md`。
- **环境/迁移影响**：
  - 安装锁定依赖到 `D://conda3//envs//commercemind`；未新增数据库迁移文件，未修改 `infra/` 配置、`.env`、`.env.test` 或数据卷。
  - 按附录 A.7 使用临时回环端口代理（`127.0.0.1:15433`，一次性 `alpine/socat:latest` 容器，结束后已停止并删除）把独立迁移 CLI 应用到 `cm_dev` 的 `cm_checkpoint` 库：2026-12-21 19:04 左右成功，`schema_version=9`，5 张表（`checkpoints`、`checkpoint_blobs`、`checkpoint_writes`、`checkpoint_migrations`、`cm_thread_owners`），属主 `cm_checkpoint_migrator`；容器内 `psql` 验证运行角色 `cm_checkpoint` 可连接且 `CREATE TABLE` 被拒。未输出密钥，未修改 `cm_dev` 业务库/Redis/MinIO/其他中间件；`cm_dev` 18 个常驻容器保持 Up(healthy)。
- **验证**：
  1. `D://conda3//envs//commercemind//python.exe scripts\doctor.py --target core --json` → exit 0；4 项必检 PASS。证据：`.harness/runs/20261221-190106-m1-04/doctor.json`、`doctor.exit`。
  2. `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M1-04 --run-id 20261221-190106-m1-04` → exit 0；**153/153 通过**（后端 pytest：128 单元 + 25 集成；0 跳过）。证据：`.harness/runs/20261221-190106-m1-04/report.md`、`report.json`、`junit.xml`、`pytest-output.txt`、`commands.log`。
  3. `verify.py --fault F13 --run-id 20261221-190227-f13` → exit 0；1/1 通过。证据：`.harness/runs/20261221-190227-f13/`。
  4. `verify.py --fault F17 --run-id 20261221-190239-f17` → exit 0；2/2 通过（`test_m1_01...` 事务 + `test_m1_04...` Saver 线程隔离/安全事件）。证据：`.harness/runs/20261221-190239-f17/`。
  5. 回归：`verify.py --task M1-03 --run-id 20261221-190422-m1-03-r2` → exit 0；138/138 通过（后端 118 + 前端 20，类型检查与构建通过）。证据：`.harness/runs/20261221-190422-m1-03-r2/`。
  6. `cm_dev` 检查点迁移复核（真实环境）：CLI JSON 摘要 + `docker exec psql` 表/属主/权限检查记录于 `.harness/runs/20261221-190106-m1-04/cm-dev-checkpoint-migration.txt`（无密钥）。
  7. 临时测试库均 `finally` 删除；`cmh_local` 已停止、卷保留；临时代理容器已停止并删除；`cm_dev` 容器保持运行，未重置任何数据库。
- **证据**：`.harness/runs/20261221-190106-m1-04/`、`.harness/runs/20261221-190227-f13/`、`.harness/runs/20261221-190239-f17/`、`.harness/runs/20261221-190422-m1-03-r2/`；`backend/app/core/config.py`、`backend/app/agent/checkpoint.py`、`backend/app/agent/checkpoint_migration.py`、`scripts/migrate_checkpoint.py`、`tests/unit/test_checkpoint_config.py`、`tests/integration/test_m1_04_checkpoint_saver.py`、`backend/requirements.lock`。
- **遗留与风险 / 未执行项**：
  - F13 本轮覆盖 Saver 单写持久化层（断点写入失败不推进、恢复后单写推进）；T1/T2 业务事务恢复、草稿激活、既有回执核查由 M1-06/M6-02 验收。
  - 检查点运行时与 `AuthorizedGraph` 尚未接入 FastAPI `main.py` 启动流程或聊天 API；按任务顺序由 M1-06 会话/run 与 M4-07 主图集成，当前通过运行时函数与真实 PostgreSQL 验收。
  - 线程归属依赖应用层 `ThreadAuthorizer`/`AuthorizedGraph` 封装及 `cm_thread_owners` 注册表（未依赖业务库 RLS 推断 Saver 权限）；所有未来图入口必须经 `AuthorizedGraph` 或同一授权器，禁止绕过使用裸 Saver。
  - 迁移 `0002`/`0003` 仍未应用到 `cm_dev` 的 `commercemind` 业务库；本轮只迁移了隔离的 `cm_checkpoint` 库（符合附录 A.7），未重置任何数据库。
  - `INF-01` 原有待验证项保留：Langfuse 真实 Trace 写入、Span 业务落库。
  - 未验证真实浏览器/SSE、真实订单归属、`platform_admin` 限时跨租户授权；用户提供的 DeepSeek API Key 未写入任何文件/日志/状态；`MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0` 保持不变。
- **下一步**：`M1-06`（会话归属、消息、run 与短事务）前置 M1-04 已通过，按 Demo A 最短路径下一步做 M1-06。复验命令：
  `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M1-04`


## 2026-12-21 19:37 (GMT+8) — M1-06 / 20261221-193259-m1-06

- **任务与轮次**：`M1-06` 会话归属、消息、run 与短事务 / `20261221-193259-m1-06` / 2026-12-21 19:32:59 +08:00
- **前置复核**：`INF-01`、`M0-01`、`M0-02`、`M0-04`、`M1-01`、`M1-02`、`M1-03`、`M1-04` 均为 passed；开工时 `HEAD=51d443d` 工作树干净；`infra/`、`.env`、`.env.test`、`cm_dev` 容器/卷与数据库未改动。
- **状态**：`passed`
- **基线**：`51d443d`（`main`）。
- **实际修改**：
  - `backend/migrations/versions/0004_agent_turns.py`：新增 `agent` schema 与 4 张强制 RLS 表：
    - `agent.conversations`：tenant/user 归属、服务端 `thread_id`（格式约束 `cmconv-<32hex>`）、`execution_version`、`active_run_id`、`lease_owner/lease_expires_at`（成对一致性约束）、`last_committed_checkpoint_id/last_committed_run_id`。
    - `agent.runs`：`client_message_id` + `request_digest`、`expected_execution_version`/`execution_version`/`checkpoint_version`、`status`（running/completed/failed/reconciling）、`trace_id`、`last_committed_checkpoint_id`、`committed_checkpoint_id`、`response_message_id`、`completion_snapshot`、`error_code/error_reason`、`recovery_count`；唯一约束 `(conversation_id, client_message_id)`，完成态必须有快照/回复/断点引用，版本单调约束。
    - `agent.messages`：每会话 `seq` 唯一、`(run_id, role)` 唯一（每个 run 至多一条用户输入与一条助手回复）、content 长度约束、payload JSONB。
    - `agent.product_batches`：`batch_id` 主键、会话/run/消息/消息序号、`goal_id`、有序 `items` JSONB、`degraded`，`run_id` 唯一。
    - 4 表均有 `ENABLE/FORCE ROW LEVEL SECURITY` 的租户隔离策略 `tenant_id = iam.current_tenant_id()`；`cm_app` 仅 `SELECT/INSERT/UPDATE`，无 DDL、无 DELETE、无 schema CREATE。
  - `backend/app/services/turns.py`（及 `__init__.py` 导出）：
    - `normalize_turn_request`/`compute_request_digest`：校验 `client_message_id`/文本/引用批次，SHA-256 摘要覆盖文本与 `reference_batch_id`。
    - `parse_final_state`：T2 前校验图最终状态标记（`final_ready`、`run_id`、`execution_version`、回复文本、批次/目标 UUID、items JSON 可序列化、degraded 布尔），非法状态拒绝提交。
    - `TurnService.create_conversation/get_conversation/list_conversations/list_messages/get_run`：所有读写均在短事务内设置租户上下文并校验活跃会员 + 归属；不存在/同租户异用户/跨租户统一 `CONVERSATION_NOT_FOUND`/`RUN_NOT_FOUND`；列表/消息只按 `seq` 返回已提交可见历史。
    - T1 `claim_turn`：短事务设置事务级租户上下文 → 会员校验 → 锁定会话行 → **先查输入去重**（同 `client_message_id` 同摘要返回已有 run/快照；不同摘要 409 `CLIENT_MESSAGE_CONFLICT`）→ 单活检查（`active_run_id` 非空返回 409 `CONVERSATION_BUSY`）→ 递增执行版本、写 run（记录预期版本、执行版本、checkpoint_version、上一已提交断点）与用户消息（seq）→ 写租约（TTL 默认 45s）→ 提交释放连接。
    - `advance_graph`：先在短事务中复核会员/归属/租约/执行版本，随后在**无业务数据库连接**状态下经 `AuthorizedGraph` 执行固定图并 `aget_state` 等待断点落盘确认；图异常包装 `TURN_EXECUTION_FAILED`，不写任何可见结果；图最终状态非法/缺断点 id 抛 `CHECKPOINT_STATE_INVALID`。
    - T2 `complete_turn`：短事务内重新校验会员/归属/会话执行版本/租约/run 版本/摘要，写入唯一助手消息与可选唯一批次（唯一约束兜底），条件更新 run 为 completed（保存 `completion_snapshot` 与 `committed_checkpoint_id`），释放 active_run/租约并推进 `last_committed_checkpoint_id`；任一条件失配/版本不匹配回滚并抛 409 `TURN_VERSION_CONFLICT`。
    - `execute_turn`：T1→图→T2 组合；重复输入直接返回既有运行状态/完成快照（202 语义由调用方映射）。
    - `recover_turn`：租约必须已过期；外部回调/布尔确认旧执行者已停止（**不持有数据库事务**）；以新执行版本重新领取（更新会话与 run 的 execution_version、recovery_count，保留 `checkpoint_version`）；读取租户作用域断点，仅当存在匹配本 run/原 checkpoint_version 的最终状态时才补一次 T2；否则将 run 标记 `reconciling` 并保持会话 active_run 阻断同线程新执行；恢复后已完成态重复恢复返回既有快照；旧执行者用旧版本调用 T2 被围栏拒绝。
    - 另实现 `renew_lease`（条件续租，需匹配 owner/版本/未过期）与稳定错误码/HTTP 状态映射（供后续 API 层使用）。
  - `scripts/verify.py`：新增 `M1-06` 映射（19 个测试文件，`min_tests=205`）；新增 `F08` 映射；`F13` 扩展为 M1-04 Saver 单写 + M1-06 T1/T2 回合两项测试。
  - `tests/unit/test_turns.py`（49 项）：请求校验与摘要稳定性/覆盖范围、客户端消息号独立于摘要、最终状态解析接受/拒绝分支（标记缺失/版本错/回复非法/批次项非 JSON/NaN/无批次 id 带 items/degraded 非布尔等）、稳定错误码。
  - `tests/integration/test_m1_06_turns.py`（9 项，隔离 `cmh_local` 临时业务库 Alembic head + 临时检查点库）：
    1. 会话归属、服务端 thread_id、同租户异用户/跨租户不可见、无会员拒绝、直接查询验证 RLS 隐藏。
    2. T1/T2 正常回合：用户/助手消息 seq、批次/goal 快照落库、run 版本/断点引用/完成快照、会话释放、第二回合版本递增、断点状态可读、消息分页。
    3. 单活、运行中重复输入去重、同号改内容/改引用批次冲突 409、忙时新消息 409、完成后重放不重跑、完成态同号改写仍冲突。
    4. 并发同号请求仅产生一个 run/一份回复/一个批次，另一方得到运行中重复结果。
    5. 业务连接池仅 1 个连接时，两个会话的固定图同时模拟等待：`engine.pool.checkedout()==0` 且期间查询/另一回合仍可执行，释放后都完成。
    6. 固定图 T1 后最终断点已落盘、T2 前崩溃：租约未过期拒绝恢复、未确认旧执行者退出拒绝、租约过期且确认后恢复者以新执行版本补一次 T2；重复恢复幂等；旧执行者迟到 T2 被版本围栏拒绝；提交后同号重放返回快照不重跑、批次唯一；外部确认回调执行时业务连接池 checkedout=0。
    7. T1 后无最终断点崩溃：恢复标记 RECONCILING、保留阻断、原线程新消息 409、重复恢复拒绝、只读历史仍可查。
    8. F13：T1 后撤销检查点表写权限，图保存失败抛 `TURN_EXECUTION_FAILED`（根因 sqlstate 42501），无助手消息/批次、旧基线不变、新消息被忙拒；恢复授权并确认旧执行者后仍无有效最终断点，标记 RECONCILING 且不泄露未提交输出。
    9. F08：单连接池占用唯一连接注入耗尽，读/写在 `pool_timeout=0.25s` 内有界超时（无无限排队、无半写入），释放后查询恢复且新回合完成。
  - `.harness/state.json`、`.harness/progress.md`。
- **环境/迁移影响**：未新增 Python/Node 依赖；未修改 `infra/`、`.env`、`.env.test`、`cm_dev` 容器/卷；迁移 `0004` 仅在隔离测试临时库执行；`cm_dev` 业务库仍未迁移 `0002`–`0004`（与既有边界一致），`cm_checkpoint` 保持 M1-04 迁移后的 schema；未输出任何密钥。
- **验证**：
  1. `D://conda3//envs//commercemind//python.exe scripts\doctor.py --target core --json` → exit 0；4 项必检 PASS。证据：`.harness/runs/20261221-193259-m1-06/doctor.json`、`doctor.exit`。
  2. `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M1-06 --run-id 20261221-193259-m1-06` → exit 0；**211/211 通过**（177 单元 + 34 集成；0 跳过；约 98.9s）。证据：`.harness/runs/20261221-193259-m1-06/report.md`、`report.json`、`junit.xml`、`pytest-output.txt`、`commands.log`。
  3. `verify.py --fault F08 --run-id 20261221-193453-f08` → exit 0；1/1 通过。证据：`.harness/runs/20261221-193453-f08/`。
  4. `verify.py --fault F13 --run-id 20261221-193509-f13-r2` → exit 0；2/2 通过（M1-04 Saver 单写 + M1-06 T1/T2 回合）。证据：`.harness/runs/20261221-193509-f13-r2/`。
  5. 回归 `verify.py --fault F17 --run-id 20261221-193524-f17-r2` → exit 0；2/2 通过（事务/Saver 线程隔离未被新表与 RLS 破坏）。证据：`.harness/runs/20261221-193524-f17-r2/`。
  6. 临时业务库/检查点库均 `finally` 删除；`cmh_local` 已停止、卷保留；`cm_dev` 18 个常驻容器保持运行未改动。
- **证据**：`.harness/runs/20261221-193259-m1-06/`、`.harness/runs/20261221-193453-f08/`、`.harness/runs/20261221-193509-f13-r2/`、`.harness/runs/20261221-193524-f17-r2/`；`backend/migrations/versions/0004_agent_turns.py`、`backend/app/services/turns.py`、`tests/unit/test_turns.py`、`tests/integration/test_m1_06_turns.py`。
- **遗留与风险 / 未执行项**：
  - 本轮未实现 HTTP 路由/SSE 流式协议与前端聊天 UI；`TurnResult`/错误码供后续 API 层映射，SSE 与浏览器验收由 M4-04 完成。
  - 固定图是测试夹具中的确定性规则图；真实单图规则导购与字段补丁由 M4-07 接入同一 `TurnService`/`AuthorizedGraph`。
  - `renew_lease` 已实现但未单独用例覆盖；长任务续租与并发竞争在 M4-01/后续网关任务补验。撤权发生在图执行中的 T2 行为会因会员校验失败回滚，未单独用例；实时停流/撤权由 M4-04/M5-03 验收。
  - F08 低优先请求限流与暂停非关键后台任务、多租户公平性在 M5-03 验收；F13 草稿未激活、既有回执可查与完整售后分支在 M6-02 补验。
  - 无最终断点的恢复一律保守标记 RECONCILING 并阻断线程，不自动重跑图；人工/运维对账入口尚未实现（后续任务）。
  - `cm_dev` 业务库未应用迁移 `0002`–`0004`；`INF-01` 原有待验证项保留（Langfuse 真实 Trace 写入、Span 业务落库）；用户 DeepSeek API Key 未落盘，`MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0` 保持不变。
- **下一步**：`M2-01`（商品库存、合成种子、有界 SQL）前置 M1-02 已通过，按 Demo A 最短路径下一步做 M2-01。复验命令：
  `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M1-06`


## 2026-12-21 19:47 (GMT+8) — M2-01 / 20261221-194500-m2-01

- **任务与轮次**：`M2-01` 商品库存、合成种子、有界 SQL / `20261221-194500-m2-01` / 2026-12-21 19:45:00 +08:00
- **前置复核**：`INF-01`、`M0-01`、`M0-02`、`M0-04`、`M1-01`、`M1-02`、`M1-03`、`M1-04`、`M1-06` 均为 passed；开工时 `HEAD=86c8b46` 工作树干净；`infra/`、`.env`、`.env.test`、`cm_dev` 容器/卷与数据库未改动。
- **状态**：`passed`
- **基线**：`86c8b46`（`main`）。
- **实际修改**：
  - `backend/migrations/versions/0005_catalog_products_inventory.py`：新增独立 `catalog` schema（不改动 `commerce` schema，保持 M0-02 的 Alembic 版本表断言）：
    - `catalog.products`：`(tenant_id, sku_id)` 复合主键、`title`、`category`、`price_minor integer > 0`、`currency text`（大写三字母）、`memory_gb`、`attributes jsonb` 对象约束、`status`（active/inactive）、`version >= 1`、时间戳；SKU/标题/品类/币种/属性格式与范围约束；按租户的浏览与内存筛选索引。
    - `catalog.inventory`：`(tenant_id, sku_id)` 主键、`stock_qty integer >= 0`、外键关联商品、更新时间。
    - 两表 `ENABLE/FORCE ROW LEVEL SECURITY` + `tenant_id = iam.current_tenant_id()` 策略；`cm_app` 仅 `SELECT/INSERT/UPDATE`，无 DDL、无 DELETE。
  - `backend/app/commerce/money.py`：`normalize_currency`（严格三字母大写）、`yuan_to_minor`（支持整数元、最多两位小数的字符串/精确 Decimal，拒绝 float/bool/负值/超过 2 位小数/非有限值/超上限，返回整数分）、`minor_to_yuan_text`；上限与数据库 `integer` 范围一致（2,000,000,000 分）。
  - `backend/app/commerce/catalog.py`（及 `commerce/__init__.py` 导出）：
    - `build_product_input`/`coerce_product_input`/`ProductInput`：字段校验与规范化（SKU/品类/标题/价格/币种/内存/属性 JSON 可序列化且非 NaN/库存/状态/未知字段拒绝）。
    - `CatalogService.import_products`：事务内设置租户上下文并校验当前活跃会员，要求 `operator`/`tenant_admin` 角色（消费者/支持角色抛 `PRODUCT_IMPORT_FORBIDDEN`）；批量最多 500 行、批内重复 SKU 拒绝；按租户 SKU 加锁比较，相同记录计入 `unchanged` 且不改版本/不写更新；新增/内容或库存变化才写库并在变化时 `version + 1`；空批量返回零计数；同 SKU 在不同租户互不影响。
    - `get_product`：租户/会员/显式 `tenant_id`+SKU 查询，返回商品与实时库存；异店/不存在统一 `PRODUCT_NOT_FOUND`。
    - `require_purchasable_product`：校验 `quantity` 为正整数（≤1,000,000）；停用抛 `PRODUCT_UNAVAILABLE`，库存不足/零库存抛 `INSUFFICIENT_STOCK`，异店/不存在抛 `PRODUCT_NOT_FOUND`；只读校验，不扣减库存。
    - `search_products`：有界查询——参数化 SQL、显式租户+active 前置、品类/最高价/最低内存硬过滤、默认仅库存>0、`ORDER BY price_minor, sku_id` 稳定排序、`LIMIT` 1–50 强校验、事务内 `SET LOCAL statement_timeout = '1000ms'`；合法空集返回 `[]`；非法过滤/limit/注入式品类均 `PRODUCT_INPUT_INVALID`。
  - `backend/app/commerce/seed.py`：确定性 smoke 数据集定义与 `seed_smoke`：身份样例（甲乙两店，5 个用户：买家/第二买家/运营，5 条成员关系，本地合成口令仅用于种子且不打印）、设计第 9 节商品（甲店 P01 5499 元/16GB/库存 5、P02 5799/32GB/3、P03 6299/32GB/2；乙店 P01 3999/32GB/4，均按元字符串精确转分）；天然键查重 + `CatalogService.import_products` 幂等导入；要求 admin 超级用户连接。
  - `scripts/seed.py`：`--dataset smoke`、可选 `--env-file`（只补未设置变量），从 `PG_ADMIN_*`/`PG_*`/`POSTGRES_DB` 构造连接，默认合成口令或 `CM_SEED_PASSWORD`，Windows 使用 SelectorEventLoop，输出脱敏 JSON 摘要；不支持的 dataset 返回 2；错误不回显密码/DSN。
  - `scripts/verify.py`：新增 `M2-01` 映射（21 个测试文件，`min_tests=280`）。
  - `tests/unit/test_catalog.py`（73 项）：元转分精确值/边界/拒绝 float/bool/科学计数/超精度/非有限值/超限/非法币种、币种与回写格式、商品输入全部非法分支、未知字段强制映射、smoke 数据集价格/规格/单位断言、稳定错误码。
  - `tests/integration/test_m2_01_catalog.py`（5 项，隔离 `cmh_local` 临时业务库 Alembic head）：
    1. 导入幂等（首次 2 新增、重复 2 unchanged 且版本保持 1）、同 SKU 异店独立成行、消费者导入被拒、重复 SKU/非法行原子拒绝、价格/库存变化仅更新 1 行并版本 +1、再次重复仍零增量。
    2. 设计第 9 节价格落库为 `integer` 分（549900/579900/629900、CNY、版本 1）及库存行 5/3/2。
    3. 有界查询：默认排除缺货/停用/异店、硬条件（价格/内存/品类）组合、合法空集、LIMIT 20/5/50 上限与非法 limit/过滤值拒绝、25 条额外数据下仍稳定排序和限条、异店 B 查询只见本店且直接 RLS 查询返回 0 行。
    4. 无库存/库存不足/停用/异店商品拒绝（`INSUFFICIENT_STOCK`、`PRODUCT_UNAVAILABLE`、`PRODUCT_NOT_FOUND`），同店异用户可读，异店各自同 SKU 互不串数据，非法数量/SKU 拒绝。
    5. `scripts/seed.py --dataset smoke` 子进程首次导入 2 店/5 用户/5 成员/4 商品；价格单位/库存/版本与 bcrypt 哈希验证；输出不含 admin/合成口令或哈希；第二次运行全部 0 新增/4 unchanged，行数/版本/密码哈希不变；不支持 dataset 返回非零。
  - `.harness/state.json`、`.harness/progress.md`。
- **环境/迁移影响**：未新增 Python/Node 依赖；`infra/`、`.env`、`.env.test`、`cm_dev` 容器/卷与数据库未改动；迁移 `0002`–`0005` 仅在隔离测试临时库执行，`cm_dev` 业务库未迁移、未运行 seed；未输出或落盘任何真实密钥（smoke 数据集仅含合成本地样例口令）。
- **验证**：
  1. `D://conda3//envs//commercemind//python.exe scripts\doctor.py --target core --json` → exit 0；4 项必检 PASS。证据：`.harness/runs/20261221-194500-m2-01/doctor.json`、`doctor.exit`。
  2. `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M2-01 --run-id 20261221-194500-m2-01` → exit 0；**289/289 通过**（250 单元 + 39 集成；0 跳过；约 106s）。证据：`.harness/runs/20261221-194500-m2-01/report.md`、`report.json`、`junit.xml`、`pytest-output.txt`、`commands.log`。
  3. 临时业务库均 `finally` 删除；`cmh_local` 已停止、卷保留；`cm_dev` 18 个常驻容器保持运行未改动。
- **证据**：`.harness/runs/20261221-194500-m2-01/`；`backend/app/commerce/`、`backend/migrations/versions/0005_catalog_products_inventory.py`、`scripts/seed.py`、`tests/unit/test_catalog.py`、`tests/integration/test_m2_01_catalog.py`。
- **遗留与风险 / 未执行项**：
  - 未实现 HTTP/商家端商品与库存接口（M5-01）、商家端 UI；未接入 ES/Milvus/Neo4j 检索、RRF 与缓存版本（M3/M2-04）。
  - 未实现 Outbox/库存变更事件（M2-02/M2-03）；`require_purchasable_product` 仅为可售校验，不扣减/预留库存；并发库存竞争、购物车与订单由 M6-01/M6-02 验收。
  - `scripts/seed.py` 需要已迁移数据库与超级用户管理员连接；其 smoke 身份仅用于本地合成演示，默认合成口令在源码中仅作本地样例、不会打印，不得作为真实环境凭证；seed 本次仅加入身份与商品，不含订单（M6 起）。
  - `commerce` schema 仍仅含 Alembic 版本表；`catalog` 为独立业务 schema；`cm_dev` 业务库仍未应用迁移 `0002`–`0005`。
  - `INF-01` 原有待验证项保留（Langfuse 真实 Trace 写入、Span 业务落库）；用户 DeepSeek API Key 未落盘，`MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0` 保持不变。
- **下一步**：`M4-07`（单图规则导购与字段补丁）前置 M1-06、M2-01 已满足，按 Demo A 最短路径下一步做 M4-07。复验命令：
  `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M2-01`


## 2026-12-21 20:04 (GMT+8) — M4-07 / 20261221-200049-m4-07

- **任务与轮次**：`M4-07` 单图规则导购与字段补丁 / `20261221-200049-m4-07` / 2026-12-21 20:00:49 +08:00
- **前置复核**：`INF-01`、`M0-01`、`M0-02`、`M0-04`、`M1-01`、`M1-02`、`M1-03`、`M1-04`、`M1-06`、`M2-01` 均为 passed；开工时 `HEAD=f748121` 工作树干净；`infra/`、`.env`、`.env.test`、`cm_dev` 容器/卷与数据库未改动。
- **状态**：`passed`
- **基线**：`f748121`（`main`）。
- **实际修改**：
  - `backend/app/agent/state.py`：新增 `ShoppingContext` 与 Pydantic `ShoppingPatch` 模型（`set` 单值替换、`add`/`remove` 集合修改、`clear` 清除、`unlimited` 明确不限；`usage` 限定标签集合；预算封顶/不限互斥；拒绝冲突操作、未知字段与非法值）。`apply_shopping_patch` 强制比对 `expected_goal_id`/`expected_version`（陈旧目标抛 `StaleGoalPatchError`），未提及字段保持原值；明确切换品类时创建新 `goal_id`、version=1，清空旧硬条件/用途/偏好/待答字段，仅带入同一补丁显式字段；有效变化才递增 version；自动计算 `pending_fields`（缺品类或缺预算及预算不限）。提供序列化/反序列化。
  - `backend/app/agent/rules.py`：确定性规则解析（无模型调用）：`interpret_message` 区分 `shopping`/`reference`/`policy`/`clarify`；识别预算（以内/元/改为/不超过/预算不限）、内存（至少 N GB）、硬盘（GB/TB 换算且不写入价格/内存；测试含 512GB 磁盘不污染预算）、用途（Python→programming 等）、品类（电脑/笔记本/鼠标等；首条编程需求默认 laptop；多品类冲突拒绝）；中文/数字序数（第一款/第二款/第2款…）。
  - `backend/app/agent/graph.py`：`build_guide_graph` 单图 `START -> interpret -> (search|reference|finalize) -> finalize -> END`；通过 `RunnableConfig` 取得 TurnService 传入的服务端租户/用户/会话上下文（不进入持久化状态），经 `CatalogService` 与 `ProductBatchService` 开关独立短查询事务；搜索按品类/预算/内存/库存硬过滤取前 5，回复包含服务端渲染价格/规格；缺品类/预算返回问题并保存待答字段；硬盘无目录数据时明确无法确认且不展示可能不符商品；批次引用按已提交批次原始顺序解析，校验归属/会话/越界，下架/无库存明确提示，跨店/错会话批次统一不可用且不泄露商品；结果写 `shopping_context`、`planned_batch_id`、`batch_items`、`goal_id`、`reply_text` 与 `final_ready`，供既有 T1/T2 提交。
  - `backend/app/commerce/batches.py`（及 `commerce/__init__.py` 导出）：`ProductBatchService.get_referenced_batch` 仅查询已提交 `agent.product_batches`，按租户/用户/会话归属校验；未提交计划批次、异店/异会话/缺失均抛 `BatchReferenceNotFoundError`。
  - `backend/app/services/turns.py`：`advance_graph` 调用 `AuthorizedGraph.ainvoke` 时传入服务端 `cm_tenant_id`/`cm_user_id`/`cm_conversation_id`/`cm_request_id` 运行时配置（不改状态内容、仍不持有业务连接）。
  - `backend/app/agent/__init__.py`：导出规则图、补丁模型/应用与解析函数。
  - `scripts/verify.py`：新增 `M4-07` 映射（23 个测试文件，`min_tests=305`）。
  - `tests/unit/test_guide_rules.py`（21 项）：A01/A02/A03 解析与补丁应用、裸 GB 与硬盘区分、TB 换算、A16 换品类清旧字段与旧补丁拒绝、显式携带字段、set/add/remove/clear/unlimited 语义、无变化不增版本、全部冲突/非法字段/边界拒绝、待答字段、策略/序数/澄清意图、序列化回环。
  - `tests/integration/test_m4_07_guide_graph.py`（5 项，隔离 `cmh_local` 临时业务库+检查点库+真实 Saver+真实 `TurnService`）：
    1. A01/A02/A03：`6000 以内，写 Python` 得 P01/P02；补内存 32GB 仅 P02；预算改 5000 保留用途与内存且合法零结果；512GB 硬盘不改预算/内存并明确无法确认（无批次）；预算不限清除上限且其它字段保留。
    2. A04：原批次 [P01,P02] 后改价使实时排序变为 [P02,P01]，引用原批次“第二款”仍解析 P02（当前价 5000.00）；P02 零库存后明确提示无法展示、不回退 P01；缺批次号询问澄清；乙店引用甲店批次被拒且回复不含甲店 SKU/价格；直接服务调用对异店/错会话批次均 not found。
    3. A16：电脑 6000 元/32GB 后“买鼠标”新建 goal 清空内存/用途/预算并保存待答预算/question；旧电脑补丁（旧 goal_id/version）被 `StaleGoalPatchError` 拒绝且新目标不受污染；“预算 200”得新目标 20000 分、无内存、零结果；退货政策查询不改动 goal/version/条件。
    4. A05：模拟进程重启（旧运行时关闭→租约过期→新运行时/新图实例恢复最终断点）只补一次 T2、用户输入+一条助手回复、批次 [P01,P02]；随后正常追问“内存至少 32GB”无需 resume 端点，条件保留并仅返回 P02。
    5. A18：最终断点落盘后强制退出，未提交 planned batch 不能经批次服务引用；两个并发状态查询均只读 running/无快照；两个并发恢复仅一个提交成功、另一被版本围栏或返回已完成快照；最终仅一份助手回复与唯一批次、恢复执行版本 2 且 recovery_count=1；提交后批次可引用；同号同摘要重放返回既有快照不再推理/不新增消息或批次，同号改内容 409。
  - `.harness/state.json`、`.harness/progress.md`。
- **环境/迁移影响**：未新增 Python/Node 依赖、无新迁移；`infra/`、`.env`、`.env.test`、`cm_dev` 容器/卷与数据库未改动；`cm_dev` 业务库仍未应用迁移 `0002`–`0005`；未输出/落盘任何真实密钥（测试仅使用本地合成数据与本地测试口令）。
- **验证**：
  1. `D://conda3//envs//commercemind//python.exe scripts\doctor.py --target core --json` → exit 0；4 项必检 PASS。证据：`.harness/runs/20261221-200049-m4-07/doctor.json`、`doctor.exit`。
  2. `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M4-07 --run-id 20261221-200049-m4-07` → exit 0；**315/315 通过**（271 单元 + 44 集成；0 跳过；约 133s）。证据：`.harness/runs/20261221-200049-m4-07/report.md`、`report.json`、`junit.xml`、`pytest-output.txt`、`commands.log`。
  3. 临时业务库/检查点库均 `finally` 删除；`cmh_local` 已停止、卷保留；`cm_dev` 18 个常驻容器保持运行未改动。
- **证据**：`.harness/runs/20261221-200049-m4-07/`；`backend/app/agent/state.py`、`rules.py`、`graph.py`、`backend/app/commerce/batches.py`、`backend/app/services/turns.py`、`tests/unit/test_guide_rules.py`、`tests/integration/test_m4_07_guide_graph.py`。
- **遗留与风险 / 未执行项**：
  - 本轮未实现 HTTP/SSE 接口与前端聊天/卡片；消费者 SSE、半包/断线重发、双标签页渲染由 M4-04 验收。
  - 未接入真实 LLM/Embedding、ES/Milvus/Neo4j 检索、知识库政策问答、模型网关/费用账本（M4-01/M3/M5）；政策查询当前仅为保留导购条件的可信提示模板。
  - 目录无硬盘规格字段，`storage_min_gb` 条件会明确不确认且不返回可能不符商品；真实规格检索/后续过滤由后续商品扩展与检索任务补验。
  - 规则解析覆盖本任务验收句式（预算/内存/硬盘/用途/品类/序数/政策/澄清），更开放自然语言与歧义澄清在模型工具循环任务（M4-01/M4-02）扩展；`shopping_context` 的“回到之前电脑”历史重建尚未实现（后续需按授权历史重建并用该补丁模型校验）。
  - `cm_dev` 业务库仍未应用迁移 `0002`–`0005`；`INF-01` 原有待验证项保留（Langfuse 真实 Trace 写入、Span 业务落库）；用户 DeepSeek API Key 未落盘，`MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0` 保持不变。
- **下一步**：`M4-04`（消费者 SSE、卡片、历史快照）前置 M4-07、M1-03 已满足，按 Demo A 最短路径下一步做 M4-04。复验命令：
  `D://conda3//envs//commercemind//python.exe scripts\verify.py --task M4-07`


## 2026-12-21 21:00 (GMT+8) — M4-04 / 20261221-205530-m4-04

- **任务与轮次**：`M4-04` 消费者 SSE、卡片、历史快照 / `20261221-205530-m4-04` / 2026-12-21 20:55:30 +08:00
- **前置复核**：`INF-01`、`M0-01`、`M0-02`、`M0-04`、`M1-01`、`M1-02`、`M1-03`、`M1-04`、`M1-06`、`M2-01`、`M4-07` 均为 passed；开工时 `HEAD=9fb6d97` 工作树干净；未改动 `infra/`、`.env`、`.env.test`、数据卷或 `cm_dev` 数据库/容器。
- **状态**：`passed`（Demo A 最短路径至 M4-04 完成）
- **基线**：`9fb6d97`（`main`）。
- **实际修改**：
  - **后端 API / 运行时**：
    - `backend/app/api/chat.py`：新增 `/api/v1/conversations`（201，返回 conversation_id/created_at，不暴露 thread_id）、`GET /api/v1/conversations/{id}/messages`（按 seq 分页，返回已提交助手快照，`historical=true`，仅本人/本店可见）、`POST /api/v1/chat/stream`、`GET /api/v1/runs/{id}`；请求体 `extra=forbid` 禁止 thread_id/tenant_id 等客户端字段；统一 Bearer 鉴权、404 隐藏越权会话/run、422 校验、409 冲突、503 未配置聊天（`CHAT_NOT_CONFIGURED`）、错误信封含 request_id 且不回显内部异常；聊天 JSON 与 SSE 均 `Cache-Control: no-store`，SSE 增加 `X-Accel-Buffering: no`、`Connection: keep-alive`。
    - `backend/app/services/chat_stream.py`：`ChatTurnStream`/`ChatStreamManager`。T1 受理后在独立 asyncio 任务中执行 `advance_graph` + `complete_turn`，HTTP StreamingResponse 只是订阅队列；客户端断开不会取消任务。事件仅通过 T2 提交后发送：`start` → `status(checking_products)` → `message`/`question` → 可选 `products`（完整批次/有序 items/当时价格）→ `done`；失败只发 `error`（脱敏 code/message/request_id/retryable），不发 done、不产生助手消息/批次。事件 id 单调递增、JSON 单行 UTF-8。
    - `backend/app/services/turns.py`：T2 完成快照补充 `user_message_id`/`user_message_seq`（用于同号重放快照与恢复对账，不改变业务表结构）。
    - `backend/app/main.py`：lifespan 初始化 checkpoint runtime、单图、`TurnService`、`ProductBatchService` 与 `ChatStreamManager`；checkpoint/graph 不可用时保留 live/auth，聊天端点 503；关闭时先取消后台流任务、关闭 checkpoint runtime 与 DB 引擎。
    - `backend/app/services/__init__.py`：导出流服务与错误文案辅助。
  - **前端消费者端**：
    - `frontend/apps/consumer/src/services/sse.ts`：增量 `SseDecoder`（TextDecoder stream 解码中文跨 chunk、CRLF/LF/CR、多行 data、注释/心跳忽略、空行才派发，EOF 未完成事件丢弃）与 `readSseEvents`。
    - `frontend/apps/consumer/src/services/chatTypes.ts`：严格校验商品项/批次/快照（整数最小货币单位 `price_minor`、三位大写币种、唯一 position/SKU、范围限制），`formatMinorAmount` 仅按整数分显示。
    - `frontend/apps/consumer/src/services/chatApi.ts`：Fetch POST SSE（Authorization/JSON body/Accept text/event-stream、AbortSignal），区分 SSE、202 JSON（运行中）、200 JSON（完成重放快照）、非 2xx 错误信封规范化（5xx 隐藏上游消息）、EOF/协议中断；`createConversation`/`listMessages`/`getRun` 走共享 Axios 客户端。
    - `frontend/apps/consumer/src/stores/chat.ts`：每标签页独立 Pinia 状态。发送前保存 pending 到 sessionStorage；仅收到 `done` 后从历史 API 重新加载已提交消息（替换而非追加，去重渲染）；`products` 事件非法则忽略；响应/网络错误不冒充成功；断流后有 run_id 按 `/runs/{id}` 轮询完成并加载快照，无 run_id 保留原 `client_message_id` 供同号重发/刷新后自动恢复；`registerRenderedBatches` 只登记当前 DOM 实际渲染出的卡片批次并更新本标签页 `latestBatchId`，`askFromCard` 显式携带卡片自己的 batch_id；切店/会话失效中止流、清空消息/引用/pending 并忽略迟到响应。
    - `frontend/apps/consumer/src/components/ProductCard.vue`、`ChatPanel.vue`：商品卡片展示序号/SKU/标题/内存/格式化价格与“当时展示价/历史快照”标识及卡片追问按钮；聊天面板展示阶段、错误（含 code/request_id）、恢复按钮、历史消息、新会话、URL `?conversation=` 持久化、Vue `nextTick` 后扫描实际 DOM 卡片批次登记引用；切店监听 auth epoch 清空状态与 URL 参数。
    - `frontend/apps/consumer/src/views/HomeView.vue`、`App.vue`、`styles.css`：登录后展示聊天面板；App 启动通过 refresh cookie 恢复会话；补充聊天/卡片样式。
    - `frontend/apps/consumer/src/stores/auth.ts`：增加 `bootstrap()` 用 HttpOnly refresh cookie + 可读 `cm_csrf` cookie 恢复会话；`refresh/switchTenant/logout` CSRF 值优先取当前 `cm_csrf` cookie，避免多标签页刷新轮换后旧标签页使用过期 CSRF。
  - **测试与验收映射**：
    - 后端 `tests/unit/test_chat_stream.py`（3 项）：SSE UTF-8 单行帧/中文/换行转义、错误文案隐藏内部细节、异常 code 白名单回退。
    - 后端 `tests/integration/test_m4_04_chat_sse.py`（5 项，隔离 `cmh_local` 临时业务库/检查点库 + 真实规则图/AsyncPostgresSaver）：HTTP/鉴权/字段拒绝/真实 POST SSE 中文帧与商品批次；历史快照在改价后保持当时价格、分页、完成重放 200 JSON 稳定且不新增 run/消息/批次、同号异内容 409、同店异用户/跨店 404；缺失批次澄清、跨店批次拒绝且不泄露；F14a 慢图断连后 202 运行中/同号重放 200 快照/仅一份消息批次；图异常只发 error 且无助手输出；未配置 checkpoint 时 503 `CHAT_NOT_CONFIGURED`。
    - 前端 `tests/sse.spec.ts`（7）、`tests/chat-api.spec.ts`（6）、`tests/chat.spec.ts`（13）、`tests/chat-components.spec.ts`（2）：SSE 中文逐字节拆包/CRLF/多行/半包丢弃；商品金额与快照严格校验；Fetch POST 请求契约、202/200 JSON、409/503 错误规范化、EOF/协议中断；store 仅在 done 后提交、仅 DOM 渲染后登记批次、双标签页各自 latestBatch、中断同号重试、run 轮询、重放快照、非法商品事件/历史价格不渲染、终端错误不产生助手消息、切店清空与迟到响应丢弃、刷新后恢复 pending（无 run_id 重发同号 / 有 run_id 只轮询不重发）、隐藏会话 404；ProductCard 历史价格格式与卡片批次事件。
    - 浏览器端 `tests/e2e/conftest.py` + `tests/e2e/test_m4_04_browser.py`（4 项，无头 Chromium（本机 ms-playwright chromium-1254）/ Playwright 1.66.1，Vite 代理 8080 → uvicorn 8000，隔离 `cmh_local` 临时库）：设计步骤 1–3 + API 重启后刷新恢复历史/条件 + 切店清空并隔离旧会话；截断第二个 products 事件为半包后按 run_id 恢复完整快照且仅渲染一次 + 越界“第9款”拒绝；首个聊天响应完全丢失后刷新按原 client_message_id 重发返回 200 JSON 且服务端仅 1 run/2 消息/1 批次；同一会话双标签页按各自已渲染批次解析“第二款”（价格变更后排序反转），跨店批次注入不可见，新会话缺批次先澄清。
    - `scripts/verify.py`：新增 `M4-04`（fullstack，backend_min_tests=325、frontend_min_tests=48、min_tests=370，后端超时 700s）与 `F14a`（3 项：1 集成 + 2 浏览器故障场景）；fullstack runner 支持任务级后端超时。
    - `backend/pyproject.toml` / `backend/requirements.lock`：dev 依赖新增并锁定 `playwright==1.66.1`（复用本机已安装 Chromium，不下载浏览器）。
- **环境/迁移影响**：无新增数据库迁移；未改动 `infra/`、`.env`、`.env.test`、数据卷或 `cm_dev`；未删除/重置任何数据库。E2E 仅使用 `cmh_local` 隔离 PostgreSQL 15432 的临时业务库/检查点库（每次测试后删除）；uvicorn/Vite/Chromium 子进程均已停止。`cm_dev` 18 个常驻容器保持运行；`cm_checkpoint` 保持 M1-04 迁移状态；`cm_dev` 业务库仍未应用迁移 `0002`–`0005`。未输出/写入任何真实密钥，`MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0` 保持；Playwright 浏览器路径自动发现本机 `ms-playwright/chromium-1254`。
- **验证**：
  1. `D:/conda3/envs/commercemind/python.exe scripts/doctor.py --target core --json` → exit 0；4 项必检 PASS。证据：`.harness/runs/20261221-205530-m4-04/doctor.json`、`doctor.exit`。
  2. `D:/conda3/envs/commercemind/python.exe scripts/verify.py --task M4-04 --run-id 20261221-205530-m4-04` → exit 0；**375/375 通过**（后端 pytest 327 = 274 单元 + 49 集成 + 4 浏览器 E2E；前端 48 = http-client 12 + consumer 36；类型检查、Vite 生产构建通过；0 跳过；总耗时 213.344s，其中 pytest 202.844s；E2E 4 项约 61s 单独复跑）。证据：`.harness/runs/20261221-205530-m4-04/report.md`、`report.json`、`junit.xml`、`pytest-output.txt`、`commands.log`、`junit-http-client.xml`、`junit-consumer.xml`、`vitest-consumer.txt`。
  3. `D:/conda3/envs/commercemind/python.exe scripts/verify.py --fault F14a --run-id 20261221-205926-f14a` → exit 0；**3/3 通过**（慢图断连 202/200 快照；半包 products 恢复一次；丢失响应刷新同号重发；39.703s）。证据：`.harness/runs/20261221-205926-f14a/`。
  4. 临时库均自动删除；`cmh_local` 已停止（无运行容器）；8000/8080 端口释放；`cm_dev` 18 个容器保持运行。
- **证据**：`.harness/runs/20261221-205530-m4-04/`、`.harness/runs/20261221-205926-f14a/`；`backend/app/api/chat.py`、`backend/app/services/chat_stream.py`、`backend/app/services/turns.py`、`backend/app/main.py`；`frontend/apps/consumer/src/services/{sse,chatApi,chatTypes}.ts`、`stores/chat.ts`、`components/{ChatPanel,ProductCard}.vue`、`stores/auth.ts`；`tests/unit/test_chat_stream.py`、`tests/integration/test_m4_04_chat_sse.py`、`tests/e2e/test_m4_04_browser.py`、`frontend/apps/consumer/tests/{sse,chat-api,chat,chat-components}.spec.ts`。
- **遗留与风险 / 未执行项**：
  - Demo A 最短路径至 M4-04 完成，但完整 P0 仍缺 M0-03、M2-02/M2-03/M2-04、M3、M4-01/M4-02 等；本任务不替代 P0 总验收。
  - 浏览器 E2E 使用本机无头 Chromium + Vite dev proxy + HTTP 本地回路（测试配置 `AUTH_COOKIE_SECURE=false`）；未验证真实 HTTPS/Nginx 无缓冲 SSE 部署、真实移动设备/多浏览器、网络抖动长时间压测。
  - SSE 断流后的后台任务只存在于当前 API 进程内存任务；若进程在 T1 后崩溃，仍依赖既有 M1-06 `recover_turn`/租约恢复，尚未提供自动运维恢复入口。
  - 浏览器端未实现 action/售后卡片、订单、政策 FAQ/检索、商品对比、长期偏好、指标面板；由 M6/M3/M5/M8 等后续任务承担。
  - 未接入真实 LLM/Embedding/ES/Milvus/Neo4j/知识库，仍为规则图与 fixture；`cm_dev` 业务库未应用迁移 `0002`–`0005`；`INF-01` 真实 Langfuse Trace 与 Span 业务落库待验证项保留；用户 DeepSeek API Key 未落盘。
- **下一步**：Demo A 最短路径已完成；按 P0 依赖下一步做 `M0-03`（错误响应、CI、OTLP 到业务 Span Writer），随后 `M2-02`（Outbox 与 Kafka 消费）、`M3-01`、`M4-01` 等。复验命令：
  `D:/conda3/envs/commercemind/python.exe scripts/verify.py --task M4-04`
  `D:/conda3/envs/commercemind/python.exe scripts/verify.py --fault F14a`


## 2026-12-21 21:25 (GMT+8) — M0-03 / 20261221-212213-m0-03

- **任务与轮次**：`M0-03` 错误响应、CI、OTLP 到业务 Span Writer / `20261221-212213-m0-03` / 2026-12-21 21:22:13 +08:00
- **前置复核**：`INF-01`、`M0-01`、`M0-02`、`M0-04`、`M1-01`、`M1-02`、`M1-03`、`M1-04`、`M1-06`、`M2-01`、`M4-07`、`M4-04` 均为 passed；开工时 `HEAD=1d670db` 工作树干净；未重置 `cm_dev` 容器/卷/数据库，未改动 `cm_mvp`。
- **状态**：`passed`
- **基线**：`1d670db`（`main`）。
- **实际修改**：
  - **统一错误响应**：
    - `backend/app/api/errors.py`：保留统一错误信封（`code/message/request_id/retryable` + `X-Request-ID` + `Cache-Control: no-store`）；新增 `StarletteHTTPException` 处理器（404 `NOT_FOUND`、405 `METHOD_NOT_ALLOWED` 保留 `Allow`、401 `WWW-Authenticate`、429/5xx 按状态标记 retryable，不转发任意 `detail`）与未捕获异常 500 处理器（`INTERNAL_ERROR`，仅记录 request_id 与异常类型，不回显内部堆栈/消息/密钥，retryable=true）；非法 `X-Request-ID` 落回随机 UUID 且不回显。
  - **业务 Span 存储与独立 Span Writer**：
    - `backend/migrations/versions/0006_observe_spans.py`：新增 `observe` schema 与按 `start_time` 月 RANGE 分区的 `observe.spans`（含当前月/下月分区与 `spans_default` 默认分区；`(start_time, trace_id, span_id)` 主键、trace/run/tenant 索引；trace/span 十六进制格式、时间、状态、JSON 类型约束；append-only）。要求集群已有 `cm_span_writer` 角色；仅授予该角色 `USAGE` + `SELECT/INSERT`，撤销 UPDATE/DELETE/TRUNCATE/CREATE，`cm_app` 对 `observe` 无任何权限。
    - `backend/app/observability/spans.py`：OTLP/HTTP protobuf 与 JSON（OTLP JSON hex traceId/spanId 转换）解析；校验 trace/span/parent/link 长度、时间范围、span 数量上限；提取 `service.name`/scope/kind/status/events/links，提取 `cm.tenant_id`/`cm.run_id` 列；递归脱敏凭证/对话/地址/工具载荷并为字符串/集合设上限；`SpanStore`（独立 writer/query pool，幂等 `ON CONFLICT DO NOTHING`、按 trace 查询、最近列表、计数）；`create_span_writer_pool` 复用 psycopg 异步池模式（min/max 1–4、有界 timeout、独立角色）。
    - `backend/app/observability/span_writer.py`：独立 FastAPI 应用 `create_span_writer_app`（OTLP HTTP `POST /v1/traces`，protobuf/JSON 响应与 `partialSuccess.rejectedSpans`；`GET /health/live`、`/health/ready`、`/internal/stats`；请求体上限 413、非法负载 400）。`SpanWriterRuntime` 使用有界内存队列 + 单 worker 批量写库 + 独立 psycopg 池；队列满非阻塞拒绝并计数，写库失败丢弃该批并累计 `write_failures/failed_spans/dropped_spans`，不阻塞业务请求；统计 persisted/duplicate/processed/received/dropped 分开计数。
    - `backend/app/observability/telemetry.py`：可选 API OTel SDK 中间件 `ApiTelemetry`（默认 `TELEMETRY_ENABLED=false`；启用后 BatchSpanProcessor + OTLP HTTP exporter，绕过环境 HTTP_PROXY；记录 SERVER span 的 method/path/request_id/route/status；导出异步有界，Collector/Writer 离线不阻塞业务请求；lifespan 结束有界 flush/关闭）。
    - `backend/app/main.py`：lifespan 初始化并关闭可选 telemetry（默认关闭）；把 HTTP 中间件接入 server span；保留 live/ready 与既有启动流程。
    - `backend/app/core/config.py`：新增 `SPAN_WRITER_HOST/PORT/DB_*`、独立 `SPAN_WRITER_DB_USER=cm_span_writer` / `SPAN_WRITER_DB_PASSWORD`、池/队列/批量/超时/请求体上限和 `TELEMETRY_ENABLED`/`OTEL_EXPORTER_OTLP_ENDPOINT`/`OTEL_SERVICE_NAME` 配置；校验 writer 池范围与 writer 角色不得等于 `PG_USER`；`span_writer_conninfo()` 为 SecretStr 派生且不打印。
    - `scripts/span_writer.py`：独立 Span Writer 启动脚本（`--env-file`/`--host`/`--port`，Windows 使用 SelectorEventLoop；只打印 host/port/role/池上限，不打印密码）；`scripts/query_spans.py`：通过只读 writer 角色查询 trace/最近 span 的 CLI，输出脱敏 JSON，不打印凭据。
  - **Infra 接线（保留既有值）**：
    - `infra/init/postgres/init-postgres.sh`：幂等创建/验证 `cm_span_writer` 登录角色（`NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS`，`statement_timeout=5s`）并授予 `commercemind` CONNECT/TEMPORARY；既有角色/密码不重置。
    - `infra/compose.yaml`：`postgres-init` 注入 `SPAN_WRITER_DB*`；`otel-collector` 注入 `SPAN_WRITER_OTLP_ENDPOINT`（默认 `http://host.docker.internal:4319`）并增加 `host.docker.internal:host-gateway`。
    - `infra/config/otel/config.yaml`：去掉 debug exporter（避免日志泄露完整 Span 载荷）；traces pipeline 改为 `otlp → memory_limiter,batch → otlphttp/span_writer`，超时 2s、无压缩、发送队列 256（1 consumer）、重试 `max_elapsed_time=10s`。
    - `infra/.env.example`：新增 `SPAN_WRITER_DB=commercemind`、`SPAN_WRITER_DB_USER=cm_span_writer`、`SPAN_WRITER_DB_PASSWORD=` 空占位。`infra/.env` 与 `infra/.env.test`（本地忽略）分别追加独立随机 64-hex `SPAN_WRITER_DB_PASSWORD` 与 user，未输出/轮换既有密钥；`infra/scripts/gen-env.py` 加入新密钥生成列表，`infra/scripts/verify.sh` 的隔离/配置检查纳入新变量。`infra/scripts/verify.sh` 未在本轮整体重跑。
  - **CI**：新增 `.github/workflows/ci.yml`（push/PR；`permissions: contents: read`；`backend-unit`：Python 3.12 + `backend/requirements.lock` + `pytest tests/unit` 并上传 JUnit；`frontend`：Node 22 + corepack + `pnpm install --frozen-lockfile` + http-client/consumer typecheck/test + consumer build；无 `continue-on-error`、无 secrets）。
  - **依赖**：`backend/pyproject.toml`/`backend/requirements.lock` 新增并锁定 `opentelemetry-api==1.46.2`、`opentelemetry-sdk==1.46.2`、`opentelemetry-proto==1.46.2`、`opentelemetry-exporter-otlp-proto-http==1.46.2` 及传递包（protobuf 7.37.1、googleapis-common-protos、opentelemetry-semantic-conventions 等）；`pip check` 无冲突。
  - **测试与验收映射**：
    - 单元 `tests/unit/test_error_responses.py`（5 项）：404/405/非法 request_id+422/未捕获 500 脱敏/任意 HTTPException 不转发 detail。
    - 单元 `tests/unit/test_observability.py`（6 项）：OTLP protobuf 字段/父子 span/事件/脱敏/tenant/run/长文本截断；OTLP JSON hex ids；非法 payload/媒体类型/时间/空名拒绝；嵌套脱敏与集合上限；Writer 队列有界非阻塞统计；telemetry 默认关闭与离线构造/关闭不抛错。
    - 单元 `tests/unit/test_ci_contract.py`（2 项）：CI 工作流后端/前端命令与安全约束；Collector 配置限定有界队列/重试并移除 debug exporter。
    - 集成 `tests/integration/test_m0_03_span_writer.py`（5 项，隔离 `cmh_local` 临时库）：分区表/角色权限/越权 UPDATE/DELETE/DDL/业务表拒绝；真实 OTel SDK OTLP protobuf → Span Writer → PG、trace 查询/脱敏/统计/JSON OTLP/重复幂等/400/413/CLI 查询；Writer 表锁+队列满 partialSuccess 快速返回，业务 `/health/ready` 与登录不受影响、写权限撤销时批次丢弃仍不影响业务且在授权恢复后继续持久化；API telemetry 中间件真实 span 入库与 Collector 离线请求/关闭耗时受限；真实临时 OTel Collector 容器（仓库 config.yaml，经 host.docker.internal）→ Span Writer 子进程 → PG 的全链路，验证 trace/span/kind/status/service/run/脱敏，容器用完删除。
    - `scripts/verify.py`：新增 M0-03 fullstack 映射（22 个测试文件/项，`min_tests=340`、`backend_min_tests=295`、`frontend_min_tests=48`、后端超时 360s，含 M0-02/M1-03 回归与前端 48 项）。
- **环境/迁移影响**：
  - 运行环境安装 OpenTelemetry SDK/exporter 固定版本（conda `commercemind`）。
  - `cmh_local` 集群已通过更新后的 `teststack.py up` / `postgres-init` 幂等创建 `cm_span_writer` 角色（既有角色/密码不变）；临时业务库均创建/删除，测试栈已停止，无运行中的 `cmh_local` 容器；临时 Collector 容器已删除；writer 子进程/端口 4319 已释放。
  - `infra/.env` 与 `infra/.env.test` 仅追加新变量；`compose config --quiet`（cm_dev 全 profile 与 cmh_local core 测试覆盖）通过；`otelcol-contrib validate` 通过；`gen-env.py --check --test-only` 通过（102 keys/23 non-empty secrets）。
  - **未改动/未重启共享 `cm_dev`**：18 个常驻容器保持运行；未重启 `cm_dev-otel-collector-1`（其进程仍使用旧挂载配置，需下次按需重启才加载新 config）；`cm_dev` 的 postgres 尚未执行新版 init，因此 `cm_dev` 集群未创建 `cm_span_writer` 角色、业务库未应用迁移 `0002`–`0006`（与既有边界一致）。
  - 未输出/写入任何真实密钥；`MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0` 保持。
- **验证**：
  1. `D:/conda3/envs/commercemind/python.exe scripts/doctor.py --target core --json` → exit 0；4 项必检 PASS。证据：`.harness/runs/20261221-212213-m0-03/doctor.json`、`doctor.exit`。
  2. `D:/conda3/envs/commercemind/python.exe scripts/verify.py --task M0-03 --run-id 20261221-212213-m0-03` → exit 0；**347/347 通过**（后端 pytest 299 = 287 单元 + 12 集成；前端 48 = http-client 12 + consumer 36；类型检查、生产构建通过；0 跳过；总耗时 76.951s，pytest 66.687s）。证据：`.harness/runs/20261221-212213-m0-03/report.md`、`report.json`、`junit.xml`、`pytest-output.txt`、`commands.log`。
  3. 回归：`CMH_TEST_STACK=1 ... pytest tests/integration/test_m4_04_chat_sse.py tests/unit/test_chat_stream.py -q` → **8/8 通过**（26.39s），确认错误响应重构未破坏 M4-04 chat SSE 契约。证据：`.harness/runs/20261221-212213-m0-03/m4-04-regression.txt`、`m4-04-regression-junit.xml`。
  4. `otelcol-contrib validate --config=/etc/otelcol/config.yaml` → exit 0；`docker compose config --quiet`（cm_dev 与 cmh_local test override）→ 均 exit 0。证据：`otel-config-validate.txt`、`compose-config-check.txt`。
- **证据**：`.harness/runs/20261221-212213-m0-03/`；`.github/workflows/ci.yml`；`backend/app/api/errors.py`、`backend/app/observability/*`、`backend/migrations/versions/0006_observe_spans.py`、`scripts/span_writer.py`、`scripts/query_spans.py`、`infra/config/otel/config.yaml`、`infra/init/postgres/init-postgres.sh`、`tests/integration/test_m0_03_span_writer.py`、`tests/unit/test_{error_responses,observability,ci_contract}.py`。
- **遗留与风险 / 未执行项**：
  - **CI 工作流未在 GitHub 托管 runner 实际触发**；已做静态契约测试并在本地执行等价的后端全量单测与前端 typecheck/test/build。
  - **共享 `cm_dev` 未加载新配置**：为保留既有运行服务约定未重启 `cm_dev-otel-collector-1`、未执行新版 postgres-init；需在允许维护窗口时重跑 `postgres-init`（幂等创建 `cm_span_writer`）并重启 otel-collector 加载 `otlphttp/span_writer`，再在可写业务库应用 `0006` 后启动常驻 `scripts/span_writer.py`（当前需手工运行，尚未作为 Compose 长驻服务部署，仓库暂无后端自定义镜像）。
  - 完整 **F15**（Langfuse/Loki/Span 库离线缓冲、告警、补齐与丢弃计数、恢复后补写）按要求留在 **M5-02**；本任务只验证 Writer 有界队列/故障隔离与真实 OTLP→Collector→Writer→PG 主链路。
  - 未运行真实 Langfuse Trace、真实 LLM/费用 Span、多进程/高并发长时间压测；API telemetry 默认关闭，启用时仅验证基础 HTTP SERVER span 与 Collector 离线隔离，尚未在各业务节点（run/tool/model/index）埋点。
  - `observe.spans` 权限仅允许 writer 角色 SELECT/INSERT；平台端按权限查询（`GET /traces/{id}`/平台 UI）在 M5-02 接入，本轮查询使用 `SpanStore`/`query_spans.py`。
  - 既有 `INF-01` Langfuse 真实 Trace 写入待验证项保留；`cm_dev` 业务库仍未应用 `0002`–`0006`。
- **下一步**：`M0-05`（异步 Redis、SingleFlight、熔断）依赖 M0-03 已满足；也可按依赖并行推进 `M2-02`（Outbox 与 Kafka 消费，F10）、`M3-01`、`M4-01`。复验命令：
  `D:/conda3/envs/commercemind/python.exe scripts/verify.py --task M0-03`


## 2026-12-21 21:43 (GMT+8) — M0-05 / 20261221-213802-m0-05

- **任务与轮次**：`M0-05` 异步 Redis、SingleFlight、熔断 / `20261221-213802-m0-05` / 2026-12-21 21:38:02 +08:00
- **前置复核**：`INF-01`、`M0-01`、`M0-02`、`M0-03`、`M0-04`、`M1-01`、`M1-02`、`M1-03`、`M1-04`、`M1-06`、`M2-01`、`M4-07`、`M4-04` 均为 passed；开工时 `HEAD=36852c1` 工作树干净；未重置/重启 `cm_dev` 容器/卷/数据库，未改动 `cm_mvp`。
- **状态**：`passed`
- **基线**：`36852c1`（`main`）。
- **实际修改**：
  - **异步 Redis 缓存层**：新增 `backend/app/infrastructure/cache.py`（经 `infrastructure/__init__.py` 导出）：
    - `build_cache_key(env, tenant_id, kind, version, scope)`：键格式 `cm:v1:<env>:<tenant>:<kind>:<version>:<sha256>`；校验环境/租户/类型/版本 token，`scope` 规范化 JSON（`sort_keys`、紧凑分隔、禁止 NaN）后 SHA-256；原文、凭证不进入键名；不合法键段/不可序列化 scope 抛 `ValueError`。
    - `SingleFlight`：进程内按 key 合并异步加载；`asyncio.shield` 保护共享任务，单个等待者取消不影响其他等待者；最后一个等待者取消时取消共享任务并立即移除注册表项；完成/异常/取消均清理回调并取回异常避免未检索告警；暴露 `inflight/waiters/coalesced_calls/started_calls`。
    - `CircuitBreaker`：closed → open（连续失败达阈值）→ half_open（恢复窗口后、至多 `half_open_max_calls` 个探测）→ 成功 closed / 失败重开；带 epoch 过期许可忽略与取消时探测槽释放；可注入单调时钟。
    - `AsyncRedisCache`：有界 `redis.asyncio.Redis` 连接池（`max_connections`、connect/socket 超时、`Retry(NoBackoff(), 0)` 不重试、`decode_responses=True`、无隐含 health check）；缓存操作受 `operation_max_concurrency` 信号量与有界等待约束（本地排队超时按 bypass 处理，不误触熔断）；`get_or_load(key, loader, ttl_seconds, authorize)` 每请求先调用主库侧 `authorize`（拒绝抛 `CacheAccessDenied`，不读缓存/不回源），再查缓存；MISS/ERROR/BYPASS 后经 SingleFlight 合并回源；回源加载受 `fallback_max_concurrency` 信号量与 `fallback_queue_timeout` 约束（超时抛 `CacheFallbackOverloaded` 并计 `rejected`），None 不缓存，写失败不回滚响应；JSON 序列化/反序列化，损坏缓存按 miss 处理；统计 `hit/miss/error/bypass/coalesced/loads/write_errors/rejected`，有效命中率 `HIT/(HIT+MISS)`、零分母 `N/A`；`ping()` 受熔断与操作预算保护；`aclose()` 幂等。
    - 新增依赖 `redis==5.2.1`（`backend/pyproject.toml`、`backend/requirements.lock`；conda 环境已安装）；`pip check` 无冲突。
  - **配置与应用接线**：
    - `backend/app/core/config.py`：新增 `CACHE_HOST/PORT/DB/PASSWORD`（`SecretStr`）、connect/socket/operation queue 超时、连接池上限、熔断阈值/恢复窗口/半开探测上限、回源并发与排队超时；校验 `half_open_max_calls <= pool_max_connections` 及范围。
    - `backend/app/main.py`：lifespan 创建 `app.state.cache = AsyncRedisCache.from_settings(settings)`（构造不连接 Redis，Redis 故障不阻断 live/ready 或认证），关闭时幂等 `aclose()`。
  - **隔离测试栈**：
    - `deploy/compose.test.yaml`：仅为 `cmh_local` 覆盖发布 `redis-cache` 至 `127.0.0.1:${REDIS_TEST_PORT:-16379}:6379`。
    - `scripts/teststack.py`：`up/stop` 支持 `--with-redis`（或环境 `CMH_TEST_REDIS=1` 经 `tests/integration/conftest.py` 传入）；`up` 统一等待 postgres/redis-cache healthy 后执行 `postgres-init`；`stop` 发现存在 `cmh_local` redis-cache 容器时一并停止，保留卷。`tests/integration/conftest.py` 的 `run_teststack` 支持附加参数。
  - **测试与验收映射**：
    - 单元 `tests/unit/test_cache.py`（11 项）：键构建/哈希/非法段；50 并发同键 SingleFlight 仅加载一次；单个等待者取消与全部取消（任务/注册表无残留、后续可重新加载）；错误共享后重试；熔断状态机/单探测/过期许可；HIT/MISS 指标、命中仍逐请求鉴权、拒绝不读缓存不回源；零分母 N/A；None 不缓存/损坏条目/不可序列化与写失败；Redis 故障开熔断 bypass 与恢复探测命中；50 并发故障回源仅一次 + 不同键回源并发受限 + 排队超时拒绝；`ping` 与配置校验/客户端构造。
    - 集成 `tests/integration/test_m0_05_redis_cache.py`（3 项，隔离 `cmh_local` 真实 Redis 127.0.0.1:16379 + requirepass）：50 并发同键真实 Redis 仅加载一次（50 MISS、49 COALESCED、0 HIT）、哈希键/TTL=60/JSON 值、第二轮 10 并发全部命中且鉴权每请求执行、撤权拒绝且不回源；全部/部分取消后无残留、未写入缓存、可重新加载；F07 经本地 TCP 代理切断/恢复真实 Redis：基线填缓存与命中、50 并发断开后合并回源一次且 50 次鉴权、连接尝试不超过连接池上限、熔断打开、熔断期零新连接且 10 个 bypass 请求均无缓存尝试、撤权拒绝、6 个不同键回源并发峰值≤2、恢复窗口后半开探测成功闭环并重新命中。
    - `scripts/verify.py`：新增 M0-05（298 单元 + 57 集成 = 355 项，`min_tests=350`，`CMH_TEST_STACK=1`、`CMH_TEST_REDIS=1`）与 F07 故障映射（1 项，同环境）；边界说明只验证通用缓存层与通用故障域，业务接入/版本失效在 M2-04/M3-06/M4-05。
- **环境/迁移影响**：
  - conda `commercemind` 安装 `redis==5.2.1`；无数据库迁移/无 Compose 常驻服务改动。
  - `cmh_local` 测试栈按需启动 postgres + redis-cache（127.0.0.1:15432/16379，独立测试凭据），测试结束后均 `Exited (0)`，卷保留；无临时容器残留。
  - 未改动/重启共享 `cm_dev`（18 个常驻容器保持运行）；未输出/写入任何真实密钥；`MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0` 保持；`compose config --quiet`（cmh_local test override）通过。
- **验证**：
  1. `D:/conda3/envs/commercemind/python.exe scripts/doctor.py --target core --json` → exit 0；4 项必检 PASS。证据：`.harness/runs/20261221-213802-m0-05/doctor.json`、`doctor.exit`。
  2. `D:/conda3/envs/commercemind/python.exe scripts/verify.py --task M0-05 --run-id 20261221-213802-m0-05` → exit 0；**355/355 通过**（298 单元 + 57 集成；0 失败/0 跳过；耗时 175.5s）。证据：`.harness/runs/20261221-213802-m0-05/report.md`、`report.json`、`junit.xml`、`pytest-output.txt`、`commands.log`。
  3. `D:/conda3/envs/commercemind/python.exe scripts/verify.py --fault F07 --run-id 20261221-214119-f07` → exit 0；**1/1 通过**（耗时 13.968s）。证据：`.harness/runs/20261221-214119-f07/report.md`、`report.json`、`junit.xml`、`pytest-output.txt`、`commands.log`。
  4. 手工定向运行（开发迭代）：`CMH_TEST_STACK=1 CMH_TEST_REDIS=1 pytest tests/integration/test_m0_05_redis_cache.py -q` → 3/3 通过；`pytest tests/unit/test_cache.py -q` → 11/11 通过；`pip check` 无冲突。
- **证据**：`.harness/runs/20261221-213802-m0-05/`、`.harness/runs/20261221-214119-f07/`；`backend/app/infrastructure/cache.py`、`backend/app/core/config.py`、`backend/app/main.py`、`deploy/compose.test.yaml`、`scripts/teststack.py`、`scripts/verify.py`、`tests/unit/test_cache.py`、`tests/integration/test_m0_05_redis_cache.py`。
- **遗留与风险 / 未执行项**：
  - 本轮仅交付通用异步缓存层；商品静态详情、搜索候选、公开 FAQ、短时向量复用等业务缓存接入、缓存键业务字段与版本/就绪规则、失效和回填防护由 `M2-04/M3-06/M4-05` 验收。
  - SingleFlight 为同进程内合并，跨进程/多实例不合并；未验证 Redis 集群/主从切换/高可用、网络抖动长时间压测、真实高并发压测。
  - F07 在 M0-05 覆盖通用 Redis 故障降级与恢复；后续 M3-06/M5-03 需按业务场景复验 F07 与配额/流中撤权。
  - 共享 `cm_dev` 的 `redis-cache` 与业务库仍未应用新应用代码/迁移（既有待验证项保留）。
- **下一步**：`M2-02`（Outbox 与 Kafka 消费，F10；前置 M2-01 已满足），随后 `M2-03`（Inbox/jobs/Celery/补偿，F11/F12）与 `M2-04`（商品版本与静态缓存，依赖 M2-03、M0-05，F10/F12）；`M3-01`、`M4-01` 可并行。复验命令：
  `D:/conda3/envs/commercemind/python.exe scripts/verify.py --task M0-05`
  `D:/conda3/envs/commercemind/python.exe scripts/verify.py --fault F07`


## 2026-12-21 22:26 (GMT+8) — M2-02 / 20261221-221721-m2-02

- **任务与轮次**：`M2-02` Outbox 与 Kafka 消费 / `20261221-221721-m2-02` / 2026-12-21 22:17:21 +08:00
- **前置复核**：`INF-01`、`M0-01`、`M0-02`、`M0-03`、`M0-04`、`M0-05`、`M1-01`、`M1-02`、`M1-03`、`M1-04`、`M1-06`、`M2-01`、`M4-07`、`M4-04` 均为 passed；开工时 `HEAD=5368280` 工作树干净（上轮提交本地未推，proxy 502）；未重置/重启 `cm_dev` 容器/卷/数据库，未改动 `cm_mvp`。
- **状态**：`passed`
- **基线**：`5368280`（`main`）。
- **实际修改**：
  - **Outbox 事件与发布器**：新增 `backend/app/infrastructure/outbox.py`（经 `infrastructure/__init__.py` 导出）：
    - 事件契约：`OutboxEvent`/`build_outbox_event` 校验支持的 event_type、UUID 租户/事件 ID、实体 ID、正整数 source_version、时区 aware 发生时间与 ≤16KB JSON 对象 payload；固定事件→主题映射（product.updated/unpublished/deleted→product.events，inventory.changed→inventory.events，knowledge.published/withdrawn/deleted→knowledge.events，order.created/cancelled→order.events，agent.completed→agent.completed），实体类型由事件类型派生；分区键 `<tenant_id>:<entity_type>:<entity_id>`；严格 schema v1 envelope 构造/编码/解析（拒绝字段增删、schema 版本、实体类型不匹配、非 UTC 时间、坏 JSON/UTF-8）。
    - `OutboxWriter.enqueue(session, event)`：只在调用方已有事务内 INSERT `events.outbox`，不自行提交；`OutboxPublisher`：lease claim（`FOR UPDATE SKIP LOCKED`、`claimed_by/lease_until`）→ 逐行 Kafka `send_and_wait` → 仅 ack 后 `_mark_published`；失败仅对头行记录 `publish_attempts+1/last_error(类型名)`、释放剩余行租约并保留全部未发行；租约未过期的行跳过，过期后可回收；`pending_stats()` 返回未发数与最旧未发事件年龄。
  - **Catalog 同事务事件**：`backend/app/commerce/catalog.py` 在商品/库存导入事务内按实际变化写入事件：新增写 product.updated + inventory.changed（v1，changed_fields=["created"]）；仅商品字段/状态变化写 product.updated；仅库存变化写 inventory.changed；两者同变写两条同版本事件；相同重导入零事件；payload 仅含引用/版本/变化字段，不含完整敏感内容；Outbox 写入失败使商品/库存更新随事务回滚。
  - **数据库迁移**：新增 `backend/migrations/versions/0007_events_outbox.py`（down_revision `0006_observe_spans`）：要求 `cm_outbox_publisher` 角色存在；创建 `events.outbox`（identity 主键、event_id 唯一、租户 FK、topic/event_type/entity_type 约束、payload jsonb 对象、occurred_at/created_at/available_at、lease/attempts/last_error/published_at、claim 对约束）与 pending/tenant 索引；强制 RLS（`cm_app` 租户隔离策略、`cm_outbox_publisher` 发布策略）；`cm_app` 仅 SELECT/INSERT + 序列 USAGE/SELECT（无 UPDATE/DELETE/DDL）；`cm_outbox_publisher` 仅 SELECT 全列 + 列级 UPDATE（claimed_by/lease_until/publish_attempts/last_attempt_at/last_error/published_at），无 INSERT/DELETE/改事件内容权限。
  - **Kafka 适配与消费者**：新增 `backend/app/infrastructure/kafka.py`：`KafkaProducerAdapter`（`acks=all`、可配置请求超时/元数据年龄、发送有界 `wait_for`、显式 start/stop）；`KafkaEventConsumer`（`enable_auto_commit=False`、手动逐条 `commit(offset+1)`；仅 handler 返回后提交；handler/解析/提交异常即 halt 且不提交失败记录，重启同组从最后提交位点续读；暴露 fetched/handled/committed/failed/last_error_type/halted；`DEFAULT_GROUP_BY_TOPIC` 按业务域默认组）。
  - **配置/CLI**：`backend/app/core/config.py` 新增 `OUTBOX_DB_*`（`SecretStr`、角色与 `PG_USER/PG_MIGRATOR_USER` 冲突校验、`outbox_sqlalchemy_url()`）与 Kafka 配置（bootstrap 列表非空、offset reset earliest/latest 校验、请求/元数据/发送超时、消费批量设置）；`backend/pyproject.toml`/`backend/requirements.lock` 锁定 `aiokafka==0.15.0`；新增 `scripts/outbox_publisher.py`（独立发布器 CLI：`--env-file`/`--once`/`--max-batches`/`--owner-id`，输出脱敏统计，不打印 DSN/payload/密钥，失败时 `--once` 返回非零）。
  - **Infra 角色与测试栈**：
    - `infra/init/postgres/init-postgres.sh`：幂等创建/验证 `cm_outbox_publisher` 登录角色（无超级/建库/建角色/BYPASSRLS，`statement_timeout=5s`），授予业务库 CONNECT/TEMPORARY；不改既有角色/密码。
    - `infra/compose.yaml`：`postgres-init` 注入 `OUTBOX_DB`/`OUTBOX_DB_USER`/`OUTBOX_DB_PASSWORD`；`infra/.env.example`、`infra/scripts/gen-env.py`、`infra/scripts/verify.sh` 同步新变量与秘密计数；本地 `infra/.env` 与 `.env.test` 仅追加独立随机 64-hex `OUTBOX_DB_PASSWORD`（未输出，原 20 项基线摘要不变，dev/test 24 项秘密均不同）。
    - `deploy/compose.test.yaml`：为 `cmh_local` Kafka 增加 127.0.0.1:19092 发布与双监听（内部 `kafka:9092`、外部 `127.0.0.1:19092`）；`scripts/teststack.py` 增加 `--with-kafka`（启动 kafka 容器 + 幂等 `kafka-init`）、`stop-kafka`/`start-kafka` 动作，保留既有 `--with-redis`；`tests/integration/conftest.py` 按 `CMH_TEST_KAFKA=1` 传参。
  - **测试与验收映射**：
    - 单元 `tests/unit/test_outbox.py`（23 项）：事件类型路由/分区键/envelope 往返与时区规范；非法事件/篡改/坏消息拒绝；OutboxWriter 仅调用方事务 INSERT；Producer 生命周期/启动校验/超时；Consumer 成功逐条提交、handler 失败/坏消息/提交失败即停且不提交、无密钥泄露；设置与角色冲突/URL/发布器参数校验。
    - 集成 `tests/integration/test_m2_02_outbox_kafka.py`（6 项，隔离 PostgreSQL 临时库 + 真实 Kafka 127.0.0.1:19092）：Catalog 同事务事件与增量分类/重复导入零事件/撤销 Outbox INSERT 回滚并恢复重试；Outbox RLS、cm_app 只追加、发布者跨租户只读+列级投递更新、拒绝 INSERT/DELETE/改内容/非超级非 BYPASSRLS；真实发布→消费跨重启不重复不缺口、幂等空跑；lease 未过期跳过与过期回收；真实 handler 异常停流后同组恢复从失败位点续读；F10 停止真实 Kafka（`teststack.py stop-kafka`）后继续提交商品更新、发布失败有界超时且保留全部未发行与尝试记录、重启后最旧未发布年龄下降至无积压并有序消费全部事件。
    - `scripts/verify.py`：新增 M2-02 映射（21 个单元文件 + 8 个集成文件，`min_tests=360`，`CMH_TEST_STACK=1`、`CMH_TEST_KAFKA=1`，任务级 `timeout_seconds=600`）与 F10 故障映射；`run_pytest` 支持 spec 级 `timeout_seconds`（默认仍 300）。
- **环境/迁移影响**：
  - conda `commercemind` 安装 `aiokafka==0.15.0`（无额外依赖）；`pip check` 通过。
  - `cmh_local` 集群的 `postgres-init` 已幂等创建 `cm_outbox_publisher`（登录验证通过）并发布 Kafka 双监听端口；测试栈（postgres/kafka/redis-cache）在验收后均已停止，卷保留；无临时容器/临时业务库残留（临时库均由测试夹具删除）。
  - `infra/.env`/`.env.test` 仅追加 `OUTBOX_DB*` 三项；`gen-env.py --check --test-only` 通过（105 keys、24 non-empty secrets）；原 20 项秘密基线摘要不变；未输出/写入任何密钥。
  - **未改动共享 `cm_dev`**：18 个常驻容器保持运行；`cm_dev` postgres 未重跑新版 init（未创建 `cm_outbox_publisher` 角色）、业务库未应用迁移 `0007`；`cm_dev` compose config 校验通过；`MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0` 保持。
- **验证**：
  1. `D:/conda3/envs/commercemind/python.exe scripts/doctor.py --target core --json` → exit 0；4 项必检 PASS。证据：`.harness/runs/20261221-221721-m2-02/doctor.json`、`doctor.exit`。
  2. `D:/conda3/envs/commercemind/python.exe scripts/verify.py --task M2-02 --run-id 20261221-221721-m2-02` → exit 0；**366/366 通过**（321 单元 + 45 集成；0 失败/0 跳过；耗时 382.5s）。首轮 `--run-id 20261221-220521-m2-02` 在默认 300s 超时被杀（362/366，无失败断言），为 M2-02 显式设 600s 后完整重跑通过。证据：`.harness/runs/20261221-221721-m2-02/report.md`、`report.json`、`junit.xml`、`pytest-output.txt`、`commands.log`。
  3. `D:/conda3/envs/commercemind/python.exe scripts/verify.py --fault F10 --run-id 20261221-222405-f10` → exit 0；**1/1 通过**（52.766s）。证据：`.harness/runs/20261221-222405-f10/report.md`、`report.json`、`junit.xml`、`pytest-output.txt`、`commands.log`。
  4. 定向验证：`pytest tests/unit/test_outbox.py -q` → 23/23；`CMH_TEST_STACK=1 CMH_TEST_KAFKA=1 pytest tests/integration/test_m2_02_outbox_kafka.py -q` → 6/6；`python scripts/outbox_publisher.py --help` 正常；`bash -n infra/scripts/verify.sh`、`gen-env.py --check --test-only`、`docker compose config --quiet`（cm_dev）均通过；`pip check` 无冲突。
- **证据**：`.harness/runs/20261221-221721-m2-02/`、`.harness/runs/20261221-222405-f10/`；`backend/app/infrastructure/outbox.py`、`backend/app/infrastructure/kafka.py`、`backend/migrations/versions/0007_events_outbox.py`、`backend/app/commerce/catalog.py`、`scripts/outbox_publisher.py`、`tests/unit/test_outbox.py`、`tests/integration/test_m2_02_outbox_kafka.py`；`infra/init/postgres/init-postgres.sh`、`deploy/compose.test.yaml`、`scripts/teststack.py`。
- **遗留与风险 / 未执行项**：
  - Inbox、jobs、Celery Worker/Beat、任务幂等/租约/补偿与死信重放仍属 `M2-03`（A23、F11、F12）；当前消费者仅提供手动提交适配器，handler 异常后需重启消费者（无自动 backoff/DLQ），业务 Inbox/去重在 M2-03 落地。
  - Outbox 为 at-least-once：若 Kafka ack 后、`published_at` 更新前进程崩溃会重复投递，需 M2-03 消费者按 `event_id` 去重；本轮已验证 lease 过期回收与失败保留，但未做多发布器高并发竞争、大量积压、长时间停机/长稳压测。
  - 业务消费者、缓存失效与版本就绪（product/inventory/knowledge 下游索引、cache invalidation）在 `M2-04/M3/M4-05`；`scripts/outbox_publisher.py` 尚未作为 Compose 长驻服务部署。
  - Kafka 仅验证单节点 KRaft 隔离 broker（RF1、PLAINTEXT、无认证）；未验证集群高可用/安全认证/外部网络；`cm_dev` 未应用 0007 与角色（需维护窗口），`INF-01` 既有待验证项保留。
- **下一步**：`M2-03`（Inbox、jobs、Celery 与补偿；A23、F11/F12）前置 M2-02 已满足；随后 `M2-04`（依赖 M2-03、M0-05；F10/F12）；`M3-01`、`M4-01` 可并行。复验命令：
  `D:/conda3/envs/commercemind/python.exe scripts/verify.py --task M2-02`
  `D:/conda3/envs/commercemind/python.exe scripts/verify.py --fault F10`

## 2026-12-22 10:35 (GMT+8) — M2-03 / 20261222-102938-m2-03

- **任务与轮次**：`M2-03` Inbox、jobs、Celery 与补偿 / `20261222-102938-m2-03` / 2026-12-22 10:29:38 +08:00
- **前置复核**：`INF-01`、`M0-01`、`M0-02`、`M0-03`、`M0-04`、`M0-05`、`M1-01`、`M1-02`、`M1-03`、`M1-04`、`M1-06`、`M2-01`、`M2-02`、`M4-07`、`M4-04` 均为 passed；开工后先成功推送此前本地提交，`origin/main=9363075`。未重置/重启共享 `cm_dev` 或数据卷，未改动 `cm_mvp`。
- **状态**：`passed`
- **实际修改**：
  - 新增迁移 `0008_workers_inbox_jobs.py`：`workers.inbox`（consumer_group+event_id 唯一）、`jobs`（tenant/entity/source_version/target/operation 唯一、执行版本、租约、尝试/上限）、`progress`（按目标连续版本）、`product_tombstones`、两个独立目标表 `target_search_docs`/`target_milvus_vectors`；全部启用强制 RLS。独立角色 `cm_job_runner`（无超级/建库/建角色/BYPASSRLS），仅具必要 schema/表权限；业务角色只追加 Inbox/jobs、写墓碑和读 progress。
  - 新增 `backend/app/workers/jobs.py`：Inbox 去重与 jobs 落库同事务；product.updated 生成 search_docs 与 milvus_vectors 两项工作，product.deleted 生成 delete；claim 递增 execution_version 与 attempts，失败有界重试、耗尽 dead；仅匹配 execution_version 才可完成；写前检查租户有效、当前商品版本与墓碑，条件版本写入防止旧结果覆盖；写后崩溃重派先核对目标版本并补记；连续进度仅在无缺口时推进；提供 scan 重派、dead replay。
  - 新增 `backend/app/workers/celery_app.py` 与 `consumer.py`：真实 Celery（Redis 逻辑 DB2，独立于缓存 DB0）、单任务有界执行、Beat 周期扫描配置；Kafka→Inbox/jobs 落库后提交 offset，dispatch 失败不回滚已提交 jobs 并留给重派。
  - 配置/依赖：`JOB_RUNNER_DB_*`、租约/重试/队列设置；锁定 `celery==5.5.3`。Infra init 幂等创建 `cm_job_runner`；本地 `.env`/`.env.test` 追加独立随机 `JOB_RUNNER_DB_PASSWORD`（未输出；25 项 dev/test 秘密均不同）；teststack 支持 `stop-redis/start-redis`。
  - 测试：`tests/unit/test_workers.py`（4 项）；`tests/integration/test_m2_03_workers.py`（2 项，真实 Redis + 真实 Celery Worker 子进程，含 write 后 `os._exit(91)`、租约重派、新版本、F11 停 Redis、F12 删除墓碑与旧版本重放）；`scripts/verify.py` 新增 M2-03、F11、F12 映射。
- **验证**：
  1. `doctor.py --target core --json` → exit 0；4/4 PASS。证据 `.harness/runs/20261222-102938-m2-03/doctor.json`、`doctor.exit`。
  2. `verify.py --task M2-03 --run-id 20261222-102938-m2-03` → exit 0；**372/372 通过**（0 失败/0 跳过，约 217.0s）。证据 `.harness/runs/20261222-102938-m2-03/`。
  3. `verify.py --fault F11 --run-id 20261222-103300-f11` → exit 0；**2/2 通过**（约 48.4s）。
  4. `verify.py --fault F12 --run-id 20261222-103500-f12` → exit 0；**1/1 通过**（约 39.2s）。
- **边界与遗留**：两个目标为独立测试目标表，真实 ES/Milvus 与 A23 真实索引复验在 M3-06；Celery Beat/Flower/Kafka 消费者常驻服务尚未部署，Beat 扫描函数与周期配置已提供；死信仅有状态与 replay 函数，无管理 API；未验证多 Worker 高并发/长稳压测/集群高可用；共享 `cm_dev` 未应用 0008；冻结 `MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0`；测试栈已停止且卷保留。
- **下一步**：`M2-04`（商品版本与静态缓存，依赖 M2-03、M0-05；F10/F12）复验：`verify.py --task M2-03`、`--fault F11`、`--fault F12`。

## 2026-12-22 10:47 (GMT+8) — M2-04 / 20261222-104019-m2-04

- **任务与轮次**：`M2-04` 商品版本与静态缓存（验收：旧回填不能污染新键，涨价缺货立即生效）/ `20261222-104019-m2-04` / 2026-12-22 10:40:19 +08:00
- **前置复核**：`M2-03` 与 `M0-05` 均已 passed；开工前 `origin/main=6431226` 已推送成功；未改共享 `cm_dev` 与数据卷，未改 `cm_mvp`。
- **状态**：`passed`
- **实际修改**：
  - `backend/app/commerce/product_cache.py`：`ProductDetailCache` 版本化商品静态详情缓存；键 `build_product_static_key(env,tenant,kind,version,scope={sku_id})`，TTL=600s；静态载荷仅含 version/sku_id/title/category/currency/memory_gb/attributes。每次读取先主库校验有效成员/租户/用户并取实时价格、库存、状态、版本；Redis 仅提供静态字段，响应覆写实时字段；加载前后重读权威版本，版本变化重试并最终返回最新；撤权拒绝优先于缓存命中；载荷严格校验（字段/类型/版本）失败视为 miss 并回源覆盖。
  - `backend/app/commerce/catalog.py`：新增 `DeleteResult` 与 `delete_product`（运营/租户管理员权；同事务将商品置 inactive、递增版本、写 `workers.product_tombstones`、写单条 `product.deleted` Outbox；重复删除幂等返回原版本且不新增事件）；`get_product`/`search_products` 均排除墓碑；新增 `ProductDetailCache` 导出。
  - `backend/app/infrastructure/cache.py`：`get_or_load` 支持可选 `validate` 回调，命中但载荷无效按 MISS 统计并回源重写。
  - `backend/app/main.py`：lifespan 将 `ProductDetailCache` 绑定到 `app.state.product_detail_cache`，复用共享缓存连接池。
  - 测试：`tests/unit/test_product_cache.py`（2 项）；`tests/integration/test_m2_04_product_static_cache.py`（4 项，真实隔离 PostgreSQL + 真实 Redis）：实时价格/库存覆盖与版本键、TTL、损坏载荷修复；延迟旧回填只写旧键、当前键保持新值且旧请求也返回最新；撤权即使缓存命中仍拒绝且不增加命中；重复删除墓碑/单事件/旧键不可达/购买校验拒绝。`scripts/verify.py` 新增 M2-04 映射并将 M2-04 F12 删除缓存测试加入 F12（2 项）；F10 沿用真实 Kafka 故障回归。
- **验证**：
  1. `doctor.py --target core --json` → exit 0，4/4 PASS（`.harness/runs/20261222-104019-m2-04/doctor.json`）。
  2. `verify.py --task M2-04 --run-id 20261222-104019-m2-04` → exit 0；**378/378 通过**（0 失败/0 跳过，耗时约 223.8s）。
  3. `verify.py --fault F10 --run-id 20261222-104400-f10` → exit 0；**1/1 通过**（耗时约 35.6s）。
  4. `verify.py --fault F12 --run-id 20261222-104500-f12` → exit 0；**2/2 通过**（耗时约 42.4s）。
- **边界与遗留**：仅商品静态详情；搜索候选缓存、公开 FAQ、向量复用、目录/索引就绪判断留给 M3-06/M4-05；未接真实 ES/Milvus、Kafka 消费者常驻服务；未验证跨进程/高并发/Redis 集群高可用；共享 `cm_dev` 未应用新代码与 0008；`MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0` 保持；测试栈已停止且卷保留。
- **下一步**：按依赖顺序 `M3-02`（BGE-M3 与 Milvus，依赖 M2-03）或 `M3-01`/`M4-01`；复验：`verify.py --task M2-04`、`--fault F10`、`--fault F12`。

## 2026-12-22 10:57 (GMT+8) — M3-01 / 20261222-105110-m3-01

- **任务与轮次**：`M3-01` ES 型号与关键词召回（型号优先、硬条件回表、合法空集独立处理）/ `20261222-105110-m3-01` / 2026-12-22 10:51:10 +08:00
- **前置复核**：`M2-01` 已 passed，另 `M2-04` 等均已 passed；开工时 `origin/main=6431226`，M2-04 已推送；未改共享 `cm_dev`、数据卷或 `cm_mvp`。
- **状态**：`passed`
- **实际修改**：
  - 新增 `backend/app/search/model.py`：确定性型号抽取与规范化（`X1 Carbon`、`ThinkPad X1 Carbon`、`S14-A`），排除 `16GB/1TB` 等规格值与纯数字预算；LIKE 转义。
  - 新增 `backend/app/search/elastic.py`：`ElasticProductSearch` 使用受限 `cm_search` 账号通过 HTTP 调用真实 Elasticsearch；`ensure_index` 创建严格映射（`dynamic: strict`），`index_product` 写租户/SKU/型号/关键词字段；`build_search_query` 按租户/状态/类目/价格/内存/库存前置过滤并对精确 model term 加权；搜索结果按 SKU 回表 PostgreSQL 复核硬条件与可见性，过期候选剔除；ES 漏召时用有界参数化 SQL 补齐并标记 `es+sql_supplement`；ES 不可用按有界 SQL fallback 并标记 `degraded=True`；健康空集 `source=es, degraded=False, reason=no_match` 独立区分。
  - `backend/app/commerce/catalog.py`：新增 `authorize_search`、`fetch_search_candidates`；`search_products` 支持 `query`（标题/型号/SKU 参数化 ILIKE）与 `exact_model` 精确过滤，保留 1s 超时和 LIMIT≤50。
  - `backend/app/core/config.py`：新增 `ES_APP_USER`/`ES_APP_PASSWORD`/`SEARCH_INDEX`/超时/候选数等校验，禁止使用 `elastic` 管理员账号与非法 `cm-*` 索引。
  - `backend/app/main.py`：lifespan 绑定 `app.state.product_search` 并在关闭时释放。
  - 测试栈：`deploy/compose.test.yaml` 为 `cmh_local` 的 Elasticsearch 发布 127.0.0.1:19200；`scripts/teststack.py`/`conftest.py` 支持 `--with-es`/`CMH_TEST_ES=1`，启动真实 `elasticsearch` 与幂等 `elasticsearch-init`。
  - 测试：`tests/unit/test_search.py`（9 项）；`tests/integration/test_m3_01_es_recall.py`（3 项，真实隔离 PostgreSQL + 真实 ES 8.17.3 + 受限账号）：型号优先/租户隔离/撤权拒绝；过期索引价格/库存变化经回表剔除、真实空闲查询合法空集独立；价格下降索引漏召由 SQL 补回、死端口 SQL fallback 区分；`scripts/verify.py` 新增 M3-01 映射。
- **验证**：
  1. `doctor.py --target core --json` → exit 0，4/4 PASS（`.harness/runs/20261222-105110-m3-01/doctor.json`）。
  2. `verify.py --task M3-01 --run-id 20261222-105110-m3-01` → exit 0；**390/390 通过**（0 失败/0 跳过，耗时约 258.3s；真实 ES 集成已执行）。
- **边界与遗留**：真实 ES 仅单节点 `cmh_local` 8.17.3，未验证集群高可用、认证轮换、性能或真实压测；尚未实现 BGE-M3 与 Milvus 双路 RRF（M3-02/M3-03）、候选缓存/知识/图谱召回；真实 ES 消费者自动同步未接入本轮，索引由测试/服务显式写入；`cm_dev` 未改动。`MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0` 保持；隔离 ES 已停止、数据卷保留。
- **下一步**：按依赖推进 `M3-02`（BGE-M3 与 Milvus，F04）；复验：`verify.py --task M3-01`。

## 2026-12-22 11:12 (GMT+8) — M4-01 / 20261222-110258-m4-01

- **任务与轮次**：`M4-01` 模型网关、预算与费用账本（验收：模拟主备超时，预留、未知费和重复结算分离；A09、A22）/ `20261222-110258-m4-01` / 2026-12-22 11:02:58 +08:00
- **前置复核**：`M1-06`、`M3-01` 已 passed；开工时 `origin/main=6431226`，本地 M3-01 提交待网络恢复推送（已多次重试，代理 502）。未改共享 `cm_dev`、数据卷或 `cm_mvp`。
- **状态**：`passed`
- **实际修改**：
  - 新增迁移 `0009_model_ledger.py`：`model.rate_cards`（provider/model/币种/生效窗口/输入-缓存读取-输出每百万分费率/模拟标志，种子 `fixture-primary/cm-primary-v1`、`fixture-backup/cm-backup-v1` 模拟费率）、`model.run_budgets`（租户 RLS、check settled+reserved≤limit）、`model.reservations`（每 attempt 预留/实际、状态 RESERVED/UNKNOWN/SETTLED/RELEASED、费率快照、租户 RLS）、`model.settlement_receipts`（attempt+usage 摘要唯一）、`model.reconciliation_conflicts`；最小权限授予 `cm_app` 仅需 DML，`rate_cards` 只读。
  - 新增 `backend/app/model_gateway/rates.py`：`TokenUsage` 严格整数校验、cached_read≤input、总输入/普通输入/缓存读取保留、成本按整数分向上取整一次计算，最坏预留覆盖全量输入+最大输出。
  - 新增 `backend/app/model_gateway/ledger.py`：`ModelLedger` 原子运行预算、行锁预留、结算、标记未知、释放（仅 RESERVED 且有证据）、重复相同 usage 幂等零增量、不同 usage/迟于释放/超限分别记录冲突并拒绝扣款，保持预留直到迟到期用量可结算；预算/attempt 归属校验与租户 RLS。
  - 新增 `backend/app/model_gateway/gateway.py`：`ModelGateway` 每 attempt 新 attempt_id + 同 run_id，付费 provider 在 fixture/未授权时于预留前拒绝；`LocalConcurrencyGate` 进程内 global/tenant/user 槽位；主备调用、总/单次超时、429 未派发释放预留并切备用、超时/派发后异常标记 UNKNOWN 保留预留；仅确认上游停止可释放用户并发位，未确认停止则保留并发位且禁止备用；缺 usage 标记 UNKNOWN；成功 usage 一次结算。
  - `backend/app/core/config.py`：新增 LLM 限额/密钥字段校验（fixture/live、global≥tenant≥user）。
  - 测试：`tests/unit/test_model_gateway.py`（5 项）；`tests/integration/test_m4_01_model_gateway.py`（6 项，真实隔离 PostgreSQL 0009）：A09 12000 输入含 9000 缓存读取（普通 3000、75%）结算 11 分、重复零增量、冲突不扣款并记录；A22 超时 UNKNOWN→备用成功、迟到期用量两次只结算一次；F01 429 释放+备用成功+主恢复；A22 停止未确认保留并发位并禁备用；余额不足禁止备用；F25 两个网关实例并发竞争预算，先到预留后后到 BudgetExceeded 不发调用，重复回执零增量。`scripts/verify.py` 新增 M4-01、F01、F25 映射。
- **验证**：
  1. `doctor.py --target core --json` → exit 0，4/4 PASS。
  2. `verify.py --task M4-01 --run-id 20261222-110258-m4-01` → exit 0；**401/401 通过**（0 失败/0 跳过，耗时约 275.5s）。
  3. `verify.py --fault F01 --run-id 20261222-110800-f01` → **2/2 通过**。
  4. `verify.py --fault F25 --run-id 20261222-110900-f25` → **2/2 通过**。
- **边界与遗留**：无真实供应商 HTTP 适配器/真实付费调用，全为 fixture 费率与桩 provider；跨进程数据库并发配额、默认 5 分钟对账扫描、未知满 24 小时人工流程留给 M5-03；模型网关尚未接入图执行（M4-02）；未做真实高并发压测；测试栈已停止且卷保留；共享 `cm_dev` 未应用 0009。
- **下一步**：`M3-02`（BGE-M3 与 Milvus，F04）或 `M5-03` 等依赖已满足项；复验：`verify.py --task M4-01`、`--fault F01`、`--fault F25`。

## 2026-12-23 09:45 (GMT+8) — M3-02 / 20261223-093539-m3-02

- **任务与轮次**：`M3-02` BGE-M3 与 Milvus（真实 1024 维查询、超时退化、隔离实测 GPU 指标；F04）/ `20261223-093539-m3-02` / 2026-12-23 09:35:39 +08:00
- **前置复核**：`M2-03`、`M3-01`、`M4-01` 均 passed；开工前 `main=origin/main=2d0b195` 已推送。Docker 恢复（Server 29.7.2）后启动隔离 `cmh_local` etcd+MinIO+Milvus；未改动共享 `cm_dev` 数据卷/数据库。
- **状态**：`passed`
- **实际修改**：
  - 新增 `backend/app/rag/bge_m3.py`：BGE-M3 本地加载（本地权重 `embedding/bge-m3`，CUDA+FP16，CPU fallback 仅非验收）、单锁在线/离线推理、batch≤8、max_length≤512、L2 归一化、OOM 类型化并清缓存、GPU 峰值/保留/总量/加载/推理指标。
  - 新增 `model-service/server.py`：独立 GPU 进程 stdlib HTTP 服务（不依赖 API 应用/torch 以外的 Web 框架），`/health`、`/metrics`、`/embed`，显式校验批量/长度/载荷，不记录原始文本或秘密；`model-service/requirements.txt` 记录 CUDA 运行环境依赖。
  - 新增 `backend/app/rag/embedding.py`：远程 Embedding HTTP 客户端（校验 1024 维/有限/非零归一化向量、超时/503 OOM/不可用异常映射）、`EmbeddingGuard` 在中断时跳过向量查询、暂停批量并保留未处理项，探测成功后续跑积压。
  - 新增 `backend/app/rag/milvus.py`：`MilvusVectorStore` 真实 Milvus 2.6.27 客户端，严格 1024 维校验、版本化实体 ID、tenant_id 过滤、COSINE HNSW 索引、to_thread + 有界超时、删除/清理 collection；`VectorSearchService` 主库先鉴权，Embedding/Milvus 超时或不可用返回 `degraded=True` 与原因不抛上层。
  - `backend/app/core/config.py`/`main.py`：新增 EMBED_*/MILVUS_* 配置校验并在 lifespan 挂载 embedding client/guard/vector store，关闭时释放。
  - Infra 测试栈：`deploy/compose.test.yaml` 发布 `cmh_local` Milvus 到 127.0.0.1:19530；`scripts/teststack.py`/`conftest.py` 支持 `--with-milvus`/`CMH_TEST_MILVUS=1`，启动/停止 etcd、MinIO、Milvus 并保留卷。
  - 测试：`tests/unit/test_rag.py`（7 项：向量校验、HTTP 合约与超时/OOM、批处理暂停/探测/续跑、后端 OOM 清缓存、向量服务降级、Milvus 过滤/超时）；`tests/integration/test_m3_02_bge_real.py`（真实独立 GPU 进程：1024 维、query 单条、batch8、归一化、语义相似度、GPU 指标）；`tests/integration/test_m3_02_milvus_real.py`（真实隔离 Milvus：1024 维 COSINE HNSW 排序、租户过滤、删除隔离、超时/校验降级）；`scripts/verify.py` 新增 M3-02 与 F04 映射。
  - 依赖：API 环境记录 `pymilvus==2.5.10`/`pandas==3.1.2`；独立 GPU 进程运行环境使用已有 CUDA 12.6 Python 3.12 环境（`machine_learn`，torch 2.6.0+cu126、transformers 4.49.0），API 主环境不导入 torch。
- **验证**：
  1. `doctor.py --target core --json` → exit 0，4/4 PASS。
  2. `verify.py --task M3-02 --run-id 20261223-093539-m3-02` → exit 0；**411/411 通过**（0 失败/0 跳过，耗时约 292.5s；含真实 GPU 服务与真实 Milvus 测试）。
  3. `verify.py --fault F04 --run-id 20261223-093800-f04` → exit 0；**3/3 通过**（约 3.5s，受控 OOM 替身，未实际耗尽显存）。
  4. 真实 GPU 指标重采（`gpu-metrics.txt`）：device=NVIDIA GeForce RTX 4070 Laptop GPU；torch=2.6.0+cu126；load_ms=18011.6；query_ms=252.3；batch8_ms=16.6；max_allocated_mb=1095.67；max_reserved_mb=1112.0；total_mb=8187.5；语义相似度同题 0.7395 > 鼠标 0.4660。
- **边界与遗留**：尚未实现双路 RRF/ES+Milvus 融合、Neo4j 按需图谱、候选 SQL 补查（M3-03）；向量缓存/复用与真实双目标 Worker 补偿（M3-06）；真实索引消费者未写入 Milvus；向量未接入聊天路径；未做 GPU 并发压测/多卡；F04 为受控 OOM 替身；隔离测试栈已停止且卷保留；共享 `cm_dev` 未改动。
- **下一步**：`M3-03`（双路 RRF、按需 Neo4j、候选补查；A07、F05）前置 M3-01+M3-02 已满足。复验：`verify.py --task M3-02`、`--fault F04`。

## 2026-12-23 10:00 (GMT+8) — M3-03 / 20261223-095024-m3-03

- **任务与轮次**：`M3-03` 双路 RRF、按需 Neo4j、候选补查（A07、F05；普通搜索零图调用、兼容性证据不足不承诺）/ `20261223-095024-m3-03` / 2026-12-23 09:50:24 +08:00
- **前置复核**：`M3-01`、`M3-02` 均 passed，`main=origin/main=e653556`；Docker 已恢复，新增隔离 `cmh_local` Neo4j 支持并启动真实 etcd+MinIO+Milvus+Neo4j；未改共享 `cm_dev` 数据卷/数据库。
- **状态**：`passed`
- **实际修改**：
  - 新增 `backend/app/rag/graph.py`：`Neo4jGraphStore` 异步驱动（neo4j==5.28.1），按租户参数隔离，`upsert_entity`/`upsert_relation`/`clear_tenant`，`check_compatibility` 最多两跳且仅接受本租户 `approved=true` 关系；无证据/关系未审核返回 UNKNOWN，超时/不可用返回 UNKNOWN + degraded，不泄漏凭据。
  - 新增 `backend/app/rag/retrieval.py`：`HybridSearchService`；ES 与 BGE→Milvus 并行各取50，双路可用按 RRF `1/(60+名次)` 融合、同分精确型号优先再稳定 SKU；单路保持原序；双路失效有界 SQL 回退；候选最多30批量回表核验价格/库存/可见性/规格/版本，目标5不足时有界 SQL 补查（含价格下降漏召）；`degraded`/`exhaustive` 明确区分，失败不宣称全店无货；仅显式 `compatibility_pair` 时校验引用可见后按需查图，普通搜索不调用 Neo4j，图谱仅作证据不参与商品承诺。`reciprocal_rank_fusion` 纯函数。`EmbeddingGuard.note_failure` 供路由超时标记暂停。
  - `backend/app/rag/milvus.py`：collection 冷启动/加载超时提升到至少10s，检索仍保有界 timeout。
  - 配置/接线/依赖：`NEO4J_*`、`RETRIEVAL_*` 配置与限额顺序校验；main 挂载 graph_store 并关闭；锁定 neo4j==5.28.1、pytz==2026.6。
  - Infra：`deploy/compose.test.yaml` 为 `cmh_local` 发布 Neo4j Bolt 17687/Browser 17474；`scripts/teststack.py`/conftest 支持 `--with-graph`/`CMH_TEST_GRAPH=1`。
  - 测试：`tests/unit/test_hybrid_retrieval.py`（6 项：RRF 公式/平局精确型号、8 组合 F05、隐身引用零图、证据不足不承诺、价格下降 SQL 补查、单路顺序与超时降级）；`tests/integration/test_m3_03_hybrid_real.py`（2 项，真实 PostgreSQL+ES+Milvus+Neo4j+BGE GPU：A07 双路 RRF、普通零图、两跳/不兼容/未审核/隐身引用、图谱断开降级、价格下降漏召补查；F05 真实栈三路 8 组合普通与兼容请求、租户与预算断言）；`scripts/verify.py` 新增 M3-03、F05 映射。
- **验证**：
  1. `doctor.py --target core --json` → exit 0，4/4 PASS。
  2. `verify.py --task M3-03 --run-id 20261223-095024-m3-03` → exit 0；**419/419 通过**（0 失败/0 跳过，耗时约 370.0s）。
  3. `verify.py --fault F05 --run-id 20261223-095700-f05` → exit 0；**3/3 通过**（约 71.9s，真实栈 8 组合 + 单元组合）。
- **边界与遗留**：未实现知识切片/发布/引用（M3-04）与 F20；未实现向量复用/候选缓存/真实双目标 Worker 恢复（M3-06）；精排默认关闭；本轮只读检索服务未接入聊天工具主图（M4-02）；未做 M3-05 大规模质量评估与负载压测；F05 按适配器注入关闭三路而非真实网络故障；隔离测试栈已停止且卷保留；共享 `cm_dev` 未改动。
- **下一步**：`M3-04`（知识切片、发布、引用；F20）前置 M3-03 已满足。复验：`verify.py --task M3-03`、`--fault F05`。

## 2026-12-23 12:05 (GMT+8) — M3-04 / 20261223-120500-m3-04

- **任务与轮次**：`M3-04` 知识切片、发布、引用（验收：过期撤回立即不可引用，索引滞后时不推荐旧政策；F20）/ `20261223-120500-m3-04` / 2026-12-23 12:05:00 +08:00
- **前置复核**：`M3-03` 已 passed；开工时 `main=origin/main=9e258b5`。未改共享 `cm_dev`、数据卷或 `cm_mvp`；隔离 `cmh_local` 仅使用既有测试卷并在验收结束后停止（数据卷保留）。
- **状态**：`passed`
- **实际修改**：
  - 新增迁移 `0010_knowledge.py`：`knowledge.documents`（草稿/发布/撤回，当前版本号，撤回时间）、`knowledge.document_versions`（不可变版本、原件 MinIO key、SHA-256、内容类型/字节数、公开或内部可见性、类目/SKU/地区/渠道适用范围、生效起止、发布人）、`knowledge.chunks`（chunk_id、文档版本、序号、页码、标题、正文、嵌入文本、≤512 token 计数）；三表强制 RLS（cm_app 租户策略、cm_job_runner 只读租户策略），cm_app 仅所需 DML，无 DELETE。
  - 新增 `backend/app/knowledge/chunking.py`：保守 token 估算、UTF-8 文本/Markdown 校验、按分页符与 Markdown 标题分节、450 token 上限与 60 token 重叠、页码/标题元数据、嵌入前缀（标题+小节）截断保证 ≤512 token。
  - 新增 `backend/app/knowledge/storage.py`：`S3DocumentStore` 以受限 `cm-docs` 账号、SigV4 路径式请求读写 `cm-documents` 原始文档；严格校验不可变版本化对象 key，错误不泄漏凭据；`get`/`put` 类型化错误。
  - 新增 `backend/app/knowledge/service.py`：`KnowledgeService` 草稿创建、发布（operator/tenant_admin 限权；MinIO 存原件；插入不可变版本与切片；递增当前版本；同事务写入 `knowledge.published` Outbox 与 `search_docs`/`milvus_vectors` 两个 upsert 作业并返回发布版本与作业号）、幂等撤回（新版本号、`knowledge.withdrawn`、两个 delete 作业）、当前发布版本切片读取；权威回表核验按租户/当前版本/生效窗口/适用范围/可见性过滤并按查询维度严格匹配；有界 SQL 补查（参数化、1s statement_timeout、LIMIT≤50）；`fetch_valid_chunks` 与 `search_valid_chunks`。
  - 新增 `backend/app/knowledge/index.py`：`KnowledgeIndexer` 将当前发布版本切片写入真实 ES 知识索引与 Milvus 知识集合；嵌入暂停时已索引 BM25 切片并保留未处理向量计数，不丢任务。
  - 新增 `backend/app/knowledge/retrieval.py`：`KnowledgeRetrievalService` 并行 ES BM25 与 BGE-M3→Milvus（各最多 50），按 `chunk_id` RRF `1/(60+rank)` 融合；候选 ≤30 逐条权威回表，过期/撤回/旧版本/越权切片剔除；不足时用有界 SQL 补查并标记 `+sql_supplement`；三路皆失效走 SQL fallback 标记 `degraded/exhaustive=False`；无有效证据返回 `handoff=True, handoff_reason="no_evidence"`；提供 `verify_citation` 供结果校验复用。consumer 仅公开切片，support/operator/tenant_admin 可检索内部切片。
  - 扩展 `backend/app/rag/milvus.py`：知识切片独立 collection 的版本化写入与带 `entity_type="knowledge_chunk"` 过滤的检索；`backend/app/search/elastic.py`：独立严格映射知识索引（`cm-knowledge-v1`）的写入、按租户与可见性过滤的 BM25 召回；`backend/app/search/__init__.py` 导出。
  - 扩展 `backend/app/workers/jobs.py`：`knowledge.*` 事件映射双目标作业；知识作业执行前核对文档发布状态、当前版本与源版本，快照切片数量后按版本条件写入目标表。
  - 扩展 `backend/app/core/config.py`：`DOCS_S3_*`、`KNOWLEDGE_*` 配置校验（独立 ES 索引/独立 Milvus 集合、切片重叠小于上限、目标≤核验上限、bucket/endpoint 校验）；`backend/app/main.py` 生命周期挂载知识存储/服务/索引器/检索服务并关闭。
  - 测试：`tests/unit/test_knowledge.py`（7 项：切片分页/标题/重叠/512 上限与非法输入、SigV4 PUT/GET 与 404/403/非法 key、RRF/回表/补查/可见性/单路/三路降级、F20 替身过期/新版本引用、索引器部分向量暂停与续跑、知识事件双目标）；`tests/integration/test_m3_04_knowledge_real.py`（2 项，真实隔离 PostgreSQL+MinIO+ES+Milvus+BGE-M3 GPU：发布/切片/MinIO 原件/Outbox/双作业/索引引用/租户与适用范围隔离/内部可见性/撤权；F20 过期与撤回未同步立即剔除并转人工、新版本索引滞后 SQL 返回新版、新索引发布后引用正确版本）；`scripts/verify.py` 新增 M3-04 与 F20 映射。
- **验证**：
  1. `doctor.py --target core --json` → exit 0，4/4 PASS（`.harness/runs/20261223-120500-m3-04/doctor.json`）。
  2. `verify.py --task M3-04 --run-id 20261223-120500-m3-04` → exit 0；**428/428 通过**（0 失败/0 跳过，耗时约 413.4s）。
  3. `verify.py --fault F20 --run-id 20261223-120000-f20` → exit 0；**2/2 通过**（约 59.7s）。
- **边界与遗留**：知识原件仅支持 UTF-8 文本/Markdown，未解析 PDF/Office；知识索引由显式索引器写入，未接入常驻 Kafka 消费者自动同步（真实双目标 Worker 恢复归 M3-06）；`workers.target_*` 对知识作业仅记录切片数量清单；未实现 M4-05 公开精确 FAQ 缓存/私有问句禁用、M4-02 聊天主图工具接入与引用校验、M3-05 质量评估/压测；共享 `cm_dev` 未应用 0010 迁移；F20 未验证真实网络分区；隔离测试栈已停止、卷保留。
- **下一步**：`M3-06`（短时向量复用与候选缓存；A08/A19/A23，F04/F07）或 `M4-02`（主图接入工具循环、模板与校验；A10，F02/F03/F17）前置均已满足。复验：`verify.py --task M3-04`、`--fault F20`。

## 2026-12-24 09:50 (GMT+8) — M3-06 / 20261224-093800-m3-06

- **任务与轮次**：`M3-06` 短时向量复用与候选缓存（验收：索引缺口、真实双目标 Worker 恢复、向量复用与条件变化重检索；A08/A19/A23，F04/F07）/ `20261224-093800-m3-06` / 2026-12-24 09:38:00 +08:00
- **前置复核**：`M3-03`、`M3-04` 已 passed；开工时 `main=origin/main=ade5a82`。Docker Desktop 由用户启动后恢复（Server 29.7.2）；未改共享 `cm_dev`、数据卷或 `cm_mvp`；隔离 `cmh_local` 验收后已停止、卷保留。
- **状态**：`passed`
- **实际修改**：
  - 新增迁移 `0011_retrieval_cache.py`：`catalog.scope_versions`（租户 + `all`/`category:<cat>` 范围当前目录版本）与 `catalog.scope_changes`（范围版本 -> 实体/实体版本/事件/所需目标数组 search_docs/milvus_vectors），强制 RLS；cm_app 读写、cm_job_runner 只读并新增 `catalog.inventory` 最小只读授权与租户策略。
  - `backend/app/commerce/catalog.py`：导入/更新/删除商品同事务推进受影响范围版本（`all`、新类目、跨类目旧类目）并写变更记录；价格/库存/内存/状态变更仅要求 `search_docs`，标题/类目/属性/创建/删除要求双目标；`authorize_search` 返回成员角色供授权范围入键。
  - 新增 `backend/app/search/readiness.py`：`ScopeVersionTracker` 在 `REPEATABLE READ` 一致快照中读取范围当前版本，对每个目标逐范围版本检查 jobs 是否成功（未要求该目标或已有同实体更新版本成功即视为满足），计算连续可查询版本与 `ready`；失败抛 `ReadinessUnavailable` 供调用方旁路缓存。
  - 新增 `backend/app/rag/vector_cache.py`：`QueryVectorCache` 同进程有界内存（≤256 会话、≤600s TTL、LRU 淘汰），键含租户/用户/会话，命中要求规范化语义文本指纹、嵌入模型与预处理版本一致；敏感查询正则与显式标记旁路；统计 hit/miss/store/evictions/bypass；支持清空。
  - 新增 `backend/app/search/candidate_cache.py`：`SearchCandidateCache` 复用 `AsyncRedisCache` SingleFlight/熔断/受限回源；键含环境、租户、查询、硬条件、排序、地区、语言、授权角色、目录范围版本、两目标连续版本、ES 索引/向量集合/模型/预处理版本；载荷严格校验且不缓存空集/降级/兼容查询/敏感查询；TTL≤180s。
  - `backend/app/infrastructure/cache.py`：`get_or_load` 新增 `allow_write` 回调，回填前重新核对初始版本快照与完整性，变化则放弃写入（旧请求只能写旧键）。
  - `backend/app/rag/retrieval.py`：`HybridSearchRequest` 增加 region/language/session_id/sensitive，`HybridSearchResult` 增加 cache_status/vector_cache_status/coverage_complete/catalog_version；向量路由先查会话向量缓存（命中不调用嵌入），检索条件变化仍重新执行 ES/Milvus 召回与回表；候选缓存就绪时先查共享缓存、命中后重新核验成员并回表取实时价格/库存/硬条件，缺失即回退实时检索；未就绪或无法证明完整性时旁路缓存、强制有界 SQL 补查并标记 `coverage_complete=False`；敏感/兼容/降级/空结果不写缓存；授权始终先查主库。
  - `backend/app/workers/real_targets.py` 与 `backend/app/workers/jobs.py`：新增 `INDEX_REAL_TARGETS=1` 真实 ES/Milvus 商品双目标执行（写前核对权威版本/墓碑，目标版本条件检查，写后验证可查询，崩溃重派核对已完成补记）；写入后用真实目标验证，旧版本作业与重试 `StaleVersion` 死信，不能覆盖新版本；`inventory.changed` 与仅价格/规格字段的 `product.updated` 只创建 `search_docs` 作业，旧事件缺 changed_fields 保持双目标兼容。
  - `backend/app/search/elastic.py`、`backend/app/rag/milvus.py`：新增真实目标查询/删除/存在性核对方法（ES 文档 get/delete；Milvus 版本化 ID fetch/list，供写后验证与条件拒绝）。
  - `backend/app/core/config.py`、`backend/app/main.py`、包导出：新增候选缓存 TTL、会话向量缓存上限/TTL、真实目标开关校验；生命周期挂载向量缓存/范围就绪/候选缓存与 `HybridSearchService`（共享缓存连接）。
  - 测试：`tests/unit/test_retrieval_cache.py`（6 项：向量缓存指纹/模型/TTL/界限/敏感/清理；候选键版本敏感性与载荷校验/allow_write；A08 向量复用与改预算重召回/改语义重算/撤权拒绝；候选命中实时价/未就绪旁路/回填快照变化放弃写/损坏回源；A19 缺口旁路与补查；F04 检索层嵌入暂停与探测恢复）；`tests/integration/test_m3_06_cache_vector_real.py`（5 项，真实隔离 PostgreSQL+Redis+ES+Milvus+BGE GPU+Celery Worker：A08 真实向量复用/候选缓存/敏感旁路/撤权；F07 真实 Redis 代理断开 8 并发合并回源/逐请求主库鉴权/恢复预热；A19 范围版本 13 缺口（search_docs 连续 12、vector 推进 14）期间旁路+SQL 补查不回填，补齐后 MISS→HIT 与 TTL；F04 真实检索路由嵌入中断暂停/探测恢复/向量复用；A23 真实双目标 Worker 写后崩溃重启、旧版本 StaleVersion、v2 双目标一致与旧重试不覆盖）；`scripts/verify.py` 新增 M3-06 映射并更新 F04/F07。
- **验证**：
  1. `doctor.py --target core --json` → exit 0，4/4 PASS（`.harness/runs/20261224-093800-m3-06/doctor.json`）。
  2. `verify.py --task M3-06 --run-id 20261224-093800-m3-06` → exit 0；**439/439 通过**（0 失败/0 跳过，耗时约 493.6s）。
  3. `verify.py --fault F04 --run-id 20261224-094500-f04` → exit 0；**5/5 通过**（约 53.7s）。
  4. `verify.py --fault F07 --run-id 20261224-094800-f07` → exit 0；**2/2 通过**（约 59.3s）。
- **边界与遗留**：真实 Worker 目标仅覆盖商品 upsert/版本冲突路径，商品删除真实目标与知识双目标真实 Worker 未单独实测；A23 未验证真实网络分区/跨节点恢复；F04 故障注入位于嵌入客户端边界，未实际耗尽显存；候选缓存跨进程共享 Redis 但范围快照/版本判断按单 API 进程请求执行；未实现 M3-05 质量评估/Reranker/GPU 资源保护、M4-02 主图工具循环、M4-05 公开精确 FAQ 与私有问句禁用；共享 `cm_dev` 未应用 0011 迁移；隔离测试栈已停止、卷保留。
- **下一步**：`M3-05`（检索评估与 GPU 资源保护；F06a/F21/F22）或 `M4-02`（同一主图接入有限工具循环、模板和校验；A10，F02/F03/F17）前置均已满足；`M4-05` 需先完成 `M4-02`。复验：`verify.py --task M3-06`、`--fault F04`、`--fault F07`。

## 2026-12-24 11:05 (GMT+8) — M4-02 / 20261224-110500-m4-02

- **任务与轮次**：`M4-02` 同一主图接入有限工具循环、模板和校验（验收：最小工具集、固定路径和局部循环，禁止错误 ID 与无依据政策；A10，F02/F03/F17）/ `20261224-110500-m4-02` / 2026-12-24 11:05:00 +08:00
- **前置复核**：`M3-04`、`M3-06`、`M4-01`、`M4-04` 均 passed；开工时 `main=origin/main=b2975e9`。Docker Desktop 运行正常；未改共享 `cm_dev`、数据卷或 `cm_mvp`；隔离 `cmh_local` 验收后已停止、卷保留。
- **状态**：`passed`
- **实际修改**：
  - 新增 `backend/app/agent/tools.py`：最小只读工具集 `search_products`、`check_compatibility`、`search_knowledge`；Pydantic `extra="forbid"` 参数模型与严格引用/SKU/类目校验；模型参数只能保持/收窄当前 `ShoppingContext` 硬条件（品类冲突/放宽库存/无法核实硬盘规格直接拒绝，预算与内存取更严值）；商品候选与知识引用逐条校验 `tenant_id`，异店记录触发脱敏安全事件并抛 `ToolSecurityError` 立即终止；兼容性核验前先做商品可见性检查，证据不足/服务不可用返回 `unknown` 且不承诺；知识工具透传权威检索结果与范围，提供 `verify_citation` 回表复核。
  - 新增 `backend/app/agent/model_loop.py`：`GatewayGuideModelClient` 每次模型调用经 M4-01 `ModelGateway`/账本预留与结算（运行预算幂等开启、预算/并发/停止未确认/不可用错误类型化返回，不发起付费调用）；`FixtureGuideProvider` 为 `MODEL_MODE=fixture` 提供确定性模拟 provider（`fixture-primary/cm-primary-v1`，simulated=true），支持基础商品/政策工具调用，默认不启用付费。
  - 新增 `backend/app/agent/tool_loop.py`：`ToolLoopController` 与严格输出协议（`call_tool` / `final` / `clarify`，单 JSON 对象、字段/长度/ID 格式校验）；每轮限制（ReAct≤4、模型调用≤6、工具≤8、检索≤3、输入 16000/输出 4096、单次模型 8192/1024、35s deadline、运行预算）；格式损坏最多一次有限修复，仍损坏记录 `malformed_output`；同工具同参重复调用不重复执行并记录 `duplicate_tool_call`；越权工具记录安全事件并终止；`final` 的候选 ID/引用只能来自本轮工具观测，虚构/重复 ID 与模型编造价格被剔除，价格/库存/标题/政策原文均由服务端回表渲染，政策引用逐条 `verify_citation` 后以审核原文模板引用，无有效证据显式转人工；停止/超预算/降级优先用已核验观测渲染商品模板，否则回退主图确定性规则抽取与商品模板；clarify 仅允许非事实型问题，否则模板化。
  - `backend/app/agent/graph.py`：同一主图新增 `model_tools` 节点与 `interpret -> model_tools -> finalize` 条件路由；复杂推荐/兼容/对比、未识别与政策请求进入工具循环，确定性字段补丁/参考批次仍走原固定路径；`GuideState` 增加 `tool_trace/stop_reason/model_calls/tool_calls/handoff`；可选注入模型客户端/工具注册表/混合检索/知识检索，默认（测试旧路径）保持原行为；缺失租户/用户/会话上下文在模型调用前写 `tenant_context_rejected` 安全事件并终止；新增规则/模板回退（保留当前目标、待答字段、硬盘不可核实与真实商品模板）；`finalize` 透传轨迹与终止原因。
  - `backend/app/model_gateway/gateway.py`：`ModelCallRequest` 增加可选 `prompt` 字段（兼容既有调用），供受限工具循环把系统提示/条件/工具观测传给 provider。
  - `backend/app/core/config.py`：新增 `TURN_MAX_INPUT_TOKENS`、`TURN_MAX_OUTPUT_TOKENS`、`TURN_MAX_LLM_CALLS`、`TURN_MAX_TOOL_CALLS`、`TURN_MAX_RETRIEVAL_CALLS`、`TURN_MAX_REACT_STEPS`、`TURN_DEADLINE_SEC`、`MODEL_CALL_MAX_INPUT_TOKENS`、`MODEL_CALL_MAX_OUTPUT_TOKENS`、`TURN_MODEL_BUDGET_MINOR` 校验（单次模型 Token 不得超过整轮）。
  - `backend/app/main.py`：fixture 模式下装配真实账本/模型网关/本地并发位/模拟 provider/`GatewayGuideModelClient` 与 `ToolLoopLimits`，把混合检索、知识检索/服务注入同一 `build_guide_graph`；live 模式下因无真实供应商适配器不启用模型工具循环（保持规则/模板路径）。`backend/app/agent/__init__.py` 导出新组件。
  - 测试：`tests/unit/test_tool_loop.py`（8 项：严格工具参数/硬条件收窄/异店候选与引用安全事件；A10 虚构 SKU 与编造价格剔除用权威价格模板；A10 错误政策引用回表拒绝并转人工、有效引用只引审核原文；F03 一次有限修复、两次损坏停止、重复工具终止不重跑；A10 越权工具/扩大硬条件/额外字段/检索与 ReAct 上限；A10 预算超限停止额外模型调用并用已核验观测模板；F02 模型不可用回退、clarify 安全、兼容模板不承诺；协议严格解析）；`tests/integration/test_m4_02_tool_loop_real.py`（5 项，真实隔离 PostgreSQL+模型账本/预留结算+真实商品库+真实主图：A10 虚构 SKU 剔除与账本两笔结算；A10 真实预算 24 分阻止第三次模型请求、provider 仅调用 2 次并模板回退真实 SKU；F02 全部模型断开释放预留、规则抽取与真实测试 SKU 卡片；F03 真实主图一次修复+重复工具终止、三笔结算；F17 缺失租户上下文零模型调用写 `tenant_context_rejected`，异店候选立即终止写 `foreign_candidate_detected` 且不进入模型/响应/批次）；`scripts/verify.py` 新增 M4-02、F02、F03 映射并扩展 F17，同时把 M4-04/M4-07 既有集成回归纳入 M4-02 任务验证。
- **验证**：
  1. `doctor.py --target core --json` → exit 0，4/4 PASS（`.harness/runs/20261224-110500-m4-02/doctor.json`）。
  2. `verify.py --task M4-02 --run-id 20261224-110500-m4-02` → exit 0；**462/462 通过**（0 失败/0 跳过，耗时约 925.7s，含既有真实检索/缓存/Worker/M4-04/M4-07 回归）。
  3. `verify.py --fault F02 --run-id 20261224-104500-f02` → exit 0；**2/2 通过**（约 40.9s）。
  4. `verify.py --fault F03 --run-id 20261224-105000-f03` → exit 0；**2/2 通过**（约 41.0s）。
  5. `verify.py --fault F17 --run-id 20261224-105500-f17` → exit 0；**4/4 通过**（约 56.4s）。
- **边界与遗留**：真实付费模型供应商适配器未接入，`MODEL_MODE=fixture` 下模拟 provider 经真实账本扣费/结算；`MODEL_MODE=live` 未启用工具循环（无真实供应商可用）；未验证真实模型耗时/费用/质量与长对话压力；M4-05 公开精确 FAQ 缓存、撤回/私有问句隔离与 F23a 未实现；仅商品/兼容/知识三类只读工具，订单/售后/写工具留 M6；工具循环为同一主图节点内局部循环（无 Supervisor/外部调度器）；共享 `cm_dev` 未改动；隔离测试栈已停止、卷保留。
- **下一步**：`M4-05`（公开精确 FAQ 与授权隔离；F20/F23a）或 `M3-05`（检索评估与 GPU 资源保护；F06a/F21/F22）前置均已满足。复验：`verify.py --task M4-02`、`--fault F02`、`--fault F03`、`--fault F17`。

## 2026-12-24 20:50 (GMT+8) — M4-05 / 20261224-205000-m4-05

- **任务与轮次**：`M4-05` 公开精确 FAQ 与授权隔离（验收：公开重复命中跳过生成，跨店、撤回与私有问句禁用；F20、F23a）/ `20261224-205000-m4-05` / 2026-12-24 20:50:00 +08:00
- **前置复核**：`M3-06`、`M4-02` 均 passed；开工时 `main=origin/main=28e32c6`。Docker Desktop 由用户启动后恢复（Server 29.7.2）；未改共享 `cm_dev`、数据卷或 `cm_mvp`；隔离 `cmh_local` 验收后已停止、卷保留。
- **状态**：`passed`
- **实际修改**：
  - `backend/migrations/versions/0012_public_faq.py`：新增 `knowledge.faq_entries`（每个 FAQ 绑定 `tenant_id + document_id + version + chunk_id`，含原问题、规范化问题、语言；唯一问题约束、强制 RLS、`cm_app` 仅 SELECT/INSERT、`cm_job_runner` 只读；`0011_retrieval_cache` → `0012_public_faq`）。
  - `backend/app/knowledge/faq_rules.py`：FAQ 问题规范化（NFKC/大小写/空白/首尾标点）、语言校验、私有问句识别（密码/验证码/手机号/身份证/银行卡/私聊/私信/我的订单/账号余额/订单号+标识等），发布 FAQ 校验（最多 20 条、禁止私有问题、禁止额外字段/重复问题、chunk_index 有界）。
  - `backend/app/knowledge/service.py`：`publish_document(..., faqs=...)` 在同事务写入不可变版本/切片/FAQ（`faq_id=<doc>-v<version>-f<idx>`），`PublishResult.faq_count`；新增 `lookup_public_faq` 在租户事务内关联 documents/current_version/document_versions/chunks，只匹配 `published` 当前版本、`visibility='public'`、生效窗口内且范围匹配（类目/SKU/地区/渠道）的精确规范化问题，1000ms 语句超时。
  - `backend/app/knowledge/faq.py`：`PublicFAQService` 先主库核成员（撤权即拒），私有问句直接 `private_bypass` 不查不写缓存；主库精确查活动公开 FAQ；缓存键含环境/租户/规范化问题/语言/类目/地区/渠道/SKU/文档/政策版本，值仅为不可变引用摘要（不含原文/答案）；复用 `AsyncRedisCache` SingleFlight/熔断/限量回源，TTL=min(配置≤600s, 政策剩余有效期)，缓存命中后仍回表 `fetch_valid_chunks` 重验 chunk；无命中不写负缓存，过期/撤回/新版本绝不复用旧答案；模板仅渲染回表审核原文。
  - `backend/app/knowledge/__init__.py` 导出 FAQ 组件；`backend/app/core/config.py` 新增 `ENABLE_SEMANTIC_FAQ`（默认 0，置 1 拒绝启动）、`ENABLE_LONG_MEMORY`（默认 0）、`FAQ_CACHE_TTL_SEC <=600`。
  - `backend/app/agent/preferences.py` + `state.py`：长期偏好守卫 `strip_long_term_preferences` 递归剥离状态及 legacy `shopping_context` 中的长期偏好/用户画像字段（含已撤销偏好），只记录丢弃数量不记录值；`context_from_state` 先剥离再做严格模型校验，保留显式品类/预算等字段。
  - `backend/app/agent/tool_loop.py`：`ToolLoopController` 接入可选 `faq_service` 与 `long_memory_enabled`；`intent=policy` 先查公开 FAQ，命中直接返回审核模板（`faq_status`、`generation_skipped=True`、`policy_version`，model_calls/tool_calls 均为 0，不调用模型/检索），miss/private 记录轨迹后继续既有工具循环；状态长期偏好关闭时剥离并在轨迹记录 `preference_guard.dropped`；提示词、工具输入与结果不含偏好值。
  - `backend/app/agent/graph.py`：`build_guide_graph` 支持 `faq_service` / `long_memory_enabled`；同一主图政策路由接入 FAQ；无模型客户端的 live 接线也可用审核 FAQ 返回政策（miss 显式转人工），M4-04/M4-07 旧路径无回归；`GuideState`/`finalize` 透传 `faq_status`、`generation_skipped`、`policy_version`；`main.py` 装配 `PublicFAQService`（共享 cache、env、TTL）并注入主图。
  - 测试：`tests/unit/test_public_faq.py`（6 项：规范化/私有问句/发布校验；缓存命中与 TTL 上限/作用域分键/跨店/私有旁路/键值无原文；F20 缓存竞态/撤回/新版本不复用旧答案；payload/键校验；F23a 关闭长期偏好剥离旧上下文且显式输入保留、提示词无偏好；工具循环 FAQ 命中零模型调用与私有旁路继续）。`tests/integration/test_m4_05_public_faq_real.py`（3 项，真实隔离 PostgreSQL+MinIO+Redis+真实主图+真实账本：发布 FAQ 跨店隔离/命中跳过生成与账本 0 记录/重复 Redis 命中/仅 FAQ 主图路径/私有问句不建键；F20 FAQ 过期/撤回/新版本 v1→v3 与作用域不匹配；F23a 真实旧上下文重放、显式内存与预算生效仅显示真实 SKU、策略 FAQ 无偏好泄露且共享答案）。
  - `scripts/verify.py`：新增 M4-05 任务映射（min_tests 468，timeout 1600s，含全量既有回归）；扩展 F20（4 项，含 FAQ 缓存/新版本）；新增 F23a 故障映射（2 项，F23b 不适用不计通过）。
- **验证**：
  1. `doctor.py --target core --json` → exit 0，4/4 PASS（`.harness/runs/20261224-205000-m4-05/doctor.json`）。
  2. `verify.py --task M4-05 --run-id 20261224-205000-m4-05` → exit 0；**471/471 通过**（0 失败/0 跳过，耗时约 1029.1s，含既有真实检索/缓存/Worker/模型/主图回归）。
  3. `verify.py --fault F20 --run-id 20261224-204500-f20` → exit 0；**4/4 通过**（约 100.1s）。
  4. `verify.py --fault F23a --run-id 20261224-210000-f23a` → exit 0；**2/2 通过**（约 26.5s）。
- **边界与遗留**：FAQ 仅支持与知识文档版本绑定的精确问题，不支持语义相似 FAQ（`ENABLE_SEMANTIC_FAQ=0`，为 1 拒绝启动）；答案模板仅引用单个关联 chunk 的审核原文；真实付费模型/供应商未接入；长期偏好真实存取/撤销清理/F23b 属 M8-01（未启用不计通过）；M3-05 检索质量评估/Reranker/GPU 保护未实现；未验证高并发 FAQ 缓存压测；共享 `cm_dev` 未应用 0012；隔离测试栈已停止、卷保留。
- **下一步**：`M3-05`（检索评估与 GPU 资源保护；F06a/F21/F22）是 `M5-01` 的前置，前置 `M3-04`、`M3-06` 均已满足。复验：`verify.py --task M4-05`、`--fault F20`、`--fault F23a`。

## 2026-12-24 22:00 (GMT+8) — M3-05 / 20261224-220000-m3-05

- **任务与轮次**：`M3-05` 检索评估与 GPU 资源保护（验收：单路、双路与按需图谱对照；精排关闭仅验证回退，启用后加真实测试；F06a、F21、F22，F06b 条件适用）/ `20261224-220000-m3-05` / 2026-12-24 22:00:00 +08:00
- **前置复核**：`M3-04`、`M3-06` 均 passed；开工时 `main=origin/main=c59e554`（上一轮 M4-05 提交已重试推送成功）。Docker Desktop 运行正常；未改共享 `cm_dev`、数据卷或 `cm_mvp`；隔离 `cmh_local` 验收后已停止、卷保留。
- **状态**：`passed`
- **实际修改**：
  - `backend/app/rag/rerank.py`：可选精排适配器 `HttpReranker`（stdlib 模型服务 `/rerank`、`/health`、`/rerank/unload`，严格 1..10 文档/长度/分数校验、超时/不可用/OOM 类型化错误）与 `RerankGuard`（默认关闭；启用后仅重排已核验前 10 候选；超时/错误/OOM 回退 RRF 原顺序且 `applied=False/degraded=True` 记录 `rerank_status`；OOM 触发卸载、资源守卫计数与可选回调暂停离线；小请求探测成功后才恢复，失败保持卸载；统计 attempts/applied/timeout/error/oom/unloaded/probes）。
  - `backend/app/rag/bge_reranker.py` + `model-service/rerank_server.py`：独立可选 BGE-Reranker GPU 推理后端/服务（CUDA FP16、逐文档打分限制激活内存、OOM 类型化并卸载释放缓存、懒加载与 `/rerank/unload`），与 BGE-M3 进程分离；仅供 `ENABLE_RERANK=1` 时部署，默认不启动。
  - `backend/app/rag/retrieval.py`：`HybridSearchService` 支持 `reranker`：启用时收集至多 10 个已核验候选（含必要 SQL 补查）、只重排这些候选后截取 `limit`，超时/错误保持 RRF 顺序并标记降级；精排启用时旁路候选缓存；`HybridSearchResult` 增加 `rerank_status`/`rerank_applied`（默认 disabled）。
  - `backend/app/rag/resources.py`：`ResourceGuard` 内存压力保护（可注入采样探针，Windows/Linux 默认采样）：可用内存低于门限或交换持续增长达到连续采样阈值进入保护态，停止后台评估、限制导入、缩小评估模式组合；记录交换峰值、最低可用内存、OOM 计数与动作计数；恢复样本达到阈值退出保护。`CatalogService(..., resource_guard=)` 超限导入抛 `ImportLimitedError`（429/IMPORT_LIMITED）。
  - `backend/app/evaluation/{dataset,metrics,runner}.py`：固定 200 条评估集（model/fuzzy/compatibility/policy/multi_turn 各 40；F07–F12 留出族查询、F01–F06 与校准政策文档仅作干扰；36 商品/10 知识文档/72 图谱关系/稳定 SHA-256 摘要）；Recall@10、MRR@10、NDCG@10、P95 与聚合；`run_retrieval_evaluation` 按模式/类型运行并明确标记 `not_measured`/`not_applicable`（精排关闭、图谱仅兼容、政策无图），支持资源守卫在每次查询前检查压力并提前终止输出部分报告。
  - `backend/app/core/config.py` + `main.py` + `rag/__init__.py`：新增 `ENABLE_RERANK`（默认 0）、`RERANK_*`、`RESOURCE_*` 校验；main 装配 ResourceGuard、可选 HttpReranker/RerankGuard（默认关闭）并注入混合检索（精排启用时旁路缓存），关闭时释放精排客户端；导出新组件。
  - 测试：`tests/unit/test_rerank_resources.py`（F06a 精排超时/错误回退 RRF 顺序与未启用一致、成功仅重排已核验候选；F21 OOM 卸载/暂停离线/pending 保留/探测恢复/离线批次无重复；F22 持续压力停评估/限导入/缩小模式/记录交换与 OOM/恢复；HTTP 精排协议/超时/OOM/卸载/校验）；`tests/unit/test_evaluation.py`（固定数据集 200=40×5、留出族与摘要稳定、指标与聚合、四种模式结果矩阵与 rerank not_measured/F06b not_applicable、rerank 回调启用路径）；`tests/integration/test_m3_05_eval_real.py`（真实隔离 PostgreSQL+ES+Milvus+Neo4j+MinIO+BGE-M3 GPU：写入 36 商品/10 政策文档/72 图谱关系后执行固定 200 问句全量对照，640 次查询，报告写入 `retrieval-eval.json`）。
  - `scripts/verify.py`：新增 M3-05 任务映射（min_tests 478，timeout 2400s，含 M4-05 全量回归）；新增 F06a/F21/F22 故障映射；F06b 因 `ENABLE_RERANK=0` 不适用且未计通过。
- **验证**：
  1. `doctor.py --target core --json` → exit 0，4/4 PASS（`.harness/runs/20261224-220000-m3-05/doctor.json`）。
  2. `verify.py --task M3-05 --run-id 20261224-220000-m3-05` → exit 0；**480/480 通过**（0 失败/0 跳过，耗时约 635.7s）。
  3. `verify.py --fault F06a --run-id 20261224-215000-f06a` → exit 0；**1/1 通过**（约 3.4s，受控替身）。
  4. `verify.py --fault F21 --run-id 20261224-215300-f21` → exit 0；**1/1 通过**（约 3.6s，受控替身）。
  5. `verify.py --fault F22 --run-id 20261224-215600-f22` → exit 0；**1/1 通过**（约 3.2s，受控内存采样）。
  6. 真实 200 问句评估报告（`.harness/runs/20261224-220000-m3-05/retrieval-eval.json`）：640 次查询全部执行；ES 单路 MRR/NDCG 0.7617/0.8330（P95 最高 54.7ms），向量单路 0.8758/0.9105（58.0ms），双路 0.8217/0.8748（51.8ms），按需图谱仅兼容 40 题 MRR/NDCG 1.0、图谱判定准确率 1.0、P95 115.6ms；各模式 Recall@10 均为 1.0（小留出语料）；精排 `not_measured`、F06b `not_applicable`。
- **边界与遗留**：`ENABLE_RERANK=0` 默认关闭，真实 BGE-Reranker GPU 推理/延迟/真实超时 F06b 未启用亦未验收（禁止计为通过）；F06a/F21/F22 为替身/模拟采样，未实际耗尽 GPU 显存或推高 WSL 宿主内存；评估语料为固定 36 商品+10 政策文档的中等留出集，未做 1 万/10 万 SKU 容量或 5+10+30 分钟压测；精排启用时旁路候选缓存（默认关闭时缓存行为不变）；政策查询不启用精排；共享 `cm_dev` 未应用 0012；隔离测试栈已停止、卷保留。
- **下一步**：`M5-01`（商家端、发布进度与管理接口；验收：商品版本冲突可见，发布失败保留旧版，运营看不到私聊）前置 M4-05、M3-05 均已满足。复验：`verify.py --task M3-05`、`--fault F06a`、`--fault F21`、`--fault F22`。
